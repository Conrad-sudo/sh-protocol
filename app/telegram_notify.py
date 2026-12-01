"""
Alerts to a user's linked Telegram chat, from the processes that aren't the bot: the keeper's
(theft protection, a recurring payment refused or paid, an agent spending outside Mitfah, the daily
wallet check) and the API's (each trade a trading agent makes through Mitfah, tell_user).

The Telegram bot is a process of its own (`make bot`), so the others don't go through it: they post
through the Bot API over HTTPS with the bot's own token (telegram_bots.bot_token) -- no
python-telegram-bot here and no polling, just sendMessage. An alert still goes out while the bot is
stopped. Messages are written as the bot writes its own replies (telegram_format.headed): the
network's name, then the text.

Everything here is best effort: what the alert is about has already happened, and a Telegram outage
must neither hold it up nor make it look failed. A failure is logged by its type only -- the
method's URL carries the token.
"""
import logging
import threading

import requests

from constants import get_chain_display_name
from db import get_user_by_id
from telegram_bots import bot_token
from telegram_format import code_escaped, headed

# How long one Bot API call may take before it is given up.
TIMEOUT_SECS = 10

log = logging.getLogger(__name__)


def _post(method: str, payload: dict) -> bool:
    """
    Calls one Bot API method. True if Telegram accepted it; False, logged, otherwise -- including
    when this server has no bot (no MITFAH_API), where there is nobody to tell.
    """
    token = bot_token()
    if token is None:
        return False
    try:
        response = requests.post(f"https://api.telegram.org/bot{token}/{method}", json=payload, timeout=TIMEOUT_SECS)
        if response.ok and response.json().get("ok") is True:
            return True
        log.warning("Telegram refused %s (HTTP %s)", method, response.status_code)
    except Exception as exc:  # noqa: BLE001 -- best effort; the text may hold the token-bearing URL
        log.warning("Telegram %s failed (%s)", method, type(exc).__name__)
    return False


def send(chat_id: int, chain_id: int, text: str) -> bool:
    """Posts `text` to the chat as the bot's own replies look: the network's name, then the text."""
    sent = True
    for piece in headed(get_chain_display_name(chain_id), [code_escaped(text)]):
        sent = _post("sendMessage", {
            "chat_id": chat_id, "text": piece, "parse_mode": "HTML", "link_preview_options": {"is_disabled": True},
        }) and sent
    return sent


def tell_user(user_id: int, chain_id: int, text: str) -> threading.Thread | None:
    """
    Posts `text` to the user's linked Telegram chat, on a thread of its own: how they hear of each trade
    their agent makes through Mitfah (agent_trades.settle). Nothing when they linked no chat.

    @return  The thread doing it, or None when there is nobody to tell.
    """
    user = get_user_by_id(user_id)
    chat_id = user.get("telegram_chat_id") if user else None
    if chat_id is None:
        return None
    thread = threading.Thread(target=send, args=(chat_id, chain_id, text), name="telegram-notify", daemon=True)
    thread.start()
    return thread
