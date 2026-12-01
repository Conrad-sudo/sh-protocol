"""
Watching owner-key protection: every event a wallet's OwnerGuard emits is recorded here and told to
the wallet's owner, on Telegram and on the web app (routes/guard.py reads the record back).

Why it matters: with protection on, a thief holding the owner key can only QUEUE a change, in public,
and wait. The wait protects the user only if somebody notices the change while it waits. So every
Queued event becomes an alert with a link to cancel it, and so does everything else a thief could
try or a second key could do: a no-wait withdrawal, a request to turn protection off, a freeze, a
recovery, a change of guardian.

Two ways in, one record:
  - the keeper reads each chain's guard logs from where it left off, a few blocks per request
    (scan), since providers cap how many blocks one log search may cover;
  - the API records the logs of each guard transaction it confirms (record_receipt), so the
    dashboard shows a change the user just queued without waiting for the keeper's next pass.
A log is recorded once (db.record_guard_log), whoever reads it first, and only the keeper tells the
owner (notify), once per event. Only wallets Mitfah has on file are followed: one guard serves every
wallet on its chain.

After a recovery, the account the wallet is filed under follows it (follow_recovery), if the new
owner agreed to take it over: the account then signs in as the new owner, and everything that was
signed in to it is signed out, a thief's with the rest -- web sessions, connected AI apps and
personal access tokens.
"""
import logging
import os
import time
from collections.abc import Callable

from web3 import Web3
from web3.contract import Contract

import tx_history
from db import (
    get_factory_address,
    get_guard_entry,
    get_guard_watch,
    get_json,
    get_unnotified_guard_events,
    get_user_by_id,
    get_wallet_holders,
    guard_tx_has_event,
    has_recovery_claim,
    mark_guard_event_notified,
    rebind_owner_addr,
    record_guard_log,
    revoke_all_mcp_connections,
    revoke_all_refresh_tokens,
    save_guard_watch,
)
from owner_guard import KIND_NAMES, guard_contract, guard_of
from redact import redact

log = logging.getLogger(__name__)

FACTORY_ABI_PATH = "./out/SHFactory.sol/SHFactory.json"
WALLET_ABI_PATH = "./out/SessionHandler.sol/SessionHandler.json"

# Every event the guard emits. All of them are recorded and told: each is either something a thief
# with the owner key would do, or something a second key did that the owner must know about.
EVENTS = (
    "ProtectionOn", "ProtectionOff", "GuardianChanged", "WaitChanged", "NoWaitChanged", "Queued", "EntryUsed",
    "Cancelled", "Approved", "Frozen", "Unfrozen", "Recovered", "TurnOffRequested", "TurnOffCancelled",
    "NoWaitWithdrawal",
)

# Blocks per eth_getLogs, and requests per chain per keeper pass. Alchemy's free tier refuses a log
# search over more than 10 blocks, so that is the default; a paid RPC can take thousands. 10 x 100 is
# 1,000 blocks a pass: four minutes of Arbitrum's, over three hours of Ethereum's, so a keeper that
# was down catches up. Set from the environment because they belong to the RPC, not the code.
LOG_BLOCKS = max(1, int(os.getenv("GUARD_LOG_BLOCKS", "10")))
LOG_CHUNKS = max(1, int(os.getenv("GUARD_LOG_CHUNKS", "100")))


def web_app_url() -> str:
    """The web app's address (WEB_APP_URL, else the first CORS origin), as the bot finds it."""
    explicit = os.getenv("WEB_APP_URL", "").strip()
    if explicit:
        return explicit.rstrip("/")
    origins = [o.strip() for o in os.getenv("CORS_ORIGINS", "http://localhost:3000").split(",") if o.strip()]
    return (origins[0] if origins else "http://localhost:3000").rstrip("/")


def guard_link(chain_id: int, account: str, entry: str | None = None, action: str | None = None) -> str:
    """
    The web app's guard page for one wallet: where a second key cancels a change (`entry`) or freezes
    the wallet (`action` "freeze"). The page reads the chain itself, so the link works while Mitfah's
    server is down.
    """
    url = f"{web_app_url()}/guard?chain={chain_id}&wallet={account}"
    if entry:
        url += f"&entry={entry}"
    if action:
        url += f"&do={action}"
    return url


# ── Reading the guard's logs ──────────────────────────────────────────────────


