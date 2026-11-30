"""
Owner-key protection: the events each wallet's OwnerGuard emitted, the changes queued on it, how
far the keeper has read each chain's guard, and new owners' consents to take over a recovered
wallet's account (see schema._migrate_owner_guard). The chain holds the rules and the settings;
guard_watch.py decides what is recorded and when.

Two processes write here: the keeper as it reads the guard's logs, and the API from the receipts of
transactions it saw. Both record a log once (its chain, transaction and index are unique), so either
may come first; the keeper alone marks an event told.
"""
import json
import time

from db import get_db


# Events that end every change waiting on a wallet: each starts a new epoch on the guard.
_VOIDING = ("Frozen", "Unfrozen", "Recovered", "ProtectionOff")


def record_guard_log(
    chain_id: int, account: str, event: str, args: dict, tx_hash: str, log_index: int, block: int,
    mined_at: int | None,
) -> int | None:
    """
    Records one event of a wallet's guard, and what it does to the changes queued on the wallet, in
    one transaction: a Queued event adds a waiting change, EntryUsed and Cancelled end the one queued
    under its id, Approved ends any queued copy of the call it ran, and a new epoch (_VOIDING) ends
    them all.

    Nothing happens for a log already recorded, so reading the same blocks twice, or a receipt the
    keeper has also read, changes nothing.

    @param args  The event's arguments, JSON-ready (addresses checksummed, bytes as 0x hex).
    @return      The new event's id, or None if this log was already recorded.
    """
    db = get_db()
    try:
        cur = db.execute(
            "INSERT OR IGNORE INTO guard_events "
            "(chain_id, account, event, args, tx_hash, log_index, block, mined_at, seen_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (chain_id, account, event, json.dumps(args, sort_keys=True), tx_hash, log_index, block, mined_at,
             int(time.time())),
        )
        if not cur.rowcount:
            db.commit()
            return None
        event_id = cur.lastrowid
        if event == "Queued":
            db.execute(
                "INSERT OR IGNORE INTO guard_entries "
                "(chain_id, account, id, target, data, ready_at, queued_tx, queued_at, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'waiting')",
                (chain_id, account, args["id"], args["target"], args["data"], args["readyAt"], tx_hash, mined_at),
            )
        elif event in ("EntryUsed", "Cancelled"):
            waiting = db.execute(
                "SELECT ready_at FROM guard_entries WHERE chain_id = ? AND id = ? AND status = 'waiting' "
                "ORDER BY ready_at DESC LIMIT 1",
                (chain_id, args["id"]),
            ).fetchone()
            if waiting is not None:
                db.execute(
                    "UPDATE guard_entries SET status = ?, closed_tx = ? WHERE chain_id = ? AND id = ? AND ready_at = ?",
                    ("used" if event == "EntryUsed" else "cancelled", tx_hash, chain_id, args["id"], waiting["ready_at"]),
                )
        elif event == "Approved":
            # A second key's approval ran a call that may also be queued. The guard leaves that queued
            # copy in place, so once ready it would offer the same change again -- a second withdrawal
            # of the same amount, say. It is done, so it is no longer listed as waiting. (On chain it
            # stays until it expires: only the owner key could run it, and only exactly as queued.)
            db.execute(
                "UPDATE guard_entries SET status = 'used', closed_tx = ? "
                "WHERE chain_id = ? AND account = ? AND target = ? AND data = ? AND status = 'waiting'",
                (tx_hash, chain_id, account, args["target"], args["data"]),
            )
        elif event in _VOIDING:
            db.execute(
                "UPDATE guard_entries SET status = 'void', closed_tx = ? "
                "WHERE chain_id = ? AND account = ? AND status = 'waiting'",
                (tx_hash, chain_id, account),
            )
        db.commit()
        return event_id
    except Exception:
        db.rollback()   # never leave the write lock held (see db.users.create_user)
        raise


def _event(row) -> dict:
    out = dict(row)
    out["args"] = json.loads(out["args"])
    return out


def get_guard_events(chain_id: int, account: str, limit: int = 20) -> list[dict]:
    """A wallet's latest guard events, newest first."""
    rows = get_db().execute(
        "SELECT * FROM guard_events WHERE chain_id = ? AND account = ? ORDER BY block DESC, log_index DESC LIMIT ?",
        (chain_id, account, limit),
    ).fetchall()
    return [_event(r) for r in rows]


