"""
Checks owner-key protection's backend offline -- owner_guard.py, db.guard, guard_watch.py and the
History wording -- against a throwaway database:

  - the approval footer: on, off again, and calls that only look like they carry one;
  - what a second key signs: each of the guard's four EIP-712 digests, worked out independently from
    the type strings, and an entry's id as the guard works it out;
  - the guard's refusals read out of a revert, and in plain words;
  - the record: a queued change waits, runs, is cancelled or is voided by a new epoch, once per log
    however many times the log is read;
  - what the owner is told, and that each event is told once;
  - a recovery: the account follows the wallet to its new owner, and every session it had ends --
    only with the new owner's signed consent to take that account over;
  - History: a call with an approval on the end reads like the same call, and says who approved it.

Offline: no chain and no RPC. What the chain would answer is stood in for. The end-to-end run against
a real guard is test_guard_anvil.py.

Run: make owner-guard-test   (or: python app/tests/test_owner_guard.py)
"""
import os
import tempfile
import time
from types import SimpleNamespace

from checks import check, finish   # first: it puts app/ on sys.path for the imports below

# A scratch database, set before app modules import and read db.DB_PATH.
_tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp_db.close()
os.environ.setdefault("JWT_SECRET", "test-secret-not-for-production-0123456789abcdef")

import db                                   # noqa: E402

db.DB_PATH = _tmp_db.name
db.init_db()

from eth_abi import encode as abi_encode    # noqa: E402
from eth_account import Account             # noqa: E402
from eth_account.messages import encode_defunct  # noqa: E402
from eth_utils import keccak, to_checksum_address  # noqa: E402
from web3 import Web3                       # noqa: E402

import contract_errors                      # noqa: E402
import guard_watch                          # noqa: E402
import owner_guard as og                    # noqa: E402
import tx_history                           # noqa: E402

GUARD = to_checksum_address("0x" + "61" * 20)
WALLET = to_checksum_address("0x" + "a1" * 20)
TARGET = to_checksum_address("0x" + "b2" * 20)
OWNER = to_checksum_address("0x" + "c3" * 20)
NEW_OWNER = to_checksum_address("0x" + "d4" * 20)
CHAIN = 31337


def _domain(chain_id: int, guard: str) -> bytes:
    return keccak(abi_encode(
        ["bytes32", "bytes32", "bytes32", "uint256", "address"],
        [keccak(text="EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)"),
         keccak(text="OwnerGuard"), keccak(text="1"), chain_id, guard],
    ))


def _digest(chain_id: int, guard: str, struct_hash: bytes) -> bytes:
    return keccak(b"\x19\x01" + _domain(chain_id, guard) + struct_hash)


# ── 1. The footer ───────────────────────────────────────────────────────────────


def test_footer():
    print("\n[1] The approval footer")
    call = bytes.fromhex("e7cf548c") + (5).to_bytes(32, "big")
    signature = bytes(range(65))
    full = og.attach_approval(call, og.KIND_GUARDIAN, signature, 1_900_000_000)
    check("call || kind || signature || deadline || length || magic",
          full == call + b"\x01" + signature + (1_900_000_000).to_bytes(6, "big") + (66).to_bytes(2, "big") + b"MOG1")
    check("taken off again: the plain call, and who approved it", og.split_approval(full) == (call, og.KIND_GUARDIAN))
    check("a plain call carries none", og.split_approval(call) == (call, None))
    check("a call ending in the magic with no room for an approval carries none",
          og.split_approval(call + b"MOG1") == (call + b"MOG1", None))
    passkey_sig = bytes(400)
    check("a passkey's footer", og.split_approval(og.attach_approval(call, og.KIND_PASSKEY, passkey_sig, 1))[1] == og.KIND_PASSKEY)
    check("an amount spelling MOG1 at the end is spotted",
          og.ends_like_footer((0x4D4F4731).to_bytes(32, "big")) and not og.ends_like_footer(call))


# ── 2. What a second key signs ──────────────────────────────────────────────────