def chain_guard(w3: Web3, chain_id: int) -> str | None:
    """The guard the protocol on `chain_id` deploys wallets with (its factory's OWNER_GUARD), or None."""
    try:
        factory = w3.eth.contract(address=get_factory_address(chain_id), abi=get_json(FACTORY_ABI_PATH)["abi"])
        address = factory.functions.OWNER_GUARD().call()
    except Exception:  # noqa: BLE001 -- no factory, or one from before owner-key protection
        return None
    return None if int(address, 16) == 0 else Web3.to_checksum_address(address)


def _topics(guard: Contract) -> list[str]:
    """The topic0 of every event in EVENTS: what one log search asks for, all at once."""
    topics = []
    for name in EVENTS:
        topic = guard.events[name]().topic
        topics.append(topic if isinstance(topic, str) else Web3.to_hex(topic))
    return topics


def _jsonable(value):
    """An event argument as JSON: bytes as 0x hex, an integer past JavaScript's exact range as text."""
    if isinstance(value, (bytes, bytearray)):
        return "0x" + bytes(value).hex()
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value if abs(value) < 2**53 else str(value)
    return value


def decode_logs(guard: Contract, logs: list) -> list[tuple[str, dict, dict]]:
    """(event name, JSON-ready args, the log) for every log of `guard` in `logs`, in their order."""
    out = []
    for raw in logs:
        if Web3.to_checksum_address(raw["address"]) != guard.address:
            continue
        for name in EVENTS:
            try:
                event = guard.events[name]().process_log(raw)
            except Exception:  # noqa: BLE001 -- not this event
                continue
            out.append((name, {k: _jsonable(v) for k, v in event["args"].items()}, raw))
            break
    return out


def record_logs(
    w3: Web3, chain_id: int, guard: Contract, logs: list, only_account: str | None = None, history: bool = True
) -> list[int]:
    """
    Records each of `guard`'s logs about a wallet Mitfah has on file, with what it does to the changes
    queued on it, and follows a recovery. A log recorded before is skipped.

    @param only_account  Record only events about this wallet (the API, confirming one user's
                         transaction); None for all of them (the keeper).
    @param history       Whether a guard transaction Mitfah didn't record gets a History row, as one
                         seen on chain ('guard'). The API records its own, with who made it.
    @return              The ids of the events recorded now.
    """
    recorded: list[int] = []
    block_times: dict[int, int] = {}
    read_times: set[int] = set()   # the blocks whose time was read, not guessed
    new_txs: dict[str, str] = {}   # transaction -> the wallet its events are about
    for name, args, raw in decode_logs(guard, logs):
        account = Web3.to_checksum_address(args["account"])
        if only_account is not None and account != only_account:
            continue
        holders = get_wallet_holders(chain_id, account)
        if not holders:
            continue
        block = raw["blockNumber"]
        if block not in block_times:
            try:
                block_times[block] = int(w3.eth.get_block(block)["timestamp"])
                read_times.add(block)
            except Exception:  # noqa: BLE001 -- a close-enough time is better than no record
                block_times[block] = int(time.time())
        tx_hash = Web3.to_hex(raw["transactionHash"])
        event_id = record_guard_log(
            chain_id, account, name, args, tx_hash, raw["logIndex"], block, block_times[block]
        )
        if event_id is None:
            continue
        recorded.append(event_id)
        new_txs.setdefault(tx_hash, account)
        if name == "Recovered":
            mined_at = block_times[block] if block in read_times else None
            follow_recovery(w3, chain_id, account, Web3.to_checksum_address(args["newOwner"]), mined_at)
    if history:
        for tx_hash, account in new_txs.items():
            _record_history(w3, chain_id, guard.address, tx_hash, account)
    return recorded


def _record_history(w3: Web3, chain_id: int, guard_address: str, tx_hash: str, account: str):
    """
    A History row for a transaction to the guard that Mitfah didn't record itself: a guardian's
    freeze, a change queued from a block explorer. record_guard_tx skips a hash the user already has
    a row for (the app's own owner transactions), and anything not sent to the guard -- a withdrawal
    or an approved change is a call to the wallet, which the History tab lists anyway.
    """
    try:
        receipt = w3.eth.get_transaction_receipt(tx_hash)
    except Exception:  # noqa: BLE001 -- best effort; the event itself is recorded
        return
    if receipt["to"] is None or Web3.to_checksum_address(receipt["to"]) != guard_address:
        return
    wallet = w3.eth.contract(address=account, abi=get_json(WALLET_ABI_PATH)["abi"])
    for user_id in get_wallet_holders(chain_id, account):
        tx_history.record_guard_tx(w3, user_id, chain_id, wallet, guard_address, tx_hash, receipt, source="guard")


