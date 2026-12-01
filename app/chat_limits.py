"""
How much one account may ask of the assistant, and how many quote-card taps run at once.

Every message to the assistant is a model call, paid for in credits, that holds a worker thread for
10-60 seconds while the agent calls tools. Nobody types that fast, so the limit only stops a script
-- and caps what one account can spend in a day.

The web route rations with slowapi (routes/chat.py), and an AI app's quotes count toward the same
figures (mcp_tools.QUOTE_LIMITS), each parsed by limits' parse_many, the parser slowapi calls. The
counts are in memory and per process, and the two count separately: they start again on a restart,
and one account's worst case is twice CHAT_RATE_LIMIT. A count both share needs Redis or a database
counter.

The Telegram bot rationed its own turns here too (TurnGate) until 2026-11-30, when it stopped
chatting: it now only answers read commands and sends alerts.
"""
import os

# Per account. A turn takes several seconds and an account runs one at a time, so a person stays
# well under the minute's limit even counting quote-card taps, which count here too: it stops a
# script. The day's caps what one account can spend of the model's credits. In slowapi's syntax:
# "20/minute", "1000 per day", joined by ";".
CHAT_RATE_LIMIT = "20/minute;1000/day"

# How many quote-card taps (Confirm or Cancel) may run at once, each on threads of their own. Apart
# from the turns, so a tap never waits behind other people's model calls -- a quote lasts only
# QUOTE_TTL_SECONDS -- and short: a Confirm returns once its transaction is on the wire, and the wait
# for it runs in landing.py. 16 until 2026-10-20, when the bundler sent one op per transaction; now
# the taps waiting share the next bundle (bundler.Lane).
CONFIRM_MAX_CONCURRENT = int(os.getenv("CONFIRM_MAX_CONCURRENT", "64"))