def get_unnotified_guard_events(chain_id: int, limit: int = 100) -> list[dict]:
    """Events on `chain_id` nobody has been told about yet, oldest first."""
    rows = get_db().execute(
        "SELECT * FROM guard_events WHERE chain_id = ? AND notified_at IS NULL ORDER BY block, log_index LIMIT ?",
        (chain_id, limit),
    ).fetchall()
    return [_event(r) for r in rows]


def mark_guard_event_notified(event_id: int):
    """Marks an event told, so it is never told twice."""
    db = get_db()
    db.execute("UPDATE guard_events SET notified_at = ? WHERE id = ?", (int(time.time()), event_id))
    db.commit()


# ── Queued changes ────────────────────────────────────────────────────────────


def get_guard_entry(chain_id: int, entry: str) -> dict | None:
    """The latest change queued under `entry`, whatever became of it."""
    row = get_db().execute(
        "SELECT * FROM guard_entries WHERE chain_id = ? AND id = ? ORDER BY ready_at DESC LIMIT 1", (chain_id, entry)
    ).fetchone()
    return dict(row) if row else None


def get_waiting_guard_entries(chain_id: int, account: str) -> list[dict]:
    """The changes still waiting on a wallet, the soonest ready first."""
    rows = get_db().execute(
        "SELECT * FROM guard_entries WHERE chain_id = ? AND account = ? AND status = 'waiting' ORDER BY ready_at",
        (chain_id, account),
    ).fetchall()
    return [dict(r) for r in rows]


# ── The keeper's place in each chain's logs ───────────────────────────────────


def get_guard_watch(chain_id: int) -> dict | None:
    """{"guard", "next_block"} for a chain the keeper has read, or None."""
    row = get_db().execute("SELECT guard, next_block FROM guard_watch WHERE chain_id = ?", (chain_id,)).fetchone()
    return dict(row) if row else None


def save_guard_watch(chain_id: int, guard: str, next_block: int):
    """Records the block the keeper reads `guard`'s logs from next."""
    db = get_db()
    db.execute(
        "INSERT OR REPLACE INTO guard_watch (chain_id, guard, next_block) VALUES (?, ?, ?)",
        (chain_id, guard, next_block),
    )
    db.commit()


# ── Following a recovery ──────────────────────────────────────────────────────


def get_wallet_holders(chain_id: int, address: str) -> list[int]:
    """The accounts that have `address` filed as their wallet on `chain_id` (normally one)."""
    rows = get_db().execute(
        "SELECT user_id FROM session_handlers WHERE chain_id = ? AND lower(address) = lower(?) ORDER BY user_id",
        (chain_id, address),
    ).fetchall()
    return [r["user_id"] for r in rows]


def save_recovery_claim(
    chain_id: int, account: str, user_id: int, new_owner: str, deadline: int, issued_at: int, signature: str
):
    """
    Records the new owner's signed consent to take over account `user_id` with its wallet `account`,
    for a recovery whose signature lasts until `deadline`. All addresses checksummed.
    """
    db = get_db()
    db.execute(
        "INSERT INTO guard_recovery_claims "
        "(chain_id, account, user_id, new_owner, deadline, issued_at, signature, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (chain_id, account, user_id, new_owner, deadline, issued_at, signature, int(time.time())),
    )
    db.commit()


def has_recovery_claim(chain_id: int, account: str, user_id: int, new_owner: str, mined_at: int | None) -> bool:
    """
    Whether `new_owner` consented to take over account `user_id` with its wallet `account` for a
    recovery that could have mined at `mined_at`: a claim whose deadline isn't before it (the guard
    refuses a recovery after its deadline). `mined_at` None (the block's time couldn't be read) takes
    any claim for the same wallet, account and new owner.
    """
    row = get_db().execute(
        "SELECT 1 FROM guard_recovery_claims WHERE chain_id = ? AND lower(account) = lower(?) AND user_id = ? "
        "AND lower(new_owner) = lower(?) AND (? IS NULL OR deadline >= ?) LIMIT 1",
        (chain_id, account, user_id, new_owner, mined_at, mined_at),
    ).fetchone()
    return row is not None


def rebind_owner_addr(user_id: int, new_owner: str) -> bool:
    """
    Makes `new_owner` the address account `user_id` signs in as. False when another account already
    signs in as it (owner_addr is unique): the caller decides what happens then.
    """
    db = get_db()
    taken = db.execute("SELECT id FROM users WHERE owner_addr = ? AND id != ?", (new_owner, user_id)).fetchone()
    if taken is not None:
        return False
    db.execute("UPDATE users SET owner_addr = ? WHERE id = ?", (new_owner, user_id))
    db.commit()
    return True


