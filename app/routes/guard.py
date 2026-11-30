"""
Owner-key protection in the web app's API (OwnerGuard; owner_guard.py has the rules).

A wallet deployed with protection holds its owner key back: an owner change that could move money
or loosen a limit waits, or runs at once with a second key's approval. These routes are the second
half of that, beside the owner actions themselves (which answer with a `guard` block when the guard
holds them back, routes/owner_tx.py):

  GET  /api/wallet/{chain_id}/guard        the settings, what is waiting, and what happened lately
  POST /api/wallet/guard/prepare           the owner's guard transactions: queue a change, the
                                           settings, unfreeze, ask to turn protection off, ...
  POST /api/wallet/guard/sign/options      what a second key signs, and the passkey's challenge:
                                           approve an owner call, cancel a change, freeze, recover
  POST /api/wallet/guard/approval/attach   a second key's signature on the end of the owner's call:
                                           the transaction that runs it now
  POST /api/wallet/guard/signed/prepare    a second key's cancel or freeze, for any wallet to send
  POST /api/wallet/guard/recover/prepare   the guardian's recovery transaction, with the passkey's half
                                           and the new owner's consent
  POST /api/wallet/guard/confirm           waits for a guard transaction and records what it did

A passkey's signature here is checked like any other (routes.passkeys.verify_assertion) against a
challenge this server works out from the request itself: the EIP-712 digest the guard will check.
Nothing is stored between the two calls -- the guard makes each signature single-use, and its
deadline (owner_guard.SIGNATURE_TTL_SECS) ends it.

A recovery also takes the NEW owner's word, which only Mitfah asks for: after it, the account signs
in as the new owner, so the new owner key signs that it takes the account over
(owner_guard.recovery_consent_message), and recover/prepare keeps that as a claim. Without a claim
the account doesn't move (guard_watch.follow_recovery), so two second keys can't pull a stranger's
address into an account they still reach.

The cancel and the freeze are second-key actions: they need no owner key, so they need no owner
address either -- a user whose owner key is lost signs in with a passkey and uses them. Any wallet
can send them, since the signature is what the guard checks: a user whose owner address a thief
emptied sends them from another wallet with a little gas. Mitfah sends nothing and pays no gas.
Both only ever make the wallet safer.
"""
import time

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field
from web3 import Web3
from web3.exceptions import TimeExhausted, TransactionNotFound
from webauthn.helpers import bytes_to_base64url, parse_authentication_credential_json

import agents
import guard_watch
import passkey
import recurring
import tx_history
from auth import get_current_user
from db import (
    get_guard_events,
    get_passkeys,
    get_user_by_id,
    get_user_by_owner_addr,
    get_waiting_guard_entries,
    get_wallet_address,
    save_recovery_claim,
)
from owner_guard import (
    BPS,
    CONSENT_MAX_SKEW_SECS,
    KIND_GUARDIAN,
    KIND_NAMES,
    KIND_PASSKEY,
    MAX_WAIT_SECS,
    MIN_WAIT_SECS,
    OFF,
    READY_FOR_SECS,
    SIGNATURE_TTL_SECS,
    TURN_OFF_DELAY_SECS,
    ZERO_ADDRESS,
    approve_message,
    attach_approval,
    cancel_message,
    consent_signer,
    entry_id,
    freeze_message,
    guard_of,
    read_protection,
    recover_message,
    recovery_consent_message,
    typed_data,
    typed_digest,
)
from parallel import read_all
from redact import redact
from routes.deps import (
    CONFIRM_POLL_TIMEOUT_SECS,
    _failed_tx_detail,
    _load_wallet_for_chain,
    _require_owner,
    _resolve_chain,
    _revert_reason,
    _to_json_tx,
    _tx_seen,
    logger,
)
from routes.owner_tx import _prepare_owner_tx, prepare_raw_owner_tx, raw_owner_tx
from routes.passkeys import verify_assertion
from userop import read_sessions

router = APIRouter()


class GuardPrepareRequest(BaseModel):
    """Body of POST /api/wallet/guard/prepare: one of the owner's own guard transactions."""

    chain_id: int
    action: str = Field(pattern="^(queue|run|set_guardian|set_wait|set_no_wait|unfreeze|request_turn_off|cancel_turn_off|turn_off)$")
    # queue / run: the plain call to wait for (or, once ready, to run), and the contract that runs
    # it (the wallet, one of its modules, or the guard itself), as a guard block or a waiting entry
    # named them.
    target: str | None = None
    data: str | None = Field(default=None, pattern=r"^0x([0-9a-fA-F]{2})*$")
    # set_guardian: the new guardian; null for none (the wallet's passkeys are then its only second keys).
    guardian: str | None = None
    wait_secs: int | None = Field(default=None, ge=MIN_WAIT_SECS, le=MAX_WAIT_SECS)
    no_wait_bps: int | None = Field(default=None, ge=0, le=BPS)


