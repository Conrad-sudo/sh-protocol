"""
The Telegram bot: Mitfah's alerts, and a quick look at a wallet. One bot for every chain, run by
this process (`make bot`).

It doesn't chat, and it can't send anything. The assistant lives in the web app, where a passkey
approves what it quotes; a message typed here gets a pointer to it. The bot holds no key and runs no
agent, so a linked Telegram account can read its wallet, never spend from it.

What it does:
  - Alerts. Most are sent by the other processes, straight through Telegram's Bot API with this
    bot's token (telegram_notify): the keeper's -- theft protection, a recurring payment refused, an
    agent spending outside Mitfah, and the daily check of every linked wallet (wallet_alerts) -- and
    the API's, for each trade an agent makes. This process only checks the wallets once, just after
    /start, so a key about to run out is mentioned at once rather than at noon.
  - Read commands, answered from the wallet and the database: /balance, /limit, /history,
    /positions, /contacts, /protection.
  - /start links the chat to an account (the web app's one-time link), /chain picks the network
    the read commands act on, /help lists the commands.

The network is picked inside the chat, with /chain, and the choice is kept per account
(users.telegram_chain_id). An account with a wallet on only one network the bot serves is put on
that one without being asked. Every reply starts with the network's name, so which wallet it speaks
for is never in doubt. The token and username come from .env -- see telegram_bots.
"""
import asyncio
import contextlib
import datetime
import functools
import html
import logging
import signal
import time
from decimal import Decimal

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, Forbidden, InvalidToken
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    filters,
    ContextTypes,
)
import wallet_alerts
from constants import get_chain_display_name, get_exchange
from db import (
    MIGRATIONS,
    acting_network,
    consume_telegram_link_nonce,
    get_all_contacts,
    get_db,
    get_telegram_chain,
    get_transactions,
    get_user_id_by_telegram_chat_id,
    get_wallet_address,
    get_wallet_chains,
    link_telegram,
    schema_version,
    set_telegram_chain,
)
from guard_watch import web_app_url
from network_config import load_network_config_by_name, network_name
from redact import install_log_redaction
# The dashboard's own reads, so /balance and /protection show exactly what the web app shows.
from routes.deps import _load_wallet_for_chain
from routes.guard import guard_state
from routes.wallet import _token_balances
from telegram_bots import BOT_CHAINS, TOKEN_ENV, USERNAME_ENV, bot_token, legacy_vars_set
from telegram_format import code_escaped, headed, plain_text
from tx_history import describe_share, describe_wait
from wallet_alerts import price_text

# How soon after /start the wallets are first checked, so a key about to run out is mentioned now
# rather than at the keeper's next daily check.
FIRST_CHECK_DELAY_SECS = 10

# A link in a reply stays a link, but Telegram fetches no preview of it: the web app never loads
# what a link points at either.
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)

# Private chats only. In a group everyone in it could read the wallet of whoever linked it, so a
# group gets no answer at all -- not even to /start, which is what would link it. Groups are also
# turned off in BotFather; this holds even if that setting changes. And new messages only: an
# edited message is not a new request, so it is not answered as one. (A button tap is not a
# message, so chain_chosen makes the same check by hand: see _private_chat_id.)
PRIVATE_MESSAGES = filters.ChatType.PRIVATE & filters.UpdateType.MESSAGE

# Shown whenever a chat that no account has claimed tries to use the bot.
UNLINKED_MESSAGE = (
    "This Telegram account isn't linked to a wallet yet.\n\n"
    "Sign in on the web app and choose \"Link Telegram\" in Settings — it will send you back here "
    "with a one-time link that binds this chat to your account."
)

# Shown when the account has no wallet on a network the bot is serving: none set up yet, or only on
# networks that were down when the bot started.
NO_SERVED_WALLET_MESSAGE = (
    "You don't have a wallet on a network I'm serving right now. Set one up in the web app, then "
    "come back here."
)

# When a read command's read fails: the node is down or slow, most likely.
READ_FAILED = "I couldn't read that from the network just now. Please try again in a minute."

# A tap on a quote card's button from when the bot chatted: the cards are still in people's chats.
OLD_CARD = "Payments are confirmed in the web app now. Ask the assistant there."

# How many transactions /history lists. The web app's History tab has them all.
HISTORY_COMMAND_ROWS = 5


