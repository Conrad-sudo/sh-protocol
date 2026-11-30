"""
Building an owner transaction for the browser to sign: simulated first, and -- on a wallet with
owner-key protection on -- answered with the ways forward when the guard says it can't run yet.

Every owner action (routes/owner.py, allowlist, agents, recurring, contacts, the guard's own settings
in routes/guard.py) goes through _prepare_owner_tx. With protection off the answer is the transaction,
as it always was. With protection on, an owner change the guard holds back comes back as a `guard`
block instead of a `tx`: what the guard said (it has to wait, it's queued but not ready, the wallet is
frozen, ...), the exact call it is about, and -- where waiting is an option -- the transaction that
queues it. The other way forward, running it now with a second key's approval attached, starts from
the same call at /api/wallet/guard/approval/* (routes/guard.py).
"""
import time

from fastapi import HTTPException, status
from web3 import Web3
from web3._utils.transactions import fill_transaction_defaults

from contract_errors import ERROR_SELECTORS
from db import get_json
from owner_guard import (
    READY_FOR_SECS,
    Refusal,
    ends_like_footer,
    guard_of,
    read_protection,
    refusal_of,
    revert_data,
)
from routes.deps import _revert_reason, _to_json_tx
from tx_history import describe_wait

WALLET_ABI_PATH = "./out/SessionHandler.sol/SessionHandler.json"

# What each refusal means for the owner, said once for every action.
_GUARD_MESSAGES = {
    "must_wait": (
        "Theft protection is on, so this change waits {wait} before it can run. Queue it now, or run it at once "
        "with a passkey's or your guardian's approval."
    ),
    "waiting": (
        "This change is queued and can run from {ready}. Come back then, or run it at once with a passkey's or "
        "your guardian's approval."
    ),
    "expired": (
        "This change was queued, but nobody ran it within 7 days of its wait ending, so it expired. Queue it "
        "again, or run it at once with a passkey's or your guardian's approval."
    ),
    "frozen": (
        "Your wallet is frozen, so nothing can be queued: this change runs only with a passkey's or your "
        "guardian's approval."
    ),
    "needs_approval": "Only your owner key together with a passkey or your guardian can do this.",
    "already_queued": "This exact change is already queued.",
    "no_turn_off_request": (
        "Turning theft protection off takes 30 days on your owner key alone: ask first, and it works from "
        "then. Or turn it off at once with a passkey's or your guardian's approval."
    ),
    "turn_off_not_ready": (
        "Theft protection can be turned off from {ready}, on your owner key alone. Or turn it off at once "
        "with a passkey's or your guardian's approval."
    ),
    "turn_off_expired": (
        "The request to turn theft protection off ran out (it works for 7 days once ready). Ask again, or "
        "turn it off at once with a passkey's or your guardian's approval."
    ),
    "turn_off_already_requested": "Turning theft protection off is already requested; it can be done from {ready}.",
}

# The refusals that still leave queueing as a way forward. A frozen wallet queues nothing.
_QUEUEABLE = ("must_wait", "expired")


def _when(at: int) -> str:
    return time.strftime("%d %b %Y, %H:%M UTC", time.gmtime(at))


def _build(w3: Web3, owner: str, fn, chain_id: int) -> dict:
    """The unsigned transaction for `fn`, from `owner`, with the owner's real nonce."""
    try:
        tx = fn.build_transaction({
            "from": owner,
            # The user's own wallet signs, so unlike the bot's path (where tx_sender hands out
            # nonces under a lock) the real nonce has to be here.
            "nonce": w3.eth.get_transaction_count(owner),
            "chainId": chain_id,
        })
    except Exception as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Could not build the transaction: {_revert_reason(e)}")
    return _to_json_tx(tx)


def _calldata(fn) -> bytes:
    """A bound contract function's calldata, as it will be sent."""
    return bytes.fromhex(fn._encode_transaction_data().removeprefix("0x"))


