"""
Names contract reverts, so a user or the agent sees `PriceOracle_SequencerDown()` rather than
`0x...` 4 bytes of hex.

Shared by the two places a revert surfaces: api.py, whose owner endpoints simulate a transaction
before asking the user to sign it, and the agent, whose tools read the chain and send UserOps.
"""
from eth_abi import decode
from eth_utils import keccak, to_checksum_address

from db import get_json

# Every contract whose errors can reach the app. An owner call fails in SessionHandler itself
# (SessionHandler_NotEnoughBalance) or in the module it forwards to (SpendingLimitModule_TokenNotPriced).
# SHOracle is here because every valuation runs through it and its reverts bubble up unchanged
# through the module's hook -- a stale feed or an L2 sequencer outage arrives as one of its errors,
# whether the owner or a session key triggered the valuation.
_ARTIFACTS = (
    "./out/SessionHandler.sol/SessionHandler.json",
    "./out/SpendingLimitModule.sol/SpendingLimitModule.json",
    "./out/SHOracle.sol/SHOracle.json",
    # The owner's recurring payments: createSchedule/cancelSchedule are simulated before signing,
    # and the keeper's run() reports why a payment can't go through.
    "./out/RecurringPaymentModule.sol/RecurringPaymentModule.json",
    # Trading agents: the owner's add/update/remove are simulated before signing, and an agent's trade
    # is refused by the module's rules in validation or by its own limit in execution.
    "./out/AgentModule.sol/AgentModule.json",
    # The wallet's contact rule and trade floors (2026-11-26), and the app checks it asks: a payment to
    # someone the owner never signed for, a trade too far off the oracle, a call to an app with no check.
    "./out/PayeeGuard.sol/PayeeGuard.json",
    "./out/AppCheckBase.sol/AppCheckBase.json",
    "./out/V3PositionManagerCheck.sol/V3PositionManagerCheck.json",
    # Owner-key protection (2026-11-29): the wallet and its modules ask the guard before an owner
    # change runs, and its refusals bubble up through them unchanged.
    "./out/OwnerGuard.sol/OwnerGuard.json",
)

# Error(string): what a plain `require(cond, "message")` reverts with -- Uniswap's router, for one.
_ERROR_STRING_SELECTOR = bytes.fromhex("08c379a0")

# The EntryPoint's own rejections of a UserOp, which wrap the reason in an "AAxx" code and, for a
# revert inside the account, the account's revert data -- e.g. FailedOpWithRevert(0, "AA23 reverted",
# EnforcedPause()) for a paused wallet. They surface when bundler.py estimates handleOps.
_FAILED_OP_SELECTOR = keccak(text="FailedOp(uint256,string)")[:4]
_FAILED_OP_WITH_REVERT_SELECTOR = keccak(text="FailedOpWithRevert(uint256,string,bytes)")[:4]

# The wallet's guard refusing a call the session key may not make. Explained rather than just named:
# with the owner's contract allowlist on, it is what any unlisted contract looks like, and the
# signature alone doesn't say which contract it was or what the owner can do about it.
_RESTRICTED_TARGET_SELECTOR = keccak(text="SessionHandler_SessionRestrictedTarget(address)")[:4]


# The wallet's daily gas budget for everything the owner didn't sign, used up. Explained too: the
# name alone says neither that it refills nor that only the owner can raise it.
_GAS_BUDGET_SELECTOR = keccak(text="SessionHandler_SessionGasBudgetExceeded(uint256,uint256)")[:4]


# A token going past the limit the owner set on it in its own units. Explained because the name alone
# doesn't say the limit resets, or that the owner can change it.
_TOKEN_CAP_SELECTOR = keccak(text="SpendingLimitModule_TokenCapExceeded(address,uint256,uint256)")[:4]


