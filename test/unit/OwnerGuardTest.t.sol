//SPDX-License-Identifier:MIT
pragma solidity ^0.8.24;

import {Test, Vm} from "forge-std/Test.sol";
import {PackedUserOperation} from "@account-abstraction/contracts/interfaces/PackedUserOperation.sol";
import {PackedUserOperation as OZPackedUserOperation} from "@openzeppelin/contracts/interfaces/draft-IERC4337.sol";
import {MODULE_TYPE_EXECUTOR} from "@openzeppelin/contracts/interfaces/draft-IERC7579.sol";
import {ERC20} from "@openzeppelin/contracts/token/ERC20/ERC20.sol";
import {OwnableUpgradeable} from "@openzeppelin/contracts-upgradeable/access/OwnableUpgradeable.sol";
import {MessageHashUtils} from "@openzeppelin/contracts/utils/cryptography/MessageHashUtils.sol";
import {SessionHandler} from "../../src/SessionHandler.sol";
import {SHFactory} from "../../src/SHFactory.sol";
import {SHRegistry} from "../../src/SHRegistry.sol";
import {SHOracle} from "../../src/SHOracle.sol";
import {SHTreasury} from "../../src/SHTreasury.sol";
import {OwnerGuard} from "../../src/OwnerGuard.sol";
import {AgentModule} from "../../src/AgentModule.sol";
import {RecurringPaymentModule} from "../../src/RecurringPaymentModule.sol";
import {SpendingLimitModule} from "../../src/SpendingLimitModule.sol";
import {ERC20Mock} from "../../src/mocks/ERC20Mock.sol";
import {MockV3Aggregator} from "../../src/mocks/MockV3Aggregator.sol";
import {MockExecutorModule} from "../../src/mocks/MockExecutorModule.sol";
import {HelperConfig} from "../../script/HelperConfig.s.sol";
import {DeploySHProtocol} from "../../script/DeploySHProtocol.s.sol";
import {SendPackedUserOp} from "../../script/SendPackedUserOp.s.sol";
import {PasskeyHelper} from "../utils/PasskeyHelper.sol";

/// @dev Takes 1% of every transfer between two holders, as some tokens do.
contract FeeOnTransferToken is ERC20 {
    constructor() ERC20("Fee", "FEE") {}

    function mint(address to, uint256 amount) external {
        _mint(to, amount);
    }

    function _update(address from, address to, uint256 value) internal override {
        if (from != address(0) && to != address(0)) {
            uint256 fee = value / 100;
            super._update(from, address(0), fee);
            value -= fee;
        }
        super._update(from, to, value);
    }
}

/// @dev A token whose `transfer` returns nothing, as USDT's does on Ethereum.
contract NoReturnToken {
    mapping(address => uint256) public balanceOf;

    function mint(address to, uint256 amount) external {
        balanceOf[to] += amount;
    }

    function transfer(address to, uint256 amount) external {
        balanceOf[msg.sender] -= amount;
        balanceOf[to] += amount;
    }
}

/**
 * @title OwnerGuardTest
 * @notice The opt-in wait and guardian that slow a stolen OWNER key down (src/OwnerGuard.sol), end to end
 *         through real wallets from the real factory.
 * @dev Two wallets share one owner: `wallet` has protection on (a {WAIT} of one day, a no-wait share of
 *      {SHARE}, a guardian, passkey `alice`) and `plain` has it off. Every rule the guard states is
 *      pinned here: off is untouched; on, every owner-only change waits or needs a second key, the
 *      brakes don't, withdrawals get a per-token share; the guardian and passkeys cancel and freeze; two
 *      keys act at once in ONE transaction; the guardian and a passkey recover; the owner alone can always
 *      leave after {OwnerGuard-TURN_OFF_DELAY}.
 */
