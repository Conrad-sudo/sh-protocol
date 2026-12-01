"""
The daily wallet warnings, offline: what they say (wallet_alerts), what is read for them -- Uniswap
positions only where the chain trades on Uniswap V3, and either read failing leaves the other's
warnings to go out -- and the keeper's daily round: once a day at its hour, to every linked chat with
a wallet on the chain, one wallet or one chat failing not stopping the others.

No chain and no Telegram: the reads and the send are swapped for recorders. Runs against a
throwaway database.

Run: make wallet-alerts-test   (or: python app/tests/test_wallet_alerts.py)
"""
import tempfile
import time
from datetime import datetime, timezone

from checks import check, finish   # first: it puts app/ on sys.path for the imports below

# A scratch database, set before app modules import and read db.DB_PATH.
_tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp_db.close()

import db                                         # noqa: E402
db.DB_PATH = _tmp_db.name
db.init_db()

import keeper                                     # noqa: E402
import wallet_alerts                              # noqa: E402
from network_config import network_name          # noqa: E402

MAINNET, SEPOLIA, BSC, ARBITRUM, BASE = 1, 11155111, 56, 42161, 8453
WALLET = "0x000000000000000000000000000000000000dEaD"


def make_user(chat_id: int | None, wallet_chains=(SEPOLIA,), saved: str = "sepolia") -> int:
    """An account with wallets on `wallet_chains`, last deployed on `saved`, linked to `chat_id`."""
    user_id = db.create_user()
    for chain_id in wallet_chains:
        db.save_wallet_address(user_id, chain_id, WALLET)
    db.save_user_network(user_id, saved)
    if chat_id is not None:
        db.link_telegram(user_id, chat_id)
    return user_id


def test_wallet_warnings():
    print("\n[1] the warnings say what needs doing")
    now = 1_000_000
    healthy = {"session_active": True, "session_expires_at": now + 30 * 86_400,
               "daily_limit_usd": 100.0, "remaining_usd": 80.0}

    check("all is well: nothing to say", wallet_alerts.wallet_warnings(healthy, "Base", now) == [])

    warnings = wallet_alerts.wallet_warnings({**healthy, "session_active": False}, "Base", now)
    check("no device approved: one warning, naming the chain and where to fix it",
          len(warnings) == 1 and "None of your devices is approved on your Base wallet" in warnings[0]
          and "Controls → Devices" in warnings[0],
          str(warnings))
    check("...without offering to answer questions: the bot doesn't chat",
          "answer questions" not in warnings[0], warnings[0])

    for left, when in ((2 * 86_400 + 3_600, "in 2 days"), (86_400 + 60, "in 1 day"), (3_600, "in under a day")):
        warnings = wallet_alerts.wallet_warnings({**healthy, "session_expires_at": now + left}, "Base", now)
        check(f"a key running out {when} is mentioned",
              len(warnings) == 1 and f"runs out {when}." in warnings[0], str(warnings))

    warnings = wallet_alerts.wallet_warnings({**healthy, "remaining_usd": 5.0}, "Base", now)
    check("a low budget is mentioned, with the figures",
          len(warnings) == 1 and "$5.00 of your $100.00 limit" in warnings[0], str(warnings))
    warnings = wallet_alerts.wallet_warnings({**healthy, "remaining_usd": 0.0, "limit_applies": False}, "Base", now)
    check("a limit that counts nothing never runs low", warnings == [], str(warnings))


def _position(**overrides) -> dict:
    """A row as positions.read_positions returns it: ETH/USDC, 2,850-3,150 USDC per ETH, in range."""
    share = [{"ticker": "eth", "decimals": 18, "raw": "1"}, {"ticker": "usdc", "decimals": 6, "raw": "1"}]
    return {"id": 7, "pair": "eth/usdc", "base": "eth", "quote": "usdc", "fee_pct": 0.05,
            "min_price": 2850.0, "max_price": 3150.0, "full_range": False, "current_price": 3000.0,
            "in_range": True, "amounts": share, "fees": share} | overrides


OUT_OF_RANGE_ABOVE = (
    "⚠️ Your ETH/USDC position on Base (2,850–3,150 USDC per ETH) is out of range: ETH is at 3,420 USDC, "
    "so it isn't earning fees. Move it or take it out in the web app."
)