def record_receipt(w3: Web3, chain_id: int, guard: Contract, receipt, account: str) -> list[int]:
    """
    The API's way in: records the guard's events about `account` in one transaction's receipt. Its
    History row is the caller's to write, since the caller knows who sent it.
    """
    return record_logs(w3, chain_id, guard, receipt["logs"], only_account=account, history=False)


def record_owner_receipt(w3: Web3, chain_id: int, wallet: Contract, receipt) -> None:
    """
    Records the guard's events in the receipt of an owner transaction sent to the wallet or one of its
    modules -- an approval used, a waiting change run, a no-wait withdrawal -- so what is waiting is
    right as soon as it lands, not only once the keeper's watcher reads the block. Above all, an
    approval that ran a change also queued used that copy up on chain (EntryUsed), and it comes off
    the list at once rather than at the keeper's next pass.

    A wallet without a guard, or a receipt with none of its events, records nothing. A failure is
    logged, never raised: the transaction is confirmed either way, and the watcher records it later.
    """
    try:
        guard = guard_of(w3, wallet)
        if guard is not None:
            record_receipt(w3, chain_id, guard, receipt, wallet.address)
    except Exception as e:  # noqa: BLE001 -- see above
        log.warning("Could not record the guard's events of a confirmed owner transaction: %s", redact(e))


def scan(w3: Web3, chain_id: int) -> int:
    """
    The keeper's way in: reads the guard's logs on `chain_id` from where the last pass stopped, at
    most LOG_CHUNKS searches of LOG_BLOCKS blocks, and records them. A guard seen for the first time
    (a new deployment) is read from LOG_BLOCKS x LOG_CHUNKS blocks back, then onwards.

    The place is saved after every search, so a failing RPC loses nothing: the next pass starts
    where this one stopped.

    @return  How many events were recorded.
    """
    guard_address = chain_guard(w3, chain_id)
    if guard_address is None:
        return 0
    guard = guard_contract(w3, guard_address)
    head = w3.eth.block_number
    watch = get_guard_watch(chain_id)
    if watch is None or watch["guard"] != guard_address:
        start = max(0, head - LOG_BLOCKS * LOG_CHUNKS + 1)
    else:
        start = watch["next_block"]
    topics = _topics(guard)
    recorded = 0
    for _ in range(LOG_CHUNKS):
        if start > head:
            break
        end = min(head, start + LOG_BLOCKS - 1)
        logs = w3.eth.get_logs({"address": guard_address, "fromBlock": start, "toBlock": end, "topics": [topics]})
        recorded += len(record_logs(w3, chain_id, guard, logs))
        start = end + 1
        save_guard_watch(chain_id, guard_address, start)
    return recorded


# ── Following a recovery ──────────────────────────────────────────────────────