contract OwnerGuardTest is Test {
    using PasskeyHelper for PasskeyHelper.Passkey;

    int256 constant DAILY_LIMIT = 5000e18;
    uint256 constant WINDOW = 1 days;
    uint32 constant WAIT = 1 days;
    uint16 constant SHARE = 1000; // 10%
    uint256 constant ANVIL_OWNER_KEY = 0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80;
    bytes4 constant MAGIC = 0x4d4f4731;
    uint8 constant KIND_GUARDIAN = 1;
    uint8 constant KIND_PASSKEY = 2;

    SHFactory factory;
    SHTreasury treasury;
    SHOracle oracle;
    SHRegistry registry;
    HelperConfig.NetworkConfig config;
    OwnerGuard guard;
    AgentModule agents;
    RecurringPaymentModule recurring;
    SpendingLimitModule module;
    SendPackedUserOp sendPackedUserOp;
    ERC20Mock usdc;

    SessionHandler wallet; // protection on
    SessionHandler plain; // protection off

    address owner;
    address guardian;
    uint256 guardianKey;
    address kani = makeAddr("kani");
    address thief = makeAddr("thief");
    address stranger = makeAddr("stranger");

    PasskeyHelper.Passkey alice; // the wallet's passkey
    PasskeyHelper.Passkey bob; // a passkey the wallet doesn't hold

    function setUp() public {
        DeploySHProtocol deployer = new DeploySHProtocol();
        (factory, treasury, config, oracle) = deployer.run();
        registry = factory.REGISTRY();
        guard = OwnerGuard(factory.OWNER_GUARD());
        agents = AgentModule(registry.agentModule());
        recurring = RecurringPaymentModule(registry.recurringPaymentModule());
        module = SpendingLimitModule(registry.spendingLimitModule());
        sendPackedUserOp = new SendPackedUserOp();
        owner = config.account;
        usdc = ERC20Mock(config.usdc);
        (guardian, guardianKey) = makeAddrAndKey("guardian");

        alice = PasskeyHelper.create("alice's phone");
        bob = PasskeyHelper.create("bob's laptop");

        wallet = _deploy(SHFactory.Protection(WAIT, SHARE, guardian), alice);
        plain = _deploy(SHFactory.Protection(0, 0, address(0)), alice);
    }

    /*//////////////////////////////////////////////////////////////
                                HELPERS
    //////////////////////////////////////////////////////////////*/

    function _deploy(SHFactory.Protection memory protection, PasskeyHelper.Passkey memory key)
        internal
        returns (SessionHandler deployed)
    {
        address[] memory watched = new address[](1);
        watched[0] = address(usdc);
        vm.prank(owner);
        deployed = SessionHandler(
            payable(factory.deployWallet(
                    DAILY_LIMIT,
                    WINDOW,
                    watched,
                    true,
                    key.qx,
                    key.qy,
                    uint48(block.timestamp + 90 days),
                    new address[](0),
                    protection
                ))
        );
        vm.deal(address(deployed), 10 ether);
        usdc.mint(address(deployed), 10_000e6);
    }

    /// @dev Warps and re-stamps the mock feeds, so a later execution's hook never finds them stale.
    function _warp(uint256 to) internal {
        vm.warp(to);
        MockV3Aggregator(config.usdcUsdPriceFeed).updateAnswer(MockV3Aggregator(config.usdcUsdPriceFeed).latestAnswer());
        MockV3Aggregator(config.ethUsdPriceFeed).updateAnswer(MockV3Aggregator(config.ethUsdPriceFeed).latestAnswer());
        MockV3Aggregator(config.daiUsdPriceFeed).updateAnswer(MockV3Aggregator(config.daiUsdPriceFeed).latestAnswer());
    }

    function _queue(address target, bytes memory data) internal returns (bytes32 id) {
        vm.prank(owner);
        id = guard.queue(address(wallet), target, data);
    }

    /// @dev Calls `target` with `data` as the owner and returns the raw result.
    function _asOwner(address target, bytes memory data) internal returns (bool ok, bytes memory ret) {
        vm.prank(owner);
        (ok, ret) = target.call(data);
    }

    function _expectOwnerReverts(address target, bytes memory data, bytes memory reason) internal {
        (bool ok, bytes memory ret) = _asOwner(target, data);
        assertFalse(ok, "should have reverted");
        assertEq(ret, reason, "revert reason");
    }

    function _expectOwnerRuns(address target, bytes memory data) internal {
        (bool ok, bytes memory ret) = _asOwner(target, data);
        assertTrue(ok, string(abi.encodePacked("should have run: ", ret)));
    }

    function _mustWait(address target, bytes memory data) internal view returns (bytes memory) {
        return abi.encodeWithSelector(
            OwnerGuard.OwnerGuard_MustWait.selector, guard.entryId(address(wallet), target, data)
        );
    }

    function _deadline() internal view returns (uint48) {
        return uint48(block.timestamp + 1 hours);
    }

    /// @dev `uint8 kind || signature` from passkey `key` over `digest`.
    function _byPasskey(PasskeyHelper.Passkey memory key, bytes32 digest) internal pure returns (bytes memory) {
        return abi.encodePacked(KIND_PASSKEY, key.sign(digest));
    }

    /// @dev `uint8 kind || signature` from the guardian over `digest`.
    function _byGuardian(bytes32 digest) internal view returns (bytes memory) {
        return _byEcdsa(guardianKey, digest);
    }

    function _byEcdsa(uint256 key, bytes32 digest) internal pure returns (bytes memory) {
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(key, digest);
        return abi.encodePacked(KIND_GUARDIAN, r, s, v);
    }

    /// @dev `call_` with `approval` attached as the guard reads it.
    function _attach(bytes memory call_, bytes memory approval, uint48 deadline) internal pure returns (bytes memory) {
        return abi.encodePacked(call_, approval, deadline, uint16(approval.length), MAGIC);
    }

    /// @dev `call_` on `target` with passkey alice's approval attached.
    function _approvedByAlice(address target, bytes memory call_) internal view returns (bytes memory) {
        uint48 deadline = _deadline();
        return _attach(
            call_, _byPasskey(alice, guard.approvalDigest(address(wallet), target, call_, deadline)), deadline
        );
    }

    /// @dev `call_` on `target` with the guardian's approval attached.
    function _approvedByGuardian(address target, bytes memory call_) internal view returns (bytes memory) {
        uint48 deadline = _deadline();
        return _attach(call_, _byGuardian(guard.approvalDigest(address(wallet), target, call_, deadline)), deadline);
    }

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

    /// @dev Validates a UserOp the owner signed for `account`, as the EntryPoint would.
    function _validateOwnerOp(SessionHandler account) internal returns (uint256) {
        (PackedUserOperation memory op, bytes32 hash) = sendPackedUserOp.generateUnsignedUserOp(
            address(account), config, address(usdc), 0, abi.encodeCall(ERC20Mock.transfer, (kani, 1e6)), 0
        );
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(ANVIL_OWNER_KEY, MessageHashUtils.toEthSignedMessageHash(hash));
        op.signature = abi.encodePacked(r, s, v);
        vm.prank(config.entryPoint);
        return account.validateUserOp(_toOz(op), hash, 0);
    }

    function _withdrawCall(address token, uint256 amount, address to) internal pure returns (bytes memory) {
        return abi.encodeCall(SessionHandler.withdraw, (token, amount, to));
    }

    /*//////////////////////////////////////////////////////////////
                         DEPLOY AND SETUP
    //////////////////////////////////////////////////////////////*/

    function test_deploy_storesProtection() public view {
        assertTrue(guard.isOn(address(wallet)));
        OwnerGuard.Protection memory p = guard.protectionOf(address(wallet));
        assertEq(p.waitSeconds, WAIT);
        assertEq(p.noWaitBps, SHARE);
        assertEq(p.guardian, guardian);
        assertFalse(p.frozen);
        assertEq(address(wallet.OWNER_GUARD()), address(guard));
    }

    function test_deploy_offByDefault_ownerUnrestricted() public {
        assertFalse(guard.isOn(address(plain)));
        _expectOwnerRuns(address(plain), abi.encodeCall(SessionHandler.setDailyLimit, (1e18)));
        _expectOwnerRuns(address(plain), _withdrawCall(address(usdc), 10_000e6, kani));
        assertEq(usdc.balanceOf(kani), 10_000e6, "all of it, at once");
        assertEq(guard.noWaitRemaining(address(plain), address(usdc)), type(uint256).max);
    }

    function test_deploy_emitsProtectionOn() public {
        address[] memory none = new address[](0);
        address predicted = factory.predictWalletAddress(owner);
        vm.expectEmit(address(guard));
        emit OwnerGuard.ProtectionOn(predicted, 2 hours, 0, guardian);
        vm.prank(owner);
        factory.deployWallet(
            DAILY_LIMIT, WINDOW, none, true, bytes32(0), bytes32(0), 0, none, SHFactory.Protection(2 hours, 0, guardian)
        );
    }

    /// @notice Protection with nobody to cancel would only delay a theft: refused at deploy.
    function test_deploy_refusesProtectionWithoutSecondKey() public {
        address[] memory none = new address[](0);
        vm.prank(owner);
        vm.expectRevert(SessionHandler.SessionHandler_NoSecondKey.selector);
        factory.deployWallet(
            DAILY_LIMIT, WINDOW, none, true, bytes32(0), bytes32(0), 0, none, SHFactory.Protection(WAIT, 0, address(0))
        );
    }

    function test_deploy_passkeyAloneIsASecondKey() public {
        SessionHandler passkeyOnly = _deploy(SHFactory.Protection(WAIT, 0, address(0)), alice);
        assertTrue(guard.isOn(address(passkeyOnly)));
        assertEq(guard.protectionOf(address(passkeyOnly)).guardian, address(0));
    }

    function test_deploy_refusesBadSettings() public {
        address[] memory none = new address[](0);
        uint48 until = uint48(block.timestamp + 1 days);
        vm.startPrank(owner);
        vm.expectRevert(abi.encodeWithSelector(OwnerGuard.OwnerGuard_InvalidWait.selector, 1 hours - 1));
        factory.deployWallet(
            DAILY_LIMIT, WINDOW, none, true, alice.qx, alice.qy, until, none, SHFactory.Protection(1 hours - 1, 0, guardian)
        );
        vm.expectRevert(abi.encodeWithSelector(OwnerGuard.OwnerGuard_InvalidWait.selector, 30 days + 1));
        factory.deployWallet(
            DAILY_LIMIT, WINDOW, none, true, alice.qx, alice.qy, until, none, SHFactory.Protection(30 days + 1, 0, guardian)
        );
        vm.expectRevert(abi.encodeWithSelector(OwnerGuard.OwnerGuard_InvalidNoWait.selector, 10_001));
        factory.deployWallet(
            DAILY_LIMIT, WINDOW, none, true, alice.qx, alice.qy, until, none, SHFactory.Protection(WAIT, 10_001, guardian)
        );
        vm.expectRevert(abi.encodeWithSelector(OwnerGuard.OwnerGuard_InvalidGuardian.selector, owner));
        factory.deployWallet(
            DAILY_LIMIT, WINDOW, none, true, alice.qx, alice.qy, until, none, SHFactory.Protection(WAIT, 0, owner)
        );
        vm.stopPrank();
    }

    /// @notice Once on, setup can't be called again to rewrite the settings.
    function test_setup_refusedWhileOn() public {
        vm.prank(address(wallet));
        vm.expectRevert(abi.encodeWithSelector(OwnerGuard.OwnerGuard_AlreadyOn.selector, address(wallet)));
        guard.setup(1 hours, 10_000, address(0));
    }

    /// @notice setup is keyed by its caller: setting up some other address touches no wallet.
    function test_setup_onlyTouchesTheCaller() public {
        vm.prank(stranger);
        guard.setup(1 hours, 0, address(0));
        assertTrue(guard.isOn(stranger));
        assertFalse(guard.isOn(address(plain)));
    }

    /*//////////////////////////////////////////////////////////////
                          THE QUEUE
    //////////////////////////////////////////////////////////////*/

    function test_gated_mustWait() public {
        bytes memory call_ = abi.encodeCall(SessionHandler.setDailyLimit, (1e18));
        _expectOwnerReverts(address(wallet), call_, _mustWait(address(wallet), call_));
    }

    function test_queue_runsAfterTheWait_once() public {
        bytes memory call_ = abi.encodeCall(SessionHandler.setDailyLimit, (1e18));
        uint48 readyAt = uint48(block.timestamp + WAIT);
        bytes32 id = guard.entryId(address(wallet), address(wallet), call_);

        vm.expectEmit(address(guard));
        emit OwnerGuard.Queued(address(wallet), id, address(wallet), call_, readyAt);
        assertEq(_queue(address(wallet), call_), id);

        vm.warp(readyAt - 1);
        _expectOwnerReverts(
            address(wallet), call_, abi.encodeWithSelector(OwnerGuard.OwnerGuard_NotReady.selector, id, readyAt)
        );

        vm.warp(readyAt);
        vm.expectEmit(address(guard));
        emit OwnerGuard.EntryUsed(address(wallet), id);
        _expectOwnerRuns(address(wallet), call_);
        assertEq(wallet.getConfig().dailyLimitUsd, 1e18);

        // Used up: running it again needs a new queue.
        _expectOwnerReverts(address(wallet), call_, _mustWait(address(wallet), call_));
    }

    function test_queue_onlyOwner() public {
        bytes memory call_ = abi.encodeCall(SessionHandler.setDailyLimit, (1e18));
        address[3] memory others = [stranger, guardian, address(wallet)];
        for (uint256 i = 0; i < others.length; i++) {
            vm.prank(others[i]);
            vm.expectRevert(
                abi.encodeWithSelector(OwnerGuard.OwnerGuard_NotOwner.selector, address(wallet), others[i])
            );
            guard.queue(address(wallet), address(wallet), call_);
        }
    }

    function test_queue_refusedWhenOff() public {
        vm.prank(owner);
        vm.expectRevert(abi.encodeWithSelector(OwnerGuard.OwnerGuard_Off.selector, address(plain)));
        guard.queue(address(plain), address(plain), abi.encodeCall(SessionHandler.setDailyLimit, (1)));
    }

    /// @notice An entry runs exactly the call that was queued: not the same function with another
    ///         argument.
    function test_queue_runsOnlyTheExactCall() public {
        _queue(address(wallet), abi.encodeCall(SessionHandler.setDailyLimit, (1e18)));
        vm.warp(block.timestamp + WAIT);
        bytes memory other = abi.encodeCall(SessionHandler.setDailyLimit, (2e18));
        _expectOwnerReverts(address(wallet), other, _mustWait(address(wallet), other));
    }

    /// @notice An entry queued for the wallet can't be used up by another contract asking about the same
    ///         calldata: the asker is part of the id.
    function test_queue_onlyItsTargetCanUseIt() public {
        bytes memory call_ = abi.encodeCall(SessionHandler.setDailyLimit, (1e18));
        bytes32 id = _queue(address(wallet), call_);
        vm.warp(block.timestamp + WAIT);

        bytes32 strangersId = guard.entryId(address(wallet), stranger, call_); // read before the prank
        vm.prank(stranger);
        vm.expectRevert(abi.encodeWithSelector(OwnerGuard.OwnerGuard_MustWait.selector, strangersId));
        guard.check(address(wallet), call_);
        assertEq(guard.entryOf(id).account, address(wallet), "still there for the wallet");
        _expectOwnerRuns(address(wallet), call_);
    }

    function test_queue_expiresAfterReadyFor() public {
        bytes memory call_ = abi.encodeCall(SessionHandler.setDailyLimit, (1e18));
        bytes32 id = _queue(address(wallet), call_);
        uint256 readyAt = block.timestamp + WAIT;

        vm.prank(owner);
        vm.expectRevert(abi.encodeWithSelector(OwnerGuard.OwnerGuard_AlreadyQueued.selector, id));
        guard.queue(address(wallet), address(wallet), call_);

        vm.warp(readyAt + guard.READY_FOR() + 1);
        _expectOwnerReverts(address(wallet), call_, abi.encodeWithSelector(OwnerGuard.OwnerGuard_Expired.selector, id));

        // Expired, so it can be queued again, with a new wait.
        _queue(address(wallet), call_);
        assertEq(guard.entryOf(id).readyAt, block.timestamp + WAIT);
    }

    function test_queue_refusesZeroTarget() public {
        vm.prank(owner);
        vm.expectRevert(OwnerGuard.OwnerGuard_InvalidTarget.selector);
        guard.queue(address(wallet), address(0), hex"01");
    }

    /*//////////////////////////////////////////////////////////////
                  EVERY OWNER-ONLY CHANGE WAITS; BRAKES DON'T
    //////////////////////////////////////////////////////////////*/

    /// @dev The owner-only calls that must wait, one of each: the 19 gated passthroughs and settings,
    ///      both ownership functions and the owner's direct `execute`.
    function _gatedCalls() internal returns (bytes[] memory calls) {
        address[] memory targets = new address[](1);
        targets[0] = kani;
        calls = new bytes[](22);
        calls[0] = abi.encodeCall(SessionHandler.installModule, (MODULE_TYPE_EXECUTOR, address(new MockExecutorModule()), ""));
        calls[1] = abi.encodeCall(SessionHandler.uninstallModule, (MODULE_TYPE_EXECUTOR, address(recurring), ""));
        calls[2] = abi.encodeCall(SessionHandler.setDailyLimit, (1_000_000e18));
        calls[3] = abi.encodeCall(SessionHandler.setWindowDuration, (7 days));
        calls[4] = abi.encodeCall(SessionHandler.setNativeMetering, (false, address(0)));
        calls[5] = abi.encodeCall(SessionHandler.removeWatchedToken, (address(usdc)));
        calls[6] = abi.encodeCall(SessionHandler.setTokenCap, (address(usdc), 1));
        calls[7] = abi.encodeCall(SessionHandler.removeTokenCap, (address(usdc)));
        calls[8] = abi.encodeCall(SessionHandler.addTrustedSpender, (thief));
        calls[9] = abi.encodeCall(SessionHandler.enableAllowList, (targets));
        calls[10] = abi.encodeCall(SessionHandler.toggleAllowList, (false));
        calls[11] = abi.encodeCall(SessionHandler.addAllowedTarget, (thief));
        calls[12] = abi.encodeCall(SessionHandler.addAllowedTargets, (targets));
        calls[13] = abi.encodeCall(SessionHandler.setMaxOpGasCost, (1 ether));
        calls[14] = abi.encodeCall(SessionHandler.setSessionGasBudget, (1 ether));
        // A deadline that is still ahead once the wait is over.
        calls[15] = abi.encodeCall(SessionHandler.addSession, (bob.qx, bob.qy, uint48(block.timestamp + 30 days)));
        calls[16] = abi.encodeCall(SessionHandler.removeSession, (alice.keyId()));
        calls[17] = abi.encodeCall(SessionHandler.removeAllSessions, ());
        calls[18] = abi.encodeCall(SessionHandler.unpause, ());
        calls[19] = abi.encodeCall(OwnableUpgradeable.transferOwnership, (thief));
        calls[20] = abi.encodeCall(OwnableUpgradeable.renounceOwnership, ());
        calls[21] = abi.encodeCall(SessionHandler.execute, (bytes32(0), abi.encodePacked(thief, uint256(1 ether), "")));
    }

    /// @notice Every owner-only change that could move money, add a key or loosen a limit waits.
    function test_everyGatedCallWaits() public {
        bytes[] memory calls = _gatedCalls();
        for (uint256 i = 0; i < calls.length; i++) {
            (bool ok, bytes memory ret) = _asOwner(address(wallet), calls[i]);
            assertFalse(ok, string.concat("call ", vm.toString(i), " ran without waiting"));
            assertEq(ret, _mustWait(address(wallet), calls[i]), string.concat("call ", vm.toString(i)));
        }
        assertEq(wallet.owner(), owner);
        assertEq(address(wallet).balance, 10 ether);
    }

    /// @notice ...and each of them runs once it has waited (unpause aside: the wallet isn't paused).
    function test_everyGatedCallRunsAfterTheWait() public {
        bytes[] memory calls = _gatedCalls();
        for (uint256 i = 0; i < calls.length; i++) {
            if (i == 18) continue; // unpause on a running wallet reverts in Pausable, not here
            _queue(address(wallet), calls[i]);
        }
        _warp(block.timestamp + WAIT);
        for (uint256 i = 0; i < calls.length; i++) {
            if (i == 18 || i == 19 || i == 20) continue; // ownership last
            _expectOwnerRuns(address(wallet), calls[i]);
        }
        _expectOwnerRuns(address(wallet), calls[19]);
        assertEq(wallet.owner(), thief);
    }

    /// @notice The brakes never wait: they only tighten, and a user racing a thief needs them at once.
    function test_brakesNeverWait() public {
        _expectOwnerRuns(address(wallet), abi.encodeCall(SessionHandler.addWatchedToken, (config.dai)));
        _expectOwnerRuns(address(wallet), abi.encodeCall(SessionHandler.removeTrustedSpender, (thief)));
        _expectOwnerRuns(address(wallet), abi.encodeCall(SessionHandler.removeAllowedTarget, (thief)));
        _expectOwnerRuns(address(module), abi.encodeCall(SpendingLimitModule.voidContactPasses, (address(wallet))));
        _expectOwnerRuns(address(wallet), abi.encodeCall(SessionHandler.pause, ()));
        assertTrue(wallet.paused());
    }

    /// @notice Adding or raising an agent and creating a schedule wait, on the modules. Removing an
    ///         agent and cancelling a schedule don't.
    function test_modules_waitToGrant_notToStop() public {
        uint48 until = uint48(block.timestamp + 30 days);
        bytes memory add = abi.encodeCall(AgentModule.addAgent, (address(wallet), kani, 100e18, until));
        bytes memory update = abi.encodeCall(AgentModule.updateAgent, (address(wallet), kani, 200e18, until));
        bytes memory schedule = abi.encodeCall(
            RecurringPaymentModule.createSchedule,
            (address(wallet), address(usdc), thief, 1e6, 1 hours, uint48(block.timestamp), 0)
        );
        _expectOwnerReverts(address(agents), add, _mustWait(address(agents), add));
        _expectOwnerReverts(address(recurring), schedule, _mustWait(address(recurring), schedule));

        _queue(address(agents), add);
        _queue(address(recurring), schedule);
        _warp(block.timestamp + WAIT);
        _expectOwnerRuns(address(agents), add);
        _expectOwnerRuns(address(recurring), schedule);

        _expectOwnerReverts(address(agents), update, _mustWait(address(agents), update));

        _expectOwnerRuns(address(agents), abi.encodeCall(AgentModule.removeAgent, (address(wallet), kani)));
        _expectOwnerRuns(address(recurring), abi.encodeCall(RecurringPaymentModule.cancelSchedule, (address(wallet), 1)));
        assertEq(agents.getAgents(address(wallet)).length, 0);
    }

    /// @notice The owner's direct `execute` waits like the rest, and runs once it has.
    function test_execute_ownerWaits() public {
        bytes memory call_ =
            abi.encodeCall(SessionHandler.execute, (bytes32(0), abi.encodePacked(kani, uint256(1 ether), "")));
        _expectOwnerReverts(address(wallet), call_, _mustWait(address(wallet), call_));
        _queue(address(wallet), call_);
        _warp(block.timestamp + WAIT);
        _expectOwnerRuns(address(wallet), call_);
        assertEq(kani.balance, 1 ether);
    }

    /// @notice While protection is on the owner's UserOps are refused: they would run `execute` through
    ///         the EntryPoint, a path the guard never sees.
    function test_ownerUserOps_refusedWhileOn() public {
        assertEq(_validateOwnerOp(wallet), 1, "on: SIG_VALIDATION_FAILED");
        assertEq(_validateOwnerOp(plain), 0, "off: the owner signs as before");
    }

    /// @notice Nothing acting as the wallet -- a passkey's op, an agent's (a self-call), an executor --
    ///         can reach the guard: a call from the wallet could set up or use up its own protection.
    function test_walletKeysCantReachTheGuard() public {
        bytes memory toGuard = abi.encodePacked(
            address(guard), uint256(0), abi.encodeCall(OwnerGuard.setup, (WAIT, 0, thief))
        );
        bytes memory refused =
            abi.encodeWithSelector(SessionHandler.SessionHandler_SessionRestrictedTarget.selector, address(guard));

        vm.prank(config.entryPoint);
        vm.expectRevert(refused);
        plain.execute(bytes32(0), toGuard);

        vm.prank(address(plain));
        vm.expectRevert(refused);
        plain.execute(bytes32(0), toGuard);
        assertFalse(guard.isOn(address(plain)));
    }

    function test_recoverOwner_onlyTheGuard() public {
        vm.prank(owner);
        vm.expectRevert(SessionHandler.SessionHandler_NotOwnerGuard.selector);
        wallet.recoverOwner(thief);
    }

    /*//////////////////////////////////////////////////////////////
                         WITHDRAWALS: THE NO-WAIT SHARE
    //////////////////////////////////////////////////////////////*/

    function test_withdraw_shareOfEachToken_atOnce() public {
        // 10% of 10,000 USDC and 10% of 10 ETH, each on its own.
        _expectOwnerRuns(address(wallet), _withdrawCall(address(usdc), 600e6, thief));
        _expectOwnerRuns(address(wallet), _withdrawCall(address(usdc), 400e6, thief));
        _expectOwnerRuns(address(wallet), _withdrawCall(address(0), 1 ether, thief));
        assertEq(usdc.balanceOf(thief), 1_000e6);
        assertEq(thief.balance, 1 ether);
        assertEq(guard.noWaitRemaining(address(wallet), address(usdc)), 0);

        // One unit more of either waits.
        bytes memory more = _withdrawCall(address(usdc), 1, thief);
        _expectOwnerReverts(address(wallet), more, _mustWait(address(wallet), more));
        bytes memory moreEth = _withdrawCall(address(0), 1, thief);
        _expectOwnerReverts(address(wallet), moreEth, _mustWait(address(wallet), moreEth));
    }

    function test_withdraw_emitsNoWaitWithdrawal() public {
        vm.expectEmit(address(guard));
        emit OwnerGuard.NoWaitWithdrawal(address(wallet), address(usdc), 250e6, 750e6);
        _expectOwnerRuns(address(wallet), _withdrawCall(address(usdc), 250e6, kani));
    }

    /// @notice The balance is noted at a window's first withdrawal; money arriving later doesn't raise
    ///         that window's share. A new window starts from the balance of its own first withdrawal.
    function test_withdraw_windowNotesTheBalanceOnce() public {
        _expectOwnerRuns(address(wallet), _withdrawCall(address(usdc), 1, kani)); // notes 10,000
        usdc.mint(address(wallet), 90_000e6);
        assertEq(guard.noWaitRemaining(address(wallet), address(usdc)), 1_000e6 - 1, "still 10% of 10,000");

        vm.warp(block.timestamp + 1 days);
        assertEq(
            guard.noWaitRemaining(address(wallet), address(usdc)),
            (100_000e6 - 1) * uint256(SHARE) / 10_000,
            "a new window"
        );
        _expectOwnerRuns(address(wallet), _withdrawCall(address(usdc), 9_999e6, kani));
    }

    /// @notice Depositing first to raise the noted balance doesn't help a thief: what they send in is
    ///         held back by the same share, so they leave with less than without it.
    function test_withdraw_inflatingTheBalanceDoesNotPay() public {
        uint256 userFunds = usdc.balanceOf(address(wallet)); // 10,000
        uint256 deposit = 90_000e6;
        usdc.mint(thief, deposit);
        vm.prank(thief);
        usdc.transfer(address(wallet), deposit);

        uint256 most = guard.noWaitRemaining(address(wallet), address(usdc)); // 10% of 100,000
        _expectOwnerRuns(address(wallet), _withdrawCall(address(usdc), most, thief));
        int256 net = int256(usdc.balanceOf(thief)) - int256(deposit);
        assertLt(net, int256(userFunds * SHARE / 10_000), "worse off than without the deposit");
    }

    function test_withdraw_zeroShareAlwaysWaits() public {
        SessionHandler strict = _deploy(SHFactory.Protection(WAIT, 0, guardian), alice);
        bytes memory call_ = abi.encodeCall(SessionHandler.withdraw, (address(usdc), 1, kani));
        (bool ok, bytes memory ret) = _asOwner(address(strict), call_);
        assertFalse(ok);
        assertEq(bytes4(ret), OwnerGuard.OwnerGuard_MustWait.selector);
    }

    /// @notice A withdrawal past the share runs once it has waited, and doesn't eat into the share.
    function test_withdraw_queuedRunsAfterTheWait() public {
        bytes memory all = _withdrawCall(address(usdc), 10_000e6, kani);
        _queue(address(wallet), all);
        vm.warp(block.timestamp + WAIT);
        _expectOwnerRuns(address(wallet), all);
        assertEq(usdc.balanceOf(kani), 10_000e6);
    }

    /// @notice The share counts what leaves the wallet, for a token that takes a fee on transfer and for
    ///         one whose transfer returns nothing.
    function test_withdraw_oddTokens() public {
        FeeOnTransferToken fee = new FeeOnTransferToken();
        NoReturnToken noReturn = new NoReturnToken();
        fee.mint(address(wallet), 1_000e18);
        noReturn.mint(address(wallet), 1_000e18);

        _expectOwnerRuns(address(wallet), _withdrawCall(address(fee), 100e18, kani));
        assertEq(fee.balanceOf(kani), 99e18, "the token took its 1%");
        assertEq(guard.noWaitRemaining(address(wallet), address(fee)), 0, "100 counted, not 99");

        _expectOwnerRuns(address(wallet), _withdrawCall(address(noReturn), 100e18, kani));
        assertEq(noReturn.balanceOf(kani), 100e18);
        bytes memory more = _withdrawCall(address(noReturn), 1, kani);
        _expectOwnerReverts(address(wallet), more, _mustWait(address(wallet), more));
    }

    /// @notice A lower share applies at once, to the window already running.
    function test_withdraw_lowerShareAppliesAtOnce() public {
        _expectOwnerRuns(address(wallet), _withdrawCall(address(usdc), 300e6, kani)); // of 1,000
        bytes memory lower = abi.encodeCall(OwnerGuard.setNoWaitBps, (address(wallet), 200)); // 2%
        _expectOwnerRuns(address(guard), _approvedByAlice(address(guard), lower));
        assertEq(guard.noWaitRemaining(address(wallet), address(usdc)), 0, "300 already beyond 2%");
    }

    /*//////////////////////////////////////////////////////////////
                    SECOND KEYS: CANCEL AND FREEZE
    //////////////////////////////////////////////////////////////*/

    function test_cancel_byGuardian() public {
        bytes memory call_ = abi.encodeCall(SessionHandler.setDailyLimit, (1e18));
        bytes32 id = _queue(address(wallet), call_);
        vm.expectEmit(address(guard));
        emit OwnerGuard.Cancelled(address(wallet), id, KIND_GUARDIAN);
        vm.prank(guardian);
        guard.cancel(id);
        vm.warp(block.timestamp + WAIT);
        _expectOwnerReverts(address(wallet), call_, _mustWait(address(wallet), call_));
    }

    function test_cancel_onlyGuardian() public {
        bytes32 id = _queue(address(wallet), abi.encodeCall(SessionHandler.setDailyLimit, (1e18)));
        address[2] memory others = [owner, stranger];
        for (uint256 i = 0; i < others.length; i++) {
            vm.prank(others[i]);
            vm.expectRevert(
                abi.encodeWithSelector(OwnerGuard.OwnerGuard_NotGuardian.selector, address(wallet), others[i])
            );
            guard.cancel(id);
        }
        vm.expectRevert(abi.encodeWithSelector(OwnerGuard.OwnerGuard_UnknownEntry.selector, bytes32(uint256(1))));
        guard.cancel(bytes32(uint256(1)));
    }

    /// @notice A passkey cancels by signing; anyone can send it. The signature dies with the entry: the
    ///         same call queued again later is not cancelled by it.
    function test_cancelSigned_byPasskey_singleUse() public {
        bytes memory call_ = abi.encodeCall(SessionHandler.setDailyLimit, (1e18));
        bytes32 id = _queue(address(wallet), call_);
        uint48 deadline = uint48(block.timestamp + 3 days);
        bytes memory approval = _byPasskey(alice, guard.cancelDigest(id, deadline));

        vm.expectEmit(address(guard));
        emit OwnerGuard.Cancelled(address(wallet), id, KIND_PASSKEY);
        vm.prank(stranger);
        guard.cancelSigned(id, deadline, approval);
        assertEq(guard.entryOf(id).account, address(0));

        vm.warp(block.timestamp + 1);
        _queue(address(wallet), call_);
        vm.prank(stranger);
        vm.expectRevert(abi.encodeWithSelector(OwnerGuard.OwnerGuard_InvalidApproval.selector, address(wallet)));
        guard.cancelSigned(id, deadline, approval);
    }

    function test_cancelSigned_byGuardianSignature() public {
        bytes32 id = _queue(address(wallet), abi.encodeCall(SessionHandler.setDailyLimit, (1e18)));
        uint48 deadline = _deadline();
        vm.prank(owner); // anyone may relay it, even the owner key
        guard.cancelSigned(id, deadline, _byGuardian(guard.cancelDigest(id, deadline)));
        assertEq(guard.entryOf(id).account, address(0));
    }

    function test_cancelSigned_refusesBadSignatures() public {
        bytes32 id = _queue(address(wallet), abi.encodeCall(SessionHandler.setDailyLimit, (1e18)));
        uint48 deadline = _deadline();
        bytes32 digest = guard.cancelDigest(id, deadline);
        bytes memory invalid =
            abi.encodeWithSelector(OwnerGuard.OwnerGuard_InvalidApproval.selector, address(wallet));
        // Built before each expectRevert: a passkey signature calls the sha256 precompile, which
        // expectRevert would take for the call it watches.
        bytes memory byBob = _byPasskey(bob, digest); // a passkey the wallet doesn't hold
        bytes memory byOwner = _byEcdsa(ANVIL_OWNER_KEY, digest); // the owner is no second key
        bytes memory unknownKind = abi.encodePacked(uint8(3), alice.sign(digest));
        bytes memory byAlice = _byPasskey(alice, digest);

        vm.expectRevert(invalid);
        guard.cancelSigned(id, deadline, byBob);
        vm.expectRevert(invalid);
        guard.cancelSigned(id, deadline, byOwner);
        vm.expectRevert(invalid);
        guard.cancelSigned(id, deadline, unknownKind);
        vm.expectRevert(invalid);
        guard.cancelSigned(id, deadline, "");
        vm.expectRevert(invalid);
        guard.cancelSigned(id, deadline + 1, byAlice); // signed for another deadline

        vm.warp(deadline + 1);
        vm.expectRevert(abi.encodeWithSelector(OwnerGuard.OwnerGuard_SignatureExpired.selector, deadline));
        guard.cancelSigned(id, deadline, byAlice);
    }

    /// @notice Freezing voids everything queued, refuses new queues, stops the no-wait withdrawals and
    ///         leaves the owner only the brakes.
    function test_freeze_locksTheOwnerKey() public {
        bytes memory call_ = abi.encodeCall(SessionHandler.setDailyLimit, (1e18));
        _queue(address(wallet), call_);
        uint40 epoch = guard.protectionOf(address(wallet)).epoch;

        vm.expectEmit(address(guard));
        emit OwnerGuard.Frozen(address(wallet), KIND_GUARDIAN, epoch + 1);
        vm.prank(guardian);
        guard.freeze(address(wallet));
        assertTrue(guard.protectionOf(address(wallet)).frozen);

        vm.warp(block.timestamp + WAIT);
        bytes memory frozen = abi.encodeWithSelector(OwnerGuard.OwnerGuard_Frozen.selector, address(wallet));
        _expectOwnerReverts(address(wallet), call_, frozen);
        _expectOwnerReverts(address(wallet), _withdrawCall(address(usdc), 1, thief), frozen);
        assertEq(guard.noWaitRemaining(address(wallet), address(usdc)), 0);
        vm.prank(owner);
        vm.expectRevert(frozen);
        guard.queue(address(wallet), address(wallet), call_);

        _expectOwnerRuns(address(wallet), abi.encodeCall(SessionHandler.pause, ()));
    }

    function test_freeze_onlyASecondKey() public {
        vm.prank(owner);
        vm.expectRevert(abi.encodeWithSelector(OwnerGuard.OwnerGuard_NotGuardian.selector, address(wallet), owner));
        guard.freeze(address(wallet));
    }

    /// @notice A passkey freezes by signing, and the signature works once: the freeze moves the epoch.
    function test_freezeSigned_byPasskey_singleUse() public {
        uint48 deadline = _deadline();
        bytes memory approval = _byPasskey(alice, guard.freezeDigest(address(wallet), deadline));
        vm.prank(stranger);
        guard.freezeSigned(address(wallet), deadline, approval);
        assertTrue(guard.protectionOf(address(wallet)).frozen);

        vm.expectRevert(abi.encodeWithSelector(OwnerGuard.OwnerGuard_InvalidApproval.selector, address(wallet)));
        guard.freezeSigned(address(wallet), deadline, approval);
    }

    function test_unfreeze_needsTwoKeys() public {
        vm.prank(guardian);
        guard.freeze(address(wallet));
        bytes memory call_ = abi.encodeCall(OwnerGuard.unfreeze, (address(wallet)));

        _expectOwnerReverts(
            address(guard), call_, abi.encodeWithSelector(OwnerGuard.OwnerGuard_NeedsApproval.selector, address(wallet))
        );
        uint40 epoch = guard.protectionOf(address(wallet)).epoch;
        _expectOwnerRuns(address(guard), _approvedByAlice(address(guard), call_));
        OwnerGuard.Protection memory p = guard.protectionOf(address(wallet));
        assertFalse(p.frozen);
        assertEq(p.epoch, epoch + 1);

        // A second key alone can't unfreeze: the guardian's own call isn't the owner's.
        vm.prank(guardian);
        guard.freeze(address(wallet));
        vm.prank(guardian);
        vm.expectRevert(abi.encodeWithSelector(OwnerGuard.OwnerGuard_NotOwner.selector, address(wallet), guardian));
        guard.unfreeze(address(wallet));
    }

    /*//////////////////////////////////////////////////////////////
                  TWO KEYS AT ONCE: AN APPROVAL ON THE CALL
    //////////////////////////////////////////////////////////////*/

    function test_approval_byPasskey_runsAtOnce() public {
        bytes memory call_ = abi.encodeCall(SessionHandler.setDailyLimit, (1e18));
        vm.expectEmit(address(guard));
        emit OwnerGuard.Approved(address(wallet), address(wallet), call_, KIND_PASSKEY);
        _expectOwnerRuns(address(wallet), _approvedByAlice(address(wallet), call_));
        assertEq(wallet.getConfig().dailyLimitUsd, 1e18);
    }

    function test_approval_byGuardian_runsAtOnce() public {
        _expectOwnerRuns(
            address(wallet), _approvedByGuardian(address(wallet), abi.encodeCall(SessionHandler.addSession, (bob.qx, bob.qy, uint48(block.timestamp + 1 days))))
        );
        assertTrue(wallet.isSessionActive(bob.keyId()));
    }

    function test_approval_singleUse() public {
        bytes memory approved = _approvedByAlice(address(wallet), abi.encodeCall(SessionHandler.setDailyLimit, (1e18)));
        _expectOwnerRuns(address(wallet), approved);
        (bool ok, bytes memory ret) = _asOwner(address(wallet), approved);
        assertFalse(ok);
        assertEq(bytes4(ret), OwnerGuard.OwnerGuard_ApprovalUsed.selector);
    }

    /// @notice An approval is for one call on one contract: moved to another argument or another
    ///         contract, it fails.
    function test_approval_boundToCallAndTarget() public {
        bytes memory signedFor = abi.encodeCall(SessionHandler.setDailyLimit, (1e18));
        uint48 deadline = _deadline();
        bytes memory approval = _byPasskey(alice, guard.approvalDigest(address(wallet), address(wallet), signedFor, deadline));
        bytes memory invalid = abi.encodeWithSelector(OwnerGuard.OwnerGuard_InvalidApproval.selector, address(wallet));

        _expectOwnerReverts(
            address(wallet), _attach(abi.encodeCall(SessionHandler.setDailyLimit, (2e18)), approval, deadline), invalid
        );
        bytes memory add = abi.encodeCall(AgentModule.addAgent, (address(wallet), kani, 1e18, uint48(block.timestamp + 1 days)));
        bytes memory approvalForWallet =
            _byPasskey(alice, guard.approvalDigest(address(wallet), address(wallet), add, deadline));
        _expectOwnerReverts(address(agents), _attach(add, approvalForWallet, deadline), invalid);
    }

    function test_approval_expires() public {
        bytes memory approved = _approvedByAlice(address(wallet), abi.encodeCall(SessionHandler.setDailyLimit, (1e18)));
        uint48 deadline = _deadline();
        vm.warp(deadline + 1);
        _expectOwnerReverts(
            address(wallet), approved, abi.encodeWithSelector(OwnerGuard.OwnerGuard_SignatureExpired.selector, deadline)
        );
    }

    /// @notice Only the owner sends an approved call: a stranger holding the signed calldata gets nothing.
    function test_approval_onlyTheOwnerSends() public {
        bytes memory approved = _approvedByAlice(address(wallet), abi.encodeCall(SessionHandler.setDailyLimit, (1e18)));
        vm.prank(stranger);
        (bool ok,) = address(wallet).call(approved);
        assertFalse(ok);
        _expectOwnerRuns(address(wallet), approved);
    }

    /// @notice An approval is a second key: it doesn't work from the guardian once the guardian is also
    ///         the owner, because then one key would be approving itself.
    function test_approval_guardianThatOwnsIsRefused() public {
        _expectOwnerRuns(
            address(wallet), _approvedByAlice(address(wallet), abi.encodeCall(OwnableUpgradeable.transferOwnership, (guardian)))
        );
        bytes memory approved = _approvedByGuardian(address(wallet), abi.encodeCall(SessionHandler.setDailyLimit, (1e18)));
        vm.prank(guardian);
        (bool ok, bytes memory ret) = address(wallet).call(approved);
        assertFalse(ok);
        assertEq(ret, abi.encodeWithSelector(OwnerGuard.OwnerGuard_InvalidApproval.selector, address(wallet)));
    }

    /// @notice A change that is queued AND then run at once with an approval can't run a second time:
    ///         the approval uses the queued copy up. Otherwise whoever holds the owner key could re-run
    ///         the raise once its wait is over, after the user had lowered the limit again.
    function test_approval_usesUpTheQueuedCopy() public {
        bytes memory raise = abi.encodeCall(SessionHandler.setDailyLimit, (9000e18));
        bytes32 id = _queue(address(wallet), raise);
        bytes memory approved = _approvedByAlice(address(wallet), raise);

        vm.expectEmit(address(guard));
        emit OwnerGuard.Approved(address(wallet), address(wallet), raise, KIND_PASSKEY);
        vm.expectEmit(address(guard));
        emit OwnerGuard.EntryUsed(address(wallet), id);
        _expectOwnerRuns(address(wallet), approved);
        assertEq(guard.entryOf(id).account, address(0), "the queued copy is gone");

        _expectOwnerRuns(address(wallet), _approvedByAlice(address(wallet), abi.encodeCall(SessionHandler.setDailyLimit, (1e18))));
        vm.warp(block.timestamp + WAIT);
        _expectOwnerReverts(address(wallet), raise, _mustWait(address(wallet), raise));
        assertEq(wallet.getConfig().dailyLimitUsd, 1e18);
    }

    /// @notice The same for a withdrawal, and for a setting on the guard itself.
    function test_approval_usesUpTheQueuedCopy_withdrawAndSettings() public {
        bytes memory take = _withdrawCall(address(usdc), 10_000e6, kani);
        bytes32 takeId = _queue(address(wallet), take);
        _expectOwnerRuns(address(wallet), _approvedByAlice(address(wallet), take));
        assertEq(guard.entryOf(takeId).account, address(0));

        bytes memory wait = abi.encodeCall(OwnerGuard.setWait, (address(wallet), 2 days));
        bytes32 waitId = _queue(address(guard), wait);
        _expectOwnerRuns(address(guard), _approvedByGuardian(address(guard), wait));
        assertEq(guard.entryOf(waitId).account, address(0));

        vm.warp(block.timestamp + 2 days);
        _expectOwnerReverts(address(wallet), take, _mustWait(address(wallet), take));
        assertEq(usdc.balanceOf(kani), 10_000e6, "paid once");
    }

    /// @notice An approval with nothing queued uses nothing up and says nothing about an entry.
    function test_approval_withNothingQueued_emitsNoEntryUsed() public {
        bytes memory call_ = abi.encodeCall(SessionHandler.setDailyLimit, (1e18));
        bytes memory approved = _approvedByAlice(address(wallet), call_);
        vm.recordLogs();
        _expectOwnerRuns(address(wallet), approved);
        Vm.Log[] memory logs = vm.getRecordedLogs();
        for (uint256 i = 0; i < logs.length; i++) {
            assertTrue(logs[i].topics[0] != OwnerGuard.EntryUsed.selector, "no EntryUsed");
        }
    }

    function test_approval_withdrawPastTheShare() public {
        _expectOwnerRuns(address(wallet), _approvedByAlice(address(wallet), _withdrawCall(address(usdc), 10_000e6, kani)));
        assertEq(usdc.balanceOf(kani), 10_000e6);
    }

    function test_approval_modules() public {
        bytes memory add = abi.encodeCall(AgentModule.addAgent, (address(wallet), kani, 1e18, uint48(block.timestamp + 1 days)));
        _expectOwnerRuns(address(agents), _approvedByGuardian(address(agents), add));
        assertEq(agents.getAgents(address(wallet)).length, 1);
    }

    /// @notice THE RACE THE APPROVAL FORMAT EXISTS FOR. Whoever holds the third key can't stop two keys
    ///         acting together: a stolen guardian freezes the wallet, and the owner and a passkey still
    ///         replace it -- in one transaction, with nothing to cancel in between.
    function test_twoKeysBeatAStolenGuardian() public {
        vm.prank(guardian); // the guardian has gone rogue
        guard.freeze(address(wallet));

        address newGuardian = makeAddr("new guardian");
        bytes memory replace = abi.encodeCall(OwnerGuard.setGuardian, (address(wallet), newGuardian));
        bytes memory approved = _approvedByAlice(address(guard), replace);

        vm.prank(guardian); // ...and freezes again just before the owner's transaction lands
        guard.freeze(address(wallet));

        _expectOwnerRuns(address(guard), approved);
        assertEq(guard.protectionOf(address(wallet)).guardian, newGuardian);
        _expectOwnerRuns(address(guard), _approvedByAlice(address(guard), abi.encodeCall(OwnerGuard.unfreeze, (address(wallet)))));
        assertFalse(guard.protectionOf(address(wallet)).frozen);
    }

    /// @notice A malformed approval is refused, never treated as no approval.
    function test_approval_malformedFooterReverts() public {
        bytes memory call_ = abi.encodeCall(SessionHandler.setDailyLimit, (1e18));
        bytes memory claimsTooMuch = abi.encodePacked(call_, uint48(1), uint16(60_000), MAGIC);
        _expectOwnerReverts(
            address(wallet), claimsTooMuch, abi.encodeWithSelector(OwnerGuard.OwnerGuard_InvalidApproval.selector, address(wallet))
        );
    }

    /*//////////////////////////////////////////////////////////////
                     GUARDIAN + PASSKEY: RECOVER THE WALLET
    //////////////////////////////////////////////////////////////*/

    function test_recover_handsTheWalletOver() public {
        address newOwner = makeAddr("new owner");
        _queue(address(wallet), abi.encodeCall(SessionHandler.setDailyLimit, (1e18)));
        vm.prank(guardian);
        guard.freeze(address(wallet));
        vm.prank(owner);
        guard.requestTurnOff(address(wallet));

        uint48 deadline = _deadline();
        bytes memory sig = alice.sign(guard.recoverDigest(address(wallet), newOwner, deadline));
        uint40 epoch = guard.protectionOf(address(wallet)).epoch;
        vm.expectEmit(address(guard));
        emit OwnerGuard.Recovered(address(wallet), newOwner, epoch + 1);
        vm.prank(guardian);
        guard.recover(address(wallet), newOwner, deadline, sig);

        assertEq(wallet.owner(), newOwner);
        OwnerGuard.Protection memory p = guard.protectionOf(address(wallet));
        assertFalse(p.frozen, "unfrozen");
        assertEq(p.epoch, epoch + 1, "old entries void");
        assertEq(guard.turnOffAt(address(wallet)), 0, "the thief's turn-off request is gone");

        // The old owner key is nothing now; the new one acts, with protection still on.
        bytes memory call_ = abi.encodeCall(SessionHandler.setDailyLimit, (1e18));
        vm.prank(owner);
        vm.expectRevert();
        wallet.setDailyLimit(1e18);
        vm.prank(newOwner);
        (bool ok, bytes memory ret) = address(wallet).call(call_);
        assertFalse(ok);
        assertEq(bytes4(ret), OwnerGuard.OwnerGuard_MustWait.selector, "the new owner waits like the old one");

        // The same signature can't recover again.
        vm.prank(guardian);
        vm.expectRevert(abi.encodeWithSelector(OwnerGuard.OwnerGuard_InvalidApproval.selector, address(wallet)));
        guard.recover(address(wallet), newOwner, deadline, sig);
    }

    function test_recover_needsTheGuardianAndAPasskey() public {
        uint48 deadline = _deadline();
        bytes memory sig = alice.sign(guard.recoverDigest(address(wallet), thief, deadline));
        bytes memory bobsSig = bob.sign(guard.recoverDigest(address(wallet), thief, deadline));

        vm.prank(owner);
        vm.expectRevert(abi.encodeWithSelector(OwnerGuard.OwnerGuard_NotGuardian.selector, address(wallet), owner));
        guard.recover(address(wallet), thief, deadline, sig);

        vm.prank(guardian);
        vm.expectRevert(abi.encodeWithSelector(OwnerGuard.OwnerGuard_InvalidApproval.selector, address(wallet)));
        guard.recover(address(wallet), thief, deadline, bobsSig);

        vm.prank(guardian);
        vm.expectRevert(abi.encodeWithSelector(OwnerGuard.OwnerGuard_InvalidApproval.selector, address(wallet)));
        guard.recover(address(wallet), kani, deadline, sig); // signed for someone else
        assertEq(wallet.owner(), owner);
    }

    function test_recover_refusesBadNewOwners() public {
        uint48 deadline = _deadline();
        address[3] memory bad = [address(0), address(wallet), guardian];
        for (uint256 i = 0; i < bad.length; i++) {
            bytes memory sig = alice.sign(guard.recoverDigest(address(wallet), bad[i], deadline));
            vm.prank(guardian);
            vm.expectRevert(abi.encodeWithSelector(OwnerGuard.OwnerGuard_InvalidNewOwner.selector, bad[i]));
            guard.recover(address(wallet), bad[i], deadline, sig);
        }
    }

    /// @notice An expired passkey is no second key.
    function test_recover_expiredPasskeyRefused() public {
        vm.warp(block.timestamp + 90 days + 1);
        uint48 deadline = _deadline();
        bytes memory sig = alice.sign(guard.recoverDigest(address(wallet), kani, deadline));
        vm.prank(guardian);
        vm.expectRevert(abi.encodeWithSelector(OwnerGuard.OwnerGuard_InvalidApproval.selector, address(wallet)));
        guard.recover(address(wallet), kani, deadline, sig);
    }

    /*//////////////////////////////////////////////////////////////
                          TURNING PROTECTION OFF
    //////////////////////////////////////////////////////////////*/

    function test_turnOff_withTwoKeys_atOnce() public {
        _expectOwnerRuns(address(guard), _approvedByAlice(address(guard), abi.encodeCall(OwnerGuard.turnOff, (address(wallet)))));
        assertFalse(guard.isOn(address(wallet)));
        _expectOwnerRuns(address(wallet), _withdrawCall(address(usdc), 10_000e6, kani));
    }

    /// @notice The owner alone can always leave, but only after TURN_OFF_DELAY, and a lone second key
    ///         can't stop it -- not by cancelling, not by freezing.
    function test_turnOff_alone_afterTheDelay_unstoppableByOneKey() public {
        bytes memory off = abi.encodeCall(OwnerGuard.turnOff, (address(wallet)));
        _expectOwnerReverts(
            address(guard), off, abi.encodeWithSelector(OwnerGuard.OwnerGuard_NoTurnOffRequest.selector, address(wallet))
        );

        vm.prank(owner);
        guard.requestTurnOff(address(wallet));
        uint48 at = uint48(block.timestamp + guard.TURN_OFF_DELAY());
        assertEq(guard.turnOffAt(address(wallet)), at);

        vm.prank(guardian);
        guard.freeze(address(wallet)); // a rogue guardian can't stop it this way...
        vm.prank(guardian);
        vm.expectRevert(abi.encodeWithSelector(OwnerGuard.OwnerGuard_NotOwner.selector, address(wallet), guardian));
        guard.cancelTurnOff(address(wallet)); // ...nor this one

        vm.warp(at - 1);
        _expectOwnerReverts(address(guard), off, abi.encodeWithSelector(OwnerGuard.OwnerGuard_TurnOffNotReady.selector, at));
        vm.warp(at);
        _expectOwnerRuns(address(guard), off);
        assertFalse(guard.isOn(address(wallet)));
        _expectOwnerRuns(address(wallet), _withdrawCall(address(usdc), 10_000e6, kani));
    }

    /// @notice The user, who holds the owner key AND a second key, calls a thief's request off.
    function test_cancelTurnOff_needsTwoKeys() public {
        vm.prank(owner);
        guard.requestTurnOff(address(wallet));
        bytes memory call_ = abi.encodeCall(OwnerGuard.cancelTurnOff, (address(wallet)));
        _expectOwnerReverts(
            address(guard), call_, abi.encodeWithSelector(OwnerGuard.OwnerGuard_NeedsApproval.selector, address(wallet))
        );
        _expectOwnerRuns(address(guard), _approvedByGuardian(address(guard), call_));
        assertEq(guard.turnOffAt(address(wallet)), 0);
    }

    /// @notice A pending request can't be pushed back: a thief sharing the owner key could otherwise keep
    ///         the real owner's way out from ever arriving. Once it has expired, a new one may be made.
    function test_requestTurnOff_cantBePushedBack() public {
        vm.prank(owner);
        guard.requestTurnOff(address(wallet));
        uint48 at = guard.turnOffAt(address(wallet));

        vm.warp(block.timestamp + 10 days);
        vm.prank(owner);
        vm.expectRevert(abi.encodeWithSelector(OwnerGuard.OwnerGuard_TurnOffAlreadyRequested.selector, at));
        guard.requestTurnOff(address(wallet));

        vm.warp(uint256(at) + guard.READY_FOR() + 1);
        vm.prank(owner);
        guard.requestTurnOff(address(wallet));
        assertEq(guard.turnOffAt(address(wallet)), block.timestamp + guard.TURN_OFF_DELAY());
    }

    function test_turnOff_requestExpires() public {
        vm.prank(owner);
        guard.requestTurnOff(address(wallet));
        vm.warp(block.timestamp + guard.TURN_OFF_DELAY() + guard.READY_FOR() + 1);
        _expectOwnerReverts(
            address(guard),
            abi.encodeCall(OwnerGuard.turnOff, (address(wallet))),
            abi.encodeWithSelector(OwnerGuard.OwnerGuard_TurnOffExpired.selector, address(wallet))
        );
    }

    /// @notice Off, then on again (by the owner's own execute, unrestricted while off): nothing queued
    ///         before survives.
    function test_turnOff_thenOnAgain_startsClean() public {
        bytes memory call_ = abi.encodeCall(SessionHandler.setDailyLimit, (1e18));
        _queue(address(wallet), call_);
        _expectOwnerRuns(address(guard), _approvedByAlice(address(guard), abi.encodeCall(OwnerGuard.turnOff, (address(wallet)))));

        bytes memory setup = abi.encodePacked(address(guard), uint256(0), abi.encodeCall(OwnerGuard.setup, (WAIT, SHARE, guardian)));
        _expectOwnerRuns(address(wallet), abi.encodeCall(SessionHandler.execute, (bytes32(0), setup)));
        assertTrue(guard.isOn(address(wallet)));

        vm.warp(block.timestamp + WAIT);
        _expectOwnerReverts(address(wallet), call_, _mustWait(address(wallet), call_));
    }

    /*//////////////////////////////////////////////////////////////
                              SETTINGS
    //////////////////////////////////////////////////////////////*/

    function test_settings_wait() public {
        bytes memory setGuardian = abi.encodeCall(OwnerGuard.setGuardian, (address(wallet), kani));
        _expectOwnerReverts(address(guard), setGuardian, _mustWait(address(guard), setGuardian));
        _queue(address(guard), setGuardian);
        vm.warp(block.timestamp + WAIT);
        _expectOwnerRuns(address(guard), setGuardian);
        assertEq(guard.protectionOf(address(wallet)).guardian, kani);

        bytes memory setWait = abi.encodeCall(OwnerGuard.setWait, (address(wallet), 2 hours));
        _expectOwnerRuns(address(guard), _approvedByAlice(address(guard), setWait));
        assertEq(guard.protectionOf(address(wallet)).waitSeconds, 2 hours);

        vm.prank(stranger);
        vm.expectRevert(abi.encodeWithSelector(OwnerGuard.OwnerGuard_NotOwner.selector, address(wallet), stranger));
        guard.setNoWaitBps(address(wallet), 10_000);
    }

    function test_settings_validated() public {
        _expectOwnerReverts(
            address(guard),
            _approvedByAlice(address(guard), abi.encodeCall(OwnerGuard.setGuardian, (address(wallet), owner))),
            abi.encodeWithSelector(OwnerGuard.OwnerGuard_InvalidGuardian.selector, owner)
        );
        _expectOwnerReverts(
            address(guard),
            _approvedByAlice(address(guard), abi.encodeCall(OwnerGuard.setWait, (address(wallet), 0))),
            abi.encodeWithSelector(OwnerGuard.OwnerGuard_InvalidWait.selector, 0)
        );
    }

    /*//////////////////////////////////////////////////////////////
                         THE WALLET'S PASSKEY CHECK
    //////////////////////////////////////////////////////////////*/

    function test_isPasskeySignature() public {
        bytes32 hash = keccak256("anything");
        assertTrue(wallet.isPasskeySignature(hash, alice.sign(hash)));
        assertFalse(wallet.isPasskeySignature(hash, bob.sign(hash)), "a key the wallet doesn't hold");
        assertFalse(wallet.isPasskeySignature(keccak256("other"), alice.sign(hash)), "another hash");
        assertFalse(wallet.isPasskeySignature(hash, hex"1234"), "too short");
        assertFalse(
            wallet.isPasskeySignature(hash, alice.encode(alice.assertion(hash, PasskeyHelper.UP))),
            "no user verification"
        );
        vm.warp(block.timestamp + 90 days + 1);
        assertFalse(wallet.isPasskeySignature(hash, alice.sign(hash)), "expired");
    }

    /*//////////////////////////////////////////////////////////////
                                 FUZZ
    //////////////////////////////////////////////////////////////*/

    /// @notice However much a thief deposits first, the most they can take at once leaves them worse
    ///         off than taking the share of the user's own funds.
    function testFuzz_inflatingNeverPays(uint256 userFunds, uint256 deposit, uint16 share) public {
        share = uint16(bound(share, 1, 9_999));
        userFunds = bound(userFunds, 0, 1e30);
        deposit = bound(deposit, 1, 1e30);
        SessionHandler target = _deploy(SHFactory.Protection(WAIT, share, guardian), alice);
        deal(address(usdc), address(target), userFunds);
        deal(address(usdc), thief, deposit);
        vm.prank(thief);
        usdc.transfer(address(target), deposit);

        uint256 most = guard.noWaitRemaining(address(target), address(usdc));
        vm.prank(owner);
        target.withdraw(address(usdc), most, thief);
        // (taken - deposit) * 10_000 <= userFunds * share
        if (most > deposit) assertLe((most - deposit) * 10_000, userFunds * share);
    }

    /// @notice The owner key alone, withdrawing any amounts at any times, never takes more of a token in
    ///         one window than the share of the balance noted when the window began -- replayed against
    ///         a model of the rule, which also says exactly which withdrawals go through.
    function testFuzz_ownerAloneStaysWithinTheShare(uint256 seed) public {
        uint256 windowStart;
        uint256 snapshot;
        uint256 used;
        for (uint256 i = 0; i < 16; i++) {
            uint256 r = uint256(keccak256(abi.encode(seed, i)));
            if (r % 4 == 0) {
                vm.warp(block.timestamp + (r >> 8) % 2 days);
                continue;
            }
            if (r % 4 == 1) {
                usdc.mint(address(wallet), (r >> 8) % 5_000e6);
                continue;
            }
            uint256 balance = usdc.balanceOf(address(wallet));
            uint256 amount = (r >> 8) % (balance / 5 + 2);

            // The model.
            uint256 mStart = windowStart;
            uint256 mUsed = used;
            uint256 mSnapshot = snapshot;
            if (mStart == 0 || block.timestamp >= mStart + 1 days) {
                mStart = block.timestamp;
                mUsed = 0;
                mSnapshot = balance;
            }
            bool fits = mUsed + amount <= mSnapshot * SHARE / 10_000;

            (bool ok, bytes memory ret) = _asOwner(address(wallet), _withdrawCall(address(usdc), amount, thief));
            assertEq(ok, fits, "the guard and the model disagree");
            if (ok) {
                (windowStart, used, snapshot) = (mStart, mUsed + amount, mSnapshot);
                assertLe(used * 10_000, snapshot * SHARE, "past the share");
            } else {
                assertEq(bytes4(ret), OwnerGuard.OwnerGuard_MustWait.selector);
            }
        }
    }
}
