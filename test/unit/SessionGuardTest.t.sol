//SPDX-License-Identifier:MIT
pragma solidity ^0.8.24;

import {Test} from "forge-std/Test.sol";
import {PackedUserOperation} from "@account-abstraction/contracts/interfaces/PackedUserOperation.sol";
import {IEntryPoint} from "@account-abstraction/contracts/interfaces/IEntryPoint.sol";
import {MODULE_TYPE_HOOK, MODULE_TYPE_EXECUTOR, Execution} from "@openzeppelin/contracts/interfaces/draft-IERC7579.sol";
import {ERC7579Utils} from "@openzeppelin/contracts/account/utils/draft-ERC7579Utils.sol";
import {PackedUserOperation as OZPackedUserOperation} from "@openzeppelin/contracts/interfaces/draft-IERC4337.sol";
import {MessageHashUtils} from "@openzeppelin/contracts/utils/cryptography/MessageHashUtils.sol";
import {Pausable} from "@openzeppelin/contracts/utils/Pausable.sol";
import {SessionHandler} from "../../src/SessionHandler.sol";
import {SpendingLimitModule} from "../../src/SpendingLimitModule.sol";
import {SHFactory} from "../../src/SHFactory.sol";
import {SHTreasury} from "../../src/SHTreasury.sol";
import {SHOracle} from "../../src/SHOracle.sol";
import {SHRegistry} from "../../src/SHRegistry.sol";
import {ERC20Mock} from "../../src/mocks/ERC20Mock.sol";
import {MockExecutorModule} from "../../src/mocks/MockExecutorModule.sol";
import {MockV3Aggregator} from "../../src/mocks/MockV3Aggregator.sol";
import {HelperConfig} from "../../script/HelperConfig.s.sol";
import {DeploySHProtocol} from "../../script/DeploySHProtocol.s.sol";
import {SendPackedUserOp} from "../../script/SendPackedUserOp.s.sol";
import {DECIMALS, ETH_USD_PRICE} from "../../script/Constants.s.sol";
import {PasskeyHelper} from "../utils/PasskeyHelper.sol";
import {ContactPassHelper} from "../utils/ContactPassHelper.sol";
import {OpenAppCheck} from "../utils/TestAppChecks.sol";
import {IERC7579Execution} from "@openzeppelin/contracts/interfaces/draft-IERC7579.sol";
import {PayeeGuard} from "../../src/PayeeGuard.sol";

/**
 * @title SessionGuardTest
 * @notice End-to-end proof of SessionHandler's session-execution guard: a session-key UserOp that
 *         tries to reach the account's own admin surface (uninstall the hook, raise the cap, mint
 *         more session keys) fails at execution, while a legitimate external call sails through the
 *         EntryPoint and is metered by the spending-cap hook. A session key is a PASSKEY: every
 *         "session" op below is signed the way a phone signs one (see test/utils/PasskeyHelper.sol),
 *         and the owner's ops are still plain ECDSA.
 * @dev Two layers of coverage:
 *      - Full ERC-4337 flow (EntryPoint.handleOps): the inner execution revert does NOT bubble out
 *        of handleOps (the EntryPoint absorbs it and emits UserOperationRevertReason), so those
 *        tests assert the admin state is UNCHANGED afterwards — which is the property that matters.
 *      - Direct EntryPoint-pranked execute() calls: prove the exact custom error the guard raises.
 */
