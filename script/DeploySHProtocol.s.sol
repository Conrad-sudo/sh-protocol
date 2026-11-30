//SPDX-License-Identifier:MIT
pragma solidity ^0.8.24;
import {Script} from "forge-std/Script.sol";
import {HelperConfig} from "./HelperConfig.s.sol";
import {SHOracle} from "../src/SHOracle.sol";
import {SHTreasury} from "../src/SHTreasury.sol";
import {SHRegistry} from "../src/SHRegistry.sol";
import {SHFactory} from "../src/SHFactory.sol";
import {SessionHandler} from "../src/SessionHandler.sol";
import {IIdentityRegistry} from "../src/interfaces/IIdentityRegistry.sol";
import {AggregatorV3Interface} from "../src/interfaces/AggregatorV3Interface.sol";
import {SpendingLimitModule} from "../src/SpendingLimitModule.sol";
import {RecurringPaymentModule} from "../src/RecurringPaymentModule.sol";
import {AgentModule} from "../src/AgentModule.sol";
import {PayeeGuard} from "../src/PayeeGuard.sol";
import {OwnerGuard} from "../src/OwnerGuard.sol";
import {SwapRouter02Check} from "../src/appchecks/SwapRouter02Check.sol";
import {V3PositionManagerCheck} from "../src/appchecks/V3PositionManagerCheck.sol";
import {V2RouterCheck} from "../src/appchecks/V2RouterCheck.sol";
import {WrappedNativeCheck} from "../src/appchecks/WrappedNativeCheck.sol";
import {ReputationCheck} from "../src/appchecks/ReputationCheck.sol";
import "./Constants.s.sol";

/**
 * @title DeploySHProtocol
 * @notice Deployment script for the SessionHandler protocol's shared infrastructure
 * @dev Retrieves network configuration from HelperConfig and deploys the SHTreasury, SHOracle,
 *      SHRegistry, SpendingLimitModule, RecurringPaymentModule, AgentModule and SHFactory. Individual
 *      SessionHandler wallets are deployed later via SHFactory.deployWallet(), each with the three
 *      modules installed.
 *
 *      SHTreasury is the protocol's single admin root and is therefore deployed FIRST, so its
 *      address can be passed as the `owner` argument to the oracle, registry, and factory. Every
 *      one of them is born already owned by the treasury — no transferOwnership step, and no
 *      window in which the deployer EOA owns a live contract. The one back-reference the treasury
 *      needs (the registry it administers) is wired in afterwards with setRegistry, which is
 *      write-once.
 *
 *      Ownership graph after this script:
 *        config.account → SHTreasury → { SHRegistry, SHOracle, SHFactory }
 *
 *      Deployment is broadcast as config.account so that account becomes the Ownable owner of
 *      SHTreasury, and thereby the root of everything below it.
 *
 *      Supported networks are determined by HelperConfig:
 *      - Anvil (chainid 31337): deploys a local EntryPoint and uses the default anvil account
 *      - Live networks: uses the canonical ERC-4337 EntryPoint and the configured account
 */
