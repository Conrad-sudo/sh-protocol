"""
The Telegram bot, offline: one bot for every network, each account's commands reading the network it
picked with /chain (or the only one it has), only private chats answered, one link enough, every
reply headed by its network's name and kept within Telegram's limit. Then the commands: the reads,
/protection with its cancel links, the check just after /start, a typed message pointed at the web
app, and an old quote card's tap answered -- and nothing in the bot that could chat or send.

No Telegram and no chain: updates and the bot are stand-ins, and the wallet reads are swapped for
recorders. Runs against a throwaway database.

Run: make telebot-test   (or: python app/tests/test_telebot.py)
"""
import asyncio
import contextlib
import io
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from types import SimpleNamespace

from checks import check, finish   # first: it puts app/ on sys.path for the imports below

# A scratch database, set before app modules import and read db.DB_PATH.
_tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp_db.close()

import db                                         # noqa: E402
db.DB_PATH = _tmp_db.name
db.init_db()

from telegram import CallbackQuery, Chat, Message, MessageEntity, Update, User  # noqa: E402
from telegram.constants import ParseMode          # noqa: E402
from telegram.error import Forbidden              # noqa: E402
from telegram.ext import CallbackQueryHandler     # noqa: E402

import telebot                                    # noqa: E402
import telegram_format                            # noqa: E402
import wallet_alerts                              # noqa: E402
from web3 import Web3                             # noqa: E402

MAINNET, SEPOLIA, BSC, ARBITRUM, BASE, CELO = 1, 11155111, 56, 42161, 8453, 42220
# What the bot serves in most checks: every network but Ethereum, as if its RPC were down.
BOT_DATA = {"networks": {SEPOLIA: "sepolia", BSC: "bsc", ARBITRUM: "arbitrum", BASE: "base"}}
WALLET = "0x000000000000000000000000000000000000dEaD"
SAM = Web3.to_checksum_address("0x" + "5a" * 20)
# Where the bot points people: the web app at this address.
WEB_APP = "https://app.mitfah.example"
os.environ["WEB_APP_URL"] = WEB_APP


def make_user(chat_id: int | None, wallet_chains=(SEPOLIA,), saved: str = "sepolia") -> int:
    """An account with wallets on `wallet_chains`, last deployed on `saved`, linked to `chat_id`."""
    user_id = db.create_user()
    for chain_id in wallet_chains:
        db.save_wallet_address(user_id, chain_id, WALLET)
    db.save_user_network(user_id, saved)
    if chat_id is not None:
        db.link_telegram(user_id, chat_id)
    return user_id


class FakeBot:
    """
    The bot as handlers and jobs see it. `errors` maps a chat to what sending to it raises. What it
    sends lands in `sent` as (chat, text), and the options it was sent with in `options`.
    """

    def __init__(self, errors: dict | None = None):
        self.errors = errors or {}
        self.sent: list[tuple[int, str]] = []
        self.options: list[dict] = []

    async def send_message(self, chat_id, text, **options):
        if chat_id in self.errors:
            raise self.errors[chat_id]
        self.sent.append((chat_id, text))
        self.options.append(options)
        return SimpleNamespace(chat_id=chat_id, message_id=1)


# How each reply of the last run() was sent: the options handed to reply_text, in order.
reply_options: list[dict] = []


def run(handler, chat_id: int, text: str = "", args: list | None = None, bot_data: dict | None = None,
        refuse_formatting: bool = False):
    """
    Runs one handler for a message from `chat_id` to the bot, serving BOT_DATA's networks unless
    `bot_data` says otherwise.

    @param refuse_formatting  Telegram answers every formatted message with BadRequest, as it does
                              markup it can't parse.
    @return  (the replies, the one-off jobs it scheduled). Their options land in reply_options.
    """
    from telegram.error import BadRequest

    replies, jobs = [], []
    reply_options.clear()

    async def reply_text(reply, **options):
        if refuse_formatting and "parse_mode" in options:
            raise BadRequest("Can't parse entities: unsupported start tag")
        replies.append(reply)
        reply_options.append(options)
        return SimpleNamespace(chat_id=chat_id, message_id=1)

    update = SimpleNamespace(message=SimpleNamespace(chat_id=chat_id, text=text, reply_text=reply_text))
    context = SimpleNamespace(
        args=args or [],
        bot_data=bot_data or BOT_DATA,
        bot=FakeBot(),
        job_queue=SimpleNamespace(run_once=lambda callback, **kwargs: jobs.append((callback, kwargs))),
    )
    asyncio.run(handler(update, context))
    return replies, jobs


def tap(chat_id: int, data: str, chat_type: str = Chat.PRIVATE, from_id: int | None = None,
        bot_data: dict | None = None, no_chat: bool = False, handler=None):
    """
    Taps a button carrying `data` (a network's, unless `handler` says otherwise): in a private chat,
    by that chat's own user, unless told otherwise. `no_chat` is a tap on a message sent inline,
    which has no chat.

    @return  (how the query was answered, as [(text, show_alert)], the texts the message was edited
             to, what the bot sent).
    """
    answers, edits = [], []

    async def answer(text=None, show_alert=None, **_):
        answers.append((text, show_alert))

    async def edit_message_text(text, **_):
        edits.append(text)

    update = SimpleNamespace(
        callback_query=SimpleNamespace(data=data, answer=answer, edit_message_text=edit_message_text),
        effective_chat=None if no_chat else SimpleNamespace(id=chat_id, type=chat_type),
        effective_user=SimpleNamespace(id=chat_id if from_id is None else from_id),
    )
    bot = FakeBot()
    asyncio.run((handler or telebot.chain_chosen)(update, SimpleNamespace(bot_data=bot_data or BOT_DATA, bot=bot)))
    return answers, edits, bot.sent


def buttons(options: dict) -> list[tuple[str, str]]:
    """A reply's buttons, as (label, data) -- (label, url) for a link -- or [] when it has none."""
    markup = options.get("reply_markup")
    return [(b.text, b.callback_data or b.url) for row in markup.inline_keyboard for b in row] if markup else []


ASKED = "Which network should I use? Pick one, then send the command again."
HISTORY_TAIL = "All of them are in the web app's History tab."


