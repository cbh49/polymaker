"""ExecutionGateway: the only component that sends actions to the CLOB.

Wraps the synchronous py-clob-client-v2 (EIP-712 signing, pUSD balance
adjustment, tick/fee caching) and offloads blocking network calls to a thread
pool. Supports limit `place()` and taker `market_order()` buys, cancels,
balances, and positions.
"""

from __future__ import annotations

import asyncio
import itertools
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from typing import Any, TypeVar

import httpx

from polymaker.config import Config
from polymaker.domain import MarketMeta, OpenOrder, OrderState, Quote, Side
from polymaker.execution.ratelimit import TokenBucket
from polymaker.journal import Journal
from polymaker.logging import get_logger

log = get_logger("execution.gateway")

_T = TypeVar("_T")


_CTF = "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045"
_POSITION_MANAGER = "0x006F54F7f9A22e0000CC2AB60031000000ae9fEF"  # Protocol V2 ERC-1155


def _tick_str(tick: float) -> str:
    return f"{tick:g}"


def _asset_kwargs(token_id: str, meta: MarketMeta) -> dict[str, str]:
    """V2 markets must be ordered by position_id so the client signs for ExchangeV3."""
    return {"position_id": token_id} if meta.is_v2 else {"token_id": token_id}


class ExecutionGateway:
    def __init__(
        self,
        cfg: Config,
        journal: Journal | None = None,
        *,
        paper: bool = False,
    ) -> None:
        self._cfg = cfg
        self._paper = paper
        self._journal = journal
        self._client: Any = None  # py_clob_client_v2.ClobClient
        self._creds: Any = None
        self._address: str = ""  # signer EOA
        self._funder: str = ""  # funds/positions live here (proxy/deposit wallet)
        self._data_host = cfg.wallet.data_api_host
        # rate budgets: fraction of documented POST/DELETE ceilings (per second)
        f = cfg.execution.rate_budget_fraction
        self._order_bucket = TokenBucket(rate_per_s=200.0 * f, burst=500.0 * f)
        self._cancel_bucket = TokenBucket(rate_per_s=200.0 * f, burst=500.0 * f)
        self._paper_ids = itertools.count(1)
        self._hb_id: str = ""  # heartbeat chain
        self._hb_failures: int = 0
        # dedicated, bounded pool for blocking order/HTTP calls so a burst of
        # requotes across many markets can't starve the default executor
        self._pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="clob-io")

    @property
    def paper(self) -> bool:
        return self._paper

    @property
    def order_pressure(self) -> float:
        """0 = plenty of order-post budget, 1 = about to queue (shed load)."""
        return self._order_bucket.pressure

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)

    async def _io(self, fn: Callable[..., _T], *args: Any) -> _T:
        """Run a blocking client call on the dedicated pool."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._pool, fn, *args)

    @property
    def creds(self) -> Any:
        return self._creds

    @property
    def address(self) -> str:
        """The signing EOA address."""
        return self._address

    @property
    def funder(self) -> str:
        """The address holding funds/positions (proxy/deposit wallet, or the EOA)."""
        return self._funder or self._address

    # ── lifecycle ───────────────────────────────────────────────────────
    async def connect(self) -> None:
        """Build the client and derive L2 API creds (network). No-op fields in paper."""
        sec = self._cfg.secrets
        if self._paper and not sec.has_wallet:
            # paper mode runs the full pipeline without a wallet (no orders posted)
            self._address = sec.browser_address or "0xPAPER"
            self._funder = sec.browser_address or self._address
            log.info("gateway_connected", address=self._address[:10], paper=True)
            return
        if not sec.has_wallet:
            raise RuntimeError(
                "no wallet configured (set POLY_PRIVATE_KEY + POLY_FUNDER, "
                "or PK + BROWSER_ADDRESS, in .env)"
            )

        def _build() -> tuple[Any, Any, str]:
            from py_clob_client_v2.client import ClobClient

            client = ClobClient(
                host=self._cfg.wallet.clob_host,
                chain_id=self._cfg.wallet.chain_id,
                key=sec.pk,
                # use_server_time=False: fetching /time before EVERY signed order
                # adds a full round-trip per op (latency killer through a proxy).
                # We check clock drift once below and rely on the local (NTP) clock.
                signature_type=self._cfg.wallet.signature_type,
                funder=sec.browser_address,
            )
            creds = client.create_or_derive_api_key()
            client.set_api_creds(creds)
            return client, creds, client.get_address()

        self._client, self._creds, self._address = await self._io(_build)
        await self._check_clock_drift()
        # funds/positions live on the funder (proxy/deposit wallet); fall back to EOA
        self._funder = sec.browser_address or self._address
        log.info("gateway_connected", signer=self._address[:10], funder=self._funder[:10],
                 paper=self._paper)

    async def _check_clock_drift(self) -> None:
        """Warn once if the local clock is skewed vs the exchange (affects L2 auth)."""
        try:
            async with httpx.AsyncClient(timeout=10.0) as c:
                r = await c.get(f"{self._cfg.wallet.clob_host}/time")
                server = float(r.text.strip().strip('"'))
            drift = abs(time.time() - server)
            if drift > 5.0:
                log.warning("clock_drift", drift_s=round(drift, 1),
                            note="sync system clock (NTP) — large skew can fail order auth")
            else:
                log.info("clock_ok", drift_s=round(drift, 1))
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("clock_check_failed", err=str(exc))

    # ── placement ───────────────────────────────────────────────────────
    async def place(self, quotes: list[Quote], meta: MarketMeta) -> list[OpenOrder]:
        if not quotes:
            return []
        await self._order_bucket.acquire(len(quotes))
        ts = time.time()
        self._journal_write("orders_out", [asdict(q) for q in quotes], ts)

        if self._paper:
            return [self._paper_order(q) for q in quotes]

        def _place() -> list[OpenOrder]:
            from py_clob_client_v2.clob_types import (
                OrderArgsV2,
                OrderType,
                PartialCreateOrderOptions,
                PostOrdersV2Args,
            )

            opts = PartialCreateOrderOptions(tick_size=_tick_str(meta.tick_size), neg_risk=meta.neg_risk)
            args = []
            for q in quotes:
                signed = self._client.create_order(
                    OrderArgsV2(**_asset_kwargs(q.token_id, meta), price=q.price, size=q.size,
                                side=q.side.value),
                    options=opts,
                )
                args.append(PostOrdersV2Args(order=signed, orderType=OrderType.GTC))
            resp = self._client.post_orders(args, post_only=self._cfg.execution.post_only)
            return self._parse_place_response(resp, quotes)

        try:
            return await self._io(_place)
        except Exception as exc:  # noqa: BLE001 - surface + continue; engine handles error rate
            log.error("place_failed", err=str(exc), n=len(quotes))
            return []

    def _paper_order(self, q: Quote) -> OpenOrder:
        oid = f"paper-{next(self._paper_ids)}"
        return OpenOrder(oid, q.token_id, q.side, q.price, q.size, OrderState.LIVE)

    def _parse_place_response(self, resp: Any, quotes: list[Quote]) -> list[OpenOrder]:
        """Map a batch post response to OpenOrders. Tolerant of shape variants;
        the user-WS order events + REST snapshot reconcile anything we miss."""
        items = resp if isinstance(resp, list) else resp.get("orders", resp.get("data", []))
        out: list[OpenOrder] = []
        for q, item in zip(quotes, items if isinstance(items, list) else [], strict=False):
            oid = _first(item, "orderID", "orderId", "order_id", "id", "hash")
            if not oid:
                log.warning("place_response_missing_id", item=str(item)[:120])
                continue
            out.append(OpenOrder(str(oid), q.token_id, q.side, q.price, q.size, OrderState.LIVE))
        return out

    # ── cancellation ────────────────────────────────────────────────────
    async def cancel(self, order_ids: list[str]) -> bool:
        """Cancel by id. Returns True on success — callers must NOT drop the
        orders from local state on failure (they may still be live)."""
        if not order_ids or self._paper:
            return True
        await self._cancel_bucket.acquire(1)

        def _cancel() -> None:
            self._client.cancel_orders(order_ids)

        try:
            await self._io(_cancel)
            return True
        except Exception as exc:  # noqa: BLE001
            log.error("cancel_failed", err=str(exc), n=len(order_ids))
            return False

    async def cancel_asset(self, asset_id: str) -> bool:
        """Cancel every order on one token (idempotent quarantine primitive)."""
        if self._paper:
            return True

        def _cancel() -> None:
            from py_clob_client_v2.clob_types import OrderMarketCancelParams

            self._client.cancel_market_orders(OrderMarketCancelParams(asset_id=asset_id))

        try:
            await self._io(_cancel)
            return True
        except Exception as exc:  # noqa: BLE001
            log.error("cancel_asset_failed", err=str(exc), token=asset_id[:12])
            return False

    async def cancel_all(self) -> None:
        if self._paper or self._client is None:
            return
        await self._io(self._client.cancel_all)
        log.info("cancel_all_sent")

    # ── resting (maker) buys ────────────────────────────────────────────
    async def place_limit_buy(
        self,
        token_id: str,
        price: float,
        size: float,
        meta: MarketMeta,
        *,
        post_only: bool = True,
        expiration: int | None = None,
    ) -> dict[str, Any]:
        """Post one GTC (or GTD when `expiration` unix seconds is set) limit BUY.

        Post-only orders are rejected, never filled as taker.
        Returns {order_id, status, error, raw}. `error` is set when the order was
        not accepted (including a post-only rejection for crossing the book).
        """
        if self._paper or self._client is None:
            return {
                "order_id": f"paper-{next(self._paper_ids)}",
                "status": "paper",
                "error": None,
                "raw": {"paper": True},
            }
        await self._order_bucket.acquire(1)

        def _do() -> dict[str, Any]:
            from py_clob_client_v2.clob_types import (
                OrderArgsV2,
                OrderType,
                PartialCreateOrderOptions,
            )

            opts = PartialCreateOrderOptions(
                tick_size=_tick_str(meta.tick_size), neg_risk=meta.neg_risk
            )
            order_type = OrderType.GTD if expiration is not None else OrderType.GTC
            order_kwargs: dict[str, Any] = {
                **_asset_kwargs(token_id, meta),
                "price": round(float(price), 4),
                "size": round(float(size), 2),
                "side": Side.BUY.value,
            }
            if expiration is not None:
                order_kwargs["expiration"] = int(expiration)
            try:
                signed = self._client.create_order(
                    OrderArgsV2(**order_kwargs),
                    options=opts,
                )
                resp = self._client.post_order(signed, order_type, post_only)
            except Exception as exc:  # noqa: BLE001 - surface as data, never crash the caller
                return {"order_id": None, "status": "failed", "error": str(exc), "raw": {}}
            return _parse_post_order(resp)

        return await self._io(_do)

    async def get_order(self, order_id: str) -> dict[str, Any] | None:
        """Normalized order state, or None if it could not be read.

        {status (lowercase), original_size, size_matched, price, raw}
        """
        if self._paper or self._client is None:
            return None

        def _get() -> dict[str, Any] | None:
            raw = self._client.get_order(order_id)
            if not isinstance(raw, dict) or not raw:
                return None
            return {
                "status": str(raw.get("status", "")).lower(),
                "original_size": _num(raw.get("original_size", raw.get("size"))),
                "size_matched": _num(raw.get("size_matched")),
                "price": _num(raw.get("price")),
                "raw": raw,
            }

        try:
            return await self._io(_get)
        except Exception as exc:  # noqa: BLE001
            log.warning("get_order_failed", err=str(exc), order=order_id[:12])
            return None

    async def cancel_order(self, order_id: str) -> tuple[bool, str | None]:
        """Cancel one order. Returns (cancelled, reason_if_not).

        The exchange reports per-order outcomes in `canceled` / `not_canceled`;
        a bare HTTP 200 is not proof the order is gone.
        """
        if self._paper or self._client is None:
            return True, None
        await self._cancel_bucket.acquire(1)

        def _cancel() -> tuple[bool, str | None]:
            resp = self._client.cancel_orders([order_id])
            if isinstance(resp, dict):
                canceled = resp.get("canceled") or []
                if order_id in canceled:
                    return True, None
                not_canceled = resp.get("not_canceled") or {}
                if isinstance(not_canceled, dict) and order_id in not_canceled:
                    return False, str(not_canceled[order_id])
                if canceled == [] and not not_canceled:
                    return False, "exchange returned no cancel confirmation"
            return True, None

        try:
            return await self._io(_cancel)
        except Exception as exc:  # noqa: BLE001
            log.error("cancel_order_failed", err=str(exc), order=order_id[:12])
            return False, str(exc)

    async def order_trades(
        self, order_id: str, token_id: str, *, after_ts: float | None = None
    ) -> list[dict[str, Any]]:
        """Raw trade rows on `token_id` that involve `order_id` (as maker or taker)."""
        if self._paper or self._client is None:
            return []

        def _get() -> list[dict[str, Any]]:
            from py_clob_client_v2.clob_types import TradeParams

            after = int(after_ts) - 60 if after_ts else None
            rows = self._client.get_trades(TradeParams(asset_id=token_id, after=after))
            out: list[dict[str, Any]] = []
            for row in rows or []:
                if not isinstance(row, dict):
                    continue
                if row.get("taker_order_id") == order_id or any(
                    isinstance(mo, dict) and mo.get("order_id") == order_id
                    for mo in row.get("maker_orders") or []
                ):
                    out.append(row)
            return out

        try:
            return await self._io(_get)
        except Exception as exc:  # noqa: BLE001
            log.warning("order_trades_failed", err=str(exc), order=order_id[:12])
            return []

    # ── market (taker) orders ───────────────────────────────────────────
    async def market_order(
        self, token_id: str, side: Side, amount: float, meta: MarketMeta,
        *, fak: bool = True,
    ) -> dict[str, Any]:
        """Place a marketable order. amount = USD for BUY, shares for SELL."""
        if self._paper or self._client is None:
            return {"paper": True}

        def _do() -> dict[str, Any]:
            from py_clob_client_v2.clob_types import (
                MarketOrderArgsV2,
                OrderType,
                PartialCreateOrderOptions,
            )

            ot = OrderType.FAK if fak else OrderType.FOK
            args = MarketOrderArgsV2(**_asset_kwargs(token_id, meta), amount=amount,
                                     side=side.value, order_type=ot)
            opts = PartialCreateOrderOptions(tick_size=_tick_str(meta.tick_size),
                                             neg_risk=meta.neg_risk)
            try:
                resp = self._client.create_and_post_market_order(args, opts, order_type=ot)
                return resp if isinstance(resp, dict) else {"resp": resp}
            except Exception as exc:  # noqa: BLE001 - surface as data, never crash the caller
                return {"status": "failed", "error": str(exc)}

        return await self._io(_do)

    async def get_book(self, token_id: str) -> dict[str, float]:
        """Live best bid/ask + touch depth for one token (public REST)."""
        try:
            async with httpx.AsyncClient(timeout=15.0) as c:
                r = await c.get(f"{self._cfg.wallet.clob_host}/book",
                                params={"token_id": token_id})
                r.raise_for_status()
                b = r.json()
                bids = [(float(x["price"]), float(x["size"])) for x in b.get("bids", [])]
                asks = [(float(x["price"]), float(x["size"])) for x in b.get("asks", [])]
                best_bid = max(bids)[0] if bids else 0.0
                best_ask = min(asks)[0] if asks else 1.0
                ask_depth = sum(s for p, s in asks if p <= best_ask + 1e-9)
                bid_depth = sum(s for p, s in bids if p >= best_bid - 1e-9)
                return {"best_bid": best_bid, "best_ask": best_ask,
                        "ask_depth": ask_depth, "bid_depth": bid_depth}
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            log.warning("get_book_failed", err=str(exc))
            return {}

    async def get_full_book(
        self, token_id: str
    ) -> tuple[list[tuple[float, float]], list[tuple[float, float]], str | None] | None:
        """Full L2 book (bids, asks, hash) via public REST — for periodic
        integrity refresh against the WS book."""
        try:
            async with httpx.AsyncClient(timeout=15.0) as c:
                r = await c.get(f"{self._cfg.wallet.clob_host}/book",
                                params={"token_id": token_id})
                r.raise_for_status()
                b = r.json()
                bids = [(float(x["price"]), float(x["size"])) for x in b.get("bids", [])]
                asks = [(float(x["price"]), float(x["size"])) for x in b.get("asks", [])]
                return bids, asks, b.get("hash")
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            log.warning("get_full_book_failed", err=str(exc))
            return None

    async def token_balance(self, token_id: str) -> float:
        """Exact on-chain conditional-token balance (shares) held by the funder.

        Returns None on total RPC failure so callers can distinguish "0 shares"
        from "couldn't read".
        """
        bal = await self._token_balance_opt(token_id)
        return bal if bal is not None else 0.0

    async def _token_balance_opt(self, token_id: str) -> float | None:
        def _read() -> float | None:
            from web3 import Web3
            from web3.middleware import ExtraDataToPOAMiddleware

            configured = self._cfg.secrets.polygon_rpc or self._cfg.wallet.polygon_rpc
            rpcs = [configured, "https://polygon-bor-rpc.publicnode.com",
                    "https://polygon.llamarpc.com", "https://rpc.ankr.com/polygon"]
            abi = [{"name": "balanceOf", "type": "function", "stateMutability": "view",
                    "inputs": [{"name": "a", "type": "address"}, {"name": "id", "type": "uint256"}],
                    "outputs": [{"name": "", "type": "uint256"}]}]
            for rpc in dict.fromkeys(rpcs):  # dedupe, keep order
                try:
                    w3 = Web3(Web3.HTTPProvider(rpc, request_kwargs={"timeout": 15}))
                    w3.middleware_onion.inject(ExtraDataToPOAMiddleware, layer=0)
                    holder = Web3.to_checksum_address(self.funder)
                    # an ID lives in exactly one of CTF (v1) / PositionManager (v2)
                    raw = sum(
                        w3.eth.contract(address=Web3.to_checksum_address(addr), abi=abi)
                        .functions.balanceOf(holder, int(token_id)).call()
                        for addr in (_CTF, _POSITION_MANAGER)
                    )
                    return float(raw) / 1e6
                except Exception:  # noqa: BLE001, PERF203 - try next RPC
                    continue
            return None

        try:
            return await self._io(_read)
        except Exception as exc:  # noqa: BLE001
            log.warning("token_balance_failed", err=str(exc))
            return None

    async def token_balances(self, token_ids: list[str]) -> dict[str, float] | None:
        """Batch on-chain balances for several tokens in one RPC session.

        Used by the position-divergence monitor. Returns None on RPC failure.
        """
        if not token_ids:
            return {}

        def _read() -> dict[str, float] | None:
            from web3 import Web3
            from web3.middleware import ExtraDataToPOAMiddleware

            configured = self._cfg.secrets.polygon_rpc or self._cfg.wallet.polygon_rpc
            rpcs = [configured, "https://polygon-bor-rpc.publicnode.com",
                    "https://polygon.llamarpc.com", "https://rpc.ankr.com/polygon"]
            abi = [{"name": "balanceOf", "type": "function", "stateMutability": "view",
                    "inputs": [{"name": "a", "type": "address"}, {"name": "id", "type": "uint256"}],
                    "outputs": [{"name": "", "type": "uint256"}]}]
            funder = None
            for rpc in dict.fromkeys(rpcs):
                try:
                    w3 = Web3(Web3.HTTPProvider(rpc, request_kwargs={"timeout": 20}))
                    w3.middleware_onion.inject(ExtraDataToPOAMiddleware, layer=0)
                    contracts = [
                        w3.eth.contract(address=Web3.to_checksum_address(addr), abi=abi)
                        for addr in (_CTF, _POSITION_MANAGER)
                    ]
                    funder = Web3.to_checksum_address(self.funder)
                    out: dict[str, float] = {}
                    for tid in token_ids:
                        raw = sum(c.functions.balanceOf(funder, int(tid)).call() for c in contracts)
                        out[tid] = float(raw) / 1e6
                    return out
                except Exception:  # noqa: BLE001, PERF203
                    continue
            return None

        try:
            return await self._io(_read)
        except Exception as exc:  # noqa: BLE001
            log.warning("token_balances_failed", err=str(exc))
            return None

    async def collateral_balance(self) -> float:
        """pUSD balance (float) on the funder."""
        ba = await self.balance_allowance()
        for k in ("balance", "collateral", "amount"):
            if isinstance(ba, dict) and k in ba:
                try:
                    v = float(ba[k])
                    return v / 1e6 if v > 1e6 else v
                except (ValueError, TypeError):
                    return 0.0
        return 0.0

    # ── heartbeat (dead-man switch) ─────────────────────────────────────
    async def heartbeat(self) -> bool:
        """Send one chained heartbeat. Returns True on success.

        The exchange expects each heartbeat to carry the previous heartbeat_id.
        Consecutive failures are tracked in `heartbeat_failures`: after enough
        misses the exchange auto-cancels ALL our orders, so the engine must
        stop quoting and resync once the heartbeat recovers.
        """
        if self._paper or self._client is None:
            return True

        def _beat() -> Any:
            return self._client.post_heartbeat(self._hb_id)

        try:
            resp = await self._io(_beat)
            new_id = _first(resp, "heartbeat_id", "heartbeatId", "id")
            self._hb_id = str(new_id) if new_id else ""
            if self._hb_failures:
                log.info("heartbeat_recovered", after_failures=self._hb_failures)
            self._hb_failures = 0
            return True
        except Exception as exc:  # noqa: BLE001
            self._hb_failures += 1
            self._hb_id = ""  # broken chain — restart it
            log.warning("heartbeat_failed", err=str(exc), consecutive=self._hb_failures)
            return False

    @property
    def heartbeat_failures(self) -> int:
        return self._hb_failures

    # ── reads ───────────────────────────────────────────────────────────
    async def open_orders(self) -> list[OpenOrder]:
        if self._paper or self._client is None:
            return []

        def _get() -> list[OpenOrder]:
            raw = self._client.get_open_orders()
            rows = raw if isinstance(raw, list) else raw.get("data", raw.get("orders", []))
            out = []
            for r in rows:
                try:
                    side = Side(str(r["side"]).upper())
                    remaining = float(r.get("original_size", r.get("size", 0))) - float(
                        r.get("size_matched", 0)
                    )
                    out.append(
                        OpenOrder(
                            str(_first(r, "id", "orderID", "order_id")),
                            str(r["asset_id"]),
                            side,
                            float(r["price"]),
                            remaining,
                            OrderState.LIVE,
                        )
                    )
                except (KeyError, ValueError, TypeError):
                    continue
            return out

        try:
            return await self._io(_get)
        except Exception as exc:  # noqa: BLE001
            log.warning("open_orders_failed", err=str(exc))
            return []

    async def positions(self) -> dict[str, tuple[float, float]]:
        """{token_id: (size, avg_price)} from the data API (reconcile use).

        Queries the FUNDER (where positions live), not the signer EOA.
        """
        user = self.funder
        if not user or not user.startswith("0x") or user == "0xPAPER":
            return {}
        try:
            async with httpx.AsyncClient(timeout=15.0) as c:
                r = await c.get(f"{self._data_host}/positions", params={"user": user})
                r.raise_for_status()
                return {
                    str(p["asset"]): (float(p["size"]), float(p.get("avgPrice", 0)))
                    for p in r.json()
                    if float(p.get("size", 0)) > 0
                }
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            log.warning("positions_failed", err=str(exc))
            return {}

    async def balance_allowance(self) -> dict[str, Any]:
        """Collateral balance/allowance snapshot (for `doctor`)."""
        if self._client is None:
            return {}

        def _get() -> dict[str, Any]:
            from py_clob_client_v2.clob_types import AssetType, BalanceAllowanceParams

            result: dict[str, Any] = self._client.get_balance_allowance(
                BalanceAllowanceParams(asset_type=AssetType.COLLATERAL)
            )
            return result

        try:
            return await self._io(_get)
        except Exception as exc:  # noqa: BLE001
            log.warning("balance_allowance_failed", err=str(exc))
            return {}

    def _journal_write(self, kind: str, payload: Any, ts: float) -> None:
        if self._journal is not None:
            self._journal.write(kind, payload, ts)


def _num(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _parse_post_order(resp: Any) -> dict[str, Any]:
    """Normalize a `post_order` response into {order_id, status, error, raw}."""
    if not isinstance(resp, dict):
        return {"order_id": None, "status": "failed", "error": f"bad response: {resp!r}", "raw": {}}
    order_id = _first(resp, "orderID", "orderId", "order_id", "id")
    status = str(resp.get("status", "")).lower()
    error = resp.get("errorMsg") or resp.get("error")
    if resp.get("success") is False and not error:
        error = "order rejected"
    if not error and not order_id:
        error = "no order id in response"
    return {
        "order_id": str(order_id) if order_id else None,
        "status": status or ("failed" if error else "live"),
        "error": str(error) if error else None,
        "raw": resp,
    }


def _first(d: Any, *keys: str) -> Any:
    if not isinstance(d, dict):
        return None
    for k in keys:
        if k in d and d[k]:
            return d[k]
    return None