class SignOptionsRequest(BaseModel):
    """Body of POST /api/wallet/guard/sign/options."""

    chain_id: int
    purpose: str = Field(pattern="^(approve|cancel|freeze|recover)$")
    # approve: the owner's plain call, as a guard block named it.
    target: str | None = None
    data: str | None = Field(default=None, pattern=r"^0x([0-9a-fA-F]{2})*$")
    # cancel: the change to cancel.
    entry_id: str | None = Field(default=None, pattern=r"^0x[0-9a-fA-F]{64}$")
    # recover: who the wallet goes to.
    new_owner: str | None = None


class SignedRequest(SignOptionsRequest):
    """A second key's answer to sign/options: the request again, its deadline, and the signature."""

    deadline: int = Field(gt=0)
    # A passkey's AuthenticationResponseJSON, as navigator.credentials.get() returned it...
    credential: dict | None = None
    # ...or the guardian's 65-byte EIP-712 signature (eth_signTypedData_v4), 0x hex.
    signature: str | None = Field(default=None, pattern=r"^0x[0-9a-fA-F]+$")


class RecoverRequest(SignedRequest):
    """Body of POST /api/wallet/guard/recover/prepare: the passkey's answer, and the new owner's consent."""

    # The new owner key's personal_sign of sign/options' `consent.message`, 0x hex...
    consent_signature: str = Field(pattern=r"^0x[0-9a-fA-F]+$")
    # ...and the date in it (`consent.issued_at`), from which the message is written out again.
    consent_issued_at: int = Field(gt=0)


class SignedSendRequest(SignedRequest):
    """Body of POST /api/wallet/guard/signed/prepare: a signed cancel or freeze, and who sends it."""

    # The address that sends the transaction and pays its gas: the wallet the browser has connected.
    sender: str


class GuardConfirmRequest(BaseModel):
    """Body of POST /api/wallet/guard/confirm."""

    chain_id: int
    tx_hash: str


# ── Shared ────────────────────────────────────────────────────────────────────


def _guard_or_400(w3: Web3, wallet):
    """The wallet's guard, or 400 for a wallet from before owner-key protection."""
    guard = guard_of(w3, wallet)
    if guard is None:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "This wallet was made before theft protection, so it has none."
        )
    return guard


def _address(value: str | None, what: str) -> str:
    if not value:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Say which {what}.")
    try:
        return Web3.to_checksum_address(value)
    except ValueError:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Not a valid address: {value}")


def _call_data(value: str | None) -> bytes:
    if not value or len(value) < 10:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Say which call (data).")
    return bytes.fromhex(value[2:])


def _owner_targets(w3: Web3, chain_id: int, wallet, guard) -> set[str]:
    """
    The contracts an owner change of this wallet can run on: the wallet, its guard, and the modules
    that ask the guard (its AgentModule and RecurringPaymentModule). Queueing or approving a call to
    anything else is refused: nothing else would ever use the entry, and this API builds owner
    transactions for the user's wallet, not for any contract a request names.
    """
    targets = {wallet.address, guard.address}
    for module in (agents.module_for_wallet(w3, wallet), recurring.module_for_wallet(w3, chain_id, wallet)):
        if module is not None:
            targets.add(module.address)
    return targets


def _runs_on(w3: Web3, chain_id: int, wallet, guard, targets: set[str]) -> dict[str, str]:
    """
    What each of `targets` is to this wallet: "wallet", "guard", "agents" or "recurring". The modules
    are read only when a target is neither the wallet nor its guard (two RPC reads otherwise saved).
    """
    named = {wallet.address: "wallet", guard.address: "guard"}
    if targets - named.keys():
        for name, module in (
            ("agents", agents.module_for_wallet(w3, wallet)),
            ("recurring", recurring.module_for_wallet(w3, chain_id, wallet)),
        ):
            if module is not None:
                named[module.address] = name
    return named


