"""
Hyperliquid SDK Client — The magic happens here.

One class to rule them all:
- Auto build → sign → send (no ceremony)
- Auto approval management
- Smart defaults everywhere
- Full power when you need it
- Unified access: sdk.info, sdk.core, sdk.evm, sdk.stream, sdk.grpc
"""

from __future__ import annotations
import os
import time as time_module
from typing import Callable, Optional, Union, List, Dict, Any, TYPE_CHECKING
from decimal import Decimal
from urllib.parse import urlparse

import requests
from eth_account import Account

from .order import Order, PlacedOrder, Side, TIF, TriggerOrder, TpSl, OrderGrouping, format_decimal
from .prediction import (
    PredictionMarket,
    PredictionMarkets,
    PredictionSide,
    build_prediction_markets,
)
from .errors import (
    HyperliquidError,
    BuildError,
    SendError,
    ApprovalError,
    ValidationError,
    NoPositionError,
    SignerError,
    parse_api_error,
)

# Signs the 32-byte order hash (0x-prefixed hex) produced by the build step and
# returns the {"r", "s", "v"} signature dict (v in {27, 28}). The external-
# signing analog of eth_account's unsafe_sign_hash, letting callers sign via a
# remote KMS/HSM/signing service without exposing a private key to the SDK. The
# SDK calls it synchronously; the signer should honour its own deadline.
Signer = Callable[[str], Dict[str, Any]]

if TYPE_CHECKING:
    from .info import Info
    from .hypercore import HyperCore
    from .evm import EVM
    from .websocket import Stream
    from .grpc_stream import GRPCStream
    from .evm_stream import EVMStream