def test_digests():
    print("\n[2] What a second key signs: the guard's four digests, and an entry's id")
    data = bytes.fromhex("deadbeef") + bytes(31) + b"\x01"
    approve = og.typed_digest(og.typed_data(CHAIN, GUARD, "Approve", og.approve_message(WALLET, TARGET, data, 1234)))
    expected = _digest(CHAIN, GUARD, keccak(abi_encode(
        ["bytes32", "address", "address", "bytes32", "uint48"],
        [keccak(text="Approve(address account,address target,bytes32 dataHash,uint48 deadline)"), WALLET, TARGET, keccak(data), 1234],
    )))
    check("Approve(account, target, dataHash, deadline)", approve == expected)

    entry = "0x" + "ab" * 32
    cancel = og.typed_digest(og.typed_data(1, GUARD, "Cancel", og.cancel_message(entry, 99, 100)))
    expected = _digest(1, GUARD, keccak(abi_encode(
        ["bytes32", "bytes32", "uint48", "uint48"],
        [keccak(text="Cancel(bytes32 id,uint48 readyAt,uint48 deadline)"), bytes.fromhex("ab" * 32), 99, 100],
    )))
    check("Cancel(id, readyAt, deadline)", cancel == expected)

    freeze = og.typed_digest(og.typed_data(8453, GUARD, "Freeze", og.freeze_message(WALLET, 3, 100)))
    expected = _digest(8453, GUARD, keccak(abi_encode(
        ["bytes32", "address", "uint40", "uint48"],
        [keccak(text="Freeze(address account,uint40 epoch,uint48 deadline)"), WALLET, 3, 100],
    )))
    check("Freeze(account, epoch, deadline)", freeze == expected)

    recover = og.typed_digest(og.typed_data(42161, GUARD, "Recover", og.recover_message(WALLET, NEW_OWNER, 7, 100)))
    expected = _digest(42161, GUARD, keccak(abi_encode(
        ["bytes32", "address", "address", "uint40", "uint48"],
        [keccak(text="Recover(address account,address newOwner,uint40 epoch,uint48 deadline)"), WALLET, NEW_OWNER, 7, 100],
    )))
    check("Recover(account, newOwner, epoch, deadline)", recover == expected)

    check("an entry's id: keccak(account, target, keccak(data), epoch)",
          og.entry_id(WALLET, TARGET, data, 2)
          == "0x" + keccak(abi_encode(["address", "address", "bytes32", "uint40"], [WALLET, TARGET, keccak(data), 2])).hex())
    check("a new epoch, a new id", og.entry_id(WALLET, TARGET, data, 2) != og.entry_id(WALLET, TARGET, data, 3))
    check("the digest changes with the chain and the guard",
          len({approve, og.typed_digest(og.typed_data(1, GUARD, "Approve", og.approve_message(WALLET, TARGET, data, 1234))),
               og.typed_digest(og.typed_data(CHAIN, TARGET, "Approve", og.approve_message(WALLET, TARGET, data, 1234)))}) == 3)


# ── 3. The guard's refusals ─────────────────────────────────────────────────────


def _error(signature: str, types: list[str], values: list) -> bytes:
    return keccak(text=signature)[:4] + abi_encode(types, values)


def test_refusals():
    print("\n[3] The guard's refusals, read out of a revert and in plain words")
    entry = bytes.fromhex("cd" * 32)
    must_wait = og.refusal_from(_error("OwnerGuard_MustWait(bytes32)", ["bytes32"], [entry]))
    check("MustWait: has to wait, with the entry's id", must_wait == og.Refusal("must_wait", "0x" + "cd" * 32, None))
    not_ready = og.refusal_from(_error("OwnerGuard_NotReady(bytes32,uint48)", ["bytes32", "uint48"], [entry, 1_900_000_000]))
    check("NotReady: queued, with when it can run", not_ready == og.Refusal("waiting", "0x" + "cd" * 32, 1_900_000_000))
    check("Frozen", og.refusal_from(_error("OwnerGuard_Frozen(address)", ["address"], [WALLET])).reason == "frozen")
    check("NeedsApproval", og.refusal_from(_error("OwnerGuard_NeedsApproval(address)", ["address"], [WALLET])).reason == "needs_approval")
    check("TurnOffNotReady, with its time",
          og.refusal_from(_error("OwnerGuard_TurnOffNotReady(uint48)", ["uint48"], [5])) == og.Refusal("turn_off_not_ready", None, 5))
    check("anything else is no refusal of the guard's",
          og.refusal_from(_error("SessionHandler_NotEnoughBalance(uint256,uint256)", ["uint256", "uint256"], [1, 2])) is None
          and og.refusal_from(b"") is None and og.refusal_from(None) is None)
    raised = SimpleNamespace(data="0x" + _error("OwnerGuard_Expired(bytes32)", ["bytes32"], [entry]).hex())
    check("read from a web3 error's data", og.refusal_of(raised).reason == "expired")

    text = "execution reverted: 0x" + _error("OwnerGuard_MustWait(bytes32)", ["bytes32"], [entry]).hex()
    check("named in plain words, not as a signature", "has to wait" in (contract_errors.name_revert(text) or ""))
    check("and from raw data",
          "frozen" in contract_errors.describe_revert_data(_error("OwnerGuard_Frozen(address)", ["address"], [WALLET])))
    check("the wallet's own new error too",
          "second key" in contract_errors.describe_revert_data(keccak(text="SessionHandler_NoSecondKey()")[:4]))