def test_each_account_reads_its_network():
    print("\n[1] a command reads the network the account picked, not the one it last deployed on")
    user = make_user(1001, wallet_chains=(SEPOLIA, BASE), saved="sepolia")
    db.add_transaction(user, SEPOLIA, WALLET, "assistant", "on Sepolia", "confirmed",
                       tx_hash="0x" + "11" * 32, mined_at=int(time.time()))

    replies, _ = run(telebot.history_cmd, 1001)
    check("with two networks and none picked, the user is asked which, and to send it again",
          replies == [ASKED], str(replies))
    check("with a button for each network", buttons(reply_options[0])
          == [("Sepolia", f"chain:{SEPOLIA}"), ("Base", f"chain:{BASE}")], str(buttons(reply_options[0])))
    check("and nothing is picked for them", db.get_telegram_chain(user) is None)

    answers, edits, _ = tap(1001, f"chain:{BASE}")
    check("tapping Base picks it", db.get_telegram_chain(user) == BASE)
    check("and says so", answers == [("You're on Base now.", None)]
          and len(edits) == 1 and edits[0].startswith("You're on Base now"), f"{answers} {edits}")

    replies, _ = run(telebot.history_cmd, 1001)
    check("the command reads Base, under its name",
          replies == [f"<b>Base</b>\n\nNo transactions yet.\n{HISTORY_TAIL}"], str(replies))

    tap(1001, f"chain:{SEPOLIA}")
    replies, _ = run(telebot.history_cmd, 1001)
    check("after switching, it reads Sepolia", replies[0].startswith("<b>Sepolia</b>\n\n• ")
          and "on Sepolia" in replies[0], str(replies))

    only = make_user(1002, wallet_chains=(SEPOLIA,), saved="sepolia")
    replies, _ = run(telebot.history_cmd, 1002)
    check("with one network, it is picked without asking", replies[0].startswith("<b>Sepolia</b>"), str(replies))
    check("and remembered", db.get_telegram_chain(only) == SEPOLIA)

    make_user(1003, wallet_chains=(CELO,), saved="celo")
    replies, _ = run(telebot.history_cmd, 1003)
    check("with wallets only where the bot doesn't serve, the user is told where to set one up",
          replies == [telebot.NO_SERVED_WALLET_MESSAGE], str(replies))

    replies, _ = run(telebot.history_cmd, 1009)
    check("an unlinked chat is refused", replies == [telebot.UNLINKED_MESSAGE], str(replies))


def test_a_lost_network_is_not_replaced():
    print("\n[1b] a picked network the bot no longer serves is not swapped for another without asking")
    user = make_user(1006, wallet_chains=(SEPOLIA, BASE))
    tap(1006, f"chain:{BASE}")
    base_down = {"networks": {SEPOLIA: "sepolia", BSC: "bsc"}}

    replies, _ = run(telebot.history_cmd, 1006, bot_data=base_down)
    check("nothing is read, though only one network is left: the user is told why they're asked",
          replies == ["Base isn't available right now. Which network should I use? Pick one, then send the "
                      "command again."], str(replies))
    check("and offered what is left", buttons(reply_options[0]) == [("Sepolia", f"chain:{SEPOLIA}")],
          str(buttons(reply_options[0])))
    check("the pick is kept", db.get_telegram_chain(user) == BASE)

    replies, _ = run(telebot.chain_cmd, 1006, bot_data=base_down)
    check("/chain says the same", replies == ["Base isn't available right now. Which network should I use?"]
          and buttons(reply_options[0]) == [("Sepolia", f"chain:{SEPOLIA}")], str(replies))

    replies, _ = run(telebot.history_cmd, 1006)
    check("once Base is back, the command reads it", replies[0].startswith("<b>Base</b>"), str(replies))


def test_start_and_help():
    print("\n[2] one link is enough; /start and /help name the network, or ask for one")
    user = make_user(None, wallet_chains=(SEPOLIA, BASE))
    db.save_telegram_link_nonce("nonce-1004", user, int(time.time()) + 600)

    replies, jobs = run(telebot.start, 1004, args=["nonce-1004"])
    check("/start with the link links the chat", db.get_user_id_by_telegram_chat_id(1004) == user)
    check("and says so, saying the alerts come here",
          len(replies) == 2 and replies[0].startswith("✅ Telegram linked") and "alerts" in replies[0], str(replies))
    check("no network picked yet: it asks which",
          replies[1] == "Welcome to Mitfah. Which network should I use? You can switch any time with /chain."
          and buttons(reply_options[1]) == [("Sepolia", f"chain:{SEPOLIA}"), ("Base", f"chain:{BASE}")],
          str(replies))
    check("and looks at the wallets straight away",
          [(callback, kwargs["chat_id"], kwargs["data"]) for callback, kwargs in jobs]
          == [(telebot.first_check, 1004, user)], str(jobs))

    tap(1004, f"chain:{BASE}")
    replies, jobs = run(telebot.start, 1004)
    check("once picked, /start welcomes them, naming the network the commands show",
          len(replies) == 1 and replies[0].startswith("Welcome to Mitfah. I'll send your alerts here.")
          and "your Base wallet" in replies[0] and "/help" in replies[0] and "/chain" in replies[0]
          and buttons(reply_options[0]) == [], str(replies))
    check("and offers no chat", not any(word in replies[0].lower() for word in ("ask me", "pay a contact", "swap")),
          str(replies))
    check("and looks at the wallets again", len(jobs) == 1, str(jobs))

    only = make_user(1007, wallet_chains=(BSC,))
    replies, _ = run(telebot.start, 1007)
    check("with one network, /start puts them on it", "your BNB Smart Chain wallet" in replies[0]
          and db.get_telegram_chain(only) == BSC, str(replies))

    make_user(1008, wallet_chains=(CELO,))
    replies, jobs = run(telebot.start, 1008)
    check("with no wallet the bot serves, /start says so", replies == [telebot.NO_SERVED_WALLET_MESSAGE], str(replies))
    check("and schedules no check", jobs == [], str(jobs))

    replies, _ = run(telebot.start, 1005)
    check("an unlinked chat is told how to link", replies == [telebot.UNLINKED_MESSAGE], str(replies))

    replies, _ = run(telebot.help_cmd, 1004)
    check("/help says what alerts come, and names the network in use and how to switch",
          len(replies) == 1 and "alerts" in replies[0] and "theft protection" in replies[0]
          and "your Base wallet" in replies[0] and "/chain switches" in replies[0], str(replies))
    check("and lists every command",
          all(f"/{name}" in replies[0] for name, _, _ in telebot.COMMANDS if name not in ("start", "help", "chain")),
          str(replies))
    check("and points at the web app for the assistant, with no preview fetched",
          f"use the web app: {WEB_APP}" in replies[0] and reply_options[0] == {"link_preview_options": telebot.NO_PREVIEW},
          f"{replies} {reply_options}")
    check("and offers nothing it no longer does",
          not any(gone in replies[0] for gone in ("/send", "/swap", "/cancel", "/web", "/feedback", "Write to me")),
          str(replies))
    replies, _ = run(telebot.help_cmd, 1007)
    check("on BSC, which has no Uniswap positions, /positions isn't offered", "/positions" not in replies[0],
          str(replies))
    replies, _ = run(telebot.help_cmd, 1005)
    check("unlinked, or with no network yet, it says how to pick one",
          "show your wallet:" in replies[0] and "/chain picks it" in replies[0], str(replies))


