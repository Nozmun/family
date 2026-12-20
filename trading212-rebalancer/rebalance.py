#!/usr/bin/env python3
"""Trading 212 target-weight rebalancer.

Reads target weights from config.json, compares them with the holdings in a
Trading 212 Invest account, and places market orders to move back towards the
targets. Dry run by default: orders are only sent with --execute.

Standard library only (Python 3.9+).
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
BASE_URLS = {
    "demo": "https://demo.trading212.com/api/v0",
    "live": "https://live.trading212.com/api/v0",
}

log = logging.getLogger("rebalance")


# ---------------------------------------------------------------- config ---

@dataclass
class Config:
    targets: dict[str, float]
    drift_threshold: float = 0.05
    max_order_value: float = 100.0
    min_order_value: float = 1.0
    max_orders_per_run: int = 10
    cash_buffer: float = 10.0
    quantity_decimals: int = 2
    allow_sells: bool = True


def load_config(path: Path) -> Config:
    raw = json.loads(path.read_text())
    targets = {str(k): float(v) for k, v in raw.get("targets", {}).items()}
    if not targets:
        raise SystemExit(f"{path}: 'targets' is empty")
    if any(w <= 0 for w in targets.values()):
        raise SystemExit(f"{path}: every target weight must be above 0")
    total = sum(targets.values())
    if abs(total - 1.0) > 0.001:
        raise SystemExit(f"{path}: target weights add up to {total:.4f}, not 1.0")
    cfg = Config(targets=targets)
    for field in ("drift_threshold", "max_order_value", "min_order_value",
                  "cash_buffer"):
        if field in raw:
            setattr(cfg, field, float(raw[field]))
    for field in ("max_orders_per_run", "quantity_decimals"):
        if field in raw:
            setattr(cfg, field, int(raw[field]))
    if "allow_sells" in raw:
        cfg.allow_sells = bool(raw["allow_sells"])
    if cfg.max_order_value <= 0:
        raise SystemExit(f"{path}: max_order_value must be above 0")
    return cfg


def load_env_file(path: Path) -> None:
    """Minimal .env reader: KEY=VALUE lines; real environment wins."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


# ---------------------------------------------------------------- client ---

class ApiError(Exception):
    def __init__(self, status: int, body: str):
        super().__init__(f"HTTP {status}: {body[:500]}")
        self.status = status


class Trading212:
    def __init__(self, env: str, api_key: str, api_secret: str):
        self.base = BASE_URLS[env]
        token = base64.b64encode(f"{api_key}:{api_secret}".encode()).decode()
        self.auth = f"Basic {token}"

    def _request(self, method: str, path: str, body: dict | None = None,
                 retry_on_429: bool = True):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={"Authorization": self.auth,
                     "Content-Type": "application/json",
                     "Accept": "application/json"})
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    text = resp.read().decode()
                    return json.loads(text) if text else None
            except urllib.error.HTTPError as e:
                text = e.read().decode(errors="replace")
                if e.code == 429 and retry_on_429 and attempt < 2:
                    wait = _seconds_until_reset(e.headers.get("x-ratelimit-reset"))
                    log.info("Rate limited on %s, waiting %.0fs", path, wait)
                    time.sleep(wait)
                    continue
                raise ApiError(e.code, text) from None
        raise ApiError(429, "rate limited")

    def account_summary(self) -> dict:
        return self._request("GET", "/equity/account/summary")

    def positions(self) -> list[dict]:
        return self._request("GET", "/equity/positions")

    def pending_orders(self) -> list[dict]:
        return self._request("GET", "/equity/orders")

    def instruments(self) -> list[dict]:
        return self._request("GET", "/equity/metadata/instruments")

    def market_order(self, ticker: str, quantity: float) -> dict:
        # Not idempotent: never retried, so a lost response can't double an order.
        return self._request("POST", "/equity/orders/market",
                             {"ticker": ticker, "quantity": quantity,
                              "extendedHours": False},
                             retry_on_429=False)