# ── 4. The record ───────────────────────────────────────────────────────────────


def _log(event: str, args: dict, tx: str, index: int = 0, block: int = 10) -> int | None:
    return db.record_guard_log(CHAIN, WALLET, event, args, tx, index, block, 1_800_000_000)


def test_record():
    print("\n[4] The record: what is waiting, once per log")
    db.save_wallet_address(1, CHAIN, WALLET) if db.get_user_by_id(1) else None
    queued = {"account": WALLET, "id": "0x" + "01" * 32, "target": TARGET, "data": "0xabcd", "readyAt": 1_800_003_600}
    first = _log("Queued", queued, "0xaa")
    check("a Queued event is recorded", first is not None)
    check("the same log again is not", _log("Queued", queued, "0xaa") is None)
    waiting = db.get_waiting_guard_entries(CHAIN, WALLET)
    check("and the change waits", [e["id"] for e in waiting] == [queued["id"]] and waiting[0]["ready_at"] == 1_800_003_600)

    _log("EntryUsed", {"account": WALLET, "id": queued["id"]}, "0xbb")
    check("EntryUsed: it ran", db.get_waiting_guard_entries(CHAIN, WALLET) == []
          and db.get_guard_entry(CHAIN, queued["id"])["status"] == "used")
    _log("EntryUsed", {"account": WALLET, "id": queued["id"]}, "0xbb")
    check("a replayed EntryUsed changes nothing", db.get_guard_entry(CHAIN, queued["id"])["status"] == "used")

    again = {**queued, "readyAt": 1_800_100_000}
    _log("Queued", again, "0xcc")
    check("the same call queued again waits again, as a new row",
          [e["ready_at"] for e in db.get_waiting_guard_entries(CHAIN, WALLET)] == [1_800_100_000])
    _log("Cancelled", {"account": WALLET, "id": queued["id"], "by": og.KIND_PASSKEY}, "0xdd")
    check("Cancelled: it is gone", db.get_waiting_guard_entries(CHAIN, WALLET) == []
          and db.get_guard_entry(CHAIN, queued["id"])["status"] == "cancelled")

    approved = {**queued, "id": "0x" + "04" * 32, "data": "0x1234", "readyAt": 1_800_150_000}
    _log("Queued", approved, "0xd1")
    _log("Approved", {"account": WALLET, "target": TARGET, "data": "0x9999", "by": og.KIND_PASSKEY}, "0xd2")
    check("an approval of another call leaves a queued change waiting",
          [e["id"] for e in db.get_waiting_guard_entries(CHAIN, WALLET)] == [approved["id"]])
    _log("Approved", {"account": WALLET, "target": TARGET, "data": "0x1234", "by": og.KIND_PASSKEY}, "0xd3")
    _log("EntryUsed", {"account": WALLET, "id": approved["id"]}, "0xd3", index=1)
    check("an approval that ran the queued call itself uses the copy up on chain (EntryUsed): no longer offered",
          db.get_waiting_guard_entries(CHAIN, WALLET) == [] and db.get_guard_entry(CHAIN, approved["id"])["status"] == "used")
    check("the record knows both happened in one transaction",
          db.guard_tx_has_event(CHAIN, "0xd3", WALLET, "Approved") and not db.guard_tx_has_event(CHAIN, "0xbb", WALLET, "Approved"))

    other = {**queued, "id": "0x" + "02" * 32, "readyAt": 1_800_200_000}
    _log("Queued", other, "0xee", block=11)
    _log("Queued", {**other, "id": "0x" + "03" * 32}, "0xee", index=1, block=11)
    _log("Frozen", {"account": WALLET, "by": og.KIND_GUARDIAN, "epoch": 1}, "0xff", block=12)
    check("a freeze voids everything waiting", db.get_waiting_guard_entries(CHAIN, WALLET) == []
          and db.get_guard_entry(CHAIN, "0x" + "03" * 32)["status"] == "void")
    events = db.get_guard_events(CHAIN, WALLET)
    check("every event is kept, newest first", [e["event"] for e in events][:2] == ["Frozen", "Queued"])
    check("unnotified until told", len(db.get_unnotified_guard_events(CHAIN)) == len(events))


