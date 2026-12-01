// SPDX-License-Identifier: MIT
// Copyright (C) 2026 Conrad Japhet
pragma solidity 0.8.33;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {EIP712} from "@openzeppelin/contracts/utils/cryptography/EIP712.sol";
import {SignatureChecker} from "@openzeppelin/contracts/utils/cryptography/SignatureChecker.sol";

/// @dev What the guard asks of a wallet it protects. SessionHandler implements all three.
interface IGuardedAccount {
    /// @dev The wallet's owner: the key this guard slows down.
    function owner() external view returns (address);
    /// @dev Whether `signature` is a WebAuthn assertion over `hash`, made with user verification by a
    ///      passkey the wallet holds and that has not expired.
    function isPasskeySignature(bytes32 hash, bytes calldata signature) external view returns (bool);
    /// @dev Hands the wallet to `newOwner`. The wallet lets only its own guard call this.
    function recoverOwner(address newOwner) external;
}

/**
 * @title OwnerGuard
 * @author Conrad Japhet
 * @notice Slows down a wallet's OWNER key, so a stolen one can't empty the wallet before its user
 *         notices. Opt-in, per wallet, chosen when the wallet is deployed: a WAIT (1 hour to 30 days),
 *         a NO-WAIT share of each token the owner may still withdraw at once per day, and a GUARDIAN
 *         -- an address the user holds apart from the owner key. The wallet's passkeys count as second
 *         keys too. A wallet that chose nothing is untouched: every check here returns at once.
 * @dev How. While a wallet's protection is on, an owner-only change that could move money or loosen a
 *      limit runs only if:
 *        - it was QUEUED here first, in full -- the exact call, published in {Queued} so Mitfah (or
 *          anyone watching) can alert the user -- and its wait is over, within {READY_FOR}; or
 *        - a SECOND KEY approved it: the guardian's or a passkey's signature over that exact call,
 *          attached to the end of the owner's calldata (see {APPROVAL_MAGIC}). Two keys act at once.
 *      The wallet (or the module the change lives on) asks {check} about the exact call it is about to
 *      run, and the entry or the approval is used up. Nothing else can run in its place. An approved
 *      call that is also queued uses that entry up too, so it can't run a second time later.
 * @dev Who can do what, per wallet:
 *        - The OWNER: queue a change and run it once it is ready; run any change at once with a second
 *          key's approval attached; withdraw up to the no-wait share of each token's balance per
 *          {NO_WAIT_WINDOW}, with no wait at all. The wallet's brakes (pause, removing a target or a
 *          spender, watching a token, removing an agent, cancelling a schedule, voiding contact passes)
 *          never ask this guard: they only tighten.
 *        - The GUARDIAN or a PASSKEY, each alone: cancel anything queued, and FREEZE. A passkey signs
 *          off chain and anyone may send its signature, so a phone is enough; the guardian can send a
 *          transaction or sign for someone else to send.
 *        - FREEZE cancels everything queued, stops the no-wait withdrawals, and makes every change need
 *          a second key's approval until the owner and a second key unfreeze.
 *        - The guardian AND a passkey together, without the owner key: {recover}, which hands the
 *          wallet to a new owner at once. That is the way out when the owner key is gone or stolen.
 *        - The owner ALONE can always leave: {requestTurnOff}, then {turnOff} after {TURN_OFF_DELAY}.
 *          Only two keys can stop that, so no single stolen second key can lock the wallet for good.
 * @dev Why an approval rides on the owner's call instead of being its own transaction: anything that
 *      takes two transactions can be raced. Whoever holds the third key would cancel each queued change
 *      before its approval lands, and the two honest keys could never act. One transaction cannot be
 *      split.
 * @dev What it does not stop. A thief with the owner key takes up to the no-wait share of each token
 *      per window until someone freezes (twice that, around a window's end). Any two keys together can
 *      do anything. The owner's passkeys still sign UserOps as before: they are bounded by the spending
 *      cap and the contact list, not by this guard.
 * @dev No owner, no admin, no upgrade. One per chain serves every wallet, keyed by the wallet. A wallet
 *      is protected only by the guard its implementation names.
 */