def chat_reply() -> str:
    """The answer to a message that isn't a command: the bot doesn't chat, the web app does."""
    return (
        "I don't chat: I send your alerts and answer commands (/help lists them). To talk to the "
        f"assistant, or to send or swap, use the web app: {web_app_url()}"
    )


def _resolve_user(chat_id: int) -> int | None:
    """
    Translates a Telegram chat into the account it belongs to.

    The bot's front door. A chat id is NOT an identity: it is self-asserted, enumerable, and until
    somebody completes the link flow it says nothing about who is on the other end. Every handler
    goes through here and refuses the chat if it comes back None.

    @param chat_id  The chat id from the Telegram update.
    @return         The application user ID, or None if this chat is unlinked.
    """
    return get_user_id_by_telegram_chat_id(chat_id)


def available_chains(user_id: int, context: ContextTypes.DEFAULT_TYPE) -> list[int]:
    """
    The networks this account can use in the bot right now: the ones it has a wallet on that the
    bot is serving (bot_data["networks"], those that answered as themselves at startup).

    @param user_id  The application user ID.
    @param context  A handler's or a job's context.
    @return         Chain IDs, in BOT_CHAINS order -- the order /chain lists them in.
    """
    networks = context.bot_data["networks"]
    wallets = set(get_wallet_chains(user_id))
    return [chain_id for chain_id in BOT_CHAINS if chain_id in networks and chain_id in wallets]


def resolve_active_chain(user_id: int, context: ContextTypes.DEFAULT_TYPE) -> tuple[int, str] | None:
    """
    The network this account's commands read, when that is settled.

    It is the one the account picked with /chain, while that is still available. With none picked
    and exactly one available, it is that one, and it is stored, so a wallet set up later on another
    network doesn't make the bot start asking. Otherwise there is none, and the caller asks
    (require_active_chain). A picked network that has become unavailable is never swapped for
    another without asking: the user believes they are on it, and reading a different wallet must
    be their choice.

    @param user_id  The application user ID.
    @param context  A handler's or a job's context.
    @return         (chain_id, this server's network name for it), or None.
    """
    available = available_chains(user_id, context)
    chain_id = get_telegram_chain(user_id)
    if chain_id is None and len(available) == 1:
        chain_id = available[0]
        set_telegram_chain(user_id, chain_id)
    if chain_id not in available:
        return None
    return chain_id, context.bot_data["networks"][chain_id]


def _chain_button(chain_id: int) -> str:
    """The data a network button carries, which chain_chosen gets back when it is tapped."""
    return f"chain:{chain_id}"


def chain_keyboard(chain_ids: list[int], current: int | None) -> InlineKeyboardMarkup:
    """
    The network buttons: one per row, in the order given, with a ✓ on the one in use.

    @param chain_ids  The networks to offer: available_chains.
    @param current    The network in use, or None.
    @return           The keyboard. Each button carries "chain:<id>" for chain_chosen.
    """
    rows = []
    for chain_id in chain_ids:
        name = get_chain_display_name(chain_id)
        label = f"✓ {name}" if chain_id == current else name
        rows.append([InlineKeyboardButton(label, callback_data=_chain_button(chain_id))])
    return InlineKeyboardMarkup(rows)


def _which_network(user_id: int) -> str:
    """
    The question that goes with the network buttons when no network is in use. When the account
    had picked one that has become unavailable, it says so first: otherwise being asked again would
    look like the bot forgot.
    """
    picked = get_telegram_chain(user_id)
    if picked is None:
        return "Which network should I use?"
    return f"{get_chain_display_name(picked)} isn't available right now. Which network should I use?"


async def require_active_chain(
    update: Update, context: ContextTypes.DEFAULT_TYPE, user_id: int
) -> tuple[int, str] | None:
    """
    The network a command reads; when there is none, replies saying why and returns None.

    With no wallet on a network the bot serves, the user is told so; with several to choose from and
    none picked, they get the network buttons. Either way the command is dropped rather than held
    until they choose: they send it again once they do.

    @param update   The message's update, to reply to.
    @param context  The handler's context.
    @param user_id  The account, already resolved from the chat.
    @return         (chain_id, network name), or None after replying.
    """
    active = resolve_active_chain(user_id, context)
    if active is not None:
        return active
    available = available_chains(user_id, context)
    if not available:
        await update.message.reply_text(NO_SERVED_WALLET_MESSAGE)
        return None
    await update.message.reply_text(
        f"{_which_network(user_id)} Pick one, then send the command again.",
        reply_markup=chain_keyboard(available, None),
    )
    return None