class HyperliquidSDK:
    """
    Hyperliquid SDK — Stupidly simple, insanely powerful.

    Unified access to ALL Hyperliquid APIs through a single SDK instance.
    Requests route through your QuickNode endpoint when available. Worker-only
    operations (/approval, /markets, /preflight) and unsupported Info methods
    route through the public worker (send.hyperliquidapi.com).

    Examples:
        # Initialize with QuickNode endpoint (required):
        sdk = HyperliquidSDK("https://your-endpoint.quiknode.pro/TOKEN")

        # Access everything through the SDK:
        sdk.info.meta()                    # Info API
        sdk.info.clearinghouse_state("0x...")
        sdk.core.latest_block_number()     # HyperCore
        sdk.evm.block_number()             # HyperEVM
        sdk.stream.trades(["BTC"], cb)     # WebSocket
        sdk.grpc.trades(["BTC"], cb)       # gRPC

        # TRADING — Add private key:
        sdk = HyperliquidSDK("https://...", private_key="0x...")

        # Or use environment variable:
        # export PRIVATE_KEY=0x...
        sdk = HyperliquidSDK("https://...")

        # Then trade:
        sdk.market_buy("BTC", size=0.001)
        sdk.buy("BTC", size=0.001, price=67000)
        sdk.close_position("BTC")
        sdk.cancel_all()

        # Read-only operations (no private key):
        sdk = HyperliquidSDK("https://...")
        sdk.markets()     # Get all markets
        sdk.get_mid("BTC")  # Get mid price
    """

    DEFAULT_SLIPPAGE = 0.03  # 3% for market orders
    DEFAULT_TIMEOUT = 30  # seconds
    CACHE_TTL = 300  # 5 minutes cache TTL for market metadata

    # Default URL - Worker handles requests and routes to Hyperliquid
    DEFAULT_WORKER_URL = "https://send.hyperliquidapi.com"
    HYPE_WEI_DECIMALS = 8

    # Info API methods supported by QuickNode nodes with --serve-info-endpoint
    # Other methods (allMids, l2Book, recentTrades, etc.) route through the worker
    QN_SUPPORTED_INFO_METHODS = {
        "meta", "spotMeta", "clearinghouseState", "spotClearinghouseState",
        "openOrders", "exchangeStatus", "frontendOpenOrders", "liquidatable",
        "activeAssetData", "maxMarketOrderNtls", "vaultSummaries", "userVaultEquities",
        "leadingVaults", "extraAgents", "subAccounts", "userFees", "userRateLimit",
        "spotDeployState", "perpDeployAuctionStatus", "delegations", "delegatorSummary",
        "maxBuilderFee", "userToMultiSigSigners", "userRole", "perpsAtOpenInterestCap",
        "validatorL1Votes", "marginTable", "perpDexs", "webData2", "outcomeMeta",
    }

    def __init__(
        self,
        endpoint: Optional[str] = None,
        *,
        private_key: Optional[str] = None,
        signer: Optional[Signer] = None,
        signer_address: Optional[str] = None,
        testnet: bool = False,
        auto_approve: bool = True,
        max_fee: str = "1%",
        slippage: float = DEFAULT_SLIPPAGE,
        timeout: int = DEFAULT_TIMEOUT,
    ):
        """
        Initialize the SDK.

        Args:
            endpoint: QuickNode endpoint URL (optional). When provided, all API requests
                     route through QuickNode. When omitted, ALL requests go through
                     the public worker (send.hyperliquidapi.com).
            private_key: Hex private key (with or without 0x). Falls back to PRIVATE_KEY env var.
                        Required for trading. Optional for read-only operations.
            signer: External signing callback (KMS/HSM/remote service). When set, the SDK
                    is sign-capable without an in-process wallet, no private key is read
                    (including the PRIVATE_KEY env var), and builder-fee auto-approval is
                    skipped (call approve_builder_fee() yourself if you need it). Mutually
                    exclusive with private_key.
            signer_address: Acting agent address used when signing via an external signer
                    (there is no in-process wallet to derive it from). Exposed as sdk.address.
            testnet: Use testnet (default: False). When True, uses testnet chain identifiers.
            auto_approve: Automatically approve builder fee for trading (default: True).
                    Skipped when an external signer is used.
            max_fee: Max builder fee to approve (default: "1%")
            slippage: Default slippage for market orders (default: 3%)
            timeout: Request timeout in seconds (default: 30)

        Examples:
            # With QuickNode endpoint (full API access):
            sdk = HyperliquidSDK("https://your-endpoint.hype-mainnet.quiknode.pro/TOKEN")

            # Without endpoint (uses public worker for trading):
            sdk = HyperliquidSDK(private_key="0x...")

            # Read-only (market data via public API):
            sdk = HyperliquidSDK()
        """

        # Store endpoint for lazy initialization of sub-clients
        self._endpoint = endpoint
        self._timeout = timeout
        self._slippage = slippage
        self._max_fee = max_fee
        self._auto_approve = auto_approve
        self._testnet = testnet

        # Chain configuration (mainnet vs testnet)
        # Mainnet: chain="Mainnet", signatureChainId="0xa4b1" (Arbitrum)
        # Testnet: chain="Testnet", signatureChainId="0x66eee" (Arbitrum Sepolia)
        self._chain = "Testnet" if testnet else "Mainnet"
        self._chain_id = "0x66eee" if testnet else "0xa4b1"

        # External signer takes precedence: when set, the SDK is sign-capable
        # without an in-process wallet and never reads a private key (a signer
        # means the key must never enter the SDK process).
        self._signer = signer
        self._signer_address = signer_address

        if signer is not None:
            self._wallet = None
            self.address = signer_address
        else:
            # Get private key (optional for read-only operations)
            pk = private_key or os.environ.get("PRIVATE_KEY")

            # Initialize wallet if key provided
            if pk:
                self._wallet = Account.from_key(pk)
                self.address = self._wallet.address
            else:
                self._wallet = None
                self.address = None

        # Build URLs for different APIs
        # Worker-only endpoints (/approval, /markets, /dexes, /preflight) always go to the worker
        self._public_worker_url = self.DEFAULT_WORKER_URL

        if endpoint:
            # QuickNode endpoint: extract token and build proper URLs
            # Handles: /TOKEN, /TOKEN/info, /TOKEN/evm, /TOKEN/hypercore, etc.
            base_url = self._build_base_url(endpoint)
            self._info_url = f"{base_url}/info"  # Info API (markets, prices, etc.)
        else:
            # No endpoint: info goes through the worker
            self._info_url = f"{self.DEFAULT_WORKER_URL}/info"  # Info API

        # Trading/exchange ALWAYS goes through the worker
        # QuickNode /send endpoint is not used for trading
        self._exchange_url = f"{self.DEFAULT_WORKER_URL}/exchange"
        self._session = requests.Session()

        # Cache for market metadata with TTL (reduces API calls)
        self._markets_cache: Optional[dict] = None
        self._markets_cache_time: float = 0
        self._sz_decimals_cache: Dict[str, int] = {}

        # Lazy-initialized sub-clients
        self._info: Optional[Info] = None
        self._core: Optional[HyperCore] = None
        self._evm: Optional[EVM] = None
        self._stream: Optional[Stream] = None
        self._grpc: Optional[GRPCStream] = None
        self._evm_stream: Optional[EVMStream] = None

        # Auto-approve if requested and an in-process wallet is available.
        # Skipped under an external signer (no wallet to sign the approval) —
        # call approve_builder_fee() yourself if you need builder fees.
        if auto_approve and self._wallet and self._signer is None:
            self._ensure_approved(max_fee)

    def _build_base_url(self, url: str) -> str:
        """
        Extract token from QuickNode URL and build base URL.

        Handles various URL formats:
            https://x.quiknode.pro/TOKEN → https://x.quiknode.pro/TOKEN
            https://x.quiknode.pro/TOKEN/info → https://x.quiknode.pro/TOKEN
            https://x.quiknode.pro/TOKEN/evm → https://x.quiknode.pro/TOKEN
            https://x.quiknode.pro/TOKEN/hypercore → https://x.quiknode.pro/TOKEN

        Returns base URL without trailing path (e.g., https://host/TOKEN).
        """
        parsed = urlparse(url)
        base = f"{parsed.scheme}://{parsed.netloc}"
        path_parts = [p for p in parsed.path.strip("/").split("/") if p]

        # Known API path suffixes (not the token)
        known_paths = {"info", "hypercore", "evm", "nanoreth", "ws", "send"}

        # Find the token (first path part that's not a known API path)
        token = None
        for part in path_parts:
            if part not in known_paths:
                token = part
                break

        if token:
            return f"{base}/{token}"
        return base

    # ═══════════════════════════════════════════════════════════════════════════
    # CONFIGURATION PROPERTIES
    # ═══════════════════════════════════════════════════════════════════════════

    @property
    def testnet(self) -> bool:
        """Returns True if using testnet, False for mainnet."""
        return self._testnet

    @property
    def chain(self) -> str:
        """Returns the chain identifier ('Mainnet' or 'Testnet')."""
        return self._chain

    # ═══════════════════════════════════════════════════════════════════════════
    # UNIFIED SUB-CLIENTS — Lazy initialization
    # ═══════════════════════════════════════════════════════════════════════════

    @property
    def info(self) -> "Info":
        """
        Info API — Market data, positions, orders, vaults.

        Examples:
            sdk.info.meta()
            sdk.info.all_mids()
            sdk.info.clearinghouse_state("0x...")
            sdk.info.open_orders("0x...")
        """
        if self._info is None:
            if not self._endpoint:
                raise ValueError(
                    "Endpoint required for Info API. "
                    "Pass endpoint to HyperliquidSDK() constructor."
                )
            from .info import Info
            self._info = Info(self._endpoint, timeout=self._timeout)
        return self._info

    @property
    def core(self) -> "HyperCore":
        """
        HyperCore API — Blocks, trades, orders from the L1.

        Examples:
            sdk.core.latest_block_number()
            sdk.core.latest_trades(count=10)
            sdk.core.block_by_number(12345)
        """
        if self._core is None:
            if not self._endpoint:
                raise ValueError(
                    "Endpoint required for HyperCore API. "
                    "Pass endpoint to HyperliquidSDK() constructor."
                )
            from .hypercore import HyperCore
            self._core = HyperCore(self._endpoint, timeout=self._timeout)
        return self._core

    @property
    def evm(self) -> "EVM":
        """
        HyperEVM API — Ethereum JSON-RPC for HyperEVM.

        Examples:
            sdk.evm.block_number()
            sdk.evm.get_balance("0x...")
            sdk.evm.call(to, data)
        """
        if self._evm is None:
            if not self._endpoint:
                raise ValueError(
                    "Endpoint required for EVM API. "
                    "Pass endpoint to HyperliquidSDK() constructor."
                )
            from .evm import EVM
            self._evm = EVM(self._endpoint, timeout=self._timeout)
        return self._evm

    @property
    def stream(self) -> "Stream":
        """
        WebSocket Streaming — Real-time trades, orderbook, orders.

        Examples:
            sdk.stream.trades(["BTC"], lambda t: print(t))
            sdk.stream.l2_book("ETH", callback)
            sdk.stream.run()
        """
        if self._stream is None:
            if not self._endpoint:
                raise ValueError(
                    "Endpoint required for WebSocket streaming. "
                    "Pass endpoint to HyperliquidSDK() constructor."
                )
            from .websocket import Stream
            self._stream = Stream(self._endpoint)
        return self._stream

    @property
    def grpc(self) -> "GRPCStream":
        """
        gRPC Streaming — High-performance real-time data.

        Examples:
            sdk.grpc.trades(["BTC"], lambda t: print(t))
            sdk.grpc.l2_book("ETH", callback)
            sdk.grpc.run()
        """
        if self._grpc is None:
            if not self._endpoint:
                raise ValueError(
                    "Endpoint required for gRPC streaming. "
                    "Pass endpoint to HyperliquidSDK() constructor."
                )
            from .grpc_stream import GRPCStream
            self._grpc = GRPCStream(self._endpoint)
        return self._grpc

    @property
    def evm_stream(self) -> "EVMStream":
        """
        EVM WebSocket Streaming — eth_subscribe/eth_unsubscribe.

        Stream EVM events via WebSocket on the /nanoreth namespace:
        - newHeads: New block headers
        - logs: Contract event logs
        - newPendingTransactions: Pending transaction hashes

        Examples:
            sdk.evm_stream.new_heads(lambda h: print(f"Block: {h['number']}"))
            sdk.evm_stream.logs({"address": "0x..."}, callback)
            sdk.evm_stream.new_pending_transactions(callback)
            sdk.evm_stream.start()
        """
        if self._evm_stream is None:
            if not self._endpoint:
                raise ValueError(
                    "Endpoint required for EVM WebSocket streaming. "
                    "Pass endpoint to HyperliquidSDK() constructor."
                )
            from .evm_stream import EVMStream
            self._evm_stream = EVMStream(self._endpoint)
        return self._evm_stream

    # ═══════════════════════════════════════════════════════════════════════════
    # ORDER PLACEMENT — The Simple Way
    # ═══════════════════════════════════════════════════════════════════════════

    def buy(
        self,
        asset: Union[str, PredictionSide],
        *,
        size: Optional[Union[float, str]] = None,
        notional: Optional[float] = None,
        price: Optional[Union[float, int, str]] = None,
        tif: Union[str, TIF] = TIF.IOC,
        reduce_only: bool = False,
        grouping: OrderGrouping = OrderGrouping.NA,
        slippage: Optional[float] = None,
        priority_fee: Optional[Union[int, str]] = None,
        vault_address: Optional[str] = None,
        expires_after: Optional[int] = None,
    ) -> PlacedOrder:
        """
        Place a buy order.

        Args:
            asset: Asset to buy ("BTC", "ETH", "xyz:SILVER", or market.yes/no)
            size: Size in asset units
            notional: Size in USD (alternative to size)
            price: Limit price (omit for market order)
            tif: Time in force ("ioc", "gtc", "alo", "market")
            reduce_only: Close position only, no new exposure
            grouping: Order grouping for TP/SL attachment
            slippage: Slippage tolerance for market orders (e.g. 0.05 = 5%).
                      Overrides the SDK default for this call only.
            priority_fee: Optional Hyperliquid order priority p. p=10000 is 1 bp.
            vault_address: Trade on behalf of a vault/subaccount (42-char hex).
            expires_after: Action TTL — reject if not executed by this ms timestamp.

        Returns:
            PlacedOrder with oid, status, and cancel/modify methods

        Examples:
            sdk.buy("BTC", size=0.001, price=67000)
            sdk.buy("ETH", notional=100, tif="market")
            sdk.buy("ETH", notional=100, tif="market", slippage=0.05)
            sdk.buy("HYPE", size=0.3, tif="market", priority_fee=10000)
            sdk.buy("BTC", size=0.001, price=67000, vault_address="0xVault...")
        """
        return self._place_order(
            asset=asset,
            side=Side.BUY,
            size=size,
            notional=notional,
            price=price,
            tif=tif,
            reduce_only=reduce_only,
            grouping=grouping,
            slippage=slippage,
            priority_fee=priority_fee,
            vault_address=vault_address,
            expires_after=expires_after,
        )

    def sell(
        self,
        asset: Union[str, PredictionSide],
        *,
        size: Optional[Union[float, str]] = None,
        notional: Optional[float] = None,
        price: Optional[Union[float, int, str]] = None,
        tif: Union[str, TIF] = TIF.IOC,
        reduce_only: bool = False,
        grouping: OrderGrouping = OrderGrouping.NA,
        slippage: Optional[float] = None,
        priority_fee: Optional[Union[int, str]] = None,
        vault_address: Optional[str] = None,
        expires_after: Optional[int] = None,
    ) -> PlacedOrder:
        """
        Place a sell order.

        Args:
            asset: Asset to sell ("BTC", "ETH", "xyz:SILVER", or market.yes/no)
            size: Size in asset units
            notional: Size in USD (alternative to size)
            price: Limit price (omit for market order)
            tif: Time in force ("ioc", "gtc", "alo", "market")
            reduce_only: Close position only, no new exposure
            grouping: Order grouping for TP/SL attachment
            slippage: Slippage tolerance for market orders (e.g. 0.05 = 5%).
                      Overrides the SDK default for this call only.
            priority_fee: Optional Hyperliquid order priority p. p=10000 is 1 bp.
            vault_address: Trade on behalf of a vault/subaccount (42-char hex).
            expires_after: Action TTL — reject if not executed by this ms timestamp.

        Returns:
            PlacedOrder with oid, status, and cancel/modify methods
        """
        return self._place_order(
            asset=asset,
            side=Side.SELL,
            size=size,
            notional=notional,
            price=price,
            tif=tif,
            reduce_only=reduce_only,
            grouping=grouping,
            slippage=slippage,
            priority_fee=priority_fee,
            vault_address=vault_address,
            expires_after=expires_after,
        )

    # Aliases for perp traders
    long = buy
    short = sell

    def market_buy(
        self,
        asset: Union[str, PredictionSide],
        *,
        size: Optional[Union[float, str]] = None,
        notional: Optional[float] = None,
        slippage: Optional[float] = None,
        priority_fee: Optional[Union[int, str]] = None,
        vault_address: Optional[str] = None,
        expires_after: Optional[int] = None,
    ) -> PlacedOrder:
        """
        Market buy — executes immediately at best available price.

        Args:
            asset: Asset to buy
            size: Size in asset units
            notional: Size in USD (alternative to size)
            slippage: Slippage tolerance as decimal (e.g. 0.05 = 5%).
                      Default: SDK-level setting (3%). Range: 0.1%-10%.
            priority_fee: Optional Hyperliquid order priority p. p=10000 is 1 bp.
            vault_address: Trade on behalf of a vault/subaccount (42-char hex).
            expires_after: Action TTL — reject if not executed by this ms timestamp.

        Example:
            sdk.market_buy("BTC", size=0.001)
            sdk.market_buy("ETH", notional=100)  # $100 worth
            sdk.market_buy("BTC", size=0.001, slippage=0.05)  # 5% slippage
            sdk.market_buy("HYPE", size=0.3, priority_fee=10000)
        """
        return self.buy(
            asset,
            size=size,
            notional=notional,
            tif="market",
            slippage=slippage,
            priority_fee=priority_fee,
            vault_address=vault_address,
            expires_after=expires_after,
        )

    def market_sell(
        self,
        asset: Union[str, PredictionSide],
        *,
        size: Optional[Union[float, str]] = None,
        notional: Optional[float] = None,
        slippage: Optional[float] = None,
        priority_fee: Optional[Union[int, str]] = None,
        vault_address: Optional[str] = None,
        expires_after: Optional[int] = None,
    ) -> PlacedOrder:
        """
        Market sell — executes immediately at best available price.

        Args:
            asset: Asset to sell
            size: Size in asset units
            notional: Size in USD (alternative to size)
            slippage: Slippage tolerance as decimal (e.g. 0.05 = 5%).
                      Default: SDK-level setting (3%). Range: 0.1%-10%.
            priority_fee: Optional Hyperliquid order priority p. p=10000 is 1 bp.
            vault_address: Trade on behalf of a vault/subaccount (42-char hex).
            expires_after: Action TTL — reject if not executed by this ms timestamp.
        """
        return self.sell(
            asset,
            size=size,
            notional=notional,
            tif="market",
            slippage=slippage,
            priority_fee=priority_fee,
            vault_address=vault_address,
            expires_after=expires_after,
        )

    def order(
        self,
        order: Order,
        *,
        vault_address: Optional[str] = None,
        expires_after: Optional[int] = None,
    ) -> PlacedOrder:
        """
        Place an order using the fluent Order builder.

        Args:
            order: Order built with Order.buy() or Order.sell()
            vault_address: Trade on behalf of a vault/subaccount (42-char hex).
            expires_after: Action TTL — reject if not executed by this ms timestamp.

        Example:
            sdk.order(Order.buy("BTC").size(0.001).price(67000).gtc())
        """
        order.validate()

        # Handle notional orders
        if order._notional and not order._size:
            if order._tif != TIF.MARKET and order._price is not None:
                ref_price = Decimal(str(order._price))
            else:
                mid = self.get_mid(order.asset)
                if mid == 0:
                    raise ValidationError(
                        f"Could not fetch price for {order.asset}",
                        guidance="Check the asset name or try again.",
                    )
                ref_price = Decimal(str(mid))
            sz_decimals = self._get_size_decimals(order.asset)
            if self._is_prediction_asset(order.asset):
                size: Union[int, float] = int(
                    (Decimal(str(order._notional)) / ref_price).to_integral_value(
                        rounding="ROUND_CEILING"
                    )
                )
            else:
                size = round(float(Decimal(str(order._notional)) / ref_price), sz_decimals)
            order._size = format_decimal(size)

        return self._execute_order(
            order,
            vault_address=vault_address,
            expires_after=expires_after,
        )

    # ═══════════════════════════════════════════════════════════════════════════
    # TRIGGER ORDERS (Stop Loss / Take Profit)
    # ═══════════════════════════════════════════════════════════════════════════

    def stop_loss(
        self,
        asset: str,
        *,
        size: Union[float, str],
        trigger_price: Union[float, int, str],
        limit_price: Optional[Union[float, int, str]] = None,
        side: Side = Side.SELL,
        reduce_only: bool = True,
        grouping: OrderGrouping = OrderGrouping.NA,
        vault_address: Optional[str] = None,
        expires_after: Optional[int] = None,
    ) -> PlacedOrder:
        """
        Place a stop-loss trigger order.

        Stop loss activates when price moves AGAINST your position:
        - For longs: triggers when price FALLS to trigger_price
        - For shorts: triggers when price RISES to trigger_price

        Args:
            asset: Asset name ("BTC", "ETH")
            size: Order size in asset units
            trigger_price: Price at which the order activates
            limit_price: Limit price for execution (None = market order)
            side: Order side when triggered (default: SELL for closing longs)
            reduce_only: Only reduce position, don't open new one (default: True)
            grouping: Order grouping for TP/SL attachment
            vault_address: Trade on behalf of a vault/subaccount (42-char hex).
            expires_after: Action TTL — reject if not executed by this ms timestamp.

        Returns:
            PlacedOrder with trigger order details

        Examples:
            # Stop loss market order (closes long when BTC drops to 60000)
            sdk.stop_loss("BTC", size=0.001, trigger_price=60000)

            # Stop loss limit order (sell at 59900 when price hits 60000)
            sdk.stop_loss("BTC", size=0.001, trigger_price=60000, limit_price=59900)

            # Stop loss for short position (buy back when price rises)
            sdk.stop_loss("BTC", size=0.001, trigger_price=75000, side=Side.BUY)
        """
        trigger = TriggerOrder.stop_loss(asset, side=side)
        trigger.size(size)
        trigger.trigger_price(trigger_price)
        if limit_price is not None:
            trigger.limit(limit_price)
        else:
            trigger.market()
        trigger.reduce_only(reduce_only)

        return self._execute_trigger_order(
            trigger,
            grouping,
            vault_address=vault_address,
            expires_after=expires_after,
        )

    def take_profit(
        self,
        asset: str,
        *,
        size: Union[float, str],
        trigger_price: Union[float, int, str],
        limit_price: Optional[Union[float, int, str]] = None,
        side: Side = Side.SELL,
        reduce_only: bool = True,
        grouping: OrderGrouping = OrderGrouping.NA,
        vault_address: Optional[str] = None,
        expires_after: Optional[int] = None,
    ) -> PlacedOrder:
        """
        Place a take-profit trigger order.

        Take profit activates when price moves IN FAVOR of your position:
        - For longs: triggers when price RISES to trigger_price
        - For shorts: triggers when price FALLS to trigger_price

        Args:
            asset: Asset name ("BTC", "ETH")
            size: Order size in asset units
            trigger_price: Price at which the order activates
            limit_price: Limit price for execution (None = market order)
            side: Order side when triggered (default: SELL for closing longs)
            reduce_only: Only reduce position, don't open new one (default: True)
            grouping: Order grouping for TP/SL attachment
            vault_address: Trade on behalf of a vault/subaccount (42-char hex).
            expires_after: Action TTL — reject if not executed by this ms timestamp.

        Returns:
            PlacedOrder with trigger order details

        Examples:
            # Take profit market order (closes long when BTC rises to 80000)
            sdk.take_profit("BTC", size=0.001, trigger_price=80000)

            # Take profit limit order
            sdk.take_profit("BTC", size=0.001, trigger_price=80000, limit_price=79900)

            # Take profit for short position (buy back when price drops)
            sdk.take_profit("BTC", size=0.001, trigger_price=50000, side=Side.BUY)
        """
        trigger = TriggerOrder.take_profit(asset, side=side)
        trigger.size(size)
        trigger.trigger_price(trigger_price)
        if limit_price is not None:
            trigger.limit(limit_price)
        else:
            trigger.market()
        trigger.reduce_only(reduce_only)

        return self._execute_trigger_order(
            trigger,
            grouping,
            vault_address=vault_address,
            expires_after=expires_after,
        )

    # Aliases for convenience
    sl = stop_loss
    tp = take_profit

    def trigger_order(
        self,
        trigger: TriggerOrder,
        grouping: OrderGrouping = OrderGrouping.NA,
        *,
        vault_address: Optional[str] = None,
        expires_after: Optional[int] = None,
    ) -> PlacedOrder:
        """
        Place a trigger order using the fluent TriggerOrder builder.

        Args:
            trigger: TriggerOrder built with TriggerOrder.stop_loss() or .take_profit()
            grouping: Order grouping for TP/SL attachment
            vault_address: Trade on behalf of a vault/subaccount (42-char hex).
            expires_after: Action TTL — reject if not executed by this ms timestamp.

        Example:
            order = TriggerOrder.stop_loss("BTC").size(0.001).trigger_price(60000).market()
            sdk.trigger_order(order)
        """
        return self._execute_trigger_order(
            trigger,
            grouping,
            vault_address=vault_address,
            expires_after=expires_after,
        )

    def _execute_trigger_order(
        self,
        trigger: TriggerOrder,
        grouping: OrderGrouping = OrderGrouping.NA,
        vault_address: Optional[str] = None,
        expires_after: Optional[int] = None,
    ) -> PlacedOrder:
        """Execute a trigger order through build→sign→send."""
        trigger.validate()
        action = trigger.to_action(grouping)
        result = self._build_sign_send(
            action,
            vault_address=vault_address,
            expires_after=expires_after,
        )

        # Build a pseudo Order for PlacedOrder.from_response
        order = Order(asset=trigger.asset, side=trigger.side)
        order._size = trigger._size
        order._price = trigger._limit_px or trigger._trigger_px

        return PlacedOrder.from_response(
            result.get("exchangeResponse", {}),
            order,
            sdk=self,
        )

    # ═══════════════════════════════════════════════════════════════════════════
    # TWAP ORDERS (Time-Weighted Average Price)
    # ═══════════════════════════════════════════════════════════════════════════

    def twap_order(
        self,
        asset: Union[str, int],
        *,
        size: Union[float, str],
        is_buy: bool,
        duration_minutes: int,
        reduce_only: bool = False,
        randomize: bool = True,
    ) -> dict:
        """
        Place a TWAP (Time-Weighted Average Price) order.

        TWAP orders execute gradually over a specified duration, spreading
        the order into smaller slices to minimize market impact.

        Args:
            asset: Asset index (int) or name (str, will be resolved to index)
            size: Total size to execute
            is_buy: True for buy, False for sell
            duration_minutes: Time to execute over (in minutes)
            reduce_only: Only reduce position, don't open new one
            randomize: Randomize slice timing (default: True)

        Returns:
            Dict with twapId and status

        Examples:
            # Buy 1 BTC over 30 minutes
            sdk.twap_order("BTC", size=1.0, is_buy=True, duration_minutes=30)

            # Sell 0.5 ETH over 1 hour to close position
            sdk.twap_order("ETH", size=0.5, is_buy=False, duration_minutes=60, reduce_only=True)
        """
        # Resolve asset name to index if string
        asset_idx = self._resolve_asset_index(asset) if isinstance(asset, str) else asset

        action = {
            "type": "twapOrder",
            "twap": {
                "a": asset_idx,
                "b": is_buy,
                "s": format_decimal(size),
                "r": reduce_only,
                "m": duration_minutes,
                "t": randomize,
            },
        }
        return self._build_sign_send(action)

    def twap_cancel(self, asset: Union[str, int], twap_id: int) -> dict:
        """
        Cancel an active TWAP order.

        Args:
            asset: Asset index (int) or name (str, will be resolved to index)
            twap_id: TWAP order ID to cancel

        Returns:
            Exchange response

        Example:
            result = sdk.twap_order("BTC", size=1.0, is_buy=True, duration_minutes=30)
            sdk.twap_cancel("BTC", result["twapId"])
        """
        # Resolve asset name to index if string
        asset_idx = self._resolve_asset_index(asset) if isinstance(asset, str) else asset

        action = {
            "type": "twapCancel",
            "a": asset_idx,
            "t": twap_id,
        }
        return self._build_sign_send(action)

    # ═══════════════════════════════════════════════════════════════════════════
    # LEVERAGE MANAGEMENT
    # ═══════════════════════════════════════════════════════════════════════════

    def update_leverage(
        self,
        asset: Union[str, int],
        leverage: int,
        *,
        is_cross: bool = True,
    ) -> dict:
        """
        Update leverage for an asset.

        Args:
            asset: Asset name (str) or index (int)
            leverage: Target leverage (e.g., 10 for 10x)
            is_cross: True for cross margin, False for isolated margin

        Returns:
            Exchange response

        Examples:
            # Set 10x cross margin leverage
            sdk.update_leverage("BTC", 10)

            # Set 5x isolated margin leverage
            sdk.update_leverage("ETH", 5, is_cross=False)
        """
        # Resolve asset name to index if string
        asset_idx = self._resolve_asset_index(asset) if isinstance(asset, str) else asset

        action = {
            "type": "updateLeverage",
            "asset": asset_idx,
            "isCross": is_cross,
            "leverage": leverage,
        }
        return self._build_sign_send(action)

    def update_isolated_margin(
        self,
        asset: Union[str, int],
        *,
        is_buy: bool,
        amount: Union[float, int],
    ) -> dict:
        """
        Add or remove margin from an isolated position.

        Args:
            asset: Asset name (str) or index (int)
            is_buy: True for long position, False for short position
            amount: Amount in USD (positive to add, negative to remove).
                   Internally converted to millionths (1000000 = $1).

        Returns:
            Exchange response

        Examples:
            # Add $100 margin to long BTC position
            sdk.update_isolated_margin("BTC", is_buy=True, amount=100)

            # Remove $50 margin from short ETH position
            sdk.update_isolated_margin("ETH", is_buy=False, amount=-50)
        """
        # Resolve asset name to index if string
        asset_idx = self._resolve_asset_index(asset) if isinstance(asset, str) else asset
        # API expects amount in millionths (1000000 = 1 USD)
        ntli = int(
            (Decimal(str(amount)) * Decimal(1_000_000)).to_integral_value(
                rounding="ROUND_HALF_UP"
            )
        )

        action = {
            "type": "updateIsolatedMargin",
            "asset": asset_idx,
            "isBuy": is_buy,
            "ntli": ntli,
        }
        return self._build_sign_send(action)

    # ═══════════════════════════════════════════════════════════════════════════
    # TRANSFER OPERATIONS
    # ═══════════════════════════════════════════════════════════════════════════

    def transfer_usd(
        self,
        destination: str,
        amount: Union[float, str],
    ) -> dict:
        """
        Transfer USDC to another Hyperliquid address.

        Internal transfer within Hyperliquid (no gas fees, instant).

        Args:
            destination: Recipient address (42-char hex)
            amount: Amount in USD

        Returns:
            Exchange response

        Example:
            sdk.transfer_usd("0x1234...abcd", 100)
        """
        action = {
            "type": "usdSend",
            "hyperliquidChain": self._chain,
            "signatureChainId": self._chain_id,  # Arbitrum
            "destination": destination,
            "amount": str(amount),
            "time": int(time_module.time() * 1000),
        }
        return self._build_sign_send(action)

    def transfer_spot(
        self,
        token: str,
        destination: str,
        amount: Union[float, str],
    ) -> dict:
        """
        Transfer spot tokens to another Hyperliquid address.

        Internal transfer within Hyperliquid (no gas fees, instant).

        Args:
            token: Token in "TokenName:tokenId" format (e.g., "PURR:0xc1fb593aeffbeb02f85e0308e9956a90")
            destination: Recipient address (42-char hex)
            amount: Amount to transfer

        Returns:
            Exchange response

        Example:
            sdk.transfer_spot("PURR:0xc1fb...", "0x1234...abcd", 100)
        """
        action = {
            "type": "spotSend",
            "hyperliquidChain": self._chain,
            "signatureChainId": self._chain_id,
            "token": token,
            "destination": destination,
            "amount": str(amount),
            "time": int(time_module.time() * 1000),
        }
        return self._build_sign_send(action)

    def withdraw(
        self,
        amount: Union[float, str],
        destination: Optional[str] = None,
    ) -> dict:
        """
        Initiate a withdrawal to Arbitrum.

        Note: ~$1 fee, ~5 minutes finalization time.

        Args:
            amount: Amount in USD to withdraw
            destination: Destination address (default: self.address)

        Returns:
            Exchange response

        Example:
            sdk.withdraw(100)  # Withdraw to self
            sdk.withdraw(100, "0x1234...abcd")  # Withdraw to another address
        """
        if destination is None:
            self._require_wallet()
            destination = self.address

        action = {
            "type": "withdraw3",
            "hyperliquidChain": self._chain,
            "signatureChainId": self._chain_id,
            "destination": destination,
            "amount": str(amount),
            "time": int(time_module.time() * 1000),
        }
        return self._build_sign_send(action)

    def transfer_spot_to_perp(self, amount: Union[float, str]) -> dict:
        """
        Transfer USDC from spot balance to perp balance.

        Args:
            amount: Amount in USD

        Returns:
            Exchange response

        Example:
            sdk.transfer_spot_to_perp(100)
        """
        nonce = int(time_module.time() * 1000)
        action = {
            "type": "usdClassTransfer",
            "hyperliquidChain": self._chain,
            "signatureChainId": self._chain_id,
            "amount": str(amount),
            "toPerp": True,
            "nonce": nonce,
        }
        return self._build_sign_send(action)

    def transfer_perp_to_spot(self, amount: Union[float, str]) -> dict:
        """
        Transfer USDC from perp balance to spot balance.

        Args:
            amount: Amount in USD

        Returns:
            Exchange response

        Example:
            sdk.transfer_perp_to_spot(100)
        """
        nonce = int(time_module.time() * 1000)
        action = {
            "type": "usdClassTransfer",
            "hyperliquidChain": self._chain,
            "signatureChainId": self._chain_id,
            "amount": str(amount),
            "toPerp": False,
            "nonce": nonce,
        }
        return self._build_sign_send(action)

    # ═══════════════════════════════════════════════════════════════════════════
    # VAULT OPERATIONS
    # ═══════════════════════════════════════════════════════════════════════════

    def vault_deposit(
        self,
        vault_address: str,
        amount: Union[float, int],
    ) -> dict:
        """
        Deposit USDC into a vault.

        Args:
            vault_address: Vault address (42-char hex)
            amount: Amount in USD

        Returns:
            Exchange response

        Example:
            sdk.vault_deposit("0xVault...", 1000)
        """
        action = {
            "type": "vaultTransfer",
            "vaultAddress": vault_address,
            "isDeposit": True,
            "usd": float(amount),
        }
        return self._build_sign_send(action)

    def vault_withdraw(
        self,
        vault_address: str,
        amount: Union[float, int],
    ) -> dict:
        """
        Withdraw USDC from a vault.

        Args:
            vault_address: Vault address (42-char hex)
            amount: Amount in USD

        Returns:
            Exchange response

        Example:
            sdk.vault_withdraw("0xVault...", 500)
        """
        action = {
            "type": "vaultTransfer",
            "vaultAddress": vault_address,
            "isDeposit": False,
            "usd": float(amount),
        }
        return self._build_sign_send(action)

    # ═══════════════════════════════════════════════════════════════════════════
    # AGENT/API KEY MANAGEMENT
    # ═══════════════════════════════════════════════════════════════════════════

    def approve_agent(
        self,
        agent_address: str,
        name: Optional[str] = None,
    ) -> dict:
        """
        Approve an agent (API wallet) to trade on your behalf.

        Limits: 1 unnamed + 3 named agents per account, +2 per subaccount.

        Args:
            agent_address: Agent wallet address (42-char hex)
            name: Optional name for the agent (max 3 named agents)

        Returns:
            Exchange response

        Example:
            # Approve unnamed agent
            sdk.approve_agent("0xAgent...")

            # Approve named agent
            sdk.approve_agent("0xAgent...", name="my-trading-bot")
        """
        nonce = int(time_module.time() * 1000)
        action = {
            "type": "approveAgent",
            "hyperliquidChain": self._chain,
            "signatureChainId": self._chain_id,
            "agentAddress": agent_address,
            "agentName": name,
            "nonce": nonce,
        }
        return self._build_sign_send(action)

    # ═══════════════════════════════════════════════════════════════════════════
    # STAKING OPERATIONS
    # ═══════════════════════════════════════════════════════════════════════════

    def fund_priority_fees(self, amount_hype: Union[float, int, str, Decimal]) -> dict:
        """
        Move spot HYPE into undelegated staking HYPE for order priority fees.

        Order priority fees are paid from undelegated staking HYPE, not spot
        USDC. This submits a Hyperliquid cDeposit through the worker API.

        Args:
            amount_hype: HYPE amount to deposit. Uses Hyperliquid's 8-decimal HYPE wei.

        Returns:
            Exchange response

        Example:
            sdk.fund_priority_fees(0.001)
            sdk.market_buy("HYPE", size=0.3, priority_fee=10000)
        """
        return self.stake(amount_hype)

    def stake(self, amount: Union[float, int, str, Decimal]) -> dict:
        """
        Move spot HYPE into undelegated staking HYPE.

        Args:
            amount: HYPE amount to stake. Uses Hyperliquid's 8-decimal HYPE wei.

        Returns:
            Exchange response

        Example:
            sdk.stake(0.001)
        """
        wei = self._hype_to_wei(amount)
        nonce = int(time_module.time() * 1000)

        action = {
            "type": "cDeposit",
            "wei": wei,
            "nonce": nonce,
        }
        return self._build_sign_send(action)

    def unstake(self, amount: Union[float, int, str, Decimal]) -> dict:
        """
        Withdraw undelegated staking HYPE back to spot HYPE.

        Note: 7-day unstaking queue applies.

        Args:
            amount: HYPE amount to unstake. Uses Hyperliquid's 8-decimal HYPE wei.

        Returns:
            Exchange response

        Example:
            sdk.unstake(0.001)
        """
        wei = self._hype_to_wei(amount)
        nonce = int(time_module.time() * 1000)

        action = {
            "type": "cWithdraw",
            "wei": wei,
            "nonce": nonce,
        }
        return self._build_sign_send(action)

    def delegate(
        self,
        validator: str,
        amount: Union[float, int, str, Decimal],
    ) -> dict:
        """
        Delegate staked tokens to a validator.

        Note: 1-day delegation lockup per validator.

        Args:
            validator: Validator address (42-char hex)
            amount: HYPE amount to delegate. Uses Hyperliquid's 8-decimal HYPE wei.

        Returns:
            Exchange response

        Example:
            sdk.delegate("0xValidator...", 0.5)
        """
        wei = self._hype_to_wei(amount)
        nonce = int(time_module.time() * 1000)

        action = {
            "type": "tokenDelegate",
            "validator": validator,
            "isUndelegate": False,
            "wei": wei,
            "nonce": nonce,
        }
        return self._build_sign_send(action)

    def undelegate(
        self,
        validator: str,
        amount: Union[float, int, str, Decimal],
    ) -> dict:
        """
        Undelegate staked tokens from a validator.

        Args:
            validator: Validator address (42-char hex)
            amount: HYPE amount to undelegate. Uses Hyperliquid's 8-decimal HYPE wei.

        Returns:
            Exchange response

        Example:
            sdk.undelegate("0xValidator...", 0.5)
        """
        wei = self._hype_to_wei(amount)
        nonce = int(time_module.time() * 1000)

        action = {
            "type": "tokenDelegate",
            "validator": validator,
            "isUndelegate": True,
            "wei": wei,
            "nonce": nonce,
        }
        return self._build_sign_send(action)

    # ═══════════════════════════════════════════════════════════════════════════
    # ACCOUNT ABSTRACTION
    # ═══════════════════════════════════════════════════════════════════════════

    def set_abstraction(
        self,
        mode: str,
        *,
        user: Optional[str] = None,
    ) -> dict:
        """
        Set account abstraction mode.

        Args:
            mode: Abstraction mode - "disabled", "unifiedAccount", or "portfolioMargin"
            user: User address (default: self, can be subaccount)

        Returns:
            Exchange response

        Examples:
            # Enable unified account mode
            sdk.set_abstraction("unifiedAccount")

            # Enable portfolio margin
            sdk.set_abstraction("portfolioMargin")

            # Disable abstraction
            sdk.set_abstraction("disabled")
        """
        if user is None:
            self._require_wallet()
            user = self.address

        action = {
            "type": "userSetAbstraction",
            "hyperliquidChain": self._chain,
            "signatureChainId": self._chain_id,
            "user": user,
            "abstraction": mode,
            "nonce": int(time_module.time() * 1000),
        }
        return self._build_sign_send(action)

    # ═══════════════════════════════════════════════════════════════════════════
    # ADVANCED TRANSFERS
    # ═══════════════════════════════════════════════════════════════════════════

    def send_asset(
        self,
        token: str,
        amount: Union[float, str],
        destination: str,
        *,
        source_dex: str = "",
        destination_dex: str = "",
        from_sub_account: Optional[str] = None,
    ) -> dict:
        """
        Generalized asset transfer between DEXs and accounts.

        Args:
            token: Token in "TokenName:tokenId" format (e.g., "USDC:0x...")
            amount: Amount to transfer
            destination: Destination address
            source_dex: Source DEX ("" for USDC, "spot" for spot)
            destination_dex: Destination DEX
            from_sub_account: Optional sub-account address to send from

        Returns:
            Exchange response

        Example:
            sdk.send_asset("USDC:0x...", 100, "0xDest...", source_dex="spot", destination_dex="")
        """
        nonce = int(time_module.time() * 1000)
        action = {
            "type": "sendAsset",
            "hyperliquidChain": self._chain,
            "signatureChainId": self._chain_id,
            "destination": destination,
            "sourceDex": source_dex,
            "destinationDex": destination_dex,
            "token": token,
            "amount": str(amount),
            "fromSubAccount": from_sub_account or "",
            "nonce": nonce,
        }
        return self._build_sign_send(action)

    # ═══════════════════════════════════════════════════════════════════════════
    # RATE LIMITING
    # ═══════════════════════════════════════════════════════════════════════════

    def reserve_request_weight(self, weight: int) -> dict:
        """
        Purchase additional rate limit capacity.

        Cost: 0.0005 USDC per request from Perps balance.

        Args:
            weight: Number of requests to reserve

        Returns:
            Exchange response

        Example:
            sdk.reserve_request_weight(1000)  # Reserve 1000 additional requests
        """
        action = {
            "type": "reserveRequestWeight",
            "weight": weight,
        }
        return self._build_sign_send(action)

    # ═══════════════════════════════════════════════════════════════════════════
    # ADDITIONAL MARGIN OPERATIONS
    # ═══════════════════════════════════════════════════════════════════════════

    def top_up_isolated_only_margin(
        self,
        asset: Union[str, int],
        leverage: Union[float, int, str],
    ) -> dict:
        """
        Top up isolated-only margin to target a specific leverage.

        This is an alternative to update_isolated_margin that targets a specific
        leverage level instead of specifying a USDC margin amount. The system
        will add the required margin to achieve the target leverage.

        Args:
            asset: Asset name (str) or index (int)
            leverage: Target leverage as a float (e.g., 5.0 for 5x leverage)

        Returns:
            Exchange response

        Example:
            # Adjust margin to achieve 5x leverage on BTC position
            sdk.top_up_isolated_only_margin("BTC", 5.0)
        """
        # Resolve asset name to index if string
        asset_idx = self._resolve_asset_index(asset) if isinstance(asset, str) else asset

        action = {
            "type": "topUpIsolatedOnlyMargin",
            "asset": asset_idx,
            "leverage": str(leverage),  # API expects leverage as string
        }
        return self._build_sign_send(action)

    # ═══════════════════════════════════════════════════════════════════════════
    # EVM TRANSFERS WITH DATA
    # ═══════════════════════════════════════════════════════════════════════════

    def send_to_evm_with_data(
        self,
        token: str,
        amount: Union[float, str],
        destination: str,
        data: str,
        *,
        source_dex: str,
        destination_chain_id: int,
        gas_limit: int,
        address_encoding: str = "hex",
    ) -> dict:
        """
        Transfer tokens to HyperEVM with custom data payload.

        Send tokens from HyperCore to a HyperEVM address with arbitrary data attached,
        enabling interactions with smart contracts.

        Args:
            token: Token in "tokenName:tokenId" format (e.g., "PURR:0xc4bf...")
            amount: Amount to transfer
            destination: Destination address on HyperEVM (42-char hex)
            data: Hex-encoded data payload (e.g., "0x...")
            source_dex: Source DEX name (perp DEX name to transfer from)
            destination_chain_id: Target chain ID (e.g., 999 for HyperEVM mainnet)
            gas_limit: Gas limit for the EVM transaction
            address_encoding: Address encoding format ("hex" or "base58", default: "hex")

        Returns:
            Exchange response

        Example:
            # Send 100 PURR to a contract with custom calldata
            sdk.send_to_evm_with_data(
                token="PURR:0xc4bf...",
                amount=100,
                destination="0xContract...",
                data="0x1234abcd...",
                source_dex="",
                destination_chain_id=999,
                gas_limit=100000,
            )
        """
        nonce = int(time_module.time() * 1000)
        action = {
            "type": "sendToEvmWithData",
            "hyperliquidChain": self._chain,
            "signatureChainId": self._chain_id,
            "token": token,
            "amount": str(amount),
            "sourceDex": source_dex,
            "destinationRecipient": destination,
            "addressEncoding": address_encoding,
            "destinationChainId": destination_chain_id,
            "gasLimit": gas_limit,
            "data": data,
            "nonce": nonce,
        }
        return self._build_sign_send(action)

    # ═══════════════════════════════════════════════════════════════════════════
    # AGENT ABSTRACTION
    # ═══════════════════════════════════════════════════════════════════════════

    def agent_set_abstraction(
        self,
        mode: str,
    ) -> dict:
        """
        Set account abstraction mode as an agent.

        This is the agent-level version of set_abstraction, used when
        operating as an approved agent on behalf of a user.

        Args:
            mode: Abstraction mode - "disabled" (or "i"), "unifiedAccount" (or "u"),
                  or "portfolioMargin" (or "p")

        Returns:
            Exchange response

        Examples:
            # As an agent, enable unified account
            sdk.agent_set_abstraction("unifiedAccount")

            # Disable abstraction
            sdk.agent_set_abstraction("disabled")
        """
        # Map full mode names to short codes per API spec
        mode_map = {
            "disabled": "i",
            "unifiedAccount": "u",
            "portfolioMargin": "p",
            "i": "i",
            "u": "u",
            "p": "p",
        }
        short_mode = mode_map.get(mode)
        if short_mode is None:
            raise ValidationError(
                f"Invalid mode: {mode}",
                guidance='Use "disabled", "unifiedAccount", or "portfolioMargin"',
            )

        action = {
            "type": "agentSetAbstraction",
            "abstraction": short_mode,
        }
        return self._build_sign_send(action)

    # ═══════════════════════════════════════════════════════════════════════════
    # NOOP (NONCE CONSUMPTION)
    # ═══════════════════════════════════════════════════════════════════════════

    def noop(self) -> dict:
        """
        No-operation action to consume a nonce.

        This action does nothing except increment the nonce. Useful for:
        - Invalidating previously signed but unsent transactions
        - Syncing nonce state
        - Testing signing infrastructure

        Returns:
            Exchange response

        Example:
            sdk.noop()  # Consume nonce without any action
        """
        action = {
            "type": "noop",
        }
        return self._build_sign_send(action)

    # ═══════════════════════════════════════════════════════════════════════════
    # VALIDATOR OPERATIONS
    # ═══════════════════════════════════════════════════════════════════════════

    def validator_l1_stream(
        self,
        risk_free_rate: str,
    ) -> dict:
        """
        Submit a validator vote for the risk-free rate.

        This is a validator-only action for participating in the L1 consensus
        on the risk-free rate used for funding calculations.

        Args:
            risk_free_rate: Proposed rate as a decimal string (e.g., "0.04" for 4%)

        Returns:
            Exchange response

        Example:
            # Validator submits their rate vote (4%)
            sdk.validator_l1_stream("0.04")
        """
        action = {
            "type": "validatorL1Stream",
            "riskFreeRate": risk_free_rate,
        }
        return self._build_sign_send(action)

    # ═══════════════════════════════════════════════════════════════════════════
    # POSITION MANAGEMENT
    # ═══════════════════════════════════════════════════════════════════════════

    def close_position(
        self,
        asset: str,
        slippage: Optional[float] = None,
        *,
        vault_address: Optional[str] = None,
        expires_after: Optional[int] = None,
    ) -> PlacedOrder:
        """
        Close an open position completely.

        The API queries your position and builds the counter-order automatically.

        Args:
            asset: Asset to close ("BTC", "ETH")
            slippage: Slippage tolerance as decimal (e.g. 0.05 = 5%).
                      Default: SDK-level setting (3%). Range: 0.1%-10%.
            vault_address: Close on behalf of a vault/subaccount (42-char hex).
            expires_after: Action TTL — reject if not executed by this ms timestamp.

        Returns:
            PlacedOrder for the closing trade

        Example:
            sdk.close_position("BTC")
            sdk.close_position("BTC", slippage=0.05)  # 5% slippage
        """
        # The worker sizes the close from action.user, so a vault close must
        # target the vault's position, not the wallet's.
        action = {
            "type": "closePosition",
            "asset": asset,
            "user": vault_address or self.address,
        }

        result = self._build_sign_send(
            action,
            slippage=slippage,
            vault_address=vault_address,
            expires_after=expires_after,
        )

        # Build a pseudo PlacedOrder from the response
        order = Order.sell(asset)  # Direction determined by API
        order._size = "0"  # Will be filled from response
        return PlacedOrder.from_response(
            result.get("exchangeResponse", {}),
            order,
            sdk=self,
        )

    # ═══════════════════════════════════════════════════════════════════════════
    # ORDER MANAGEMENT
    # ═══════════════════════════════════════════════════════════════════════════

    def cancel(
        self,
        oid: int,
        asset: Optional[Union[str, int]] = None,
        *,
        fast: bool = False,
        vault_address: Optional[str] = None,
        expires_after: Optional[int] = None,
    ) -> dict:
        """
        Cancel an order by OID.

        Args:
            oid: Order ID to cancel
            asset: Asset name (str) or index (int). Optional but speeds up cancellation.
            fast: Request fast cancellation (adds the "f" flag to the cancel action).
            vault_address: Cancel on behalf of a vault/subaccount (42-char hex).
            expires_after: Action TTL — reject if not executed by this ms timestamp.

        Returns:
            Exchange response

        Raises:
            ValidationError: If oid is invalid
        """
        if not isinstance(oid, int) or oid <= 0:
            raise ValidationError(f"oid must be a positive integer, got: {oid}")

        # Resolve asset to index if provided as string
        asset_idx = 0
        if asset is not None:
            asset_idx = self._resolve_asset_index(asset) if isinstance(asset, str) else asset

        cancel_action = {
            "type": "cancel",
            "cancels": [{"a": asset_idx, "o": oid}],
        }
        # Only emit "f" when true — the backend strips f:false anyway,
        # and omitting it keeps wire compat with existing servers.
        if fast:
            cancel_action["f"] = True
        return self._build_sign_send(
            cancel_action,
            vault_address=vault_address,
            expires_after=expires_after,
        )

    def cancel_all(
        self,
        asset: Optional[str] = None,
        *,
        fast: bool = False,
        vault_address: Optional[str] = None,
        expires_after: Optional[int] = None,
    ) -> dict:
        """
        Cancel all open orders.

        Args:
            asset: Only cancel orders for this asset (optional)
            fast: Request fast cancellation (adds the "f" flag to the cancel action).
            vault_address: Cancel on behalf of a vault/subaccount (42-char hex).
            expires_after: Action TTL — reject if not executed by this ms timestamp.

        Returns:
            Exchange response
        """
        # When cancelling on behalf of a vault, enumerate the vault's open
        # orders, not the wallet's.
        orders = self.open_orders(vault_address)

        if not orders["orders"]:
            return {"message": "No orders to cancel"}

        if asset:
            # Get cancel action for specific asset
            cancel_actions = orders.get("cancelActions", {}).get("byAsset", {})
            if asset not in cancel_actions:
                return {"message": f"No {asset} orders to cancel"}
            cancel_action = cancel_actions[asset]
        else:
            # Cancel all
            cancel_action = orders.get("cancelActions", {}).get("all")
            if not cancel_action:
                return {"message": "No orders to cancel"}

        if fast:
            cancel_action = {**cancel_action, "f": True}
        return self._build_sign_send(
            cancel_action,
            vault_address=vault_address,
            expires_after=expires_after,
        )

    def cancel_by_cloid(
        self,
        cloid: str,
        asset: Union[str, int],
        *,
        fast: bool = False,
        vault_address: Optional[str] = None,
        expires_after: Optional[int] = None,
    ) -> dict:
        """
        Cancel an order by client order ID (cloid).

        Args:
            cloid: Client order ID (hex string, e.g., "0x...")
            asset: Asset name (str) or index (int)
            fast: Request fast cancellation (adds the "f" flag to the cancel action).
            vault_address: Cancel on behalf of a vault/subaccount (42-char hex).
            expires_after: Action TTL — reject if not executed by this ms timestamp.

        Returns:
            Exchange response
        """
        # Resolve asset name to index if string
        asset_idx = self._resolve_asset_index(asset) if isinstance(asset, str) else asset

        cancel_action = {
            "type": "cancelByCloid",
            "cancels": [{"asset": asset_idx, "cloid": cloid}],
        }
        if fast:
            cancel_action["f"] = True
        return self._build_sign_send(
            cancel_action,
            vault_address=vault_address,
            expires_after=expires_after,
        )

    def schedule_cancel(
        self,
        time: Optional[int] = None,
        *,
        vault_address: Optional[str] = None,
        expires_after: Optional[int] = None,
    ) -> dict:
        """
        Schedule cancellation of all orders after a delay.

        This is a dead-man's switch — if you don't send another scheduleCancel
        before the time expires, all orders are cancelled.

        Args:
            time: Unix timestamp (ms) when to cancel. If None, cancels the scheduled cancel.
            vault_address: Schedule on behalf of a vault/subaccount (42-char hex).
            expires_after: Action TTL — reject if not executed by this ms timestamp.

        Returns:
            Exchange response

        Example:
            # Cancel all orders in 60 seconds
            sdk.schedule_cancel(int(time.time() * 1000) + 60000)

            # Cancel the scheduled cancel
            sdk.schedule_cancel(None)
        """
        cancel_action: dict = {"type": "scheduleCancel"}
        if time is not None:
            cancel_action["time"] = time
        return self._build_sign_send(
            cancel_action,
            vault_address=vault_address,
            expires_after=expires_after,
        )

    def modify(
        self,
        oid: int,
        asset: str,
        side: Union[str, Side],
        price: str,
        size: str,
        *,
        tif: Union[str, TIF] = TIF.GTC,
        reduce_only: bool = False,
        vault_address: Optional[str] = None,
        expires_after: Optional[int] = None,
    ) -> PlacedOrder:
        """
        Modify an existing order.

        Args:
            oid: Order ID to modify
            asset: Asset
            side: "buy" or "sell"
            price: New price
            size: New size
            tif: Time in force (default: GTC)
            reduce_only: Reduce only flag
            vault_address: Modify on behalf of a vault/subaccount (42-char hex).
            expires_after: Action TTL — reject if not executed by this ms timestamp.

        Returns:
            PlacedOrder with new details

        Raises:
            ValidationError: If inputs are invalid
        """
        # Input validation
        if not isinstance(oid, int) or oid <= 0:
            raise ValidationError(f"oid must be a positive integer, got: {oid}")
        if not asset or not isinstance(asset, str):
            raise ValidationError(f"asset must be a non-empty string, got: {asset}")

        if isinstance(side, Side):
            side = side.value
        if side not in ("buy", "sell"):
            raise ValidationError(f"side must be 'buy' or 'sell', got: {side}")

        if isinstance(tif, TIF):
            tif = tif.value
        if tif not in ("gtc", "ioc", "alo"):
            raise ValidationError(f"tif must be 'gtc', 'ioc', or 'alo', got: {tif}")

        # Validate price and size are convertible to numbers
        try:
            float(price)
        except (ValueError, TypeError):
            raise ValidationError(f"price must be a valid number, got: {price}")
        try:
            float(size)
        except (ValueError, TypeError):
            raise ValidationError(f"size must be a valid number, got: {size}")

        modify_action = {
            "type": "batchModify",
            "modifies": [{
                "oid": oid,
                "order": {
                    "a": asset,
                    "b": side == "buy",
                    "p": format_decimal(price),
                    "s": format_decimal(size),
                    "r": reduce_only,
                    "t": {"limit": {"tif": tif.capitalize()}},
                },
            }],
        }

        result = self._build_sign_send(
            modify_action,
            vault_address=vault_address,
            expires_after=expires_after,
        )

        order = Order(asset=asset, side=Side.BUY if side == "buy" else Side.SELL)
        order._price = price
        order._size = size

        return PlacedOrder.from_response(
            result.get("exchangeResponse", {}),
            order,
            sdk=self,
        )

    # ═══════════════════════════════════════════════════════════════════════════
    # QUERIES
    # ═══════════════════════════════════════════════════════════════════════════

    def open_orders(
        self,
        user: Optional[str] = None,
        *,
        dex: Optional[str] = None,
    ) -> dict:
        """
        Get open orders with enriched info and pre-built cancel actions.

        Args:
            user: User address (default: self, requires private key)
            dex: The perp dex name for HIP-3 (default: first perp dex)

        Returns:
            {
                "count": 5,
                "orders": [...],
                "cancelActions": {
                    "byAsset": {"BTC": {...}, "ETH": {...}},
                    "all": {...}
                }
            }
        """
        if user is None:
            self._require_wallet()
            user = self.address
        body: Dict[str, Any] = {"user": user}
        if dex is not None:
            body["dex"] = dex
        return self._post("/openOrders", body)

    def order_status(
        self,
        oid: int,
        user: Optional[str] = None,
        *,
        dex: Optional[str] = None,
    ) -> dict:
        """
        Get detailed status for an order.

        Args:
            oid: Order ID
            user: User address (default: self, requires private key)
            dex: The perp dex name for HIP-3 (default: first perp dex)

        Returns:
            Order status with explanation
        """
        if user is None:
            self._require_wallet()
            user = self.address
        body: Dict[str, Any] = {"user": user, "oid": oid}
        if dex is not None:
            body["dex"] = dex
        return self._post("/orderStatus", body)

    def markets(self) -> dict:
        """
        Get all available markets.

        Returns:
            {
                "perps": [...],
                "spot": [...],
                "hip3": {...},  # Grouped by DEX
                "hip4": [...]   # HIP-4 prediction market side symbols
            }
        """
        return self._get("/markets")

    def prediction_markets(self) -> PredictionMarkets:
        """
        List active HIP-4 prediction markets with human-readable metadata.

        Each market has tradeable ``yes`` and ``no`` sides that can be passed
        directly to ``buy``/``sell``.

        Example:
            markets = sdk.prediction_markets()
            market = markets.find(underlying="BTC")
            sdk.buy(market.yes, size=20, price="0.63")
        """
        outcome_meta = self._post_info({"type": "outcomeMeta"})
        mids = self._post_info({"type": "allMids"})
        return build_prediction_markets(outcome_meta.get("outcomes", []), mids)

    def predictions(self) -> PredictionMarkets:
        """Alias for prediction_markets()."""
        return self.prediction_markets()

    def prediction_market(
        self,
        query: Optional[str] = None,
        *,
        underlying: Optional[str] = None,
        target_price: Optional[str] = None,
        expiry: Optional[str] = None,
    ) -> PredictionMarket:
        """Find one HIP-4 prediction market by text or structured fields."""
        market = self.prediction_markets().find(
            query,
            underlying=underlying,
            target_price=target_price,
            expiry=expiry,
        )
        if market is None:
            raise ValidationError(
                "No matching prediction market found",
                guidance="Call sdk.prediction_markets() to list active HIP-4 markets.",
            )
        return market

    def prediction_sides(self) -> List[PredictionSide]:
        """Return a flat list of tradeable HIP-4 sides."""
        return [side for market in self.prediction_markets() for side in market.sides]

    def buy_usdh(
        self,
        amount_usdc: Union[float, int, str, Decimal],
        *,
        slippage: Optional[float] = None,
    ) -> PlacedOrder:
        """Buy USDH with USDC for HIP-4 prediction markets."""
        return self.market_buy("@230", notional=float(amount_usdc), slippage=slippage)

    def sell_usdh(
        self,
        amount_usdh: Union[float, int, str, Decimal],
        *,
        slippage: Optional[float] = None,
    ) -> PlacedOrder:
        """Sell USDH back to USDC."""
        return self.market_sell("@230", size=str(amount_usdh), slippage=slippage)

    def outcomes(self) -> dict:
        """List enriched HIP-4 outcome metadata and helper action shapes."""
        return self._get("/outcomes")

    def outcome_balances(
        self,
        outcome: Union[int, str],
        user: Optional[str] = None,
    ) -> dict:
        """Get USDH and Yes/No balances for one HIP-4 outcome."""
        if user is None:
            self._require_wallet()
            user = self.address
        return self._get("/outcomes/balances", params={"user": user, "outcome": str(outcome)})

    def outcome_split(
        self,
        outcome: Union[int, str],
        amount: Union[float, int, str, Decimal],
    ) -> dict:
        """Spend USDH and mint equal Yes/No shares for an outcome."""
        action = {
            "type": "outcomeSplit",
            "outcome": int(outcome),
            "amount": str(amount),
        }
        return self._build_sign_send(action)

    def outcome_merge(
        self,
        outcome: Union[int, str],
        amount: Optional[Union[float, int, str, Decimal]] = None,
    ) -> dict:
        """Burn matching Yes/No shares and return USDH. ``amount=None`` means max."""
        action = {
            "type": "outcomeMerge",
            "outcome": int(outcome),
            "amount": None if amount is None else str(amount),
        }
        return self._build_sign_send(action)

    def outcome_merge_question(
        self,
        question: Union[int, str],
        amount: Optional[Union[float, int, str, Decimal]] = None,
    ) -> dict:
        """Merge every outcome in a question. ``amount=None`` means max."""
        action = {
            "type": "outcomeMergeQuestion",
            "question": int(question),
            "amount": None if amount is None else str(amount),
        }
        return self._build_sign_send(action)

    def outcome_negate(
        self,
        question: Union[int, str],
        outcome: Union[int, str],
        amount: Union[float, int, str, Decimal],
    ) -> dict:
        """Negate one outcome share into the complementary outcome set."""
        action = {
            "type": "outcomeNegate",
            "question": int(question),
            "outcome": int(outcome),
            "amount": str(amount),
        }
        return self._build_sign_send(action)

    def dexes(self) -> dict:
        """Get all HIP-3 DEXes."""
        return self._get("/dexes")

    def preflight(
        self,
        asset: str,
        side: Union[str, Side],
        price: Union[float, int, str],
        size: Union[float, str],
        *,
        tif: Union[str, TIF] = TIF.GTC,
        reduce_only: bool = False,
    ) -> dict:
        """
        Validate an order before signing (preflight check).

        Catches invalid prices (wrong tick size) and sizes (too many decimals)
        BEFORE you sign, saving failed transactions.

        Args:
            asset: Asset name ("BTC", "ETH", "xyz:SILVER")
            side: "buy" or "sell"
            price: Order price
            size: Order size
            tif: Time in force (default: GTC)
            reduce_only: Reduce only flag

        Returns:
            {"valid": true} or {"valid": false, "error": "...", "suggestion": "..."}

        Example:
            result = sdk.preflight("BTC", "buy", price=67000.123456, size=0.001)
            if not result["valid"]:
                print(f"Invalid: {result['error']}")
                print(f"Try: {result['suggestion']}")
        """
        if isinstance(side, Side):
            side = side.value
        if isinstance(tif, TIF):
            tif = tif.value

        order = {
            "a": asset,
            "b": side == "buy",
            "p": format_decimal(price),
            "s": format_decimal(size),
            "r": reduce_only,
            "t": {"limit": {"tif": tif.capitalize()}},
        }

        return self._post("/preflight", {"action": {"type": "order", "orders": [order]}})

    def approval_status(self, user: Optional[str] = None) -> dict:
        """
        Check builder fee approval status.

        Args:
            user: User address (default: self, requires private key)

        Returns:
            {"approved": true, "maxFeeRate": "1%", ...}
        """
        if user is None:
            self._require_wallet()
            user = self.address
        return self._get("/approval", params={"user": user})

    def get_mid(self, asset: Union[str, PredictionSide]) -> float:
        """
        Get current mid price for an asset.

        Args:
            asset: Asset name ("BTC", "ETH", "xyz:SILVER")

        Returns:
            Mid price as float
        """
        asset = self._asset_name(asset)
        if self._is_prediction_asset(asset):
            asset = self._prediction_symbol(asset)

        # HIP-3 markets need dex parameter
        if ":" in asset:
            dex = asset.split(":")[0]
            data = self._post_info({"type": "allMids", "dex": dex})
        else:
            data = self._post_info({"type": "allMids"})

        return float(data.get(asset, 0))

    def refresh_markets(self) -> dict:
        """Force refresh of market metadata cache."""
        self._markets_cache = self.markets()
        self._markets_cache_time = time_module.time()
        return self._markets_cache

    def _get_size_decimals(self, asset: Union[str, PredictionSide]) -> int:
        """Get the maximum decimal places for order size on this market (cached)."""
        asset = self._asset_name(asset)
        if self._is_prediction_asset(asset):
            self._sz_decimals_cache[asset] = 0
            return 0

        # Check cache first
        if asset in self._sz_decimals_cache:
            return self._sz_decimals_cache[asset]

        try:
            # Use cached markets or fetch fresh (with TTL)
            now = time_module.time()
            if self._markets_cache is None or (now - self._markets_cache_time) > self.CACHE_TTL:
                self._markets_cache = self.markets()
                self._markets_cache_time = now

            markets = self._markets_cache

            # Check perps
            for m in markets.get("perps", []):
                if m.get("name") == asset:
                    decimals = m.get("szDecimals", 5)
                    self._sz_decimals_cache[asset] = decimals
                    return decimals
            # Check spot
            for m in markets.get("spot", []):
                if m.get("name") == asset:
                    decimals = m.get("szDecimals", 5)
                    self._sz_decimals_cache[asset] = decimals
                    return decimals
            # Check HIP-3 markets (both "dex:COIN" and unprefixed "COIN")
            hip3_markets = markets.get("hip3", {})
            if ":" in asset:
                dex_name, coin_name = asset.split(":", 1)
                for m in hip3_markets.get(dex_name, []):
                    if m.get("name") in (coin_name, asset):
                        decimals = m.get("szDecimals", 5)
                        self._sz_decimals_cache[asset] = decimals
                        return decimals
            for dex, dex_markets in hip3_markets.items():
                for m in dex_markets:
                    if m.get("name") == asset or f"{dex}:{m.get('name')}" == asset:
                        decimals = m.get("szDecimals", 5)
                        self._sz_decimals_cache[asset] = decimals
                        return decimals
            # Check HIP-4 prediction market side symbols
            for m in markets.get("hip4", []):
                if m.get("name") == asset:
                    decimals = m.get("szDecimals", 0)
                    self._sz_decimals_cache[asset] = decimals
                    return decimals
        except Exception:
            pass

        # Default to 5 decimals (safe for most markets)
        return 5

    def _resolve_asset_index(self, asset: Union[str, PredictionSide]) -> int:
        """Resolve asset name to numeric index (required by some API endpoints)."""
        asset = self._asset_name(asset)
        if asset.startswith("#") and asset[1:].isdigit():
            return 100_000_000 + int(asset[1:])
        if asset.startswith("+") and asset[1:].isdigit():
            return 100_000_000 + int(asset[1:])
        if asset.startswith("@") and asset[1:].isdigit():
            return 10_000 + int(asset[1:])
        if asset.isdigit():
            return int(asset)

        try:
            # Use cached markets or fetch fresh (with TTL)
            now = time_module.time()
            if self._markets_cache is None or (now - self._markets_cache_time) > self.CACHE_TTL:
                self._markets_cache = self.markets()
                self._markets_cache_time = now

            markets = self._markets_cache

            # Check perps - prefer explicit index field, fallback to universe position
            for i, m in enumerate(markets.get("perps", [])):
                if m.get("name") == asset:
                    return int(m.get("index", i))

            # Check spot - prefer explicit index field (sparse universe), fallback to 10000 + position
            for i, m in enumerate(markets.get("spot", [])):
                if m.get("name") == asset:
                    return int(m.get("index", 10_000 + i))

            # Check HIP-3 markets (both "dex:COIN" and unprefixed "COIN")
            hip3_markets = markets.get("hip3", {})
            if ":" in asset:
                dex_name, coin_name = asset.split(":", 1)
                for m in hip3_markets.get(dex_name, []):
                    if m.get("name") in (coin_name, asset):
                        raw_idx = m.get("index") if "index" in m else m.get("assetId")
                        if raw_idx is not None:
                            return int(raw_idx)
            for dex, dex_markets in hip3_markets.items():
                for m in dex_markets:
                    if m.get("name") == asset or f"{dex}:{m.get('name')}" == asset:
                        raw_idx = m.get("index") if "index" in m else m.get("assetId")
                        if raw_idx is not None:
                            return int(raw_idx)

            # Check HIP-4 prediction market side symbols
            for m in markets.get("hip4", []):
                if m.get("name") == asset:
                    return int(m.get("index", 0))

        except Exception:
            pass

        raise ValidationError(
            f"Could not resolve asset '{asset}' to index",
            guidance="Check the asset name or use numeric index directly.",
        )

    # ═══════════════════════════════════════════════════════════════════════════
    # APPROVAL MANAGEMENT
    # ═══════════════════════════════════════════════════════════════════════════

    def approve_builder_fee(self, max_fee: str = "1%", builder: Optional[str] = None) -> dict:
        """
        Approve builder fee for trading.

        Args:
            max_fee: Maximum fee rate (e.g., "0.001%" or "1%")
            builder: Builder address (default: QuickNode builder)

        Returns:
            Exchange response
        """
        # Default to QuickNode builder address
        if builder is None:
            builder = "0x8D62d3000eF0639d1fc9667D06BE7BB98d9993F5"

        action = {
            "type": "approveBuilderFee",
            "hyperliquidChain": self._chain,
            "signatureChainId": self._chain_id,
            "maxFeeRate": max_fee,
            "builder": builder,
            "nonce": int(time_module.time() * 1000),
        }
        return self._build_sign_send(action)

    def revoke_builder_fee(self, builder: Optional[str] = None) -> dict:
        """
        Revoke builder fee approval.

        Args:
            builder: Builder address (default: QuickNode builder)
        """
        return self.approve_builder_fee("0%", builder=builder)

    # ═══════════════════════════════════════════════════════════════════════════
    # INTERNAL METHODS
    # ═══════════════════════════════════════════════════════════════════════════

    def _place_order(
        self,
        asset: Union[str, PredictionSide],
        side: Side,
        size: Optional[Union[float, str]],
        notional: Optional[float],
        price: Optional[Union[float, int, str]],
        tif: Union[str, TIF],
        reduce_only: bool,
        grouping: OrderGrouping = OrderGrouping.NA,
        slippage: Optional[float] = None,
        priority_fee: Optional[Union[int, str]] = None,
        vault_address: Optional[str] = None,
        expires_after: Optional[int] = None,
    ) -> PlacedOrder:
        """Internal order placement logic."""
        asset = self._asset_name(asset)

        # Build order
        order = Order(asset=asset, side=side)

        # Handle TIF early so notional limit orders can size against explicit limit price
        if isinstance(tif, str):
            tif = TIF(tif.lower())
        order._tif = tif

        # Handle size
        if notional:
            if tif != TIF.MARKET and price is not None:
                ref_price = Decimal(str(price))
                if ref_price <= 0:
                    raise ValidationError(
                        "Price must be positive",
                        guidance=f"Got price={price}, use a positive value like 67000",
                    )
            else:
                mid = self.get_mid(asset)
                if mid == 0:
                    raise ValidationError(
                        f"Could not fetch price for {asset}",
                        guidance="Check the asset name or try again.",
                    )
                ref_price = Decimal(str(mid))
            # Get size decimals for this market (default 5 for most)
            sz_decimals = self._get_size_decimals(asset)
            if self._is_prediction_asset(asset):
                size = int(
                    (Decimal(str(notional)) / ref_price).to_integral_value(
                        rounding="ROUND_CEILING"
                    )
                )
            else:
                size = round(float(Decimal(str(notional)) / ref_price), sz_decimals)

        if size is None:
            raise ValidationError(
                "Either size or notional is required",
                guidance="Use size=0.001 or notional=100",
            )

        order._size = format_decimal(size)

        # Handle price (not needed for market orders)
        if tif != TIF.MARKET and price is not None:
            order._price = format_decimal(price)

        if reduce_only:
            order._reduce_only = True

        return self._execute_order(
            order,
            grouping,
            slippage=slippage,
            priority_fee=priority_fee,
            vault_address=vault_address,
            expires_after=expires_after,
        )

    def _execute_order(
        self,
        order: Order,
        grouping: OrderGrouping = OrderGrouping.NA,
        slippage: Optional[float] = None,
        priority_fee: Optional[Union[int, str]] = None,
        vault_address: Optional[str] = None,
        expires_after: Optional[int] = None,
    ) -> PlacedOrder:
        """Execute an order through build→sign→send."""
        action = order.to_action()
        effective_priority_fee = (
            priority_fee if priority_fee is not None else order._priority_fee
        )
        if grouping != OrderGrouping.NA and effective_priority_fee is not None:
            raise ValidationError(
                "priority_fee cannot be combined with TP/SL grouping",
                guidance="Use priority_fee on standalone IOC/market orders, or omit grouping.",
            )
        self._validate_prediction_order(
            order.asset,
            order._size,
            order._price,
            order._tif == TIF.MARKET,
            order.side == Side.BUY,
            effective_priority_fee,
        )
        # Add grouping if specified
        if grouping != OrderGrouping.NA:
            action["grouping"] = grouping.value
        result = self._build_sign_send(
            action,
            slippage=slippage,
            priority_fee=effective_priority_fee,
            vault_address=vault_address,
            expires_after=expires_after,
        )
        return PlacedOrder.from_response(
            result.get("exchangeResponse", {}),
            order,
            sdk=self,
        )

    def _require_wallet(self) -> None:
        """Ensure a wallet or external signer is configured for signing operations."""
        if self._wallet is None and self._signer is None:
            raise ValueError(
                "Private key or signer required for this operation. "
                "Pass private_key/signer to HyperliquidSDK() or set PRIVATE_KEY env var."
            )

    def _build_sign_send(
        self,
        action: dict,
        slippage: Optional[float] = None,
        priority_fee: Optional[Union[int, str]] = None,
        vault_address: Optional[str] = None,
        expires_after: Optional[int] = None,
    ) -> dict:
        """
        The magic ceremony — build, sign, send in one call.

        1. Build: POST action to get hash (with slippage for market orders)
        2. Sign: Sign the hash locally
        3. Send: POST action + nonce + signature

        vaultAddress and expiresAfter are top-level exchange-request fields.
        They are folded into the action hash by the build step, so they must
        ride BOTH payloads: build (so the signed hash covers them) and send
        (so the worker recovers the signer and forwards them to Hyperliquid).
        """
        self._require_wallet()

        # Step 1: Build
        effective_slippage = slippage if slippage is not None else self._slippage
        build_payload = {"action": action, "slippage": effective_slippage}
        normalized_priority_fee = self._normalize_priority_fee(priority_fee)
        if normalized_priority_fee is not None:
            build_payload["priorityFee"] = normalized_priority_fee
        normalized_expires_after = self._normalize_expires_after(expires_after)
        if vault_address is not None:
            build_payload["vaultAddress"] = vault_address
        if normalized_expires_after is not None:
            build_payload["expiresAfter"] = normalized_expires_after

        build_result = self._exchange(build_payload)

        if "hash" not in build_result:
            raise BuildError(
                "Build response missing hash",
                raw=build_result,
            )

        # Step 2: Sign
        sig = self._sign_hash(build_result["hash"])

        # Step 3: Send
        send_payload = {
            "action": build_result.get("action", action),
            "nonce": build_result["nonce"],
            "signature": sig,
        }
        if vault_address is not None:
            send_payload["vaultAddress"] = vault_address
        if normalized_expires_after is not None:
            send_payload["expiresAfter"] = normalized_expires_after

        return self._exchange(send_payload)

    def _asset_name(self, asset: Union[str, PredictionSide]) -> str:
        """Normalize a user-facing asset input into the Hyperliquid symbol."""
        if isinstance(asset, PredictionSide):
            return asset.symbol
        return str(asset)

    def _is_prediction_asset(self, asset: Union[str, PredictionSide]) -> bool:
        name = self._asset_name(asset)
        if name.startswith("#") or name.startswith("+"):
            return name[1:].isdigit()
        if name.isdigit():
            return int(name) >= 100_000_000
        return False

    def _prediction_symbol(self, asset: Union[str, PredictionSide]) -> str:
        name = self._asset_name(asset)
        if name.startswith("+"):
            return f"#{name[1:]}"
        if name.isdigit() and int(name) >= 100_000_000:
            return f"#{int(name) - 100_000_000}"
        return name

    def _validate_prediction_order(
        self,
        asset: Union[str, PredictionSide],
        size: Optional[str],
        price: Optional[str],
        is_market: bool,
        is_buy: bool,
        priority_fee: Optional[Union[int, str]],
    ) -> None:
        if not self._is_prediction_asset(asset):
            return

        if priority_fee is not None:
            raise ValidationError(
                "priority_fee is not supported for HIP-4 prediction markets",
                guidance="Omit priority_fee when trading market.yes, market.no, or # markets.",
            )

        if size is None:
            return

        size_dec = Decimal(str(size))
        if size_dec != size_dec.to_integral_value():
            raise ValidationError(
                "HIP-4 prediction market size must be a whole number of contracts",
                guidance="Use size=20, not size=20.5.",
            )

        px = Decimal(str(price)) if price is not None else None
        if px is None and is_market:
            mid = self.get_mid(self._prediction_symbol(asset))
            if mid:
                px = Decimal(str(mid))

        if is_buy and px is not None and size_dec * px < Decimal("10"):
            raise ValidationError(
                "HIP-4 prediction market orders must have minimum value of 10 USDH",
                guidance="Increase size or price, or call sdk.buy_usdh(...) before trading.",
            )

    def _hype_to_wei(self, amount: Union[float, int, str, Decimal]) -> int:
        """Convert HYPE to Hyperliquid's 8-decimal integer wei."""
        dec = Decimal(str(amount))
        if dec <= 0:
            raise ValidationError(
                "HYPE amount must be positive",
                guidance="Use a positive amount like 0.001",
            )
        wei = int(dec * (10 ** self.HYPE_WEI_DECIMALS))
        if wei <= 0:
            raise ValidationError(
                "HYPE amount is too small",
                guidance="Minimum unit is 0.00000001 HYPE",
            )
        return wei

    def _normalize_priority_fee(
        self,
        priority_fee: Optional[Union[int, str]],
    ) -> Optional[int]:
        """Normalize optional Hyperliquid priority fee p."""
        if priority_fee is None:
            return None
        try:
            value = int(priority_fee)
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                "priority_fee must be an unsigned integer",
                guidance="Use priority_fee=10000 for 1 bp.",
            ) from exc
        if value < 0:
            raise ValidationError(
                "priority_fee must be an unsigned integer",
                guidance="Use priority_fee=10000 for 1 bp.",
            )
        return value

    def _normalize_expires_after(
        self,
        expires_after: Optional[Union[int, str]],
    ) -> Optional[int]:
        """Normalize optional action TTL expiresAfter (ms timestamp)."""
        if expires_after is None:
            return None
        try:
            value = int(expires_after)
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                "expires_after must be an unsigned integer (ms timestamp)",
                guidance="Use expires_after=int(time.time() * 1000) + 60000.",
            ) from exc
        if value < 0:
            raise ValidationError(
                "expires_after must be an unsigned integer (ms timestamp)",
                guidance="Use expires_after=int(time.time() * 1000) + 60000.",
            )
        return value

    def _sign_hash(self, hash_hex: str) -> dict:
        """Sign a hash with the external signer if configured, else the wallet.

        An external-signer failure is raised as SignerError (the caller's
        KMS/HSM/service erred), distinct from SignatureError, which the venue
        path uses to mean the exchange rejected the signature.
        """
        if self._signer is not None:
            try:
                sig = self._signer(hash_hex)
            except SignerError:
                raise
            except Exception as exc:  # noqa: BLE001 — wrap any signer failure
                raise SignerError(
                    f"external signer failed: {exc}",
                    guidance=(
                        "The signer callback raised (KMS/HSM/remote signing "
                        "service). This is not a venue rejection; check your signer."
                    ),
                ) from exc
            # The signer is user-supplied and may return a malformed value
            # without raising. Validate it so a None/incomplete result surfaces
            # as a clear SignerError instead of a confusing venue rejection.
            guidance = (
                "The signer callback returned a malformed signature (KMS/HSM/"
                "remote signing service). This is not a venue rejection; check "
                "your signer."
            )
            if not isinstance(sig, dict):
                raise SignerError(
                    f"external signer returned a non-dict signature: {type(sig).__name__}",
                    guidance=guidance,
                )
            if not sig.get("r") or not sig.get("s"):
                raise SignerError(
                    "external signer returned a signature with empty r or s",
                    guidance=guidance,
                )
            if sig.get("v") not in (27, 28):
                raise SignerError(
                    f"external signer returned invalid v={sig.get('v')!r} (must be 27 or 28)",
                    guidance=guidance,
                )
            return sig

        hash_bytes = bytes.fromhex(hash_hex.removeprefix("0x"))
        signed = self._wallet.unsafe_sign_hash(hash_bytes)
        return {
            "r": f"0x{signed.r:064x}",
            "s": f"0x{signed.s:064x}",
            "v": signed.v,
        }

    def _exchange(self, body: dict) -> dict:
        """POST to send/exchange endpoint (via QuickNode)."""
        try:
            resp = self._session.post(self._exchange_url, json=body, timeout=self._timeout)
        except requests.exceptions.Timeout:
            raise HyperliquidError(
                f"Exchange request timed out after {self._timeout}s",
                code="TIMEOUT",
            )
        except requests.exceptions.ConnectionError as e:
            raise HyperliquidError(f"Connection failed: {e}", code="CONNECTION_ERROR") from e

        try:
            data = resp.json()
        except ValueError:
            raise HyperliquidError("Invalid JSON response", code="PARSE_ERROR")

        if isinstance(data, dict) and data.get("error"):
            raise parse_api_error(data, resp.status_code)

        return data

    def _get(self, path: str, params: Optional[dict] = None) -> Any:
        """GET request to public worker API (for /approval, /markets, etc.)."""
        try:
            resp = self._session.get(f"{self._public_worker_url}{path}", params=params, timeout=self._timeout)
        except requests.exceptions.Timeout:
            raise HyperliquidError(
                f"Request timed out after {self._timeout}s",
                code="TIMEOUT",
            )
        except requests.exceptions.ConnectionError as e:
            raise HyperliquidError(f"Connection failed: {e}", code="CONNECTION_ERROR") from e

        try:
            data = resp.json()
        except ValueError:
            raise HyperliquidError("Invalid JSON response", code="PARSE_ERROR")

        if isinstance(data, dict) and data.get("error"):
            raise parse_api_error(data, resp.status_code)
        return data

    def _post(self, path: str, body: dict) -> Any:
        """POST request to public worker API (for /preflight, /approval, etc.)."""
        try:
            resp = self._session.post(f"{self._public_worker_url}{path}", json=body, timeout=self._timeout)
        except requests.exceptions.Timeout:
            raise HyperliquidError(
                f"Request timed out after {self._timeout}s",
                code="TIMEOUT",
            )
        except requests.exceptions.ConnectionError as e:
            raise HyperliquidError(f"Connection failed: {e}", code="CONNECTION_ERROR") from e

        try:
            data = resp.json()
        except ValueError:
            raise HyperliquidError("Invalid JSON response", code="PARSE_ERROR")

        if isinstance(data, dict) and data.get("error"):
            raise parse_api_error(data, resp.status_code)
        return data

    def _post_info(self, body: dict) -> dict:
        """POST to Hyperliquid info API.

        Routes requests based on method support:
        - QN-supported methods → user's QuickNode endpoint
        - Unsupported methods (allMids, l2Book, etc.) → public worker
        """
        req_type = body.get("type", "")

        # Route based on method support
        if req_type in self.QN_SUPPORTED_INFO_METHODS:
            url = self._info_url
        else:
            # Fallback to worker for unsupported methods
            url = f"{self._public_worker_url}/info"

        try:
            resp = self._session.post(url, json=body, timeout=self._timeout)
        except requests.exceptions.Timeout:
            raise HyperliquidError(
                f"Info request timed out after {self._timeout}s",
                code="TIMEOUT",
            )
        except requests.exceptions.ConnectionError as e:
            raise HyperliquidError(f"Connection failed: {e}", code="CONNECTION_ERROR") from e

        # Check for geo-blocking (403 with specific message)
        if resp.status_code == 403:
            try:
                error_data = resp.json()
                error_str = str(error_data).lower()
                if "restricted" in error_str or "jurisdiction" in error_str:
                    from .errors import GeoBlockedError
                    raise GeoBlockedError(error_data)
            except ValueError:
                pass  # Not JSON, handle below

        try:
            data = resp.json()
        except ValueError:
            raise HyperliquidError("Invalid JSON response", code="PARSE_ERROR")

        # Check for error responses (same pattern as _post)
        if isinstance(data, dict) and data.get("error"):
            raise parse_api_error(data, resp.status_code)
        return data

    def _ensure_approved(self, max_fee: str) -> None:
        """Ensure builder fee is approved."""
        status = self.approval_status()
        if not status.get("approved"):
            self.approve_builder_fee(max_fee)

    # ═══════════════════════════════════════════════════════════════════════════
    # CONTEXT MANAGER
    # ═══════════════════════════════════════════════════════════════════════════

    def __enter__(self) -> HyperliquidSDK:
        return self

    def __exit__(self, *args) -> None:
        self._session.close()

    def __repr__(self) -> str:
        if self.address:
            return f"<HyperliquidSDK {self.address[:10]}...>"
        return "<HyperliquidSDK (read-only)>"