def _deadline(w3: Web3) -> int:
    """
    The deadline a signature asked for now carries: SIGNATURE_TTL_SECS from the LATER of this
    server's clock and the chain's, since the guard compares it with the time the transaction mines.
    """
    return max(int(time.time()), w3.eth.get_block("latest")["timestamp"]) + SIGNATURE_TTL_SECS


def _live_passkeys(user_id: int, wallet) -> list[dict]:
    """The account's passkeys the wallet approves right now: the ones that can be a second key."""
    now = int(time.time())
    live = {s.key_id for s in read_sessions(wallet) if s.active(now)}
    return [row for row in get_passkeys(user_id) if row["key_id"] in live]


def _typed(w3: Web3, chain_id: int, wallet, guard, req: SignOptionsRequest, deadline: int) -> dict:
    """The typed data `req` asks a second key to sign, with `deadline`, read against the guard's state."""
    account = wallet.address
    if req.purpose == "approve":
        target = _address(req.target, "contract the call runs on")
        data = _call_data(req.data)
        if target not in _owner_targets(w3, chain_id, wallet, guard):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "That call doesn't run on your wallet or its modules.")
        return typed_data(chain_id, guard.address, "Approve", approve_message(account, target, data, deadline))
    if req.purpose == "cancel":
        if not req.entry_id:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Say which change to cancel (entry_id).")
        entry_account, ready_at = guard.functions.entryOf(req.entry_id).call()
        if Web3.to_checksum_address(entry_account) != account:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "Nothing is waiting under that id on this wallet: it ran, was cancelled, or was never queued."
            )
        return typed_data(chain_id, guard.address, "Cancel", cancel_message(req.entry_id, int(ready_at), deadline))
    protection = read_protection(guard, account)
    if not protection.on:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Theft protection is off on this wallet.")
    if req.purpose == "freeze":
        return typed_data(chain_id, guard.address, "Freeze", freeze_message(account, protection.epoch, deadline))
    new_owner = _address(req.new_owner, "address the wallet should go to")
    if new_owner in (account, protection.guardian) or int(new_owner, 16) == 0:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "The new owner can't be the wallet itself or its guardian."
        )
    if protection.guardian is None:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Recovering a wallet takes its guardian and a passkey, and this wallet has no guardian."
        )
    return typed_data(chain_id, guard.address, "Recover", recover_message(account, new_owner, protection.epoch, deadline))


def _new_owner_free(user_id: int, new_owner: str):
    """
    400 when `new_owner` already signs in to another Mitfah account: the recovery would still stand on
    chain, but this account couldn't move to that address (two accounts can't sign in as one), and
    would stay with the old owner address -- the thief's, perhaps. Better to choose a fresh address.
    """
    other = get_user_by_owner_addr(new_owner)
    if other is not None and other["id"] != user_id:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "That address already signs in to another Mitfah account, so your account can't move to it. "
            "Choose a new address only you hold.",
        )


def _consent_message(user_id: int, chain_id: int, account: str, new_owner: str, issued_at: int) -> str:
    return recovery_consent_message(passkey.rp_id(), chain_id, account, new_owner, user_id, issued_at)


def _check_consent(user_id: int, chain_id: int, account: str, req: RecoverRequest):
    """
    400 unless the new owner key signed the consent sign/options gave out, recently. The message is
    written out again from the request, so the signature can only be over this wallet, this account
    and this new owner.
    """
    now = int(time.time())
    if not now - SIGNATURE_TTL_SECS <= req.consent_issued_at <= now + CONSENT_MAX_SKEW_SECS:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "The new owner's signature is too old, or its date is wrong. Sign it again."
        )
    new_owner = Web3.to_checksum_address(req.new_owner)
    message = _consent_message(user_id, chain_id, account, new_owner, req.consent_issued_at)
    signer = consent_signer(message, req.consent_signature)
    if signer is None or signer != new_owner:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "The new owner's signature doesn't check out: sign it with the new owner address itself.",
        )