def _private_chat_id(update: Update) -> int | None:
    """
    The chat a button was tapped in, or None unless it is a private chat and the tap came from the
    person on the other end of it.

    A button tap is a callback query, and a CallbackQueryHandler takes no filters, so this does by
    hand what PRIVATE_MESSAGES does for messages. A tap on a message sent inline has no chat at all.
    In a private chat the chat id is the user's own id, so a tap by anyone else -- which Telegram
    would never deliver -- is refused too, in case it ever does.
    """
    chat, user = update.effective_chat, update.effective_user
    if chat is None or user is None or chat.type != ChatType.PRIVATE or user.id != chat.id:
        return None
    return chat.id


async def _send_reply(send, piece: str):
    """
    Sends one message of a reply, as Telegram HTML. Should Telegram refuse the formatting, the same
    words go out plain rather than not at all.

    @param send  What sends a message with this text: a message's reply_text, or the bot's
                 send_message bound to a chat (a job has no message to reply to).
    """
    try:
        await send(piece, parse_mode=ParseMode.HTML, link_preview_options=NO_PREVIEW)
    except BadRequest:
        logging.getLogger(__name__).warning("Telegram refused a reply's formatting; sent it plain", exc_info=True)
        await send(plain_text(piece), link_preview_options=NO_PREVIEW)


async def _reply_lines(send, chain_id: int, lines: list[str]):
    """
    Sends a reply as Telegram HTML, headed by its network's name, split between lines when long
    (telegram_format.headed, which the other processes' alerts are written with too, in
    telegram_notify). What goes in it (a token's symbol, a contact's name, a transaction's
    description) is escaped by the caller, line by line, so text that came from a token contract can
    never turn into a link or formatting.

    @param lines  Lines of Telegram HTML, each complete in itself, so a split between two of them
                  never cuts a tag in half.
    """
    for piece in headed(get_chain_display_name(chain_id), lines):
        await _send_reply(send, piece)


async def _acting_account(update: Update, context: ContextTypes.DEFAULT_TYPE) -> tuple[int, int, str] | None:
    """
    The account a command comes from and the network it reads, or None after replying why there is
    none: the chat isn't linked, or no network is settled (require_active_chain). Both from the chat
    and the database, never from what the message says.

    @return  (user_id, chain_id, network name), or None.
    """
    user_id = _resolve_user(update.message.chat_id)
    if user_id is None:
        await update.message.reply_text(UNLINKED_MESSAGE)
        return None
    active = await require_active_chain(update, context, user_id)
    if active is None:
        return None
    return user_id, *active


# ── Reads ─────────────────────────────────────────────────────────────────────
#
# Blocking (chain reads), so each runs on a worker thread, with the chain as the acting network --
# otherwise it would read the chain the user last deployed on. None when it can't be read.


def _read_balances(user_id: int, chain_id: int, network: str) -> list[dict] | None:
    """The wallet's balances on a chain, as the dashboard reads them (routes.wallet._token_balances)."""
    try:
        with acting_network(user_id, network, chain_id):
            w3, _ = load_network_config_by_name(network)
            return _token_balances(w3, user_id, chain_id, get_wallet_address(user_id, chain_id))
    except Exception:
        logging.getLogger(__name__).warning(
            "Could not read the balances of user %s on %s", user_id, network, exc_info=True
        )
        return None


def _read_protection(user_id: int, chain_id: int, network: str) -> dict | None:
    """The wallet's theft protection, as the web app's Controls read it (routes.guard.guard_state)."""
    try:
        with acting_network(user_id, network, chain_id):
            w3, _ = load_network_config_by_name(network)
            return guard_state(w3, user_id, chain_id, _load_wallet_for_chain(w3, user_id, chain_id))
    except Exception:
        logging.getLogger(__name__).warning(
            "Could not read the theft protection of user %s on %s", user_id, network, exc_info=True
        )
        return None


# ── The check after /start ────────────────────────────────────────────────────


