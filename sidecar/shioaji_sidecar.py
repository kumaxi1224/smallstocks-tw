#!/usr/bin/env python3
"""Shioaji quote sidecar for Maxi stocks (prototype).

Serves the latest SinoPac Shioaji quotes to the Tauri app over a
token-protected loopback HTTP endpoint, in the same JSON shape as the
app's internal Quote struct (camelCase). Read-only by design:

- logs in with an API key / secret key only
- never downloads or activates a CA certificate
- never calls any order API, so it cannot place trades

Requires shioaji==1.8.0b1 (pip install "shioaji==1.8.0b1"). Two channels
share the one login and the one /quotes endpoint:

- Taiwan codes stream (Tick + BidAsk) exactly as before. Contract
  resolution prefers the contracts v2 API (api.contracts.get), which
  replaced the legacy api.Contracts tree in 1.7+; the legacy tree is
  kept as a fallback lookup.
- US stock tickers (plain tickers: NVDA, AAPL, BRK.B, ...) are resolved
  via api.contracts.get(code, region="US") and served from
  api.snapshots polling (~every 20s): price is the snapshot close (the
  last trade price), previous is the contract info reference, and
  sourceAt is the snapshot's own timestamp. A best-effort tick
  subscription is also placed; live US ticks are unverified, so the
  snapshot channel is the guarantee.

Modes:
  --mock        synthetic quotes, no Shioaji login (for chain testing)
  (default)     real Shioaji login; needs env SHIOAJI_API_KEY and
                SHIOAJI_SECRET_KEY; add --simulation for the test env

Usage:
  python3 shioaji_sidecar.py --mock --port 18765
  SHIOAJI_API_KEY=... SHIOAJI_SECRET_KEY=... python3 shioaji_sidecar.py

The auth token is generated on first run into sidecar-token.txt next to
this script (same pattern as the app's MCP bridge token). The app reads
that file and sends the token as X-Sidecar-Token. Binds 127.0.0.1 only.
"""

import argparse
import json
import os
import secrets
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
TOKEN_FILE = os.path.join(HERE, "sidecar-token.txt")
TZ_OFFSET_MS = 8 * 3600 * 1000  # Asia/Taipei, matches the app's +0800 handling
TAIPEI = timezone(timedelta(hours=8))
US_POLL_SECONDS = 20  # snapshot cadence for the US channel


def now_ms() -> int:
    return int(time.time() * 1000)


def is_us_stock_code(code: str) -> bool:
    """Mirror of core.rs is_us_stock_symbol: a plain ticker — no ^ index
    prefix, no =F/=X suffix, no digit (Taiwan codes all carry one), and
    not the TAIFEX family code TXF. Class-share dots ride along (BRK.B)."""
    if not code or code.startswith("^") or "=" in code:
        return False
    if any(ch.isdigit() for ch in code):
        return False
    return code != "TXF"


