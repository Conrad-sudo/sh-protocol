"""
The History tab's record: every transaction made through Mitfah, kept apart from the chat.

The chat is cleared after each transaction (smart_wallet_agent.chat), so a conversation can't be
where a transaction hash lives. Two kinds of row land in the `transactions` table:

  - 'assistant': a UserOperation the agent sent with the session key (tools.confirm_transaction,
    from the web chat or Telegram). Recorded BEFORE it is broadcast, keyed by its userOpHash, and
    filled in with the hash of the transaction that executed it once that is known. A send that
    outlives the wait is therefore still listed, as pending, and settle_pending finishes it later.
  - 'app': the same, for a quote an AI app raised over MCP (mcp_tools.py) and the user approved
    through its link. Recorded and settled exactly as 'assistant'; only the label differs.
  - 'controls': the same, for a change the user made in Controls and approved there with a passkey
    (stopping a trading agent, routes/agents.py). Recorded and settled exactly as 'assistant'.
  - 'owner': a transaction the user's own wallet signed in the browser -- creating the wallet, the
    owner actions, deposits from the Fund drawer. Recorded when the app is handed its hash, and
    described from the transaction's own calldata, never from anything the browser says.
  - 'outside': anything else that touched the wallet -- tokens somebody sent it, a call the owner
    made from a block explorer. Read from Etherscan, NodeReal or Alchemy (explorers.py) in the background
    when the History tab is read, and described from the amounts moved, never from the token names
    an explorer reports.

Every recording function here is best effort and never raises. By the time one runs, the
transaction is already on its way, and an exception would turn a payment that went through into one
that looks failed -- the outcome that leads a user to send it twice.
"""
import functools
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from decimal import Decimal
from typing import Callable

from eth_abi import decode as abi_decode
from langchain_erc20 import ERC20_ABI
from web3 import Web3
from web3.exceptions import TransactionNotFound
from web3.logs import DISCARD

import explorers
import tx_movements
from abi import ientry_point
from bundler import find_user_op_receipt
from constants import (
    CHAIN_ID_CELO,
    get_native_asset_ticker,
    get_native_wrapped_ticker,
    get_router,
    get_v3_network,
)
from db import (
    add_transaction,
    delete_transaction,
    get_all_contacts,
    get_custom_tokens,
    get_first_wallet_tx_hash,
    get_guard_entry,
    get_history_sync,
    get_json,
    get_lp_tokens,
    get_owner_transaction,
    get_passkey,
    get_pending_transactions,
    get_supported_token_by_address,
    get_supported_tokens_by_chain_id,
    get_transaction_by_hash,
    get_unread_movement_rows,
    get_user_by_id,
    get_wallet_tx_hashes,
    save_history_sync,
    save_movements,
    settle_transaction,
)
from owner_guard import KIND_NAMES, guard_contract, split_approval
from passkey import key_id
from tx_movements import Moved

log = logging.getLogger(__name__)

# Pending rows settled per read of the History tab. Each costs an RPC call or two, and there is
# rarely more than one.
SETTLE_BATCH = 10
# Settled rows whose movements are read per read of the History tab. Each costs an RPC call or two;
# normally only the transaction just made, but many once, for rows recorded before movements were.
MOVEMENTS_BATCH = 10
# How long an owner transaction may be unknown to the node before it counts as dropped: replaced by
# a "speed up" in the browser wallet, or never mined at all.
DROP_OWNER_TX_AFTER_SECS = 86_400

_ENTRY_POINT_OF_WALLET_ABI = [
    {
        "type": "function",
        "name": "ENTRY_POINT",
        "inputs": [],
        "outputs": [{"name": "", "type": "address"}],
        "stateMutability": "view",
    }
]