async def first_check(context: ContextTypes.DEFAULT_TYPE):
    """
    The first look at a user's wallets, just after /start: on every network they can use in the
    bot, what the keeper's daily check would say (wallet_alerts.warnings_for). The job carries the
    chat and the user.
    """
    user_id, chat_id = context.job.data, context.job.chat_id
    send = functools.partial(context.bot.send_message, chat_id)
    for chain_id in available_chains(user_id, context):
        network = context.bot_data["networks"][chain_id]
        texts = await asyncio.to_thread(wallet_alerts.warnings_for, user_id, chain_id, network, int(time.time()))
        for text in texts:
            try:
                await _reply_lines(send, chain_id, [code_escaped(text)])
            except Forbidden:
                # The user blocked the bot since: it may not write to them.
                return


# ── Linking, help and the network ─────────────────────────────────────────────


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Handles /start, optionally completing a Telegram link carried in the deep-link payload.

    `/start <nonce>` arrives when the user follows the t.me link the web app minted for them. The
    account comes from the NONCE and the chat id comes from the Telegram update — neither is taken
    from anything the user typed. That is the whole point of the flow: a chat id is enumerable, so
    a form that let someone enter one would let them attach their Telegram to another person's
    wallet and read it.

    Then it greets the user on the network in use, or asks which one to use.
    """
    chat_id = update.message.chat_id
    nonce = context.args[0] if context.args else None

    user_id = _resolve_user(chat_id)
    if nonce and user_id is None:
        linked_to = consume_telegram_link_nonce(nonce)
        if linked_to is None:
            await update.message.reply_text(
                "That link has expired or has already been used. Generate a new one from the web app."
            )
            return
        try:
            link_telegram(linked_to, chat_id)
        except ValueError:
            await update.message.reply_text(
                "That account already has a different Telegram chat linked to it."
            )
            return
        user_id = linked_to
        await update.message.reply_text(
            "✅ Telegram linked to your wallet account. Mitfah's alerts for all your networks come "
            "here."
        )
    elif nonce and user_id is not None:
        # Already linked. Burn the nonce anyway so a leaked link cannot sit around unredeemed.
        linked_to = consume_telegram_link_nonce(nonce)
        if linked_to is not None and linked_to != user_id:
            # Otherwise the web page that minted the link would wait out its expiry in silence.
            await update.message.reply_text(
                "This Telegram chat is already linked to a different account. "
                "Unlink it in that account's settings first, then generate a new link."
            )

    if user_id is None:
        await update.message.reply_text(UNLINKED_MESSAGE)
        return

    available = available_chains(user_id, context)
    if not available:
        await update.message.reply_text(NO_SERVED_WALLET_MESSAGE)
        return

    context.job_queue.run_once(
        first_check,
        when=FIRST_CHECK_DELAY_SECS,
        chat_id=chat_id,
        # The account to report on. Kept separate from chat_id: one addresses Telegram, the other
        # addresses the wallet, and they are not the same number.
        data=user_id,
    )
    active = resolve_active_chain(user_id, context)
    if active is None:
        await update.message.reply_text(
            f"Welcome to Mitfah. {_which_network(user_id)} You can switch any time with /chain.",
            reply_markup=chain_keyboard(available, None),
        )
        return
    chain = get_chain_display_name(active[0])
    await update.message.reply_text(
        f"Welcome to Mitfah. I'll send your alerts here. The commands show your {chain} wallet: "
        "/help lists them, and /chain switches networks."
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles /help: what the bot does and its commands, for the network in use."""
    user_id = _resolve_user(update.message.chat_id)
    active = resolve_active_chain(user_id, context) if user_id is not None else None
    if active is None:
        chain_id, wallet, switch = None, "your wallet", "/chain picks it"
    else:
        chain_id, _ = active
        wallet, switch = f"your {get_chain_display_name(chain_id)} wallet", "/chain switches"
    # Positions are Uniswap V3's: on a network that trades elsewhere the command only says so.
    positions = "/positions – your Uniswap positions\n" if chain_id is None or get_exchange(chain_id) == "uniswap-v3" else ""
    await update.message.reply_text(
        "I send Mitfah's alerts here: theft protection, recurring payments, your trading agents, and "
        "a daily look at your wallets. These commands show "
        f"{wallet}:\n"
        "/balance – what's in the wallet\n"
        "/limit – your spending limit and your devices' approval\n"
        "/history – the last transactions\n"
        f"{positions}"
        "/contacts – who the assistant can pay\n"
        "/protection – theft protection and any change waiting\n\n"
        f"I read one network at a time: {switch}.\n\n"
        f"To talk to the assistant, or to send or swap, use the web app: {web_app_url()}",
        link_preview_options=NO_PREVIEW,
    )