# An agent's trade refused by AgentModule: explained, because an agent's author reads these, and the
# names alone don't say what to do next.
_AGENT_LIMIT_SELECTOR = keccak(text="AgentModule_AgentLimitExceeded(uint256,uint256)")[:4]
_NOT_A_CONTACT_SELECTOR = keccak(text="PayeeGuard_NotAContact(address)")[:4]
_CALL_NOT_ALLOWED_SELECTOR = keccak(text="PayeeGuard_CallNotAllowed(address,bytes4)")[:4]
_TRADE_FLOOR_SELECTOR = keccak(text="PayeeGuard_TradeBelowFloor(address,address,int256,int256)")[:4]
_POOL_PRICE_SELECTOR = keccak(text="PayeeGuard_PoolPriceOff(address,address,int256,int256)")[:4]
_UNTRUSTED_SPENDER_SELECTOR = keccak(text="PayeeGuard_UntrustedSpender(address,address)")[:4]


def _explain_not_a_contact(payee: str) -> str:
    """Why the wallet refused to pay `payee`, and what the owner can do."""
    return (
        f"the wallet refused to send anything to {payee}: it isn't one of the owner's signed contacts. "
        "The wallet itself checks this, so not even Mitfah can pay someone the owner never signed for. "
        "The owner can add them in Contacts on the web app (or tap 'Sign again' if they are already listed)."
    )


def _explain_call_not_allowed(target: str) -> str:
    """Why the wallet refused to let a passkey or an agent call `target`."""
    return (
        f"the wallet won't let a passkey or a trading agent call {target}: it only lets them use the apps "
        "Mitfah has checked (its exchange, wrapped ETH, reviews). The owner can still do it from their own "
        "wallet."
    )


def _explain_trade_floor(usd_in: int, usd_out: int) -> str:
    """Why the wallet refused a trade that returns too little at oracle prices."""
    return (
        f"the trade would return at most ${usd_out / 10**18:,.2f} for ${usd_in / 10**18:,.2f} at the market "
        "price, which is more than 12% short. The wallet refuses trades like that. Try a smaller amount, "
        "allow less slippage, or wait for the pool's price to settle."
    )

_AGENT_UNCOUNTED_SELECTOR = keccak(text="AgentModule_UncountedToken(address,bytes4)")[:4]
_AGENT_NATIVE_SELECTOR = keccak(text="AgentModule_NativeNotMetered(address)")[:4]


def _explain_agent_limit(spent: int, limit: int) -> str:
    """Why the agent may not make this trade: its own limit."""
    return (
        f"this would take the agent past its own limit: ${spent / 10**18:,.2f} spent this period with it, "
        f"against ${limit / 10**18:,.2f}. Its spend starts over when the wallet's period does, and the "
        f"owner can raise the limit in the web app (Controls)."
    )


def _explain_agent_uncounted(token: str, selector: bytes) -> str:
    """Why the agent may not move this token: the wallet's limit doesn't count it."""
    return (
        f"an agent may not move or approve {token} (function 0x{selector.hex()}): the wallet's USD limit "
        f"doesn't count it, so nothing would see it leave. The owner can add it to the tokens the limit "
        f"counts in the web app (Controls)."
    )


_AGENT_NATIVE_TEXT = (
    "agents can't trade while the wallet's limit leaves ETH (or BNB) out: the owner turns counting it "
    "on in the web app (Controls)."
)


def _explain_token_cap(token: str, spent: int, limit: int) -> str:
    """Why the wallet refused to let `token` leave, and what happens next."""
    return (
        f"this would take {token} past the limit the owner set on it in its own units: {spent} of its "
        f"smallest unit this period, against a limit of {limit}. The limit resets when the period ends, "
        f"and the owner can change it in the web app (Controls)."
    )


def _explain_gas_budget(spent: int, budget: int) -> str:
    """Why the wallet refused to pay this transaction's gas, and what happens next."""
    return (
        f"the wallet's daily gas budget for the assistant is used up: with this transaction its gas "
        f"would come to {spent / 10**18:.6g} of the native coin today, and the budget is "
        f"{budget / 10**18:.6g}. It refills 24 hours after the day's first transaction, and the owner "
        f"can raise it with one transaction from their own wallet."
    )