def _best_effort(fn):
    """Logs and swallows any exception, for the reason in the module docstring."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception:  # noqa: BLE001 -- recording must never fail the transaction it records
            log.exception("Could not update the transaction history (%s)", fn.__name__)
            return None

    return wrapper


def _hex(value) -> str:
    """A hash as 0x-prefixed lowercase hex, whether it arrived as bytes, HexBytes or a string."""
    if isinstance(value, str):
        value = value.lower()
        return value if value.startswith("0x") else f"0x{value}"
    return f"0x{bytes(value).hex()}"


def _block_time(w3: Web3, receipt) -> int:
    """When a transaction was mined: its block's timestamp, or now if the block can't be read."""
    try:
        return int(w3.eth.get_block(receipt["blockNumber"])["timestamp"])
    except Exception:  # noqa: BLE001 -- a close-enough time is better than no row
        return int(time.time())


def _outcome(w3: Web3, receipt) -> tuple[str, int | None]:
    """(status, mined_at) for a transaction: pending until there is a receipt."""
    if receipt is None:
        return "pending", None
    return ("confirmed" if receipt["status"] == 1 else "failed"), _block_time(w3, receipt)


# ── The assistant's transactions ──────────────────────────────────────────────

# The sources whose rows are UserOperations sent through the bundler, found and settled by their
# userOpHash: the assistant's, an AI app's, a trading agent's (agents.py), and a passkey's change made
# in Controls.
USER_OP_SOURCES = ("assistant", "app", "agent", "controls")


@_best_effort
def start_assistant_tx(
    user_id: int, chain_id: int, wallet: str, action: str, prepared, direction: str | None = None,
    source: str = "assistant", agent: str | None = None,
) -> int | None:
    """
    Records a signed UserOperation as pending, just before it is broadcast.

    @param action     The quote's description, written by code from the calldata (tools._action_of).
    @param prepared   The bundler.PreparedUserOp about to be sent.
    @param direction  What it is meant to do, 'in' or 'out', from the quote; None if it can't say.
                      A pending or failed send is listed in its group by this. Once it confirms,
                      read_movements replaces it with what the receipt shows.
    @param source     'assistant', 'app' for a quote an AI app raised, 'agent' for a trading
                      agent's trade, or 'controls' for a change approved in Controls (USER_OP_SOURCES).
    @param agent      The agent's address, for an 'agent' row.
    @return           The row's id, for finish_assistant_tx or discard_assistant_tx.
    """
    return add_transaction(
        user_id,
        chain_id,
        wallet,
        source,
        action,
        "pending",
        user_op_hash=_hex(prepared.user_op_hash),
        op_nonce=prepared.op[1],
        from_block=prepared.from_block,
        direction=direction,
        agent=agent,
    )


@_best_effort
def finish_assistant_tx(tx_id: int | None, w3: Web3, receipt, succeeded: bool):
    """Fills in the transaction that executed the op, and whether its call went through."""
    if tx_id is None:
        return
    settle_transaction(
        tx_id,
        "confirmed" if succeeded else "failed",
        _hex(receipt["transactionHash"]),
        _block_time(w3, receipt),
    )


@_best_effort
def discard_assistant_tx(tx_id: int | None):
    """Drops the row of an op that was never executed: nothing happened, so there is nothing to list."""
    if tx_id is not None:
        delete_transaction(tx_id)


# ── The owner's transactions ──────────────────────────────────────────────────


@_best_effort
def record_owner_tx(w3: Web3, user_id: int, chain_id: int, wallet, tx_hash: str, receipt=None):
    """
    Records a transaction sent TO the user's Mitfah wallet -- an owner action or a deposit -- or
    settles the row already recorded for it.

    The web confirms call this on every poll, so it must be idempotent: the first call to see the
    hash records it, the call that has the receipt settles it. Only a transaction actually sent to
    `wallet` is recorded, so somebody else's hash can't be written into this user's history.

    @param wallet   The user's SessionHandler on `chain_id`, as a bound contract: its ABI decodes the call.
    @param tx_hash  The transaction, as the browser reported it.
    @param receipt  Its receipt once mined; None while it is pending.
    """
    tx_hash = _hex(tx_hash)
    existing = get_owner_transaction(user_id, chain_id, tx_hash)
    if existing and (existing["status"] != "pending" or receipt is None):
        return
    status, mined_at = _outcome(w3, receipt)
    if existing:
        settle_transaction(existing["id"], status, mined_at=mined_at)
        return

    try:
        tx = w3.eth.get_transaction(tx_hash)
    except TransactionNotFound:
        return  # this node hasn't seen it yet; a later poll records it
    if tx["to"] is None or Web3.to_checksum_address(tx["to"]) != wallet.address:
        return
    action = describe_wallet_tx(w3, user_id, chain_id, wallet, tx)
    # Its group now, so it is listed there while pending; read_movements stores what it moved.
    direction = tx_movements.direction_of(_owner_movements(w3, user_id, chain_id, wallet, tx))
    add_transaction(
        user_id, chain_id, wallet.address, "owner", action, status,
        tx_hash=tx_hash, mined_at=mined_at, direction=direction,
    )


@_best_effort
def record_deploy(w3: Web3, user_id: int, chain_id: int, wallet_address: str, tx_hash: str, receipt):
    """
    Records the transaction that created the user's wallet, or failed to.

    @param wallet_address  The new wallet, or the predicted address when the deploy reverted.
    """
    status, mined_at = _outcome(w3, receipt)
    add_transaction(
        user_id,
        chain_id,
        wallet_address,
        "owner",
        "Create your Mitfah smart wallet",
        status,
        tx_hash=_hex(tx_hash),
        mined_at=mined_at,
        direction="none",
    )


def describe_wallet_tx(w3: Web3, user_id: int, chain_id: int, wallet, tx) -> str:
    """
    What a transaction to the user's wallet does, in one line, read from its own calldata.

    Worded like the assistant's quotes ("Transfer 5 USDC to ..."), and like the controls the user
    pressed, so the History tab reads as one list.
    """
    native = _native(chain_id)
    data = tx.get("input") or b""
    if isinstance(data, str):
        data = bytes.fromhex(data.removeprefix("0x"))
    if not data:
        return f"Add {_amount(tx['value'], 18)} {native} to the wallet"
    # A call sent with a second key's approval on the end (owner_guard.attach_approval) reads like the
    # same call sent after its wait, and says who approved it.
    call, kind = split_approval(data)
    described = _describe_wallet_call(w3, user_id, chain_id, wallet, call)
    return described + (f" (approved by your {KIND_NAMES.get(kind, 'second key')})" if kind else "")


def _describe_wallet_call(w3: Web3, user_id: int, chain_id: int, wallet, data: bytes, ask_token: bool = True) -> str:
    """
    describe_wallet_tx for plain calldata: what one call to the wallet does.

    @param ask_token  Whether a token Mitfah doesn't know may be asked its own decimals (see _token).
    """
    native = _native(chain_id)
    try:
        fn, args = wallet.decode_function_input(data)
    except ValueError:
        return "Call your wallet"
    name = fn.fn_name

    if name == "pause":
        return "Pause the wallet"
    if name == "unpause":
        return "Unpause the wallet"
    if name == "withdraw":
        ticker, decimals = _token(w3, user_id, chain_id, args["token"], ask_token)
        amount = _amount(args["amount"], decimals) if decimals is not None else f"{args['amount']} units of"
        return f"Withdraw {amount} {ticker} to {_who(user_id, args['to'])}"
    if name == "addWatchedToken":
        return f"Count {_token(w3, user_id, chain_id, args['token'])[0]} toward the limit"
    if name == "removeWatchedToken":
        return f"Stop counting {_token(w3, user_id, chain_id, args['token'])[0]} toward the limit"
    if name == "setNativeMetering":
        # The wrapped token moves with it (see the wallet's setNativeMetering), so one line names both.
        wrapped = args["wrappedNative"]
        both = native if int(wrapped, 16) == 0 else f"{native} and {_token(w3, user_id, chain_id, wrapped)[0]}"
        return f"Count {both} toward the limit" if args["metered"] else f"Stop counting {both} toward the limit"
    if name == "setTokenCap":
        ticker, decimals = _token(w3, user_id, chain_id, args["token"], ask_token)
        amount = _amount(args["limit"], decimals) if decimals is not None else f"{args['limit']} base units"
        return f"Limit {ticker} to {amount} per period"
    if name == "removeTokenCap":
        return f"Remove the limit on {_token(w3, user_id, chain_id, args['token'])[0]}"
    if name == "setDailyLimit":
        return f"Set the spending limit to {_usd(args['dailyLimitUsd'])}"
    if name == "setWindowDuration":
        return f"Set the spending period to {_window(args['windowDuration'])}"
    if name == "addSession":
        days = round((args["validUntil"] - time.time()) / 86_400)
        lasting = _plural(days, "day") if days >= 1 else "less than a day"
        return f"Let {_device(user_id, key_id(args['qx'], args['qy']))} approve payments for {lasting}"
    if name == "removeSession":
        return f"Revoke {_device(user_id, '0x' + bytes(args['keyId']).hex())}"
    if name == "removeAllSessions":
        return "Revoke every device"
    if name == "addTrustedSpender":
        return f"Trust {_spender(chain_id, args['spender'])} to spend from the wallet"
    if name == "removeTrustedSpender":
        return f"Stop trusting {_spender(chain_id, args['spender'])}"
    if name == "setMaxOpGasCost":
        return f"Set the network fee cap to {_amount(args['newMax'], 18)} {native}"
    if name == "setSessionGasBudget":
        return f"Set the daily network fee budget to {_amount(args['newBudget'], 18)} {native}"
    # The owner changes that can hand the wallet over, or open it up, worded plainly: a thief with the
    # owner key queues one of these, and the alert must say what it does (guard_watch).
    if name == "transferOwnership":
        return f"Hand the wallet to {_who(user_id, args['newOwner'])}"
    if name == "renounceOwnership":
        return "Give up ownership of the wallet: nobody could ever change its settings again"
    if name == "installModule":
        return f"Install module {_short(args['module'])} on the wallet"
    if name == "uninstallModule":
        return f"Uninstall module {_short(args['module'])} from the wallet"
    if name == "enableAllowList":
        return f"Turn on the contract allowlist with {_plural(len(args['targets']), 'contract')}"
    if name == "toggleAllowList":
        return "Turn the contract allowlist on" if args["enabled"] else "Turn the contract allowlist off"
    if name == "addAllowedTarget":
        return f"Let the assistant call {_spender(chain_id, args['target'])}"
    if name == "addAllowedTargets":
        return f"Let the assistant call {_plural(len(args['targets']), 'more contract')}"
    if name == "removeAllowedTarget":
        return f"Stop the assistant calling {_spender(chain_id, args['target'])}"
    if name == "execute":
        return _describe_owner_execute(w3, user_id, chain_id, args["mode"], args["executionCalldata"], ask_token)
    return f"Call {name} on your wallet"


# ERC-7579 call types: the first byte of `execute`'s mode, which decides how the wallet reads the rest.
_CALLTYPE_SINGLE = 0x00
_CALLTYPE_BATCH = 0x01
_CALLTYPE_DELEGATECALL = 0xFF

# The most calls of one batch a description lists. Past it, none are listed: listing only some would
# let a thief hide the one that matters behind harmless ones.
_MAX_BATCH_LISTED = 10


def _describe_owner_execute(
    w3: Web3, user_id: int, chain_id: int, mode: bytes, execution: bytes, ask_token: bool = True
) -> str:
    """
    The owner's direct `execute`, read the way the wallet will run it: by its mode's call type first.
    A thief with the owner key queues one of these, and the alert is what the user decides on, so
    the call type is never assumed.
      - single: `target (20) || value (32) || data`, one call, described as it is;
      - batch: abi.encode(Execution[]), every call listed (or, past _MAX_BATCH_LISTED, how many);
      - delegatecall: `target (20) || data`. The target's code runs AS the wallet and can do anything
        the wallet can, whatever its calldata looks like, so that is all it is described as.
    Any other call type, or an encoding that doesn't fit, the wallet refuses to run.
    """
    mode, execution = bytes(mode), bytes(execution)
    call_type = mode[0] if mode else _CALLTYPE_SINGLE
    unreadable = "Make your wallet run a call it can't read (it will fail)"
    if call_type == _CALLTYPE_DELEGATECALL:
        if len(execution) < 20:
            return unreadable
        return f"Let {_spender(chain_id, Web3.to_checksum_address(execution[:20]))} run any code as your wallet: it could take everything in it"
    if call_type == _CALLTYPE_BATCH:
        try:
            (calls,) = abi_decode(["(address,uint256,bytes)[]"], execution, strict=False)
        except Exception:  # noqa: BLE001 -- not said to fail: the wallet's decoder isn't this one
            return "Make your wallet run a batch of calls Mitfah can't read"
        if len(calls) > _MAX_BATCH_LISTED:
            return f"Make your wallet run {len(calls)} calls at once, too many to list here"
        listed = "; ".join(
            f"{i}) {_describe_one_call(w3, user_id, chain_id, target, value, bytes(data), ask_token)}"
            for i, (target, value, data) in enumerate(calls, 1)
        )
        return f"Make your wallet run {_plural(len(calls), 'call')} at once: {listed}"
    if call_type != _CALLTYPE_SINGLE or len(execution) < 52:
        return unreadable
    target = Web3.to_checksum_address(execution[:20])
    value = int.from_bytes(execution[20:52], "big")
    return _describe_one_call(w3, user_id, chain_id, target, value, execution[52:], ask_token)


def _describe_one_call(
    w3: Web3, user_id: int, chain_id: int, target: str, value: int, data: bytes, ask_token: bool = True
) -> str:
    """One call the wallet makes from `execute`: native coin sent, a token transfer, or a contract call."""
    target = Web3.to_checksum_address(target)
    if not data:
        return f"Send {_amount(value, 18)} {_native(chain_id)} from the wallet to {_who(user_id, target)}"
    if data[:4] == bytes.fromhex("a9059cbb") and len(data) >= 68:   # transfer(address,uint256)
        ticker, decimals = _token(w3, user_id, chain_id, target, ask_token)
        to = Web3.to_checksum_address(data[16:36])
        amount = int.from_bytes(data[36:68], "big")
        shown = _amount(amount, decimals) if decimals is not None else f"{amount} units of"
        return f"Send {shown} {ticker} from the wallet to {_who(user_id, to)}"
    with_value = f", sending {_amount(value, 18)} {_native(chain_id)}" if value else ""
    return f"Make your wallet call {_spender(chain_id, target)}{with_value}"


# ── Owner-key protection (OwnerGuard) ─────────────────────────────────────────

_AGENT_MODULE_ABI_PATH = "./out/AgentModule.sol/AgentModule.json"
_RECURRING_MODULE_ABI_PATH = "./out/RecurringPaymentModule.sol/RecurringPaymentModule.json"


def _decode_with(w3: Web3, abi_path: str, data: bytes):
    """(function name, args) for `data` under one of the modules' ABIs, or None."""
    try:
        fn, args = w3.eth.contract(abi=get_json(abi_path)["abi"]).decode_function_input(bytes(data))
    except Exception:  # noqa: BLE001 -- not one of this module's functions, or no build
        return None
    return fn.fn_name, args