async def chain_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles /chain: the networks the account can use, as buttons, with a ✓ on the one in use."""
    user_id = _resolve_user(update.message.chat_id)
    if user_id is None:
        await update.message.reply_text(UNLINKED_MESSAGE)
        return
    available = available_chains(user_id, context)
    if not available:
        await update.message.reply_text(NO_SERVED_WALLET_MESSAGE)
        return
    active = resolve_active_chain(user_id, context)
    if active is None:
        await update.message.reply_text(_which_network(user_id), reply_markup=chain_keyboard(available, None))
        return
    chain_id, _ = active
    await update.message.reply_text(
        f"You're on {get_chain_display_name(chain_id)}. Tap a network to switch.",
        reply_markup=chain_keyboard(available, chain_id),
    )


async def chain_chosen(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Handles a tap on a network button: the account's commands read that network from now on.

    Everything about the tap is checked here, as it happens, because a button's data comes from the
    client and an old keyboard can outlive what it offered: the tap must come from a private chat,
    from that chat's own user, whose account is linked, and name a network the account can use right
    now. The account comes from the chat, never from the button. The query is answered whatever
    happens, so the button stops spinning.
    """
    query = update.callback_query
    chat_id = _private_chat_id(update)
    if chat_id is None:
        # No answer beyond stopping the spinner, as a group gets no answer to a message either.
        await query.answer()
        return
    user_id = _resolve_user(chat_id)
    if user_id is None:
        await query.answer()
        await context.bot.send_message(chat_id=chat_id, text=UNLINKED_MESSAGE)
        return

    # Compared, never parsed: only a network the account can use right now matches.
    chain_id = next((c for c in available_chains(user_id, context) if query.data == _chain_button(c)), None)
    if chain_id is None:
        await query.answer("That network isn't available. Send /chain to see yours.", show_alert=True)
        return

    set_telegram_chain(user_id, chain_id)
    chain = get_chain_display_name(chain_id)
    await query.answer(f"You're on {chain} now.")
    with contextlib.suppress(BadRequest):
        # Refused for a message too old to edit; the answer above has said it already. Editing the
        # text also takes the buttons off, so a choice once made isn't tapped again by mistake.
        await query.edit_message_text(
            f"You're on {chain} now: the commands show your {chain} wallet until you switch with "
            "/chain. Alerts come for every network."
        )