def _second_key(user_id: int, req: SignedRequest, digest: bytes) -> tuple[int, bytes]:
    """
    (kind, signature) from a signed request: a passkey's answer checked and packed as the wallet
    reads it, or the guardian's signature as given (the guard checks it, ECDSA or ERC-1271).

    @raises HTTPException 400 for neither or both, an answer that can't be read or is for another
            challenge; 401 for a passkey that isn't this account's or fails the check.
    """
    if (req.credential is None) == (req.signature is None):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Send a passkey's answer or the guardian's signature.")
    if req.signature is not None:
        signature = bytes.fromhex(req.signature[2:])
        if len(signature) < 65:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "That isn't a whole signature.")
        return KIND_GUARDIAN, signature
    expected = bytes_to_base64url(digest)
    row = verify_assertion(
        req.credential,
        lambda challenge: challenge == expected,
        expired="That answer is for a different request, or this one changed. Ask again.",
        unknown="That passkey isn't one of yours.",
        user_id=user_id,
    )
    response = parse_authentication_credential_json(req.credential).response
    try:
        signature = passkey.contract_signature(
            bytes.fromhex(row["qx"][2:]), bytes.fromhex(row["qy"][2:]), digest,
            bytes(response.authenticator_data), bytes(response.client_data_json), bytes(response.signature),
        )
    except passkey.PasskeyError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    if not passkey.verify_like_contract(digest, signature):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "The wallet couldn't check that approval. Try again.")
    return KIND_PASSKEY, signature


def _simulate(w3: Web3, sender: str, to: str, data: bytes):
    """eth_call from `sender`, or 400 with the reason it would fail."""
    try:
        w3.eth.call({"from": sender, "to": to, "data": "0x" + data.hex()})
    except Exception as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"This transaction would fail: {_revert_reason(e)}")


# ── The state ─────────────────────────────────────────────────────────────────


def guard_state(w3: Web3, user_id: int, chain_id: int, wallet) -> dict:
    """
    GET /api/wallet/{chain_id}/guard's answer: the wallet's settings, the changes waiting on it, and
    its latest guard events, each in words.

    What is waiting comes from Mitfah's record (the guard lists nothing; guard_watch keeps the record)
    and is checked against the chain: a change of an epoch that has ended, or no longer on the guard
    (it ran or was cancelled), or past its 7 days, isn't shown.
    """
    guard = guard_of(w3, wallet)
    limits = {
        "min_wait_secs": MIN_WAIT_SECS, "max_wait_secs": MAX_WAIT_SECS, "ready_for_secs": READY_FOR_SECS,
        "turn_off_delay_secs": TURN_OFF_DELAY_SECS, "bps": BPS,
    }
    if guard is None:
        return {"available": False, "guard": None, "protection": OFF.as_json(), "turn_off_at": 0,
                "entries": [], "events": [], "limits": limits}
    state = read_all({
        "protection": lambda: read_protection(guard, wallet.address),
        "turn_off_at": guard.functions.turnOffAt(wallet.address).call,
        "now": lambda: w3.eth.get_block("latest")["timestamp"],
    })
    protection, now = state["protection"], state["now"]

    candidates = []
    for row in get_waiting_guard_entries(chain_id, wallet.address):
        data = bytes.fromhex(row["data"][2:])
        if entry_id(wallet.address, row["target"], data, protection.epoch) != row["id"]:
            continue   # queued in an epoch a freeze, an unfreeze or a recovery ended
        if now > row["ready_at"] + READY_FOR_SECS:
            continue
        candidates.append((row, data))
    on_chain = read_all({row["id"]: guard.functions.entryOf(row["id"]).call for row, _ in candidates})
    runs_on = _runs_on(w3, chain_id, wallet, guard, {row["target"] for row, _ in candidates})
    entries = []
    for row, data in candidates:
        entry_account, ready_at = on_chain[row["id"]]
        if int(entry_account, 16) == 0 or int(ready_at) != row["ready_at"]:
            continue   # it ran or was cancelled, and the record hasn't caught up
        entries.append({
            "id": row["id"],
            "target": row["target"],
            # Which contract runs it, so the web app confirms its Run where that contract's calls are
            # confirmed: "wallet", "guard" (a guard setting), "agents" or "recurring" (a module).
            "runs_on": runs_on.get(row["target"], "wallet"),
            "data": row["data"],
            "description": tx_history.describe_guarded_call(
                w3, user_id, chain_id, wallet, guard.address, row["target"], data
            ),
            "queued_tx": row["queued_tx"],
            "queued_at": row["queued_at"],
            "ready_at": row["ready_at"],
            "expires_at": row["ready_at"] + READY_FOR_SECS,
            "ready": now >= row["ready_at"],
            "cancel_url": guard_watch.guard_link(chain_id, wallet.address, row["id"]),
        })

    events = []
    for event in get_guard_events(chain_id, wallet.address, limit=10):
        try:
            text = guard_watch.event_text(w3, chain_id, user_id, event)
        except Exception as e:  # noqa: BLE001 -- one event that can't be worded doesn't hide the rest
            logger.warning("Could not word guard event %s: %s", event["id"], redact(e))
            text = None
        events.append({
            "event": event["event"], "text": text, "tx_hash": event["tx_hash"], "mined_at": event["mined_at"],
            "block": event["block"],
        })

    return {
        "available": True,
        "guard": guard.address,
        "protection": protection.as_json(),
        "turn_off_at": int(state["turn_off_at"]),
        "entries": entries,
        "events": events,
        "limits": limits,
        "freeze_url": guard_watch.guard_link(chain_id, wallet.address, action="freeze"),
    }