def test_chain_command():
    print("\n[2b] /chain offers the networks the account has a wallet on that the bot is serving")
    user = make_user(1010, wallet_chains=(SEPOLIA, BSC, BASE, CELO))
    bsc_down = {"networks": {SEPOLIA: "sepolia", ARBITRUM: "arbitrum", BASE: "base"}}

    replies, _ = run(telebot.chain_cmd, 1010, bot_data=bsc_down)
    check("only live networks with a wallet, in a fixed order",
          replies == ["Which network should I use?"]
          and buttons(reply_options[0]) == [("Sepolia", f"chain:{SEPOLIA}"), ("Base", f"chain:{BASE}")],
          f"{replies} {buttons(reply_options[0])}")

    tap(1010, f"chain:{BASE}", bot_data=bsc_down)
    replies, _ = run(telebot.chain_cmd, 1010, bot_data=bsc_down)
    check("the one in use has a ✓", replies == ["You're on Base. Tap a network to switch."]
          and buttons(reply_options[0]) == [("Sepolia", f"chain:{SEPOLIA}"), ("✓ Base", f"chain:{BASE}")],
          f"{replies} {buttons(reply_options[0])}")
    check("as the account's own choice", db.get_telegram_chain(user) == BASE)

    make_user(1011, wallet_chains=(SEPOLIA,))
    replies, _ = run(telebot.chain_cmd, 1011)
    check("with one network, it is already picked",
          replies == ["You're on Sepolia. Tap a network to switch."]
          and buttons(reply_options[0]) == [("✓ Sepolia", f"chain:{SEPOLIA}")], str(replies))

    make_user(1012, wallet_chains=(CELO,))
    replies, _ = run(telebot.chain_cmd, 1012)
    check("with none, it says so", replies == [telebot.NO_SERVED_WALLET_MESSAGE] and buttons(reply_options[0]) == [],
          str(replies))
    replies, _ = run(telebot.chain_cmd, 1019)
    check("an unlinked chat is refused", replies == [telebot.UNLINKED_MESSAGE], str(replies))


def test_taps_are_checked():
    print("\n[2c] a tap counts only in the account's own private chat, for a network it can use now")
    user = make_user(1020, wallet_chains=(SEPOLIA, BASE))
    refused = [("That network isn't available. Send /chain to see yours.", True)]

    for data, why in ((f"chain:{BSC}", "a live network it has no wallet on"),
                      (f"chain:{MAINNET}", "a network the bot isn't serving"),
                      (f"chain:{CELO}", "a network the bot never serves"),
                      ("chain:8453x", "data that isn't a network"), ("chain:", "no network at all")):
        answers, edits, _ = tap(1020, data)
        check(f"forged {data!r} ({why}) is refused",
              answers == refused and edits == [] and db.get_telegram_chain(user) is None, f"{answers} {edits}")

    for chat_type in (Chat.GROUP, Chat.SUPERGROUP, Chat.CHANNEL):
        answers, edits, sent = tap(1020, f"chain:{BASE}", chat_type=chat_type)
        check(f"a tap in a {chat_type} is answered with nothing, and changes nothing",
              answers == [(None, None)] and edits == [] and sent == [] and db.get_telegram_chain(user) is None,
              f"{answers} {edits} {sent}")
    answers, edits, sent = tap(1020, f"chain:{BASE}", from_id=1021)
    check("so is one in the chat by someone else",
          answers == [(None, None)] and edits == [] and db.get_telegram_chain(user) is None, f"{answers} {edits}")
    answers, edits, sent = tap(1020, f"chain:{BASE}", no_chat=True)
    check("and one on a message with no chat",
          answers == [(None, None)] and edits == [] and db.get_telegram_chain(user) is None, f"{answers} {edits}")

    answers, edits, sent = tap(1029, f"chain:{BASE}")
    check("an unlinked chat's tap is answered, and the chat told how to link",
          answers == [(None, None)] and edits == [] and sent == [(1029, telebot.UNLINKED_MESSAGE)], f"{answers} {sent}")

    answers, edits, _ = tap(1020, f"chain:{BASE}")
    check("the real thing counts", db.get_telegram_chain(user) == BASE and answers == [("You're on Base now.", None)]
          and edits == ["You're on Base now: the commands show your Base wallet until you switch with /chain. "
                        "Alerts come for every network."],
          f"{answers} {edits}")


def telegram_update(chat_type: str, edited: bool = False, text: str = "hello") -> Update:
    entities = [MessageEntity(MessageEntity.BOT_COMMAND, 0, len(text.split()[0]))] if text.startswith("/") else None
    message = Message(
        message_id=1, date=datetime.now(timezone.utc), chat=Chat(id=5, type=chat_type), text=text, entities=entities
    )
    return Update(update_id=1, edited_message=message) if edited else Update(update_id=1, message=message)