async def old_card_tap(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Answers a tap on a quote card's button from when the bot chatted ("q:..."): the cards are still
    in people's chats, and an unanswered tap would spin. Nothing is looked up or done.
    """
    await update.callback_query.answer(OLD_CARD, show_alert=True)


async def not_a_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Answers a message that isn't a command: the bot doesn't chat (chat_reply)."""
    if _resolve_user(update.message.chat_id) is None:
        await update.message.reply_text(UNLINKED_MESSAGE)
        return
    await update.message.reply_text(chat_reply(), link_preview_options=NO_PREVIEW)


# ── Read commands ─────────────────────────────────────────────────────────────


def balance_lines(rows: list[dict]) -> list[str]:
    """
    /balance's lines: the network's own coin first, even at zero, then every token with something
    in it, LP tokens included, then any that couldn't be read.
    """
    lines, unread = [], []
    for row in rows:
        ticker = html.escape(row["ticker"].upper())
        if row.get("amount") is None:
            unread.append(ticker)
        elif row["native"] or row["amount"] > 0:
            lines.append(f"• {price_text(row['amount'])} {ticker}")
    if unread:
        lines.append(f"Couldn't read: {', '.join(unread)}.")
    return lines


def _window(hours: float) -> str:
    """A spending window in words: "per day", "per 7 days", "per hour", "per 12 hours"."""
    if hours == 24:
        return "per day"
    if hours > 24 and hours % 24 == 0:
        return f"per {hours / 24:g} days"
    return "per hour" if hours == 1 else f"per {hours:g} hours"


def limit_lines(status: dict, chain: str, now: int) -> list[str]:
    """
    /limit's lines: what is left of the spending limit and of any limit on a token in its own units,
    whether the owner has paused the wallet, and the devices' approval -- its warning when one is
    due (wallet_alerts.key_warning), otherwise its date.
    """
    # .get: a status built before the owner could choose what counts has no such field, and there
    # the native asset always counted.
    if status.get("limit_applies", True):
        lines = [
            f"Spending limit: ${status['remaining_usd']:,.2f} left of ${status['daily_limit_usd']:,.2f} "
            f"{_window(status['window_hours'])}."
        ]
    else:
        # Not "$0.00 left of $0.00": with nothing counted the figure binds nothing.
        lines = ["Spending limit: none. Nothing counts toward one on this wallet."]
    # Limits in a token's own units. .get: a status built before they existed has none.
    for token in status.get("token_limits", []):
        lines.append(
            f"{html.escape(token['token'])} limit: {price_text(token['remaining'])} left of "
            f"{price_text(token['limit'])} {_window(status['window_hours'])}."
        )
    if status.get("paused"):
        lines.append("⏸ The owner has paused this wallet: nothing can be sent until it is unpaused in "
                     "the web app (Controls).")
    warning = wallet_alerts.key_warning(status, chain, now)
    if warning:
        lines.append(html.escape(warning))
    else:
        until = datetime.datetime.fromtimestamp(status["session_expires_at"], tz=datetime.timezone.utc)
        lines.append(f"Your devices' approval runs out on {until.day} {until:%b %Y}.")
    return lines


# How /history marks a transaction that isn't simply done.
_HISTORY_STATUS = {"pending": " (pending)", "failed": " (failed)", "dropped": " (dropped)"}


def _when(at: int) -> str:
    """A moment for a reply, in UTC: "3 Dec 14:05 UTC"."""
    moment = datetime.datetime.fromtimestamp(at, tz=datetime.timezone.utc)
    return f"{moment.day} {moment:%b %H:%M} UTC"


def history_lines(rows: list[dict]) -> list[str]:
    """/history's lines, newest first: when (UTC), what, how it ended, and its hash, shortened."""
    lines = []
    for row in rows:
        tx_hash = row["tx_hash"]
        short = f" <code>{tx_hash[:10]}…{tx_hash[-4:]}</code>" if tx_hash else ""
        lines.append(
            f"• {_when(row['mined_at'] or row['created_at'])}: {html.escape(row['action'] or 'Transaction')}"
            f"{_HISTORY_STATUS.get(row['status'], '')}{short}"
        )
    return lines


def _amounts(shares: list[dict]) -> str:
    """A position's token amounts ([{ticker, decimals, raw}]), as "0.5 ETH + 1,200 USDC"."""
    return " + ".join(
        f"{price_text(float(Decimal(s['raw']) / Decimal(10 ** s['decimals'])))} {s['ticker'].upper()}" for s in shares
    )


def position_lines(positions: list[dict]) -> list[str]:
    """/positions' lines: each position's pair, id, range, whether it is earning, what it holds and its fees."""
    lines = []
    for p in positions:
        base, quote = p["base"].upper(), p["quote"].upper()
        if p["full_range"] or p["max_price"] is None:
            span = "full range"
        else:
            span = f"{price_text(p['min_price'])}–{price_text(p['max_price'])} {quote} per {base}"
        state = "earning fees" if p["in_range"] or p["full_range"] else (
            f"out of range ({base} at {price_text(p['current_price'])} {quote}), not earning"
        )
        lines.append(html.escape(
            f"• {p['pair'].upper()} #{p['id']}: {span}, {state}. Holds {_amounts(p['amounts'])}; "
            f"fees to collect {_amounts(p['fees'])}."
        ))
    return lines


def protection_lines(state: dict) -> list[str]:
    """
    /protection's lines, from what routes.guard.guard_state reads: whether theft protection is on,
    its settings, whether the wallet is frozen or a turn-off is pending, and each change waiting,
    with when it can run and a link to cancel it -- the same link the keeper's alert carried.
    """
    if not state["available"]:
        return ["Theft protection: none. This wallet was made before theft protection, so its owner key "
                "always acts at once."]
    protection = state["protection"]
    if not protection["on"]:
        return ["Theft protection: off. Your owner key acts at once; protection is chosen when a wallet "
                "is created."]
    lines = ["🛡 Theft protection: on."]
    if protection["frozen"]:
        lines.append("🧊 The wallet is frozen: nothing leaves on the owner key alone, and every change "
                     "needs a second key until you unfreeze it in the web app.")
    lines.append(f"Owner changes wait {describe_wait(protection['wait_secs'])}, and "
                 f"{describe_share(protection['no_wait_bps'])}.")
    guardian = protection["guardian"]
    lines.append(f"Guardian: <code>{html.escape(guardian)}</code>" if guardian
                 else "Guardian: none. Your passkeys are your second keys.")
    if state["turn_off_at"]:
        lines.append(f"⚠️ Someone asked to turn protection off; it can be turned off from "
                     f"{_when(state['turn_off_at'])}. If this wasn't you, call it off in the web app "
                     "(Controls → Theft protection), or recover the wallet.")
    if not state["entries"]:
        lines.append("Nothing is waiting.")
    else:
        lines.append("Waiting:")
        for entry in state["entries"]:
            when = "ready to run" if entry["ready"] else f"can run from {_when(entry['ready_at'])}"
            lines.append(f"• {html.escape(entry['description'])} ({when}). Not yours? Cancel it: "
                         f"{html.escape(entry['cancel_url'])}")
    lines.append(f"If someone has your owner key, freeze the wallet: {html.escape(state['freeze_url'])}")
    return lines


async def balance_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles /balance: the wallet's balances on the network in use."""
    acting = await _acting_account(update, context)
    if acting is None:
        return
    user_id, chain_id, network = acting
    rows = await asyncio.to_thread(_read_balances, user_id, chain_id, network)
    await _reply_lines(update.message.reply_text, chain_id, balance_lines(rows) if rows is not None else [READ_FAILED])


async def limit_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles /limit: the spending limit, the pause, and the devices' approval."""
    acting = await _acting_account(update, context)
    if acting is None:
        return
    user_id, chain_id, network = acting
    status = await asyncio.to_thread(wallet_alerts.wallet_status, user_id, chain_id, network)
    lines = (limit_lines(status, get_chain_display_name(chain_id), int(time.time()))
             if status is not None else [READ_FAILED])
    await _reply_lines(update.message.reply_text, chain_id, lines)


async def history_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles /history: the last few transactions on the network in use, from the database."""
    acting = await _acting_account(update, context)
    if acting is None:
        return
    user_id, chain_id, _ = acting
    rows = get_transactions(user_id, chain_id, limit=HISTORY_COMMAND_ROWS)
    lines = history_lines(rows) if rows else ["No transactions yet."]
    lines.append("All of them are in the web app's History tab.")
    await _reply_lines(update.message.reply_text, chain_id, lines)


async def positions_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles /positions: the wallet's Uniswap V3 positions, on a network that trades there."""
    acting = await _acting_account(update, context)
    if acting is None:
        return
    user_id, chain_id, network = acting
    if get_exchange(chain_id) != "uniswap-v3":
        lines = [f"Positions are Uniswap V3's, and on {html.escape(get_chain_display_name(chain_id))} the "
                 "assistant trades on PancakeSwap: your LP tokens are in /balance."]
    else:
        positions = await asyncio.to_thread(wallet_alerts.wallet_positions, user_id, chain_id, network)
        if positions is None:
            lines = [READ_FAILED]
        else:
            lines = position_lines(positions) or ["No positions."]
    await _reply_lines(update.message.reply_text, chain_id, lines)


async def contacts_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles /contacts: the people the assistant may pay. They are changed in the web app."""
    acting = await _acting_account(update, context)
    if acting is None:
        return
    user_id, chain_id, _ = acting
    contacts = get_all_contacts(user_id)
    lines = [f"• {html.escape(c['name'])}: <code>{html.escape(c['address'])}</code>" for c in contacts]
    if not lines:
        lines = ["No contacts yet. The assistant can only pay people saved in the web app."]
    lines.append("Add or remove contacts in the web app.")
    await _reply_lines(update.message.reply_text, chain_id, lines)


async def protection_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles /protection: the wallet's theft protection and any change waiting on it."""
    acting = await _acting_account(update, context)
    if acting is None:
        return
    user_id, chain_id, network = acting
    state = await asyncio.to_thread(_read_protection, user_id, chain_id, network)
    await _reply_lines(update.message.reply_text, chain_id, protection_lines(state) if state is not None else [READ_FAILED])


async def unknown_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Answers a command the bot doesn't have, rather than leaving it unanswered."""
    await update.message.reply_text("I don't know that command. /help lists the ones I have.")


# Every command: its name, its handler, and its line in Telegram's command menu, in menu order.
COMMANDS = (
    ("start", start, "Start, or link this chat"),
    ("help", help_cmd, "What I can do"),
    ("balance", balance_cmd, "What's in the wallet"),
    ("limit", limit_cmd, "Your spending limit and your devices' approval"),
    ("history", history_cmd, "The last transactions"),
    ("positions", positions_cmd, "Your Uniswap positions"),
    ("contacts", contacts_cmd, "Who the assistant can pay"),
    ("protection", protection_cmd, "Theft protection and any change waiting"),
    ("chain", chain_cmd, "Pick the network the commands show"),
)


def build_bot(token: str, networks: dict[int, str]) -> Application:
    """
    The bot: its handlers and the networks it serves.

    The networks go in bot_data, where every handler and job reads them. Which one a command reads
    is the account's own choice (/chain), read from the database -- nothing in a message sets it.

    @param token     The bot's token from BotFather.
    @param networks  {chain_id: this server's network name (network_config.network_name)} for every
                     chain to serve: the BOT_CHAINS whose network answered at startup.
    """
    bot = Application.builder().token(token).concurrent_updates(True).build()
    bot.bot_data["networks"] = dict(networks)
    for name, handler, _ in COMMANDS:
        bot.add_handler(CommandHandler(name, handler, filters=PRIVATE_MESSAGES))
    bot.add_handler(CallbackQueryHandler(chain_chosen, pattern=r"^chain:"))
    bot.add_handler(CallbackQueryHandler(old_card_tap, pattern=r"^q:"))
    bot.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & PRIVATE_MESSAGES, not_a_command))
    # Last: only a command none of the handlers above took gets here.
    bot.add_handler(MessageHandler(filters.COMMAND & PRIVATE_MESSAGES, unknown_cmd))
    return bot