def _explain_restricted_target(target: str) -> str:
    """Why the wallet refused to let the assistant call `target`, and what the owner can do."""
    return (
        f"the wallet won't let the assistant call {target}. With the wallet's contract allowlist on, "
        f"the assistant can only call contracts on that list: the owner can add {target} in the web "
        f"app (Controls -> Advanced), or turn the allowlist off there. (If the allowlist is off, "
        f"{target} is one of the addresses the assistant may never call.)"
    )


# Owner-key protection's refusals, in plain words. The owner's own actions see most of them as a
# structured answer instead (routes.owner._prepare_owner_tx turns "this has to wait" into a way to queue
# it or approve it), so these are for everywhere else: a confirm, a guard action, the keeper.
_GUARD_TEXT = {
    "OwnerGuard_MustWait(bytes32)": (
        "theft protection is on: this change has to wait. Queue it, or approve it now with a passkey or your guardian."
    ),
    "OwnerGuard_NotReady(bytes32,uint48)": "this change is queued, but its wait isn't over yet.",
    "OwnerGuard_Expired(bytes32)": (
        "this change was ready for 7 days and nobody ran it, so it expired. Queue it again."
    ),
    "OwnerGuard_Frozen(address)": (
        "the wallet is frozen: every change needs a passkey's or your guardian's approval until it's unfrozen."
    ),
    "OwnerGuard_NeedsApproval(address)": (
        "only your owner key together with a second key -- a passkey or your guardian -- can do this."
    ),
    "OwnerGuard_InvalidApproval(address)": (
        "the wallet didn't accept that approval: it isn't from your guardian or one of the wallet's passkeys, "
        "or that passkey's approval on the wallet has run out."
    ),
    "OwnerGuard_SignatureExpired(uint48)": "that approval ran out. Ask for a new one.",
    "OwnerGuard_ApprovalUsed(bytes32)": "that approval was already used: each one works once.",
    "OwnerGuard_AlreadyQueued(bytes32)": "that exact change is already queued.",
    "OwnerGuard_NotOwner(address,address)": "only the wallet's owner address can do this.",
    "OwnerGuard_NotGuardian(address,address)": "only the wallet's guardian can send this.",
    "OwnerGuard_Off(address)": "theft protection is off on this wallet.",
    "OwnerGuard_AlreadyOn(address)": "theft protection is already on.",
    "OwnerGuard_InvalidWait(uint256)": "the wait must be between 1 hour and 30 days.",
    "OwnerGuard_InvalidNoWait(uint256)": "the no-wait share can't be more than 100%.",
    "OwnerGuard_InvalidGuardian(address)": "the guardian can't be the wallet itself or its owner address.",
    "OwnerGuard_InvalidNewOwner(address)": "the new owner can't be empty, the wallet itself or its guardian.",
    "OwnerGuard_InvalidTarget()": "a change has to name the contract it runs on.",
    "OwnerGuard_UnknownEntry(bytes32)": "nothing is waiting under that id: it ran, was cancelled, or was never queued.",
    "OwnerGuard_NotFrozen(address)": "the wallet isn't frozen.",
    "OwnerGuard_NoTurnOffRequest(address)": "nobody has asked to turn theft protection off.",
    "OwnerGuard_TurnOffAlreadyRequested(uint48)": (
        "turning theft protection off is already requested, and that request keeps its time."
    ),
    "OwnerGuard_TurnOffNotReady(uint48)": (
        "theft protection can't be turned off yet: 30 days must pass after asking."
    ),
    "OwnerGuard_TurnOffExpired(address)": (
        "the request to turn theft protection off ran out (it works for 7 days once ready). Ask again."
    ),
    "SessionHandler_NoSecondKey()": (
        "theft protection needs a second key: a guardian, or a passkey the wallet approves from the start."
    ),
    "SessionHandler_NotOwnerGuard()": "only the wallet's guard can hand the wallet to a new owner.",
}
GUARD_EXPLANATIONS = {"0x" + keccak(text=sig)[:4].hex(): text for sig, text in _GUARD_TEXT.items()}