contract OwnerGuard is EIP712 {
    /*//////////////////////////////////////////////////////////////
                                 ERRORS
    //////////////////////////////////////////////////////////////*/

    /// @notice `account` has no protection on.
    error OwnerGuard_Off(address account);
    /// @notice `account`'s protection is already on; its settings change through the guard's setters.
    error OwnerGuard_AlreadyOn(address account);
    /// @notice A wait outside [{MIN_WAIT}, {MAX_WAIT}].
    error OwnerGuard_InvalidWait(uint256 waitSeconds);
    /// @notice A no-wait share above 100% ({BPS}).
    error OwnerGuard_InvalidNoWait(uint256 noWaitBps);
    /// @notice A guardian that is the wallet itself or its owner.
    error OwnerGuard_InvalidGuardian(address guardian);
    /// @notice A recovery to address(0), to the wallet itself or to its guardian.
    error OwnerGuard_InvalidNewOwner(address newOwner);
    /// @notice A call queued for address(0), which nothing could ever run.
    error OwnerGuard_InvalidTarget();
    /// @notice The caller is not `account`'s owner, or the wallet owns itself.
    error OwnerGuard_NotOwner(address account, address caller);
    /// @notice The caller is not `account`'s guardian, or the wallet has none.
    error OwnerGuard_NotGuardian(address account, address caller);
    /// @notice A second key's signature `account` does not accept: malformed, of an unknown kind, by
    ///         the wrong key, or a guardian's approval while the guardian is also the owner.
    error OwnerGuard_InvalidApproval(address account);
    /// @notice A signature past its deadline.
    error OwnerGuard_SignatureExpired(uint48 deadline);
    /// @notice This exact approval was already used once.
    error OwnerGuard_ApprovalUsed(bytes32 digest);
    /// @notice The same call is already queued and has not expired.
    error OwnerGuard_AlreadyQueued(bytes32 id);
    /// @notice Protection is on and this exact call was never queued (or was cancelled): queue it and
    ///         wait, or attach a second key's approval.
    error OwnerGuard_MustWait(bytes32 id);
    /// @notice The call is queued but its wait is not over.
    error OwnerGuard_NotReady(bytes32 id, uint48 readyAt);
    /// @notice The call was ready but not run within {READY_FOR}: queue it again.
    error OwnerGuard_Expired(bytes32 id);
    /// @notice The wallet is frozen: nothing is queued while it is, and a change needs a second key's
    ///         approval.
    error OwnerGuard_Frozen(address account);
    /// @notice Only the owner and a second key together may do this: attach an approval.
    error OwnerGuard_NeedsApproval(address account);
    /// @notice No entry has this id.
    error OwnerGuard_UnknownEntry(bytes32 id);
    /// @notice {unfreeze} on a wallet that isn't frozen.
    error OwnerGuard_NotFrozen(address account);
    /// @notice {turnOff} or {cancelTurnOff} with no turn-off requested.
    error OwnerGuard_NoTurnOffRequest(address account);
    /// @notice {requestTurnOff} while a request is still pending: it keeps its time.
    error OwnerGuard_TurnOffAlreadyRequested(uint48 turnOffAt);
    /// @notice {turnOff} before {TURN_OFF_DELAY} has passed since the request.
    error OwnerGuard_TurnOffNotReady(uint48 turnOffAt);
    /// @notice {turnOff} more than {READY_FOR} after the request became ready: request again.
    error OwnerGuard_TurnOffExpired(address account);

    /*//////////////////////////////////////////////////////////////
                                 EVENTS
    //////////////////////////////////////////////////////////////*/

    /// @notice `account` turned protection on.
    event ProtectionOn(address indexed account, uint32 waitSeconds, uint16 noWaitBps, address guardian);
    /// @notice `account` turned protection off: its owner key is unrestricted again.
    event ProtectionOff(address indexed account);
    /// @notice `account`'s guardian changed (address(0): none).
    event GuardianChanged(address indexed account, address guardian);
    /// @notice `account`'s wait changed. Calls already queued keep their ready time.
    event WaitChanged(address indexed account, uint32 waitSeconds);
    /// @notice `account`'s no-wait share changed. It applies at once, to the current window too.
    event NoWaitChanged(address indexed account, uint16 noWaitBps);
    /// @notice The owner queued `data` for `target` to run from `readyAt`. The alert a user must see.
    event Queued(address indexed account, bytes32 indexed id, address target, bytes data, uint48 readyAt);
    /// @notice A queued call ran, using its entry up: after its wait, or at once with a second key's
    ///         approval (which then emits {Approved} too).
    event EntryUsed(address indexed account, bytes32 indexed id);
    /// @notice A queued call was cancelled by a second key.
    /// @param by {KIND_GUARDIAN} or {KIND_PASSKEY}.
    event Cancelled(address indexed account, bytes32 indexed id, uint8 by);
    /// @notice The owner ran `data` on `target` at once, with a second key's approval.
    /// @param by {KIND_GUARDIAN} or {KIND_PASSKEY}.
    event Approved(address indexed account, address indexed target, bytes data, uint8 by);
    /// @notice A second key froze `account`; every entry of earlier epochs is void.
    event Frozen(address indexed account, uint8 by, uint40 epoch);
    /// @notice The owner and a second key unfroze `account`.
    event Unfrozen(address indexed account, uint40 epoch);
    /// @notice The guardian and a passkey handed `account` to `newOwner`.
    event Recovered(address indexed account, address indexed newOwner, uint40 epoch);
    /// @notice The owner asked to turn protection off; {turnOff} works from `turnOffAt`.
    event TurnOffRequested(address indexed account, uint48 turnOffAt);
    /// @notice The owner and a second key called a turn-off request off.
    event TurnOffCancelled(address indexed account);
    /// @notice The owner withdrew `amount` of `token` (address(0): native) with no wait.
    /// @param remaining What the owner may still withdraw of it with no wait in this window.
    event NoWaitWithdrawal(address indexed account, address indexed token, uint256 amount, uint256 remaining);

    /*//////////////////////////////////////////////////////////////
                               CONSTANTS
    //////////////////////////////////////////////////////////////*/

    /// @notice Shortest wait a wallet may choose.
    uint32 public constant MIN_WAIT = 1 hours;
    /// @notice Longest wait a wallet may choose.
    uint32 public constant MAX_WAIT = 30 days;
    /// @notice How long a queued call stays usable once its wait is over. After that it must be queued
    ///         again, so a change the user forgot about can't be run months later by whoever then
    ///         holds the owner key.
    uint256 public constant READY_FOR = 7 days;
    /// @notice How long one no-wait allowance lasts, per token, from the withdrawal that starts it.
    uint256 public constant NO_WAIT_WINDOW = 1 days;
    /// @notice How long the owner alone waits to turn protection off. As long as the longest wait, so
    ///         a turn-off is never the quick way round one.
    uint256 public constant TURN_OFF_DELAY = 30 days;
    /// @notice 100%, in basis points.
    uint16 public constant BPS = 10_000;

    /// @notice First byte of an approval: the guardian signed it (ECDSA, or ERC-1271 for a contract).
    uint8 public constant KIND_GUARDIAN = 1;
    /// @notice First byte of an approval: a passkey of the wallet signed it (WebAuthn, as the wallet's
    ///         UserOps: `qx || qy || assertion`).
    uint8 public constant KIND_PASSKEY = 2;

    /// @notice The last four bytes of an owner call that carries a second key's approval ("MOG1"). The
    ///         calldata is then `call || approval || uint48 deadline || uint16 approvalLength || MAGIC`,
    ///         where `approval` is `uint8 kind || signature` and `call` is the plain call the approval
    ///         signs. Solidity's decoder ignores bytes after a call's arguments, so the wallet's own
    ///         functions run unchanged.
    bytes4 public constant APPROVAL_MAGIC = 0x4d4f4731;

    /// @notice EIP-712 type a second key signs to approve one owner call.
    /// @dev No epoch, on purpose: a freeze by whoever holds the third key must not be able to void an
    ///      approval on its way in. {_usedApprovals} makes each one single-use instead.
    bytes32 public constant APPROVE_TYPEHASH =
        keccak256("Approve(address account,address target,bytes32 dataHash,uint48 deadline)");
    /// @notice EIP-712 type a second key signs to cancel one queued call. `readyAt` tells a re-queued
    ///         call apart from the one that was cancelled.
    bytes32 public constant CANCEL_TYPEHASH = keccak256("Cancel(bytes32 id,uint48 readyAt,uint48 deadline)");
    /// @notice EIP-712 type a second key signs to freeze a wallet. The epoch makes it single-use.
    bytes32 public constant FREEZE_TYPEHASH = keccak256("Freeze(address account,uint40 epoch,uint48 deadline)");
    /// @notice EIP-712 type a passkey signs to approve the guardian's {recover}.
    bytes32 public constant RECOVER_TYPEHASH =
        keccak256("Recover(address account,address newOwner,uint40 epoch,uint48 deadline)");

    /// @dev Bytes after an approval: uint48 deadline (6), uint16 length (2), magic (4).
    uint256 private constant _FOOTER_TAIL = 12;

    /*//////////////////////////////////////////////////////////////
                                 STORAGE
    //////////////////////////////////////////////////////////////*/

    /**
     * @notice One wallet's settings. One slot.
     * @param guardian    The wallet's guardian, or address(0) for none (its passkeys are then the only
     *                    second keys).
     * @param waitSeconds How long a queued call waits. 0 means protection is off.
     * @param noWaitBps   Share of each token's balance the owner may withdraw per window with no wait,
     *                    in basis points. 0: every withdrawal waits.
     * @param frozen      Whether a second key froze the wallet.
     * @param epoch       Bumped by every freeze, unfreeze, recovery and turn-off. Part of every entry's
     *                    id, so bumping it voids every entry at once.
     */
    struct Protection {
        address guardian;
        uint32 waitSeconds;
        uint16 noWaitBps;
        bool frozen;
        uint40 epoch;
    }

    /**
     * @notice One queued call. One slot.
     * @param account The wallet it belongs to; address(0) marks no entry.
     * @param readyAt When its wait ends.
     */
    struct Entry {
        address account;
        uint48 readyAt;
    }

    mapping(address account => Protection) private _protections;

    /// @dev id ({entryId}) => entry.
    mapping(bytes32 id => Entry) private _entries;

    /// @dev account => token => its no-wait window, packed: start (48 bits) | used (104) | snapshot
    ///      (104). The snapshot is the wallet's balance of the token when the window started, capped
    ///      at type(uint104).max (a cap only ever lowers the allowance).
    mapping(address account => mapping(address token => uint256)) private _noWait;

    /// @dev account => when {turnOff} works without a second key; 0 for no request.
    mapping(address account => uint48) private _turnOffAt;

    /// @dev EIP-712 digest of every approval used, so none is used twice.
    mapping(bytes32 digest => bool) private _usedApprovals;

    constructor() EIP712("OwnerGuard", "1") {}

    /*//////////////////////////////////////////////////////////////
                              SETUP (THE WALLET)
    //////////////////////////////////////////////////////////////*/

    /**
     * @notice Turns protection on for the calling wallet. SessionHandler calls this from `initialize`
     *         when the deploy chose a wait; the owner can also turn it on later through the wallet's
     *         own `execute`, while it is off.
     * @dev Keyed by msg.sender, so a call from anything else only sets up that caller. Refused while
     *      on: from then on the settings change only through the setters below, which wait or need a
     *      second key. The wallet keeps its passkeys and agents away from this contract altogether.
     * @param waitSeconds How long a queued call waits: from {MIN_WAIT} to {MAX_WAIT}.
     * @param noWaitBps   Share of each token's balance the owner may withdraw per {NO_WAIT_WINDOW} with
     *                    no wait, in basis points (100 = 1%); 0: every withdrawal waits.
     * @param guardian    The wallet's guardian, or address(0) for none. Not the wallet, not its owner.
     */
    function setup(uint32 waitSeconds, uint16 noWaitBps, address guardian) external {
        address account = msg.sender;
        Protection storage p = _protections[account];
        if (p.waitSeconds != 0) revert OwnerGuard_AlreadyOn(account);
        _checkWait(waitSeconds);
        _checkNoWait(noWaitBps);
        _checkGuardian(account, guardian);
        p.guardian = guardian;
        p.waitSeconds = waitSeconds;
        p.noWaitBps = noWaitBps;
        emit ProtectionOn(account, waitSeconds, noWaitBps, guardian);
    }

    /*//////////////////////////////////////////////////////////////
                         CHECKS (THE WALLET, MODULES)
    //////////////////////////////////////////////////////////////*/

    /**
     * @notice Lets the owner's call `data` run on msg.sender for `account`, or reverts. Called by the
     *         wallet (and by modules) just before an owner-only change, with the call's own calldata.
     * @dev Returns at once while `account`'s protection is off. Otherwise the call needs a second key's
     *      approval attached to `data`, or -- unless the wallet is frozen -- a ready entry queued for
     *      exactly this `data` with msg.sender as its target. Either is used up.
     * @dev Anyone may call this; it only ever uses up entries queued for the CALLER, so a contract
     *      can't spend an entry meant for another. The caller must have checked that the owner is the
     *      one asking: the wallet's modifier and the modules do.
     * @param account The wallet whose owner is acting.
     * @param data    The calldata of the owner's call, approval and all.
     */
    function check(address account, bytes calldata data) external {
        Protection memory p = _protections[account];
        if (p.waitSeconds == 0) return;
        _authorize(account, p, msg.sender, data);
    }

    /**
     * @notice Lets the calling wallet's owner withdraw `amount` of `token`, or reverts. Called by the
     *         wallet's `withdraw` before it sends anything, with its own calldata.
     * @dev Returns at once while protection is off. Otherwise, in order: a second key's approval
     *      attached to `data`; refused while frozen; then the no-wait allowance -- the first withdrawal
     *      of a token in a window notes the wallet's balance of it, and the owner may take up to
     *      `noWaitBps` of that note within {NO_WAIT_WINDOW}, each token on its own; then, past it, a
     *      ready entry queued for exactly this withdrawal.
     * @dev No prices: the allowance is a share of each token's own balance, so it works for every token
     *      the same way. Sending tokens in first to raise the note does not help a thief: what they
     *      send in is held back by the same share, so they always leave with less than they would
     *      have without it.
     * @dev The balance is read here, with a view call, so a wallet can't misreport it.
     * @param token  The token, or address(0) for the native coin.
     * @param amount The amount, in the token's smallest unit.
     * @param data   The calldata of the owner's `withdraw` call, approval and all.
     */
    function checkWithdraw(address token, uint256 amount, bytes calldata data) external {
        address account = msg.sender;
        Protection memory p = _protections[account];
        if (p.waitSeconds == 0) return;
        if (_tryApproval(account, p.guardian, p.epoch, account, data)) return;
        if (p.frozen) revert OwnerGuard_Frozen(account);
        if (p.noWaitBps != 0) {
            (uint256 windowStart, uint256 used, uint256 snapshot, uint256 cap) =
                _noWaitWindow(account, token, p.noWaitBps);
            if (used <= cap && amount <= cap - used) {
                used += amount;
                _noWait[account][token] = (windowStart << 208) | (used << 104) | snapshot;
                emit NoWaitWithdrawal(account, token, amount, cap - used);
                return;
            }
        }
        _useEntry(account, p.epoch, account, data);
    }

    /*//////////////////////////////////////////////////////////////
                               OWNER: QUEUE
    //////////////////////////////////////////////////////////////*/

    /**
     * @notice Queues the owner's call `data` on `target` for `account`, to run once the wait is over.
     *         Only the wallet's owner. Emits {Queued} with the whole call, so anyone can see it.
     * @dev `target` is the contract that will run the call and ask {check} about it: the wallet for its
     *      own functions, a module for the module's (AgentModule, RecurringPaymentModule), this guard
     *      for its own setters. `data` is the plain calldata, with no approval attached.
     * @dev Refused while frozen: nothing queued then could ever run, since unfreezing voids it.
     * @return id The entry's id: see {entryId}.
     */
    function queue(address account, address target, bytes calldata data) external returns (bytes32 id) {
        Protection storage p = _protectionOn(account);
        _requireOwner(account);
        if (p.frozen) revert OwnerGuard_Frozen(account);
        if (target == address(0)) revert OwnerGuard_InvalidTarget();
        id = _entryId(account, target, data, p.epoch);
        Entry storage entry = _entries[id];
        if (entry.account != address(0) && block.timestamp <= uint256(entry.readyAt) + READY_FOR) {
            revert OwnerGuard_AlreadyQueued(id);
        }
        // Safe: a timestamp plus at most MAX_WAIT fits a uint48 for millions of years.
        // forge-lint: disable-next-line(unsafe-typecast)
        uint48 readyAt = uint48(block.timestamp + p.waitSeconds);
        entry.account = account;
        entry.readyAt = readyAt;
        emit Queued(account, id, target, data, readyAt);
    }

    /*//////////////////////////////////////////////////////////////
                         SECOND KEYS: CANCEL, FREEZE
    //////////////////////////////////////////////////////////////*/

    /// @notice Cancels a queued call. Only the wallet's guardian.
    function cancel(bytes32 id) external {
        address account = _entries[id].account;
        if (account == address(0)) revert OwnerGuard_UnknownEntry(id);
        _requireGuardian(account);
        _cancel(account, id, KIND_GUARDIAN);
    }

    /**
     * @notice Cancels a queued call with a second key's signature. Anyone may send it.
     * @param id       The entry.
     * @param deadline The last moment the signature is good.
     * @param approval `uint8 kind || signature` over {cancelDigest}: the guardian's, or a passkey's.
     */
    function cancelSigned(bytes32 id, uint48 deadline, bytes calldata approval) external {
        Entry memory entry = _entries[id];
        if (entry.account == address(0)) revert OwnerGuard_UnknownEntry(id);
        Protection storage p = _protectionOn(entry.account);
        uint8 kind = _requireSecondKey(
            entry.account,
            p.guardian,
            _hashTypedDataV4(keccak256(abi.encode(CANCEL_TYPEHASH, id, entry.readyAt, deadline))),
            deadline,
            approval,
            false
        );
        _cancel(entry.account, id, kind);
    }

    /// @notice Freezes `account`: see {Frozen}. Only the wallet's guardian.
    function freeze(address account) external {
        _requireGuardian(account);
        _freeze(account, KIND_GUARDIAN);
    }

    /**
     * @notice Freezes `account` with a second key's signature. Anyone may send it.
     * @param approval `uint8 kind || signature` over {freezeDigest}: the guardian's, or a passkey's.
     */
    function freezeSigned(address account, uint48 deadline, bytes calldata approval) external {
        Protection storage p = _protectionOn(account);
        uint8 kind = _requireSecondKey(
            account,
            p.guardian,
            _hashTypedDataV4(keccak256(abi.encode(FREEZE_TYPEHASH, account, p.epoch, deadline))),
            deadline,
            approval,
            false
        );
        _freeze(account, kind);
    }

    /*//////////////////////////////////////////////////////////////
                    GUARDIAN + PASSKEY: RECOVER THE WALLET
    //////////////////////////////////////////////////////////////*/

    /**
     * @notice Hands `account` to `newOwner` at once. Sent by the wallet's guardian, with a passkey's
     *         signature: two second keys, no owner key. Voids every entry and any turn-off request,
     *         and unfreezes.
     * @param newOwner          The new owner: not address(0), the wallet itself or the guardian.
     * @param deadline          The last moment the passkey's signature is good.
     * @param passkeySignature  The wallet's passkey over {recoverDigest}: `qx || qy || assertion`.
     */
    function recover(address account, address newOwner, uint48 deadline, bytes calldata passkeySignature)
        external
    {
        Protection storage p = _requireGuardian(account);
        if (newOwner == address(0) || newOwner == account || newOwner == p.guardian) {
            revert OwnerGuard_InvalidNewOwner(newOwner);
        }
        if (block.timestamp > deadline) revert OwnerGuard_SignatureExpired(deadline);
        bytes32 digest = _hashTypedDataV4(keccak256(abi.encode(RECOVER_TYPEHASH, account, newOwner, p.epoch, deadline)));
        if (!IGuardedAccount(account).isPasskeySignature(digest, passkeySignature)) {
            revert OwnerGuard_InvalidApproval(account);
        }
        uint40 epoch = p.epoch + 1;
        p.epoch = epoch;
        p.frozen = false;
        delete _turnOffAt[account];
        emit Recovered(account, newOwner, epoch);
        IGuardedAccount(account).recoverOwner(newOwner);
    }

    /*//////////////////////////////////////////////////////////////
                      OWNER: SETTINGS (WAIT, OR TWO KEYS)
    //////////////////////////////////////////////////////////////*/

    /// @notice Changes `account`'s guardian (address(0): none). Only the owner, after the wait or with a
    ///         second key's approval.
    function setGuardian(address account, address guardian) external {
        Protection storage p = _ownerChange(account);
        _checkGuardian(account, guardian);
        p.guardian = guardian;
        emit GuardianChanged(account, guardian);
    }

    /// @notice Changes `account`'s wait. Only the owner, after the (current) wait or with a second key's
    ///         approval.
    function setWait(address account, uint32 waitSeconds) external {
        Protection storage p = _ownerChange(account);
        _checkWait(waitSeconds);
        p.waitSeconds = waitSeconds;
        emit WaitChanged(account, waitSeconds);
    }

    /// @notice Changes `account`'s no-wait share. Only the owner, after the wait or with a second key's
    ///         approval.
    function setNoWaitBps(address account, uint16 noWaitBps) external {
        Protection storage p = _ownerChange(account);
        _checkNoWait(noWaitBps);
        p.noWaitBps = noWaitBps;
        emit NoWaitChanged(account, noWaitBps);
    }

    /// @notice Unfreezes `account`. Only the owner, with a second key's approval. Voids everything
    ///         queued before, so unfreezing starts clean.
    function unfreeze(address account) external {
        Protection storage p = _protectionOn(account);
        if (!p.frozen) revert OwnerGuard_NotFrozen(account);
        _requireOwner(account);
        if (!_tryApproval(account, p.guardian, p.epoch, address(this), msg.data)) {
            revert OwnerGuard_NeedsApproval(account);
        }
        uint40 epoch = p.epoch + 1;
        p.epoch = epoch;
        p.frozen = false;
        emit Unfrozen(account, epoch);
    }

    /*//////////////////////////////////////////////////////////////
                          OWNER: TURN PROTECTION OFF
    //////////////////////////////////////////////////////////////*/

    /**
     * @notice Asks to turn `account`'s protection off; {turnOff} then works from {TURN_OFF_DELAY} on,
     *         for {READY_FOR}. Only the owner. Works while frozen, and a freeze doesn't stop it: only
     *         the owner and a second key together ({cancelTurnOff}), or a {recover}, do.
     * @dev This is what keeps one stolen second key from locking the wallet forever. A guardian or a
     *      passkey alone can freeze and cancel every queued change; it can't stop this. A thief with
     *      the owner key can ask too, which is why the delay is the longest wait there is and why the
     *      user, who holds the owner key AND a second key, can call it off.
     */
    function requestTurnOff(address account) external {
        _protectionOn(account);
        _requireOwner(account);
        // A pending request keeps its time. Otherwise a thief holding the same owner key could ask again
        // and again, pushing the real owner's way out back each time.
        uint48 pending = _turnOffAt[account];
        if (pending != 0 && block.timestamp <= uint256(pending) + READY_FOR) {
            revert OwnerGuard_TurnOffAlreadyRequested(pending);
        }
        // Safe: as in {queue}.
        // forge-lint: disable-next-line(unsafe-typecast)
        uint48 at = uint48(block.timestamp + TURN_OFF_DELAY);
        _turnOffAt[account] = at;
        emit TurnOffRequested(account, at);
    }

    /// @notice Calls off a turn-off request. Only the owner, with a second key's approval.
    function cancelTurnOff(address account) external {
        Protection storage p = _protectionOn(account);
        _requireOwner(account);
        if (_turnOffAt[account] == 0) revert OwnerGuard_NoTurnOffRequest(account);
        if (!_tryApproval(account, p.guardian, p.epoch, address(this), msg.data)) {
            revert OwnerGuard_NeedsApproval(account);
        }
        delete _turnOffAt[account];
        emit TurnOffCancelled(account);
    }

    /**
     * @notice Turns `account`'s protection off: its owner key is unrestricted again. Only the owner:
     *         at once with a second key's approval, or alone once a {requestTurnOff} is ready.
     * @dev Voids every entry, so turning protection back on later starts clean.
     */
    function turnOff(address account) external {
        Protection storage p = _protectionOn(account);
        _requireOwner(account);
        if (!_tryApproval(account, p.guardian, p.epoch, address(this), msg.data)) {
            uint48 at = _turnOffAt[account];
            if (at == 0) revert OwnerGuard_NoTurnOffRequest(account);
            if (block.timestamp < at) revert OwnerGuard_TurnOffNotReady(at);
            if (block.timestamp > uint256(at) + READY_FOR) revert OwnerGuard_TurnOffExpired(account);
        }
        // The epoch survives, bumped: deleting it would bring back every entry of epoch 0.
        _protections[account] =
            Protection({guardian: address(0), waitSeconds: 0, noWaitBps: 0, frozen: false, epoch: p.epoch + 1});
        delete _turnOffAt[account];
        emit ProtectionOff(account);
    }

    /*//////////////////////////////////////////////////////////////
                                 VIEWS
    //////////////////////////////////////////////////////////////*/

    /// @notice `account`'s settings.
    function protectionOf(address account) external view returns (Protection memory) {
        return _protections[account];
    }

    /// @notice Whether `account`'s protection is on.
    function isOn(address account) external view returns (bool) {
        return _protections[account].waitSeconds != 0;
    }

    /**
     * @notice The id the owner's call `data` on `target` is queued under for `account`, in its current
     *         epoch. {check}'s errors carry the same id.
     * @param data The plain calldata, with no approval attached.
     */
    function entryId(address account, address target, bytes calldata data) external view returns (bytes32) {
        return _entryId(account, target, data, _protections[account].epoch);
    }

    /// @notice A queued call: its wallet (address(0) for none) and when its wait ends.
    function entryOf(bytes32 id) external view returns (Entry memory) {
        return _entries[id];
    }

    /// @notice When {turnOff} works for `account` without a second key; 0 when not requested.
    function turnOffAt(address account) external view returns (uint48) {
        return _turnOffAt[account];
    }

    /// @notice Whether the approval with EIP-712 digest `digest` was used.
    function approvalUsed(bytes32 digest) external view returns (bool) {
        return _usedApprovals[digest];
    }

    /**
     * @notice What `account`'s owner may withdraw of `token` right now with no wait: the rest of the
     *         current window's allowance, or a new window's from the current balance.
     * @return type(uint256).max while protection is off; 0 while frozen or with no no-wait share.
     */
    function noWaitRemaining(address account, address token) external view returns (uint256) {
        Protection memory p = _protections[account];
        if (p.waitSeconds == 0) return type(uint256).max;
        if (p.frozen || p.noWaitBps == 0) return 0;
        (, uint256 used,, uint256 cap) = _noWaitWindow(account, token, p.noWaitBps);
        return used >= cap ? 0 : cap - used;
    }

    /**
     * @notice The EIP-712 digest a second key signs to approve the owner's call `data` on `target`.
     * @param data The plain calldata the owner will send, before the approval is attached.
     */
    function approvalDigest(address account, address target, bytes calldata data, uint48 deadline)
        external
        view
        returns (bytes32)
    {
        return _hashTypedDataV4(keccak256(abi.encode(APPROVE_TYPEHASH, account, target, keccak256(data), deadline)));
    }

    /// @notice The EIP-712 digest a second key signs for {cancelSigned}.
    function cancelDigest(bytes32 id, uint48 deadline) external view returns (bytes32) {
        return _hashTypedDataV4(keccak256(abi.encode(CANCEL_TYPEHASH, id, _entries[id].readyAt, deadline)));
    }

    /// @notice The EIP-712 digest a second key signs for {freezeSigned}.
    function freezeDigest(address account, uint48 deadline) external view returns (bytes32) {
        return _hashTypedDataV4(keccak256(abi.encode(FREEZE_TYPEHASH, account, _protections[account].epoch, deadline)));
    }

    /// @notice The EIP-712 digest a passkey signs for {recover}.
    function recoverDigest(address account, address newOwner, uint48 deadline) external view returns (bytes32) {
        return _hashTypedDataV4(
            keccak256(abi.encode(RECOVER_TYPEHASH, account, newOwner, _protections[account].epoch, deadline))
        );
    }

    /*//////////////////////////////////////////////////////////////
                                INTERNAL
    //////////////////////////////////////////////////////////////*/

    /// @dev Lets `data` run on `target`: with a second key's approval attached, or else -- unless the
    ///      wallet is frozen -- by using up its ready entry.
    function _authorize(address account, Protection memory p, address target, bytes calldata data) private {
        if (_tryApproval(account, p.guardian, p.epoch, target, data)) return;
        if (p.frozen) revert OwnerGuard_Frozen(account);
        _useEntry(account, p.epoch, target, data);
    }

    /// @dev The guard's own setters: protection on, the owner calling, then {_authorize} for this call.
    function _ownerChange(address account) private returns (Protection storage p) {
        p = _protectionOn(account);
        _requireOwner(account);
        _authorize(account, p, address(this), msg.data);
    }

    /// @dev Uses up the ready entry for exactly (`account`, `target`, `data`) in `epoch`, or reverts with
    ///      why there is none.
    function _useEntry(address account, uint40 epoch, address target, bytes calldata data) private {
        bytes32 id = _entryId(account, target, data, epoch);
        Entry memory entry = _entries[id];
        if (entry.account == address(0)) revert OwnerGuard_MustWait(id);
        if (block.timestamp < entry.readyAt) revert OwnerGuard_NotReady(id, entry.readyAt);
        if (block.timestamp > uint256(entry.readyAt) + READY_FOR) revert OwnerGuard_Expired(id);
        delete _entries[id];
        emit EntryUsed(account, id);
    }

    /**
     * @dev If `data` ends in an approval (see {APPROVAL_MAGIC}), checks it and uses it up, returning
     *      true; returns false when it carries none. A malformed or invalid approval reverts: it must
     *      never quietly fall back to the queue, which would hide why the owner's call failed.
     * @dev The approval signs the call WITHOUT itself, for `target` -- the contract asking -- so it can't
     *      be moved to another contract or another call.
     * @dev The same call may also be queued (in `epoch`, the current one): the owner queued it, then a
     *      second key let it run at once. That entry is used up with the approval. Left in place it
     *      could run the call a second time once ready -- after the user undid it, say -- by whoever
     *      holds the owner key.
     */
    function _tryApproval(address account, address guardian, uint40 epoch, address target, bytes calldata data)
        private
        returns (bool)
    {
        uint256 length = data.length;
        if (length < _FOOTER_TAIL || bytes4(data[length - 4:]) != APPROVAL_MAGIC) return false;
        uint256 approvalLength = uint16(bytes2(data[length - 6:length - 4]));
        if (length < _FOOTER_TAIL + approvalLength) revert OwnerGuard_InvalidApproval(account);
        uint256 callLength = length - _FOOTER_TAIL - approvalLength;
        uint48 deadline = uint48(bytes6(data[length - _FOOTER_TAIL:length - 6]));
        bytes calldata call_ = data[:callLength];
        bytes32 digest =
            _hashTypedDataV4(keccak256(abi.encode(APPROVE_TYPEHASH, account, target, keccak256(call_), deadline)));
        if (_usedApprovals[digest]) revert OwnerGuard_ApprovalUsed(digest);
        uint8 kind = _requireSecondKey(account, guardian, digest, deadline, data[callLength:length - _FOOTER_TAIL], true);
        _usedApprovals[digest] = true;
        emit Approved(account, target, call_, kind);
        bytes32 id = _entryId(account, target, call_, epoch);
        if (_entries[id].account != address(0)) {
            delete _entries[id];
            emit EntryUsed(account, id);
        }
        return true;
    }

    /**
     * @dev Reverts unless `approval` (`uint8 kind || signature`) is a second key's signature over
     *      `digest`, still within `deadline`; returns the kind.
     * @dev A guardian's signature is checked with ERC-1271 when the guardian is a contract. When it
     *      APPROVES an owner call, the guardian must not also be the owner -- then one key would be
     *      approving itself.
     */
    function _requireSecondKey(
        address account,
        address guardian,
        bytes32 digest,
        uint48 deadline,
        bytes calldata approval,
        bool approvesOwner
    ) private view returns (uint8 kind) {
        if (block.timestamp > deadline) revert OwnerGuard_SignatureExpired(deadline);
        if (approval.length == 0) revert OwnerGuard_InvalidApproval(account);
        kind = uint8(approval[0]);
        bytes calldata signature = approval[1:];
        bool valid;
        if (kind == KIND_GUARDIAN) {
            valid = guardian != address(0) && (!approvesOwner || guardian != IGuardedAccount(account).owner())
                && SignatureChecker.isValidSignatureNowCalldata(guardian, digest, signature);
        } else if (kind == KIND_PASSKEY) {
            valid = IGuardedAccount(account).isPasskeySignature(digest, signature);
        }
        if (!valid) revert OwnerGuard_InvalidApproval(account);
    }

    /// @dev The no-wait window `account` would use for `token` now: when it started, what was used, the
    ///      balance noted, and the cap at the current share. A window that has run out is replaced by a
    ///      new one from the current balance.
    function _noWaitWindow(address account, address token, uint256 noWaitBps)
        private
        view
        returns (uint256 windowStart, uint256 used, uint256 snapshot, uint256 cap)
    {
        uint256 packed = _noWait[account][token];
        windowStart = packed >> 208;
        // A start of 0 is "no window yet", whatever the clock reads.
        if (windowStart == 0 || block.timestamp >= windowStart + NO_WAIT_WINDOW) {
            windowStart = block.timestamp;
            used = 0;
            snapshot = token == address(0) ? account.balance : IERC20(token).balanceOf(account);
            if (snapshot > type(uint104).max) snapshot = type(uint104).max;
        } else {
            // Unpacking, so the truncation is the point: each field was stored in exactly these bits.
            // forge-lint: disable-next-line(unsafe-typecast)
            used = uint104(packed >> 104);
            // forge-lint: disable-next-line(unsafe-typecast)
            snapshot = uint104(packed);
        }
        // Below 2^118: no overflow, and no wider than the 104 bits `used` is stored in.
        cap = snapshot * noWaitBps / BPS;
    }

    function _cancel(address account, bytes32 id, uint8 by) private {
        delete _entries[id];
        emit Cancelled(account, id, by);
    }

    function _freeze(address account, uint8 by) private {
        Protection storage p = _protections[account];
        uint40 epoch = p.epoch + 1;
        p.epoch = epoch;
        p.frozen = true;
        emit Frozen(account, by, epoch);
    }

    function _entryId(address account, address target, bytes calldata data, uint40 epoch)
        private
        pure
        returns (bytes32)
    {
        return keccak256(abi.encode(account, target, keccak256(data), epoch));
    }

    function _protectionOn(address account) private view returns (Protection storage p) {
        p = _protections[account];
        if (p.waitSeconds == 0) revert OwnerGuard_Off(account);
    }

    /// @dev Reverts unless the caller is `account`'s owner and that owner is not the wallet itself (a
    ///      wallet owning itself would let anything acting as the wallet pass).
    function _requireOwner(address account) private view {
        address owner = IGuardedAccount(account).owner();
        if (msg.sender != owner || owner == account) revert OwnerGuard_NotOwner(account, msg.sender);
    }

    function _requireGuardian(address account) private view returns (Protection storage p) {
        p = _protectionOn(account);
        if (p.guardian == address(0) || msg.sender != p.guardian) revert OwnerGuard_NotGuardian(account, msg.sender);
    }

    function _checkWait(uint32 waitSeconds) private pure {
        if (waitSeconds < MIN_WAIT || waitSeconds > MAX_WAIT) revert OwnerGuard_InvalidWait(waitSeconds);
    }

    function _checkNoWait(uint16 noWaitBps) private pure {
        if (noWaitBps > BPS) revert OwnerGuard_InvalidNoWait(noWaitBps);
    }

    /// @dev address(0) is allowed: the wallet's passkeys are then its only second keys.
    function _checkGuardian(address account, address guardian) private view {
        if (guardian == address(0)) return;
        if (guardian == account || guardian == IGuardedAccount(account).owner()) {
            revert OwnerGuard_InvalidGuardian(guardian);
        }
    }
}