# ── 5. Telling the owner ────────────────────────────────────────────────────────


class _FakeFunctions:
    def OWNER_GUARD(self):
        return SimpleNamespace(call=lambda: GUARD)

    def owner(self):
        return SimpleNamespace(call=lambda: _FakeFunctions.current_owner)


_FakeFunctions.current_owner = NEW_OWNER


class _FakeEth:
    def contract(self, address=None, abi=None):
        return SimpleNamespace(address=address, functions=_FakeFunctions(),
                               decode_function_input=lambda data: (_ for _ in ()).throw(ValueError("no ABI here")))


def test_notify():
    print("\n[5] Telling the owner: once per event, with the link to act on it")
    w3 = SimpleNamespace(eth=_FakeEth())
    told: list[tuple[int, int, str]] = []
    count = guard_watch.notify(w3, CHAIN, lambda user_id, chain_id, text: told.append((user_id, chain_id, text)))
    check("every recorded event is marked told", count >= 5 and db.get_unnotified_guard_events(CHAIN) == [])
    queued_text = next((t for _, _, t in told if "is waiting" in t), "")
    check("a queued change: what it does, when it can run, and the cancel link",
          "can run from" in queued_text and f"/guard?chain={CHAIN}&wallet={WALLET}&entry=0x" in queued_text)
    check("a freeze says who did it", any("frozen, by your guardian" in t for _, _, t in told))
    check("only the wallet's own account is told", {u for u, _, _ in told} == {1})
    check("an approval that used up a queued copy is told once, as the approval, not again as a waiting change",
          sum("A waiting change ran" in t for _, _, t in told) == 1 and any("ran at once, approved by" in t for _, _, t in told))
    check("told again: nothing", guard_watch.notify(w3, CHAIN, lambda *a: told.append(a)) == 0)

    _log("NoWaitWithdrawal", {"account": WALLET, "token": og.ZERO_ADDRESS, "amount": 10**17, "remaining": 9 * 10**17}, "0x99")
    told.clear()
    guard_watch.notify(w3, CHAIN, lambda user_id, chain_id, text: told.append((user_id, chain_id, text)))
    check("a no-wait withdrawal: how much, how much more, and the freeze link",
          told and "0.1 ETH left your wallet with no wait" in told[0][2] and "0.9 more" in told[0][2] and "do=freeze" in told[0][2])


# ── 6. A recovery ───────────────────────────────────────────────────────────────