def _error_selectors() -> dict[str, str]:
    """
    Builds a 4-byte-selector -> error-signature map from the ABIs in _ARTIFACTS.

    The ABIs carry every error's name and argument types, and the selector is just
    keccak(signature)[:4], so the mapping can be rebuilt locally with no chain access.
    """
    selectors: dict[str, str] = {}
    for path in _ARTIFACTS:
        try:
            abi = get_json(path)["abi"]
        except (FileNotFoundError, KeyError):
            continue  # not built — fall back to the raw selector rather than failing
        for entry in abi:
            if entry.get("type") != "error":
                continue
            signature = f"{entry['name']}({','.join(i['type'] for i in entry['inputs'])})"
            selectors["0x" + keccak(text=signature)[:4].hex()] = signature
    return selectors


# Built once at import: the ABIs do not change while the process runs.
ERROR_SELECTORS = _error_selectors()

# The EntryPoint reports these as plain strings inside FailedOp, not as custom-error selectors, so
# they never appear in ERROR_SELECTORS and would otherwise reach the user verbatim. AA22 is the one
# that matters day to day. SessionHandler returns the EARLIER of two deadlines as a passkey op's
# validity window -- the passkey's approval on the wallet, and the op's own (in its nonce key) -- so
# AA22 means one of the two ran out, and is never confused with a bad signature (AA24). Which one
# can only be told by asking the wallet whether the passkey is still active, which the send path
# does (tools.sending.submit_signed); this text covers both for anywhere that can't ask.
_ENTRY_POINT_REASONS = {
    "AA22 expired or not due": (
        "This approval ran out before it reached the chain: either the confirmation expired, or "
        "this device's approval on the wallet did. Ask again; if the device's approval ran out, "
        "renew it under Controls -> Devices in the web app."
    ),
    "AA24 signature error": (
        "The wallet does not recognise the passkey that approved this. It was most likely removed "
        "from the wallet -- check Controls -> Devices in the web app."
    ),
}


def is_expired_failure(text: str) -> bool:
    """Whether `text` reports an AA22 rejection, raw or as explained above."""
    return "AA22 expired or not due" in text or _ENTRY_POINT_REASONS["AA22 expired or not due"] in text


def explain_entry_point_failure(text: str) -> str | None:
    """
    A plain-language explanation for an EntryPoint rejection, or None if this is not one.

    @param text  Anything that may carry the EntryPoint's reason string: an exception message, or
                 the output of {describe_revert_data}.
    """
    for code, explanation in _ENTRY_POINT_REASONS.items():
        if code in text:
            return explanation
    return None


def name_revert(text: str) -> str | None:
    """
    The signature of the first known contract error whose selector appears in `text`, or None.

    `text` is anything that may carry a selector: a web3 exception's message (ContractCustomError
    puts the raw revert data there) or hex revert data.
    """
    explained = explain_entry_point_failure(text)
    if explained:
        return explained
    for selector, explanation in GUARD_EXPLANATIONS.items():
        if selector in text:
            return explanation
    for selector, signature in ERROR_SELECTORS.items():
        if selector in text:
            return signature
    return None


def failed_op_index(data: bytes) -> int | None:
    """
    Which op of a handleOps bundle the EntryPoint rejected, from the index its FailedOp or
    FailedOpWithRevert carries first; None for any other revert.
    """
    if data[:4] not in (_FAILED_OP_SELECTOR, _FAILED_OP_WITH_REVERT_SELECTOR):
        return None
    try:
        return decode(["uint256"], data[4:36])[0]
    except Exception:  # noqa: BLE001 -- malformed payload: not one op's fault that can be told
        return None


