"""
Owner-key protection end to end, against a real OwnerGuard: the protocol deployed on a throwaway
PLAIN Anvil (no fork -- nothing leaves this machine) and a protected wallet driven through the API
exactly as the web app would drive it.

  1. deploy refusals, and a protected deploy: wait 1 hour, 10% no-wait share, a guardian
  2. the dashboard and GET /guard report it
  3. an owner change has to wait: the guard block, its queue transaction, the queued entry
  4. queued but not ready; then ready, and it runs
  5. run at once with a passkey's approval, and with the guardian's; an approval works once
  6. the no-wait share: 10% leaves at once, more has to wait
  7. a passkey's cancel and the guardian's freeze, sent and paid for by another wallet (Mitfah sends
     neither); a frozen wallet; unfreezing
  8. the keeper's watcher: every event recorded once, the owner told with the links
  9. recovery by the guardian and a passkey, with the new owner's consent: the account follows the
     wallet to the new owner; without that consent, or to an address with an account, it is refused
 10. the owner alone turns protection off, 30 days after asking
Every digest the API hands a second key is checked against the guard's own view of it.

Starts its own Anvil on ANVIL_PORT (not a fork port), deploys with Anvil's own first account (fine on
a chain with no history), and uses a scratch database: the real wallet.db is never touched.

Run: make guard-anvil-test   (or: python app/tests/test_guard_anvil.py)
"""
import os
import subprocess
import sys
import tempfile
import time

from checks import check, finish, sign_in   # first: it puts app/ on sys.path for the imports below

sys.stdout.reconfigure(line_buffering=True)   # progress shows as it goes, even into a file

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(REPO)   # the app reads ./out and ./broadcast relative to the repo root
ANVIL_PORT = int(os.getenv("GUARD_ANVIL_PORT", "8555"))
RPC = f"http://127.0.0.1:{ANVIL_PORT}"
CHAIN_ID = 31337
# Anvil's first account: on a fresh plain Anvil it holds 10,000 ETH and nothing else. Never on a fork.
ANVIL_ACCOUNT = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"
ANVIL_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"

_scratch = tempfile.mkdtemp(prefix="guard-anvil-")
DB_PATH = os.path.join(_scratch, "wallet.db")
os.environ["APP_DB_PATH"] = DB_PATH
os.environ.setdefault("JWT_SECRET", "test-secret-not-for-production-0123456789abcdef")
os.environ["COOKIE_SECURE"] = "0"