def test_recovery():
    print("\n[6] A recovery: the account follows the wallet to its new owner, with the new owner's consent")
    key = Account.create()
    new_owner = key.address
    now = int(time.time())

    # The consent: what it says, and who signed it.
    message = og.recovery_consent_message("mitfah.com", CHAIN, WALLET.lower(), new_owner.lower(), 7, now)
    check("the consent names the new owner, the wallet, the chain, the account and the site",
          all(part in message for part in (new_owner, WALLET, f"chain {CHAIN}", "account 7", "Site: mitfah.com", f"Issued at: {now}")))
    check("and says the account's passkeys still reach it", "passkeys, contacts and Telegram link stay with it" in message)
    signed = "0x" + Account.sign_message(encode_defunct(text=message), key.key).signature.hex().removeprefix("0x")
    check("signed by the new owner key: its address comes back", og.consent_signer(message, signed) == new_owner)
    low_v = signed[:-2] + format(int(signed[-2:], 16) - 27, "02x")
    check("a v of 0/1 reads the same", og.consent_signer(message, low_v) == new_owner)
    check("over another message: another address", og.consent_signer(message.replace("account 7", "account 8"), signed) != new_owner)
    check("not a signature: nobody", og.consent_signer(message, "0x1234") is None)

    user_id = db.create_user(owner_addr=OWNER)
    wallet = to_checksum_address("0x" + "e5" * 20)
    db.save_wallet_address(user_id, CHAIN, wallet)
    db.save_refresh_token("hash-of-a-session", user_id, int(time.time()) + 3600)
    # What a thief signed in with the old owner key could have left behind: a connected AI app, a
    # personal access token, and an app's code approved but not yet exchanged.
    app_link = db.create_mcp_connection(user_id, "claude", "client-1", "read")
    db.save_mcp_token("hash-of-an-app-token", app_link, "access", "code-1", int(time.time()) + 3600)
    personal = db.create_personal_token(user_id, "laptop", "read", "hash-of-a-personal-token", int(time.time()) + 3600, 5)
    db.save_oauth_request({
        "id": "request-1", "app": "claude", "client_id": "client-1", "redirect_uri": "https://example.com/cb",
        "state": "s", "code_challenge": "c", "scope": "read", "resource": "https://mitfah.com/mcp", "binding_hash": "b",
        "created_at": now, "expires_at": now + 600,
    })
    db.approve_oauth_request("request-1", user_id, "hash-of-a-code", now + 600)
    bystander = db.create_user(owner_addr=to_checksum_address("0x" + "1b" * 20))
    bystander_link = db.create_mcp_connection(bystander, "claude", "client-2", "read")
    w3 = SimpleNamespace(eth=_FakeEth())
    mined = now + 60
    follow = lambda to=new_owner, at=mined, account=wallet: guard_watch.follow_recovery(w3, CHAIN, account, to, at)  # noqa: E731

    _FakeFunctions.current_owner = new_owner
    check("no consent from the new owner: nothing moves", follow() == [] and db.get_user_by_id(user_id)["owner_addr"] == OWNER)
    check("and nothing is signed out", db.get_refresh_token("hash-of-a-session")["revoked"] == 0
          and db.get_mcp_connection(app_link)["revoked_at"] is None)

    other = db.create_user(owner_addr=to_checksum_address("0x" + "18" * 20))
    db.save_recovery_claim(CHAIN, wallet, other, new_owner, now + 1800, now, signed)
    check("a consent to take over ANOTHER account: nothing moves", follow() == [])
    db.save_recovery_claim(CHAIN, to_checksum_address("0x" + "e8" * 20), user_id, new_owner, now + 1800, now, signed)
    check("a consent for another wallet: nothing moves", follow() == [])
    db.save_recovery_claim(CHAIN, wallet, user_id, to_checksum_address("0x" + "19" * 20), now + 1800, now, signed)
    check("a consent by another new owner: nothing moves", follow() == [])
    db.save_recovery_claim(CHAIN, wallet, user_id, new_owner, mined - 1, now, signed)
    check("a consent whose recovery ran out before this one mined: nothing moves", follow() == [])

    db.save_recovery_claim(CHAIN, wallet, user_id, new_owner, now + 1800, now, signed)
    _FakeFunctions.current_owner = OWNER
    check("not while the chain still says the old owner", follow() == [])

    _FakeFunctions.current_owner = new_owner
    moved = follow()
    check("with the new owner's consent, the account now signs in as the new owner",
          moved == [user_id] and db.get_user_by_id(user_id)["owner_addr"] == new_owner)
    check("the old owner address signs in to nothing", db.get_user_by_owner_addr(OWNER) is None)
    check("every session the account had is signed out", db.get_refresh_token("hash-of-a-session")["revoked"] == 1)
    check("every AI app connected to it is disconnected, its tokens with it",
          db.get_mcp_connection(app_link)["revoked_at"] is not None and db.get_mcp_token("hash-of-an-app-token")["revoked"] == 1)
    check("every personal access token is revoked",
          db.get_mcp_connection(personal)["revoked_at"] is not None
          and db.get_mcp_token("hash-of-a-personal-token")["revoked"] == 1 and db.get_mcp_connections(user_id) == [])
    check("a code it approved can no longer be exchanged", db.get_oauth_request("request-1")["status"] == "denied")
    check("another account's apps stay connected", db.get_mcp_connection(bystander_link)["revoked_at"] is None)
    recovered = {"event": "Recovered", "account": wallet, "tx_hash": "0x77",
                 "args": {"account": wallet, "newOwner": new_owner, "epoch": 1}}
    text = guard_watch.event_text(w3, CHAIN, user_id, recovered) or ""
    check("the recovery alert says what was signed out, and to check which Telegram chat is linked",
          "signed out" in text and "AI apps" in text and "access tokens" in text and "your own chat" in text, text)
    check("done twice: nothing more", follow() == [])

    # The block's time unknown: any consent for this wallet, account and new owner counts.
    late_owner = Account.create().address
    late_user = db.create_user(owner_addr=to_checksum_address("0x" + "1a" * 20))
    late_wallet = to_checksum_address("0x" + "e9" * 20)
    db.save_wallet_address(late_user, CHAIN, late_wallet)
    db.save_recovery_claim(CHAIN, late_wallet, late_user, late_owner, now - 10, now - 100, signed)
    _FakeFunctions.current_owner = late_owner
    check("the recovery's time unknown: its consent still counts",
          guard_watch.follow_recovery(w3, CHAIN, late_wallet, late_owner, None) == [late_user])

    # The new owner already has an account of its own: nothing moves, consent or not. Anyone holding
    # both second keys of a wallet can hand it to any address, so following it there would plant it
    # in a stranger's account, over the wallet that account holds on this network.
    third = to_checksum_address("0x" + "f6" * 20)
    holder = db.create_user(owner_addr=to_checksum_address("0x" + "17" * 20))
    db.save_wallet_address(holder, CHAIN, to_checksum_address("0x" + "e6" * 20))
    own = db.create_user(owner_addr=third)
    theirs = to_checksum_address("0x" + "e7" * 20)
    db.save_wallet_address(own, CHAIN, theirs)
    db.save_recovery_claim(CHAIN, to_checksum_address("0x" + "e6" * 20), holder, third, now + 1800, now, signed)
    _FakeFunctions.current_owner = third
    moved = follow(third, mined, to_checksum_address("0x" + "e6" * 20))
    check("recovered to an address with an account: nothing is attached to that account",
          moved == [] and db.get_wallet_holders(CHAIN, "0x" + "e6" * 20) == [holder])
    check("whose own wallet on this network stays its own", db.get_wallet_address(own, CHAIN) == theirs)
    check("and the recovering account keeps its address", db.get_user_by_id(holder)["owner_addr"] == to_checksum_address("0x" + "17" * 20))
    text = guard_watch.event_text(w3, CHAIN, holder, {**recovered, "account": "0x" + "e6" * 20,
                                                      "args": {"account": "0x" + "e6" * 20, "newOwner": third, "epoch": 1}}) or ""
    check("and its alert claims no sign-out", text.startswith("Your wallet now belongs to") and "signed out" not in text, text)
    _FakeFunctions.current_owner = NEW_OWNER


