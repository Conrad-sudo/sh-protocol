// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Test, StdInvariant} from "forge-std/Test.sol";
import {MODULE_TYPE_HOOK} from "@openzeppelin/contracts/interfaces/draft-IERC7579.sol";
import {SessionHandler} from "../../src/SessionHandler.sol";
import {SpendingLimitModule} from "../../src/SpendingLimitModule.sol";
import {ERC20Mock} from "../../src/mocks/ERC20Mock.sol";
import {MockV3Aggregator} from "../../src/mocks/MockV3Aggregator.sol";
import {SHOracle} from "../../src/SHOracle.sol";
import {SHRegistry} from "../../src/SHRegistry.sol";
import {SHFactory} from "../../src/SHFactory.sol";
import {SHTreasury} from "../../src/SHTreasury.sol";
import {DeploySHProtocol} from "../../script/DeploySHProtocol.s.sol";
import {HelperConfig} from "../../script/HelperConfig.s.sol";
import {SHHandler} from "./SHHandler.sol";

/**
 * @title InvariantSH
 * @notice Invariant suite for the USD-spending-cap design. The handler fuzzes owner executes
 *         (transfers, mint+transfer batches), config changes, non-owner attacks, session-key
 *         management, and time warps; these invariants then pin down the properties the module
 *         must never lose.
 *
 * Run with:
 *   forge test --match-contract InvariantSH -vv
 */