def test_position_warnings():
    print("\n[2] a position out of range is mentioned, with its range and where the price is")
    warn = wallet_alerts.position_warnings
    check("no positions: nothing to say", warn([], "Base") == [])
    check("in range: nothing to say", warn([_position()], "Base") == [])

    warnings = warn([_position(current_price=3420.0, in_range=False)], "Base")
    check("above its range: one warning, saying what to do", warnings == [OUT_OF_RANGE_ABOVE], str(warnings))
    warnings = warn([_position(current_price=2400.5, in_range=False)], "Base")
    check("below its range: the same, with the price below",
          len(warnings) == 1 and "(2,850–3,150 USDC per ETH) is out of range: ETH is at 2,400.5 USDC" in warnings[0],
          str(warnings))

    full = _position(min_price=0.0, max_price=None, full_range=True, in_range=False)
    check("a full-range position is never out of range", warn([full], "Base") == [])

    small = _position(pair="pepe/eth", base="pepe", quote="eth", min_price=0.00000041231, max_price=0.0000005,
                      current_price=0.00000061234, in_range=False)
    warnings = warn([small], "Base")
    check("small prices keep five significant figures and never an exponent",
          len(warnings) == 1 and "Your PEPE/ETH position on Base (0.00000041231–0.0000005 ETH per PEPE)" in warnings[0]
          and "PEPE is at 0.00000061234 ETH" in warnings[0], str(warnings))
    large = _position(pair="wbtc/usdc", base="wbtc", quote="usdc", min_price=95_000.25, max_price=120_000.4,
                      current_price=131_234.4, in_range=False)
    warnings = warn([large], "Base")
    check("from 100,000 up, whole numbers; below it, five figures",
          len(warnings) == 1 and "(95,000–120,000 USDC per WBTC)" in warnings[0]
          and "WBTC is at 131,234 USDC" in warnings[0], str(warnings))
    stable = _position(pair="usdc/usdt", base="usdc", quote="usdt", min_price=0.995, max_price=1.005,
                       current_price=1.0112, in_range=False)
    warnings = warn([stable], "Base")
    check("a stablecoin range keeps its two ends apart",
          len(warnings) == 1 and "(0.995–1.005 USDT per USDC)" in warnings[0] and "USDC is at 1.0112 USDT" in warnings[0],
          str(warnings))

    mixed = [_position(id=1), _position(id=2, current_price=3420.0, in_range=False), full,
             _position(id=3, current_price=2400.5, in_range=False)]
    warnings = warn(mixed, "Base")
    check("one warning per position out of range, in order",
          len(warnings) == 2 and "3,420" in warnings[0] and "2,400.5" in warnings[1], str(warnings))


def test_what_is_read():
    print("\n[3] positions are read only on a Uniswap V3 chain, and one read failing spares the other")
    now = int(time.time())
    fine = {"session_active": True, "session_expires_at": now + 30 * 86_400,
            "daily_limit_usd": 100.0, "remaining_usd": 90.0}
    low = {**fine, "remaining_usd": 1.0}
    out = [_position(current_price=3420.0, in_range=False), _position(id=8)]
    user = make_user(None, wallet_chains=(BASE, BSC))
    answers = {"status": fine, "positions": out}
    reads = []
    original = wallet_alerts.wallet_status, wallet_alerts.wallet_positions
    wallet_alerts.wallet_status = lambda user_id, chain_id, network: answers["status"]

    def fake_positions(user_id, chain_id, network):
        reads.append((user_id, chain_id, network))
        return answers["positions"]

    wallet_alerts.wallet_positions = fake_positions
    try:
        texts = wallet_alerts.warnings_for(user, BASE, "base", now)
        check("on Base the positions are read, on Base's network", reads == [(user, BASE, "base")], str(reads))
        check("and the one out of range is mentioned", texts == [OUT_OF_RANGE_ABOVE], str(texts))

        reads.clear()
        texts = wallet_alerts.warnings_for(user, BSC, "bsc", now)
        check("on BSC (PancakeSwap V2) no positions are read", reads == [], str(reads))
        check("and nothing is said about them", texts == [], str(texts))

        answers["status"] = low
        texts = wallet_alerts.warnings_for(user, BASE, "base", now)
        check("with the wallet's own warnings first",
              [text.split(":")[0] for text in texts]
              == ["⚠️ Low spending budget on Base", "⚠️ Your ETH/USDC position on Base (2,850–3,150 USDC per ETH) is out of range"],
              str(texts))

        answers["status"] = None
        texts = wallet_alerts.warnings_for(user, BASE, "base", now)
        check("a wallet that can't be read still gets its position warning", texts == [OUT_OF_RANGE_ABOVE], str(texts))

        answers["status"], answers["positions"] = low, None
        texts = wallet_alerts.warnings_for(user, BASE, "base", now)
        check("and positions that can't be read leave the wallet's own warnings",
              len(texts) == 1 and "Low spending budget on Base" in texts[0], str(texts))
    finally:
        wallet_alerts.wallet_status, wallet_alerts.wallet_positions = original

    # The real reads make the chain the acting network, whatever the user last deployed on, and a
    # failure answers None.
    seen = []
    original = wallet_alerts._get_wallet_status, wallet_alerts.read_positions
    try:
        wallet_alerts._get_wallet_status = lambda user_id: seen.append(db.get_user_network(user_id)) or fine
        wallet_alerts.read_positions = lambda user_id, chain_id: seen.append((db.get_user_network(user_id), chain_id)) or out
        check("the wallet is read on the chain asked for",
              wallet_alerts.wallet_status(user, BASE, "base") == fine and seen == ["base"], str(seen))
        seen.clear()
        check("so are the positions",
              wallet_alerts.wallet_positions(user, BASE, "base") == out and seen == [("base", BASE)], str(seen))

        def broken(*_):
            raise RuntimeError("node down")

        wallet_alerts._get_wallet_status, wallet_alerts.read_positions = broken, broken
        check("a failed wallet read says so", wallet_alerts.wallet_status(user, BASE, "base") is None)
        check("a failed positions read says so", wallet_alerts.wallet_positions(user, BASE, "base") is None)
    finally:
        wallet_alerts._get_wallet_status, wallet_alerts.read_positions = original