# ── 7. History ──────────────────────────────────────────────────────────────────


def test_history():
    print("\n[7] History: an approved call reads like the same call")
    abi = db.get_json("./out/SessionHandler.sol/SessionHandler.json")["abi"]
    w3 = Web3()
    wallet = w3.eth.contract(address=WALLET, abi=abi)
    pause = bytes.fromhex(wallet.encode_abi("pause")[2:])
    plain = tx_history.describe_wallet_tx(w3, 1, CHAIN, wallet, {"input": pause, "value": 0})
    approved = tx_history.describe_wallet_tx(
        w3, 1, CHAIN, wallet, {"input": og.attach_approval(pause, og.KIND_PASSKEY, bytes(300), 5), "value": 0}
    )
    check("the same words, and who approved it", plain == "Pause the wallet" and approved == "Pause the wallet (approved by your passkey)")
    transfer = bytes.fromhex(wallet.encode_abi("transferOwnership", [NEW_OWNER])[2:])
    check("handing the wallet over is said plainly",
          tx_history.describe_wallet_tx(w3, 1, CHAIN, wallet, {"input": transfer, "value": 0}).startswith("Hand the wallet to"))
    guard = og.guard_contract(w3, GUARD)
    wait = bytes.fromhex(guard.encode_abi("setWait", [WALLET, 2 * 86_400])[2:])
    check("a guard setting, by what it changes",
          tx_history.describe_guarded_call(w3, 1, CHAIN, wallet, GUARD, GUARD, wait) == "Make owner changes wait 2 days")
    queue = bytes.fromhex(guard.encode_abi("queue", [WALLET, WALLET, transfer])[2:])
    check("a queued change, by the change",
          tx_history.describe_guard_tx(w3, 1, CHAIN, wallet, GUARD, {"input": queue}).startswith("Queue: Hand the wallet to"))
    check("the no-wait share in words",
          tx_history.describe_share(1000) == "your owner key alone may withdraw 10% of each token a day"
          and tx_history.describe_share(0) == "every withdrawal waits" and tx_history.describe_share(250).startswith("your owner key alone may withdraw 2.5%"))


