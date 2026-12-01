"""
The database's schema and its numbered migrations: init_db brings any wallet.db up to date.
"""
import sqlite3
import time

from constants import (
    CHAIN_ID_ANVIL,
    CHAIN_ID_ARBITRUM,
    CHAIN_ID_BSC,
    CHAIN_ID_CELO,
    CHAIN_ID_MAINNET,
    CHAIN_ID_SEPOLIA,
)
from db import DB_PATH, get_db

# The per-network token tables that supported_tokens replaced, and the chain each one held. Only
# _migrate_token_tables reads this, to carry an older wallet.db's rows across.
_LEGACY_TOKEN_TABLES: dict[str, int] = {
    "anvil_tokens": CHAIN_ID_ANVIL,
    "mainnet_tokens": CHAIN_ID_MAINNET,
    "sepolia_tokens": CHAIN_ID_SEPOLIA,
    "bsc_tokens": CHAIN_ID_BSC,
    "celo_tokens": CHAIN_ID_CELO,
    "arbitrum_tokens": CHAIN_ID_ARBITRUM,
}


def _migrate_add_chain_id(db: sqlite3.Connection):
    """
    Adds chain_id to session_handlers and session_keys on a database created before wallets were
    per-chain, preserving existing rows.

    CREATE TABLE IF NOT EXISTS never alters an existing table, so without this an older wallet.db
    would keep its single-wallet-per-user shape and every write would fail on the missing column.

    The chain for an existing row is recovered from user_network, which is where that user's only
    wallet must have been (there was nowhere else to put one). A row whose user has no
    user_network entry cannot be placed on any chain and is dropped -- it was already unusable,
    since load_network_config raises for such a user before any wallet lookup happens.
    """
    for table, extra_cols, key_cols in (
        ("session_handlers", "address TEXT NOT NULL", "chat_id, chain_id"),
        (
            "session_keys",
            "target TEXT NOT NULL, key_address TEXT NOT NULL, key_ciphertext TEXT NOT NULL",
            "chat_id, chain_id, target",
        ),
    ):
        cols = [r[1] for r in db.execute(f"PRAGMA table_info({table})").fetchall()]
        if not cols or "chain_id" in cols:
            continue  # fresh install (init_db creates it correctly) or already migrated

        carried = [c for c in cols if c != "chain_id"]
        select_cols = ", ".join(f"old.{c}" for c in carried)
        db.executescript(f"""
            ALTER TABLE {table} RENAME TO {table}_old;
            CREATE TABLE {table} (
                chat_id INTEGER NOT NULL,
                chain_id INTEGER NOT NULL,
                {extra_cols},
                PRIMARY KEY ({key_cols})
            );
            INSERT OR REPLACE INTO {table} (chat_id, chain_id, {", ".join(carried)})
            SELECT old.chat_id, c.chain_id, {select_cols}
            FROM {table}_old old
            JOIN user_network un ON un.chat_id = old.chat_id
            JOIN chains c ON c.name = un.chain_name;
            DROP TABLE {table}_old;
        """)
        print(f"Migrated {table} to be per-chain (chat_id, chain_id).")
    db.commit()


_IDENTITY_TABLES = (
    # table, the columns that follow user_id, the primary key
    ("session_handlers", "chain_id INTEGER NOT NULL, address TEXT NOT NULL", "user_id, chain_id"),
    ("user_network", "chain_name TEXT NOT NULL", "user_id"),
    ("contacts", "name TEXT NOT NULL, address TEXT NOT NULL", "user_id, name"),
    (
        "session_keys",
        "chain_id INTEGER NOT NULL, target TEXT NOT NULL, key_address TEXT NOT NULL, "
        "key_ciphertext TEXT NOT NULL",
        "user_id, chain_id, target",
    ),
)