def button_update(data: str, chat_type: str = Chat.PRIVATE, from_id: int = 5) -> Update:
    """A real tap on a button carrying `data`, under a message in chat 5."""
    message = Message(
        message_id=1, date=datetime.now(timezone.utc), chat=Chat(id=5, type=chat_type), text="Which network?"
    )
    query = CallbackQuery(id="1", from_user=User(id=from_id, first_name="Sam", is_bot=False), chat_instance="1",
                          data=data, message=message)
    return Update(update_id=1, callback_query=query)


def test_private_chats_only():
    print("\n[3] only new messages, and taps, in private chats are answered")
    bot = telebot.build_bot("123:test-token", {BASE: "base"})
    check("the bot carries the networks it serves", bot.bot_data == {"networks": {BASE: "base"}}, str(bot.bot_data))
    check("it runs no daily check of its own: the keeper does", bot.job_queue.jobs() == (), str(bot.job_queue.jobs()))

    handlers = bot.handlers[0]
    commands = {name for h in handlers for name in getattr(h, "commands", ())}
    check("every command has a handler", commands == {name for name, _, _ in telebot.COMMANDS}, str(sorted(commands)))
    check("plus two kinds of button, ordinary messages, and commands it doesn't have",
          len(handlers) == len(telebot.COMMANDS) + 4, str(len(handlers)))
    check("a command it doesn't have is answered last, after every real one",
          handlers[-1].callback is telebot.unknown_cmd and handlers[-2].callback is telebot.not_a_command)
    for handler in handlers:
        if isinstance(handler, CallbackQueryHandler):
            continue
        commands = getattr(handler, "commands", None)
        name = f"/{min(commands)}" if commands else handler.callback.__name__
        # The unknown-command handler takes commands only; every other filter is what decides here.
        text = "/nope" if handler.callback is telebot.unknown_cmd else "hello"
        check(f"{name}: a private chat is answered",
              bool(handler.filters.check_update(telegram_update(Chat.PRIVATE, text=text))))
        for chat_type in (Chat.GROUP, Chat.SUPERGROUP, Chat.CHANNEL):
            check(f"{name}: a {chat_type} is not",
                  not handler.filters.check_update(telegram_update(chat_type, text=text)))
        check(f"{name}: nor an edited message",
              not handler.filters.check_update(telegram_update(Chat.PRIVATE, edited=True, text=text)))
    check("an ordinary message isn't taken for a command",
          not handlers[-1].filters.check_update(telegram_update(Chat.PRIVATE)))

    taps = [h for h in handlers if isinstance(h, CallbackQueryHandler)]
    check("network taps go to chain_chosen, an old quote card's to old_card_tap",
          [t.callback for t in taps] == [telebot.chain_chosen, telebot.old_card_tap], str(taps))
    check("a network button's tap is taken by the first", bool(taps[0].check_update(button_update(f"chain:{BASE}")))
          and not taps[1].check_update(button_update(f"chain:{BASE}")))
    check("an old card's by the second", bool(taps[1].check_update(button_update("q:no:8453:abc")))
          and not taps[0].check_update(button_update("q:no:8453:abc")))
    # The handler can't filter by chat, so chain_chosen checks by hand ([2c]); here, on real updates.
    check("a real tap in a private chat is from that chat", telebot._private_chat_id(button_update("chain:1")) == 5)
    for chat_type in (Chat.GROUP, Chat.SUPERGROUP, Chat.CHANNEL):
        check(f"a real tap in a {chat_type} is not taken",
              telebot._private_chat_id(button_update("chain:1", chat_type=chat_type)) is None)
    check("nor one by someone else", telebot._private_chat_id(button_update("chain:1", from_id=6)) is None)


def test_nothing_chats_or_sends():
    print("\n[3b] the bot can't chat or send: no agent, no turn, no command that spends")
    check("the assistant isn't even loaded", "smart_wallet_agent" not in sys.modules)
    check("nor is anything that bundles a transaction",
          not any(hasattr(telebot, name) for name in ("chat_turn", "use_bundler_key", "send_cmd", "swap_cmd",
                                                       "cancel_cmd", "quote_button", "start_chat")))
    names = [name for name, _, _ in telebot.COMMANDS]
    check("the commands are the reads, linking, help and the network",
          names == ["start", "help", "balance", "limit", "history", "positions", "contacts", "protection", "chain"],
          str(names))

    make_user(1030, wallet_chains=(BASE,))
    replies, _ = run(telebot.not_a_command, 1030, text="send 10 USDC to Sam")
    check("a typed message gets a pointer to the web app, and nothing else",
          replies == [telebot.chat_reply()] and WEB_APP in replies[0] and "/help" in replies[0], str(replies))
    check("with no preview fetched", reply_options[0] == {"link_preview_options": telebot.NO_PREVIEW}, str(reply_options))
    replies, _ = run(telebot.not_a_command, 1039, text="hi")
    check("an unlinked chat is told how to link instead", replies == [telebot.UNLINKED_MESSAGE], str(replies))

    for data in ("q:no:8453:abc", "q:ok:8453:abc", "q:anything"):
        answers, edits, sent = tap(1030, data, handler=telebot.old_card_tap)
        check(f"a tap on an old quote card ({data}) is answered, pointing at the web app",
              answers == [(telebot.OLD_CARD, True)] and edits == [] and sent == [], f"{answers} {sent}")