# ── 8. What an owner's execute does, by its call type ──────────────────────────


class _DecimalsAsked:
    """A chain stand-in whose every token says it has 6 decimals, and that notes who asked."""

    def __init__(self):
        self.asked: list[str] = []
        self.eth = self

    def contract(self, address=None, abi=None):
        def decimals():
            self.asked.append(address)
            return SimpleNamespace(call=lambda: 6)
        return SimpleNamespace(address=address, functions=SimpleNamespace(decimals=decimals))


def test_execute_call_types():
    print("\n[8] An owner's execute, described by its call type: single, batch, delegatecall")
    abi = db.get_json("./out/SessionHandler.sol/SessionHandler.json")["abi"]
    wallet = Web3().eth.contract(address=WALLET, abi=abi)
    chain = _DecimalsAsked()
    token = to_checksum_address("0x" + "e1" * 20)
    transfer = bytes.fromhex("a9059cbb") + abi_encode(["address", "uint256"], [TARGET, 5_000_000])
    single, batch, delegate = bytes(32), b"\x01" + bytes(31), b"\xff" + bytes(31)

    def execute(mode: bytes, execution: bytes) -> bytes:
        return bytes.fromhex(wallet.encode_abi("execute", [mode, execution])[2:])

    def guarded(data: bytes) -> str:
        return tx_history.describe_guarded_call(chain, 1, CHAIN, wallet, GUARD, WALLET, data)

    sends = execute(single, bytes.fromhex(token[2:]) + bytes(32) + transfer)
    check("a single call: described as it is, an unknown token's amount in raw units",
          guarded(sends) == f"Send 5000000 units of {token[:6]}…{token[-4:]} from the wallet to {TARGET[:6]}…{TARGET[-4:]}",
          guarded(sends))
    check("and the token was never asked its decimals", chain.asked == [])
    history = tx_history.describe_wallet_tx(chain, 1, CHAIN, wallet, {"input": sends, "value": 0})
    check("History, of the user's own transaction, still asks it", history.startswith("Send 5 ") and chain.asked == [token], history)

    disguised = execute(delegate, bytes.fromhex(token[2:]) + transfer)
    text = guarded(disguised)
    check("a delegatecall dressed as a transfer: a plain warning, never \"Send\"",
          text == f"Let {token[:6]}…{token[-4:]} run any code as your wallet: it could take everything in it", text)

    calls = [(token, 0, transfer), (TARGET, 10**18, b"")]
    text = guarded(execute(batch, abi_encode(["(address,uint256,bytes)[]"], [calls])))
    check("a batch: every call listed",
          text.startswith("Make your wallet run 2 calls at once: 1) Send 5000000 units of ")
          and "; 2) Send 1 ETH from the wallet to " in text, text)
    text = guarded(execute(batch, abi_encode(["(address,uint256,bytes)[]"], [[(TARGET, 1, b"")] * 11])))
    check("a batch too long to list: how many, none of them", text == "Make your wallet run 11 calls at once, too many to list here", text)
    check("a batch that can't be read: not said to fail",
          guarded(execute(batch, b"\x01" * 7)) == "Make your wallet run a batch of calls Mitfah can't read")
    check("a call type the wallet doesn't run: said to fail",
          guarded(execute(b"\xfe" + bytes(31), bytes(60))).endswith("(it will fail)"))


if __name__ == "__main__":
    db.create_user(owner_addr=to_checksum_address("0x" + "99" * 20))   # user 1, who holds WALLET
    db.save_wallet_address(1, CHAIN, WALLET)
    test_footer()
    test_digests()
    test_refusals()
    test_record()
    test_notify()
    test_recovery()
    test_history()
    test_execute_call_types()
    os.unlink(_tmp_db.name)
    finish("All owner-key protection checks passed.")
