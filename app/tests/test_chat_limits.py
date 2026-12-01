"""
Checks that the web chat is rationed by CHAT_RATE_LIMIT (chat_limits): slowapi parses the figure and
applies exactly it to POST /api/chat. slowapi logs and skips a limit it can't parse, so a typo
would leave the route with none at all.

Offline: no RPC, no model call.

Run: make chat-limits-test   (or: python app/tests/test_chat_limits.py)
"""
import os
import tempfile

from checks import check, finish   # first: it puts app/ on sys.path for the imports below

# The web route pulls in the agent and the database layer. A scratch database and placeholder keys,
# set before any app module imports, keep that offline.
_tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp_db.close()
os.environ.setdefault("JWT_SECRET", "test-secret-not-for-production-0123456789abcdef")
# smart_wallet_agent builds its model client at import; nothing here ever calls it.
os.environ.setdefault("DEEPSEEK_API_KEY", "offline-test-placeholder")

from limits import parse_many       # noqa: E402

import chat_limits                  # noqa: E402
from chat_limits import CHAT_RATE_LIMIT  # noqa: E402


def test_web_route_limit():
    print("\n[1] the web route rations by CHAT_RATE_LIMIT")
    import db
    db.DB_PATH = _tmp_db.name
    db.init_db()
    import mcp_tools
    import routes.chat
    import routes.deps

    check("the figure parses: a minute's limit and a day's", [item.get_expiry() for item in parse_many(CHAT_RATE_LIMIT)]
          == [60, 86_400], CHAT_RATE_LIMIT)
    check("routes.chat takes it from chat_limits", routes.chat.CHAT_RATE_LIMIT is chat_limits.CHAT_RATE_LIMIT)
    applied = [limit.limit for limit in routes.deps.limiter._route_limits.get("routes.chat.post_chat", [])]
    check("slowapi applies exactly those limits to POST /api/chat",
          applied == parse_many(CHAT_RATE_LIMIT), str([str(item) for item in applied]))
    check("...and an AI app's quotes count toward the same figures", mcp_tools.QUOTE_LIMITS == applied)


if __name__ == "__main__":
    try:
        test_web_route_limit()
    finally:
        os.unlink(_tmp_db.name)
    finish("ALL CHAT LIMIT CHECKS PASSED")
