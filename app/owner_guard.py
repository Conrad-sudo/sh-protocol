"""
OwnerGuard from the app's side: theft protection for a wallet's OWNER key (src/OwnerGuard.sol).

A wallet deployed with protection makes its owner key wait. An owner-only change that could move
money or loosen a limit runs only once it was QUEUED on the guard and its wait is over, or at once
with a SECOND KEY's approval -- the guardian's or one of the wallet's passkeys' -- attached to the end
of the owner's own calldata. The owner key alone may still withdraw a share of each token's balance a
day ("no-wait"), and use the wallet's brakes (pause and the like). A second key alone can cancel
anything queued and freeze the wallet; the guardian and a passkey together can hand the wallet to a
new owner (recover). See the contract's NatSpec for every rule; this module only speaks its language:

  - the guard of a wallet, and a wallet's settings (Protection);
  - the approval FOOTER the guard reads off the end of an owner call, and taking one off again;
  - an entry's id, worked out the way the guard does;
  - the EIP-712 typed data a second key signs, for each of the guard's four kinds of signature, and
    its digest -- what a passkey is asked to sign, and what a guardian's wallet signs;
  - the new owner's consent to a recovery: Mitfah's own check, not the guard's;
  - the guard's refusals, read out of a revert: "this has to wait", "it's queued but not ready", ...

Nothing here talks to the database or answers HTTP.
"""
from dataclasses import dataclass

from eth_abi import decode as abi_decode
from eth_abi import encode as abi_encode
from eth_account import Account
from eth_account.messages import _hash_eip191_message, encode_defunct, encode_typed_data
from eth_utils import keccak
from web3 import Web3
from web3.contract import Contract
from web3.exceptions import ABIFunctionNotFound, ContractLogicError

from db import get_json

GUARD_ABI_PATH = "./out/OwnerGuard.sol/OwnerGuard.json"

ZERO_ADDRESS = "0x" + "00" * 20

# The guard's constants (OwnerGuard.sol), mirrored so a request that can only be refused costs no RPC.
MIN_WAIT_SECS = 3_600
MAX_WAIT_SECS = 30 * 86_400
READY_FOR_SECS = 7 * 86_400
NO_WAIT_WINDOW_SECS = 86_400
TURN_OFF_DELAY_SECS = 30 * 86_400
BPS = 10_000

# The first byte of an approval: who signed it.
KIND_GUARDIAN = 1
KIND_PASSKEY = 2
KIND_NAMES = {KIND_GUARDIAN: "guardian", KIND_PASSKEY: "passkey"}

# The approval footer: call || uint8 kind || signature || uint48 deadline || uint16 length || "MOG1".
APPROVAL_MAGIC = bytes.fromhex("4d4f4731")
FOOTER_TAIL = 12

# How long a second key's signature stays good, from when this server asks for it: long enough to
# find a phone or a hardware wallet, short enough that one left lying around soon goes stale.
SIGNATURE_TTL_SECS = 30 * 60

_EIP712_DOMAIN_TYPE = [
    {"name": "name", "type": "string"},
    {"name": "version", "type": "string"},
    {"name": "chainId", "type": "uint256"},
    {"name": "verifyingContract", "type": "address"},
]

# The four things a second key signs (the guard's *_TYPEHASH strings, field by field).
SIGNED_TYPES = {
    "Approve": [
        {"name": "account", "type": "address"},
        {"name": "target", "type": "address"},
        {"name": "dataHash", "type": "bytes32"},
        {"name": "deadline", "type": "uint48"},
    ],
    "Cancel": [
        {"name": "id", "type": "bytes32"},
        {"name": "readyAt", "type": "uint48"},
        {"name": "deadline", "type": "uint48"},
    ],
    "Freeze": [
        {"name": "account", "type": "address"},
        {"name": "epoch", "type": "uint40"},
        {"name": "deadline", "type": "uint48"},
    ],
    "Recover": [
        {"name": "account", "type": "address"},
        {"name": "newOwner", "type": "address"},
        {"name": "epoch", "type": "uint40"},
        {"name": "deadline", "type": "uint48"},
    ],
}


def guard_abi() -> list:
    """OwnerGuard's ABI, from Forge's build (read from ./out like the wallet's own, on purpose)."""
    return get_json(GUARD_ABI_PATH)["abi"]


def guard_contract(w3: Web3, address: str) -> Contract:
    """The OwnerGuard at `address`."""
    return w3.eth.contract(address=Web3.to_checksum_address(address), abi=guard_abi())