contract DeploySHProtocol is Script {
    /// @notice The protocol fee's bounds and starting value, in USD with 18 decimals. SHRegistry
    ///         takes wei (whole gwei), so {run} converts these through the chain's native price feed
    ///         at deploy time, giving every chain the same dollar range in its own native token. The
    ///         keeper fee's dollar figures differ per chain, so they live in HelperConfig.
    /// @dev The bounds are immutable once deployed and so drift in dollar terms as the native price
    ///      moves. The 20x gap is the room for that: the starting fee sits near the floor, so the
    ///      native price can triple before the floor forces the fee up, and fall ~6x before the
    ///      ceiling forces it down.
    uint256 public constant MIN_PROTOCOL_FEE_USD = 0.005e18;
    uint256 public constant MAX_PROTOCOL_FEE_USD = 0.1e18;
    uint256 public constant INITIAL_PROTOCOL_FEE_USD = 0.015e18;
    string public constant AGENT_URI = "ipfs://QmZyYpLh7qjH1n9Zt2Xqj8Vh5v6s9z5X7w8y9z0a1b2c3/metadata.json";

    /**
     * @notice Deploys the SHOracle, SHTreasury, and SHFactory and returns them alongside the network config
     * @dev Fetches the EntryPoint address and deployer account from HelperConfig, then
     *      broadcasts all deployments as config.account so that address becomes the owner.
     *
     *      Deployment steps:
     *      1. Instantiate HelperConfig to resolve chain-specific configuration
     *      2. Broadcast as config.account to set it as the Ownable owner of the treasury
     *      3. Deploy SHTreasury first, then SHOracle and SHRegistry owned by it, wire the registry
     *         back into the treasury, then the three modules (registered on the registry) and
     *         SHFactory
     *
     * @return factory  The newly deployed SHFactory used to deploy individual SessionHandler wallets
     * @return treasury The newly deployed SHTreasury that owns the registry, oracle, and factory
     * @return config   The resolved NetworkConfig containing the entryPoint address and deployer account
     * @return oracle   The newly deployed SHOracle
     */
    function run()
        external
        returns (SHFactory factory, SHTreasury treasury, HelperConfig.NetworkConfig memory config, SHOracle oracle)
    {
        HelperConfig helperConfig = new HelperConfig();
        config = helperConfig.getConfig();

        // Build parallel token/feed arrays for SHOracle.
        // address(0) registers native ETH. Pairs with a zero feed are skipped inside the constructor,
        // so it is safe to pass address(0) feed entries for tokens unavailable on the current network.
        // One slot for native plus one per token in NetworkConfig: a token left out here is unpriced,
        // and the spending-limit hook then refuses to watch it (SpendingLimitModule_TokenNotPriced)
        // even though the app offers it. test_everyConfiguredTokenIsPriced holds the two together.
        address[] memory tokens = new address[](23);
        address[] memory priceFeeds = new address[](23);
        uint256[] memory heartbeats = new uint256[](23);
        tokens[0] = address(0);

        if (block.chainid == BSC_CHAIN_ID) {
            priceFeeds[0] = config.bnbUsdPriceFeed;
            heartbeats[0] = config.bnbHeartbeat;
        } else if (
            block.chainid == MAINNET_CHAIN_ID || block.chainid == SEPOLIA_CHAIN_ID || block.chainid == LOCAL_CHAIN_ID
                || block.chainid == ARB_CHAIN_ID || block.chainid == BASE_CHAIN_ID // both L2s pay gas in ETH
        ) {
            priceFeeds[0] = config.ethUsdPriceFeed;
            heartbeats[0] = config.ethHeartbeat;
        }

        tokens[1] = config.usdc;
        priceFeeds[1] = config.usdcUsdPriceFeed;
        heartbeats[1] = config.usdcHeartbeat;
        tokens[2] = config.dai;
        priceFeeds[2] = config.daiUsdPriceFeed;
        heartbeats[2] = config.daiHeartbeat;
        tokens[3] = config.aave;
        priceFeeds[3] = config.aaveUsdPriceFeed;
        heartbeats[3] = config.aaveHeartbeat;
        tokens[4] = config.link;
        priceFeeds[4] = config.linkUsdPriceFeed;
        heartbeats[4] = config.linkHeartbeat;
        tokens[5] = config.oneinch;
        priceFeeds[5] = config.oneinchUsdPriceFeed;
        heartbeats[5] = config.oneinchHeartbeat;
        tokens[6] = config.ape;
        priceFeeds[6] = config.apeUsdPriceFeed;
        heartbeats[6] = config.apeHeartbeat;
        tokens[7] = config.arb;
        priceFeeds[7] = config.arbUsdPriceFeed;
        heartbeats[7] = config.arbHeartbeat;
        tokens[8] = config.wbnb;
        priceFeeds[8] = config.bnbUsdPriceFeed;
        heartbeats[8] = config.bnbHeartbeat;
        tokens[9] = config.wbtc;
        priceFeeds[9] = config.btcUsdPriceFeed;
        heartbeats[9] = config.btcHeartbeat;
        tokens[10] = config.comp;
        priceFeeds[10] = config.compUsdPriceFeed;
        heartbeats[10] = config.compHeartbeat;
        tokens[11] = config.crv;
        priceFeeds[11] = config.crvUsdPriceFeed;
        heartbeats[11] = config.crvHeartbeat;
        tokens[12] = config.ens;
        priceFeeds[12] = config.ensUsdPriceFeed;
        heartbeats[12] = config.ensHeartbeat;
        tokens[13] = config.sand;
        priceFeeds[13] = config.sandUsdPriceFeed;
        heartbeats[13] = config.sandHeartbeat;
        tokens[14] = config.sushi;
        priceFeeds[14] = config.sushiUsdPriceFeed;
        heartbeats[14] = config.sushiHeartbeat;
        tokens[15] = config.wtao;
        priceFeeds[15] = config.wtaoUsdPriceFeed;
        heartbeats[15] = config.wtaoHeartbeat;
        tokens[16] = config.uni;
        priceFeeds[16] = config.uniUsdPriceFeed;
        heartbeats[16] = config.uniHeartbeat;
        tokens[17] = config.yfi;
        priceFeeds[17] = config.yfiUsdPriceFeed;
        heartbeats[17] = config.yfiHeartbeat;
        tokens[18] = config.weth;
        priceFeeds[18] = config.ethUsdPriceFeed;
        heartbeats[18] = config.ethHeartbeat;
        tokens[19] = config.usdt;
        priceFeeds[19] = config.usdtUsdPriceFeed;
        heartbeats[19] = config.usdtHeartbeat;
        tokens[20] = config.wavax;
        priceFeeds[20] = config.wavaxUsdPriceFeed;
        heartbeats[20] = config.wavaxHeartbeat;
        tokens[21] = config.imx;
        priceFeeds[21] = config.imxUsdPriceFeed;
        heartbeats[21] = config.imxHeartbeat;
        tokens[22] = config.cake;
        priceFeeds[22] = config.cakeUsdPriceFeed;
        heartbeats[22] = config.cakeHeartbeat;

        // Both fees in wei, at this chain's current native price. priceFeeds[0] is the native feed.
        // The protocol fee's dollar range is the same everywhere; the keeper fee's is per chain.
        SHRegistry.FeeBounds memory protocolFee =
            _feeBounds(INITIAL_PROTOCOL_FEE_USD, MIN_PROTOCOL_FEE_USD, MAX_PROTOCOL_FEE_USD, priceFeeds[0]);
        SHRegistry.FeeBounds memory keeperFee =
            _feeBounds(config.keeperFeeUsd, config.minKeeperFeeUsd, config.maxKeeperFeeUsd, priceFeeds[0]);

        vm.deal(config.account, 100 ether); // Fund the deployer account with 100 ETH for deployment costs

        // Broadcast as config.account so it becomes the Ownable owner of SHTreasury — and, through
        // it, the root of the registry, oracle, and factory deployed below.
        vm.startBroadcast(config.account);

        // 1. The admin root, deployed first so its address can own everything that follows.
        treasury = new SHTreasury();

        // 2. Price oracle, born owned by the treasury (feed admin runs through its passthroughs).
        oracle = new SHOracle(address(treasury), config.sequencerUptimeFeed, tokens, priceFeeds, heartbeats);

        // 3. Register the protocol's agent, whose id the registry records.
        uint256 agentId = IIdentityRegistry(config.identityRegistry).register(AGENT_URI);

        // 3b. The app checks wallets start with: the apps Mitfah's passkeys and agents may call on this
        //     chain. Registered by the registry's constructor with no delay; every later one waits
        //     SHRegistry.APP_CHECK_TIMELOCK.
        SHRegistry.AppCheckEntry[] memory appChecks = _deployAppChecks(config);

        // 4. Config registry, owned by the treasury and paying fees to it. It carries every address
        //    a deployed wallet needs, so the factory below stores none of them itself.
        SHRegistry registry = new SHRegistry(
            address(treasury),
            protocolFee,
            keeperFee,
            address(treasury),
            address(oracle),
            config.reputationRegistry,
            config.identityRegistry,
            config.entryPoint,
            agentId,
            appChecks
        );

        // 5. Wire the registry back into the treasury. Write-once, so this fixes the pairing.
        treasury.setRegistry(address(registry));

        // 5b. The owner-key guard: the opt-in wait and guardian a wallet can choose at deploy. No owner,
        //     no constructor arguments, nothing to register: the factory below bakes it into the wallet
        //     implementation, and the modules ask each wallet for it.
        OwnerGuard ownerGuard = new OwnerGuard();

        // 6. The ERC-7579 spending-limit hook. It must come AFTER the registry: its constructor reads
        //    priceOracle() off the registry to fail loudly on a mis-wired deployment. That is exactly
        //    why the module is not a registry constructor argument — the two would be mutually
        //    undeployable. It is registered in the step below instead.
        //    The PayeeGuard it calls holds passkeys' and agents' executions to each wallet's contacts;
        //    it reads the app checks and the oracle off the registry, so it comes after it too.
        PayeeGuard payeeGuard = new PayeeGuard(address(registry));
        SpendingLimitModule module = new SpendingLimitModule(address(registry), address(payeeGuard));
        treasury.setSpendingLimitModule(address(module));

        // 6b. The recurring-payment executor, installed on every wallet the factory deploys. It
        //     reads nothing at construction; it is registered the same way as the hook, for symmetry.
        RecurringPaymentModule recurringModule = new RecurringPaymentModule();
        treasury.setRecurringPaymentModule(address(recurringModule));

        // 6c. The agent validator, installed on every wallet the factory deploys, holding no agents
        //     until a wallet's owner adds one. No constructor arguments: it reads all it needs from
        //     each wallet.
        AgentModule agentModule = new AgentModule();
        treasury.setAgentModule(address(agentModule));

        // 7. Factory, owned by the treasury. It reads the EntryPoint and the modules from the
        //    registry, so beyond owner + registry it takes only this chain's starting gas ceilings and
        //    the owner-key guard, both fixed into every wallet it deploys.
        factory = new SHFactory(
            address(treasury),
            address(registry),
            SessionHandler.GasCeilings({maxOpGasCost: config.maxOpGasCost, sessionGasBudget: config.sessionGasBudget}),
            address(ownerGuard)
        );

        // 8. Record the factory on the registry for off-chain discoverability.
        treasury.setFactory(address(factory));

        vm.stopBroadcast();
    }

    /**
     * @notice Deploys this chain's app checks and returns them as the registry's starting entries.
     * @dev Every chain gets its wrapped native token's check (WBNB on BSC, WETH elsewhere, where there
     *      is one) and the ERC-8004 Reputation Registry's. The exchange Mitfah trades on gets its own:
     *      SwapRouter02 and the V3 position manager on the Uniswap V3 chains, PancakeSwap's V2 router on
     *      BSC. A bare Anvil node has no exchange. The checks read their app at construction, so this
     *      must run on the chain (or a fork of it), never against a guess.
     */
    function _deployAppChecks(HelperConfig.NetworkConfig memory config)
        internal
        returns (SHRegistry.AppCheckEntry[] memory entries)
    {
        entries = new SHRegistry.AppCheckEntry[](5);
        uint256 count;
        address wrappedNative = block.chainid == BSC_CHAIN_ID ? config.wbnb : config.weth;
        if (wrappedNative != address(0)) {
            entries[count++] = _entry(address(new WrappedNativeCheck(wrappedNative)));
        }
        entries[count++] = _entry(address(new ReputationCheck(config.reputationRegistry)));
        (address swapRouter, address positionManager, address v2Router) = _exchangeContracts();
        if (swapRouter != address(0)) entries[count++] = _entry(address(new SwapRouter02Check(swapRouter)));
        if (positionManager != address(0)) {
            entries[count++] = _entry(address(new V3PositionManagerCheck(positionManager)));
        }
        if (v2Router != address(0)) entries[count++] = _entry(address(new V2RouterCheck(v2Router)));
        assembly ("memory-safe") {
            mstore(entries, count)
        }
    }

    /// @dev The registry entry for `check`, under the app it reads.
    function _entry(address check) internal view returns (SHRegistry.AppCheckEntry memory) {
        return SHRegistry.AppCheckEntry({app: WrappedNativeCheck(check).app(), check: check});
    }

    /// @dev The exchange contracts Mitfah's app trades through on this chain (app/constants.py
    ///      get_exchange): SwapRouter02 and the position manager on a V3 chain, the PancakeSwap V2
    ///      router on BSC, none on a bare Anvil node.
    function _exchangeContracts() internal view returns (address swapRouter, address positionManager, address v2Router) {
        if (block.chainid == MAINNET_CHAIN_ID) return (MNT_UNISWAP_V3_SWAP_ROUTER_02, MNT_UNISWAP_V3_POSITION_MANAGER, address(0));
        if (block.chainid == SEPOLIA_CHAIN_ID) return (SPO_UNISWAP_V3_SWAP_ROUTER_02, SPO_UNISWAP_V3_POSITION_MANAGER, address(0));
        if (block.chainid == ARB_CHAIN_ID) return (ARB_UNISWAP_V3_SWAP_ROUTER_02, ARB_UNISWAP_V3_POSITION_MANAGER, address(0));
        if (block.chainid == BASE_CHAIN_ID) return (BASE_UNISWAP_V3_SWAP_ROUTER_02, BASE_UNISWAP_V3_POSITION_MANAGER, address(0));
        if (block.chainid == BSC_CHAIN_ID) return (address(0), address(0), PANCAKE_V2_ROUTER_02);
        return (address(0), address(0), address(0));
    }

    /**
     * @dev Converts a fee's starting value and bounds from USD to wei, each a whole number of gwei as
     *      SHRegistry requires. The floor rounds UP and the ceiling DOWN, so the range only narrows;
     *      the starting value rounds down and is then lifted to the floor if rounding left it below.
     */
    function _feeBounds(uint256 initialUsd, uint256 minUsd, uint256 maxUsd, address nativeFeed)
        internal
        view
        returns (SHRegistry.FeeBounds memory bounds)
    {
        uint256 minWei = _usdToNative(minUsd, nativeFeed);
        // Dividing then multiplying is the point here: it drops everything below one gwei.
        // forge-lint: disable-next-line(divide-before-multiply)
        bounds.min = ((minWei + 1 gwei - 1) / 1 gwei) * 1 gwei;
        // forge-lint: disable-next-line(divide-before-multiply)
        bounds.max = (_usdToNative(maxUsd, nativeFeed) / 1 gwei) * 1 gwei;
        // forge-lint: disable-next-line(divide-before-multiply)
        bounds.initial = (_usdToNative(initialUsd, nativeFeed) / 1 gwei) * 1 gwei;
        if (bounds.initial < bounds.min) bounds.initial = bounds.min;
    }

    /**
     * @dev Converts a USD amount (18 decimals) into wei at `nativeFeed`'s latest answer.
     * @dev Reads the feed directly rather than through SHOracle, skipping its staleness and sequencer
     *      checks: a deploy-time fee bound does not need a to-the-minute price, and a stale testnet
     *      feed must not block a deployment. Rounds down, so ordered USD inputs stay ordered in wei
     *      and the starting fee always lands inside the bounds.
     */
    function _usdToNative(uint256 usdAmount, address nativeFeed) internal view returns (uint256) {
        (, int256 answer,,,) = AggregatorV3Interface(nativeFeed).latestRoundData();
        require(answer > 0, "DeploySHProtocol: native price feed returned a non-positive price");
        // Positive, checked above, so the cast cannot wrap.
        // forge-lint: disable-next-line(unsafe-typecast)
        return (usdAmount * 10 ** AggregatorV3Interface(nativeFeed).decimals()) / uint256(answer);
    }
}