def check_network(chain_id: int, network: str) -> str | None:
    """
    Why the bot must not serve `chain_id`, or None when its network answers as that chain.

    The bot must never read one chain while it means another, so the network's RPC is asked which
    chain it is: a wrong rpcs row or a fork on the wrong port leaves that network out instead.

    @return  The reason, or None.
    """
    try:
        w3, _ = load_network_config_by_name(network)
    except ValueError as e:
        return str(e)
    try:
        live_id = w3.eth.chain_id
    except Exception as e:
        # The type only: the error's text can hold the RPC's URL, API key and all.
        return f"can't reach {network} ({type(e).__name__})"
    if live_id != chain_id:
        return f"the RPC for {network} is chain {live_id}, not {chain_id}"
    return None


async def serve(bot: Application):
    """
    Runs the bot until the process is told to stop (Ctrl-C, or SIGTERM from a service manager), and
    puts its commands in Telegram's menu -- which also takes off the ones it no longer has.
    """
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    async with contextlib.AsyncExitStack() as running:
        try:
            await running.enter_async_context(bot)  # initialize() now, shutdown() at exit
        except InvalidToken:
            raise SystemExit(f"Telegram refused the token in {TOKEN_ENV}. Check it in .env.")
        await bot.bot.set_my_commands([BotCommand(name, menu) for name, _, menu in COMMANDS])
        await bot.start()
        running.push_async_callback(bot.stop)
        await bot.updater.start_polling()
        running.push_async_callback(bot.updater.stop)
        print(f"@{bot.bot.username} is serving {', '.join(bot.bot_data['networks'].values())}.")
        await stop.wait()