def guard_of(w3: Web3, wallet: Contract) -> Contract | None:
    """
    The guard `wallet` asks, or None for a wallet from before owner-key protection (its
    implementation has no OWNER_GUARD, so the read reverts).

    @param wallet  The user's SessionHandler, bound.
    """
    try:
        address = wallet.functions.OWNER_GUARD().call()
    except (ABIFunctionNotFound, ContractLogicError):
        return None   # an older wallet: no guard, so nothing it does ever waits. A failing RPC raises.
    if int(address, 16) == 0:
        return None
    return guard_contract(w3, address)


# ── A wallet's settings ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class Protection:
    """One wallet's settings on its guard (OwnerGuard.Protection)."""

    guardian: str | None    # None: no guardian, the wallet's passkeys are its only second keys
    wait_secs: int          # 0: protection is off
    no_wait_bps: int        # share of each token's balance the owner key alone may take a day
    frozen: bool
    epoch: int

    @property
    def on(self) -> bool:
        return self.wait_secs != 0

    def as_json(self) -> dict:
        """The settings as the API reports them."""
        return {
            "on": self.on,
            "guardian": self.guardian,
            "wait_secs": self.wait_secs,
            "no_wait_bps": self.no_wait_bps,
            "frozen": self.frozen,
            "epoch": self.epoch,
        }


OFF = Protection(None, 0, 0, False, 0)


def protection_from(answer) -> Protection:
    """A Protection from protectionOf's answer: (guardian, waitSeconds, noWaitBps, frozen, epoch)."""
    guardian, wait_secs, no_wait_bps, frozen, epoch = answer
    return Protection(
        None if int(guardian, 16) == 0 else Web3.to_checksum_address(guardian),
        int(wait_secs), int(no_wait_bps), bool(frozen), int(epoch),
    )


def read_protection(guard: Contract | None, account: str, block_identifier="latest") -> Protection:
    """`account`'s settings on `guard`; OFF for a wallet with no guard at all."""
    if guard is None:
        return OFF
    return protection_from(guard.functions.protectionOf(account).call(block_identifier=block_identifier))


# ── The approval footer ───────────────────────────────────────────────────────


def ends_like_footer(data: bytes) -> bool:
    """
    Whether plain calldata ends in the footer's magic. The guard would then read it as carrying an
    approval and refuse it, so such a call can never run on a protected wallet, queued or not -- an
    amount whose last four bytes happen to spell "MOG1" (1,297,041,201 of a token's smallest unit,
    say). One unit more or less does.
    """
    return len(data) >= 4 and bytes(data[-4:]) == APPROVAL_MAGIC


def attach_approval(call: bytes, kind: int, signature: bytes, deadline: int) -> bytes:
    """
    The owner's calldata with a second key's approval on the end, as the guard reads it:
    `call || kind || signature || uint48 deadline || uint16 length || "MOG1"`.

    Solidity's decoder ignores bytes after a function's arguments, so the wallet runs `call`
    unchanged; only the guard reads the footer.

    @param call       The plain calldata the signature covers (its keccak is the Approve dataHash).
    @param kind       KIND_GUARDIAN or KIND_PASSKEY.
    @param signature  The guardian's 65-byte signature (or an ERC-1271 one), or a passkey's packed
                      `qx || qy || assertion` (passkey.contract_signature).
    @param deadline   The deadline the signature was made with.
    """
    approval = bytes([kind]) + bytes(signature)
    if len(approval) > 0xFFFF:
        raise ValueError("That approval is too long to attach.")
    return bytes(call) + approval + deadline.to_bytes(6, "big") + len(approval).to_bytes(2, "big") + APPROVAL_MAGIC


def split_approval(data: bytes) -> tuple[bytes, int | None]:
    """
    (the plain call, the approval's kind) for calldata that may carry a footer; (data, None) when it
    carries none, or one too short to be real. What the History tab decodes, so a call sent with an
    approval reads like the same call sent after its wait.
    """
    data = bytes(data)
    if len(data) < FOOTER_TAIL or data[-4:] != APPROVAL_MAGIC:
        return data, None
    length = int.from_bytes(data[-6:-4], "big")
    if length < 2 or len(data) < FOOTER_TAIL + length:
        return data, None
    call_length = len(data) - FOOTER_TAIL - length
    if data[call_length] not in KIND_NAMES:
        return data, None   # no second key's approval: a plain call that happens to end in the magic
    return data[:call_length], data[call_length]


# ── Entries ───────────────────────────────────────────────────────────────────


