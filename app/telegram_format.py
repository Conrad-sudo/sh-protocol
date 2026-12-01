"""
Messages as Telegram shows them: the bot's replies and every alert, in the small HTML subset
Telegram accepts (sent with parse_mode HTML), headed by the network they are about and split to fit.

What goes in them is escaped by whoever writes the lines, so text that came from a token contract or
a contact's name can never become a link or formatting.
"""
import html
import re

# Telegram takes messages of up to 4096 characters. Replies are cut a little shorter, at a line
# break where there is one, since Telegram counts some characters (most emoji) as two.
MAX_MESSAGE_CHARS = 4000

_TAG = re.compile(r"<[^>]+>")


def split_message(text: str, limit: int = MAX_MESSAGE_CHARS) -> list[str]:
    """
    Cuts plain text into messages Telegram will take: at the last line break in the second half of
    each piece, or at the limit when there is none.

    @param text   The text.
    @param limit  The longest piece.
    @return       The pieces, in order. None for empty text.
    """
    parts = []
    while len(text) > limit:
        cut = text.rfind("\n", limit // 2, limit + 1)
        if cut == -1:
            cut = limit
        parts.append(text[:cut].rstrip())
        text = text[cut:].lstrip("\n")
    if text.strip():
        parts.append(text)
    return parts


def plain_text(fragment: str) -> str:
    """The words of a piece of Telegram HTML made here, without its formatting."""
    return html.unescape(_TAG.sub("", fragment))


def code_escaped(text: str) -> str:
    """
    Text passed on as it was written -- an alert, which can repeat a trade's action -- as Telegram
    HTML: escaped, so a token's symbol in it can't become a link, with `code` kept as code.
    """
    return re.sub(r"`([^`\n]+)`", r"<code>\1</code>", html.escape(text, quote=False))


def headed(chain_name: str, lines: list[str], limit: int = MAX_MESSAGE_CHARS) -> list[str]:
    """
    A reply the bot writes itself, as Telegram messages: its network's name in bold, then `lines`,
    split between lines when long. The bot and the other processes' alerts (telegram_notify) are
    both written this way.

    @param lines  Lines of Telegram HTML, each complete in itself, so a split between two of them
                  never cuts a tag in half.
    """
    return split_message(f"<b>{html.escape(chain_name)}</b>\n\n" + "\n".join(lines), limit)
