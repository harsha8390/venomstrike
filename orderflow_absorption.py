"""
Experimental Live Orderflow Footprint / Absorption Recorder & Detector (Upstox V3 WebSocket).

Connects to Upstox MarketDataFeedV3 in `full` mode, classifies each trade tick as
Buy-initiated (at Ask) vs Sell-initiated (at Bid) using the Lee-Ready quote rule,
aggregates 15-minute Orderflow Delta bars into `data/orderflow_15m.csv`, and sends
[EXPERIMENTAL ORDERFLOW] alerts (strictly marked DO NOT TRADE) when absorption appears.
"""

import asyncio
import csv
import datetime as dt
import gzip
import io
import json
import os
import ssl
import struct
import threading
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
CSV_PATH = os.path.join(os.path.dirname(__file__), "data", "orderflow_15m.csv")


def _decode_pb(buf: bytes) -> dict:
    i, n, out = 0, len(buf), {}
    while i < n:
        tag = shift = 0
        while i < n:
            b = buf[i]
            i += 1
            tag |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
        fn, wt = tag >> 3, tag & 7
        if wt == 0:
            v = s = 0
            while i < n:
                b = buf[i]
                i += 1
                v |= (b & 0x7F) << s
                if not (b & 0x80):
                    break
                s += 7
            out.setdefault(fn, []).append(v)
        elif wt == 1:
            out.setdefault(fn, []).append(struct.unpack("<d", buf[i : i + 8])[0])
            i += 8
        elif wt == 2:
            ln = s = 0
            while i < n:
                b = buf[i]
                i += 1
                ln |= (b & 0x7F) << s
                if not (b & 0x80):
                    break
                s += 7
            out.setdefault(fn, []).append(buf[i : i + ln])
            i += ln
        elif wt == 5:
            out.setdefault(fn, []).append(struct.unpack("<f", buf[i : i + 4])[0])
            i += 4
        else:
            break
    return out


def _extract_tick(feed_bytes: bytes) -> tuple[float, int, float, float] | None:
    """Return (ltp, vtt, best_bid, best_ask) from a Feed protobuf message."""
    fd = _decode_pb(feed_bytes)
    ff_list = fd.get(2)
    if not ff_list:
        return None
    ff = _decode_pb(ff_list[0])
    mf_list = ff.get(1)
    if not mf_list:
        return None
    mf = _decode_pb(mf_list[0])
    ltpc_list = mf.get(1)
    if not ltpc_list:
        return None
    ltpc = _decode_pb(ltpc_list[0])
    ltp = float(ltpc.get(1, [0.0])[0])
    vtt = int(mf.get(6, [0])[0])
    bid_p = ask_p = 0.0
    ml_list = mf.get(2)
    if ml_list:
        ml = _decode_pb(ml_list[0])
        quotes = ml.get(1, [])
        if quotes:
            q0 = _decode_pb(quotes[0])
            bid_p = float(q0.get(2, [0.0])[0])
            ask_p = float(q0.get(4, [0.0])[0])
    return (ltp, vtt, bid_p, ask_p)