def main():
    install_log_redaction()

    # The bot reads columns the latest migrations add (users.telegram_chain_id, from 6). It never
    # migrates the database itself: that is `make db`'s job.
    if schema_version(get_db()) < len(MIGRATIONS):
        raise SystemExit("The database is out of date: run `make db`, then start the bot again.")

    token = bot_token()
    if token is None:
        legacy = legacy_vars_set()
        if legacy:
            # Set up before there was one bot for every network: say what to change, not just "missing".
            raise SystemExit(
                f"{TOKEN_ENV} is not set. Mitfah runs one Telegram bot for every network now: put its "
                f"token in {TOKEN_ENV} and its username in {USERNAME_ENV}, and delete "
                f"{', '.join(legacy)} from .env."
            )
        raise SystemExit(f"{TOKEN_ENV} is not set: put the bot's token from BotFather in .env.")

    networks = {}
    for chain_id in BOT_CHAINS:
        network = network_name(chain_id)
        problem = check_network(chain_id, network)
        if problem:
            print(f"Not serving {get_chain_display_name(chain_id)}: {problem}.")
            continue
        networks[chain_id] = network
    if not networks:
        raise SystemExit("The bot can't start: none of its networks is up (see above).")
    asyncio.run(serve(build_bot(token, networks)))


if __name__ == "__main__":
    main()