def follow_recovery(w3: Web3, chain_id: int, account: str, new_owner: str, mined_at: int | None = None) -> list[int]:
    """
    Moves a recovered wallet's account to its new owner, once the chain agrees the wallet is theirs
    and the new owner agreed to take the account over.

    The guardian and a passkey together -- two of the user's keys, neither of them the owner key --
    handed the wallet to `new_owner`. So the account the wallet is filed under now signs in as
    `new_owner`: its contacts, passkeys, Telegram link and History come along, and the old owner
    address (lost, or a thief's) signs in to nothing. Everything signed in to the account is signed
    out: its web sessions, every AI app connected to it and every personal access token, since
    whoever held the old owner key could have made any of them. The Telegram link stays, as the new
    owner's consent says; the recovery alert asks the user to check which chat it is.

    Only with the new owner's say-so. Anyone holding both second keys of a wallet can hand it to any
    address, so a wallet "recovered" to a stranger's address must not pull the stranger in:
      - if `new_owner` already has an account of its own, nothing moves: two accounts can't sign in
        as one address, and filing the wallet under that account would plant it there -- over the
        wallet that account holds on this network -- to be taken back later with what was paid in;
      - otherwise the account moves only if `new_owner` signed a consent to take over this account
        with this wallet (db.has_recovery_claim, saved by POST /api/wallet/guard/recover/prepare).
        Without one, the stranger's first sign-in would open an account those second keys still
        reach -- its passkeys sign in too.
    When nothing moves, the account stays as it was, and the recovery stands on chain.

    @param mined_at  When the recovery mined (its block's time), to match a claim's deadline; None
                     when unknown.
    @return  The accounts that now sign in as `new_owner` because of this.
    """
    try:
        wallet = w3.eth.contract(address=account, abi=get_json(WALLET_ABI_PATH)["abi"])
        if Web3.to_checksum_address(wallet.functions.owner().call()) != new_owner:
            return []   # handed on again since: the latest owner's own event decides
    except Exception as exc:  # noqa: BLE001 -- the account stays as it is; the recovery stands on chain
        log.warning("chain %s: could not read the owner of %s: %s", chain_id, account, redact(exc))
        return []
    moved = []
    for user_id in get_wallet_holders(chain_id, account):
        user = get_user_by_id(user_id)
        if user is None or user["owner_addr"] == new_owner:
            continue
        if not has_recovery_claim(chain_id, account, user_id, new_owner, mined_at):
            log.warning(
                "chain %s: %s recovered to %s, which never agreed to take over account %s; left as it was",
                chain_id, account, new_owner, user_id,
            )
            continue
        if rebind_owner_addr(user_id, new_owner):
            revoke_all_refresh_tokens(user_id)
            revoke_all_mcp_connections(user_id)
            log.info("chain %s: %s recovered; account %s now signs in as %s", chain_id, account, user_id, new_owner)
            moved.append(user_id)
        else:
            log.warning(
                "chain %s: %s recovered to %s, which another account signs in as; left under account %s",
                chain_id, account, new_owner, user_id,
            )
    return moved


# ── Telling the owner ─────────────────────────────────────────────────────────


def _when(at: int) -> str:
    return time.strftime("%d %b %Y, %H:%M UTC", time.gmtime(at))


def _in(seconds: int) -> str:
    if seconds <= 0:
        return "now"
    return f"in {tx_history.describe_wait(seconds if seconds < 3_600 else seconds - seconds % 3_600)}"


def _by(kind) -> str:
    return f"your {KIND_NAMES.get(int(kind), 'second key')}"