@router.get("/api/wallet/{chain_id}/guard")
def get_guard(chain_id: int, user_id: int = Depends(get_current_user)):
    """
    The wallet's theft protection: its settings (off, or the wait, the no-wait share, the guardian,
    frozen), when a requested turn-off works (0 for none), the changes waiting with when each can run,
    which contract runs it (`runs_on`) and a link to cancel it, and the latest events in words.

    Not gated on the owner address: a user whose owner key is lost signs in with a passkey and still
    needs to see what is waiting, and cancel it.

    @raises HTTPException 404 if this account has no wallet on `chain_id`.
    """
    try:
        get_wallet_address(user_id, chain_id)
    except ValueError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"You have no wallet on chain {chain_id}.")
    w3, _ = _resolve_chain(chain_id)
    wallet = _load_wallet_for_chain(w3, user_id, chain_id)
    return guard_state(w3, user_id, chain_id, wallet)


# ── The owner's guard transactions ────────────────────────────────────────────


@router.post("/api/wallet/guard/prepare")
def prepare_guard(req: GuardPrepareRequest, user_id: int = Depends(get_current_user)):
    """
    Builds one of the owner's own guard transactions, simulated, for the browser to sign:

      queue             queue `data` on `target` to run once the wait is over (a guard block's
                        queue_tx is the same transaction, ready-made)
      run               run a waiting change once it's ready, from its own `target` and `data`
                        (GET /guard's entries list both): the owner's call itself, not a guard
                        transaction, so confirm it where the call is confirmed
      set_guardian      change the guardian, or have none
      set_wait          change the wait
      set_no_wait       change the no-wait share, in basis points (100 = 1%)
      unfreeze          unfreeze the wallet: only with a second key's approval
      request_turn_off  ask to turn protection off: it works 30 days later, on the owner key alone
      cancel_turn_off   call that request off: only with a second key's approval
      turn_off          turn protection off: at once with a second key's approval, or alone once a
                        request is ready

    The settings, unfreezing, calling a turn-off off and turning off are themselves held back like
    any owner change, so they can answer with a `guard` block (routes/owner_tx.py) instead of a `tx`.

    @return  {"tx"} or {"tx": None, "guard": {...}}, plus "action"; confirm at /api/wallet/guard/confirm
             (a "run" where its call is confirmed: /api/wallet/tx/confirm for the wallet, ...).
    """
    owner = _require_owner(user_id)
    guardian = None
    if req.action == "set_guardian" and req.guardian:
        guardian = _address(req.guardian, "guardian")
        if guardian == owner:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Your guardian can't be your owner address: it has to be a key the owner key's thief wouldn't have.",
            )
    if req.action == "set_wait" and req.wait_secs is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Say how long changes should wait (wait_secs).")
    if req.action == "set_no_wait" and req.no_wait_bps is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Say the no-wait share (no_wait_bps).")

    w3, _ = _resolve_chain(req.chain_id)
    wallet = _load_wallet_for_chain(w3, user_id, req.chain_id)
    guard = _guard_or_400(w3, wallet)
    account = wallet.address
    functions = guard.functions
    if req.action in ("queue", "run"):
        target = _address(req.target, "contract the call runs on")
        data = _call_data(req.data)
        if target not in _owner_targets(w3, req.chain_id, wallet, guard):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "That call doesn't run on your wallet or its modules.")
        if req.action == "run":
            return {**prepare_raw_owner_tx(w3, owner, target, data, req.chain_id, account), "action": "run"}
        if read_protection(guard, account).frozen:
            # Said here: the guard's own refusal would read as "get an approval", and queueing takes none.
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Your wallet is frozen, so nothing can be queued. Run the change itself with a passkey's or your "
                "guardian's approval, or unfreeze first.",
            )
        fn = functions.queue(account, target, data)
    elif req.action == "set_guardian":
        fn = functions.setGuardian(account, guardian or ZERO_ADDRESS)
    elif req.action == "set_wait":
        fn = functions.setWait(account, req.wait_secs)
    elif req.action == "set_no_wait":
        fn = functions.setNoWaitBps(account, req.no_wait_bps)
    elif req.action == "unfreeze":
        fn = functions.unfreeze(account)
    elif req.action == "request_turn_off":
        fn = functions.requestTurnOff(account)
    elif req.action == "cancel_turn_off":
        fn = functions.cancelTurnOff(account)
    else:
        fn = functions.turnOff(account)
    return {**_prepare_owner_tx(w3, owner, fn, req.chain_id, account), "action": req.action}