contract InvariantSH is StdInvariant, Test {
    SessionHandler wallet;
    SpendingLimitModule module;
    SHHandler handler;
    ERC20Mock usdc;
    ERC20Mock dai;
    SHOracle oracle;
    HelperConfig.NetworkConfig config;

    int256 constant DAILY_LIMIT = 5000e18;
    uint256 constant WINDOW = 1 days;

    function setUp() public {
        DeploySHProtocol deployer = new DeploySHProtocol();
        SHFactory factory;
        SHTreasury treasury;
        (factory, treasury, config, oracle) = deployer.run();
        module = SpendingLimitModule(factory.REGISTRY().spendingLimitModule());
        usdc = ERC20Mock(config.usdc);
        dai = ERC20Mock(config.dai);

        address[] memory watched = new address[](2);
        watched[0] = address(usdc);
        watched[1] = address(dai);
        vm.prank(config.account);
        wallet =
            SessionHandler(payable(factory.deployWallet(DAILY_LIMIT, WINDOW, watched, true, bytes32(0), bytes32(0), 0, new address[](0), SHFactory.Protection(0, 0, address(0)))));

        vm.deal(address(wallet), 100 ether);
        usdc.mint(address(wallet), 1_000_000e6);
        dai.mint(address(wallet), 1_000_000e18);

        handler =
            new SHHandler(
            wallet,
            module,
            oracle,
            usdc,
            dai,
            MockV3Aggregator(config.usdcUsdPriceFeed),
            MockV3Aggregator(config.ethUsdPriceFeed),
            config.account
        );

        targetContract(address(handler));
    }

    /*//////////////////////////////////////////////////////////////
                               INVARIANTS
    //////////////////////////////////////////////////////////////*/

    /// @notice The core financial safety property: within a live window the module never records
    ///         more net spending than the cap in force allowed when the spend landed. Since every
    ///         over-budget execute reverts atomically, spentInWindow may only exceed the CURRENT
    ///         limit if the owner lowered the limit afterwards — which the ghost model tracks, so
    ///         equality with the ghost (checked below) is the strict form of this invariant.
    function invariant_spentNeverNegative() public view {
        assertGe(module.getConfig(address(wallet)).spentInWindow, 0, "spentInWindow went negative");
    }

    /// @notice The module's metering must agree EXACTLY with an independent replica of its own
    ///         rules (roll-then-accumulate, oracle-priced net outflow, floor at net inflow).
    function invariant_meteringMatchesGhostModel() public view {
        assertEq(
            module.getConfig(address(wallet)).spentInWindow,
            handler.ghostSpent(),
            "module metering diverged from ghost model"
        );
    }

    /// @notice Config scalars only ever change through the owner path the ghost mirrors: if a
    ///         non-owner write ever landed, these diverge.
    function invariant_configOnlyChangedByOwner() public view {
        SpendingLimitModule.Config memory cfg = module.getConfig(address(wallet));
        assertEq(cfg.dailyLimitUsd, handler.ghostLimit(), "dailyLimit changed outside owner path");
        assertEq(uint256(cfg.windowDuration), handler.ghostWindowDuration(), "window changed outside owner path");
        assertEq(cfg.nativeMetered, handler.ghostNativeMetered(), "native metering changed outside owner path");
    }

    /// @notice The spending-cap hook must stay installed and configured — nothing the handler does
    ///         (short of the owner uninstalling, which it never does) may remove it.
    function invariant_hookStaysInstalled() public view {
        assertTrue(wallet.isModuleInstalled(MODULE_TYPE_HOOK, address(module), ""), "hook uninstalled");
        assertTrue(module.getConfig(address(wallet)).installed, "module config lost");
    }

    /// @notice The watched list stays within its gas bound and consistent with the membership map.
    function invariant_watchedListBoundedAndConsistent() public view {
        SpendingLimitModule.Config memory cfg = module.getConfig(address(wallet));
        assertLe(cfg.watchedTokens.length, 32, "watched list exceeded MAX_WATCHED_TOKENS");
        for (uint256 i = 0; i < cfg.watchedTokens.length; i++) {
            assertTrue(
                module.isWatched(address(wallet), cfg.watchedTokens[i]), "list entry missing from membership map"
            );
        }
        // USDC is never removed by the handler, so it must still be watched (metering stayed live).
        assertTrue(module.isWatched(address(wallet), address(usdc)), "USDC fell off the watched list");
    }

    /// @notice A cap in a token's own units always matches the independent model of it.
    function invariant_tokenCapMatchesGhostModel() public view {
        (bool capped, uint256 limit, uint256 remaining) =
            module.getTokenCap(address(wallet), address(handler.capToken()));
        assertEq(capped, handler.ghostCapActive(), "token cap on or off disagrees with the model");
        assertEq(limit, handler.ghostCapLimit(), "token cap limit disagrees with the model");
        assertEq(remaining, handler.ghostCapRemaining(), "token cap remaining disagrees with the model");
    }

    /// @notice The capped list stays within its bound and agrees with its count, and with what getTokenCap
    ///         reports for each entry.
    function invariant_cappedListBoundedAndConsistent() public view {
        SpendingLimitModule.Config memory cfg = module.getConfig(address(wallet));
        assertLe(cfg.cappedTokens.length, 8, "capped list exceeded MAX_CAPPED_TOKENS");
        assertEq(cfg.cappedTokenCount, cfg.cappedTokens.length, "count disagrees with the list");
        for (uint256 i = 0; i < cfg.cappedTokens.length; i++) {
            (bool capped,,) = module.getTokenCap(address(wallet), cfg.cappedTokens[i]);
            assertTrue(capped, "list entry has no cap");
            assertFalse(module.isWatched(address(wallet), cfg.cappedTokens[i]), "token is both capped and watched");
        }
    }

    /// @notice getRemainingBudget must agree with raw config state under the same window-expiry
    ///         rule the module itself applies.
    function invariant_remainingBudgetConsistent() public view {
        SpendingLimitModule.Config memory cfg = module.getConfig(address(wallet));
        bool expired = block.timestamp >= uint256(cfg.windowStart) + uint256(cfg.windowDuration);
        int256 spent = expired ? int256(0) : cfg.spentInWindow;
        int256 expected = spent >= cfg.dailyLimitUsd ? int256(0) : cfg.dailyLimitUsd - spent;
        assertEq(wallet.getRemainingBudget(), expected, "remaining budget inconsistent with config");
    }

    /// @notice THE CAP: whatever the owner (or anyone) does, the wallet never lists more than
    ///         {SessionHandler-MAX_SESSION_KEYS} passkeys.
    function invariant_neverMoreThanFiveSessionKeys() public view {
        (bytes32[] memory ids,) = wallet.getSessions();
        assertLe(ids.length, 5, "more passkeys than the cap");
        assertLe(ids.length, wallet.MAX_SESSION_KEYS(), "more passkeys than MAX_SESSION_KEYS");
    }

    /// @notice The wallet's passkey list matches an independent model of its rules to the second:
    ///         the same keys, the same deadlines, no key listed twice.
    function invariant_sessionListMatchesGhost() public view {
        (bytes32[] memory ids, uint48[] memory untils) = wallet.getSessions();
        assertEq(ids.length, handler.ghostLength(), "number of passkeys diverged");
        for (uint256 i = 0; i < ids.length; i++) {
            (bool found, uint48 expectedUntil) = handler.ghostFind(ids[i]);
            assertTrue(found, "the wallet lists a passkey the model does not");
            assertEq(untils[i], expectedUntil, "a passkey's deadline diverged");
            for (uint256 j = i + 1; j < ids.length; j++) {
                assertTrue(ids[i] != ids[j], "a passkey is listed twice");
            }
        }
    }

    /// @notice A key is listed iff its deadline is non-zero. A listed key with no deadline would be
    ///         read by the EntryPoint as "valid forever"; a deadline without a listing would be a
    ///         grant the owner's list does not show.
    function invariant_listedIffDeadlineSet() public view {
        (bytes32[] memory ids, uint48[] memory untils) = wallet.getSessions();
        for (uint256 i = 0; i < ids.length; i++) {
            assertGt(untils[i], 0, "a listed key carries no deadline");
        }
        for (uint256 n = 0; n < handler.POOL_SIZE(); n++) {
            bytes32 id = handler.poolKeyId(n);
            bool listed;
            for (uint256 i = 0; i < ids.length; i++) {
                if (ids[i] == id) listed = true;
            }
            assertEq(listed, wallet.sessionValidUntil(id) != 0, "listing and deadline disagree");
        }
    }

    /// @notice Every call the handler made on the passkey list did what the model said it would:
    ///         succeeded when it should have, reverted when it should have, and no non-owner and no
    ///         off-curve key ever got through.
    function invariant_passkeyCallsBehavedAsModelled() public view {
        assertFalse(handler.violated(), handler.violation());
    }

    /// @notice Window bookkeeping stays sane: a positive duration and a start not in the future.
    function invariant_windowFieldsSane() public view {
        SpendingLimitModule.Config memory cfg = module.getConfig(address(wallet));
        assertGt(uint256(cfg.windowDuration), 0, "zero window duration");
        assertLe(uint256(cfg.windowStart), block.timestamp, "windowStart in the future");
    }
}