def test_replies_fit_telegram():
    print("\n[4] long replies are split to fit Telegram, and go out plain if the formatting is refused")
    limit = telegram_format.MAX_MESSAGE_CHARS
    text = "\n".join(f"line {i}: " + "x" * 60 for i in range(200))   # ~14k characters
    parts = telegram_format.split_message(text)
    check("a long reply becomes several messages", len(parts) > 1, str(len(parts)))
    check("each fits", all(len(part) <= limit for part in parts), str([len(p) for p in parts]))
    check("cut at line breaks, nothing lost", "\n".join(parts) == text)

    parts = telegram_format.split_message("y" * (limit * 2 + 5))
    check("a reply without line breaks is cut at the limit",
          [len(p) for p in parts] == [limit, limit, 5], str([len(p) for p in parts]))
    check("an empty reply is no messages", telegram_format.split_message("  \n") == [])

    user = make_user(1101, wallet_chains=(BASE,))
    for i in range(150):
        db.save_contact(user, f"friend {i:03d} " + "x" * 30, SAM, 1, "0x" + "11" * 65)
    replies, _ = run(telebot.contacts_cmd, 1101)
    check("a long list becomes several messages", len(replies) > 1, str(len(replies)))
    check("the network's name heads the first message only",
          replies[0].startswith("<b>Base</b>\n\n• friend 000") and not any("<b>Base</b>" in r for r in replies[1:]),
          str([r[:30] for r in replies]))
    check("every message fits", all(len(telegram_format.plain_text(r)) <= limit for r in replies),
          str([len(telegram_format.plain_text(r)) for r in replies]))
    check("each opens and closes its own formatting", all(r.count("<code>") == r.count("</code>") for r in replies))
    check("with nothing lost", sum(r.count("• friend") for r in replies) == 150)
    check("as HTML, with no link preview fetched",
          reply_options[0] == {"parse_mode": ParseMode.HTML, "link_preview_options": telebot.NO_PREVIEW}
          and telebot.NO_PREVIEW.is_disabled, str(reply_options[0]))

    make_user(1102, wallet_chains=(BASE,))
    replies, _ = run(telebot.history_cmd, 1102, refuse_formatting=True)
    check("if Telegram refuses the formatting, the same words go out plain",
          replies == [f"Base\n\nNo transactions yet.\n{HISTORY_TAIL}"] and "parse_mode" not in reply_options[0],
          f"{replies} {reply_options}")


def test_first_check():
    print("\n[5] just after /start, every network the user can use is checked, as the keeper's daily check would")
    both = make_user(2006, wallet_chains=(ARBITRUM, MAINNET))
    networks = {"networks": {ARBITRUM: "arbitrum", MAINNET: "mainnet"}}
    read = []

    def fake_warnings(user_id, chain_id, network, now):
        read.append((user_id, chain_id, network))
        return [f"⚠️ Low spending budget on {chain_id} <b>"]

    original = wallet_alerts.warnings_for
    wallet_alerts.warnings_for = fake_warnings
    try:
        bot = FakeBot()
        job = SimpleNamespace(chat_id=2006, data=both)
        asyncio.run(telebot.first_check(SimpleNamespace(bot_data=networks, bot=bot, job=job)))
        check("every network the user can use, in /chain's order, each on its own network",
              read == [(both, MAINNET, "mainnet"), (both, ARBITRUM, "arbitrum")], str(read))
        check("each warning goes to the chat, under its network's name, escaped, as the keeper's look",
              bot.sent == [(2006, "<b>Ethereum</b>\n\n⚠️ Low spending budget on 1 &lt;b&gt;"),
                           (2006, "<b>Arbitrum One</b>\n\n⚠️ Low spending budget on 42161 &lt;b&gt;")], str(bot.sent))

        read.clear()
        bot = FakeBot(errors={2006: Forbidden("bot was blocked by the user")})
        asyncio.run(telebot.first_check(SimpleNamespace(bot_data=networks, bot=bot, job=job)))
        check("a chat that blocked the bot since gets nothing more", read == [(both, MAINNET, "mainnet")]
              and bot.sent == [], f"{read} {bot.sent}")
    finally:
        wallet_alerts.warnings_for = original


LEGACY_VARS = [f"MITFAH_{stem}_{kind}" for stem in ("ETH", "SEPOLIA", "BSC", "ARB", "BASE")
               for kind in ("API", "USERNAME")]


def _exit_reason(call) -> str | None:
    """What `call` exits the process with, or None if it doesn't. Its prints go nowhere."""
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            call()
    except SystemExit as e:
        return str(e)
    return None


def test_network_check():
    print("\n[6] the bot starts only on an up-to-date database, with its token, on networks that answer")
    original = telebot.load_network_config_by_name

    def network_answering(answer):
        def load(name):
            if isinstance(answer, Exception):
                class Eth:
                    @property
                    def chain_id(self):
                        raise answer
                return SimpleNamespace(eth=Eth()), BASE
            return SimpleNamespace(eth=SimpleNamespace(chain_id=answer)), BASE
        return load

    try:
        telebot.load_network_config_by_name = network_answering(BASE)
        check("the right chain: it is served", telebot.check_network(BASE, "base") is None)

        telebot.load_network_config_by_name = network_answering(1)
        reason = telebot.check_network(BASE, "base")
        check("another chain: it is not", reason == "the RPC for base is chain 1, not 8453", str(reason))

        telebot.load_network_config_by_name = network_answering(
            ConnectionError("https://base-mainnet.example/v2/SECRET-KEY refused"))
        reason = telebot.check_network(BASE, "base")
        check("no answer: it is not, and the RPC's URL stays out of the reason",
              reason == "can't reach base (ConnectionError)", str(reason))

        def missing(name):
            raise ValueError(f"Chain name '{name}' not found in database")

        telebot.load_network_config_by_name = missing
        reason = telebot.check_network(BASE, "base-fork")
        check("a network the database lacks: it is not", reason == "Chain name 'base-fork' not found in database",
              str(reason))
    finally:
        telebot.load_network_config_by_name = original

    # main() itself, up to the point where it would start polling. load_dotenv has filled the
    # environment from the real .env, so every bot variable is set here by hand.
    names = ["MITFAH_API", "MITFAH_USERNAME", *LEGACY_VARS]
    saved_env = {name: os.environ.get(name) for name in names}
    original_check, original_serve = telebot.check_network, telebot.serve
    served = []

    async def fake_serve(bot):
        served.append(bot)

    conn = db.get_db()
    try:
        for name in names:
            os.environ.pop(name, None)
        os.environ["MITFAH_BASE_API"] = "123:base"
        os.environ["MITFAH_BASE_USERNAME"] = "mitfah_base_bot"

        conn.execute(f"PRAGMA user_version = {len(db.MIGRATIONS) - 1}")
        reason = _exit_reason(telebot.main)
        check("an out-of-date database: it stops and says to run make db",
              reason is not None and "make db" in reason, str(reason))
        conn.execute(f"PRAGMA user_version = {len(db.MIGRATIONS)}")

        reason = _exit_reason(telebot.main)
        check("no MITFAH_API but the old per-network variables: it names what to change",
              reason is not None and "MITFAH_API is not set" in reason and "MITFAH_USERNAME" in reason
              and "delete MITFAH_BASE_API, MITFAH_BASE_USERNAME from .env" in reason, str(reason))
        for name in LEGACY_VARS:
            os.environ.pop(name, None)
        reason = _exit_reason(telebot.main)
        check("no token at all: it says where it goes",
              reason == "MITFAH_API is not set: put the bot's token from BotFather in .env.", str(reason))

        os.environ["MITFAH_API"] = "123:test-token"
        telebot.serve = fake_serve
        telebot.check_network = lambda chain_id, network: None if chain_id in (SEPOLIA, BASE) else "down"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            telebot.main()
        check("only the networks that answer are served, in a fixed order",
              len(served) == 1 and list(served[0].bot_data["networks"].items())
              == [(SEPOLIA, telebot.network_name(SEPOLIA)), (BASE, telebot.network_name(BASE))],
              str(served and served[0].bot_data))
        check("each one left out is named, with why",
              out.getvalue().splitlines() == ["Not serving Ethereum: down.", "Not serving BNB Smart Chain: down.",
                                              "Not serving Arbitrum One: down."], out.getvalue())

        telebot.check_network = lambda chain_id, network: "down"
        reason = _exit_reason(telebot.main)
        check("with none up, it doesn't start", reason is not None and "none of its networks is up" in reason
              and len(served) == 1, str(reason))
    finally:
        telebot.check_network, telebot.serve = original_check, original_serve
        conn.execute(f"PRAGMA user_version = {len(db.MIGRATIONS)}")
        for name, value in saved_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def test_unlinking_forgets_the_network():
    print("\n[7] unlinking the chat forgets the network it picked")
    user = make_user(6001, wallet_chains=(SEPOLIA, BASE))
    tap(6001, f"chain:{BASE}")
    check("Base is picked", db.get_telegram_chain(user) == BASE)

    db.unlink_telegram(user)
    check("unlinked, no network is picked", db.get_telegram_chain(user) is None)
    replies, _ = run(telebot.history_cmd, 6001)
    check("and the chat is a stranger", replies == [telebot.UNLINKED_MESSAGE], str(replies))

    db.link_telegram(user, 6001)
    replies, _ = run(telebot.history_cmd, 6001)
    check("linked again, it is asked afresh", replies == [ASKED], str(replies))