def guard_answer(
    w3: Web3, owner: str, target: str, data: bytes, chain_id: int, refusal: Refusal, account: str
) -> dict:
    """
    The answer to an owner action the guard holds back: no `tx`, and a `guard` block saying why and
    what the owner can do.

    `guard` carries the exact call (`target`, `data`) both ways forward start from: the queue
    transaction (`queue_tx`, already simulated) where waiting is possible, and the approval flow
    (routes/guard.py), which signs that same call with a second key and attaches the signature.

    @param target   The contract that runs the call: the wallet, a module, or the guard itself.
    @param data     The owner's plain calldata.
    @param account  The wallet whose owner is acting.
    """
    account = Web3.to_checksum_address(account)
    guard = guard_of(w3, w3.eth.contract(address=account, abi=get_json(WALLET_ABI_PATH)["abi"]))
    protection = read_protection(guard, account)
    target = Web3.to_checksum_address(target)
    data = bytes(data)

    message = _GUARD_MESSAGES.get(refusal.reason, "Theft protection holds this change back.").format(
        wait=describe_wait(protection.wait_secs) if protection.wait_secs else "a while",
        ready=_when(refusal.ready_at) if refusal.ready_at else "later",
    )
    queue_tx = None
    if refusal.reason in _QUEUEABLE and guard is not None:
        queue = guard.functions.queue(account, target, data)
        try:
            queue.call({"from": owner})
        except Exception as e:  # noqa: BLE001 -- said in the message; approving it still works
            message += f" (It can't be queued: {_revert_reason(e)})"
        else:
            queue_tx = _build(w3, owner, queue, chain_id)
    ready_at = refusal.ready_at if refusal.reason in ("waiting", "turn_off_not_ready", "turn_off_already_requested") else None
    return {
        "tx": None,
        "guard": {
            "reason": refusal.reason,
            "message": message,
            "account": account,
            "guard": guard.address if guard is not None else None,
            "target": target,
            "data": "0x" + data.hex(),
            "entry_id": refusal.entry,
            "wait_secs": protection.wait_secs,
            "ready_at": ready_at,
            # A ready change stays runnable this long before it expires and must be queued again.
            "ready_for_secs": READY_FOR_SECS,
            "queue_tx": queue_tx,
            "protection": protection.as_json(),
        },
    }


def _prepare_owner_tx(w3: Web3, owner: str, fn, chain_id: int, account: str | None = None) -> dict:
    """
    Simulates an owner call, then builds it as an unsigned transaction for the browser to sign.

    The eth_call runs first and is the whole point: it surfaces the contract's own revert reason
    (NotEnoughBalance, TokenNotPriced, EnforcedPause, …) as a 400 the UI can show, instead of letting
    the user discover it by paying for a reverting transaction. build_transaction would estimate gas
    and fail anyway, but with a far less useful message.

    On a wallet with owner-key protection on, a change the guard holds back is no error: the answer
    is guard_answer's, so the owner can queue it or get it approved (see the module docstring).

    @param w3        A Web3 bound to `chain_id`.
    @param owner     The EOA that will sign, used as `from` for both the call and the transaction.
    @param fn        A bound web3 contract function, ready to call.
    @param chain_id  The chain, stamped into the transaction so it cannot be replayed elsewhere.
    @param account   The wallet whose owner is acting, when `fn` runs on a module or the guard rather
                     than on the wallet itself (where it is fn.address).
    @return          {"tx": <hex-encoded unsigned tx>}, or guard_answer's {"tx": None, "guard": {...}}.
    @raises HTTPException 400 with the revert reason if the simulation fails for any other reason.
    """
    try:
        fn.call({"from": owner})
    except Exception as e:
        refusal = refusal_of(e)
        if refusal is not None:
            return guard_answer(w3, owner, fn.address, _calldata(fn), chain_id, refusal, account or fn.address)
        reason = _revert_reason(e)
        try:
            data = _calldata(fn)
        except Exception:  # noqa: BLE001 -- a stand-in function in a test: no calldata to look at
            data = b""
        if ends_like_footer(data) and "OwnerGuard_" in _signature_of(e):
            reason = (
                "this exact amount ends in the four bytes that mark a second key's approval, so a protected "
                "wallet would read it as one. Change it by one unit."
            )
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"This transaction would fail: {reason}")
    return {"tx": _build(w3, owner, fn, chain_id)}


def _signature_of(e: Exception) -> str:
    """The failing error's signature, for telling the guard's errors from the rest."""
    data = revert_data(e)
    if not data:
        return ""
    return ERROR_SELECTORS.get("0x" + data[:4].hex(), "")


def raw_owner_tx(w3: Web3, sender: str, to: str, data: bytes, chain_id: int) -> dict:
    """
    An unsigned transaction for calldata no contract function can build: an owner call with a second
    key's approval on the end, or a waiting change run from its own calldata. Not simulated here.
    """
    try:
        tx = fill_transaction_defaults(w3, {
            "from": sender, "to": to, "data": "0x" + bytes(data).hex(), "value": 0, "chainId": chain_id,
            "nonce": w3.eth.get_transaction_count(sender),
        })
    except Exception as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Could not build the transaction: {_revert_reason(e)}")
    return _to_json_tx(tx)


def prepare_raw_owner_tx(w3: Web3, owner: str, target: str, data: bytes, chain_id: int, account: str) -> dict:
    """
    _prepare_owner_tx for plain calldata: simulated from the owner, then built -- or, held back by the
    guard, guard_answer's block. How a waiting change is run once it's ready, from the calldata it
    was queued with (POST /api/wallet/guard/prepare, action "run").
    """
    try:
        w3.eth.call({"from": owner, "to": target, "data": "0x" + bytes(data).hex()})
    except Exception as e:
        refusal = refusal_of(e)
        if refusal is not None:
            return guard_answer(w3, owner, target, data, chain_id, refusal, account)
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"This transaction would fail: {_revert_reason(e)}")
    return {"tx": raw_owner_tx(w3, owner, target, data, chain_id)}