def entry_id(account: str, target: str, data: bytes, epoch: int) -> str:
    """
    The id `data` on `target` is queued under for `account` in `epoch`: keccak(abi.encode(account,
    target, keccak(data), epoch)), as OwnerGuard._entryId. A freeze, an unfreeze, a recovery or a
    turn-off bumps the epoch, so the same call gets a new id afterwards and every old entry is void.
    """
    return "0x" + keccak(abi_encode(
        ["address", "address", "bytes32", "uint40"],
        [Web3.to_checksum_address(account), Web3.to_checksum_address(target), keccak(bytes(data)), epoch],
    )).hex()


# ── What a second key signs ───────────────────────────────────────────────────


def typed_data(chain_id: int, guard_address: str, primary_type: str, message: dict) -> dict:
    """
    The EIP-712 typed data for one of the guard's signatures, ready for eth_signTypedData_v4 (a
    guardian's wallet) and for typed_digest (a passkey signs the digest).

    bytes32 values travel as 0x hex and integers as numbers, so the dict is plain JSON.

    @param primary_type  "Approve", "Cancel", "Freeze" or "Recover".
    @param message       Its fields, as SIGNED_TYPES names them.
    """
    return {
        "types": {"EIP712Domain": _EIP712_DOMAIN_TYPE, primary_type: SIGNED_TYPES[primary_type]},
        "primaryType": primary_type,
        "domain": {
            "name": "OwnerGuard",
            "version": "1",
            "chainId": chain_id,
            "verifyingContract": Web3.to_checksum_address(guard_address),
        },
        "message": message,
    }


def typed_digest(typed: dict) -> bytes:
    """The 32-byte EIP-712 digest of `typed`: what the guard hashes the same signature against."""
    return bytes(_hash_eip191_message(encode_typed_data(full_message=typed)))


def approve_message(account: str, target: str, data: bytes, deadline: int) -> dict:
    """Approve(account, target, dataHash, deadline): a second key lets the owner's plain `data` run on `target` now."""
    return {
        "account": Web3.to_checksum_address(account),
        "target": Web3.to_checksum_address(target),
        "dataHash": "0x" + keccak(bytes(data)).hex(),
        "deadline": deadline,
    }


def cancel_message(entry: str, ready_at: int, deadline: int) -> dict:
    """Cancel(id, readyAt, deadline): a second key cancels the entry queued to be ready at `ready_at`."""
    return {"id": entry, "readyAt": ready_at, "deadline": deadline}


def freeze_message(account: str, epoch: int, deadline: int) -> dict:
    """Freeze(account, epoch, deadline): a second key freezes the wallet, once, in its current epoch."""
    return {"account": Web3.to_checksum_address(account), "epoch": epoch, "deadline": deadline}


def recover_message(account: str, new_owner: str, epoch: int, deadline: int) -> dict:
    """Recover(account, newOwner, epoch, deadline): a passkey's half of a recovery the guardian sends."""
    return {
        "account": Web3.to_checksum_address(account),
        "newOwner": Web3.to_checksum_address(new_owner),
        "epoch": epoch,
        "deadline": deadline,
    }


# ── The new owner's consent to a recovery ─────────────────────────────────────

# How far ahead of this server's clock a consent's date may be: a little skew, never a signature
# dated for later use. How far behind is SIGNATURE_TTL_SECS, like any second key's signature.
CONSENT_MAX_SKEW_SECS = 5 * 60


def recovery_consent_message(site: str, chain_id: int, account: str, new_owner: str, user_id: int, issued_at: int) -> str:
    """
    What the NEW owner key signs (EIP-191, personal_sign) before a recovery is built: that it takes
    over the wallet and, with it, the Mitfah account the wallet is filed under.

    The chain doesn't ask for this: the guardian and a passkey alone hand a wallet to any address.
    Mitfah asks, because after the recovery the account signs in as the new owner
    (guard_watch.follow_recovery). Without the new owner's word, anyone holding both second keys of
    their own wallet could recover it to a stranger's address, and the stranger's first sign-in would
    open an account those keys still reach. The message says exactly that, so a stranger asked to sign
    it can see what it is.

    Off chain only: Mitfah checks it (routes/guard.py) and keeps it with the claim it makes.
    """
    return (
        "Mitfah: become the owner of a recovered wallet\n"
        "\n"
        f"I, {Web3.to_checksum_address(new_owner)}, take over the wallet {Web3.to_checksum_address(account)} "
        f"on chain {chain_id} once it is recovered, and agree to sign in to Mitfah as the account it "
        f"belongs to, account {user_id}. That account's passkeys, contacts and Telegram link stay with it: "
        "whoever holds them can still reach it.\n"
        "\n"
        "Sign this only if that wallet and that account are yours.\n"
        "\n"
        f"Site: {site}\n"
        f"Issued at: {issued_at}"
    )