def find_front_future(exchange_gz_url: str, name_match: str) -> dict | None:
    req = urllib.request.Request(exchange_gz_url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.loads(gzip.GzipFile(fileobj=io.BytesIO(r.read())).read())
    futs = [x for x in data if x.get("instrument_type") == "FUT" and x.get("name") == name_match]
    futs.sort(key=lambda x: int(x.get("expiry", 0)))
    return futs[0] if futs else None


def _append_bar_csv(row: dict) -> None:
    os.makedirs(os.path.dirname(CSV_PATH), exist_ok=True)
    exists = os.path.exists(CSV_PATH)
    cols = [
        "timestamp", "symbol", "open", "high", "low", "close",
        "total_vol", "buy_vol", "sell_vol", "delta", "signal",
    ]
    with open(CSV_PATH, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        if not exists:
            w.writeheader()
        w.writerow({c: row.get(c, "") for c in cols})


class OrderflowTracker:
    """Aggregates live ticks into 15m Bid/Ask Delta bars and detects experimental absorption."""

    def __init__(self, symbol: str, notify_fn):
        self.symbol = symbol
        self.notify_fn = notify_fn
        self.prev_vtt: int | None = None
        self.prev_ltp: float | None = None
        self.last_tick_dir: int = 1
        self.cur_bucket: dt.datetime | None = None
        self.cur: dict | None = None
        self.bars: list[dict] = []
        self.atr: float | None = None

    def on_tick(self, now_ist: dt.datetime, ltp: float, vtt: int, bid_p: float, ask_p: float) -> None:
        if ltp <= 0:
            return
        d_vol = 0
        if self.prev_vtt is not None and vtt > self.prev_vtt:
            d_vol = vtt - self.prev_vtt
        self.prev_vtt = vtt

        if bid_p > 0 and ask_p > 0:
            if ltp >= ask_p:
                side = 1
            elif ltp <= bid_p:
                side = -1
            else:
                if self.prev_ltp is not None and ltp != self.prev_ltp:
                    self.last_tick_dir = 1 if ltp > self.prev_ltp else -1
                side = self.last_tick_dir
        else:
            if self.prev_ltp is not None and ltp != self.prev_ltp:
                self.last_tick_dir = 1 if ltp > self.prev_ltp else -1
            side = self.last_tick_dir
        self.prev_ltp = ltp

        bucket = now_ist.replace(minute=(now_ist.minute // 15) * 15, second=0, microsecond=0, tzinfo=None)
        if self.cur_bucket is not None and bucket > self.cur_bucket and self.cur is not None:
            self._finalize_bar(self.cur_bucket, self.cur)
            self.cur = None

        self.cur_bucket = bucket
        if self.cur is None:
            self.cur = {"o": ltp, "h": ltp, "l": ltp, "c": ltp, "bv": 0, "sv": 0, "tv": 0}
        else:
            self.cur["h"] = max(self.cur["h"], ltp)
            self.cur["l"] = min(self.cur["l"], ltp)
            self.cur["c"] = ltp

        if d_vol > 0:
            self.cur["tv"] += d_vol
            if side == 1:
                self.cur["bv"] += d_vol
            else:
                self.cur["sv"] += d_vol

    def _finalize_bar(self, ts: dt.datetime, b: dict) -> None:
        o, h, l, c = b["o"], b["h"], b["l"], b["c"]
        bv, sv, tv = b["bv"], b["sv"], b["tv"]
        delta = bv - sv

        prev_c = self.bars[-1]["c"] if self.bars else None
        tr = (h - l) if prev_c is None else max(h - l, abs(h - prev_c), abs(l - prev_c))
        self.atr = tr if self.atr is None else (13.0 * self.atr + tr) / 14.0

        sig = ""
        if len(self.bars) >= 8 and self.atr and self.atr > 0:
            avg_v = sum(x["tv"] for x in self.bars[-8:]) / 8.0
            hi8 = max(x["h"] for x in self.bars[-8:])
            lo8 = min(x["l"] for x in self.bars[-8:])
            rng = max(h - l, 1e-9)
            if avg_v > 0 and tv >= 1.3 * avg_v:
                # Sellers Absorption: aggressive buyers (positive delta) pushed to 2H high, yet rejected
                if h >= hi8 - 0.1 * self.atr and delta > 0 and bv >= 1.25 * max(sv, 1) and (c < o or (h - c) / rng >= 0.60):
                    sig = "SELLERS_ABSORPTION_PE"
                    sl = h + 0.2 * self.atr
                    tp = c - 2.0 * (sl - c)
                    self._alert(ts, "PE", "SELLERS ABSORPTION", b, delta, tv / avg_v, sl, tp)
                # Buyers Absorption: aggressive sellers (negative delta) pushed to 2H low, yet reclaimed
                elif l <= lo8 + 0.1 * self.atr and delta < 0 and sv >= 1.25 * max(bv, 1) and (c > o or (c - l) / rng >= 0.60):
                    sig = "BUYERS_ABSORPTION_CE"
                    sl = l - 0.2 * self.atr
                    tp = c + 2.0 * (c - sl)
                    self._alert(ts, "CE", "BUYERS ABSORPTION", b, delta, tv / avg_v, sl, tp)

        self.bars.append({"ts": ts, "o": o, "h": h, "l": l, "c": c, "tv": tv, "bv": bv, "sv": sv, "delta": delta})
        _append_bar_csv({
            "timestamp": ts.isoformat(), "symbol": self.symbol,
            "open": o, "high": h, "low": l, "close": c,
            "total_vol": tv, "buy_vol": bv, "sell_vol": sv, "delta": delta, "signal": sig,
        })

    def _alert(self, ts: dt.datetime, opt: str, kind: str, b: dict, delta: int, vr: float, sl: float, tp: float) -> None:
        title = f"[EXPERIMENTAL ORDERFLOW][{kind}] {self.symbol} ({opt})"
        body = (
            f"⚠️ EXPERIMENTAL — DO NOT TRADE (Unvalidated live forward-test only)\n\n"
            f"🔥 {kind} detected on {self.symbol} ({ts.strftime('%H:%M IST')})\n"
            f"📊 Fut Close: {b['c']:.1f}  |  15m Vol: {vr:.2f}x\n"
            f"⚖️ Buy Vol: {b['bv']:,} | Sell Vol: {b['sv']:,} | Net Delta: {delta:+,}\n"
            f"🛑 Ref SL: {sl:.1f}  |  🎯 Ref 2R Target: {tp:.1f}"
        )
        print(f"{title}\n{body}")
        self.notify_fn(title, body)


async def _run_ws_loop(token: str, key_to_tracker: dict[str, OrderflowTracker], stop_time: dt.time) -> None:
    import websockets
    try:
        import certifi
        ssl_ctx = ssl.create_default_context(cafile=certifi.where())
    except Exception:
        ssl_ctx = ssl.create_default_context()

    keys = list(key_to_tracker.keys())
    while dt.datetime.now(IST).time() < stop_time:
        try:
            req = urllib.request.Request(
                "https://api.upstox.com/v3/feed/market-data-feed/authorize",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json",
                    "User-Agent": "Mozilla/5.0",
                },
            )
            with urllib.request.urlopen(req, timeout=15) as r:
                uri = json.loads(r.read().decode())["data"]["authorizedRedirectUri"]

            async with websockets.connect(uri, ssl=ssl_ctx, ping_interval=20, ping_timeout=20) as ws:
                sub = {"guid": "of1", "method": "sub", "data": {"mode": "full", "instrumentKeys": keys}}
                await ws.send(json.dumps(sub).encode())
                print(f"[ORDERFLOW] Subscribed to {len(keys)} futures: {[t.symbol for t in key_to_tracker.values()]}")
                while dt.datetime.now(IST).time() < stop_time:
                    try:
                        msg = await asyncio.wait_for(ws.recv(), timeout=15)
                    except asyncio.TimeoutError:
                        continue
                    if not isinstance(msg, bytes):
                        continue
                    top = _decode_pb(msg)
                    now_ist = dt.datetime.now(IST)
                    for entry in top.get(2, []):
                        ed = _decode_pb(entry)
                        k_bytes = ed.get(1)
                        f_bytes = ed.get(2)
                        if not k_bytes or not f_bytes:
                            continue
                        ikey = k_bytes[0].decode("utf-8", errors="ignore")
                        tracker = key_to_tracker.get(ikey)
                        if tracker is None:
                            continue
                        tick = _extract_tick(f_bytes[0])
                        if tick is not None:
                            tracker.on_tick(now_ist, *tick)
        except Exception as e:
            print(f"[WARN][ORDERFLOW] WS reconnect in 10s: {e}")
            await asyncio.sleep(10)


def start_background_recorder(token: str, notify_fn, stop_time: dt.time = dt.time(15, 16)) -> threading.Thread | None:
    """Start daemon thread recording NIFTY FUT & SENSEX FUT Bid/Ask Delta + Absorption."""
    try:
        import websockets  # noqa: F401
    except ImportError:
        print("[WARN][ORDERFLOW] websockets not installed; skipping orderflow recorder.")
        return None

    key_to_tracker: dict[str, OrderflowTracker] = {}
    for url, name in [
        ("https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz", "NIFTY"),
        ("https://assets.upstox.com/market-quote/instruments/exchange/BSE.json.gz", "SENSEX"),
    ]:
        try:
            con = find_front_future(url, name)
            if con:
                key_to_tracker[con["instrument_key"]] = OrderflowTracker(con["trading_symbol"], notify_fn)
        except Exception as e:
            print(f"[WARN][ORDERFLOW] Could not resolve {name} FUT: {e}")

    if not key_to_tracker:
        return None

    def _runner():
        asyncio.run(_run_ws_loop(token, key_to_tracker, stop_time))

    t = threading.Thread(target=_runner, name="orderflow-ws", daemon=True)
    t.start()
    return t