def _migrate_chat_id_to_user_id(db: sqlite3.Connection):
    """
    Replaces the `chat_id` key with `user_id` across every per-user table, minting a `users` row
    for each distinct legacy chat ID.

    Identity used to BE the Telegram chat ID. It is now an application account that a Telegram
    chat may be bound to, because the same person reaches this system from the web app too. So
    each legacy chat_id becomes a `users` row whose id is freshly allocated from 1, with the old
    value preserved in `telegram_chat_id` -- that is what keeps the existing Telegram user linked
    to their own wallet after the switch.

    Fresh ids (rather than carrying the chat IDs over as user IDs) are what let the id space stay
    clean: with Telegram IDs confined to their own column, a generated user id can never collide
    with one, so no high-offset autoincrement is needed.

    Also rewrites the LangGraph checkpoint tables, whose thread_id was str(chat_id). It becomes
    "{user_id}:{chain_id}" -- see chat() for why the chain belongs in the key. The chain is
    recovered from user_network, the same rule _migrate_add_chain_id already uses; a user with no
    user_network row has their checkpoints dropped, consistent with that migration, since such a
    user cannot reach the agent at all (load_network_config raises first).

    MUST run after _migrate_add_chain_id, which still expects the chat_id columns.
    """
    cols = [r[1] for r in db.execute("PRAGMA table_info(session_handlers)").fetchall()]
    if not cols or "user_id" in cols:
        return  # fresh install (init_db creates it correctly) or already migrated

    db.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            owner_addr       TEXT UNIQUE,
            telegram_chat_id INTEGER UNIQUE,
            created_at       INTEGER NOT NULL
        )
    """)

    # Every chat_id that appears anywhere, so a user known only from contacts still gets an account.
    legacy = [
        row[0]
        for row in db.execute("""
            SELECT chat_id FROM session_handlers
            UNION SELECT chat_id FROM session_keys
            UNION SELECT chat_id FROM user_network
            UNION SELECT chat_id FROM contacts
            ORDER BY chat_id
        """).fetchall()
    ]
    now = int(time.time())
    for chat_id in legacy:
        db.execute(
            "INSERT OR IGNORE INTO users (telegram_chat_id, created_at) VALUES (?, ?)",
            (chat_id, now),
        )

    for table, extra_cols, key_cols in _IDENTITY_TABLES:
        existing = [r[1] for r in db.execute(f"PRAGMA table_info({table})").fetchall()]
        carried = [c for c in existing if c != "chat_id"]
        db.executescript(f"""
            ALTER TABLE {table} RENAME TO {table}_old;
            CREATE TABLE {table} (
                user_id INTEGER NOT NULL,
                {extra_cols},
                PRIMARY KEY ({key_cols})
            );
            INSERT OR REPLACE INTO {table} (user_id, {", ".join(carried)})
            SELECT u.id, {", ".join(f"old.{c}" for c in carried)}
            FROM {table}_old old
            JOIN users u ON u.telegram_chat_id = old.chat_id;
            DROP TABLE {table}_old;
        """)

    # thread_id: str(chat_id) -> "{user_id}:{chain_id}". Only rewritten for users whose chain is
    # known; anything else is orphaned history and is deleted rather than left under a key nothing
    # will ever look up again.
    for table in ("checkpoints", "writes"):
        if not db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone():
            continue
        db.execute(f"""
            UPDATE {table} SET thread_id = (
                SELECT u.id || ':' || c.chain_id
                FROM users u
                JOIN user_network un ON un.user_id = u.id
                JOIN chains c ON c.name = un.chain_name
                WHERE CAST(u.telegram_chat_id AS TEXT) = {table}.thread_id
            )
            WHERE EXISTS (
                SELECT 1 FROM users u
                JOIN user_network un ON un.user_id = u.id
                JOIN chains c ON c.name = un.chain_name
                WHERE CAST(u.telegram_chat_id AS TEXT) = {table}.thread_id
            )
        """)

    db.commit()
    print(f"Migrated identity from chat_id to user_id ({len(legacy)} user(s) created).")


def _migrate_token_tables(db: sqlite3.Connection):
    """
    Moves the rows of the old per-network token tables (mainnet_tokens, sepolia_tokens, ...) into
    supported_tokens under their chain ID, then drops the old tables.

    Anvil's rows matter most: they come from the deploy broadcast, not seed_data, so re-seeding
    would not bring them back without the broadcast. The seeded chains' rows are replaced by
    seed_reference_data anyway, but are carried too so init_db alone leaves nothing unlisted.

    MUST run after supported_tokens exists.
    """
    for table, chain_id in _LEGACY_TOKEN_TABLES.items():
        if not db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone():
            continue  # fresh install, or already migrated
        db.execute(
            f"INSERT OR REPLACE INTO supported_tokens (chain_id, ticker, address) "
            f"SELECT ?, ticker, address FROM {table}",
            (chain_id,),
        )
        db.execute(f"DROP TABLE {table}")
        print(f"Migrated {table} into supported_tokens (chain {chain_id}).")
    db.commit()


def _migrate_transaction_direction(db: sqlite3.Connection):
    """
    Adds `direction` and `movements_read` to a transactions table that predates the History tab's
    filters. Mitfah's own rows get their movements read later, a few per read of the tab
    (tx_history.read_movements). Outside rows are deleted, and every wallet's explorer search
    starts over: they are copies of explorer data, and the search writes them again with their
    movements.

    MUST run after the transactions and history_sync tables exist.
    """
    cols = [r[1] for r in db.execute("PRAGMA table_info(transactions)").fetchall()]
    if "direction" in cols:
        return
    db.execute("ALTER TABLE transactions ADD COLUMN direction TEXT")
    db.execute("ALTER TABLE transactions ADD COLUMN movements_read INTEGER NOT NULL DEFAULT 0")
    outside = db.execute("DELETE FROM transactions WHERE source = 'outside'").rowcount
    db.execute("DELETE FROM history_sync")
    db.commit()
    print(f"Added transaction directions; {outside} outside row(s) will be searched for again.")


def _migrate_telegram_chain(db: sqlite3.Connection):
    """
    Adds `telegram_chain_id` to users: the network the account last chose with /chain in the one
    Telegram bot. NULL until it chooses, and whenever no Telegram chat is linked.

    Kept apart from user_network, which is the chain the account last deployed on: choosing a chain
    in Telegram must not move what the CLI and the web app read from there.
    """
    cols = [r[1] for r in db.execute("PRAGMA table_info(users)").fetchall()]
    if "telegram_chain_id" in cols:
        return
    db.execute("ALTER TABLE users ADD COLUMN telegram_chain_id INTEGER")
    db.commit()


def _migrate_app_feedback(db: sqlite3.Connection):
    """
    Adds app_feedback: what users told the team about the app with the Telegram bot's /feedback.
    Indexed by account and time, which is how the bot counted each account's feedback against its
    hourly and daily allowance. /feedback went with the bot's chat on 2026-11-30; the table keeps
    what was sent, for whoever runs the service to read.
    """
    db.executescript("""
        CREATE TABLE IF NOT EXISTS app_feedback (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id    INTEGER NOT NULL,
            chain_id   INTEGER,
            source     TEXT NOT NULL,
            text       TEXT NOT NULL,
            created_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_app_feedback_user_time ON app_feedback (user_id, created_at);
    """)
    db.commit()


def _migrate_passkeys(db: sqlite3.Connection):
    """
    Session keys become passkeys (2026-10-20): the app no longer holds any.

    A session key used to be an Ethereum key this server minted, kept encrypted in Vault (its
    ciphertext in session_keys, or pending_session_keys until the owner's grant mined) and signed
    with. It is now a passkey on the user's own device, which signs only after Face ID, a
    fingerprint or a PIN. So both tables are dropped, ciphertexts and all, and the server keeps only
    what is public:

      - passkeys: one row per device the user made a passkey on. key_id is what the wallet files
        the key under (keccak256(abi.encode(qx, qy))), credential_id is how the browser names it,
        public_key the COSE key the approval is verified with, and sign_count the authenticator's
        counter (0 for synced passkeys, which don't keep one). Which wallet a passkey is approved
        on, and until when, lives on chain only (SessionHandler.getSessions).
      - users.webauthn_handle: the account's random 16-byte WebAuthn user handle, made on first use.
        Random rather than the account id, as WebAuthn asks, so a passkey reveals nothing about
        who it belongs to.
      - passkey_challenges: registration challenges, single use and short-lived, kept here rather
        than in memory so a `--reload` between the options and the response loses nothing.
      - sign_requests: a quote offered for a passkey's approval, frozen at offer time. The Telegram
        bot and the API are separate processes: the bot raises the quote, and the API, where the
        approval page posts, signs and sends it. token_hash is the SHA-256 of the Telegram link's
        token (NULL for the web chat, which names the quote under its JWT); `op` and `challenge`
        are the UserOperation built by the latest /api/sign/start and the hash the passkey must
        sign, and sign_id names that build, so an older one can't be finished. `status` is
        'open', 'sending' (claimed by a finish), 'sent', 'failed' or 'cancelled'; one past
        expires_at -- the quote's own expiry -- counts as expired whatever it says.
    """
    columns = [row[1] for row in db.execute("PRAGMA table_info(users)").fetchall()]
    if "webauthn_handle" not in columns:
        db.execute("ALTER TABLE users ADD COLUMN webauthn_handle BLOB")
    db.executescript("""
        DROP TABLE IF EXISTS session_keys;
        DROP TABLE IF EXISTS pending_session_keys;

        CREATE TABLE IF NOT EXISTS passkeys (
            key_id        TEXT PRIMARY KEY,
            user_id       INTEGER NOT NULL,
            credential_id TEXT NOT NULL UNIQUE,
            public_key    BLOB NOT NULL,
            qx            TEXT NOT NULL,
            qy            TEXT NOT NULL,
            sign_count    INTEGER NOT NULL DEFAULT 0,
            device_name   TEXT NOT NULL,
            created_at    INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS passkeys_by_user ON passkeys (user_id, created_at);

        CREATE TABLE IF NOT EXISTS passkey_challenges (
            challenge  TEXT PRIMARY KEY,
            user_id    INTEGER NOT NULL,
            expires_at INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS sign_requests (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            quote_id            TEXT NOT NULL,
            user_id             INTEGER NOT NULL,
            chain_id            INTEGER NOT NULL,
            origin              TEXT NOT NULL,
            token_hash          TEXT UNIQUE,
            telegram_chat_id    INTEGER,
            telegram_message_id INTEGER,
            quote               TEXT NOT NULL,
            created_at          INTEGER NOT NULL,
            expires_at          INTEGER NOT NULL,
            status              TEXT NOT NULL,
            sign_id             TEXT UNIQUE,
            op                  TEXT,
            challenge           TEXT,
            built_at            INTEGER,
            transaction_id      INTEGER,
            outcome             TEXT
        );
        CREATE UNIQUE INDEX IF NOT EXISTS sign_requests_by_quote ON sign_requests (user_id, chain_id, quote_id);
        CREATE INDEX IF NOT EXISTS sign_requests_by_status ON sign_requests (user_id, chain_id, status);
    """)
    db.commit()


def _migrate_chat_to_own_file(db: sqlite3.Connection):
    """
    The agent's conversations move out of wallet.db into a file of their own, wallet-chat.db
    (2026-10-26, chat_memory.py), so their writes no longer wait for this file's one write lock.

    LangGraph's two tables are dropped here, conversations and all, rather than copied: each one
    starts afresh after every transaction anyway (smart_wallet_agent._start_fresh_if_due), and
    the History tab, which is what lasts, stays. Everyone's next message starts a new one.
    """
    db.executescript("""
        DROP TABLE IF EXISTS checkpoints;
        DROP TABLE IF EXISTS writes;
    """)
    db.commit()


def _migrate_recurring_payments(db: sqlite3.Connection):
    """
    Adds recurring_payments (2026-11-12): the schedules each wallet holds on its
    RecurringPaymentModule, as the keeper (keeper.py) and the Controls page need them.

    The chain is the source of truth; a row is a cache of one schedule (getSchedule), refreshed
    whenever the Controls page lists them and whenever the keeper looks, plus what only the app
    knows: how the keeper's last attempt went. One row per (chain, wallet, schedule id); ids are
    never reused on chain, so the key is stable.

      - token / recipient / amount / interval_secs / next_due / end_at: the schedule (amount in
        base units, as text: it can exceed SQLite's 64-bit integers). end_at 0 means no end.
      - status: 'live', 'cancelled' (by the owner), 'finished' (its last payment ran) or 'gone'
        (no longer on chain for another reason: the module was uninstalled).
      - last_tx / last_run_at: the keeper's last payment. last_error / failures / retry_at: why its
        last attempt was refused, how many attempts in a row were, and when it tries again.
    """
    db.executescript("""
        CREATE TABLE IF NOT EXISTS recurring_payments (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id       INTEGER NOT NULL,
            chain_id      INTEGER NOT NULL,
            wallet        TEXT NOT NULL,
            module        TEXT NOT NULL,
            schedule_id   INTEGER NOT NULL,
            token         TEXT NOT NULL,
            recipient     TEXT NOT NULL,
            amount        TEXT NOT NULL,
            interval_secs INTEGER NOT NULL,
            next_due      INTEGER NOT NULL,
            end_at        INTEGER NOT NULL DEFAULT 0,
            status        TEXT NOT NULL,
            last_tx       TEXT,
            last_run_at   INTEGER,
            last_error    TEXT,
            failures      INTEGER NOT NULL DEFAULT 0,
            retry_at      INTEGER,
            created_at    INTEGER NOT NULL,
            updated_at    INTEGER NOT NULL
        );
        CREATE UNIQUE INDEX IF NOT EXISTS recurring_by_schedule
            ON recurring_payments (chain_id, wallet, schedule_id);
        CREATE INDEX IF NOT EXISTS recurring_due ON recurring_payments (chain_id, status, next_due);
        CREATE INDEX IF NOT EXISTS recurring_by_user ON recurring_payments (user_id, chain_id);
    """)
    db.commit()


def _migrate_ai_apps(db: sqlite3.Connection):
    """
    Adds what AI apps connect with, and passkey sign-in (2026-11-19). Claude, Claude Code and ChatGPT
    reach the wallet over MCP (/mcp), signed in through this server's own OAuth (routes/oauth.py,
    mcp_auth.py); a returning user can sign in to the website with a passkey.

      - oauth_requests: one app's request to connect, from /api/oauth/authorize until it is
        approved, denied or expires (10 minutes); then its authorization code, stored as SHA-256
        only, single use, good for 60 seconds. `app` is the known-list entry the request matched
        (mcp_clients.py), never what the app says about itself. binding_hash is the SHA-256 of the
        binding cookie of the browser that started it: only that browser can approve it, so a link
        to someone else's request can't be approved by whoever it is sent to. status: 'open',
        'approved' (a code is out), 'denied', 'used' (the code was exchanged; connection_id names
        what it made).
      - mcp_connections: an app the user allowed, one per approval. revoked_at is set when the
        user disconnects it, or when a used code or refresh token comes back (a stolen copy).
      - mcp_tokens: each connection's access tokens (1 hour) and refresh tokens (30 days, renewed
        on every use), opaque, SHA-256 stored like the web's refresh tokens. issued_by is the hash
        of the code or refresh token that minted the row, so a retried exchange can retire exactly
        what the first try minted. used_at marks a refresh token already exchanged.
      - passkey_signin_challenges: the challenges a passkey sign-in answers. No account is known
        when one is issued, so they live apart from registration's passkey_challenges.
    """
    db.executescript("""
        CREATE TABLE IF NOT EXISTS oauth_requests (
            id              TEXT PRIMARY KEY,
            app             TEXT NOT NULL,
            client_id       TEXT NOT NULL,
            redirect_uri    TEXT NOT NULL,
            state           TEXT,
            code_challenge  TEXT NOT NULL,
            scope           TEXT NOT NULL,
            resource        TEXT NOT NULL,
            binding_hash    TEXT NOT NULL,
            status          TEXT NOT NULL DEFAULT 'open',
            user_id         INTEGER,
            code_hash       TEXT UNIQUE,
            code_expires_at INTEGER,
            connection_id   INTEGER,
            created_at      INTEGER NOT NULL,
            expires_at      INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS mcp_connections (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id      INTEGER NOT NULL,
            app          TEXT NOT NULL,
            client_id    TEXT NOT NULL,
            scope        TEXT NOT NULL,
            created_at   INTEGER NOT NULL,
            last_used_at INTEGER,
            revoked_at   INTEGER
        );
        CREATE INDEX IF NOT EXISTS mcp_connections_by_user ON mcp_connections (user_id, created_at);

        CREATE TABLE IF NOT EXISTS mcp_tokens (
            token_hash    TEXT PRIMARY KEY,
            connection_id INTEGER NOT NULL,
            kind          TEXT NOT NULL,
            issued_by     TEXT NOT NULL,
            created_at    INTEGER NOT NULL,
            expires_at    INTEGER NOT NULL,
            used_at       INTEGER,
            revoked       INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS mcp_tokens_by_connection ON mcp_tokens (connection_id);
        CREATE INDEX IF NOT EXISTS mcp_tokens_by_issuer ON mcp_tokens (issued_by);

        CREATE TABLE IF NOT EXISTS passkey_signin_challenges (
            challenge  TEXT PRIMARY KEY,
            expires_at INTEGER NOT NULL
        );
    """)
    db.commit()


def _migrate_personal_tokens(db: sqlite3.Connection):
    """
    Adds personal access tokens (2026-11-20): what the user's own scripts and agents connect to /mcp
    with, made in Controls rather than through an app's sign-in. A token is an mcp_connections row
    whose app is 'personal', holding one mcp_tokens row of kind 'personal' that lasts 7, 30 or 90
    days; its scope is 'read' (read only) or 'wallet' (read and prepare). `label` is the name the user
    gave it, shown wherever a known app's name would be. Apps that signed in through OAuth leave it
    NULL.
    """
    columns = [row[1] for row in db.execute("PRAGMA table_info(mcp_connections)").fetchall()]
    if "label" not in columns:
        db.execute("ALTER TABLE mcp_connections ADD COLUMN label TEXT")
    db.commit()


def _migrate_agents(db: sqlite3.Connection):
    """
    Adds trading agents (2026-11-24, agents.py): `agents`, what Mitfah keeps about each wallet's agents
    on its AgentModule, and `transactions.agent`, the agent whose trade an 'agent' row is.

    The chain holds an agent's terms and spend; a row holds only what the chain doesn't. `name` is what
    the owner called it (NULL for one added outside Mitfah). seen_epoch / seen_window / seen_spent are
    the agent's record on chain (its epoch, windowStart and spentUsd) when the keeper last looked, and
    `relayed` what Mitfah's own trades of it have charged in seen_window since (agents.settle adds each
    one, in whatever order they land). Spend on chain beyond seen_spent + relayed, with no trade of
    Mitfah's in flight, was made outside Mitfah, and the keeper tells the user (keeper.check_agents).
    Amounts are text: uint128s in 18 decimals, past SQLite's integers. One row per (chain, wallet,
    agent), deleted when the agent leaves the wallet.
    """
    db.executescript("""
        CREATE TABLE IF NOT EXISTS agents (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     INTEGER NOT NULL,
            chain_id    INTEGER NOT NULL,
            wallet      TEXT NOT NULL,
            address     TEXT NOT NULL,
            name        TEXT,
            added_at    INTEGER NOT NULL,
            seen_epoch  INTEGER NOT NULL DEFAULT 0,
            seen_window INTEGER NOT NULL DEFAULT 0,
            seen_spent  TEXT NOT NULL DEFAULT '0',
            relayed     TEXT NOT NULL DEFAULT '0',
            checked_at  INTEGER
        );
        CREATE UNIQUE INDEX IF NOT EXISTS agents_by_address ON agents (chain_id, wallet, address);
        CREATE INDEX IF NOT EXISTS agents_by_user ON agents (user_id, chain_id);
    """)
    columns = [row[1] for row in db.execute("PRAGMA table_info(transactions)").fetchall()]
    if "agent" not in columns:
        db.execute("ALTER TABLE transactions ADD COLUMN agent TEXT")
    db.commit()


def _migrate_contact_passes(db: sqlite3.Connection):
    """
    Keeps each contact's owner signature (2026-11-26): the wallet itself now checks it (PayeeGuard), so
    a passkey's or an agent's op may only pay an address the owner signed for. `signature` is the
    owner's EIP-712 signature over Contact(name, payee, issuedAt) (auth.contact_typed_data), 65 bytes
    as 0x hex, and `issued_at` its issuedAt. Both NULL for a contact saved before this: it was signed
    in the old AddContact form, which the wallet doesn't read and wasn't kept, so it must be signed
    again before it can be paid.

    The contact nonces go: the signed issuedAt, which the server holds to its own clock when saving,
    does their job, and a pass signed once has to stay usable on every chain.
    """
    columns = [row[1] for row in db.execute("PRAGMA table_info(contacts)").fetchall()]
    if "issued_at" not in columns:
        db.execute("ALTER TABLE contacts ADD COLUMN issued_at INTEGER")
    if "signature" not in columns:
        db.execute("ALTER TABLE contacts ADD COLUMN signature TEXT")
    db.execute("DROP TABLE IF EXISTS contact_nonces")
    db.commit()


def _migrate_owner_guard(db: sqlite3.Connection):
    """
    Adds what Mitfah keeps about owner-key protection (2026-11-29, owner_guard.py, guard_watch.py).
    The chain holds every rule and setting; these hold only what the chain can't be asked for.

    `guard_events`: each event a wallet's OwnerGuard emitted for a wallet Mitfah knows, read from the
    guard's logs by the keeper (guard_watch.scan) or from the receipt of a transaction the app saw
    (guard_watch.record_receipt), one row per log. `args` is the event's arguments as JSON, addresses
    checksummed and bytes as 0x hex. `notified_at` is when the owner was told about it on Telegram,
    NULL until then: whichever process records an event, the keeper does the telling, once.

    `guard_entries`: each change queued on a wallet, from its Queued event to its end -- 'waiting',
    then 'used' (it ran), 'cancelled' (a second key cancelled it) or 'void' (a freeze, an unfreeze,
    a recovery or a turn-off ended its epoch). Because the guard lists nothing, this is the only way
    to know what a wallet has waiting. `data` is the plain call, 0x hex. The same call can be queued
    again once it expires or is cancelled, under the same id, so a row is (chain, id, ready_at).

    `guard_watch`: how far the keeper has read each chain's guard. A different guard address (the
    protocol redeployed) starts again from the chain's head.

    `guard_recovery_claims`: a new owner's signed consent to take over an account's wallet and the
    account with it (owner_guard.recovery_consent_message), saved when the recovery is built. After
    a recovery, the account signs in as the new owner only if a claim matches it: same wallet, same
    account, same new owner, and a `deadline` (the recovery signature's) not before the recovery
    mined. `signature` is kept as the proof.

    And a new kind of History row, source 'guard': see the index below.
    """
    db.executescript("""
        CREATE TABLE IF NOT EXISTS guard_events (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            chain_id    INTEGER NOT NULL,
            account     TEXT NOT NULL,
            event       TEXT NOT NULL,
            args        TEXT NOT NULL,
            tx_hash     TEXT NOT NULL,
            log_index   INTEGER NOT NULL,
            block       INTEGER NOT NULL,
            mined_at    INTEGER,
            seen_at     INTEGER NOT NULL,
            notified_at INTEGER
        );
        CREATE UNIQUE INDEX IF NOT EXISTS guard_events_by_log ON guard_events (chain_id, tx_hash, log_index);
        CREATE INDEX IF NOT EXISTS guard_events_by_account ON guard_events (chain_id, account, block);
        CREATE INDEX IF NOT EXISTS guard_events_unnotified ON guard_events (chain_id) WHERE notified_at IS NULL;

        CREATE TABLE IF NOT EXISTS guard_entries (
            chain_id  INTEGER NOT NULL,
            account   TEXT NOT NULL,
            id        TEXT NOT NULL,
            target    TEXT NOT NULL,
            data      TEXT NOT NULL,
            ready_at  INTEGER NOT NULL,
            queued_tx TEXT NOT NULL,
            queued_at INTEGER,
            status    TEXT NOT NULL,
            closed_tx TEXT,
            PRIMARY KEY (chain_id, id, ready_at)
        );
        CREATE INDEX IF NOT EXISTS guard_entries_by_account ON guard_entries (chain_id, account, status);

        CREATE TABLE IF NOT EXISTS guard_watch (
            chain_id   INTEGER PRIMARY KEY,
            guard      TEXT NOT NULL,
            next_block INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS guard_recovery_claims (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            chain_id   INTEGER NOT NULL,
            account    TEXT NOT NULL,
            user_id    INTEGER NOT NULL,
            new_owner  TEXT NOT NULL,
            deadline   INTEGER NOT NULL,
            issued_at  INTEGER NOT NULL,
            signature  TEXT NOT NULL,
            created_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS guard_recovery_claims_by_wallet
            ON guard_recovery_claims (chain_id, account, new_owner);

        -- 'guard' rows in the History tab: a transaction to a wallet's guard that Mitfah didn't make
        -- (a guardian's freeze, a change queued from a block explorer), seen by guard_watch. One per
        -- wallet and hash, as for 'outside' rows.
        CREATE UNIQUE INDEX IF NOT EXISTS transactions_by_guard_hash
            ON transactions (chain_id, wallet, tx_hash) WHERE source = 'guard';
    """)
    db.commit()


def _create_schema(db: sqlite3.Connection):
    """
    Every table and index, as they stood when the migrations were numbered (2026-10-08). Frozen
    like any other migration: a later schema change is a new migration, never an edit here, because
    a database that has already run this one never runs it again.
    """
    db.executescript("""
        -- Vestigial tables from the per-target session-key design (dropped so `make db` cleans an
        -- existing wallet.db). The module now enforces ONE global USD spending cap: there are no
        -- per-target sessions and no on-chain (target, selector) allowlists to store.
        DROP TABLE IF EXISTS sessions;
        DROP TABLE IF EXISTS erc20_selectors;
        DROP TABLE IF EXISTS uniswapv2_selectors;
        DROP TABLE IF EXISTS reputation_registry_selectors;

        -- The account. Identity is an application user, NOT a Telegram chat: the same person
        -- reaches this system from the web app and from Telegram, and the id below is what every
        -- other per-user table keys on. telegram_chat_id is one OPTIONAL way to reach that
        -- account, UNIQUE so two accounts can never claim the same Telegram user -- which is the
        -- whole reason a chat id is bound through the nonce flow instead of being typed in.
        -- owner_addr is how the account signs in (SIWE, the only way in) and the EOA that owns its
        -- wallets on chain. Nullable only for accounts migrated from Telegram-only days, which
        -- can't sign in on the web; every account made since has one.
        CREATE TABLE IF NOT EXISTS users (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            owner_addr       TEXT UNIQUE,
            telegram_chat_id INTEGER UNIQUE,
            created_at       INTEGER NOT NULL
        );

        -- Single-use, short-lived nonces for the Telegram deep link. The bot reads one from
        -- /start's payload and binds the chat id FROM THE TELEGRAM UPDATE, so a chat id is never
        -- self-asserted (typing one in would let anyone attach their Telegram to another
        -- account's wallet and spend up to its cap).
        CREATE TABLE IF NOT EXISTS telegram_link_nonces (
            nonce      TEXT PRIMARY KEY,
            user_id    INTEGER NOT NULL,
            expires_at INTEGER NOT NULL
        );

        -- Only the SHA-256 of each refresh token is stored, so a database read cannot be replayed
        -- as a login. Rotation marks the old row revoked rather than deleting it, which is what
        -- makes reuse of a stolen token detectable.
        CREATE TABLE IF NOT EXISTS refresh_tokens (
            token_hash TEXT PRIMARY KEY,
            user_id    INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,
            revoked    INTEGER NOT NULL DEFAULT 0
        );

        -- Nonces for SIWE (EIP-4361) sign-in, issued before the user signs and burned on use so a
        -- captured signature cannot be replayed.
        CREATE TABLE IF NOT EXISTS siwe_nonces (
            nonce     TEXT PRIMARY KEY,
            issued_at INTEGER NOT NULL
        );

        -- Nonces for the EIP-712 signature that adds a contact (auth.contact_typed_data). Each is
        -- issued for one account, name and address, and burned on use.
        CREATE TABLE IF NOT EXISTS contact_nonces (
            nonce     TEXT PRIMARY KEY,
            user_id   INTEGER NOT NULL,
            name      TEXT NOT NULL,
            address   TEXT NOT NULL,
            issued_at INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS contacts (
            user_id INTEGER NOT NULL,
            name    TEXT NOT NULL,
            address TEXT NOT NULL,
            PRIMARY KEY (user_id, name)
        );

        -- Tokens a user added by address in the web app, MetaMask-style, per chain. Unlike the
        -- listed supported_tokens these have no price feed, so they can never count toward
        -- the spending cap; the list only decides what is shown and what the assistant can name.
        -- Keyed per chain, not per wallet, so it survives a redeploy. `ticker` is the token's own
        -- symbol(), lowercased and validated when it was added (custom_tokens.py) -- unique per
        -- user and chain so a name always resolves to one address.
        CREATE TABLE IF NOT EXISTS custom_tokens (
            user_id  INTEGER NOT NULL,
            chain_id INTEGER NOT NULL,
            address  TEXT NOT NULL,
            ticker   TEXT NOT NULL,
            name     TEXT,
            decimals INTEGER NOT NULL,
            added_at INTEGER NOT NULL,
            PRIMARY KEY (user_id, chain_id, address),
            UNIQUE (user_id, chain_id, ticker)
        );

        -- The listed tokens each user shows on their dashboard, per chain. A token the wallet
        -- counts toward its limit is always here: the wallet read copies the counted list in
        -- (api.get_wallet_state), and removing one is refused while it still counts. Tokens added
        -- by address live in custom_tokens instead, and being there is what shows them. Keyed by
        -- ticker so the read is one join on supported_tokens, and a token Mitfah stops listing
        -- drops off every dashboard with it.
        CREATE TABLE IF NOT EXISTS dashboard_tokens (
            user_id  INTEGER NOT NULL,
            chain_id INTEGER NOT NULL,
            ticker   TEXT NOT NULL,
            added_at INTEGER NOT NULL,
            PRIMARY KEY (user_id, chain_id, ticker)
        );

        -- The exchange pools (Uniswap V2, PancakeSwap on BSC) the assistant deposited into for each
        -- user, per chain: the dashboard shows the wallet's LP tokens in each one while it holds
        -- any, and nothing once it holds none. Saved when the user agrees to a deposit, before it is
        -- sent (tools.confirm_transaction), so a send that lands late still shows. Kept apart from
        -- custom_tokens on purpose: an LP token has no price, so the assistant must never be able to
        -- name one (tools._token_address) -- this list is the dashboard's alone. token0/token1 are
        -- the pool's tokens in the pool's own order (lower address first), so a pool is one row
        -- whichever way round it was named; the wrapped native token's ticker is the native
        -- asset's ("eth"), since that is what goes in and comes back. `pair` and the decimals are
        -- read off the chain the first time the dashboard shows the pool (api._lp_balances).
        CREATE TABLE IF NOT EXISTS lp_tokens (
            user_id   INTEGER NOT NULL,
            chain_id  INTEGER NOT NULL,
            token0    TEXT NOT NULL,
            token1    TEXT NOT NULL,
            ticker0   TEXT NOT NULL,
            ticker1   TEXT NOT NULL,
            pair      TEXT,
            decimals0 INTEGER,
            decimals1 INTEGER,
            added_at  INTEGER NOT NULL,
            PRIMARY KEY (user_id, chain_id, token0, token1)
        );

        CREATE TABLE IF NOT EXISTS chains (
            name      TEXT NOT NULL,
            chain_id  INTEGER NOT NULL,
            PRIMARY KEY (name, chain_id)
        );

        CREATE TABLE IF NOT EXISTS rpcs (
            name    TEXT PRIMARY KEY,
            rpc_url TEXT NOT NULL
        );

        -- The tokens Mitfah lists on each chain: the ones the protocol's oracle prices, so a wallet
        -- can count them toward its limit. A fork shares its parent's rows because it shares the
        -- parent's chain ID, and with it the state and token addresses. A ticker names one address
        -- and an address carries one ticker, so each always resolves to the other. Addresses are
        -- checksummed. `make db` makes each chain's rows match seed_data exactly (anvil's: its
        -- deploy broadcast).
        CREATE TABLE IF NOT EXISTS supported_tokens (
            chain_id INTEGER NOT NULL,
            ticker   TEXT NOT NULL,
            address  TEXT NOT NULL,
            PRIMARY KEY (chain_id, ticker),
            UNIQUE (chain_id, address)
        );

        -- One wallet PER CHAIN per user: the protocol is deployed on several chains and a user
        -- runs a SessionHandler on each, so chain_id is part of the key. Without it a deploy on
        -- one chain silently overwrote the user's record on every other.
        CREATE TABLE IF NOT EXISTS session_handlers (
            user_id INTEGER NOT NULL,
            chain_id INTEGER NOT NULL,
            address TEXT NOT NULL,
            PRIMARY KEY (user_id, chain_id)
        );

        -- Which chain the user is currently pointed at. Stays one row per user: it is the user's
        -- CURRENT selection, not an inventory (session_handlers holds the inventory).
        CREATE TABLE IF NOT EXISTS user_network (
            user_id INTEGER PRIMARY KEY,
            chain_name TEXT  NOT NULL
        );

        -- Keyed by chain as well as target so each per-chain wallet has its OWN key. A user's
        -- wallet can share one address across chains (same factory address + same CREATE2 salt),
        -- so without chain_id those wallets would collide on one row and share a single key.
        CREATE TABLE IF NOT EXISTS session_keys (
            user_id         INTEGER NOT NULL,
            chain_id        INTEGER NOT NULL,
            target          TEXT NOT NULL,
            key_address     TEXT NOT NULL,
            key_ciphertext  TEXT NOT NULL,
            PRIMARY KEY (user_id, chain_id, target)
        );

        -- A key minted for a grant the owner has NOT signed yet. Same shape and key as session_keys,
        -- deliberately a separate table: until SessionHandler.addSession actually mines, the wallet
        -- still authorizes the OLD key, and writing the new one over it would leave the assistant
        -- signing with a key the chain rejects -- with the old ciphertext already gone. The row is
        -- promoted into session_keys only once the chain confirms it (see userop.reconcile_session_key).
        CREATE TABLE IF NOT EXISTS pending_session_keys (
            user_id         INTEGER NOT NULL,
            chain_id        INTEGER NOT NULL,
            target          TEXT NOT NULL,
            key_address     TEXT NOT NULL,
            key_ciphertext  TEXT NOT NULL,
            PRIMARY KEY (user_id, chain_id, target)
        );


         CREATE TABLE IF NOT EXISTS factory (
            chain_id  INTEGER PRIMARY KEY,
            address  TEXT NOT NULL
        );

        -- Every transaction made through Mitfah, for the History tab. Kept apart from the chat,
        -- which is cleared after each transaction, so a hash never lives only in a conversation.
        -- `source` is 'assistant' (a UserOperation sent with the session key), 'app' (the same,
        -- quoted by an AI app over MCP), 'owner' (signed by the user's own wallet in the browser),
        -- 'recurring' (a payment the keeper made) or 'outside' (anything else that touched the
        -- wallet, read from a block explorer). `action` is written by the server, never by the
        -- model, the browser or the explorer. An assistant row is written BEFORE its op is broadcast, keyed
        -- by user_op_hash, so a send that outlives the wait is still here as 'pending' --
        -- op_nonce and from_block are what tx_history.settle_pending needs to finish it later.
        -- `status` is 'pending', 'confirmed', 'failed' (mined, reverted) or 'dropped' (never
        -- mined, and now never will be). `mined_at` is the block's timestamp. `direction` is the
        -- History tab's group: 'in' (the wallet only received), 'out' (something left it) or
        -- 'none' (nothing moved), NULL while unknown. `movements_read` is 1 once its
        -- transaction_movements have been read, even if it moved nothing.
        CREATE TABLE IF NOT EXISTS transactions (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id      INTEGER NOT NULL,
            chain_id     INTEGER NOT NULL,
            wallet       TEXT NOT NULL,
            source       TEXT NOT NULL,
            action       TEXT NOT NULL,
            status       TEXT NOT NULL,
            tx_hash      TEXT,
            user_op_hash TEXT,
            op_nonce     TEXT,
            from_block   INTEGER,
            created_at   INTEGER NOT NULL,
            mined_at     INTEGER,
            direction    TEXT,
            movements_read INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS transactions_by_user ON transactions (user_id, id);
        -- One row per op, and per owner transaction: the web confirms are polled, so the same
        -- hash arrives many times.
        CREATE UNIQUE INDEX IF NOT EXISTS transactions_by_op
            ON transactions (chain_id, user_op_hash) WHERE user_op_hash IS NOT NULL;
        CREATE UNIQUE INDEX IF NOT EXISTS transactions_by_owner_hash
            ON transactions (chain_id, tx_hash) WHERE source = 'owner';
        -- 'outside' rows: activity on the wallet that didn't go through Mitfah, read from a block
        -- explorer (tx_history.sync_outside). One per wallet and hash, so searching the same blocks
        -- twice adds nothing. Per wallet, not per chain: when one user's assistant pays another
        -- user, the payee still gets an outside row for the payer's transaction.
        CREATE UNIQUE INDEX IF NOT EXISTS transactions_by_outside_hash
            ON transactions (chain_id, wallet, tx_hash) WHERE source = 'outside';
        -- The History tab lists by time, not by id: outside rows are recorded long after they mined.
        CREATE INDEX IF NOT EXISTS transactions_by_user_time
            ON transactions (user_id, COALESCE(mined_at, created_at), id);

        -- What each transaction moved into or out of the wallet, for the History tab's filters
        -- (tx_movements.py). `direction` is 'in' or 'out'; `token` is NULL for the native coin;
        -- `amount` is exact, in base units, and `amount_value` the same in whole units, for range
        -- filters; `counterparty` is the other side, NULL for a mint or burn. Deleting a
        -- transaction deletes its movements in code: foreign keys are off on these connections.
        CREATE TABLE IF NOT EXISTS transaction_movements (
            tx_id        INTEGER NOT NULL,
            direction    TEXT NOT NULL,
            token        TEXT,
            ticker       TEXT NOT NULL,
            amount       TEXT NOT NULL,
            amount_value REAL NOT NULL,
            counterparty TEXT
        );
        CREATE INDEX IF NOT EXISTS transaction_movements_by_tx ON transaction_movements (tx_id);

        -- How far the block-explorer search has got for each wallet: the block the next search
        -- starts from (NULL until a search has finished a batch), and when the last one ran (a
        -- wallet is searched at most once a minute).
        CREATE TABLE IF NOT EXISTS history_sync (
            chain_id   INTEGER NOT NULL,
            wallet     TEXT NOT NULL,
            next_block INTEGER,
            synced_at  INTEGER NOT NULL,
            PRIMARY KEY (chain_id, wallet)
        );
    """)
    db.commit()


# The migrations, in order. Each brings the database up one version, and SQLite's user_version
# records how many have run, so each runs once.
#
# The first five predate the numbering. A database made before it reports version 0 whatever shape
# it is really in, so these five check the shape themselves and do nothing where there is nothing
# to do -- which is also why their order matters only as written here: _migrate_add_chain_id still
# reads the chat_id columns that _migrate_chat_id_to_user_id renames away, and the last two write
# into tables _create_schema makes. A migration added after them can rely on the version instead.
#
# Never edit, remove or reorder a migration once it has run anywhere: add a new one at the end. One
# that fails part-way runs again from its start next time, so make each a single transaction, or
# safe to run twice.
MIGRATIONS = (
    _migrate_add_chain_id,           # 1: one wallet per chain
    _migrate_chat_id_to_user_id,     # 2: accounts instead of Telegram chat ids
    _create_schema,                  # 3: every table and index
    _migrate_token_tables,           # 4: one supported_tokens table for every chain
    _migrate_transaction_direction,  # 5: the History tab's filters
    _migrate_telegram_chain,         # 6: the network chosen in the one Telegram bot
    _migrate_app_feedback,           # 7: the bot's /feedback (gone; the table stays)
    _migrate_passkeys,               # 8: passkeys instead of server-held session keys
    _migrate_chat_to_own_file,       # 9: the agent's conversations in wallet-chat.db
    _migrate_recurring_payments,     # 10: schedules the keeper pays
    _migrate_ai_apps,                # 11: AI apps over MCP, and passkey sign-in
    _migrate_personal_tokens,        # 12: personal access tokens for /mcp
    _migrate_agents,                 # 13: trading agents, and which agent made a trade
    _migrate_contact_passes,         # 14: each contact's owner signature, which the wallet checks
    _migrate_owner_guard,            # 15: owner-key protection: guard events, queued changes, the watcher
)


def schema_version(db: sqlite3.Connection) -> int:
    """How many MIGRATIONS this database has run."""
    return db.execute("PRAGMA user_version").fetchone()[0]


def init_db():
    """
    Brings the database up to date: runs, in order, every migration it hasn't run yet. Safe to call
    on every startup; a database already at the latest version is left alone.

    @raises RuntimeError  If the database has run more migrations than this code knows: newer code
            migrated it, and older code writing to it could corrupt what that code added.
    """
    db = get_db()
    current = schema_version(db)
    if current > len(MIGRATIONS):
        raise RuntimeError(
            f"{DB_PATH} is at schema version {current}, but this code only knows {len(MIGRATIONS)}. "
            "It was migrated by a newer version of Mitfah: run that version, or restore a backup."
        )
    for version, migrate in enumerate(MIGRATIONS[current:], start=current + 1):
        migrate(db)
        # PRAGMA takes no bound parameters; `version` is an int from enumerate.
        db.execute(f"PRAGMA user_version = {version}")
        db.commit()