contract SessionGuardTest is Test {
    /// @dev A deadline every {SessionHandler-addSession} call in this file can use: comfortably in
    ///      the future, comfortably inside MAX_SESSION_TTL. Recomputed per call so a test that warps
    ///      time still grants a live key.
    function _sessionDeadline() internal view returns (uint48) {
        return uint48(block.timestamp + 30 days);
    }

    SessionHandler wallet;
    SpendingLimitModule module;
    SHOracle oracle;
    SHTreasury treasury;
    SHRegistry registry;
    SHFactory factory;
    HelperConfig.NetworkConfig config;
    SendPackedUserOp sendPackedUserOp;
    ERC20Mock usdc;
    ERC20Mock dai;

    /// @dev Per-window USD cap (18 decimals) configured at wallet deployment.
    int256 constant DAILY_LIMIT = 5000e18;
    uint256 constant WINDOW = 1 days;

    /// @dev Anvil's default private key for config.account (the wallet owner on the local chain).
    uint256 constant ANVIL_OWNER_KEY = 0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80;

    using PasskeyHelper for PasskeyHelper.Passkey;

    address owner;
    /// @dev The wallet's authorized passkey, and a second device the tests add when they need one.
    PasskeyHelper.Passkey sessionKey;
    PasskeyHelper.Passkey secondKey;
    address kani = makeAddr("kani");
    address attacker = makeAddr("attacker");
    address bundler = makeAddr("bundler");

    function setUp() public {
        sessionKey = PasskeyHelper.create("sessionKey");
        secondKey = PasskeyHelper.create("secondKey");

        DeploySHProtocol deployer = new DeploySHProtocol();
        (factory, treasury, config, oracle) = deployer.run();
        registry = factory.REGISTRY();
        module = SpendingLimitModule(registry.spendingLimitModule());
        owner = config.account;

        usdc = ERC20Mock(config.usdc);
        dai = ERC20Mock(config.dai);

        address[] memory watched = new address[](2);
        watched[0] = address(usdc);
        watched[1] = address(dai);
        vm.prank(owner);
        wallet =
            SessionHandler(
                payable(factory.deployWallet(
                        DAILY_LIMIT, WINDOW, watched, true, bytes32(0), bytes32(0), 0, new address[](0),
                        SHFactory.Protection(0, 0, address(0))
                    ))
            );

        sendPackedUserOp = new SendPackedUserOp();

        vm.deal(address(wallet), 10 ether);
        usdc.mint(address(wallet), 10_000e6);
        dai.mint(address(wallet), 10_000e18);

        vm.prank(owner);
        wallet.addSession(sessionKey.qx, sessionKey.qy, _sessionDeadline());
    }

    /*//////////////////////////////////////////////////////////////
                       DEPLOY-TIME SESSION-KEY SEEDING
    //////////////////////////////////////////////////////////////*/

    /**
     * @notice The whole point of seeding the key in {SHFactory-deployWallet}: ONE owner-signed
     *         transaction produces a wallet a session key can immediately drive. Note there is no
     *         `addSession` call anywhere in this test -- setUp's wallet is untouched and this one is
     *         deployed fresh with the key already authorized.
     */
    function test_deployWallet_seededSessionKeyExecutesImmediately() public {
        address[] memory watched = new address[](1);
        watched[0] = address(usdc);

        vm.prank(kani);
        SessionHandler w = SessionHandler(
            payable(
                factory.deployWallet(
                    DAILY_LIMIT, WINDOW, watched, true, sessionKey.qx, sessionKey.qy, _sessionDeadline(), new address[](0),
                    SHFactory.Protection(0, 0, address(0))
                )
            )
        );

        assertTrue(w.isSessionActive(sessionKey.keyId()), "key should be authorized by deployWallet alone");

        vm.deal(address(w), 10 ether);
        usdc.mint(address(w), 1_000e6);

        (PackedUserOperation memory userOp,) = sendPackedUserOp.generateUnsignedUserOp(
            address(w), config, address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (attacker, 100e6)), _passkeyNonceKey()
        );
        // This wallet's owner is kani, so kani signs the payee's contact pass.
        (, uint256 kaniKey) = makeAddrAndKey("kani");
        userOp.callData = ContactPassHelper.attach(userOp.callData, address(w), kaniKey);
        userOp.signature = sessionKey.sign(IEntryPoint(config.entryPoint).getUserOpHash(userOp));
        _handleOps(userOp);

        assertEq(usdc.balanceOf(attacker), 100e6, "seeded session key could not spend");
    }

    /*//////////////////////////////////////////////////////////////
                                HELPERS
    //////////////////////////////////////////////////////////////*/

    /// @dev The nonce key every passkey op here uses. Its op deadline is later than any key's, so the
    ///      key's own deadline is the window; PasskeyValidationTest covers the op deadline itself.
    function _passkeyNonceKey() internal pure returns (uint192) {
        return PasskeyHelper.nonceKey(PasskeyHelper.LATEST_OP_DEADLINE, 0);
    }

    /// @dev A single-call UserOp from the wallet, signed by `key` as a passkey. Like Mitfah's app, it
    ///      carries an owner-signed contact pass for every payee it names (PayeeGuard).
    function _passkeyOp(PasskeyHelper.Passkey memory key, address dest, uint256 value, bytes memory data)
        internal
        view
        returns (PackedUserOperation memory userOp, bytes32 hash)
    {
        (userOp,) =
            sendPackedUserOp.generateUnsignedUserOp(address(wallet), config, dest, value, data, _passkeyNonceKey());
        userOp = _withContacts(userOp);
        hash = IEntryPoint(config.entryPoint).getUserOpHash(userOp);
        userOp.signature = key.sign(hash);
    }

    /// @dev The same as a batch.
    function _passkeyBatchOp(PasskeyHelper.Passkey memory key, Execution[] memory execs)
        internal
        view
        returns (PackedUserOperation memory userOp, bytes32 hash)
    {
        (userOp,) = sendPackedUserOp.generateUnsignedBatchUserOp(address(wallet), config, execs, _passkeyNonceKey());
        userOp = _withContacts(userOp);
        hash = IEntryPoint(config.entryPoint).getUserOpHash(userOp);
        userOp.signature = key.sign(hash);
    }

    /// @dev `userOp` with the owner's contact passes for every payee its callData names (unsigned).
    function _withContacts(PackedUserOperation memory userOp) internal view returns (PackedUserOperation memory) {
        userOp.callData = ContactPassHelper.attach(userOp.callData, address(wallet), ANVIL_OWNER_KEY);
        return userOp;
    }

    /// @dev An owner-signed (65-byte) UserOp paying through `data`, with contact passes, like a passkey's.
    function _ownerOp(address dest, uint256 value, bytes memory data) internal view returns (PackedUserOperation memory) {
        (PackedUserOperation memory userOp,,) =
            sendPackedUserOp.generateSignedUserOp(address(wallet), config, dest, value, data, owner, ANVIL_OWNER_KEY);
        return _resign(_withContacts(userOp), ANVIL_OWNER_KEY);
    }

    /// @dev execute(mode, executionCalldata) as the EntryPoint, with contact passes: what a passkey op
    ///      runs, without the UserOp around it. Reverts bubble up, so vm.expectRevert works on it.
    function _entryPointExecute(bytes32 mode, bytes memory executionCalldata) internal {
        bytes memory callData = ContactPassHelper.attach(
            abi.encodeCall(IERC7579Execution.execute, (mode, executionCalldata)), address(wallet), ANVIL_OWNER_KEY
        );
        vm.prank(config.entryPoint);
        (bool ok, bytes memory ret) = address(wallet).call(callData);
        if (!ok) {
            assembly {
                revert(add(ret, 32), mload(ret))
            }
        }
    }

    /// @dev Registers an app check that allows every call to `app` (past the registry's delay, then
    ///      back to now, re-stamping the feeds), so a mock contract can be called by a passkey.
    function _allowApp(address app) internal {
        uint256 start = vm.getBlockTimestamp();
        vm.startPrank(owner);
        treasury.proposeAppCheck(app, address(new OpenAppCheck(app)));
        vm.warp(start + registry.APP_CHECK_TIMELOCK());
        treasury.commitAppCheck(app);
        vm.stopPrank();
        vm.warp(start);
    }

    /// @dev Signs `userOp` again as `key` after its fields were changed (a passkey signs the op hash,
    ///      so any change to the op needs a fresh assertion).
    function _resignPasskey(PackedUserOperation memory userOp, PasskeyHelper.Passkey memory key)
        internal
        view
        returns (PackedUserOperation memory)
    {
        userOp.signature = key.sign(IEntryPoint(config.entryPoint).getUserOpHash(userOp));
        return userOp;
    }

    /// @dev Signs a single-call UserOp with the session key and submits it through the EntryPoint.
    function _sendSessionOp(address dest, bytes memory data) internal {
        (PackedUserOperation memory userOp,) = _passkeyOp(sessionKey, dest, 0, data);
        _handleOps(userOp);
    }

    /// @dev How many passkeys the wallet lists.
    function _keyCount() internal view returns (uint256) {
        (bytes32[] memory ids,) = wallet.getSessions();
        return ids.length;
    }

    function _handleOps(PackedUserOperation memory userOp) internal {
        PackedUserOperation[] memory ops = new PackedUserOperation[](1);
        ops[0] = userOp;
        // Two-arg prank: EntryPoint v0.9's nonReentrant requires tx.origin == msg.sender (EOA bundler).
        vm.prank(bundler, bundler);
        IEntryPoint(config.entryPoint).handleOps(ops, payable(bundler));
    }

    /// @dev Packs (dest, value, data) into ERC-7579 single-call executionCalldata.
    function _encodeSingle(address dest, uint256 value, bytes memory data) internal pure returns (bytes memory) {
        return abi.encodePacked(dest, value, data);
    }

    /*//////////////////////////////////////////////////////////////
              LEGIT SESSION FLOW (the guard must NOT interfere)
    //////////////////////////////////////////////////////////////*/

    /// @notice A session-key UserOp making a legitimate external call succeeds end-to-end through
    ///         the EntryPoint, and the spending-cap hook meters it.
    function test_sessionOp_legitTransfer_succeedsAndIsMetered() public {
        uint256 amount = 1000e6;
        int256 expectedUsd = oracle.getPrice(address(usdc), amount);

        _sendSessionOp(address(usdc), abi.encodeCall(ERC20Mock.transfer, (kani, amount)));

        assertEq(usdc.balanceOf(kani), amount, "transfer did not execute");
        assertEq(wallet.getConfig().spentInWindow, expectedUsd, "outflow not metered");
        assertEq(wallet.getRemainingBudget(), DAILY_LIMIT - expectedUsd, "remaining budget wrong");
    }

    /// @notice With native metering switched off, a passkey's op through the real EntryPoint sends
    ///         native worth more than the whole limit and nothing is charged: the exposure the owner
    ///         accepts by switching it off (THREAT_MODEL §3.2). Watched tokens stay capped as before.
    function test_sessionOp_nativeUnmetered_isFreeAndWatchedTokensStayCapped() public {
        vm.prank(owner);
        wallet.setNativeMetering(false, address(0));
        uint256 amount = 6 ether;
        assertGt(oracle.getPrice(address(0), amount), DAILY_LIMIT, "test mis-sized: must exceed the limit");

        (PackedUserOperation memory userOp,) = _passkeyOp(sessionKey, kani, amount, "");
        _handleOps(userOp);

        assertEq(kani.balance, amount, "the native send did not execute");
        assertEq(wallet.getConfig().spentInWindow, 0, "native was charged while unmetered");
        assertEq(wallet.getRemainingBudget(), DAILY_LIMIT);

        // A watched token past the limit is still refused. handleOps absorbs the inner revert, so the
        // proof is that nothing moved.
        _sendSessionOp(address(usdc), abi.encodeCall(ERC20Mock.transfer, (kani, 6000e6)));
        assertEq(usdc.balanceOf(kani), 0, "a watched token left past the limit");
        assertEq(wallet.getConfig().spentInWindow, 0);
    }

    /// @notice The same op on the wallet as deployed, with native metered, is refused: 6 ETH is over
    ///         the limit. Without this the test above would pass even if the switch did nothing.
    function test_sessionOp_nativeMetered_isRefusedPastTheLimit() public {
        uint256 amount = 6 ether;
        assertGt(oracle.getPrice(address(0), amount), DAILY_LIMIT, "test mis-sized: must exceed the limit");
        (PackedUserOperation memory userOp,) = _passkeyOp(sessionKey, kani, amount, "");
        _handleOps(userOp);

        assertEq(kani.balance, 0, "native left past the limit");
        assertEq(wallet.getConfig().spentInWindow, 0);
    }

    /// @notice An owner-signed UserOp through the EntryPoint also validates (owner is always an
    ///         authorized signer) and executes external calls fine.
    function test_ownerSignedOp_legitTransfer_succeeds() public {
        PackedUserOperation memory userOp = _ownerOp(address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 500e6)));
        _handleOps(userOp);
        assertEq(usdc.balanceOf(kani), 500e6, "owner-signed transfer did not execute");
    }

    /// @notice The spending cap belongs to the WALLET: two devices spend from one allowance, so a
    ///         second key never means more spending.
    function test_twoKeys_shareOneSpendingCap() public {
        vm.prank(owner);
        wallet.addSession(secondKey.qx, secondKey.qy, _sessionDeadline());
        uint256 amount = 3000e6; // $3000 of the $5000 window, per transfer
        int256 oneTransferUsd = oracle.getPrice(address(usdc), amount);

        (PackedUserOperation memory first,) =
            _passkeyOp(sessionKey, address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, amount)));
        _handleOps(first);
        assertEq(usdc.balanceOf(kani), amount, "the first device's transfer fits");

        // The window has $2000 left, whichever device asks. handleOps absorbs the inner revert, so
        // the state is what proves it (see this file's rule for swallowed failures).
        (PackedUserOperation memory second,) =
            _passkeyOp(secondKey, address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, amount)));
        _handleOps(second);

        assertEq(usdc.balanceOf(kani), amount, "the second device spent past the shared cap");
        assertEq(wallet.getConfig().spentInWindow, oneTransferUsd, "the window counts both devices as one");
    }

    /*//////////////////////////////////////////////////////////////
        ADMIN-SURFACE ESCALATION ATTEMPTS (must fail, state intact)
    //////////////////////////////////////////////////////////////*/

    /// @notice A session key must not be able to uninstall the spending-cap hook via a self-call.
    ///         The inner execution reverts inside the EntryPoint; the hook stays installed.
    function test_sessionOp_cannotUninstallHook() public {
        bytes memory data = abi.encodeCall(SessionHandler.uninstallModule, (MODULE_TYPE_HOOK, address(module), ""));

        _sendSessionOp(address(wallet), data);

        assertTrue(
            wallet.isModuleInstalled(MODULE_TYPE_HOOK, address(module), ""), "hook was uninstalled by a session key"
        );
        assertTrue(module.getConfig(address(wallet)).installed, "module config was wiped");
    }

    /// @notice A session key must not be able to raise its own cap by calling the module directly.
    function test_sessionOp_cannotRaiseOwnCap() public {
        bytes memory data = abi.encodeCall(SpendingLimitModule.setDailyLimit, (int256(1_000_000_000e18)));

        _sendSessionOp(address(module), data);

        assertEq(wallet.getConfig().dailyLimitUsd, DAILY_LIMIT, "session key raised its own cap");
    }

    /// @notice The same for a cap in a token's own units: a session key can neither raise one nor remove
    ///         one, whether it aims at the module or at the wallet's passthroughs.
    function test_sessionOp_cannotChangeATokenCap() public {
        ERC20Mock token = new ERC20Mock("No Feed", "NOF", 18);
        vm.prank(owner);
        wallet.setTokenCap(address(token), 1e18);

        _sendSessionOp(address(module), abi.encodeCall(SpendingLimitModule.setTokenCap, (address(token), 1e30)));
        _sendSessionOp(address(module), abi.encodeCall(SpendingLimitModule.removeTokenCap, (address(token))));
        _sendSessionOp(address(wallet), abi.encodeCall(SessionHandler.setTokenCap, (address(token), 1e30)));
        _sendSessionOp(address(wallet), abi.encodeCall(SessionHandler.removeTokenCap, (address(token))));

        (bool capped, uint256 limit,) = wallet.getTokenCap(address(token));
        assertTrue(capped, "session key removed a token cap");
        assertEq(limit, 1e18, "session key changed a token cap");
    }

    /// @notice A session key is held to a token's cap like anyone else, and its op fails whole.
    function test_sessionOp_isHeldToATokenCap() public {
        ERC20Mock token = new ERC20Mock("No Feed", "NOF", 18);
        token.mint(address(wallet), 1000e18);
        vm.prank(owner);
        wallet.setTokenCap(address(token), 100e18);

        _sendSessionOp(address(token), abi.encodeCall(ERC20Mock.transfer, (makeAddr("anywhere"), 101e18)));
        assertEq(token.balanceOf(address(wallet)), 1000e18, "session key went past a token cap");

        _sendSessionOp(address(token), abi.encodeCall(ERC20Mock.transfer, (makeAddr("anywhere"), 100e18)));
        assertEq(token.balanceOf(address(wallet)), 900e18, "session key couldn't spend within a token cap");
    }

    /// @notice A session key must not be able to authorize more session keys via a self-call.
    function test_sessionOp_cannotMintMoreSessionKeys() public {
        _sendSessionOp(
            address(wallet), abi.encodeCall(SessionHandler.addSession, (secondKey.qx, secondKey.qy, _sessionDeadline()))
        );

        assertEq(_keyCount(), 1, "session key minted another session key");
        assertFalse(wallet.isSessionActive(secondKey.keyId()), "the new key became active");
        assertTrue(wallet.isSessionActive(sessionKey.keyId()), "the original key was disturbed");
    }

    /// @notice Nor can a key revoke the owner's OTHER devices, or itself: the whole key list is the
    ///         owner's. A compromised phone must not be able to lock the user's laptop out.
    function test_sessionOp_cannotRevokeKeys() public {
        vm.prank(owner);
        wallet.addSession(secondKey.qx, secondKey.qy, _sessionDeadline());

        _sendSessionOp(address(wallet), abi.encodeCall(SessionHandler.removeSession, (secondKey.keyId())));
        _sendSessionOp(address(wallet), abi.encodeCall(SessionHandler.removeAllSessions, ()));

        assertEq(_keyCount(), 2, "a session key edited the key list");
        assertTrue(wallet.isSessionActive(sessionKey.keyId()) && wallet.isSessionActive(secondKey.keyId()));
    }

    /// @notice A batch hiding one restricted sub-call among legit ones must revert ATOMICALLY:
    ///         neither the transfer nor the cap change may land.
    function test_sessionOp_batchWithRestrictedTarget_revertsAtomically() public {
        Execution[] memory execs = new Execution[](2);
        execs[0] =
            Execution({target: address(usdc), value: 0, callData: abi.encodeCall(ERC20Mock.transfer, (kani, 100e6))});
        execs[1] = Execution({
            target: address(module),
            value: 0,
            callData: abi.encodeCall(SpendingLimitModule.setDailyLimit, (int256(1_000_000_000e18)))
        });

        (PackedUserOperation memory userOp,) = _passkeyBatchOp(sessionKey, execs);
        _handleOps(userOp);

        assertEq(usdc.balanceOf(kani), 0, "batch partially executed despite restricted target");
        assertEq(wallet.getConfig().dailyLimitUsd, DAILY_LIMIT, "cap changed through batch smuggling");
    }

    /*//////////////////////////////////////////////////////////////
              EXACT GUARD ERRORS (direct EntryPoint-pranked calls)
    //////////////////////////////////////////////////////////////*/

    /// @notice The guard reverts with SessionRestrictedTarget(module) when a non-owner execution
    ///         targets the spending-limit module.
    function test_guard_revertsOnModuleTarget() public {
        bytes memory executionCalldata =
            _encodeSingle(address(module), 0, abi.encodeCall(SpendingLimitModule.setDailyLimit, (int256(1e18))));

        vm.prank(config.entryPoint);
        vm.expectRevert(
            abi.encodeWithSelector(SessionHandler.SessionHandler_SessionRestrictedTarget.selector, address(module))
        );
        wallet.execute(bytes32(0), executionCalldata);
    }

    /// @notice The guard reverts with SessionRestrictedTarget(account) when a non-owner execution
    ///         targets the account itself.
    function test_guard_revertsOnSelfTarget() public {
        bytes memory executionCalldata = _encodeSingle(
            address(wallet), 0, abi.encodeCall(SessionHandler.addSession, (secondKey.qx, secondKey.qy, _sessionDeadline()))
        );

        vm.prank(config.entryPoint);
        vm.expectRevert(
            abi.encodeWithSelector(SessionHandler.SessionHandler_SessionRestrictedTarget.selector, address(wallet))
        );
        wallet.execute(bytes32(0), executionCalldata);
    }

    /// @notice The guard rejects delegatecall mode outright for non-owner executions.
    function test_guard_revertsOnDelegatecall() public {
        // Delegate executionCalldata layout: target ++ data (no value field).
        bytes memory executionCalldata =
            abi.encodePacked(address(usdc), abi.encodeCall(ERC20Mock.transfer, (kani, 1e6)));
        bytes32 delegatecallMode = bytes32(uint256(0xff) << 248); // CALLTYPE_DELEGATECALL in top byte

        vm.prank(config.entryPoint);
        vm.expectRevert(SessionHandler.SessionHandler_SessionDelegateCallForbidden.selector);
        wallet.execute(delegatecallMode, executionCalldata);
    }

    /*//////////////////////////////////////////////////////////////
                               OWNER PATH
    //////////////////////////////////////////////////////////////*/

    /// @notice The module's own admin guard blocks reconfiguration through execute() for EVERYONE,
    ///         owner included: preCheck sees msg.sender == the account whether the owner called
    ///         execute() directly or a session key drove it through the EntryPoint, so it cannot
    ///         tell the two apart and refuses both. This is by design — the owner has no reason to
    ///         reach the module through execute() when the direct passthroughs exist (see
    ///         {test_ownerPassthroughs_unaffected}), so nothing legitimate is lost.
    /// @dev SessionHandler's own {_guardSessionExecution} is still skipped for the owner (it would
    ///      raise SessionRestrictedTarget instead); the error asserted here proves the revert comes
    ///      from the module's hook, one layer deeper.
    function test_ownerExecute_blockedByModuleAdminGuard() public {
        bytes memory executionCalldata =
            _encodeSingle(address(module), 0, abi.encodeCall(SpendingLimitModule.setDailyLimit, (int256(7000e18))));

        vm.prank(owner);
        vm.expectRevert(SpendingLimitModule.SpendingLimitModule_AdminExecution.selector);
        wallet.execute(bytes32(0), executionCalldata);

        assertEq(wallet.getConfig().dailyLimitUsd, DAILY_LIMIT, "cap changed despite the admin guard");
    }

    /// @notice The same block applies when the module setter is buried in a BATCH alongside
    ///         otherwise-innocent calls — the guard scans every sub-call, not just the first.
    function test_ownerExecuteBatch_blockedByModuleAdminGuard() public {
        Execution[] memory execs = new Execution[](2);
        execs[0] =
            Execution({target: address(usdc), value: 0, callData: abi.encodeCall(ERC20Mock.transfer, (kani, 1e6))});
        execs[1] = Execution({
            target: address(module),
            value: 0,
            callData: abi.encodeCall(SpendingLimitModule.setDailyLimit, (int256(7000e18)))
        });

        vm.prank(owner);
        vm.expectRevert(SpendingLimitModule.SpendingLimitModule_AdminExecution.selector);
        wallet.execute(bytes32(uint256(0x01) << 248), ERC7579Utils.encodeBatch(execs));

        assertEq(wallet.getConfig().dailyLimitUsd, DAILY_LIMIT, "cap changed despite the admin guard");
        assertEq(usdc.balanceOf(kani), 0, "batch was not reverted atomically");
    }

    /// @notice The owner's passthroughs remain the normal admin path and are untouched by the guard.
    function test_ownerPassthroughs_unaffected() public {
        vm.startPrank(owner);
        wallet.setDailyLimit(1234e18);
        wallet.removeAllSessions();
        vm.stopPrank();

        assertEq(wallet.getConfig().dailyLimitUsd, int256(1234e18));
        assertFalse(wallet.isSessionActive(sessionKey.keyId()));
    }

    /*//////////////////////////////////////////////////////////////
                         SIGNER AUTHORIZATION
    //////////////////////////////////////////////////////////////*/

    /// @notice A UserOp signed by a never-authorized signer fails validation (AA24) before execution:
    ///         a stranger's ECDSA key (a session key is no longer an Ethereum address, so only the
    ///         owner's counts) and a passkey the wallet has never heard of.
    function test_unknownSigner_failsValidation() public {
        (address rando, uint256 randoPk) = makeAddrAndKey("rando");
        (PackedUserOperation memory userOp,,) = sendPackedUserOp.generateSignedUserOp(
            address(wallet), config, address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 1e6)), rando, randoPk
        );

        PackedUserOperation[] memory ops = new PackedUserOperation[](1);
        ops[0] = userOp;
        vm.prank(bundler, bundler);
        vm.expectRevert(abi.encodeWithSelector(IEntryPoint.FailedOp.selector, 0, "AA24 signature error"));
        IEntryPoint(config.entryPoint).handleOps(ops, payable(bundler));

        (userOp,) = _passkeyOp(secondKey, address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 1e6)));
        ops[0] = userOp;
        vm.prank(bundler, bundler);
        vm.expectRevert(abi.encodeWithSelector(IEntryPoint.FailedOp.selector, 0, "AA24 signature error"));
        IEntryPoint(config.entryPoint).handleOps(ops, payable(bundler));
        assertEq(usdc.balanceOf(kani), 0);
    }

    /*//////////////////////////////////////////////////////////////
                        SESSION-KEY EXPIRY (AA22)
    //////////////////////////////////////////////////////////////*/

    /// @dev Re-stamps every mock feed at its current answer. A warp far enough to expire a session
    ///      key is also far past every heartbeat, and a stale feed reverts the op inside the hook's
    ///      postCheck -- which would make these tests pass or fail for the wrong reason.
    function _refreshFeeds() internal {
        MockV3Aggregator(config.usdcUsdPriceFeed).updateAnswer(
            MockV3Aggregator(config.usdcUsdPriceFeed).latestAnswer()
        );
        MockV3Aggregator(config.daiUsdPriceFeed).updateAnswer(
            MockV3Aggregator(config.daiUsdPriceFeed).latestAnswer()
        );
        MockV3Aggregator(config.ethUsdPriceFeed).updateAnswer(
            MockV3Aggregator(config.ethUsdPriceFeed).latestAnswer()
        );
    }

    /// @dev Warps to `to` and re-stamps the feeds, so only the session key's deadline has moved.
    function _warpTo(uint256 to) internal {
        vm.warp(to);
        _refreshFeeds();
    }

    /// @dev Builds a transfer op signed by `sessionKey` and expects handleOps to fail with `reason`.
    function _expectSessionOpFailsWith(bytes memory reason) internal {
        (PackedUserOperation memory userOp,) =
            _passkeyOp(sessionKey, address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 1e6)));

        PackedUserOperation[] memory ops = new PackedUserOperation[](1);
        ops[0] = userOp;
        vm.prank(bundler, bundler);
        vm.expectRevert(reason);
        IEntryPoint(config.entryPoint).handleOps(ops, payable(bundler));
    }

    /**
     * @notice Once past its deadline a session key is refused by the EntryPoint with AA22, NOT AA24.
     *         The distinction is the point of returning a validity window instead of checking the
     *         clock inside validation: the signature was fine, the grant ran out, and the bot's
     *         revert decoding can tell the user which it was.
     */
    function test_expiredSessionKey_failsWithAA22() public {
        _sendSessionOp(address(usdc), abi.encodeCall(ERC20Mock.transfer, (kani, 1e6)));

        _warpTo(uint256(wallet.sessionValidUntil(sessionKey.keyId())) + 1);

        _expectSessionOpFailsWith(
            abi.encodeWithSelector(IEntryPoint.FailedOp.selector, 0, "AA22 expired or not due")
        );
    }

    /// @notice The key is still accepted in the second that equals its deadline, matching the
    ///         EntryPoint's own `block.timestamp > validUntil` comparison and {isSessionActive}.
    function test_sessionKey_validInTheDeadlineSecond() public {
        _warpTo(uint256(wallet.sessionValidUntil(sessionKey.keyId())));
        assertTrue(wallet.isSessionActive(sessionKey.keyId()), "view disagrees with the chain at the boundary");

        uint256 before = usdc.balanceOf(kani);
        _sendSessionOp(address(usdc), abi.encodeCall(ERC20Mock.transfer, (kani, 1e6)));
        assertEq(usdc.balanceOf(kani), before + 1e6, "op rejected in the deadline second");
    }

    /// @notice Renewing the key after it lapsed brings it straight back -- no new key needed.
    function test_expiredSessionKey_worksAgainAfterRenewal() public {
        _warpTo(uint256(wallet.sessionValidUntil(sessionKey.keyId())) + 1);
        _expectSessionOpFailsWith(
            abi.encodeWithSelector(IEntryPoint.FailedOp.selector, 0, "AA22 expired or not due")
        );

        vm.prank(owner);
        wallet.addSession(sessionKey.qx, sessionKey.qy, _sessionDeadline());

        uint256 before = usdc.balanceOf(kani);
        _sendSessionOp(address(usdc), abi.encodeCall(ERC20Mock.transfer, (kani, 1e6)));
        assertEq(usdc.balanceOf(kani), before + 1e6, "renewed key still refused");
    }

    /// @notice Adding a second device evicts nothing: both keep working, each with its own deadline.
    ///         (A wallet used to hold one key, and granting another replaced it.)
    function test_secondKey_doesNotEvictTheFirst() public {
        vm.prank(owner);
        wallet.addSession(secondKey.qx, secondKey.qy, _sessionDeadline());

        uint256 before = usdc.balanceOf(kani);
        (PackedUserOperation memory first,) =
            _passkeyOp(sessionKey, address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 1e6)));
        _handleOps(first);
        (PackedUserOperation memory second,) =
            _passkeyOp(secondKey, address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 2e6)));
        _handleOps(second);

        assertEq(usdc.balanceOf(kani), before + 3e6, "one of the two devices could not act");
    }

    /// @notice One device expiring or being revoked leaves the other working.
    function test_oneKeyRevoked_theOtherKeepsWorking() public {
        vm.startPrank(owner);
        wallet.addSession(secondKey.qx, secondKey.qy, _sessionDeadline());
        wallet.removeSession(sessionKey.keyId());
        vm.stopPrank();

        _expectSessionOpFailsWith(abi.encodeWithSelector(IEntryPoint.FailedOp.selector, 0, "AA24 signature error"));

        (PackedUserOperation memory second,) =
            _passkeyOp(secondKey, address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 1e6)));
        _handleOps(second);
        assertEq(usdc.balanceOf(kani), 1e6);
    }

    /**
     * @notice The owner carries NO validity window: an owner-signed UserOp still runs after the
     *         session key has expired. The wallet must never become unusable to its owner because
     *         a delegated key ran out.
     */
    function test_ownerOp_unaffectedByExpiry() public {
        _warpTo(uint256(wallet.sessionValidUntil(sessionKey.keyId())) + 365 days);

        PackedUserOperation memory userOp = _ownerOp(address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 1e6)));

        uint256 before = usdc.balanceOf(kani);
        _handleOps(userOp);
        assertEq(usdc.balanceOf(kani), before + 1e6, "owner op blocked by the session key's expiry");
    }

    /// @notice After removeSession, a previously working session key fails validation (AA24).
    function test_removedSessionKey_failsValidation() public {
        vm.prank(owner);
        wallet.removeSession(sessionKey.keyId());

        (PackedUserOperation memory userOp,) =
            _passkeyOp(sessionKey, address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 1e6)));

        PackedUserOperation[] memory ops = new PackedUserOperation[](1);
        ops[0] = userOp;
        vm.prank(bundler, bundler);
        vm.expectRevert(abi.encodeWithSelector(IEntryPoint.FailedOp.selector, 0, "AA24 signature error"));
        IEntryPoint(config.entryPoint).handleOps(ops, payable(bundler));
    }

    /*//////////////////////////////////////////////////////////////
          GAS AS AN UNMETERED VALUE PATH (THREAT_MODEL §3.12)
    //////////////////////////////////////////////////////////////*/

    /// @dev Re-signs a UserOp with an ECDSA key (the owner's, or a stranger's) after its fields have
    ///      been mutated, so the EntryPoint hash still matches. Mirrors SendPackedUserOp's
    ///      EIP-191-over-userOpHash scheme; a passkey re-signs with {_resignPasskey}.
    function _resign(PackedUserOperation memory userOp, uint256 pk) internal view returns (PackedUserOperation memory) {
        bytes32 digest = MessageHashUtils.toEthSignedMessageHash(IEntryPoint(config.entryPoint).getUserOpHash(userOp));
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(pk, digest);
        userOp.signature = abi.encodePacked(r, s, v);
        return userOp;
    }

    /// @dev A legitimate session op, with its gas fees rewritten to `feePerGas` on both halves of
    ///      `gasFees` (so the packing order cannot affect the result) and re-signed.
    function _inflatedGasOp(uint128 feePerGas) internal view returns (PackedUserOperation memory userOp) {
        (userOp,) = _passkeyOp(sessionKey, address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 1e6)));
        userOp.gasFees = bytes32(uint256(feePerGas) << 128 | uint256(feePerGas));
        return _resignPasskey(userOp, sessionKey);
    }

    /// @dev The account-abstraction and OpenZeppelin PackedUserOperation structs are field-identical
    ///      but distinct Solidity types; SessionHandler's validateUserOp takes OZ's.
    function _toOz(PackedUserOperation memory op) internal pure returns (OZPackedUserOperation memory) {
        return OZPackedUserOperation({
            sender: op.sender,
            nonce: op.nonce,
            initCode: op.initCode,
            callData: op.callData,
            accountGasLimits: op.accountGasLimits,
            preVerificationGas: op.preVerificationGas,
            gasFees: op.gasFees,
            paymasterAndData: op.paymasterAndData,
            signature: op.signature
        });
    }

    /// @dev The gas cost SessionHandler prices a UserOp at: (verification + call + preVerification)
    ///      gas limits multiplied by maxFeePerGas.
    function _expectedCost(PackedUserOperation memory userOp) internal pure returns (uint256) {
        uint256 verificationGasLimit = uint256(userOp.accountGasLimits) >> 128;
        uint256 callGasLimit = uint128(uint256(userOp.accountGasLimits));
        uint256 maxFeePerGas = uint128(uint256(userOp.gasFees));
        return (verificationGasLimit + callGasLimit + userOp.preVerificationGas) * maxFeePerGas;
    }

    /// @notice A UserOp whose own gas parameters price it above the ceiling fails validation, so a
    ///         session key cannot have the account pay unbounded "gas" to a bundler it controls.
    function test_validateUserOp_rejectsOpPricedAboveCeiling() public {
        PackedUserOperation memory userOp = _inflatedGasOp(1e12); // 1000 gwei
        uint256 cost = _expectedCost(userOp);
        uint256 ceiling = wallet.maxOpGasCost(); // read BEFORE the prank, which only lasts one call
        assertGt(cost, ceiling, "fixture should exceed the ceiling");

        vm.prank(config.entryPoint);
        vm.expectRevert(abi.encodeWithSelector(SessionHandler.SessionHandler_OpGasCostTooHigh.selector, cost, ceiling));
        wallet.validateUserOp(_toOz(userOp), bytes32(0), 0);
    }

    /// @notice THE DEPOSIT BYPASS: bounding only the prefund top-up is not enough. The EntryPoint
    ///         debits the FULL requiredPrefund from the account's deposit and asks for a top-up of
    ///         `requiredPrefund - deposit`, so a wallet already carrying a deposit is billed with
    ///         `missingAccountFunds == 0`. The ceiling must therefore price the op itself.
    function test_validateUserOp_ceilingBindsEvenWhenDepositCoversTheOp() public {
        // Wallet holds a deposit big enough that the EntryPoint would ask for no top-up at all.
        IEntryPoint(config.entryPoint).depositTo{value: 60 ether}(address(wallet));
        assertGt(IEntryPoint(config.entryPoint).balanceOf(address(wallet)), 0);

        PackedUserOperation memory userOp = _inflatedGasOp(1e12);
        uint256 cost = _expectedCost(userOp);
        uint256 ceiling = wallet.maxOpGasCost();

        // missingAccountFunds == 0 — the path a top-up-only bound would wave straight through.
        vm.prank(config.entryPoint);
        vm.expectRevert(abi.encodeWithSelector(SessionHandler.SessionHandler_OpGasCostTooHigh.selector, cost, ceiling));
        wallet.validateUserOp(_toOz(userOp), bytes32(0), 0);
    }

    /// @notice `validateUserOp` is also reachable in the EXECUTION phase (the EntryPoint forwards a
    ///         UserOp's callData to the account with msg.sender == EntryPoint), where BOTH the op
    ///         struct and `missingAccountFunds` are caller-chosen. The prefund bound is what stops
    ///         the account emptying its balance into its EntryPoint deposit. Note the signature is
    ///         never even checked here: _validateUserOp RETURNS failure rather than reverting.
    function test_payPrefund_rejectsOversizedPrefundRequest() public {
        (PackedUserOperation memory userOp,) =
            _passkeyOp(sessionKey, address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 1e6)));

        uint256 balanceBefore = address(wallet).balance;
        uint256 ceiling = wallet.maxOpGasCost();
        vm.prank(config.entryPoint);
        vm.expectRevert(abi.encodeWithSelector(SessionHandler.SessionHandler_PrefundTooHigh.selector, 5 ether, ceiling));
        wallet.validateUserOp(_toOz(userOp), bytes32(0), 5 ether);
        assertEq(address(wallet).balance, balanceBefore, "no ETH should have moved");
    }

    /// @notice A prefund within the ceiling is still paid, so ordinary bundling is unaffected.
    function test_payPrefund_allowsPrefundWithinCeiling() public {
        (PackedUserOperation memory userOp,) =
            _passkeyOp(sessionKey, address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 1e6)));

        uint256 balanceBefore = address(wallet).balance;
        vm.prank(config.entryPoint);
        wallet.validateUserOp(_toOz(userOp), bytes32(0), 0.01 ether);
        assertEq(address(wallet).balance, balanceBefore - 0.01 ether, "prefund not paid");
    }

    /// @notice A paused wallet fails in VALIDATION, so it never reaches _payPrefund and pays nothing.
    function test_validateUserOp_pausedWalletPaysNothing() public {
        vm.prank(owner);
        wallet.pause();

        (PackedUserOperation memory userOp,) =
            _passkeyOp(sessionKey, address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 1e6)));

        uint256 balanceBefore = address(wallet).balance;
        vm.prank(config.entryPoint);
        vm.expectRevert(Pausable.EnforcedPause.selector);
        wallet.validateUserOp(_toOz(userOp), bytes32(0), 0.01 ether);
        assertEq(address(wallet).balance, balanceBefore, "paused wallet must not pay prefund");
    }

    function test_setMaxOpGasCost_ownerOnlyAndNonZero() public {
        vm.prank(attacker);
        vm.expectRevert();
        wallet.setMaxOpGasCost(1 ether);

        vm.prank(owner);
        vm.expectRevert(SessionHandler.SessionHandler_InvalidMaxOpGasCost.selector);
        wallet.setMaxOpGasCost(0);

        vm.prank(owner);
        wallet.setMaxOpGasCost(1 ether);
        assertEq(wallet.maxOpGasCost(), 1 ether);
    }

    /// @notice {maxOpGasCost} is a uint80 (so it packs beside `_paused`): the setter must refuse a
    ///         value that does not fit rather than silently truncate it, and still accept the largest
    ///         value that does.
    function test_setMaxOpGasCost_rejectsValuesAboveUint80() public {
        uint256 limit = type(uint80).max;

        vm.prank(owner);
        vm.expectRevert(
            abi.encodeWithSelector(SessionHandler.SessionHandler_MaxOpGasCostTooHigh.selector, limit + 1, limit)
        );
        wallet.setMaxOpGasCost(limit + 1);

        vm.prank(owner);
        wallet.setMaxOpGasCost(limit);
        assertEq(wallet.maxOpGasCost(), limit);
    }

    /// @notice MaxOpGasCostUpdated must report the PREVIOUS ceiling as oldMax, not the new one.
    /// @dev Regression test: the emit ran after the assignment, so both arguments carried the new
    ///      value and the old ceiling was unrecoverable by anything indexing the event.
    function test_setMaxOpGasCost_emitsPreviousValueAsOldMax() public {
        vm.prank(owner);
        wallet.setMaxOpGasCost(1 ether);

        vm.expectEmit(true, true, true, true, address(wallet));
        emit SessionHandler.MaxOpGasCostUpdated(1 ether, 2 ether);

        vm.prank(owner);
        wallet.setMaxOpGasCost(2 ether);
    }

    /*//////////////////////////////////////////////////////////////
            GAS BUDGET ACROSS OPS (THREAT_MODEL §3.12)
    //////////////////////////////////////////////////////////////*/

    /// @dev `count` session-key ops with consecutive nonces, each priced at just under `perOp` wei,
    ///      signed and ready to go in ONE handleOps -- the bundle a stolen key would build.
    function _pricedSessionOps(uint256 count, uint256 perOp) internal view returns (PackedUserOperation[] memory ops) {
        ops = new PackedUserOperation[](count);
        for (uint256 i = 0; i < count; i++) {
            (PackedUserOperation memory op,) =
                _passkeyOp(sessionKey, address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 1e6)));
            op.nonce += i;
            uint256 fee = perOp / (_expectedCost(op) / uint128(uint256(op.gasFees)));
            op.gasFees = bytes32(fee << 128 | fee);
            ops[i] = _resignPasskey(op, sessionKey);
        }
    }

    /// @dev Has the EntryPoint validate an ECDSA-signed op directly with `missingAccountFunds` of
    ///      `amount`, signed by `signer` (the owner) -- how the per-window charge is driven without
    ///      running the op.
    function _validateDirectly(address signer, uint256 signerKey, uint256 amount) internal {
        (PackedUserOperation memory op, bytes32 hash,) = sendPackedUserOp.generateSignedUserOp(
            address(wallet), config, address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 1e6)), signer, signerKey
        );
        vm.prank(config.entryPoint);
        wallet.validateUserOp(_toOz(op), hash, amount);
    }

    /// @dev The same for an op signed by the passkey `key`.
    function _validatePasskeyDirectly(PasskeyHelper.Passkey memory key, uint256 amount) internal {
        (PackedUserOperation memory op, bytes32 hash) =
            _passkeyOp(key, address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 1e6)));
        vm.prank(config.entryPoint);
        wallet.validateUserOp(_toOz(op), hash, amount);
    }

    function test_gasCeilings_startAtTheChainsDefaults() public view {
        assertEq(wallet.maxOpGasCost(), config.maxOpGasCost);
        assertEq(wallet.sessionGasBudget(), config.sessionGasBudget);
        assertEq(wallet.DEFAULT_MAX_OP_GAS_COST(), config.maxOpGasCost);
        assertEq(wallet.DEFAULT_SESSION_GAS_BUDGET(), config.sessionGasBudget);
        assertEq(wallet.sessionGasRemaining(), config.sessionGasBudget);
    }

    function test_gasCeilings_zeroIsRefusedAtDeploy() public {
        address guard = factory.OWNER_GUARD(); // read before expectRevert, which would catch it
        vm.expectRevert(SessionHandler.SessionHandler_InvalidGasCeilings.selector);
        new SHFactory(
            address(this), address(registry), SessionHandler.GasCeilings({maxOpGasCost: 0, sessionGasBudget: 1 ether}), guard
        );
        vm.expectRevert(SessionHandler.SessionHandler_InvalidGasCeilings.selector);
        new SHFactory(
            address(this), address(registry), SessionHandler.GasCeilings({maxOpGasCost: 1 ether, sessionGasBudget: 0}), guard
        );
    }

    /// @notice THE MULTI-OP DRAIN, refused. A stolen key that runs its own bundler packs many ops
    ///         into one handleOps, each priced just under maxOpGasCost, and collects their gas as the
    ///         beneficiary. The per-op ceiling passes every one of them; the budget refuses the op
    ///         that would take the window past it, and the whole bundle reverts with it.
    function test_sessionGasBudget_refusesTheOpThatWouldPassIt() public {
        uint256 perOp = wallet.maxOpGasCost() * 9 / 10;
        uint256 budget = wallet.sessionGasBudget();
        uint256 fits = budget / perOp;
        PackedUserOperation[] memory ops = _pricedSessionOps(fits + 1, perOp);
        // With no deposit to draw on, the EntryPoint asks each op for its whole price.
        uint256 price = _expectedCost(ops[0]);
        uint256 bundlerBefore = bundler.balance;

        vm.prank(bundler, bundler);
        vm.expectRevert(
            abi.encodeWithSelector(
                IEntryPoint.FailedOpWithRevert.selector,
                fits,
                "AA23 reverted",
                abi.encodeWithSelector(
                    SessionHandler.SessionHandler_SessionGasBudgetExceeded.selector, price * (fits + 1), budget
                )
            )
        );
        IEntryPoint(config.entryPoint).handleOps(ops, payable(bundler));
        assertEq(bundler.balance, bundlerBefore, "the bundler collected nothing");
    }

    /// @notice The same bundle, one op shorter, goes through: the budget bounds what the ops pay,
    ///         so a bundler running them collects at most that.
    function test_sessionGasBudget_letsOpsThroughUpToIt() public {
        uint256 perOp = wallet.maxOpGasCost() * 9 / 10;
        uint256 budget = wallet.sessionGasBudget();
        uint256 fits = budget / perOp;
        PackedUserOperation[] memory ops = _pricedSessionOps(fits, perOp);
        uint256 bundlerBefore = bundler.balance;

        vm.prank(bundler, bundler);
        IEntryPoint(config.entryPoint).handleOps(ops, payable(bundler));

        assertEq(usdc.balanceOf(kani), fits * 1e6, "every op ran");
        assertEq(wallet.sessionGasSpent(), fits * _expectedCost(ops[0]), "each op's top-up was charged");
        assertLe(bundler.balance - bundlerBefore, budget, "the bundler collected no more than the budget");
    }

    function test_sessionGasBudget_refillsWhenTheWindowEnds() public {
        uint256 perCall = wallet.maxOpGasCost();
        uint256 budget = wallet.sessionGasBudget();
        uint256 calls = budget / perCall;
        for (uint256 i = 0; i < calls; i++) {
            _validatePasskeyDirectly(sessionKey, perCall);
        }
        assertEq(wallet.sessionGasRemaining(), budget - calls * perCall);

        (PackedUserOperation memory op, bytes32 hash) =
            _passkeyOp(sessionKey, address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 1e6)));
        vm.prank(config.entryPoint);
        vm.expectRevert(
            abi.encodeWithSelector(
                SessionHandler.SessionHandler_SessionGasBudgetExceeded.selector, (calls + 1) * perCall, budget
            )
        );
        wallet.validateUserOp(_toOz(op), hash, perCall);

        vm.warp(block.timestamp + wallet.SESSION_GAS_WINDOW());
        assertEq(wallet.sessionGasRemaining(), budget, "a new window starts full");
        _validatePasskeyDirectly(sessionKey, perCall);
        assertEq(wallet.sessionGasSpent(), perCall);
        assertEq(wallet.sessionGasWindowStart(), block.timestamp);
    }

    /// @notice An op that fails its signature check is charged too: everything the owner did not
    ///         sign counts, so a forged op can't move value into the deposit for free.
    function test_sessionGasBudget_chargesEveryOpTheOwnerDidNotSign() public {
        (, uint256 strangerKey) = makeAddrAndKey("stranger");
        (PackedUserOperation memory op,) =
            _passkeyOp(sessionKey, address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 1e6)));
        op = _resign(op, strangerKey); // a 65-byte signature by someone who is not the owner

        vm.prank(config.entryPoint);
        uint256 validationData = wallet.validateUserOp(_toOz(op), bytes32(0), 0.01 ether);
        assertEq(validationData, 1, "the signature fails");
        assertEq(wallet.sessionGasSpent(), 0.01 ether, "and the top-up is still charged");

        // A passkey the wallet does not hold, and a signature that is not even the right shape:
        // refused, and charged the same.
        (PackedUserOperation memory stranger, bytes32 hash) =
            _passkeyOp(secondKey, address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 1e6)));
        vm.prank(config.entryPoint);
        assertEq(wallet.validateUserOp(_toOz(stranger), hash, 0.01 ether), 1);
        stranger.signature = new bytes(64);
        vm.prank(config.entryPoint);
        assertEq(wallet.validateUserOp(_toOz(stranger), hash, 0.01 ether), 1);
        assertEq(wallet.sessionGasSpent(), 0.03 ether, "every refused op paid its top-up");
    }

    /// @notice A second key can't double the gas budget: it is the WALLET's, so two devices draw from
    ///         one allowance. Once the first key has used it up, the second is refused too.
    function test_sessionGasBudget_isSharedByEveryKey() public {
        vm.prank(owner);
        wallet.addSession(secondKey.qx, secondKey.qy, _sessionDeadline());

        uint256 perCall = wallet.maxOpGasCost();
        uint256 budget = wallet.sessionGasBudget();
        uint256 calls = budget / perCall;
        for (uint256 i = 0; i < calls; i++) {
            // Alternate devices: it makes no difference which one spends.
            _validatePasskeyDirectly(i % 2 == 0 ? sessionKey : secondKey, perCall);
        }
        assertEq(wallet.sessionGasSpent(), calls * perCall, "both keys fed one counter");

        (PackedUserOperation memory op, bytes32 hash) =
            _passkeyOp(secondKey, address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 1e6)));
        vm.prank(config.entryPoint);
        vm.expectRevert(
            abi.encodeWithSelector(
                SessionHandler.SessionHandler_SessionGasBudgetExceeded.selector, (calls + 1) * perCall, budget
            )
        );
        wallet.validateUserOp(_toOz(op), hash, perCall);
    }

    function test_sessionGasBudget_neverChargesTheOwner() public {
        uint256 perCall = wallet.maxOpGasCost();
        for (uint256 i = 0; i < 2 * wallet.sessionGasBudget() / perCall; i++) {
            _validateDirectly(owner, ANVIL_OWNER_KEY, perCall);
        }
        assertEq(wallet.sessionGasSpent(), 0);
        assertEq(wallet.sessionGasRemaining(), wallet.sessionGasBudget());
    }

    /// @notice An op the deposit already covers asks for no top-up, and the charge writes nothing.
    function test_sessionGasBudget_aCoveredOpWritesNothing() public {
        _validatePasskeyDirectly(sessionKey, 0);
        assertEq(wallet.sessionGasSpent(), 0);
        assertEq(wallet.sessionGasWindowStart(), 0, "no window was started");
    }

    /// @notice PATH 2, closed: an op whose callData calls validateUserOp is refused in validation,
    ///         so the EntryPoint never forwards it to the account in the execution phase -- where it
    ///         could have the account pay any prefund, under a replayed owner signature that the
    ///         budget would not charge.
    function test_validateUserOp_refusesAnOpThatCallsValidateUserOp() public {
        (PackedUserOperation memory ownerOp, bytes32 ownerHash,) = sendPackedUserOp.generateSignedUserOp(
            address(wallet), config, address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 1e6)), owner, ANVIL_OWNER_KEY
        );
        (PackedUserOperation memory op,) = _passkeyOp(sessionKey, address(usdc), 0, "");
        op.callData = abi.encodeCall(SessionHandler.validateUserOp, (_toOz(ownerOp), ownerHash, 0.05 ether));
        op = _resignPasskey(op, sessionKey);
        PackedUserOperation[] memory ops = new PackedUserOperation[](1);
        ops[0] = op;
        uint256 balanceBefore = address(wallet).balance;

        vm.prank(bundler, bundler);
        vm.expectRevert(
            abi.encodeWithSelector(
                IEntryPoint.FailedOpWithRevert.selector,
                0,
                "AA23 reverted",
                abi.encodeWithSelector(SessionHandler.SessionHandler_SelfValidationCall.selector)
            )
        );
        IEntryPoint(config.entryPoint).handleOps(ops, payable(bundler));
        assertEq(address(wallet).balance, balanceBefore, "nothing left the wallet");
    }

    function test_setSessionGasBudget_ownerOnlyNonZeroAndBounded() public {
        vm.prank(attacker);
        vm.expectRevert();
        wallet.setSessionGasBudget(1 ether);

        vm.prank(owner);
        vm.expectRevert(SessionHandler.SessionHandler_InvalidSessionGasBudget.selector);
        wallet.setSessionGasBudget(0);

        uint256 limit = type(uint80).max;
        vm.prank(owner);
        vm.expectRevert(
            abi.encodeWithSelector(SessionHandler.SessionHandler_SessionGasBudgetTooHigh.selector, limit + 1, limit)
        );
        wallet.setSessionGasBudget(limit + 1);

        uint256 previous = wallet.sessionGasBudget();
        vm.expectEmit(true, true, true, true, address(wallet));
        emit SessionHandler.SessionGasBudgetUpdated(previous, 2 ether);
        vm.prank(owner);
        wallet.setSessionGasBudget(2 ether);
        assertEq(wallet.sessionGasBudget(), 2 ether);
    }

    /// @notice Lowering the budget below what the window has spent claws nothing back; it stops
    ///         further ops until the window refills.
    function test_setSessionGasBudget_belowWhatIsSpentStopsFurtherOps() public {
        uint256 perCall = wallet.maxOpGasCost();
        _validatePasskeyDirectly(sessionKey, perCall);
        _validatePasskeyDirectly(sessionKey, perCall);

        vm.prank(owner);
        wallet.setSessionGasBudget(perCall);
        assertEq(wallet.sessionGasRemaining(), 0);

        (PackedUserOperation memory op, bytes32 hash) =
            _passkeyOp(sessionKey, address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 1e6)));
        vm.prank(config.entryPoint);
        vm.expectRevert(
            abi.encodeWithSelector(SessionHandler.SessionHandler_SessionGasBudgetExceeded.selector, 2 * perCall + 1, perCall)
        );
        wallet.validateUserOp(_toOz(op), hash, 1);
    }

    /*//////////////////////////////////////////////////////////////
                  PROTOCOL FEE (flat wei, native-paid)
    //////////////////////////////////////////////////////////////*/

    /// @dev Every test here drives execute() as the EntryPoint rather than through handleOps, so a
    ///      revert surfaces as its own error instead of being absorbed into UserOperationRevertReason,
    ///      and the wallet's balance moves only by the fee — no prefund noise.

    /// @notice A session-key execution transfers the fee to the registry's treasury, in the wei
    ///         amount getFee() quotes at the time of the call.
    function test_sessionExecution_paysFeeToTreasury() public {
        uint256 expectedFee = registry.getFee();
        uint256 treasuryBefore = address(treasury).balance;
        uint256 walletBefore = address(wallet).balance;

        // No keeper fee on the session-key path: the UserOp paid its own gas.
        vm.expectEmit(address(wallet));
        emit SessionHandler.ProtocolFeePaid(expectedFee, 0);
        _entryPointExecute(bytes32(0), _encodeSingle(address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 1e6))));

        assertEq(address(treasury).balance, treasuryBefore + expectedFee, "treasury did not receive the fee");
        assertEq(address(wallet).balance, walletBefore - expectedFee, "wallet paid something other than the fee");
    }

    /// @notice A flat wei fee, observed end-to-end: double the ETH price and the same execution
    ///         costs the same wei.
    function test_sessionExecution_feeChargedUnchangedWhenEthPriceDoubles() public {
        uint256 feeAtBasePrice = _feeChargedByOneSessionExecution();

        MockV3Aggregator doubled = new MockV3Aggregator(DECIMALS, ETH_USD_PRICE * 2);
        uint256 start = vm.getBlockTimestamp();
        vm.startPrank(owner);
        treasury.proposeOracleFeed(address(oracle), address(0), address(doubled), config.ethHeartbeat);
        vm.warp(start + oracle.FEED_TIMELOCK());
        treasury.commitOracleFeed(address(oracle), address(0));
        vm.stopPrank();
        vm.warp(start);

        assertEq(_feeChargedByOneSessionExecution(), feeAtBasePrice, "fee re-priced with ETH");
    }

    /// @notice The fee is deliberately OUTSIDE the metered window. `_applyFee` runs before
    ///         `_execute`, and the hook's preCheck→postCheck window opens inside `_execute`, so the
    ///         fee transfer is never charged against the account's USD cap: the cap meters what the
    ///         USER spends, and a protocol fee is not the user's spend. See THREAT_MODEL §3.12.
    function test_fee_isNotChargedAgainstTheSpendingCap() public {
        uint256 amount = 1000e6;
        int256 tokenUsd = oracle.getPrice(address(usdc), amount);
        uint256 fee = registry.getFee();
        assertGt(fee, 0, "fixture must actually charge a fee for this to prove anything");

        _entryPointExecute(bytes32(0), _encodeSingle(address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, amount))));

        // The fee really did leave the account...
        assertEq(address(treasury).balance, fee, "fee was not paid");
        // ...but the cap saw only the token outflow, to the wei.
        assertEq(wallet.getConfig().spentInWindow, tokenUsd, "fee leaked into the metered spend");
        assertEq(wallet.getRemainingBudget(), DAILY_LIMIT - tokenUsd, "budget consumed by more than the transfer");
    }

    /// @notice Owner-initiated executions pay no fee at all — `execute` charges only when
    ///         msg.sender != owner().
    function test_ownerExecution_paysNoFee() public {
        vm.prank(owner);
        wallet.execute(bytes32(0), _encodeSingle(address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 1e6))));

        assertEq(address(treasury).balance, 0, "owner path charged a fee");
    }

    /// @dev Whether one execute() by `caller` reads the owner's storage slot. The transfer goes to the
    ///      wallet itself, which needs no contact pass: paying a contact reads the owner once more, in
    ///      the PayeeGuard, to check the pass's signer -- a read execute() itself still never makes.
    function _executeReadsOwnerSlot(address caller) internal returns (bool) {
        // OwnableUpgradeable's ERC-7201 slot, where the owner lives.
        bytes32 ownerSlot = 0x9016d09d72d40fdae2fd8ceac6b6234c7706214fd39c1cd1e609a0528c199300;
        vm.record();
        vm.prank(caller);
        wallet.execute(
            bytes32(0), _encodeSingle(address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (address(wallet), 1e6)))
        );
        (bytes32[] memory reads,) = vm.accesses(address(wallet));
        for (uint256 i = 0; i < reads.length; i++) {
            if (reads[i] == ownerSlot) return true;
        }
        return false;
    }

    /// @notice A session-key execution never needs the owner, so it doesn't pay to read that slot.
    function test_entryPointExecution_readsNoOwnerSlot() public {
        assertFalse(_executeReadsOwnerSlot(config.entryPoint));
    }

    /// @notice The direct owner path does read it, which also shows the check above can see the read.
    function test_ownerExecution_readsTheOwnerSlot() public {
        assertTrue(_executeReadsOwnerSlot(owner));
    }

    /// @notice The EntryPoint is compared first, so handing it ownership can't turn every session-key
    ///         op into an unrestricted owner call.
    function test_ownerSetToTheEntryPoint_isStillGuarded() public {
        vm.prank(owner);
        wallet.transferOwnership(config.entryPoint);

        vm.prank(config.entryPoint);
        vm.expectRevert(
            abi.encodeWithSelector(SessionHandler.SessionHandler_SessionRestrictedTarget.selector, address(module))
        );
        wallet.execute(
            bytes32(0),
            _encodeSingle(address(module), 0, abi.encodeCall(SpendingLimitModule.setDailyLimit, (type(int88).max)))
        );
    }

    /// @notice The fee path makes no oracle call, so a session-key ERC-20 transfer — which moves no
    ///         native value of its own — goes through with the ETH/USD feed stale, and still pays
    ///         the fee.
    /// @dev Only the native feed is left stale: the token feeds are re-stamped after the warp, so
    ///      the only thing that could have consulted the native feed is `_applyFee`.
    function test_sessionExecution_erc20OnlyTransfer_survivesAStaleNativeFeed() public {
        _staleNativeFeedOnly();
        uint256 fee = registry.getFee();

        _entryPointExecute(bytes32(0), _encodeSingle(address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 1e6))));

        assertEq(usdc.balanceOf(kani), 1e6, "transfer blocked by a feed the fee no longer reads");
        assertEq(address(treasury).balance, fee, "fee was not paid");
    }

    /// @notice A wallet that cannot cover the fee is refused before anything executes, rather than
    ///         executing and leaving the treasury short.
    function test_sessionExecution_revertsWhenWalletCannotCoverTheFee() public {
        vm.deal(address(wallet), registry.getFee() - 1);

        vm.prank(config.entryPoint);
        vm.expectRevert(SessionHandler.SessionHandler_NotEnoughBalance.selector);
        wallet.execute(bytes32(0), _encodeSingle(address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 1e6))));

        assertEq(usdc.balanceOf(kani), 0, "transfer executed without the fee being paid");
    }

    /// @dev Runs one session-key ERC-20 transfer and returns the wei it cost the wallet, which is
    ///      exactly the fee — the call moves no native value of its own.
    function _feeChargedByOneSessionExecution() internal returns (uint256) {
        uint256 balanceBefore = address(wallet).balance;
        _entryPointExecute(bytes32(0), _encodeSingle(address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 1e6))));
        return balanceBefore - address(wallet).balance;
    }

    /// @dev Warps past every feed's heartbeat, then re-stamps the watched TOKEN feeds so native is
    ///      the only stale one. MockV3Aggregator records updatedAt at write time, so re-answering
    ///      with the same value is enough to refresh it.
    function _staleNativeFeedOnly() internal {
        skip(config.ethHeartbeat + 1);
        MockV3Aggregator usdcFeed = MockV3Aggregator(config.usdcUsdPriceFeed);
        MockV3Aggregator daiFeed = MockV3Aggregator(config.daiUsdPriceFeed);
        usdcFeed.updateAnswer(usdcFeed.latestAnswer());
        daiFeed.updateAnswer(daiFeed.latestAnswer());
    }

    /*//////////////////////////////////////////////////////////////
                  ENTRYPOINT AS A RESTRICTED TARGET
    //////////////////////////////////////////////////////////////*/

    /// @notice A session key cannot withdraw the account's EntryPoint deposit. That ETH would leave
    ///         the EntryPoint for the attacker directly, so `account.balance` never changes and the
    ///         spending-cap hook would meter a $0 spend.
    function test_guard_revertsOnEntryPointTarget() public {
        bytes memory executionCalldata = _encodeSingle(
            config.entryPoint, 0, abi.encodeWithSignature("withdrawTo(address,uint256)", attacker, 1 ether)
        );

        vm.prank(config.entryPoint);
        vm.expectRevert(
            abi.encodeWithSelector(SessionHandler.SessionHandler_SessionRestrictedTarget.selector, config.entryPoint)
        );
        wallet.execute(bytes32(0), executionCalldata);
    }

    /// @notice The owner is NOT locked out: a direct owner call skips the guard entirely, so a
    ///         deposit stranded by the restriction above is always recoverable.
    function test_ownerCanStillWithdrawEntryPointDeposit() public {
        IEntryPoint(config.entryPoint).depositTo{value: 1 ether}(address(wallet));
        uint256 ownerBalanceBefore = owner.balance;

        vm.prank(owner);
        wallet.execute(
            bytes32(0),
            _encodeSingle(config.entryPoint, 0, abi.encodeWithSignature("withdrawTo(address,uint256)", owner, 1 ether))
        );

        assertEq(owner.balance, ownerBalanceBefore + 1 ether, "owner could not recover the deposit");
        assertEq(IEntryPoint(config.entryPoint).balanceOf(address(wallet)), 0);
    }

    /*//////////////////////////////////////////////////////////////
             SESSION TARGET ALLOWLIST (THREAT_MODEL §3.13)
    //////////////////////////////////////////////////////////////*/

    function test_allowlist_cannotEnableWhileEmpty() public {
        vm.prank(owner);
        vm.expectRevert(SessionHandler.SessionHandler_EmptyAllowlist.selector);
        wallet.toggleAllowList(true);
    }

    function test_allowlist_offByDefault_allowsAnyExternalTarget() public {
        assertFalse(wallet.sessionAllowlistEnabled());
        _sendSessionOp(address(usdc), abi.encodeCall(ERC20Mock.transfer, (kani, 1e6)));
        assertEq(usdc.balanceOf(kani), 1e6);
    }

    function test_allowlist_confinesSessionKeyToAllowedTargets() public {
        vm.startPrank(owner);
        wallet.addAllowedTarget(address(usdc));
        wallet.toggleAllowList(true);
        vm.stopPrank();

        // Allowed target still works end-to-end.
        _sendSessionOp(address(usdc), abi.encodeCall(ERC20Mock.transfer, (kani, 1e6)));
        assertEq(usdc.balanceOf(kani), 1e6, "allowed target should execute");

        // A target that is not on the list is refused by the guard.
        vm.prank(config.entryPoint);
        vm.expectRevert(
            abi.encodeWithSelector(SessionHandler.SessionHandler_SessionRestrictedTarget.selector, address(dai))
        );
        wallet.execute(bytes32(0), _encodeSingle(address(dai), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 1e18))));
    }

    function test_allowlist_doesNotRestrictTheOwner() public {
        vm.startPrank(owner);
        wallet.addAllowedTarget(address(usdc));
        wallet.toggleAllowList(true);
        // dai is NOT allowlisted, but the owner's direct call skips the guard.
        wallet.execute(bytes32(0), _encodeSingle(address(dai), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 1e18))));
        vm.stopPrank();

        assertEq(dai.balanceOf(kani), 1e18);
    }

    function test_allowlist_batchAddAndRemoveTracksCount() public {
        address[] memory targets = new address[](2);
        targets[0] = address(usdc);
        targets[1] = address(dai);

        vm.startPrank(owner);
        wallet.addAllowedTargets(targets);
        assertEq(wallet.allowedTargetCount(), 2);
        // Adding a duplicate must not double-count, or the emptiness guard could never be reached.
        wallet.addAllowedTarget(address(usdc));
        assertEq(wallet.allowedTargetCount(), 2);

        wallet.removeAllowedTarget(address(usdc));
        assertEq(wallet.allowedTargetCount(), 1);
        assertFalse(wallet.sessionTargetAllowlist(address(usdc)));
        // Removing something absent is a no-op, not an underflow.
        wallet.removeAllowedTarget(address(usdc));
        assertEq(wallet.allowedTargetCount(), 1);
        vm.stopPrank();
    }

    /// @notice An allowlist emptied while enforced fails CLOSED — every session execution reverts —
    ///         rather than silently reopening every target.
    function test_allowlist_emptiedWhileEnabledFailsClosed() public {
        vm.startPrank(owner);
        wallet.addAllowedTarget(address(usdc));
        wallet.toggleAllowList(true);
        wallet.removeAllowedTarget(address(usdc));
        vm.stopPrank();

        assertTrue(wallet.sessionAllowlistEnabled());
        vm.prank(config.entryPoint);
        vm.expectRevert(
            abi.encodeWithSelector(SessionHandler.SessionHandler_SessionRestrictedTarget.selector, address(usdc))
        );
        wallet.execute(bytes32(0), _encodeSingle(address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 1e6))));
    }

    function test_allowlist_rejectsZeroTarget() public {
        vm.prank(owner);
        vm.expectRevert(SessionHandler.SessionHandler_InvalidAllowedTarget.selector);
        wallet.addAllowedTarget(address(0));
    }

    /// @dev Turns the allowlist on with `target` as its only entry, through the one-call path.
    function _enableAllowList(address target) internal {
        address[] memory targets = new address[](1);
        targets[0] = target;
        vm.prank(owner);
        wallet.enableAllowList(targets);
    }

    function _includes(address[] memory list, address item) internal pure returns (bool) {
        for (uint256 i = 0; i < list.length; i++) {
            if (list[i] == item) return true;
        }
        return false;
    }

    /// @notice The one-signature turn-on: the targets land and enforcement starts in the same call.
    function test_enableAllowList_addsTargetsAndTurnsOnInOneCall() public {
        address[] memory targets = new address[](2);
        targets[0] = address(usdc);
        targets[1] = address(dai);

        vm.expectEmit(true, true, true, true, address(wallet));
        emit SessionHandler.AllowedTargetAdded(address(usdc));
        vm.expectEmit(true, true, true, true, address(wallet));
        emit SessionHandler.AllowedTargetAdded(address(dai));
        vm.expectEmit(true, true, true, true, address(wallet));
        emit SessionHandler.SessionAllowlistToggled(true);

        vm.prank(owner);
        wallet.enableAllowList(targets);

        assertTrue(wallet.sessionAllowlistEnabled(), "not turned on");
        assertEq(wallet.allowedTargetCount(), 2);
        assertTrue(wallet.sessionTargetAllowlist(address(usdc)) && wallet.sessionTargetAllowlist(address(dai)));
    }

    /// @notice The one-call path keeps {toggleAllowList}'s rule: it never enforces an empty list.
    function test_enableAllowList_refusesToEnforceAnEmptyList() public {
        vm.prank(owner);
        vm.expectRevert(SessionHandler.SessionHandler_EmptyAllowlist.selector);
        wallet.enableAllowList(new address[](0));

        assertFalse(wallet.sessionAllowlistEnabled());
    }

    /// @notice With entries already listed, no new targets is a plain "turn on".
    function test_enableAllowList_withNoTargetsTurnsOnAFilledList() public {
        vm.startPrank(owner);
        wallet.addAllowedTarget(address(usdc));
        wallet.enableAllowList(new address[](0));
        vm.stopPrank();

        assertTrue(wallet.sessionAllowlistEnabled());
        assertEq(wallet.allowedTargetCount(), 1);
    }

    /// @notice One bad entry fails the whole call: nothing is listed and the list stays off.
    function test_enableAllowList_zeroTargetRevertsEverything() public {
        address[] memory targets = new address[](2);
        targets[0] = address(usdc);
        targets[1] = address(0);

        vm.prank(owner);
        vm.expectRevert(SessionHandler.SessionHandler_InvalidAllowedTarget.selector);
        wallet.enableAllowList(targets);

        assertEq(wallet.allowedTargetCount(), 0, "an entry landed despite the revert");
        assertFalse(wallet.sessionAllowlistEnabled());
    }

    function test_enableAllowList_ownerOnly() public {
        address[] memory targets = new address[](1);
        targets[0] = address(usdc);

        vm.prank(attacker);
        vm.expectRevert();
        wallet.enableAllowList(targets);

        assertFalse(wallet.sessionAllowlistEnabled());
        assertEq(wallet.allowedTargetCount(), 0);
    }

    /// @notice A session key cannot loosen its own restriction: switching the list off and listing a
    ///         new target are owner calls on the account, which the guard keeps a key from reaching.
    function test_allowlist_sessionKeyCannotLoosenIt() public {
        _enableAllowList(address(usdc));

        _sendSessionOp(address(wallet), abi.encodeCall(SessionHandler.toggleAllowList, (false)));
        _sendSessionOp(address(wallet), abi.encodeCall(SessionHandler.addAllowedTarget, (address(dai))));

        // handleOps absorbs the inner revert, so the state is what proves it.
        assertTrue(wallet.sessionAllowlistEnabled(), "a session key switched the allowlist off");
        assertFalse(wallet.sessionTargetAllowlist(address(dai)), "a session key listed a target");
    }

    /// @notice The list reads back whole, and stays right after removing an entry that is not last
    ///         (the set moves its last entry into the freed position).
    function test_getAllowedTargets_returnsTheWholeList() public {
        address[] memory targets = new address[](3);
        targets[0] = address(usdc);
        targets[1] = address(dai);
        targets[2] = address(oracle);

        vm.startPrank(owner);
        wallet.addAllowedTargets(targets);
        wallet.removeAllowedTarget(address(usdc));
        vm.stopPrank();

        address[] memory listed = wallet.getAllowedTargets();
        assertEq(listed.length, 2);
        assertEq(listed.length, wallet.allowedTargetCount());
        assertTrue(_includes(listed, address(dai)) && _includes(listed, address(oracle)), "an entry went missing");
        assertFalse(_includes(listed, address(usdc)), "the removed entry is still listed");
    }

    /// @notice While the list is on, an address with no code needs no entry: native value sent to it
    ///         goes through and is metered like any other outflow. This is what lets the assistant pay
    ///         a contact without listing the contact.
    function test_allowlist_plainAddressNeedsNoEntry() public {
        _enableAllowList(address(usdc));
        uint256 amount = 0.1 ether;

        (PackedUserOperation memory userOp,) = _passkeyOp(sessionKey, kani, amount, "");
        _handleOps(userOp);

        assertEq(kani.balance, amount, "the send to a plain address was blocked");
        assertEq(wallet.getConfig().spentInWindow, oracle.getPrice(address(0), amount), "the send was not metered");
    }

    /// @notice The exemption is about CODE, not calldata: a bare value send to an unlisted contract is
    ///         still refused, because receiving value runs its code.
    function test_allowlist_plainSendToAnUnlistedContractIsRefused() public {
        _enableAllowList(address(usdc));

        vm.prank(config.entryPoint);
        vm.expectRevert(
            abi.encodeWithSelector(SessionHandler.SessionHandler_SessionRestrictedTarget.selector, address(dai))
        );
        wallet.execute(bytes32(0), _encodeSingle(address(dai), 0.1 ether, ""));
    }

    /// @notice An EIP-7702 delegated EOA runs code, so the allowlist treats it as a contract: its
    ///         delegation designator is code, and the no-code exemption does not reach it.
    function test_allowlist_delegatedEoaIsCheckedLikeAContract() public {
        address delegated = makeAddr("delegated");
        vm.etch(delegated, abi.encodePacked(hex"ef0100", address(usdc)));
        assertEq(delegated.code.length, 23, "designator not in place");
        _enableAllowList(address(dai));

        vm.prank(config.entryPoint);
        vm.expectRevert(
            abi.encodeWithSelector(SessionHandler.SessionHandler_SessionRestrictedTarget.selector, delegated)
        );
        wallet.execute(bytes32(0), _encodeSingle(delegated, 0.1 ether, ""));
    }

    /**
     * @notice Pins the KNOWN EDGE documented on {SessionHandler-_requireUnrestrictedTarget}: the guard
     *         checks a batch's targets before any of them runs, so code that an EARLIER call in the
     *         same batch deploys is called without being listed. In any later execution the same
     *         address has code at the check, and is refused.
     * @dev Harmless for what the list guards: the new contract acts as itself, so nothing it does
     *      onward is recorded against the wallet. Kept as a test so that closing the edge, or widening
     *      it, shows up here -- and the NatSpec and THREAT_MODEL §3.13 get updated with it.
     */
    function test_allowlist_knownEdge_codeDeployedEarlierInTheBatchIsNotRechecked() public {
        RecorderFactory recorderFactory = new RecorderFactory();
        bytes32 salt = keccak256("same-batch");
        address recorder =
            vm.computeCreate2Address(salt, keccak256(type(CallRecorder).creationCode), address(recorderFactory));
        _enableAllowList(address(recorderFactory));
        // Both contracts need app checks for the PayeeGuard to let a passkey call them at all; the
        // edge is the ALLOWLIST's, so they get permissive ones here.
        _allowApp(address(recorderFactory));
        _allowApp(recorder);

        Execution[] memory execs = new Execution[](2);
        execs[0] = Execution({
            target: address(recorderFactory), value: 0, callData: abi.encodeCall(RecorderFactory.deploy, (salt))
        });
        execs[1] = Execution({target: recorder, value: 0, callData: abi.encodeCall(CallRecorder.ping, ())});

        vm.prank(config.entryPoint);
        wallet.execute(bytes32(uint256(0x01) << 248), ERC7579Utils.encodeBatch(execs));
        assertEq(CallRecorder(recorder).lastCaller(), address(wallet), "the same-batch call did not happen");

        // Now that it has code, the recorder is an unlisted contract like any other.
        vm.prank(config.entryPoint);
        vm.expectRevert(
            abi.encodeWithSelector(SessionHandler.SessionHandler_SessionRestrictedTarget.selector, recorder)
        );
        wallet.execute(bytes32(0), _encodeSingle(recorder, 0, abi.encodeCall(CallRecorder.ping, ())));
    }

    /*//////////////////////////////////////////////////////////////
              EXECUTOR MODULES (executeFromExecutor) -- the guard
    //////////////////////////////////////////////////////////////*/

    /**
     * @dev Until 2026-09-14 `executeFromExecutor` ran NO guard: it charged the fee and executed.
     *      Nothing in the repo drove that path, which is how the gap survived. An installed executor
     *      could therefore reach everything a session key is blocked from -- most consequentially
     *      `ENTRY_POINT.withdrawTo`, which moves the account's 4337 deposit without touching
     *      `account.balance`, so the hook metered a $0 spend.
     *
     *      It was never a session-key hole (installing a module is `onlyOwner`, and none is installed
     *      at deploy), but it contradicted the guarantee THREAT_MODEL 3.5 makes for "every non-owner
     *      path". These tests hold that guarantee to its word.
     */
    function _installExecutor() internal returns (MockExecutorModule executor) {
        executor = new MockExecutorModule();
        vm.prank(owner);
        wallet.installModule(MODULE_TYPE_EXECUTOR, address(executor), "");
        assertTrue(wallet.isModuleInstalled(MODULE_TYPE_EXECUTOR, address(executor), ""), "executor not installed");
    }

    /// @notice THE finding. An executor must not be able to drain the account's EntryPoint deposit --
    ///         the one outflow the spending cap structurally cannot see.
    function test_executor_cannotDrainEntryPointDeposit() public {
        MockExecutorModule executor = _installExecutor();
        IEntryPoint(config.entryPoint).depositTo{value: 1 ether}(address(wallet));
        uint256 depositBefore = IEntryPoint(config.entryPoint).balanceOf(address(wallet));

        vm.expectRevert(
            abi.encodeWithSelector(SessionHandler.SessionHandler_SessionRestrictedTarget.selector, config.entryPoint)
        );
        executor.callExecute(
            address(wallet),
            bytes32(0),
            _encodeSingle(
                config.entryPoint, 0, abi.encodeWithSignature("withdrawTo(address,uint256)", attacker, 1 ether)
            )
        );

        // The state assertion is the one that matters -- a revert could come from anywhere.
        assertEq(IEntryPoint(config.entryPoint).balanceOf(address(wallet)), depositBefore, "deposit moved");
        assertEq(attacker.balance, 0, "attacker received the deposit");
    }

    /// @notice An executor cannot reach the account's own admin surface to mint itself a session key.
    function test_executor_cannotReachAccountAdminSurface() public {
        MockExecutorModule executor = _installExecutor();

        vm.expectRevert(
            abi.encodeWithSelector(SessionHandler.SessionHandler_SessionRestrictedTarget.selector, address(wallet))
        );
        executor.callExecute(
            address(wallet),
            bytes32(0),
            _encodeSingle(
                address(wallet), 0, abi.encodeCall(SessionHandler.addSession, (secondKey.qx, secondKey.qy, _sessionDeadline()))
            )
        );

        assertEq(_keyCount(), 1, "the executor gained a session key");
        assertFalse(wallet.isSessionActive(secondKey.keyId()));
    }

    /// @notice An executor cannot reach the module's cap setters, which key by msg.sender.
    function test_executor_cannotReachSpendingLimitModule() public {
        MockExecutorModule executor = _installExecutor();
        int256 limitBefore = wallet.getConfig().dailyLimitUsd;

        vm.expectRevert(
            abi.encodeWithSelector(SessionHandler.SessionHandler_SessionRestrictedTarget.selector, address(module))
        );
        executor.callExecute(
            address(wallet),
            bytes32(0),
            _encodeSingle(address(module), 0, abi.encodeCall(SpendingLimitModule.setDailyLimit, (int256(1_000_000e18))))
        );

        assertEq(wallet.getConfig().dailyLimitUsd, limitBefore, "cap was raised");
    }

    /// @notice An executor cannot delegatecall, which would run arbitrary code as the account and
    ///         reach the admin surface whatever target was encoded.
    function test_executor_cannotDelegatecall() public {
        MockExecutorModule executor = _installExecutor();
        bytes memory executionCalldata =
            abi.encodePacked(address(usdc), abi.encodeCall(ERC20Mock.transfer, (kani, 1e6)));
        bytes32 delegatecallMode = bytes32(uint256(0xff) << 248);

        vm.expectRevert(SessionHandler.SessionHandler_SessionDelegateCallForbidden.selector);
        executor.callExecute(address(wallet), delegatecallMode, executionCalldata);
    }

    /// @notice The decision taken with this fix: executors are bound by `sessionTargetAllowlist` too,
    ///         not only session keys. An owner who narrowed the wallet to a fixed set of venues meant
    ///         to constrain automated spending, and an executor IS automated spending.
    function test_executor_isBoundByTheTargetAllowlist() public {
        MockExecutorModule executor = _installExecutor();
        vm.startPrank(owner);
        wallet.addAllowedTarget(address(dai));
        wallet.toggleAllowList(true);
        vm.stopPrank();

        // dai is allowed; usdc is not.
        executor.callExecute(
            address(wallet), bytes32(0), _encodeSingle(address(dai), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 1e18)))
        );
        assertEq(dai.balanceOf(kani), 1e18, "allowed target was blocked");

        vm.expectRevert(
            abi.encodeWithSelector(SessionHandler.SessionHandler_SessionRestrictedTarget.selector, address(usdc))
        );
        executor.callExecute(
            address(wallet), bytes32(0), _encodeSingle(address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 1e6)))
        );
    }

    /// @notice The capability still works. Without this, the guard could over-block every executor
    ///         call and every test above would still pass.
    function test_executor_legitTransferSucceedsIsMeteredAndPaysTheFee() public {
        MockExecutorModule executor = _installExecutor();
        uint256 amount = 1000e6;
        int256 expectedUsd = oracle.getPrice(address(usdc), amount);
        // The executor path adds the keeper fee: the backend, not the wallet's deposit, paid the gas.
        uint256 expectedFee = registry.getFee() + registry.keeperFee();
        uint256 treasuryBefore = address(treasury).balance;

        vm.expectEmit(address(wallet));
        emit SessionHandler.ProtocolFeePaid(registry.getFee(), registry.keeperFee());
        executor.callExecute(
            address(wallet), bytes32(0), _encodeSingle(address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, amount)))
        );

        assertEq(usdc.balanceOf(kani), amount, "executor transfer did not execute");
        assertEq(wallet.getConfig().spentInWindow, expectedUsd, "executor outflow not metered");
        assertEq(address(treasury).balance, treasuryBefore + expectedFee, "executor path paid no fee");
    }

    /// @notice A module that is NOT installed cannot use the path at all -- `onlyModule` is the outer
    ///         gate, and the guard added above is the inner one.
    function test_executor_uninstalledModuleCannotExecute() public {
        MockExecutorModule rogue = new MockExecutorModule();

        vm.expectRevert();
        rogue.callExecute(
            address(wallet), bytes32(0), _encodeSingle(address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 1e6)))
        );

        assertEq(usdc.balanceOf(kani), 0, "uninstalled module moved funds");
    }

    /*//////////////////////////////////////////////////////////////
                       EXECTYPE IS NOT A WAY AROUND
    //////////////////////////////////////////////////////////////*/

    /**
     * @notice The guard fires on a restricted target even in EXECTYPE_TRY mode.
     * @dev Worth pinning explicitly, because the mode word's SECOND byte is the ExecType and nothing
     *      here inspects it. With EXECTYPE_TRY (0x01) `ERC7579Utils._call` emits `ERC7579TryExecuteFail`
     *      instead of bubbling, so a sub-call that fails leaves the transaction SUCCESSFUL. That makes
     *      it a natural place to suspect a bypass -- and a natural way to write a test that passes for
     *      the wrong reason.
     *
     *      It is not a bypass: {_guardSessionExecution} runs BEFORE {_execute}, so it reverts on the
     *      target regardless of how failures inside `_execute` would have been handled. The ExecType
     *      only ever governs what happens once execution has already been allowed to start.
     *
     *      RULE FOR THIS FILE: for any path where a failure might be swallowed -- try-mode, or an
     *      inner revert absorbed by `handleOps` -- assert the STATE never changed. Never rely on
     *      `vm.expectRevert` alone.
     */
    function test_guard_firesEvenInTryMode() public {
        bytes32 tryMode = bytes32(uint256(0x01) << 240); // CALLTYPE_SINGLE, EXECTYPE_TRY

        vm.prank(config.entryPoint);
        vm.expectRevert(
            abi.encodeWithSelector(SessionHandler.SessionHandler_SessionRestrictedTarget.selector, config.entryPoint)
        );
        wallet.execute(
            tryMode,
            _encodeSingle(
                config.entryPoint, 0, abi.encodeWithSignature("withdrawTo(address,uint256)", attacker, 1 ether)
            )
        );

        assertEq(attacker.balance, 0, "attacker received value");
    }

    /// @notice The same for an executor: try-mode does not slip past the newly-added guard either.
    function test_executor_guardFiresEvenInTryMode() public {
        MockExecutorModule executor = _installExecutor();
        bytes32 tryMode = bytes32(uint256(0x01) << 240);
        int256 limitBefore = wallet.getConfig().dailyLimitUsd;

        vm.expectRevert(
            abi.encodeWithSelector(SessionHandler.SessionHandler_SessionRestrictedTarget.selector, address(module))
        );
        executor.callExecute(
            address(wallet),
            tryMode,
            _encodeSingle(address(module), 0, abi.encodeCall(SpendingLimitModule.setDailyLimit, (int256(1_000_000e18))))
        );

        assertEq(wallet.getConfig().dailyLimitUsd, limitBefore, "cap was raised in try mode");
    }
}

/// @dev Records who last called it, so a test can prove a call happened and in whose name it ran.
contract CallRecorder {
    address public lastCaller;

    function ping() external {
        lastCaller = msg.sender;
    }
}

/// @dev Deploys a {CallRecorder} at a CREATE2 address the caller can predict -- the shape of a listed
///      contract that hands a batch an address which had no code when the guard checked it.
contract RecorderFactory {
    function deploy(bytes32 salt) external returns (CallRecorder) {
        return new CallRecorder{salt: salt}();
    }
}
