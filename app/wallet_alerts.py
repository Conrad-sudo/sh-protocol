"""
What the owner of a wallet is warned about each day, read from the wallet itself.

  - their devices: none approved on the wallet any more, or the last approval running out within
    SESSION_RENEWAL_WARNING_SECS. Approving or renewing a device is an owner-signed transaction made
    in the web app, so the warning has to come while there is still time;
  - the spending limit: less than BUDGET_ALERT_THRESHOLD of it left;
  - each Uniswap V3 position whose price has left its range, so it earns no fees.

The keeper sends these every day to every linked Telegram chat (keeper.daily_round), and the bot
once, just after /start, so a key about to run out is mentioned at once (telebot.first_check). The
bot's read commands use the same reads: /limit and /positions.

Each read runs with the chain as the acting network (db.acting_network), as a chat turn does;
otherwise it would read the chain the user last deployed on. A read that fails is logged and
answers None: one wallet that can't be read must not stop the others.
"""
import logging
import math

from constants import SESSION_RENEWAL_WARNING_SECS, get_chain_display_name, get_exchange
from db import acting_network
from parallel import start_task
from positions import read_positions
from tools.wallet_reads import _get_wallet_status

log = logging.getLogger(__name__)

# Warn when less than this fraction of the window spending cap remains.
BUDGET_ALERT_THRESHOLD = 0.10


def price_text(value: float) -> str:
    """
    A price or an amount for a message, as the web app's formatPrice shows a price: five significant
    figures with thousands separators ("3,150.4", "0.00041231"), whole numbers from 100,000 up, never
    an exponent. Five figures keep a stablecoin range's two ends apart (0.995–1.005).
    """
    if value >= 100_000:
        return f"{value:,.0f}"
    if value <= 0:
        return "0"
    places = max(4 - math.floor(math.log10(value)), 0)
    text = f"{value:,.{places}f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def key_warning(status: dict, chain: str, now: int) -> str | None:
    """
    The warning about the user's passkeys, if one is due: no device is approved on the wallet any
    more, or the last approval runs out within SESSION_RENEWAL_WARNING_SECS.
    """
    if not status.get("session_active"):
        return (
            f"⚠️ None of your devices is approved on your {chain} wallet: they were removed or "
            "their approval ran out. Nothing can be confirmed until you approve a device in the web "
            "app (Controls → Devices)."
        )
    seconds_left = (status.get("session_expires_at") or 0) - now
    if 0 < seconds_left < SESSION_RENEWAL_WARNING_SECS:
        days_left = seconds_left // 86_400
        when = f"in {days_left} day{'s' if days_left != 1 else ''}" if days_left else "in under a day"
        return (
            f"⏳ Your devices' approval on your {chain} wallet runs out {when}. Renew it in the web "
            "app (Controls → Devices) to keep confirming transactions with your passkey."
        )
    return None


def wallet_warnings(status: dict, chain: str, now: int) -> list[str]:
    """
    What to warn the user about: their devices (key_warning), or less than BUDGET_ALERT_THRESHOLD of
    the cap left. With no device approved, only that: nothing can be spent anyway.

    @param status  The wallet's status, as _get_wallet_status returns it.
    @param chain   The chain's name, for the text.
    @param now     Unix seconds.
    @return        The messages to send, in order; none when all is well.
    """
    key = key_warning(status, chain, now)
    if not status.get("session_active"):
        return [key]
    warnings = [key] if key else []
    limit = status.get("daily_limit_usd") or 0
    remaining = status.get("remaining_usd") or 0
    # Only a limit that binds something can run low: with nothing counted, what an earlier spend
    # left of it means nothing.
    if status.get("limit_applies", True) and limit > 0 and remaining < BUDGET_ALERT_THRESHOLD * limit:
        warnings.append(
            f"⚠️ Low spending budget on {chain}: only ${remaining:,.2f} of your ${limit:,.2f} limit "
            "is left. It refills when the current period ends."
        )
    return warnings


def position_warnings(positions: list[dict], chain: str) -> list[str]:
    """
    One warning per Uniswap V3 position whose price has left its range. Such a position earns no
    fees until the price comes back, and nothing about it changes on its own to say so. Sent every
    day while it stays out: the user's choice, so they hear about it until they act.

    A full-range position covers every price, so it is never out of range.

    @param positions  The rows positions.read_positions returns.
    @param chain      The chain's name, for the text.
    @return           The messages to send, in order; none when every position is earning.
    """
    warnings = []
    for position in positions:
        if position["in_range"] or position["full_range"] or position["max_price"] is None:
            continue
        base, quote = position["base"].upper(), position["quote"].upper()
        warnings.append(
            f"⚠️ Your {position['pair'].upper()} position on {chain} "
            f"({price_text(position['min_price'])}–{price_text(position['max_price'])} {quote} per {base}) "
            f"is out of range: {base} is at {price_text(position['current_price'])} {quote}, so it isn't "
            "earning fees. Move it or take it out in the web app."
        )
    return warnings


def wallet_status(user_id: int, chain_id: int, network: str) -> dict | None:
    """The user's wallet status on a chain (tools.wallet_reads), or None when it can't be read."""
    try:
        with acting_network(user_id, network, chain_id):
            # The plain function, not the @tool: no agent runs here, so there is no ToolRuntime.
            return _get_wallet_status(user_id)
    except Exception:
        log.warning("Could not read the wallet of user %s on %s", user_id, network, exc_info=True)
        return None


def wallet_positions(user_id: int, chain_id: int, network: str) -> list[dict] | None:
    """The user's Uniswap V3 positions on a chain, read like wallet_status. None when they can't be read."""
    try:
        with acting_network(user_id, network, chain_id):
            return read_positions(user_id, chain_id)
    except Exception:
        log.warning("Could not read the positions of user %s on %s", user_id, network, exc_info=True)
        return None


def warnings_for(user_id: int, chain_id: int, network: str, now: int) -> list[str]:
    """
    Everything to warn the user about on one chain: the wallet's own warnings, then any position out
    of range where the chain trades on Uniswap V3. The two are read side by side, and either failing
    leaves the other's warnings to go out.

    @param network  This server's network name for the chain (network_config.network_name).
    @param now      Unix seconds.
    """
    positions = None
    if get_exchange(chain_id) == "uniswap-v3":
        positions = start_task(lambda: wallet_positions(user_id, chain_id, network))
    status = wallet_status(user_id, chain_id, network)
    chain = get_chain_display_name(chain_id)
    texts = wallet_warnings(status, chain, now) if status is not None else []
    if positions is not None:
        texts += position_warnings(positions.result() or [], chain)
    return texts