def _seconds_until_reset(reset: str | None) -> float:
    try:
        return min(max(float(reset) - time.time(), 1.0), 60.0)
    except (TypeError, ValueError):
        return 5.0


# -------------------------------------------------------------- planning ---

@dataclass
class Holding:
    ticker: str
    value: float          # in account currency
    unit_price: float     # per share, in account currency
    sellable_qty: float


@dataclass
class Order:
    ticker: str
    quantity: float       # positive buys, negative sells
    est_value: float      # signed, in account currency
    reason: str


def holdings_from_positions(positions: list[dict]) -> dict[str, Holding]:
    out = {}
    for p in positions:
        inst = p.get("instrument") or {}
        ticker = inst.get("ticker") or p.get("ticker")
        qty = float(p.get("quantity") or 0)
        value = float((p.get("walletImpact") or {}).get("currentValue") or 0)
        if not ticker or qty <= 0 or value <= 0:
            continue
        sellable = p.get("quantityAvailableForTrading")
        out[ticker] = Holding(
            ticker=ticker, value=value, unit_price=value / qty,
            sellable_qty=float(qty if sellable is None else sellable))
    return out


def _floor(x: float, decimals: int) -> float:
    f = 10 ** decimals
    return math.floor(x * f) / f


def plan_orders(cfg: Config, holdings: dict[str, Holding], free_cash: float,
                busy_tickers: set[str]) -> tuple[list[Order], list[str]]:
    """Work out the orders that move the target tickers back to their weights.

    Only tickers listed in the targets are traded; anything else in the account
    is left alone and not counted. Returns (orders, notes).
    """
    notes: list[str] = []
    investable_cash = max(free_cash - cfg.cash_buffer, 0.0)
    held_value = sum(h.value for t, h in holdings.items() if t in cfg.targets)
    total = held_value + investable_cash
    if total <= 0:
        return [], ["Nothing to rebalance: no target holdings and no free cash."]

    sells: list[Order] = []
    buys: list[Order] = []
    for ticker, weight in sorted(cfg.targets.items()):
        h = holdings.get(ticker)
        current = h.value if h else 0.0
        diff = weight * total - current
        drift = (current / total) - weight
        if abs(drift) < cfg.drift_threshold:
            continue
        if ticker in busy_tickers:
            notes.append(f"{ticker}: skipped, it already has a pending order")
            continue
        if h is None:
            notes.append(f"{ticker}: not held yet, so the API gives no price for it; "
                         f"buy a first slice by hand (target about {weight * total:.2f})")
            continue
        value = math.copysign(min(abs(diff), cfg.max_order_value), diff)
        if abs(value) < cfg.min_order_value:
            continue
        reason = f"weight {current / total:.1%} vs target {weight:.1%}"
        if value < 0:
            if not cfg.allow_sells:
                notes.append(f"{ticker}: overweight but sells are switched off")
                continue
            qty = min(_floor(-value / h.unit_price, cfg.quantity_decimals),
                      _floor(h.sellable_qty, cfg.quantity_decimals))
            if qty > 0:
                sells.append(Order(ticker, -qty, -qty * h.unit_price, reason))
        else:
            qty = _floor(value / h.unit_price, cfg.quantity_decimals)
            if qty > 0:
                buys.append(Order(ticker, qty, qty * h.unit_price, reason))

    # Buys only spend cash that is free now; sell proceeds are used next run.
    budget = investable_cash
    funded: list[Order] = []
    for o in sorted(buys, key=lambda o: -o.est_value):
        if o.est_value <= budget:
            funded.append(o)
            budget -= o.est_value
        else:
            notes.append(f"{o.ticker}: buy of {o.est_value:.2f} skipped, "
                         f"only {budget:.2f} free cash left")

    orders = sells + funded
    if len(orders) > cfg.max_orders_per_run:
        notes.append(f"Capped at {cfg.max_orders_per_run} orders this run")
        orders = orders[:cfg.max_orders_per_run]
    return orders, notes