def snapshot_ts_ms(snap):
    """The snapshot's own timestamp as epoch milliseconds, or None.

    shioaji's Snapshot.ts is an integer Unix timestamp in nanoseconds;
    be liberal about the unit so a unit change cannot silently turn
    into a wrong source time. A missing/unusable ts yields None and the
    caller drops the snapshot — source time is never faked."""
    ts = getattr(snap, "ts", None)
    if isinstance(ts, (int, float)) and ts > 0:
        if ts >= 10**17:  # nanoseconds
            return int(ts // 10**6)
        if ts >= 10**14:  # microseconds
            return int(ts // 10**3)
        if ts >= 10**11:  # milliseconds
            return int(ts)
        return int(ts * 1000)  # seconds
    dt = getattr(snap, "datetime", None)
    if isinstance(dt, datetime):
        return int(dt.timestamp() * 1000)
    return None


def us_tick_ts_ms(tick):
    """A UsTick's own timestamp as epoch milliseconds, or None.

    UsTick carries datetime_us (epoch microseconds) alongside an ISO
    string datetime; prefer the integer. A tick whose time cannot be
    established yields None and the caller drops it — source time is
    never faked with our clock."""
    us = getattr(tick, "datetime_us", None)
    if isinstance(us, (int, float)) and us > 0:
        return int(us // 1000)
    dt = getattr(tick, "datetime", None)
    if isinstance(dt, datetime):
        return int(dt.timestamp() * 1000)
    if isinstance(dt, str):
        try:
            parsed = datetime.fromisoformat(dt.replace("Z", "+00:00"))
        except ValueError:
            return None
        return int(parsed.timestamp() * 1000)
    return None


def taipei_date_str(ms: int) -> str:
    """YYYYMMDD of an epoch-ms instant in Asia/Taipei — the app's own
    calendar, matching how the Yahoo adapter dates US quotes."""
    return datetime.fromtimestamp(ms / 1000, tz=TAIPEI).strftime("%Y%m%d")


def load_or_create_token() -> str:
    # When the app's config dir is known, the token lives there so the app
    # finds it at <data_dir>/sidecar-token.txt; otherwise next to this script.
    config_dir = os.environ.get("SMALLSTOCKS_CONFIG_DIR")
    token_file = (os.path.join(config_dir, "sidecar-token.txt")
                  if config_dir else TOKEN_FILE)
    if os.path.exists(token_file):
        with open(token_file, "r", encoding="utf-8") as f:
            tok = f.read().strip()
        if tok:
            return tok
    tok = secrets.token_hex(16)
    os.makedirs(os.path.dirname(token_file), exist_ok=True)
    with open(token_file, "w", encoding="utf-8") as f:
        f.write(tok)
    try:
        os.chmod(token_file, 0o600)
    except OSError:
        pass
    return tok


class QuoteCache:
    """Latest tick + bid/ask per code, thread-safe."""

    def __init__(self):
        self._lock = threading.Lock()
        self._q = {}

    def _blank(self, code):
        return {
            "symbol": code, "name": "", "price": None, "bid": None,
            "ask": None, "previous": None, "tradeAt": None,
            "dayHigh": None, "dayLow": None, "sourceAt": None,
            "_pctChg": None,
            # US snapshot channel only; Taiwan streaming leaves these None.
            "open": None, "volume": None, "_date": None,
        }

    def on_tick(self, tick):
        code = tick.code
        ts = int(tick.datetime.timestamp() * 1000)
        with self._lock:
            q = self._q.setdefault(code, self._blank(code))
            price = float(tick.close)
            q["price"] = price
            q["tradeAt"] = ts
            q["sourceAt"] = ts
            q["_pctChg"] = float(tick.pct_chg)
            q["dayHigh"] = price if q["dayHigh"] is None else max(q["dayHigh"], price)
            q["dayLow"] = price if q["dayLow"] is None else min(q["dayLow"], price)
            pct = q["_pctChg"]
            if pct is not None and pct > -100:
                q["previous"] = round(price / (1 + pct / 100.0), 4)

    def on_bidask(self, bidask):
        code = bidask.code
        ts = int(bidask.datetime.timestamp() * 1000)
        with self._lock:
            q = self._q.setdefault(code, self._blank(code))
            bids = [float(x) for x in (bidask.bid_price or []) if x and float(x) > 0]
            asks = [float(x) for x in (bidask.ask_price or []) if x and float(x) > 0]
            q["bid"] = bids[0] if bids else None
            q["ask"] = asks[0] if asks else None
            if q["sourceAt"] is None or ts > q["sourceAt"]:
                q["sourceAt"] = ts

    def set_name(self, code, name):
        with self._lock:
            q = self._q.setdefault(code, self._blank(code))
            q["name"] = name

    def on_us_snapshot(self, code, name, previous, snap):
        """One US snapshot. close is the last trade price; buy/sell are
        the snapshot's order book and land in bid/ask, never in price.
        sourceAt/tradeAt are the snapshot's own timestamp; a snapshot
        without one is dropped rather than dated by our clock."""
        ts = snapshot_ts_ms(snap)
        if ts is None:
            return
        close = getattr(snap, "close", None)
        price = float(close) if close else None
        if previous is None:
            # Fallback when the contract info reference is unavailable:
            # previous close = close - change_price, from the same snapshot.
            change = getattr(snap, "change_price", None)
            if price is not None and change is not None:
                previous = price - float(change)
        with self._lock:
            q = self._q.setdefault(code, self._blank(code))
            if q["sourceAt"] is not None and ts < q["sourceAt"]:
                return  # out of order: never rewind a quote
            if name:
                q["name"] = name
            q["price"] = price
            q["previous"] = previous
            q["tradeAt"] = ts
            q["sourceAt"] = ts
            q["open"] = float(snap.open) if getattr(snap, "open", None) else None
            q["dayHigh"] = float(snap.high) if getattr(snap, "high", None) else None
            q["dayLow"] = float(snap.low) if getattr(snap, "low", None) else None
            total_volume = getattr(snap, "total_volume", None)
            q["volume"] = int(total_volume) if total_volume is not None else None
            buy = getattr(snap, "buy_price", None)
            sell = getattr(snap, "sell_price", None)
            q["bid"] = float(buy) if buy else None
            q["ask"] = float(sell) if sell else None
            # The app dates every quote in its own (Taipei) calendar.
            q["_date"] = taipei_date_str(ts)

    def on_us_tick(self, tick):
        """One US streaming tick (shioaji 1.8 UsTick). Only the trade
        price and the tick's own timestamp are taken; the 20-second
        snapshot poll keeps owning open/high/low/volume/previous, so a
        tick can only freshen an entry a snapshot already created. An
        out-of-order tick never rewinds the quote."""
        code = getattr(tick, "code", None)
        if not code:
            return
        ts = us_tick_ts_ms(tick)
        if ts is None:
            return
        price = getattr(tick, "price", None) or getattr(tick, "close", None)
        if not price:
            return
        price = float(price)
        with self._lock:
            q = self._q.get(code)
            if q is None:
                return
            if q["sourceAt"] is not None and ts < q["sourceAt"]:
                return
            q["price"] = price
            q["tradeAt"] = ts
            q["sourceAt"] = ts
            q["_date"] = taipei_date_str(ts)

    def snapshot(self, codes):
        out = []
        with self._lock:
            for code in codes:
                q = self._q.get(code)
                if q is None or q["sourceAt"] is None:
                    continue
                price, prev = q["price"], q["previous"]
                bid, ask = q["bid"], q["ask"]
                mid = None
                if bid is not None and ask is not None and bid <= ask:
                    mid = (bid + ask) / 2.0
                out.append({
                    "symbol": q["symbol"],
                    "name": q["name"],
                    "price": price,
                    "bid": bid,
                    "ask": ask,
                    "previous": prev,
                    "changePercent": (
                        (price / prev - 1) * 100 if price is not None and prev else None
                    ),
                    "mid": mid,
                    "midChangePercent": (
                        (mid / prev - 1) * 100 if mid is not None and prev else None
                    ),
                    "tradeAt": q["tradeAt"],
                    "dayHigh": q["dayHigh"],
                    "dayLow": q["dayLow"],
                    # Extra snapshot fields (the app's Quote has no open /
                    # volume; its parser ignores them). None on the Taiwan
                    # streaming channel.
                    "open": q["open"],
                    "volume": q["volume"],
                    "sourceAt": q["sourceAt"],
                    "receivedAt": now_ms(),
                    # US entries carry the Taipei date of their own source
                    # time; Taiwan entries keep the local calendar date.
                    "date": q["_date"] or datetime.now().strftime("%Y%m%d"),
                    "source": "Shioaji",
                })
        return out


class ShioajiFeed:
    """Real feed: login + streaming subscriptions, read-only."""

    def __init__(self, cache: QuoteCache, simulation: bool):
        import shioaji as sj  # imported lazily so --mock needs no install

        self._sj = sj
        self.cache = cache
        self.api = sj.Shioaji(simulation=simulation)
        api_key = os.environ.get("SHIOAJI_API_KEY", "")
        secret_key = os.environ.get("SHIOAJI_SECRET_KEY", "")
        if not api_key or not secret_key:
            raise SystemExit(
                "SHIOAJI_API_KEY / SHIOAJI_SECRET_KEY are not set. "
                "Create a key at the SinoPac API management page and export both."
            )
        self.api.login(api_key=api_key, secret_key=secret_key)
        self._subscribed = set()
        self._lock = threading.Lock()
        # US channel: code -> (contract, name, reference, reference date).
        self._us = {}
        self._us_dead = set()
        self._us_lock = threading.Lock()
        self._us_thread = None

        @self.api.on_tick_stk_v1()
        def _tick(exchange, tick):
            # A malformed or foreign-shaped event (the US tick event's
            # exact shape is unverified) must never kill the feed thread;
            # well-formed Taiwan ticks flow through exactly as before.
            try:
                self.cache.on_tick(tick)
            except Exception:
                pass

        @self.api.on_bidask_stk_v1()
        def _bidask(exchange, bidask):
            try:
                self.cache.on_bidask(bidask)
            except Exception:
                pass

        # US ticks arrive as UsTick objects on their own topic. With no
        # consumer registered, the 1.8 core prints every tick's repr to
        # the console (observed live 2026-11-25: an NVDA after-hours
        # flood). Registered here, they quietly freshen the snapshot-fed
        # cache instead. The handler takes *args because the exact
        # callback arity for the US topic is not documented; the tick is
        # always the last argument.
        try:
            @self.api.on_us_tick()
            def _us_tick(*args):
                try:
                    self.cache.on_us_tick(args[-1])
                except Exception:
                    pass
        except Exception:
            pass

    def _tw_contract(self, code):
        """Resolve a Taiwan code, contracts v2 first (the legacy
        api.Contracts tree is deprecated in 1.8), legacy tree as fallback."""
        try:
            contract = self.api.contracts.get(code)
            if contract is not None:
                return contract
        except Exception:
            pass
        try:
            for market in (self.api.Contracts.Stocks.TSE,
                           self.api.Contracts.Stocks.OTC):
                try:
                    contract = market[code]
                except Exception:
                    contract = None
                if contract is not None:
                    return contract
        except Exception:
            pass
        return None

    def _contract_name(self, contract, code):
        """Display name: contracts v2 keeps it on the info object; the
        legacy contract carried it directly. Try both, keep what exists."""
        try:
            info = self.api.contracts.info(contract)
            name = getattr(info, "name", "") or ""
            if name:
                return name
        except Exception:
            pass
        return getattr(contract, "name", "") or ""

    def ensure(self, codes):
        from shioaji.constant import QuoteType, QuoteVersion

        tw_codes = [c for c in codes if not is_us_stock_code(c)]
        us_codes = [c for c in codes if is_us_stock_code(c)]
        with self._lock:
            todo = [c for c in tw_codes if c not in self._subscribed]
            for code in todo:
                contract = self._tw_contract(code)
                if contract is None:
                    continue
                self.cache.set_name(code, self._contract_name(contract, code))
                # A code whose subscription fails must not break the whole
                # batch: skip it (it is retried on the next request).
                try:
                    self.api.quote.subscribe(
                        contract, quote_type=QuoteType.Tick,
                        version=QuoteVersion.v1)
                    self.api.quote.subscribe(
                        contract, quote_type=QuoteType.BidAsk,
                        version=QuoteVersion.v1)
                except Exception:
                    continue
                self._subscribed.add(code)
        if us_codes:
            self._ensure_us(us_codes)

    # -- US channel ------------------------------------------------------

    def _us_info(self, contract):
        """(name, reference) from the contract info object; either may be
        missing, in which case the snapshot's own change_price covers the
        previous close (see QuoteCache.on_us_snapshot)."""
        try:
            info = self.api.contracts.info(contract)
        except Exception:
            return "", None
        reference = getattr(info, "reference", None)
        return (getattr(info, "name", "") or "",
                float(reference) if reference else None)

    def _ensure_us(self, codes):
        new_items = []
        with self._us_lock:
            for code in codes:
                if code in self._us or code in self._us_dead:
                    continue
                try:
                    contract = self.api.contracts.get(code, region="US")
                except Exception:
                    contract = None
                if contract is None:
                    # Not a US-listed code (or not resolvable): remember
                    # and let the app's Yahoo fill carry it.
                    self._us_dead.add(code)
                    continue
                name, reference = self._us_info(contract)
                entry = (contract, name, reference,
                         datetime.now(tz=TAIPEI).strftime("%Y%m%d"))
                self._us[code] = entry
                new_items.append((code, entry))
                self._subscribe_us_tick(contract)
            need_thread = bool(self._us) and self._us_thread is None
        # Fetch the new codes' first snapshots synchronously so the very
        # first /quotes answer already carries them.
        if new_items:
            self._poll_us(new_items)
        if need_thread:
            self._us_thread = threading.Thread(
                target=self._us_poll_loop, daemon=True)
            self._us_thread.start()

    def _subscribe_us_tick(self, contract):
        """Best effort: the snapshot poll below is the guarantee and any
        failure here is silent. Ticks arrive through the on_us_tick
        callback registered in __init__ (verified live 2026-11-25) and
        freshen the same cache entries via QuoteCache.on_us_tick."""
        try:
            self.api.subscribe(contract,
                               quote_type=self._sj.QuoteType.Tick)
            return
        except Exception:
            pass
        try:
            from shioaji.constant import QuoteType, QuoteVersion

            self.api.quote.subscribe(contract, quote_type=QuoteType.Tick,
                                     version=QuoteVersion.v1)
        except Exception:
            pass

    def _poll_us(self, items):
        contracts = [entry[0] for _, entry in items]
        try:
            snaps = self.api.snapshots(contracts)
        except Exception:
            return
        by_code = {getattr(s, "code", ""): s for s in (snaps or [])}
        for code, entry in items:
            snap = by_code.get(code)
            if snap is not None:
                self.cache.on_us_snapshot(code, entry[1], entry[2], snap)

    def _us_poll_loop(self):
        while True:
            time.sleep(US_POLL_SECONDS)
            today = datetime.now(tz=TAIPEI).strftime("%Y%m%d")
            with self._us_lock:
                items = list(self._us.items())
                # The info reference is the previous close of the current
                # session: refresh it once per Taipei day so a long-lived
                # sidecar never serves a stale previous close.
                stale = [(code, entry) for code, entry in items
                         if entry[3] != today]
                for code, entry in stale:
                    name, reference = self._us_info(entry[0])
                    self._us[code] = (entry[0], name or entry[1],
                                      reference if reference is not None
                                      else entry[2], today)
                items = list(self._us.items())
            if items:
                self._poll_us(items)


MOCK_BASE = {"2330": 2340.0, "2317": 182.5, "0050": 100.95}


MOCK_US_BASE = {"NVDA": 175.5, "AAPL": 227.3, "QQQ": 520.0, "SPY": 590.0}


class MockFeed:
    """Deterministic synthetic ticks so the chain can be tested offline."""

    def __init__(self, cache: QuoteCache):
        self.cache = cache
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        # US codes the app has asked for, filled by ensure(): the mock
        # answers them with synthetic snapshots, like the real US channel.
        self._us = {}

    def start(self):
        self._thread.start()

    def ensure(self, codes):
        for code in codes:
            if is_us_stock_code(code) and code not in self._us:
                self._us[code] = MOCK_US_BASE.get(code, 100.0)

    def _run(self):
        class T:
            pass

        step = 0
        while not self._stop.is_set():
            step += 1
            for code, base in self._us.items():
                price = base + ((step * 3) % 7) - 3
                snap = T()
                snap.ts = now_ms() * 10**6  # nanoseconds, like Snapshot.ts
                snap.close = price
                snap.open = base
                snap.high = price + 1.5
                snap.low = price - 1.5
                snap.total_volume = 1000 * step
                snap.buy_price = price - 0.02
                snap.sell_price = price + 0.02
                snap.change_price = price - base * 0.99
                self.cache.on_us_snapshot(code, f"Mock {code}",
                                          base * 0.99, snap)
                # A synthetic UsTick half a second after the snapshot:
                # the served price must follow the tick, not the snapshot.
                ut = T()
                ut.code = code
                ut.price = price + 0.25
                ut.close = price
                ut.datetime_us = snap.ts // 1000 + 500_000
                ut.datetime = None
                self.cache.on_us_tick(ut)
            for code, base in MOCK_BASE.items():
                price = base + ((step * 7) % 11) - 5
                t = T()
                t.code = code
                t.datetime = datetime.now()
                t.close = price
                t.pct_chg = (price / (base * 0.99) - 1) * 100
                self.cache.on_tick(t)
                b = T()
                b.code = code
                b.datetime = datetime.now()
                b.bid_price = [price - 0.5]
                b.ask_price = [price + 0.5]
                self.cache.on_bidask(b)
                self.cache.set_name(code, {"2330": "台積電", "2317": "鴻海",
                                           "0050": "元大台灣50"}.get(code, ""))
            self._stop.wait(2.0)


def make_handler(cache, feed, token):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # keep stdout clean
            pass

        def _json(self, obj, status=200):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.headers.get("X-Sidecar-Token") != token:
                self._json({"error": "unauthorized"}, 401)
                return
            parsed = urlparse(self.path)
            if parsed.path == "/health":
                self._json({"ok": True, "source": "Shioaji sidecar",
                            "at": now_ms()})
                return
            if parsed.path == "/quotes":
                codes = [c for c in parse_qs(parsed.query).get(
                    "codes", [""])[0].split(",") if c]
                if feed is not None and hasattr(feed, "ensure"):
                    feed.ensure(codes)
                self._json({"quotes": cache.snapshot(codes)})
                return
            self._json({"error": "not found"}, 404)

    return Handler


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=18765)
    ap.add_argument("--mock", action="store_true")
    ap.add_argument("--simulation", action="store_true",
                    help="use the Shioaji simulation environment")
    args = ap.parse_args()

    token = load_or_create_token()
    cache = QuoteCache()
    feed = None
    if args.mock:
        feed = MockFeed(cache)
        feed.start()
        mode = "mock"
    else:
        feed = ShioajiFeed(cache, simulation=args.simulation)
        mode = "simulation" if args.simulation else "production"
    server = ThreadingHTTPServer(
        ("127.0.0.1", args.port), make_handler(cache, feed, token))
    print(f"shioaji sidecar listening on 127.0.0.1:{args.port} ({mode})",
          flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