def _position(**overrides) -> dict:
    """A row as positions.read_positions returns it: ETH/USDC, 2,850-3,150 USDC per ETH, in range."""
    share = [{"ticker": "eth", "decimals": 18, "raw": "1"}, {"ticker": "usdc", "decimals": 6, "raw": "1"}]
    return {"id": 7, "pair": "eth/usdc", "base": "eth", "quote": "usdc", "fee_pct": 0.05,
            "min_price": 2850.0, "max_price": 3150.0, "full_range": False, "current_price": 3000.0,
            "in_range": True, "amounts": share, "fees": share} | overrides


def test_read_commands():
    print("\n[8] /balance, /limit, /history, /positions and /contacts")
    user = make_user(8001, wallet_chains=(BASE, BSC))
    tap(8001, f"chain:{BASE}")
    saved = (telebot._token_balances, telebot.load_network_config_by_name, wallet_alerts._get_wallet_status,
             wallet_alerts.read_positions)
    read_on = []

    def fake_balances(w3, user_id, chain_id, account):
        read_on.append((user_id, chain_id, account, db.get_user_network(user_id)))
        return [
            {"ticker": "eth", "native": True, "amount": 0.5},
            {"ticker": "usdc", "native": False, "amount": 25.0},
            {"ticker": "weth", "native": False, "amount": 0.0},
            {"ticker": "<b>[claim](https://evil.example)</b>", "native": False, "amount": 3.0},
            {"ticker": "eth/usdc lp", "native": False, "amount": 0.0012, "lp": True},
            {"ticker": "dai", "native": False, "amount": None, "error": "reverted"},
        ]

    try:
        telebot._token_balances = fake_balances
        telebot.load_network_config_by_name = lambda name: (SimpleNamespace(), BASE)
        replies, _ = run(telebot.balance_cmd, 8001)
        check("/balance reads the wallet on the network in use", read_on == [(user, BASE, WALLET, "base")], str(read_on))
        check("the coin first, then what isn't zero, then what couldn't be read -- a token's own name escaped",
              replies == ["<b>Base</b>\n\n• 0.5 ETH\n• 25 USDC\n• 3 &lt;B&gt;[CLAIM](HTTPS://EVIL.EXAMPLE)&lt;/B&gt;\n"
                          "• 0.0012 ETH/USDC LP\nCouldn't read: DAI."], str(replies))
        check("as HTML, so a symbol shaped like a link stays text", "<a " not in replies[0]
              and reply_options[0].get("parse_mode") == ParseMode.HTML, str(reply_options))

        def unreadable(*_):
            raise ConnectionError("https://base.example/v2/SECRET down")

        telebot._token_balances = unreadable
        replies, _ = run(telebot.balance_cmd, 8001)
        check("a failed read says so, and nothing of why", replies == [f"<b>Base</b>\n\n{telebot.READ_FAILED}"], str(replies))

        expires = int(time.time()) + 20 * 86_400 + 600
        status = {"paused": False, "session_active": True, "session_expires_at": expires,
                  "daily_limit_usd": 100.0, "remaining_usd": 80.0, "window_hours": 24.0}
        status_on = []
        wallet_alerts._get_wallet_status = lambda user_id: status_on.append(db.get_user_network(user_id)) or status
        until = datetime.fromtimestamp(expires, tz=timezone.utc)
        replies, _ = run(telebot.limit_cmd, 8001)
        check("/limit reads the wallet on the network in use", status_on == ["base"], str(status_on))
        check("/limit: what's left, per what, and when the devices' approval runs out",
              replies == [f"<b>Base</b>\n\nSpending limit: $80.00 left of $100.00 per day.\n"
                          f"Your devices' approval runs out on {until.day} {until:%b %Y}."], str(replies))
        status["token_limits"] = [{"token": "LINK", "limit": 150.0, "remaining": 50.0}]
        replies, _ = run(telebot.limit_cmd, 8001)
        check("/limit: a token's own limit gets its own line", "LINK limit: 50 left of 150 per day." in replies[0], str(replies))
        # A wallet that counts nothing has no USD limit, whatever figure is stored (0 if the owner
        # skipped it at deploy): say so, never "$0.00 left of $0.00". A token's own limit still shows.
        status.update(limit_applies=False, daily_limit_usd=0.0, remaining_usd=0.0)
        replies, _ = run(telebot.limit_cmd, 8001)
        check("/limit: with nothing counted, it says there is no limit",
              "Spending limit: none. Nothing counts toward one on this wallet." in replies[0]
              and "$0.00" not in replies[0], str(replies))
        check("...and a token's own limit is still listed", "LINK limit: 50 left of 150 per day." in replies[0], str(replies))
        status.update(limit_applies=True, daily_limit_usd=100.0, remaining_usd=80.0)
        del status["token_limits"]
        status.update(paused=True, session_expires_at=int(time.time()) + 86_400 + 600)
        replies, _ = run(telebot.limit_cmd, 8001)
        check("a pause, and a key running out soon, get their warnings instead",
              "⏸ The owner has paused this wallet" in replies[0] and "runs out in 1 day" in replies[0]
              and "approval runs out on" not in replies[0], str(replies))
        status.update(session_active=False)
        replies, _ = run(telebot.limit_cmd, 8001)
        check("no device approved says so", "None of your devices is approved" in replies[0], str(replies))
        check("windows read naturally", [telebot._window(h) for h in (24, 168, 1, 12, 36, 720)]
              == ["per day", "per 7 days", "per hour", "per 12 hours", "per 36 hours", "per 30 days"])

        now = int(time.time())
        db.add_transaction(user, BASE, WALLET, "assistant", "Transfer 10 USDC to 0xabc", "confirmed",
                           tx_hash="0x" + "ab" * 31 + "cdef", mined_at=now - 7200)
        db.add_transaction(user, BASE, WALLET, "assistant", "Swap <1 ETH> for USDC", "pending",
                           user_op_hash="0x" + "11" * 32)
        db.add_transaction(user, BSC, WALLET, "assistant", "on another network", "confirmed",
                           tx_hash="0x" + "cd" * 32, mined_at=now)
        replies, _ = run(telebot.history_cmd, 8001)
        mined = datetime.fromtimestamp(now - 7200, tz=timezone.utc)
        lines = replies[0].split("\n")
        check("/history: this network's, newest first, escaped, hashes shortened, pointing at the web app",
              len(lines) == 5 and lines[2].endswith("UTC: Swap &lt;1 ETH&gt; for USDC (pending)")
              and lines[3] == f"• {mined.day} {mined:%b %H:%M} UTC: Transfer 10 USDC to 0xabc <code>0xabababab…cdef</code>"
              and lines[4] == HISTORY_TAIL, str(lines))

        positions = [_position(), _position(id=8, current_price=3420.0, in_range=False),
                     _position(id=9, min_price=0.0, max_price=None, full_range=True, in_range=False)]
        positions_on = []
        wallet_alerts.read_positions = lambda user_id, chain_id: positions_on.append(
            (db.get_user_network(user_id), chain_id)) or positions
        replies, _ = run(telebot.positions_cmd, 8001)
        held = "Holds 0.000000000000000001 ETH + 0.000001 USDC; fees to collect 0.000000000000000001 ETH + 0.000001 USDC."
        check("/positions reads the network in use", positions_on == [("base", BASE)], str(positions_on))
        check("/positions: one line each, saying whether it earns",
              replies[0].split("\n")[2:] == [
                  f"• ETH/USDC #7: 2,850–3,150 USDC per ETH, earning fees. {held}",
                  f"• ETH/USDC #8: 2,850–3,150 USDC per ETH, out of range (ETH at 3,420 USDC), not earning. {held}",
                  f"• ETH/USDC #9: full range, earning fees. {held}",
              ], str(replies))
        wallet_alerts.read_positions = lambda user_id, chain_id: []
        replies, _ = run(telebot.positions_cmd, 8001)
        check("none: it says so", replies == ["<b>Base</b>\n\nNo positions."], str(replies))
        tap(8001, f"chain:{BSC}")
        wallet_alerts.read_positions = lambda user_id, chain_id: positions
        replies, _ = run(telebot.positions_cmd, 8001)
        check("on BSC there are none to read: it says where the LP tokens are",
              len(replies) == 1 and "PancakeSwap" in replies[0] and "/balance" in replies[0], str(replies))
        tap(8001, f"chain:{BASE}")

        replies, _ = run(telebot.contacts_cmd, 8001)
        check("/contacts with none: says so, and where to add them",
              replies == ["<b>Base</b>\n\nNo contacts yet. The assistant can only pay people saved in the web app.\n"
                          "Add or remove contacts in the web app."], str(replies))
        db.save_contact(user, "Sam", SAM, 1, "0x" + "11" * 65)
        db.save_contact(user, "<i>eve</i>", SAM, 1, "0x" + "11" * 65)
        replies, _ = run(telebot.contacts_cmd, 8001)
        check("with some: each with its address, names escaped",
              replies == [f"<b>Base</b>\n\n• &lt;i&gt;eve&lt;/i&gt;: <code>{SAM}</code>\n• sam: <code>{SAM}</code>\n"
                          "Add or remove contacts in the web app."], str(replies))

        for command in (telebot.balance_cmd, telebot.limit_cmd, telebot.history_cmd, telebot.positions_cmd,
                        telebot.contacts_cmd, telebot.protection_cmd):
            replies, _ = run(command, 8009)
            check(f"{command.__name__} refuses an unlinked chat", replies == [telebot.UNLINKED_MESSAGE], str(replies))
    finally:
        (telebot._token_balances, telebot.load_network_config_by_name, wallet_alerts._get_wallet_status,
         wallet_alerts.read_positions) = saved