# ── Second keys ───────────────────────────────────────────────────────────────


@router.post("/api/wallet/guard/sign/options")
def sign_options(req: SignOptionsRequest, user_id: int = Depends(get_current_user)):
    """
    What a second key signs for `purpose`, and the passkey's challenge for it:

      approve  the owner's call `data` on `target`, so it runs now (then approval/attach)
      cancel   the change waiting under `entry_id` (then signed/prepare)
      freeze   the wallet (then signed/prepare)
      recover  handing the wallet to `new_owner`: the passkey's half; the guardian sends it
               (then recover/prepare)

    `typed_data` is for the guardian's own wallet (eth_signTypedData_v4); `passkey` is the options
    for navigator.credentials.get(), its challenge the same digest, or null when none of the
    account's passkeys is approved on this wallet. Both carry `deadline`, which the answer repeats.

    For a recovery, `consent` is what the NEW owner key signs first (personal_sign), before the
    passkey: that it takes over this account. Good for SIGNATURE_TTL_SECS from `issued_at`, which
    recover/prepare repeats. Null for the other purposes.

    @return  {"purpose", "deadline", "digest", "typed_data", "guardian", "passkey",
              "consent": {"message", "issued_at"} | null}.
    """
    w3, _ = _resolve_chain(req.chain_id)
    wallet = _load_wallet_for_chain(w3, user_id, req.chain_id)
    guard = _guard_or_400(w3, wallet)
    deadline = _deadline(w3)
    typed = _typed(w3, req.chain_id, wallet, guard, req, deadline)
    consent = None
    if req.purpose == "recover":
        new_owner = Web3.to_checksum_address(req.new_owner)
        _new_owner_free(user_id, new_owner)
        issued_at = int(time.time())
        consent = {
            "message": _consent_message(user_id, req.chain_id, wallet.address, new_owner, issued_at),
            "issued_at": issued_at,
        }
    digest = typed_digest(typed)
    live = _live_passkeys(user_id, wallet)
    options = None
    if live:
        options = {
            "challenge": bytes_to_base64url(digest),
            "rp_id": passkey.rp_id(),
            "allow_credentials": [{"type": "public-key", "id": row["credential_id"]} for row in live],
            "user_verification": "required",
            "timeout_ms": passkey.WEBAUTHN_TIMEOUT_MS,
        }
    return {
        "purpose": req.purpose,
        "deadline": deadline,
        "digest": "0x" + digest.hex(),
        "typed_data": typed,
        "guardian": read_protection(guard, wallet.address).guardian,
        "passkey": options,
        "consent": consent,
    }


@router.post("/api/wallet/guard/approval/attach")
def attach(req: SignedRequest, user_id: int = Depends(get_current_user)):
    """
    The owner's call with a second key's approval on the end: the transaction that runs it now, for
    the owner's wallet to sign. Simulated first, so a signature the guard won't take -- the wrong key,
    one already used, a deadline past -- is said now, not after paying for it.

    Confirm it where the call itself is confirmed: /api/wallet/tx/confirm for the wallet,
    /api/wallet/agents/confirm or /api/wallet/recurring/confirm for a module, /api/wallet/guard/confirm
    for the guard's own settings.

    @return  {"tx", "approved_by": "passkey" | "guardian"}.
    """
    if req.purpose != "approve":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Only an approval is attached to the owner's call.")
    owner = _require_owner(user_id)
    w3, _ = _resolve_chain(req.chain_id)
    wallet = _load_wallet_for_chain(w3, user_id, req.chain_id)
    guard = _guard_or_400(w3, wallet)
    typed = _typed(w3, req.chain_id, wallet, guard, req, req.deadline)
    kind, signature = _second_key(user_id, req, typed_digest(typed))
    target = Web3.to_checksum_address(req.target)
    full = attach_approval(bytes.fromhex(req.data[2:]), kind, signature, req.deadline)
    _simulate(w3, owner, target, full)
    return {"tx": raw_owner_tx(w3, owner, target, full, req.chain_id), "approved_by": KIND_NAMES[kind]}