# ------------------------------------------------------------------- run ---

def run(args: argparse.Namespace) -> int:
    load_env_file(HERE / ".env")
    env = os.environ.get("T212_ENV", "demo").lower()
    key = os.environ.get("T212_API_KEY")
    secret = os.environ.get("T212_API_SECRET")
    if env not in BASE_URLS:
        log.error("T212_ENV must be 'demo' or 'live', not %r", env)
        return 2
    if not key or not secret:
        log.error("Set T212_API_KEY and T212_API_SECRET (see .env.example)")
        return 2
    api = Trading212(env, key, secret)

    if args.find:
        needle = args.find.lower()
        for inst in api.instruments():
            hay = " ".join(str(inst.get(k, "")) for k in
                           ("ticker", "name", "shortName", "isin")).lower()
            if needle in hay:
                print(f"{inst.get('ticker'):<20} {inst.get('type', ''):<6} "
                      f"{inst.get('currencyCode', ''):<4} {inst.get('name', '')}")
        return 0

    cfg = load_config(Path(args.config))
    summary = api.account_summary()
    time.sleep(1.1)
    positions = api.positions()
    time.sleep(1.1)
    pending = api.pending_orders()

    currency = summary.get("currency", "")
    free_cash = float((summary.get("cash") or {}).get("availableToTrade") or 0)
    holdings = holdings_from_positions(positions)
    busy = {o.get("ticker") or (o.get("instrument") or {}).get("ticker")
            for o in pending or []}

    log.info("Account: %s (%s), free cash %.2f %s", env.upper(),
             summary.get("id"), free_cash, currency)
    for t in sorted(set(holdings) - set(cfg.targets)):
        log.info("Not in targets, left alone: %s (%.2f)", t, holdings[t].value)

    orders, notes = plan_orders(cfg, holdings, free_cash, busy)
    for n in notes:
        log.info("Note: %s", n)
    if not orders:
        log.info("No orders needed.")
        return 0

    log.info("Planned orders:")
    for o in orders:
        side = "BUY " if o.quantity > 0 else "SELL"
        log.info("  %s %-16s qty %-10s ~%8.2f %s  (%s)", side, o.ticker,
                 abs(o.quantity), abs(o.est_value), currency, o.reason)

    if not args.execute:
        log.info("Dry run: nothing sent. Add --execute to place these orders.")
        return 0

    if env == "live" and not args.yes:
        answer = input(f"Place {len(orders)} REAL-MONEY order(s)? Type 'yes': ")
        if answer.strip().lower() != "yes":
            log.info("Cancelled, nothing sent.")
            return 0

    failures = 0
    for o in orders:
        try:
            res = api.market_order(o.ticker, o.quantity)
            log.info("Sent %s %s: order %s status %s", o.ticker, o.quantity,
                     res.get("id"), res.get("status"))
        except ApiError as e:
            failures += 1
            log.error("Order %s %s failed: %s", o.ticker, o.quantity, e)
        time.sleep(1.5)
    return 1 if failures else 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", default=str(HERE / "config.json"))
    p.add_argument("--execute", action="store_true",
                   help="actually place the orders (default is a dry run)")
    p.add_argument("--yes", action="store_true",
                   help="skip the typed confirmation on live (for scheduled runs)")
    p.add_argument("--find", metavar="TEXT",
                   help="search instruments by ticker, name or ISIN and exit")
    args = p.parse_args()

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.StreamHandler(sys.stdout),
                  logging.FileHandler(HERE / "rebalance.log")])
    try:
        return run(args)
    except ApiError as e:
        hint = {401: " (check the API key and secret)",
                403: " (the key is missing a permission; see README)"}
        log.error("Trading 212 API error: %s%s", e, hint.get(e.status, ""))
        return 1


if __name__ == "__main__":
    sys.exit(main())