def consent_signer(message: str, signature: str) -> str | None:
    """The address that signed `message` (EIP-191), or None for a signature that can't be read."""
    try:
        raw = bytes.fromhex(signature.removeprefix("0x"))
        if len(raw) != 65:
            return None
        # Some wallets give v as 0/1.
        if raw[64] < 27:
            raw = raw[:64] + bytes([raw[64] + 27])
        return Account.recover_message(encode_defunct(text=message), signature=raw)
    except Exception:  # noqa: BLE001 -- a malformed signature is simply not the new owner's
        return None


# ── The guard's refusals ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class Refusal:
    """
    Why the guard stopped an owner call, read out of its revert.

    @param reason    "must_wait" (never queued, or cancelled: queue it or approve it), "waiting" (queued,
                     wait not over), "expired" (ready but not run within READY_FOR: queue it again),
                     "frozen" (needs a second key's approval), "needs_approval" (only owner + second
                     key may: unfreeze, call off a turn-off), "already_queued", or one of the turn-off
                     refusals: "no_turn_off_request", "turn_off_not_ready", "turn_off_expired",
                     "turn_off_already_requested".
    @param entry     The entry's id, when the error carries one.
    @param ready_at  When its wait ends (or the turn-off's), when the error carries it.
    """

    reason: str
    entry: str | None = None
    ready_at: int | None = None


def _selector(signature: str) -> bytes:
    return keccak(text=signature)[:4]


# selector -> (reason, the error's argument types, which argument is the entry id, which is a time)
_REFUSALS: dict[bytes, tuple[str, list[str], int | None, int | None]] = {
    _selector("OwnerGuard_MustWait(bytes32)"): ("must_wait", ["bytes32"], 0, None),
    _selector("OwnerGuard_NotReady(bytes32,uint48)"): ("waiting", ["bytes32", "uint48"], 0, 1),
    _selector("OwnerGuard_Expired(bytes32)"): ("expired", ["bytes32"], 0, None),
    _selector("OwnerGuard_Frozen(address)"): ("frozen", ["address"], None, None),
    _selector("OwnerGuard_NeedsApproval(address)"): ("needs_approval", ["address"], None, None),
    _selector("OwnerGuard_AlreadyQueued(bytes32)"): ("already_queued", ["bytes32"], 0, None),
    _selector("OwnerGuard_NoTurnOffRequest(address)"): ("no_turn_off_request", ["address"], None, None),
    _selector("OwnerGuard_TurnOffNotReady(uint48)"): ("turn_off_not_ready", ["uint48"], None, 0),
    _selector("OwnerGuard_TurnOffExpired(address)"): ("turn_off_expired", ["address"], None, None),
    _selector("OwnerGuard_TurnOffAlreadyRequested(uint48)"): ("turn_off_already_requested", ["uint48"], None, 0),
}


def refusal_from(data: bytes | None) -> Refusal | None:
    """The guard's refusal in raw revert data, or None for any other revert (or none)."""
    if not data or len(data) < 4:
        return None
    known = _REFUSALS.get(bytes(data[:4]))
    if known is None:
        return None
    reason, types, id_at, time_at = known
    try:
        args = abi_decode(types, bytes(data[4:]))
    except Exception:  # noqa: BLE001 -- malformed: not a refusal this module can describe
        return None
    entry = "0x" + bytes(args[id_at]).hex() if id_at is not None else None
    ready_at = int(args[time_at]) if time_at is not None else None
    return Refusal(reason, entry, ready_at)


def revert_data(exc: Exception) -> bytes | None:
    """The raw revert data in a web3 exception (ContractCustomError carries it as hex), or None."""
    data = getattr(exc, "data", None)
    if isinstance(data, dict):
        data = data.get("data")
    if isinstance(data, (bytes, bytearray)):
        return bytes(data)
    if isinstance(data, str) and data.startswith("0x") and len(data) > 2:
        try:
            return bytes.fromhex(data[2:])
        except ValueError:
            return None
    return None


def refusal_of(exc: Exception) -> Refusal | None:
    """The guard's refusal behind a failed eth_call, or None when something else refused it."""
    return refusal_from(revert_data(exc))