@router.post("/api/wallet/guard/signed/prepare")
def prepare_signed(req: SignedSendRequest, user_id: int = Depends(get_current_user)):
    """
    A second key's cancel or freeze -- cancelSigned / freezeSigned -- for `sender` to sign and send.
    The guard takes these from anyone, since the second key's signature is what it checks, so
    `sender` is whichever wallet the browser has connected, and it pays the gas. A user whose owner
    address a thief emptied sends it from another wallet with a little gas. Mitfah sends nothing.

    Either key's signature is taken: a passkey's answer, or the guardian's EIP-712 signature (a
    guardian can also just call cancel or freeze itself). Simulated from `sender` first, so a
    signature the guard won't take is said now, not after paying for it.

    @return  {"tx", "from": sender, "approval", "purpose"} -- the approval (kind || signature) too,
             for a sender who sends it some other way (a block explorer's Write Contract page).
             Confirm at /api/wallet/guard/confirm.
    """
    if req.purpose not in ("cancel", "freeze"):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "This builds a second key's cancel or freeze only.")
    sender = _address(req.sender, "wallet sends it (sender)")
    w3, _ = _resolve_chain(req.chain_id)
    wallet = _load_wallet_for_chain(w3, user_id, req.chain_id)
    guard = _guard_or_400(w3, wallet)
    typed = _typed(w3, req.chain_id, wallet, guard, req, req.deadline)
    kind, signature = _second_key(user_id, req, typed_digest(typed))
    approval = bytes([kind]) + signature
    if req.purpose == "cancel":
        fn = guard.functions.cancelSigned(req.entry_id, req.deadline, approval)
    else:
        # The guard would freeze a frozen wallet again, which changes nothing that matters (nothing
        # can be queued while frozen) and only costs the sender gas.
        if read_protection(guard, wallet.address).frozen:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "The wallet is already frozen.")
        fn = guard.functions.freezeSigned(wallet.address, req.deadline, approval)
    try:
        fn.call({"from": sender})
        tx = fn.build_transaction({"from": sender, "chainId": req.chain_id, "nonce": w3.eth.get_transaction_count(sender)})
    except Exception as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"This transaction would fail: {_revert_reason(e)}")
    return {"tx": _to_json_tx(tx), "from": sender, "approval": "0x" + approval.hex(), "purpose": req.purpose}


@router.post("/api/wallet/guard/recover/prepare")
def prepare_recover(req: RecoverRequest, user_id: int = Depends(get_current_user)):
    """
    The guardian's recovery transaction: recover(wallet, new_owner, deadline, the passkey's
    signature), from the guardian's address, for the guardian's wallet to sign and send. The passkey
    signs here (sign/options with purpose "recover"); the guardian is the second key that sends it.
    No owner key is needed, and the owner key can't stop it.

    The new owner key's consent comes too (sign/options' `consent`, signed first). It is checked and
    kept as a claim, once the recovery is known to work: after the recovery mines, the account signs
    in as the new owner only with that claim (guard_watch.follow_recovery). A new owner address that
    already signs in to another account is refused, since the account couldn't move there.

    @return  {"tx", "from": the guardian, "passkey_signature"} -- the signature too, for a guardian who
             sends it some other way (a block explorer's Write Contract page).
    """
    if req.purpose != "recover":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "This builds a recovery only.")
    if req.credential is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "A recovery takes a passkey's answer; the guardian sends it.")
    w3, _ = _resolve_chain(req.chain_id)
    wallet = _load_wallet_for_chain(w3, user_id, req.chain_id)
    guard = _guard_or_400(w3, wallet)
    typed = _typed(w3, req.chain_id, wallet, guard, req, req.deadline)
    new_owner = Web3.to_checksum_address(req.new_owner)
    _new_owner_free(user_id, new_owner)
    _check_consent(user_id, req.chain_id, wallet.address, req)
    _kind, signature = _second_key(user_id, req, typed_digest(typed))
    guardian = read_protection(guard, wallet.address).guardian
    fn = guard.functions.recover(wallet.address, new_owner, req.deadline, signature)
    try:
        fn.call({"from": guardian})
        tx = fn.build_transaction({"from": guardian, "chainId": req.chain_id, "nonce": w3.eth.get_transaction_count(guardian)})
    except Exception as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"This transaction would fail: {_revert_reason(e)}")
    save_recovery_claim(
        req.chain_id, wallet.address, user_id, new_owner, req.deadline, req.consent_issued_at, req.consent_signature
    )
    return {"tx": _to_json_tx(tx), "from": guardian, "passkey_signature": "0x" + signature.hex()}