def start_anvil() -> subprocess.Popen:
    """A fresh plain Anvil with the P-256 precompile (osaka), answering on ANVIL_PORT."""
    node = subprocess.Popen(
        ["anvil", "--hardfork", "osaka", "--port", str(ANVIL_PORT), "--silent"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    from web3 import Web3
    probe = Web3(Web3.HTTPProvider(RPC))
    for _ in range(100):
        try:
            if probe.eth.chain_id == CHAIN_ID:
                return node
        except Exception:  # noqa: BLE001 -- not up yet
            time.sleep(0.1)
    node.kill()
    raise SystemExit(f"Anvil didn't start on {RPC} (is the port taken? set GUARD_ANVIL_PORT).")


def deploy_protocol():
    """The whole protocol, OwnerGuard included, as `make deploy ARGS=anvil` deploys it."""
    # --slow: one transaction at a time, each waited for. Sent all at once, a deploy on a bare Anvil
    # once sat waiting on receipts for ten minutes.
    try:
        result = subprocess.run(
            ["forge", "script", "script/DeploySHProtocol.s.sol", "--rpc-url", RPC, "--sender", ANVIL_ACCOUNT,
             "--private-key", ANVIL_KEY, "--broadcast", "--slow"],
            capture_output=True, text=True, timeout=600,
        )
    except subprocess.TimeoutExpired:
        raise SystemExit("The protocol's deploy on the scratch Anvil took over ten minutes; giving up.")
    if result.returncode != 0:
        print(result.stdout[-3000:], result.stderr[-3000:])
        raise SystemExit("The protocol didn't deploy on the scratch Anvil.")


def seed_database():
    """`make db` into the scratch database, pointed at this Anvil."""
    result = subprocess.run(
        [sys.executable, "-m", "db"], cwd=REPO, capture_output=True, text=True,
        env={**os.environ, "PYTHONPATH": "app", "APP_DB_PATH": DB_PATH},
    )
    if result.returncode != 0:
        print(result.stdout[-2000:], result.stderr[-2000:])
        raise SystemExit("make db failed on the scratch database.")


node = start_anvil()
try:
    print(f"Anvil on {RPC}; deploying the protocol ...")
    deploy_protocol()
    seed_database()
except BaseException:
    node.kill()
    raise

import db                                         # noqa: E402

db.DB_PATH = DB_PATH
db.get_db().execute("UPDATE rpcs SET rpc_url = ? WHERE name = 'anvil'", (RPC,))
db.get_db().commit()

from eth_account import Account                   # noqa: E402
from eth_account.messages import encode_defunct   # noqa: E402
from fastapi.testclient import TestClient         # noqa: E402
from web3 import Web3                             # noqa: E402
from webauthn.helpers import base64url_to_bytes   # noqa: E402

import api                                        # noqa: E402
import guard_watch                                # noqa: E402
import owner_guard as og                          # noqa: E402
import passkey                                    # noqa: E402
from passkey import SoftPasskey                   # noqa: E402

w3 = Web3(Web3.HTTPProvider(RPC))
WALLET_ABI = db.get_json("./out/SessionHandler.sol/SessionHandler.json")["abi"]
HOUR = 3_600
DAY = 86_400


def fund(address: str, eth: int = 100):
    w3.provider.make_request("anvil_setBalance", [address, hex(eth * 10**18)])


def travel(seconds: int):
    """Moves the chain's clock forward and mines a block at the new time."""
    w3.provider.make_request("evm_increaseTime", [seconds])
    w3.provider.make_request("evm_mine", [])


def make_client() -> TestClient:
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _noop(_app):
        yield

    api.app.router.lifespan_context = _noop
    api.limiter.enabled = False
    api.limiter.reset()
    return TestClient(api.app)


def send(acct, tx: dict) -> str:
    """Signs a prepared transaction with `acct`, broadcasts it and waits for it to mine."""
    payload = {
        "to": Web3.to_checksum_address(tx["to"]), "data": tx["data"], "value": int(tx.get("value", "0x0"), 16),
        "nonce": w3.eth.get_transaction_count(acct.address), "chainId": int(tx["chainId"], 16), "gas": int(tx["gas"], 16),
    }
    if "maxFeePerGas" in tx:
        payload["maxFeePerGas"] = int(tx["maxFeePerGas"], 16)
        payload["maxPriorityFeePerGas"] = int(tx["maxPriorityFeePerGas"], 16)
    else:
        payload["gasPrice"] = int(tx["gasPrice"], 16)
    tx_hash = w3.eth.send_raw_transaction(acct.sign_transaction(payload).raw_transaction).hex()
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=30)
    assert receipt["status"] == 1, f"{tx_hash} reverted"
    return tx_hash if tx_hash.startswith("0x") else "0x" + tx_hash


def register_passkey(c: TestClient, headers: dict, name: str = "Guard phone") -> SoftPasskey:
    key = SoftPasskey(rp_id=passkey.rp_id(), origin=passkey.allowed_origins()[0])
    r = c.post("/api/passkeys/register/options", headers=headers)
    assert r.status_code == 200, r.text
    challenge = base64url_to_bytes(r.json()["options"]["challenge"])
    r = c.post("/api/passkeys/register", headers=headers,
               json={"credential": key.registration_response(challenge), "device_name": name})
    assert r.status_code == 200, r.text
    return key


class Run:
    """One protected wallet's journey: the owner, the guardian, the passkey, and the API client."""

    def __init__(self):
        self.c = make_client()
        self.owner = Account.create()
        self.guardian = Account.create()
        fund(self.owner.address)
        fund(self.guardian.address)
        _, self.headers, _ = sign_in(self.c, self.owner, CHAIN_ID)
        self.user_id = self.c.get("/api/me", headers=self.headers).json()["user_id"]
        self.key = register_passkey(self.c, self.headers)
        self.wallet = None
        self.guard = None

    def post(self, path: str, body: dict):
        return self.c.post(path, headers=self.headers, json={"chain_id": CHAIN_ID, **body})

    def guard_state(self) -> dict:
        r = self.c.get(f"/api/wallet/{CHAIN_ID}/guard", headers=self.headers)
        assert r.status_code == 200, r.text
        return r.json()

    def owner_tx(self, path: str, body: dict) -> dict:
        """An owner action's prepare, as the web app calls it: a `tx` or a `guard` block."""
        r = self.post(path, body)
        assert r.status_code == 200, f"{path}: {r.status_code} {r.text[:300]}"
        return r.json()

    def run_owner(self, tx: dict) -> str:
        tx_hash = send(self.owner, tx)
        r = self.post("/api/wallet/tx/confirm", {"tx_hash": tx_hash})
        assert r.status_code == 200, r.text
        return tx_hash

    def confirm_guard(self, tx_hash: str) -> dict:
        r = self.post("/api/wallet/guard/confirm", {"tx_hash": tx_hash})
        assert r.status_code == 200, f"guard confirm: {r.status_code} {r.text[:300]}"
        return r.json()

    def options(self, purpose: str, **fields) -> dict:
        r = self.post("/api/wallet/guard/sign/options", {"purpose": purpose, **fields})
        assert r.status_code == 200, f"sign/options {purpose}: {r.status_code} {r.text[:300]}"
        return r.json()

    def by_passkey(self, options: dict) -> dict:
        return {"credential": self.key.assertion(base64url_to_bytes(options["passkey"]["challenge"]))}

    def by_guardian(self, options: dict) -> dict:
        signed = Account.sign_typed_data(self.guardian.key, full_message=options["typed_data"])
        return {"signature": "0x" + signed.signature.hex().removeprefix("0x")}

    def approved(self, block: dict, who: str) -> tuple[dict, dict]:
        """(the attach answer, the options) for running a held-back call now with `who`'s approval."""
        options = self.options("approve", target=block["target"], data=block["data"])
        signed = self.by_passkey(options) if who == "passkey" else self.by_guardian(options)
        r = self.post("/api/wallet/guard/approval/attach", {
            "purpose": "approve", "target": block["target"], "data": block["data"], "deadline": options["deadline"], **signed,
        })
        return r, options


# ── 1-2. Deploy ─────────────────────────────────────────────────────────────────


def test_deploy(run: Run):
    print("\n[1] Deploy: the refusals, then a protected wallet")
    base = {"deployer": run.owner.address, "daily_limit_usd": 0, "watched_tokens": [], "count_native": False,
            "prefund_eth": "1"}
    r = run.post("/api/deploy", {**base, "protection": {"wait_secs": HOUR, "no_wait_bps": 1000}})
    check("protection with no second key is refused", r.status_code == 400 and "second key" in r.text, r.text[:200])
    r = run.post("/api/deploy", {**base, "key_id": run.key.key_id,
                                 "protection": {"wait_secs": HOUR, "guardian": run.owner.address}})
    check("the owner address as its own guardian is refused", r.status_code == 400 and "guardian" in r.text, r.text[:200])
    r = run.post("/api/deploy", {**base, "key_id": run.key.key_id, "protection": {"wait_secs": 60}})
    check("a wait under an hour is refused", r.status_code == 422)

    r = run.post("/api/deploy", {**base, "key_id": run.key.key_id, "protection": {
        "wait_secs": HOUR, "no_wait_bps": 1000, "guardian": run.guardian.address}})
    check("a protected deploy is built", r.status_code == 200, r.text[:300])
    body = r.json()
    check("the answer echoes the protection", body["protection"] == {
        "on": True, "wait_secs": HOUR, "no_wait_bps": 1000, "guardian": run.guardian.address})
    tx_hash = send(run.owner, body["tx"])
    r = run.post("/api/deploy/confirm", {"deployer": run.owner.address, "tx_hash": tx_hash,
                                          "predicted_address": body["predicted_address"]})
    check("deployed", r.status_code == 200, r.text[:200])
    run.wallet = w3.eth.contract(address=r.json()["wallet_address"], abi=WALLET_ABI)
    run.guard = og.guard_contract(w3, run.wallet.functions.OWNER_GUARD().call())

    print("\n[2] The dashboard and GET /guard report it")
    state = run.guard_state()
    check("GET /guard: on, with the deploy's settings", state["available"] and state["protection"] == {
        "on": True, "guardian": run.guardian.address, "wait_secs": HOUR, "no_wait_bps": 1000, "frozen": False, "epoch": 0})
    dashboard = run.c.get(f"/api/wallet/{CHAIN_ID}", headers=run.headers).json()
    check("the dashboard's brief", dashboard["protection"]["on"] and dashboard["protection"]["wait_secs"] == HOUR)
    check("the guard really is on", run.guard.functions.isOn(run.wallet.address).call())


# ── 3-5. Waiting, and approving ─────────────────────────────────────────────────


def test_wait(run: Run):
    print("\n[3] An owner change has to wait")
    answer = run.owner_tx("/api/wallet/daily-limit/prepare", {"daily_limit_usd": 500})
    block = answer.get("guard") or {}
    check("no transaction, a guard block instead", answer["tx"] is None and block.get("reason") == "must_wait", str(answer)[:300])
    data = bytes.fromhex(block["data"][2:])
    check("its entry id is the guard's own",
          block["entry_id"] == "0x" + run.guard.functions.entryId(run.wallet.address, run.wallet.address, data).call().hex())
    check("in words, with the wait", "waits 1 hour" in block["message"], block["message"])
    check("and the queue transaction, ready-made", block["queue_tx"] is not None
          and Web3.to_checksum_address(block["queue_tx"]["to"]) == run.guard.address)
    queued = send(run.owner, block["queue_tx"])
    confirmed = run.confirm_guard(queued)
    entries = confirmed["state"]["entries"]
    check("the confirm lists it as waiting", [e["id"] for e in entries] == [block["entry_id"]], str(entries)[:300])
    check("described as what it does", entries and entries[0]["description"] == "Set the spending limit to $500",
          entries[0]["description"] if entries else "")
    check("run on the wallet", entries and entries[0]["runs_on"] == "wallet", str(entries)[:300])
    check("with a link to cancel it", entries and f"entry={block['entry_id']}" in entries[0]["cancel_url"])
    history = run.c.get("/api/transactions", headers=run.headers).json()
    check("History: 'Queue: ...', by you", any(t.get("action") == "Queue: Set the spending limit to $500"
                                                 and t.get("source") == "owner" for t in history.get("transactions", [])),
          str(history)[:300])

    # A guard setting waits like any owner change: queued now, run from its waiting entry below.
    setting = run.owner_tx("/api/wallet/guard/prepare", {"action": "set_no_wait", "no_wait_bps": 2_000})
    check("a guard setting is held back too", setting["tx"] is None and setting["guard"]["reason"] == "must_wait"
          and Web3.to_checksum_address(setting["guard"]["target"]) == run.guard.address, str(setting)[:300])
    run.confirm_guard(send(run.owner, setting["guard"]["queue_tx"]))

    print("\n[4] Queued but not ready; then ready, and it runs")
    answer = run.owner_tx("/api/wallet/daily-limit/prepare", {"daily_limit_usd": 500})
    check("still held back: queued, with when it can run",
          answer["tx"] is None and answer["guard"]["reason"] == "waiting" and answer["guard"]["ready_at"] and answer["guard"]["queue_tx"] is None)
    travel(HOUR + 5)
    answer = run.owner_tx("/api/wallet/daily-limit/prepare", {"daily_limit_usd": 500})
    check("after the wait: a plain transaction", answer.get("tx") is not None and "guard" not in answer, str(answer)[:200])
    run.run_owner(answer["tx"])
    check("it ran", _daily_limit(run) == 500 * 10**18)
    entries = run.guard_state()["entries"]
    check("and is no longer listed; the setting is, and ready",
          [e["id"] for e in entries] == [setting["guard"]["entry_id"]] and entries[0]["ready"], str(entries)[:300])
    check("the setting runs on the guard", entries[0]["runs_on"] == "guard", str(entries)[:300])
    ran = run.owner_tx("/api/wallet/guard/prepare", {"action": "run", "target": entries[0]["target"], "data": entries[0]["data"]})
    check("the waiting list's Run: the owner's call, from its own calldata", ran.get("tx") is not None, str(ran)[:300])
    state = run.confirm_guard(send(run.owner, ran["tx"]))["state"]
    check("it ran: the no-wait share is now 20%", state["protection"]["no_wait_bps"] == 2_000 and state["entries"] == [])
    ran = run.owner_tx("/api/wallet/guard/prepare", {"action": "run", "target": entries[0]["target"], "data": entries[0]["data"]})
    check("and runs once: run again, it has to wait", ran["tx"] is None and ran["guard"]["reason"] == "must_wait")
    # Back to 10%, approved, for the no-wait checks below.
    r, _ = run.approved(ran["guard"] | {"data": run.guard.encode_abi("setNoWaitBps", [run.wallet.address, 1_000])}, "passkey")
    run.confirm_guard(send(run.owner, r.json()["tx"]))


def _daily_limit(run: Run) -> int:
    from contracts import read_spending_config
    return read_spending_config(run.wallet)["dailyLimitUsd"]


def test_approve(run: Run):
    print("\n[5] Run at once with a second key's approval")
    answer = run.owner_tx("/api/wallet/window-duration/prepare", {"window_secs": 7_200})
    check("held back", answer["tx"] is None and answer["guard"]["reason"] == "must_wait")
    r, options = run.approved(answer["guard"], "passkey")
    data = bytes.fromhex(answer["guard"]["data"][2:])
    check("the digest a passkey signs is the guard's own",
          options["digest"] == "0x" + run.guard.functions.approvalDigest(
              run.wallet.address, run.wallet.address, data, options["deadline"]).call().hex())
    check("a passkey's approval is attached", r.status_code == 200 and r.json()["approved_by"] == "passkey", r.text[:300])
    run.run_owner(r.json()["tx"])
    from contracts import read_spending_config
    check("and it ran at once", read_spending_config(run.wallet)["windowDuration"] == 7_200)
    history = run.c.get("/api/transactions", headers=run.headers).json()
    check("History says who approved it", any(t.get("action") == "Set the spending period to 2 hours (approved by your passkey)"
                                               for t in history.get("transactions", [])), str(history)[:300])

    answer = run.owner_tx("/api/wallet/max-op-gas-cost/prepare", {"max_cost_eth": "0.2"})
    r, options = run.approved(answer["guard"], "guardian")
    check("the guardian's approval is attached", r.status_code == 200 and r.json()["approved_by"] == "guardian", r.text[:300])
    first = r.json()["tx"]
    run.run_owner(first)
    check("and it ran", run.wallet.functions.maxOpGasCost().call() == Web3.to_wei("0.2", "ether"))
    r = run.post("/api/wallet/guard/approval/attach", {
        "purpose": "approve", "target": answer["guard"]["target"], "data": answer["guard"]["data"],
        "deadline": options["deadline"], **run.by_guardian(options)})
    check("the same approval twice is refused before it is signed", r.status_code == 400 and "used" in r.text, r.text[:200])
    stranger = Account.create()
    answer = run.owner_tx("/api/wallet/max-op-gas-cost/prepare", {"max_cost_eth": "0.3"})
    options = run.options("approve", target=answer["guard"]["target"], data=answer["guard"]["data"])
    signed = Account.sign_typed_data(stranger.key, full_message=options["typed_data"])
    r = run.post("/api/wallet/guard/approval/attach", {
        "purpose": "approve", "target": answer["guard"]["target"], "data": answer["guard"]["data"],
        "deadline": options["deadline"], "signature": "0x" + signed.signature.hex().removeprefix("0x")})
    check("anyone else's signature is refused", r.status_code == 400 and "didn't accept" in r.text, r.text[:200])

    # Queued, then run at once with an approval: the guard uses the queued copy up with it, so it can't
    # run a second time, and Mitfah's list drops it as soon as the approved call is confirmed.
    answer = run.owner_tx("/api/wallet/window-duration/prepare", {"window_secs": 10_800})
    run.confirm_guard(send(run.owner, answer["guard"]["queue_tx"]))
    check("queued, it waits", [e["id"] for e in run.guard_state()["entries"]] == [answer["guard"]["entry_id"]])
    held = run.owner_tx("/api/wallet/window-duration/prepare", {"window_secs": 10_800})
    check("asked again: queued, not ready yet", held["tx"] is None and held["guard"]["reason"] == "waiting", str(held)[:200])
    r, _ = run.approved(held["guard"], "passkey")
    run.run_owner(r.json()["tx"])
    check("run at once instead: it ran", read_spending_config(run.wallet)["windowDuration"] == 10_800)
    entries = run.guard_state()["entries"]
    check("and it is no longer offered as waiting", entries == [], str(entries)[:300])
    on_chain = run.guard.functions.entryOf(answer["guard"]["entry_id"]).call()
    check("nor queued on chain: the approval used the copy up, so it can't run twice",
          int(on_chain[0], 16) == 0, str(on_chain))


# ── 6. The no-wait share ────────────────────────────────────────────────────────


def test_no_wait(run: Run):
    print("\n[6] The no-wait share")
    balance = w3.eth.get_balance(run.wallet.address)
    small = Web3.from_wei(balance * 5 // 100, "ether")
    answer = run.owner_tx("/api/wallet/withdraw/prepare", {"token": "eth", "amount": str(small), "to": run.owner.address})
    check("5% leaves at once: a plain transaction", answer.get("tx") is not None, str(answer)[:200])
    run.run_owner(answer["tx"])
    check("it left", w3.eth.get_balance(run.wallet.address) < balance)
    more = Web3.from_wei(balance * 6 // 100, "ether")
    answer = run.owner_tx("/api/wallet/withdraw/prepare", {"token": "eth", "amount": str(more), "to": run.owner.address})
    remaining = int(answer.get("guard", {}).get("no_wait_remaining_base_units", "0"))
    check("6% more has to wait", answer["tx"] is None and answer["guard"]["reason"] == "must_wait", str(answer)[:200])
    check("and the answer says how much can still leave at once",
          abs(remaining - (balance * 10 // 100 - balance * 5 // 100)) <= 10**9, str(remaining))


# ── 7. Cancel, freeze, unfreeze ─────────────────────────────────────────────────


def test_cancel_freeze(run: Run):
    print("\n[7] A passkey's cancel and the guardian's freeze, sent and paid for by another wallet")
    answer = run.owner_tx("/api/wallet/session-gas-budget/prepare", {"budget_eth": "0.5"})
    queued = send(run.owner, answer["guard"]["queue_tx"])
    run.confirm_guard(queued)
    entry = answer["guard"]["entry_id"]
    check("queued", [e["id"] for e in run.guard_state()["entries"]] == [entry])

    # The thief emptied the owner address: another wallet -- the user's own, or a friend's -- sends
    # the second key's cancel and pays for it. Mitfah sends nothing.
    friend = Account.create()
    fund(friend.address, 1)
    r = run.post("/api/wallet/guard/send", {"purpose": "cancel", "entry_id": entry, "deadline": 1})
    check("Mitfah has no route that sends a second key's transaction", r.status_code == 404, f"{r.status_code} {r.text[:200]}")
    options = run.options("cancel", entry_id=entry)
    check("the cancel digest is the guard's own",
          options["digest"] == "0x" + run.guard.functions.cancelDigest(entry, options["deadline"]).call().hex())
    r = run.post("/api/wallet/guard/signed/prepare", {"purpose": "cancel", "entry_id": entry, "deadline": options["deadline"],
                                                      "sender": friend.address, **run.by_passkey(options)})
    check("a passkey's cancel is built for any wallet to send", r.status_code == 200 and r.json()["from"] == friend.address,
          r.text[:300])
    tx_hash = send(friend, r.json()["tx"])
    run.confirm_guard(tx_hash)
    check("the change is gone, on chain and from the list",
          int(run.guard.functions.entryOf(entry).call()[0], 16) == 0 and run.guard_state()["entries"] == [])
    history = run.c.get("/api/transactions", headers=run.headers).json().get("transactions", [])
    check("History lists it under theft protection", any(
        t.get("source") == "guard" and t.get("tx_hash") == tx_hash and t.get("action", "").startswith("Cancel the waiting change")
        for t in history), str([(t.get("source"), t.get("action"), t.get("tx_hash")) for t in history][:4]) + f" sent={tx_hash}")

    options = run.options("freeze")
    check("the freeze digest is the guard's own",
          options["digest"] == "0x" + run.guard.functions.freezeDigest(run.wallet.address, options["deadline"]).call().hex())
    r = run.post("/api/wallet/guard/signed/prepare", {"purpose": "freeze", "deadline": options["deadline"],
                                                      "sender": friend.address, **run.by_guardian(options)})
    check("the guardian's signed freeze is built for any wallet to send", r.status_code == 200, r.text[:300])
    state = run.confirm_guard(send(friend, r.json()["tx"]))["state"]
    check("frozen", state["protection"]["frozen"] is True)
    options = run.options("freeze")
    r = run.post("/api/wallet/guard/signed/prepare", {"purpose": "freeze", "deadline": options["deadline"],
                                                      "sender": friend.address, **run.by_guardian(options)})
    check("a frozen wallet isn't frozen again", r.status_code == 400 and "already frozen" in r.text, r.text[:200])
    answer = run.owner_tx("/api/wallet/daily-limit/prepare", {"daily_limit_usd": 700})
    check("frozen: nothing queues, only an approval runs a change",
          answer["tx"] is None and answer["guard"]["reason"] == "frozen" and answer["guard"]["queue_tx"] is None)
    answer = run.owner_tx("/api/wallet/withdraw/prepare", {"token": "eth", "amount": "0.0001", "to": run.owner.address})
    check("and nothing leaves on the owner key alone", answer["tx"] is None and answer["guard"]["reason"] == "frozen")
    r = run.post("/api/wallet/guard/prepare", {"action": "queue", "target": answer["guard"]["target"], "data": answer["guard"]["data"]})
    check("queueing is refused in words", r.status_code == 400 and "frozen" in r.text, r.text[:200])

    answer = run.owner_tx("/api/wallet/guard/prepare", {"action": "unfreeze"})
    check("unfreezing needs a second key", answer["tx"] is None and answer["guard"]["reason"] == "needs_approval",
          str(answer)[:300])
    r, _ = run.approved(answer["guard"], "passkey")
    check("approved by the passkey", r.status_code == 200, r.text[:300])
    tx_hash = send(run.owner, r.json()["tx"])
    state = run.confirm_guard(tx_hash)["state"]
    check("unfrozen", state["protection"]["frozen"] is False and state["protection"]["epoch"] == 2)


# ── 8. The keeper's watcher ─────────────────────────────────────────────────────


def test_watcher(run: Run):
    print("\n[8] The keeper's watcher")
    answer = run.owner_tx("/api/wallet/daily-limit/prepare", {"daily_limit_usd": 900})
    send(run.owner, answer["guard"]["queue_tx"])   # not confirmed through the API: only the watcher sees it
    recorded = 0
    for _ in range(20):
        found = guard_watch.scan(w3, CHAIN_ID)
        recorded += found
        if not found and db.get_guard_watch(CHAIN_ID)["next_block"] > w3.eth.block_number:
            break
    check("the watcher records what the API didn't", any(
        e["id"] == answer["guard"]["entry_id"] for e in db.get_waiting_guard_entries(CHAIN_ID, run.wallet.address)))
    told: list[str] = []
    guard_watch.notify(w3, CHAIN_ID, lambda user_id, chain_id, text: told.append(text) if user_id == run.user_id else None)
    check("the owner is told of the queued change, with the cancel link", any(
        "is waiting on your wallet: Set the spending limit to $900" in t and f"entry={answer['guard']['entry_id']}" in t
        for t in told), "\n".join(told)[:600])
    check("...and of the no-wait withdrawal, the cancel and the freeze",
          any("left your wallet with no wait" in t for t in told) and any(t.startswith("Theft protection: Cancelled by your passkey") for t in told)
          and any("frozen, by your guardian" in t for t in told))
    check("told once: a second look tells nothing", guard_watch.notify(w3, CHAIN_ID, lambda *a: told.append("again")) == 0)
    check("read again: nothing new", guard_watch.scan(w3, CHAIN_ID) == 0)
    guard_history = [t for t in run.c.get("/api/transactions", headers=run.headers).json().get("transactions", [])
                     if t.get("source") == "guard"]
    check("History lists the queue the app didn't make", any(t["action"] == "Queue: Set the spending limit to $900"
                                                            for t in guard_history), str(guard_history)[:300])


# ── 9. Recovery ─────────────────────────────────────────────────────────────────


def _consent_by(acct, message: str) -> str:
    return "0x" + Account.sign_message(encode_defunct(text=message), acct.key).signature.hex().removeprefix("0x")


def test_recovery(run: Run) -> Account:
    print("\n[9] Recovery by the guardian and a passkey, with the new owner's consent")
    new_owner = Account.create()
    fund(new_owner.address)

    # An address that already signs in to another account: the account couldn't move there, so the
    # recovery isn't even offered.
    taken = Account.create()
    db.create_user(owner_addr=taken.address)
    r = run.post("/api/wallet/guard/sign/options", {"purpose": "recover", "new_owner": taken.address})
    check("a new owner with a Mitfah account of its own is refused", r.status_code == 400 and "another Mitfah account" in r.text,
          r.text[:300])

    options = run.options("recover", new_owner=new_owner.address)
    check("the recovery digest is the guard's own", options["digest"] == "0x" + run.guard.functions.recoverDigest(
        run.wallet.address, new_owner.address, options["deadline"]).call().hex())
    consent = options["consent"] or {}
    message = consent.get("message", "")
    check("the new owner is asked to take over this account, with this wallet",
          new_owner.address in message and run.wallet.address in message and f"account {run.user_id}" in message, message[:300])
    body = {"purpose": "recover", "new_owner": new_owner.address, "deadline": options["deadline"]}

    def prepare(**fields):
        return run.post("/api/wallet/guard/recover/prepare", {**body, **run.by_passkey(options), **fields})

    r = prepare()
    check("without the new owner's consent: refused", r.status_code == 422, r.text[:200])
    r = prepare(consent_signature=_consent_by(run.guardian, message), consent_issued_at=consent["issued_at"])
    check("a consent signed by another key: refused", r.status_code == 400 and "new owner's signature" in r.text, r.text[:200])
    stale_at = consent["issued_at"] - og.SIGNATURE_TTL_SECS - 60
    stale = message.replace(f"Issued at: {consent['issued_at']}", f"Issued at: {stale_at}")
    r = prepare(consent_signature=_consent_by(new_owner, stale), consent_issued_at=stale_at)
    check("a consent too old: refused", r.status_code == 400 and "too old" in r.text, r.text[:200])
    check("no refusal kept a claim",
          not db.has_recovery_claim(CHAIN_ID, run.wallet.address, run.user_id, new_owner.address, None))

    r = prepare(consent_signature=_consent_by(new_owner, message), consent_issued_at=consent["issued_at"])
    check("the guardian's transaction, with the passkey's half", r.status_code == 200 and r.json()["from"] == run.guardian.address,
          r.text[:300])
    check("the new owner's consent is kept as a claim on this account",
          db.has_recovery_claim(CHAIN_ID, run.wallet.address, run.user_id, new_owner.address, options["deadline"]))
    tx_hash = send(run.guardian, r.json()["tx"])
    confirmed = run.confirm_guard(tx_hash)
    check("recovered, and the confirm says to whom", confirmed["recovered"] == new_owner.address)
    check("the wallet is the new owner's", run.wallet.functions.owner().call() == new_owner.address)
    check("the account now signs in as the new owner", db.get_user_by_id(run.user_id)["owner_addr"] == new_owner.address)
    check("its sessions were signed out", run.c.post("/api/auth/refresh").status_code == 401)
    _, headers, _ = sign_in(run.c, new_owner, CHAIN_ID)
    me = run.c.get("/api/me", headers=headers).json()
    check("signing in as the new owner opens the same account, wallet and all",
          me["user_id"] == run.user_id and CHAIN_ID in me["wallet_chains"])
    _, old_headers, _ = sign_in(run.c, run.owner, CHAIN_ID)
    old = run.c.get("/api/me", headers=old_headers).json()
    check("the old owner address opens an empty new account", old["user_id"] != run.user_id and old["wallet_chains"] == [])
    run.headers = headers
    run.owner = new_owner
    return new_owner


# ── 10. Turning protection off ──────────────────────────────────────────────────


def test_turn_off(run: Run):
    print("\n[10] The owner alone turns protection off, 30 days after asking")
    answer = run.owner_tx("/api/wallet/guard/prepare", {"action": "turn_off"})
    check("not without a request or a second key", answer["tx"] is None and answer["guard"]["reason"] == "no_turn_off_request")
    answer = run.owner_tx("/api/wallet/guard/prepare", {"action": "request_turn_off"})
    check("asking is the owner's alone", answer.get("tx") is not None, str(answer)[:200])
    state = run.confirm_guard(send(run.owner, answer["tx"]))["state"]
    check("and the request has its time", state["turn_off_at"] > 0)
    answer = run.owner_tx("/api/wallet/guard/prepare", {"action": "turn_off"})
    check("not ready yet", answer["tx"] is None and answer["guard"]["reason"] == "turn_off_not_ready")
    travel(30 * DAY + 60)
    answer = run.owner_tx("/api/wallet/guard/prepare", {"action": "turn_off"})
    check("after 30 days: a plain transaction", answer.get("tx") is not None, str(answer)[:300])
    state = run.confirm_guard(send(run.owner, answer["tx"]))["state"]
    check("protection is off", state["protection"]["on"] is False)
    answer = run.owner_tx("/api/wallet/daily-limit/prepare", {"daily_limit_usd": 800})
    check("and owner changes run at once again", answer.get("tx") is not None and "guard" not in answer)


if __name__ == "__main__":
    try:
        run = Run()
        test_deploy(run)
        test_wait(run)
        test_approve(run)
        test_no_wait(run)
        test_cancel_freeze(run)
        test_watcher(run)
        test_recovery(run)
        test_turn_off(run)
    finally:
        node.kill()
    finish("All owner-key protection checks passed against a real guard.")