def describe_revert_data(data: bytes) -> str:
    """
    Turns raw revert data into something readable: a known custom error's signature, the message
    of an Error(string), or failing both the hex itself.

    @param data  The revert bytes, e.g. EntryPoint's UserOperationRevertReason.revertReason.
    """
    if data[:4] == _ERROR_STRING_SELECTOR:
        try:
            return f'Error("{decode(["string"], data[4:])[0]}")'
        except Exception:  # noqa: BLE001 -- malformed payload; the hex below still says something
            pass
    if data[:4] == _FAILED_OP_SELECTOR:
        try:
            reason = decode(["uint256", "string"], data[4:])[1]
            return explain_entry_point_failure(reason) or reason
        except Exception:  # noqa: BLE001
            pass
    if data[:4] == _FAILED_OP_WITH_REVERT_SELECTOR:
        try:
            _, reason, inner = decode(["uint256", "string", "bytes"], data[4:])
            return f"{reason}: {describe_revert_data(inner)}"
        except Exception:  # noqa: BLE001
            pass
    if data[:4] == _GAS_BUDGET_SELECTOR:
        try:
            return _explain_gas_budget(*decode(["uint256", "uint256"], data[4:]))
        except Exception:  # noqa: BLE001 -- malformed payload; named by its signature below
            pass
    if data[:4] == _TOKEN_CAP_SELECTOR:
        try:
            token, spent, limit = decode(["address", "uint256", "uint256"], data[4:])
            return _explain_token_cap(to_checksum_address(token), spent, limit)
        except Exception:  # noqa: BLE001 -- malformed payload; named by its signature below
            pass
    if data[:4] == _RESTRICTED_TARGET_SELECTOR:
        try:
            return _explain_restricted_target(to_checksum_address(decode(["address"], data[4:])[0]))
        except Exception:  # noqa: BLE001 -- malformed payload; named by its signature below
            pass
    if data[:4] == _AGENT_LIMIT_SELECTOR:
        try:
            return _explain_agent_limit(*decode(["uint256", "uint256"], data[4:]))
        except Exception:  # noqa: BLE001 -- malformed payload; named by its signature below
            pass
    if data[:4] == _AGENT_UNCOUNTED_SELECTOR:
        try:
            token, selector = decode(["address", "bytes4"], data[4:])
            return _explain_agent_uncounted(to_checksum_address(token), selector)
        except Exception:  # noqa: BLE001 -- malformed payload; named by its signature below
            pass
    if data[:4] == _AGENT_NATIVE_SELECTOR:
        return _AGENT_NATIVE_TEXT
    if data[:4] == _NOT_A_CONTACT_SELECTOR:
        try:
            return _explain_not_a_contact(to_checksum_address(decode(["address"], data[4:])[0]))
        except Exception:  # noqa: BLE001 -- malformed payload; named by its signature below
            pass
    if data[:4] == _CALL_NOT_ALLOWED_SELECTOR:
        try:
            return _explain_call_not_allowed(to_checksum_address(decode(["address", "bytes4"], data[4:])[0]))
        except Exception:  # noqa: BLE001 -- malformed payload; named by its signature below
            pass
    if data[:4] == _TRADE_FLOOR_SELECTOR:
        try:
            _, _, usd_in, usd_out = decode(["address", "address", "int256", "int256"], data[4:])
            return _explain_trade_floor(usd_in, usd_out)
        except Exception:  # noqa: BLE001 -- malformed payload; named by its signature below
            pass
    if data[:4] == _POOL_PRICE_SELECTOR:
        return (
            "the pool's price is more than 12% away from the market price, so the wallet won't deposit "
            "into it or withdraw from it right now. Try again once the price has settled."
        )
    if data[:4] == _UNTRUSTED_SPENDER_SELECTOR:
        return (
            "the wallet won't let a passkey or an agent give an allowance to that address: only to the "
            "exchanges the wallet trusts."
        )
    if "0x" + data[:4].hex() in GUARD_EXPLANATIONS:
        return GUARD_EXPLANATIONS["0x" + data[:4].hex()]
    if not data:
        return "no revert data"
    # Matched on the leading 4 bytes only: an error's arguments could contain another selector.
    return ERROR_SELECTORS.get("0x" + data[:4].hex()) or "0x" + data.hex()