# ── Confirming ────────────────────────────────────────────────────────────────


@router.post("/api/wallet/guard/confirm")
def confirm_guard(req: GuardConfirmRequest, response: Response, user_id: int = Depends(get_current_user)):
    """
    Waits for a transaction to the wallet's guard -- the owner's, the guardian's, or a second key's
    sent from any wallet -- records what it did to this wallet (the waiting changes, the History
    tab), and answers with the protection as it is now.

    Only a transaction to this wallet's guard that changed this wallet is accepted, so one user can't
    report another's hash and have it recorded as theirs. A recovery moves the account to the new
    owner (guard_watch.follow_recovery): `recovered` then says who to sign in as, and this session
    ends at its next refresh.

    Answers 202 while pending, like /api/wallet/tx/confirm.

    @return  {"status": "confirmed", "tx_hash", "recovered": new owner | null, "state": GET /api/wallet/{chain_id}/guard}.
    """
    w3, _ = _resolve_chain(req.chain_id)
    wallet = _load_wallet_for_chain(w3, user_id, req.chain_id)
    guard = _guard_or_400(w3, wallet)

    if not _tx_seen(w3, req.tx_hash):
        response.status_code = status.HTTP_202_ACCEPTED
        return {"status": "pending", "tx_hash": req.tx_hash, "seen": False}
    # The owner's own transaction is listed from the first poll, as the other confirms list theirs:
    # closing the page before it mines loses nothing. Anyone else's waits until it is proved to be
    # about this wallet.
    owner_addr = get_user_by_id(user_id)["owner_addr"]
    sender = _sender(w3, req.tx_hash)
    by_owner = bool(owner_addr) and sender == owner_addr
    try:
        receipt = w3.eth.wait_for_transaction_receipt(req.tx_hash, timeout=CONFIRM_POLL_TIMEOUT_SECS)
    except (TimeExhausted, TransactionNotFound):
        if by_owner:
            tx_history.record_guard_tx(w3, user_id, req.chain_id, wallet, guard.address, req.tx_hash, source="owner")
        response.status_code = status.HTTP_202_ACCEPTED
        return {"status": "pending", "tx_hash": req.tx_hash, "seen": True}

    if receipt["to"] is None or w3.to_checksum_address(receipt["to"]) != guard.address:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"Transaction {req.tx_hash} was not sent to your wallet's theft protection."
        )
    if receipt["status"] != 1:
        if by_owner:
            tx_history.record_guard_tx(w3, user_id, req.chain_id, wallet, guard.address, req.tx_hash, receipt)
        raise HTTPException(status.HTTP_400_BAD_REQUEST, _failed_tx_detail(w3, req.tx_hash, receipt, "That transaction"))
    events = guard_watch.decode_logs(guard, receipt["logs"])
    if not any(Web3.to_checksum_address(args["account"]) == wallet.address for _, args, _ in events):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"Transaction {req.tx_hash} didn't change this wallet's theft protection."
        )
    # Anyone else's -- the guardian's, or a second key's sent from another wallet -- is listed as the
    # theft protection's, as the keeper's watcher lists what it finds.
    tx_history.record_guard_tx(
        w3, user_id, req.chain_id, wallet, guard.address, req.tx_hash, receipt, source="owner" if by_owner else "guard"
    )
    guard_watch.record_receipt(w3, req.chain_id, guard, receipt, wallet.address)
    recovered = next(
        (args["newOwner"] for name, args, _ in events if name == "Recovered" and args["account"] == wallet.address),
        None,
    )
    try:
        state = guard_state(w3, user_id, req.chain_id, wallet)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 -- e.g. the wallet moved to another account by the recovery
        logger.warning("Could not read the guard state after %s: %s", req.tx_hash, redact(e))
        state = None
    return {"status": "confirmed", "tx_hash": req.tx_hash, "recovered": recovered, "state": state}


def _sender(w3: Web3, tx_hash: str) -> str | None:
    try:
        return Web3.to_checksum_address(w3.eth.get_transaction(tx_hash)["from"])
    except Exception:  # noqa: BLE001 -- recorded as seen on chain instead
        return None