GUARDIAN = Web3.to_checksum_address("0x" + "9a" * 20)
FREEZE_URL = f"{WEB_APP}/guard?chain={BASE}&wallet={WALLET}&do=freeze"


def _guard(**protection) -> dict:
    """A state as routes.guard.guard_state answers it: on, a guardian, a 2-day wait, 1% a day, nothing waiting."""
    return {
        "available": True, "guard": "0x" + "6a" * 20,
        "protection": {"on": True, "guardian": GUARDIAN, "wait_secs": 2 * 86_400, "no_wait_bps": 100,
                       "frozen": False, "epoch": 0} | protection,
        "turn_off_at": 0, "entries": [], "events": [], "limits": {}, "freeze_url": FREEZE_URL,
    }


def test_protection_command():
    print("\n[9] /protection shows theft protection, and each change waiting with its cancel link")
    check("no guard on the wallet: it says the wallet predates protection",
          telebot.protection_lines({"available": False, "protection": {"on": False}}) ==
          ["Theft protection: none. This wallet was made before theft protection, so its owner key always acts at once."])
    check("off: it says the owner key acts at once",
          telebot.protection_lines(_guard(on=False)) ==
          ["Theft protection: off. Your owner key acts at once; protection is chosen when a wallet is created."])

    lines = telebot.protection_lines(_guard())
    check("on: the settings, the guardian, nothing waiting, and the freeze link", lines == [
        "🛡 Theft protection: on.",
        "Owner changes wait 2 days, and your owner key alone may withdraw 1% of each token a day.",
        f"Guardian: <code>{GUARDIAN}</code>",
        "Nothing is waiting.",
        f"If someone has your owner key, freeze the wallet: {FREEZE_URL.replace('&', '&amp;')}",
    ], str(lines))

    ready_at = int(datetime(2026, 12, 3, 14, 5, tzinfo=timezone.utc).timestamp())
    cancel = f"{WEB_APP}/guard?chain={BASE}&wallet={WALLET}&entry=0x01"
    state = _guard(guardian=None, no_wait_bps=0, frozen=True)
    state["turn_off_at"] = ready_at
    state["entries"] = [
        {"description": "Withdraw 5 <ETH> to 0xabc", "ready": False, "ready_at": ready_at, "cancel_url": cancel},
        {"description": "Raise the daily limit to $500", "ready": True, "ready_at": ready_at - 86_400, "cancel_url": cancel},
    ]
    lines = telebot.protection_lines(state)
    check("frozen, no guardian, every withdrawal waiting, a turn-off asked for, two changes waiting", lines == [
        "🛡 Theft protection: on.",
        "🧊 The wallet is frozen: nothing leaves on the owner key alone, and every change needs a second key until "
        "you unfreeze it in the web app.",
        "Owner changes wait 2 days, and every withdrawal waits.",
        "Guardian: none. Your passkeys are your second keys.",
        "⚠️ Someone asked to turn protection off; it can be turned off from 3 Dec 14:05 UTC. If this wasn't you, "
        "call it off in the web app (Controls → Theft protection), or recover the wallet.",
        "Waiting:",
        f"• Withdraw 5 &lt;ETH&gt; to 0xabc (can run from 3 Dec 14:05 UTC). Not yours? Cancel it: {cancel.replace('&', '&amp;')}",
        f"• Raise the daily limit to $500 (ready to run). Not yours? Cancel it: {cancel.replace('&', '&amp;')}",
        f"If someone has your owner key, freeze the wallet: {FREEZE_URL.replace('&', '&amp;')}",
    ], str(lines))

    user = make_user(8201, wallet_chains=(BASE,))
    calls = []
    saved = telebot.guard_state, telebot._load_wallet_for_chain, telebot.load_network_config_by_name
    w3 = SimpleNamespace(name="base-w3")
    try:
        telebot.load_network_config_by_name = lambda name: (w3, BASE)
        telebot._load_wallet_for_chain = lambda w3_, user_id, chain_id: ("wallet", user_id, chain_id)
        telebot.guard_state = lambda w3_, user_id, chain_id, wallet: calls.append(
            (w3_, user_id, chain_id, wallet, db.get_user_network(user_id))) or _guard()
        replies, _ = run(telebot.protection_cmd, 8201)
        check("/protection reads the wallet's guard on the network in use, as the web app does",
              calls == [(w3, user, BASE, ("wallet", user, BASE), "base")], str(calls))
        check("and answers under the network's name",
              replies[0].startswith("<b>Base</b>\n\n🛡 Theft protection: on.") and reply_options[0].get("parse_mode")
              == ParseMode.HTML, str(replies))

        def unreadable(*_):
            raise ConnectionError("https://base.example/v2/SECRET down")

        telebot.guard_state = unreadable
        replies, _ = run(telebot.protection_cmd, 8201)
        check("a failed read says so, and nothing of why", replies == [f"<b>Base</b>\n\n{telebot.READ_FAILED}"], str(replies))
    finally:
        telebot.guard_state, telebot._load_wallet_for_chain, telebot.load_network_config_by_name = saved