def event_text(w3: Web3, chain_id: int, user_id: int, event: dict) -> str | None:
    """
    What to tell the owner about one recorded event, in plain words, with the link to act on it
    where there is something to do. None for an event not worth a message.

    @param event  A guard_events row (db.get_guard_events), args parsed.
    """
    name, args, account = event["event"], event["args"], event["account"]
    guard_address = None
    wallet = w3.eth.contract(address=account, abi=get_json(WALLET_ABI_PATH)["abi"])

    def call_text(target: str, data_hex: str) -> str:
        nonlocal guard_address
        if guard_address is None:
            guard_address = wallet.functions.OWNER_GUARD().call()
        return tx_history.describe_guarded_call(
            w3, user_id, chain_id, wallet, guard_address, target, bytes.fromhex(data_hex.removeprefix("0x"))
        )

    if name == "Queued":
        ready_at = int(args["readyAt"])
        return (
            f"A change is waiting on your wallet: {call_text(args['target'], args['data'])}. It can run from "
            f"{_when(ready_at)} ({_in(ready_at - int(time.time()))}). If you didn't ask for this, someone has "
            f"your owner key: cancel it with your passkey or guardian: {guard_link(chain_id, account, args['id'])}"
        )
    if name == "NoWaitWithdrawal":
        ticker, decimals = tx_history.token_label(w3, user_id, chain_id, args["token"], ask_token=False)
        amount = int(args["amount"])
        remaining = int(args["remaining"])
        shown = tx_history.amount_text(amount, decimals) if decimals is not None else f"{amount} units of"
        left = tx_history.amount_text(remaining, decimals) if decimals is not None else f"{remaining} units"
        return (
            f"{shown} {ticker} left your wallet with no wait, on your owner key alone. {left} more can leave "
            f"the same way until the day is up. If this wasn't you, freeze the wallet now: "
            f"{guard_link(chain_id, account, action='freeze')}"
        )
    if name == "TurnOffRequested":
        return (
            f"Someone with your owner key asked to turn theft protection off. It can be turned off from "
            f"{_when(int(args['turnOffAt']))}. If this wasn't you, call it off with your owner key and a second "
            f"key, or recover the wallet: {guard_link(chain_id, account)}"
        )
    if name == "Approved":
        return (
            f"This ran at once, approved by {_by(args['by'])}: {call_text(args['target'], args['data'])}. If this "
            f"wasn't you, freeze the wallet now: {guard_link(chain_id, account, action='freeze')}"
        )
    if name == "EntryUsed":
        if guard_tx_has_event(chain_id, event["tx_hash"], account, "Approved"):
            return None   # an approval used up a queued copy of the call it ran: the Approved alert says it
        entry = get_guard_entry(chain_id, args["id"])
        what = call_text(entry["target"], entry["data"]) if entry else "a change that waited"
        return f"A waiting change ran: {what}."
    if name == "Cancelled":
        entry = get_guard_entry(chain_id, args["id"])
        what = call_text(entry["target"], entry["data"]) if entry else "a waiting change"
        return f"Cancelled by {_by(args['by'])}: {what}."
    if name == "Frozen":
        return (
            f"Your wallet is frozen, by {_by(args['by'])}. Everything that was waiting is cancelled, nothing "
            "leaves on the owner key alone, and every change needs a second key until you unfreeze it."
        )
    if name == "Unfrozen":
        return "Your wallet is unfrozen. Changes queued before the freeze stay cancelled."
    if name == "Recovered":
        recovered = f"Your wallet now belongs to {args['newOwner']}, recovered with your guardian and a passkey."
        user = get_user_by_id(user_id)
        if user is None or user["owner_addr"] != Web3.to_checksum_address(args["newOwner"]):
            return recovered   # the account didn't follow it (follow_recovery): nothing was signed out
        return (
            f"{recovered} Everything signed in to your Mitfah account was signed out, connected AI apps and "
            "access tokens too: sign in again with that address or your passkey. This Telegram link stays, so "
            "check in Settings that it is your own chat."
        )
    if name == "TurnOffCancelled":
        return "The request to turn theft protection off was called off."
    if name == "ProtectionOff":
        return "Theft protection is off: your owner key acts at once again."
    if name == "ProtectionOn":
        return (
            f"Theft protection is on: owner changes wait {tx_history.describe_wait(int(args['waitSeconds']))}, "
            f"and {tx_history.describe_share(int(args['noWaitBps']))}."
        )
    if name == "GuardianChanged":
        if int(args["guardian"], 16) == 0:
            return "Your wallet no longer has a guardian: its passkeys are its only second keys."
        return f"Your guardian is now {args['guardian']}."
    if name == "WaitChanged":
        return f"Owner changes now wait {tx_history.describe_wait(int(args['waitSeconds']))}."
    if name == "NoWaitChanged":
        share = tx_history.describe_share(int(args["noWaitBps"]))
        return f"The no-wait share changed: {share}."
    return None


def notify(w3: Web3, chain_id: int, tell: Callable[[int, int, str], None]) -> int:
    """
    Tells each owner about every event on `chain_id` nobody has been told about, oldest first, and
    marks it told. One that can't be worded is marked told all the same, so it can't block the rest.

    @param tell  (user_id, chain_id, text) -> None: the keeper's Telegram message, best effort.
    @return      How many events were told.
    """
    told = 0
    for event in get_unnotified_guard_events(chain_id):
        try:
            for user_id in get_wallet_holders(chain_id, event["account"]):
                text = event_text(w3, chain_id, user_id, event)
                if text:
                    tell(user_id, chain_id, f"Theft protection: {text}")
        except Exception as exc:  # noqa: BLE001 -- one event must not stop the others
            log.warning("chain %s: could not tell about guard event %s: %s", chain_id, event["id"], redact(exc))
        mark_guard_event_notified(event["id"])
        told += 1
    return told


def watch(w3: Web3, chain_id: int, tell: Callable[[int, int, str], None]) -> dict[str, int]:
    """One keeper pass over one chain's guard: read what's new, then tell. @return {"recorded", "told"}."""
    recorded = scan(w3, chain_id)
    return {"recorded": recorded, "told": notify(w3, chain_id, tell)}