def _utc(day: int, hour: int, minute: int = 0) -> float:
    return datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc).timestamp()


def test_once_a_day():
    print("\n[4] the keeper runs the daily check once a day, on the first pass at or after its hour")
    due = keeper.daily_check_due
    hour = keeper.DAILY_CHECK_HOUR_UTC
    check("the check's hour is noon UTC", hour == 12)
    check("a pass before the hour: not yet", not due(_utc(3, 11, 0), _utc(3, 11, 59)))
    check("the first pass at the hour: now", due(_utc(3, 11, 59), _utc(3, 12, 0)))
    check("the first pass after it: now", due(_utc(3, 11, 59), _utc(3, 12, 1)))
    check("the next pass the same day: not again", not due(_utc(3, 12, 1), _utc(3, 12, 2)))
    check("a keeper started after the hour waits for tomorrow's", not due(_utc(3, 15), _utc(3, 15, 1)))
    check("...and runs it then", due(_utc(4, 11, 59), _utc(4, 12, 0)))
    check("a pass across midnight before the hour: not yet", not due(_utc(3, 23, 59), _utc(4, 0, 1)))
    check("a keeper stalled over the hour runs it once, when it comes back", due(_utc(3, 11), _utc(3, 18)))
    check("one stalled for days runs it once, not once per missed day", due(_utc(1, 13), _utc(4, 9)))


def test_daily_round():
    print("\n[5] the daily round reaches each linked chat with a wallet on the chain")
    now = int(time.time())
    low = {"session_active": True, "session_expires_at": now + 30 * 86_400,
           "daily_limit_usd": 100.0, "remaining_usd": 1.0}
    fine = {**low, "remaining_usd": 90.0}
    # No other check links a chat to an account with a wallet on Arbitrum or Ethereum, so these are all of them.
    gone = make_user(2001, wallet_chains=(ARBITRUM,))     # blocked the bot: Telegram refuses the send
    broken = make_user(2002, wallet_chains=(ARBITRUM,))   # its wallet can't be read
    low_user = make_user(2003, wallet_chains=(ARBITRUM,))
    fine_user = make_user(2004, wallet_chains=(ARBITRUM,))
    make_user(2005, wallet_chains=(SEPOLIA,))            # another chain
    make_user(None, wallet_chains=(ARBITRUM,))           # not linked
    both = make_user(2006, wallet_chains=(ARBITRUM, MAINNET))

    check("Arbitrum's list is the linked chats with a wallet there",
          db.get_telegram_chats_on_chain(ARBITRUM)
          == [(gone, 2001), (broken, 2002), (low_user, 2003), (fine_user, 2004), (both, 2006)],
          str(db.get_telegram_chats_on_chain(ARBITRUM)))

    read, sent = [], []

    def fake_warnings(user_id, chain_id, network, at):
        read.append((user_id, chain_id, network))
        if user_id == broken:
            raise RuntimeError("node down")
        status = fine if user_id == fine_user else low
        return wallet_alerts.wallet_warnings(status, "Chain", at)

    def fake_send(chat_id, chain_id, text):
        sent.append((chat_id, chain_id, text))
        return chat_id != 2001

    original = keeper.wallet_alerts.warnings_for, keeper.telegram_notify.send
    keeper.wallet_alerts.warnings_for, keeper.telegram_notify.send = fake_warnings, fake_send
    try:
        count = keeper.daily_round(ARBITRUM, now)
        check("every one of them is read, on the chain's own network",
              read == [(u, ARBITRUM, network_name(ARBITRUM)) for u in (gone, broken, low_user, fine_user, both)],
              str(read))
        check("a refused chat and an unreadable wallet don't stop the others; only low budgets are warned",
              [chat for chat, _, _ in sent] == [2001, 2003, 2006], str(sent))
        check("each goes out on the chain it is about", all(chain == ARBITRUM for _, chain, _ in sent))
        check("the count is what Telegram took", count == 2, str(count))

        read.clear()
        sent.clear()
        keeper.daily_round(MAINNET, now)
        check("every chain is checked, not just the one picked in the bot: Ethereum's own round",
              read == [(both, MAINNET, network_name(MAINNET))] and [c for c, _, _ in sent] == [2006], f"{read} {sent}")
    finally:
        keeper.wallet_alerts.warnings_for, keeper.telegram_notify.send = original


if __name__ == "__main__":
    test_wallet_warnings()
    test_position_warnings()
    test_what_is_read()
    test_once_a_day()
    test_daily_round()
    finish("All wallet alert checks passed.")