def test_unknown_command():
    print("\n[10] a command the bot doesn't have is answered -- the old ones included")
    replies, _ = run(telebot.unknown_cmd, 8601, text="/nope")
    check("with where to find the real ones", replies == ["I don't know that command. /help lists the ones I have."],
          str(replies))
    bot = telebot.build_bot("123:test-token", {BASE: "base"})
    handlers = bot.handlers[0]
    commands = {name for h in handlers for name in getattr(h, "commands", ())}
    for old in ("/send 10 USDC to Sam", "/swap 1 ETH for USDC", "/cancel", "/web", "/feedback hi"):
        name = old.split()[0][1:]
        check(f"/{name} has no handler of its own, so the unknown-command answer takes it",
              name not in commands and handlers[-1].callback is telebot.unknown_cmd
              and bool(handlers[-1].filters.check_update(telegram_update(Chat.PRIVATE, text=old))))


if __name__ == "__main__":
    try:
        test_each_account_reads_its_network()
        test_a_lost_network_is_not_replaced()
        test_start_and_help()
        test_chain_command()
        test_taps_are_checked()
        test_private_chats_only()
        test_nothing_chats_or_sends()
        test_replies_fit_telegram()
        test_first_check()
        test_network_check()
        test_unlinking_forgets_the_network()
        test_read_commands()
        test_protection_command()
        test_unknown_command()
    finally:
        os.unlink(_tmp_db.name)

    finish("All Telegram bot checks passed.")