def _date(when: int) -> str:
    return time.strftime("%d %b %Y, %H:%M UTC", time.gmtime(when))


def describe_wait(seconds: int) -> str:
    """A wait in words: "2 days", "36 hours"."""
    if seconds % 86_400 == 0:
        return _plural(seconds // 86_400, "day")
    if seconds % 3_600 == 0:
        return _plural(seconds // 3_600, "hour")
    return _plural(max(1, round(seconds / 60)), "minute")


def describe_share(bps: int) -> str:
    """A no-wait share in words."""
    if bps == 0:
        return "every withdrawal waits"
    percent = format((Decimal(bps) / 100).normalize(), "f")
    return f"your owner key alone may withdraw {percent}% of each token a day"


def describe_guarded_call(
    w3: Web3, user_id: int, chain_id: int, wallet, guard_address: str, target: str, data: bytes
) -> str:
    """
    What one owner call does, wherever it runs: on the wallet, on one of its modules (an agent, a
    recurring payment) or on the guard itself (its settings). What a queued change, an approval or
    an alert is described as.

    Amounts of a token Mitfah doesn't know are shown in raw units: asking such a token its decimals
    would let whoever made it choose how big the amount looks.

    @param wallet  The user's SessionHandler, bound (its ABI decodes the wallet's calls).
    """
    target = Web3.to_checksum_address(target)
    data = bytes(data)
    if target == wallet.address:
        return _describe_wallet_call(w3, user_id, chain_id, wallet, data, ask_token=False)
    if target == Web3.to_checksum_address(guard_address):
        return _describe_guard_setting(w3, user_id, chain_id, guard_address, data)
    decoded = _decode_with(w3, _AGENT_MODULE_ABI_PATH, data)
    if decoded and decoded[0] in ("addAgent", "updateAgent"):
        name, args = decoded
        verb = "Add trading agent" if name == "addAgent" else "Change trading agent"
        return (
            f"{verb} {_short(args['agent'])}: {_usd(args['limitUsd'])} a period, until {_date(args['validUntil'])}"
        )
    decoded = _decode_with(w3, _RECURRING_MODULE_ABI_PATH, data)
    if decoded and decoded[0] == "createSchedule":
        args = decoded[1]
        ticker, decimals = _token(w3, user_id, chain_id, args["token"], ask_token=False)
        amount = _amount(args["amount"], decimals) if decimals is not None else f"{args['amount']} units of"
        return f"Pay {amount} {ticker} to {_who(user_id, args['recipient'])} every {_window(args['interval'])}"
    return f"Call {_short(target)} from your owner address"


def _describe_guard_setting(w3: Web3, user_id: int, chain_id: int, guard_address: str, data: bytes) -> str:
    """One of the guard's own owner functions, by its calldata."""
    try:
        fn, args = guard_contract(w3, guard_address).decode_function_input(data)
    except ValueError:
        return "Change your theft protection"
    name = fn.fn_name
    if name == "setGuardian":
        if int(args["guardian"], 16) == 0:
            return "Remove your guardian"
        return f"Make {_who(user_id, args['guardian'])} your guardian"
    if name == "setWait":
        return f"Make owner changes wait {describe_wait(args['waitSeconds'])}"
    if name == "setNoWaitBps":
        share = describe_share(args["noWaitBps"])
        return f"Change the no-wait share: {share}"
    if name == "unfreeze":
        return "Unfreeze the wallet"
    if name == "cancelTurnOff":
        return "Call off turning theft protection off"
    if name == "turnOff":
        return "Turn theft protection off"
    if name == "requestTurnOff":
        return "Ask to turn theft protection off in 30 days"
    return f"Call {name} on your theft protection"


def describe_guard_tx(w3: Web3, user_id: int, chain_id: int, wallet, guard_address: str, tx) -> str:
    """
    What a transaction sent to the guard does, in one line, read from its own calldata. Queued changes
    are named from the change itself; cancelling one, from what was queued (db.guard_entries).
    """
    data = tx.get("input") or b""
    if isinstance(data, str):
        data = bytes.fromhex(data.removeprefix("0x"))
    call, kind = split_approval(data)
    approved = f" (approved by your {KIND_NAMES.get(kind, 'second key')})" if kind else ""
    try:
        fn, args = guard_contract(w3, guard_address).decode_function_input(call)
    except ValueError:
        return "Call your theft protection"
    name = fn.fn_name
    if name == "queue":
        inner = describe_guarded_call(w3, user_id, chain_id, wallet, guard_address, args["target"], args["data"])
        return f"Queue: {inner}"
    if name in ("cancel", "cancelSigned"):
        entry = get_guard_entry(chain_id, "0x" + bytes(args["id"]).hex())
        if entry is None:
            return "Cancel a waiting change"
        inner = describe_guarded_call(
            w3, user_id, chain_id, wallet, guard_address, entry["target"], bytes.fromhex(entry["data"][2:])
        )
        return f"Cancel the waiting change: {inner}"
    if name in ("freeze", "freezeSigned"):
        return "Freeze the wallet"
    if name == "recover":
        return f"Recover the wallet: hand it to {_who(user_id, args['newOwner'])}"
    return _describe_guard_setting(w3, user_id, chain_id, guard_address, call) + approved


@_best_effort
def record_guard_tx(
    w3: Web3, user_id: int, chain_id: int, wallet, guard_address: str, tx_hash: str, receipt=None,
    source: str = "owner",
):
    """
    Records a transaction sent to the wallet's guard -- queueing a change, a setting, a freeze -- or
    settles the row already recorded for it. As record_owner_tx, idempotent and best effort, and only
    for a transaction actually sent to `guard_address`.

    @param source  'owner' for one the user's own wallet signed; 'guard' for anyone else's -- the
                   guardian's, a second key's sent from another wallet, one seen on chain (guard_watch).
    """
    tx_hash = _hex(tx_hash)
    existing = get_transaction_by_hash(user_id, chain_id, tx_hash)
    if existing and (existing["status"] != "pending" or receipt is None):
        return
    status, mined_at = _outcome(w3, receipt)
    if existing:
        settle_transaction(existing["id"], status, mined_at=mined_at)
        return
    try:
        tx = w3.eth.get_transaction(tx_hash)
    except TransactionNotFound:
        return
    if tx["to"] is None or Web3.to_checksum_address(tx["to"]) != Web3.to_checksum_address(guard_address):
        return
    action = describe_guard_tx(w3, user_id, chain_id, wallet, guard_address, tx)
    add_transaction(
        user_id, chain_id, wallet.address, source, action, status, tx_hash=tx_hash, mined_at=mined_at,
        direction="none", movements=[],
    )


def _device(user_id: int, passkey_id: str) -> str:
    """
    A passkey as the History tab names it: the name the user gave its device, in quotes, or "a
    device" for a key this account never registered (one added on chain directly, say). Worded as
    the Devices card is (Add device, Renew, Revoke).
    """
    row = get_passkey(user_id, passkey_id)
    return f"“{row['device_name']}”" if row else "a device"


def _native(chain_id: int) -> str:
    try:
        return get_native_asset_ticker(chain_id)
    except ValueError:
        return "ETH"


def _plural(n: int, unit: str) -> str:
    return f"{n} {unit}{'' if n == 1 else 's'}"


def _short(address: str) -> str:
    """`0x1234…abcd`, as the web app shortens addresses."""
    return f"{address[:6]}…{address[-4:]}"


def _amount(raw: int, decimals: int) -> str:
    """Base units as whole units: no exponent, no trailing zeros."""
    value = (Decimal(raw) / (Decimal(10) ** decimals)).normalize()
    return format(value, "f")


def _usd(scaled: int) -> str:
    """An 18-decimal USD figure as "$100" or "$12.50"."""
    text = f"${Decimal(scaled) / Decimal(10**18):,.2f}"
    return text.removesuffix(".00")


def _window(seconds: int) -> str:
    """A spending period in words, as the web app's formatWindow writes it."""
    if seconds % 86_400 == 0 and seconds > 86_400:
        return _plural(seconds // 86_400, "day")
    if seconds % 3_600 == 0:
        return _plural(seconds // 3_600, "hour")
    return _plural(round(seconds / 60), "minute")


def _token(w3: Web3, user_id: int, chain_id: int, address: str, ask_token: bool = True) -> tuple[str, int | None]:
    """
    (TICKER, decimals) for a token the wallet holds. Decimals are None if they can't be read.

    The ticker only ever comes from Mitfah's lists (supported or the user's custom tokens), else the
    shortened address. Decimals come from the custom token's record, else from the token itself.

    @param ask_token  False: a token on neither list is not asked its decimals (None, so the amount
                      shows in raw units). Its maker chooses what it answers, and could make a large
                      amount look small in a theft-protection alert.
    """
    address = Web3.to_checksum_address(address)
    if int(address, 16) == 0:
        return _native(chain_id), 18
    listed = get_supported_token_by_address(chain_id, address)
    custom = next(
        (t for t in get_custom_tokens(user_id, chain_id) if t["address"].lower() == address.lower()), None
    )
    ticker = (listed or custom or {}).get("ticker")
    decimals = custom["decimals"] if custom else None
    if decimals is None and (listed or ask_token):
        try:
            decimals = w3.eth.contract(address=address, abi=ERC20_ABI).functions.decimals().call()
        except Exception:  # noqa: BLE001 -- the line still says what happened, in base units
            decimals = None
    return (ticker.upper() if ticker else _short(address)), decimals


def _who(user_id: int, address: str) -> str:
    """A recipient as the user knows it: a contact's name, their owner address, or the address."""
    address = Web3.to_checksum_address(address)
    for contact in get_all_contacts(user_id):
        if Web3.to_checksum_address(contact["address"]) == address:
            return contact["name"]
    user = get_user_by_id(user_id)
    if user and user.get("owner_addr") and Web3.to_checksum_address(user["owner_addr"]) == address:
        return "your owner address"
    return _short(address)


# For recurring.py, which words schedules the way this module words transactions.
token_label = _token
recipient_label = _who
amount_text = _amount


def _spender(chain_id: int, address: str) -> str:
    """A trusted spender as the user knows it: an exchange contract by name, anything else shortened."""
    address = Web3.to_checksum_address(address)
    return _exchange_names(chain_id).get(address) or _short(address)


def _exchange_names(chain_id: int) -> dict[str, str]:
    """
    The exchange contracts on chain_id, by checksummed address, named as the History tab names them:
    the V2 router wherever there is one ("the exchange router": BSC's exchange, and on the V3 chains
    the one wallets traded through before the move), and Uniswap V3's router and position manager
    where the chain trades on V3.
    """
    names = {}
    try:
        names[get_router(chain_id)] = "the exchange router"
    except ValueError:
        pass  # no V2 deployment here (a bare Anvil)
    v3 = get_v3_network(chain_id)
    if v3 is not None:
        names[v3["swap_router"]] = "the Uniswap V3 router"
        names[v3["position_manager"]] = "Uniswap V3 positions"
    return names


# ── Settling ──────────────────────────────────────────────────────────────────


def settle_pending(user_id: int, web3_for: Callable[[int], Web3 | None]):
    """
    Finishes the user's rows that are still pending: an assistant send that outlived the wait, or
    an owner transaction whose page was closed before it mined. Run when the History tab is read;
    best effort, row by row, so one unreachable chain holds up nothing else.

    @param web3_for  A Web3 for a chain this server serves, or None for one it doesn't.
    """
    for row in get_pending_transactions(user_id, SETTLE_BATCH):
        settle_one(row, web3_for)


def settle_one(row: dict, web3_for: Callable[[int], Web3 | None]):
    """
    Finishes one pending row from the chain, as settle_pending does each of its batch. Best effort:
    a row it can't settle now stays pending for the next read.
    """
    try:
        w3 = web3_for(row["chain_id"])
        if w3 is None:
            return
        if row["source"] in USER_OP_SOURCES:
            _settle_assistant_row(w3, row)
        else:
            _settle_owner_row(w3, row)
    except Exception:  # noqa: BLE001 -- e.g. an RPC that refuses a wide log search; try next read
        log.exception("Could not settle transaction %s", row["id"])


def _settle_owner_row(w3: Web3, row: dict):
    try:
        receipt = w3.eth.get_transaction_receipt(row["tx_hash"])
    except TransactionNotFound:
        receipt = None
    if receipt is not None:
        status, mined_at = _outcome(w3, receipt)
        settle_transaction(row["id"], status, mined_at=mined_at)
        return
    if time.time() - row["created_at"] < DROP_OWNER_TX_AFTER_SECS:
        return
    try:
        w3.eth.get_transaction(row["tx_hash"])  # still waiting to be mined
    except TransactionNotFound:
        settle_transaction(row["id"], "dropped")


def _settle_assistant_row(w3: Web3, row: dict):
    if row["user_op_hash"] is None or row["from_block"] is None or row["op_nonce"] is None:
        return
    wallet = Web3.to_checksum_address(row["wallet"])
    entry_point_address = (
        w3.eth.contract(address=wallet, abi=_ENTRY_POINT_OF_WALLET_ABI).functions.ENTRY_POINT().call()
    )
    entry_point = w3.eth.contract(address=entry_point_address, abi=ientry_point)
    op_hash = bytes.fromhex(row["user_op_hash"].removeprefix("0x"))
    nonce = int(row["op_nonce"])

    # Read BEFORE the search: if the search then finds nothing, the nonce was used by some other
    # op, not by a block that executed this one between the two reads.
    nonce_used = entry_point.functions.getNonce(wallet, nonce >> 64).call() > nonce
    receipt = find_user_op_receipt(w3, entry_point, op_hash, row["from_block"])
    if receipt is not None:
        events = [
            e
            for e in entry_point.events.UserOperationEvent().process_receipt(receipt, errors=DISCARD)
            if bytes(e["args"]["userOpHash"]) == op_hash
        ]
        succeeded = bool(events) and bool(events[0]["args"]["success"])
        settle_transaction(
            row["id"],
            "confirmed" if succeeded else "failed",
            _hex(receipt["transactionHash"]),
            _block_time(w3, receipt),
        )
    elif nonce_used:
        settle_transaction(row["id"], "dropped")


# ── What each transaction moved ───────────────────────────────────────────────


def read_movements(user_id: int, web3_for: Callable[[int], Web3 | None]):
    """
    Stores what the user's settled Mitfah transactions moved, for the History tab's filters, a few
    rows per read of the tab, newest first. Run after settle_pending, so a send settled by that
    read is read here too. Best effort, row by row, like settle_pending.

    Outside rows never need this: they are recorded with their movements (_record_outside).

    @param web3_for  A Web3 for a chain this server serves, or None for one it doesn't.
    """
    for row in get_unread_movement_rows(user_id, MOVEMENTS_BATCH):
        try:
            w3 = web3_for(row["chain_id"])
            if w3 is None:
                continue
            _read_row_movements(w3, row)
        except Exception:  # noqa: BLE001 -- e.g. an RPC that is down; try again next read
            log.exception("Could not read what transaction %s moved", row["id"])


def _read_row_movements(w3: Web3, row: dict):
    """
    What one row moved. An owner transaction is read from its calldata, an assistant op from its
    receipt. One that never ran, or that the node no longer has (a fork restarted since), is
    marked read with nothing, and keeps the group it was recorded with.
    """
    if row["source"] == "outside" or row["tx_hash"] is None or row["status"] == "dropped":
        save_movements(row["id"], [], None)
        return
    try:
        tx = w3.eth.get_transaction(row["tx_hash"])
    except TransactionNotFound:
        save_movements(row["id"], [], None)
        return
    user_id, chain_id = row["user_id"], row["chain_id"]
    wallet = Web3.to_checksum_address(row["wallet"])

    if row["source"] == "owner":
        wallet_contract = Web3().eth.contract(address=wallet, abi=_session_handler_abi())
        intended = _owner_movements(w3, user_id, chain_id, wallet_contract, tx)
        # A failed call moved nothing, but is still listed with what it tried to do.
        moved = intended if row["status"] == "confirmed" else []
        save_movements(row["id"], moved, tx_movements.direction_of(intended))
        return

    if row["status"] != "confirmed":
        save_movements(row["id"], [], None)  # a failed op moved nothing; it keeps its intended group
        return
    receipt = w3.eth.get_transaction_receipt(row["tx_hash"])
    tokens = _TokenBook(w3, user_id, chain_id)
    moved = tx_movements.assistant_movements(
        wallet,
        tx,
        receipt,
        tokens.info,
        native=_native(chain_id),
        wrapped=tokens.address_of(_wrapped_ticker(chain_id)),
        # Every exchange contract, the V2 router included on the V3 chains: an op sent before the
        # move may only now be read.
        exchanges=set(_exchange_names(chain_id)),
        native_contract=tokens.address_of(_native(chain_id)) if chain_id == CHAIN_ID_CELO else None,
        # Its own logs only: the bundle may have run other wallets' ops too.
        user_op_hash=bytes.fromhex(row["user_op_hash"].removeprefix("0x")) if row["user_op_hash"] else None,
    )
    save_movements(row["id"], moved, tx_movements.direction_of(moved))


def _owner_movements(w3: Web3, user_id: int, chain_id: int, wallet_contract, tx) -> list[Moved]:
    return tx_movements.owner_movements(
        wallet_contract, tx, _TokenBook(w3, user_id, chain_id).info, _native(chain_id)
    )


def _wrapped_ticker(chain_id: int) -> str | None:
    try:
        return get_native_wrapped_ticker(chain_id)
    except ValueError:
        return None


def _known_tokens(user_id: int, chain_id: int) -> dict[str, tuple[str, int | None]]:
    """
    Lowercase address -> (TICKER, decimals or None) for the tokens the user knows: the ones Mitfah
    lists, their custom tokens and their pools. Anything else is airdrop spam, mostly, and stays
    out of the History tab.
    """
    tokens: dict[str, tuple[str, int | None]] = {}
    for token in get_supported_tokens_by_chain_id(chain_id):
        tokens[token["address"].lower()] = (token["ticker"].upper(), None)
    for token in get_custom_tokens(user_id, chain_id):
        tokens[token["address"].lower()] = (token["ticker"].upper(), token["decimals"])
    native = _native(chain_id)
    for pool in get_lp_tokens(user_id, chain_id):
        if pool["pair"]:
            # Named as the dashboard names it (api._lp_balances): the native side first.
            sides = [pool["ticker1"], pool["ticker0"]] if pool["ticker1"].upper() == native.upper() else [pool["ticker0"], pool["ticker1"]]
            tokens[pool["pair"].lower()] = ("/".join(sides).upper() + " LP", _LP_DECIMALS)
    return tokens


class _TokenBook:
    """The user's known tokens on one chain, with decimals read from the token when not stored."""

    def __init__(self, w3: Web3, user_id: int, chain_id: int):
        self._w3, self._user_id, self._chain_id = w3, user_id, chain_id
        self._tokens = _known_tokens(user_id, chain_id)

    def info(self, address: str) -> tuple[str, int | None] | None:
        """(TICKER, decimals or None) for a known token, or None for one the user doesn't know."""
        known = self._tokens.get(address.lower())
        if known is None:
            return None
        ticker, decimals = known
        if decimals is None:
            decimals = _token(self._w3, self._user_id, self._chain_id, address)[1]
            self._tokens[address.lower()] = (ticker, decimals)
        return ticker, decimals

    def address_of(self, ticker: str | None) -> str | None:
        """A known token's address by its ticker, or None."""
        if ticker is None:
            return None
        return next(
            (Web3.to_checksum_address(a) for a, (t, _) in self._tokens.items() if t == ticker.upper()), None
        )


# ── Activity outside Mitfah ───────────────────────────────────────────────────

# How often a wallet's explorer search may run. Reading the History tab more often adds nothing.
OUTSIDE_SYNC_EVERY_SECS = 60
# Uniswap V2 pool tokens always have 18 decimals.
_LP_DECIMALS = 18

# Searches run here, never on the request thread: an explorer can take seconds, a first BSC search
# minutes. Two at a time is plenty, since both services pace their calls anyway.
_outside_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="outside-history")
_outside_running: set[tuple[int, str]] = set()
_outside_lock = threading.Lock()


def start_outside_sync(user_id: int, wallets: dict[int, str], web3_for: Callable[[int], Web3 | None]) -> bool:
    """
    Starts searching for each wallet's activity outside Mitfah, in the background, so the History
    tab never waits on an explorer. A wallet searched in the last minute, or being searched now,
    isn't started again.

    @param wallets   {chain_id: the user's wallet there}.
    @param web3_for  A Web3 for a chain, or None: for token decimals and the wallet's EntryPoint.
    @return          True while any of these wallets is being searched, so the tab looks again soon.
    """
    running = False
    for chain_id, wallet in wallets.items():
        if explorers.provider_for(chain_id) is None:
            continue
        wallet = Web3.to_checksum_address(wallet)
        state = get_history_sync(chain_id, wallet)
        with _outside_lock:
            if (chain_id, wallet) in _outside_running:
                running = True
                continue
            if state and time.time() - state["synced_at"] < OUTSIDE_SYNC_EVERY_SECS:
                continue
            _outside_running.add((chain_id, wallet))
        running = True
        _outside_pool.submit(_run_outside_sync, user_id, chain_id, wallet, web3_for)
    return running


def _run_outside_sync(user_id: int, chain_id: int, wallet: str, web3_for: Callable[[int], Web3 | None]):
    try:
        sync_outside(user_id, chain_id, wallet, web3_for(chain_id))
    except explorers.ExplorerUnavailable as e:
        log.warning("Could not read activity outside Mitfah for %s on chain %s: %s", wallet, chain_id, e)
    except Exception:  # noqa: BLE001 -- a background search must never take the server down
        log.exception("Could not read activity outside Mitfah for %s on chain %s", wallet, chain_id)
    finally:
        with _outside_lock:
            _outside_running.discard((chain_id, wallet))


def sync_outside(user_id: int, chain_id: int, wallet: str, w3: Web3 | None):
    """
    Records the wallet's activity that didn't go through Mitfah as 'outside' rows, from where the
    last search stopped. The cursor is saved after every batch, so a search cut short (the server
    restarting, the service failing) loses nothing and repeats little.

    @param w3  For token decimals the explorer didn't give, and the wallet's EntryPoint. May be None.
    @raises explorers.ExplorerUnavailable  When the service can't be used. The run is still marked,
                                           so the wallet isn't searched again for a minute.
    """
    wallet = Web3.to_checksum_address(wallet)
    try:
        state = get_history_sync(chain_id, wallet)
        start = state["next_block"] if state and state["next_block"] is not None else _first_block(chain_id, wallet)
        context = _OutsideContext.build(user_id, chain_id, wallet, w3)
        for movements, next_block in explorers.movements_since(chain_id, wallet, start):
            _record_outside(context, movements)
            save_history_sync(chain_id, wallet, next_block)
    finally:
        save_history_sync(chain_id, wallet)


def _first_block(chain_id: int, wallet: str) -> int:
    """
    Where a wallet's first search starts. Etherscan and Alchemy search by address, so the very first
    block costs nothing extra. NodeReal searches block ranges, so it starts where the wallet was created:
    the block of its first Mitfah transaction. A wallet with none on the live chain (one made on a
    fork) has no live history, so it starts from now.
    """
    if explorers.provider_for(chain_id) != "nodereal":
        return 0
    tx_hash = get_first_wallet_tx_hash(chain_id, wallet)
    block = explorers.transaction_block(chain_id, tx_hash) if tx_hash else None
    return block if block is not None else explorers.latest_block(chain_id)


@dataclass
class _OutsideContext:
    """What describing one wallet's outside activity needs, read once per search."""

    user_id: int
    chain_id: int
    wallet: str
    w3: Web3
    wallet_contract: object
    owner: str | None
    entry_point: str | None
    native: str
    known_hashes: set[str]
    tokens: dict[str, tuple[str, int | None]]  # see _known_tokens

    @classmethod
    def build(cls, user_id: int, chain_id: int, wallet: str, w3: Web3 | None) -> "_OutsideContext":
        # A Web3 with no provider still decodes calldata; its reads fail, and every read here is optional.
        w3 = w3 or Web3()
        user = get_user_by_id(user_id) or {}
        owner = Web3.to_checksum_address(user["owner_addr"]) if user.get("owner_addr") else None
        try:
            entry_point = Web3.to_checksum_address(
                w3.eth.contract(address=wallet, abi=_ENTRY_POINT_OF_WALLET_ABI).functions.ENTRY_POINT().call()
            )
        except Exception:  # noqa: BLE001 -- only words the fee line; it reads as a send without it
            entry_point = None
        return cls(
            user_id=user_id,
            chain_id=chain_id,
            wallet=wallet,
            w3=w3,
            # Decoding calldata needs no node, so a provider-less Web3 does it, whatever `w3` is.
            wallet_contract=Web3().eth.contract(address=wallet, abi=_session_handler_abi()),
            owner=owner,
            entry_point=entry_point,
            native=_native(chain_id),
            known_hashes=get_wallet_tx_hashes(chain_id, wallet),
            tokens=_known_tokens(user_id, chain_id),
        )


@functools.cache
def _session_handler_abi() -> list:
    return get_json("./out/SessionHandler.sol/SessionHandler.json")["abi"]


def _record_outside(context: _OutsideContext, movements: list[explorers.Movement]):
    """One row per transaction that isn't already recorded for this wallet and moved something worth listing."""
    by_hash: dict[str, list[explorers.Movement]] = {}
    for movement in sorted(movements, key=lambda m: m.block):
        by_hash.setdefault(movement.tx_hash, []).append(movement)
    for tx_hash, moves in by_hash.items():
        if tx_hash in context.known_hashes:
            continue  # Mitfah's own, or recorded by an earlier search
        succeeded = [m for m in moves if m.succeeded]
        action = describe_outside(context, succeeded)
        if action is None:
            continue
        moved = outside_movements(context, succeeded)
        add_transaction(
            context.user_id,
            context.chain_id,
            context.wallet,
            "outside",
            action,
            "confirmed",
            tx_hash=tx_hash,
            mined_at=moves[0].mined_at,
            direction=tx_movements.direction_of(moved),
            movements=moved,
        )
        context.known_hashes.add(tx_hash)


def describe_outside(context: _OutsideContext, moves: list[explorers.Movement]) -> str | None:
    """
    What one outside transaction did to the wallet, in one line, or None if it's not worth listing.

    A call the owner made on the wallet is worded from its calldata, like the same action taken in
    the app. Anything else is worded from what moved: "Received 100 USDC from 0x...", "Sent 0.5 ETH
    to 0x...". Not listed: failed movements, zero amounts, tokens Mitfah doesn't know, and
    transactions that moved nothing, such as a stranger calling the wallet.
    """
    parts = [part for part in (_describe_movement(context, m) for m in moves) if part]
    call = next((m for m in moves if m.direct_call), None)
    if call is not None and context.owner is not None and call.sender == context.owner:
        data = call.input if call.input is not None else explorers.transaction_input(context.chain_id, call.tx_hash)
        if not data and call.amount == 0:
            return " · ".join(parts) or None  # a bare zero-value send, such as a cancelled transaction
        tx = {"to": context.wallet, "input": data, "value": call.amount}
        described = describe_wallet_tx(context.w3, context.user_id, context.chain_id, context.wallet_contract, tx)
        # "Call execute on your wallet" says less than what it moved.
        if not (described.startswith("Call ") and parts):
            return described
    return " · ".join(parts) or None


def outside_movements(context: _OutsideContext, moves: list[explorers.Movement]) -> list[Moved]:
    """What an outside transaction moved, for the History tab's filters: the movements its sentence lists."""
    return [moved for moved in (_moved(context, m) for m in moves) if moved is not None]


def _moved(context: _OutsideContext, m: explorers.Movement) -> Moved | None:
    """One explorer movement as an amount into or out of the wallet, or None if it isn't listed."""
    if m.amount == 0:
        return None
    if m.token is None:
        ticker, decimals = context.native, 18
    else:
        known = context.tokens.get(m.token.lower())
        if known is None:
            return None
        ticker, decimals = known
        if m.decimals is not None:
            decimals = m.decimals
        elif decimals is None:
            decimals = _token(context.w3, context.user_id, context.chain_id, m.token)[1]
    if m.recipient == context.wallet and m.sender != context.wallet:
        return Moved(tx_movements.IN, m.token, ticker, m.amount, decimals, m.sender)
    if m.sender == context.wallet and m.recipient != context.wallet:
        return Moved(tx_movements.OUT, m.token, ticker, m.amount, decimals, m.recipient)
    return None


def _describe_movement(context: _OutsideContext, m: explorers.Movement) -> str | None:
    moved = _moved(context, m)
    if moved is None:
        return None
    if moved.decimals is not None:
        amount = f"{_amount(moved.amount, moved.decimals)} {moved.ticker}"
    else:
        amount = f"{moved.amount} units of {moved.ticker}"
    if moved.direction == tx_movements.IN:
        return f"Received {amount} from {_party(context, m.sender)}"
    if m.token is None and m.recipient == context.entry_point:
        return f"Paid {amount} in network fees"
    return f"Sent {amount} to {_party(context, m.recipient)}"


def _party(context: _OutsideContext, address: str) -> str:
    """The other side of a movement: the owner by name, anyone else by full address, which the web
    app names (as a contact) or shortens."""
    return "your owner address" if address == context.owner else address
