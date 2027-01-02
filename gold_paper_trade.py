#!/usr/bin/env python3
"""Hourly MCX Gold 1H Donchian(10 & 20) + EMA(50) + 2.5x ATR(1H) Paper Trader.

- Auto-resolves front-month GOLDM Futures & nearest GOLDM ATM Option from Upstox MCX master.
- Replays last 25 days of 5m -> 1H bars deterministically for both Donchian(10) and Donchian(20).
- Sends Telegram + ntfy alerts whenever the latest closed 1H bar triggers an ENTRY or EXIT.
"""
import argparse
import csv
import datetime as dt
import gzip
import html
import json
import os
import re
import sys
import time as time_mod
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
_SILVER_INTRADAY_DIR: int | None = None
HERE = os.path.dirname(os.path.abspath(__file__))
MCX_LEDGER = os.path.join(os.path.dirname(HERE), "paper_trades", "mcx_trades.csv")


def log_mcx_trade(row: dict) -> None:
    os.makedirs(os.path.dirname(MCX_LEDGER), exist_ok=True)
    exists = os.path.exists(MCX_LEDGER)
    cols = [
        "timestamp", "asset", "strategy", "tf", "action", "side",
        "fut_symbol", "opt_symbol", "fut_price", "sl", "hsl", "tp",
        "pnl_pts", "fut_pnl_rs", "opt_ltp", "opt_bid", "opt_ask", "reason",
    ]
    with open(MCX_LEDGER, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        if not exists:
            w.writeheader()
        w.writerow({c: row.get(c, "") for c in cols})


def load_token() -> str:
    env = os.path.join(os.path.dirname(HERE), "trading-sandbox", ".env")
    for p in (os.path.join(HERE, ".env"), env):
        if os.path.exists(p):
            for line in open(p):
                if "=" in line and not line.startswith("#"):
                    k, v = line.strip().split("=", 1)
                    os.environ.setdefault(k, v)
    tok = os.environ.get("UPSTOX_TOKEN") or os.environ.get("UPSTOX_API_KEY")
    if not tok:
        sys.exit("Missing UPSTOX_TOKEN")
    return tok.strip().strip('"').strip("'")


def api_get(url: str, token: str) -> dict:
    req = urllib.request.Request(
        url, headers={"Authorization": f"Bearer {token}", "User-Agent": "Mozilla/5.0", "Accept": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def _to_telegram_html(title: str, body: str) -> str:
    """Render safe Telegram HTML (bold labels + tinted <code> highlights; no RGB colors in Telegram API)."""
    out_lines = [f"<b>{html.escape(title)}</b>"]
    for raw in body.splitlines():
        line = html.escape(raw)
        if line.startswith(("🎯 Opt Target:", "🛑 Opt SL:", "💵 Opt Ask:")):
            lbl, _, rest = line.partition(":")
            rest_hl = re.sub(r"(~?\d+(?:\.\d+)?(?:\s*\(\+[12]R\))?)", r"<code>\1</code>", rest, count=2)
            line = f"<b>{lbl}:</b>{rest_hl}"
        elif " |  " in line and ("BUY CE" in line or "BUY PE" in line):
            left, _, right = line.partition("  |  ")
            line = f"<b>{left}</b>  |  <code>{right}</code>"
        elif line.startswith(("📊 ", "📦 ", "📝 ", "🕒 ", "💰 ", "🛑 New SL")):
            lbl, _, rest = line.partition(":")
            if rest:
                line = f"<b>{lbl}:</b>{rest}"
        elif line.startswith("🧠 Setup Check:"):
            line = f"<b>{line}</b>"
        out_lines.append(line)
    return "\n".join(out_lines)


def notify(title: str, body: str) -> None:
    stamp = dt.datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    if "Sent:" not in body:
        body = f"{body.rstrip()}\n🕒 Sent: {stamp}"
    ntfy_topic = os.environ.get("NTFY_TOPIC", "").strip()
    if ntfy_topic:
        try:
            req = urllib.request.Request(
                f"https://ntfy.sh/{urllib.parse.quote(ntfy_topic)}",
                data=body.encode("utf-8"),
                headers={"Title": title, "Priority": "high"},
                method="POST",
            )
            urllib.request.urlopen(req, timeout=10)
        except Exception as e:
            print(f"[WARN] ntfy failed: {e}")

    tg_tok = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if tg_tok and tg_chat:
        try:
            payload = urllib.parse.urlencode({
                "chat_id": tg_chat,
                "text": _to_telegram_html(title, body),
                "parse_mode": "HTML",
            }).encode("utf-8")
            urllib.request.urlopen(f"https://api.telegram.org/bot{tg_tok}/sendMessage", data=payload, timeout=10)
        except Exception as e:
            print(f"[WARN] Telegram failed: {e}")


def fetch_mcx_instrument(prefix: str) -> tuple[dict, list[dict]]:
    req = urllib.request.Request(
        "https://assets.upstox.com/market-quote/instruments/exchange/MCX.json.gz",
        headers={"User-Agent": "Mozilla/5.0"},
    )
    with urllib.request.urlopen(req, timeout=25) as r:
        data = json.loads(gzip.decompress(r.read()))
    now_ms = int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000)
    futs = [
        x for x in data
        if (x.get("name") == prefix or str(x.get("trading_symbol", "")).startswith(prefix + " "))
        and x.get("instrument_type") == "FUT" and int(x.get("expiry", 0)) > now_ms
    ]
    futs.sort(key=lambda x: int(x.get("expiry", 0)))
    opts = [
        x for x in data
        if (x.get("name") == prefix or str(x.get("trading_symbol", "")).startswith(prefix + " "))
        and x.get("instrument_type") in ("CE", "PE") and int(x.get("expiry", 0)) > now_ms
    ]
    return futs[0], opts


def fetch_mcx_goldm() -> tuple[dict, list[dict]]:
    return fetch_mcx_instrument("GOLDM")


def fetch_bars(
    token: str, instrument_key: str, days_back: int = 25, vol_out: dict | None = None
) -> tuple[list[tuple[dt.datetime, float, float, float, float]], list[tuple[dt.datetime, float, float, float, float]]]:
    today = dt.datetime.now(IST).date()
    start = today - dt.timedelta(days=days_back)
    qk = urllib.parse.quote(instrument_key, safe="")
    hist = api_get(f"https://api.upstox.com/v3/historical-candle/{qk}/minutes/5/{today}/{start}", token).get("data", {}).get("candles", [])
    intra = api_get(f"https://api.upstox.com/v3/historical-candle/intraday/{qk}/minutes/5", token).get("data", {}).get("candles", [])
    seen = {}
    for row in hist + intra:
        ts = dt.datetime.fromisoformat(row[0]).astimezone(IST).replace(tzinfo=None)
        vol = float(row[5]) if len(row) > 5 else 0.0
        seen[ts] = (float(row[1]), float(row[2]), float(row[3]), float(row[4]), vol)

    now_ist = dt.datetime.now(IST).replace(tzinfo=None)
    now_1h_floor = now_ist.replace(minute=0, second=0, microsecond=0)
    now_15m_floor = now_ist.replace(minute=(now_ist.minute // 15) * 15, second=0, microsecond=0)

    hourly, b15 = {}, {}
    hourly_v, b15_v = {}, {}
    for ts in sorted(seen):
        o, h, l, c, v = seen[ts]
        for bucket_map, vol_map, key in (
            (hourly, hourly_v, ts.replace(minute=0, second=0, microsecond=0)),
            (b15, b15_v, ts.replace(minute=(ts.minute // 15) * 15, second=0, microsecond=0)),
        ):
            if key not in bucket_map:
                bucket_map[key] = [o, h, l, c]
                vol_map[key] = v
            else:
                bucket_map[key][1] = max(bucket_map[key][1], h)
                bucket_map[key][2] = min(bucket_map[key][2], l)
                bucket_map[key][3] = c
                vol_map[key] += v

    bars_1h = [(k, *hourly[k]) for k in sorted(hourly) if k < now_1h_floor]
    bars_15m = [(k, *b15[k]) for k in sorted(b15) if k < now_15m_floor]
    if vol_out is not None:
        for lbl, b_list, v_map in (("1H", bars_1h, hourly_v), ("15m", bars_15m, b15_v)):
            if len(b_list) >= 11:
                avg_v = sum(v_map[x[0]] for x in b_list[-11:-1]) / 10.0
                if avg_v > 0:
                    vol_out[lbl] = v_map[b_list[-1][0]] / avg_v
        vol_out["15m_vols"] = [b15_v[x[0]] for x in bars_15m]
    return bars_1h, bars_15m


def fetch_quote(token: str, instrument_key: str) -> tuple[float, float, float]:
    qk = urllib.parse.quote(instrument_key, safe="")
    data = api_get(f"https://api.upstox.com/v2/market-quote/quotes?instrument_key={qk}", token).get("data", {})
    if not data:
        return (0.0, 0.0, 0.0)
    q = next(iter(data.values()))
    ltp = float(q.get("last_price") or 0.0)
    buys = q.get("depth", {}).get("buy", [])
    sells = q.get("depth", {}).get("sell", [])
    bid = float(buys[0]["price"]) if buys and buys[0].get("price") else ltp
    ask = float(sells[0]["price"]) if sells and sells[0].get("price") else ltp
    return (ltp, bid, ask)


def find_atm_option(opts: list[dict], spot: float, opt_type: str) -> dict | None:
    atm = int(round(spot / 1000.0) * 1000)
    matches = [
        x for x in opts
        if x.get("instrument_type") == opt_type and int(round(float(x.get("strike_price", 0)))) == atm
    ]
    matches.sort(key=lambda x: int(x.get("expiry", 0)))
    return matches[0] if matches else None


STRATEGIES = [("DON10", 10), ("DON20", 20)]


def run_donchian_replay(
    bars: list[tuple[dt.datetime, float, float, float, float]],
    don_period: int,
    sl_mult: float = 1.5,
    skip_us: bool = False,
    tight_step: bool = False,
    max_prev_r14_mult: float | None = None,
    no_btst: bool = False,
    skip_midday: bool = False,
) -> tuple[dt.datetime, dict | None, float, tuple | None]:
    ema50 = atr1h = prev_c = None
    highs, lows = [], []
    # Causal daily range history for G3 < max_prev_r14_mult * R14
    cur_d = None
    d_o = d_h = d_l = None
    day_rngs: list[float] = []
    pos = None
    latest_event = None
    last_bar_ts = bars[-1][0]
    last_close = bars[-1][4]

    for hk, o, h, l, c in bars:
        if hk.date() != cur_d:
            if cur_d is not None and d_o and d_o > 0 and d_h is not None and d_l is not None:
                day_rngs.append((d_h - d_l) / d_o * 100.0)
                if len(day_rngs) > 15:
                    day_rngs = day_rngs[-15:]
            if no_btst and pos is not None:
                is_l = pos["dir"] == "long"
                pnl_pts = (o - pos["ent"]) if is_l else (pos["ent"] - o)
                if hk == last_bar_ts:
                    latest_event = ("EXIT", pos, o, pnl_pts, "eod_roll")
                pos = None
            cur_d = hk.date()
            d_o, d_h, d_l = o, h, l
        else:
            d_h = h if d_h is None else max(d_h, h)
            d_l = l if d_l is None else min(d_l, l)

        tr = (h - l) if prev_c is None else max(h - l, abs(h - prev_c), abs(l - prev_c))
        atr1h = tr if atr1h is None else ((1.0 / 14.0) * tr + (13.0 / 14.0) * atr1h)
        ema50 = c if ema50 is None else ((2.0 / 51.0) * c + (49.0 / 51.0) * ema50)
        prev_c = c
        don_hi = max(highs[-don_period:]) if len(highs) >= don_period else None
        don_lo = min(lows[-don_period:]) if len(lows) >= don_period else None
        highs.append(h); lows.append(l)
        if don_hi is None:
            continue

        if pos is not None:
            is_l = pos["dir"] == "long"
            if (is_l and o <= pos["sl"]) or (not is_l and o >= pos["sl"]):
                pnl_pts = (o - pos["ent"]) if is_l else (pos["ent"] - o)
                if hk == last_bar_ts:
                    latest_event = ("EXIT", pos, o, pnl_pts, "gap_sl")
                pos = None; continue
            pos["ext"] = max(pos["ext"], h) if is_l else min(pos["ext"], l)
            if (is_l and l <= pos["sl"]) or (not is_l and h >= pos["sl"]):
                pnl_pts = (pos["sl"] - pos["ent"]) if is_l else (pos["ent"] - pos["sl"])
                if hk == last_bar_ts:
                    latest_event = ("EXIT", pos, pos["sl"], pnl_pts, "step_sl" if pos.get("peak_r", 0.0) >= 0.6 else "trail_sl")
                pos = None; continue
            r_val = pos.get("r", 0.0)
            if tight_step and r_val > 0:
                fav_r = ((h - pos["ent"]) if is_l else (pos["ent"] - l)) / r_val
                if fav_r > pos.get("peak_r", 0.0):
                    pos["peak_r"] = fav_r
                    for trig, lk in ((0.6, 0.15), (1.2, 0.50), (2.0, 1.00)):
                        if pos["peak_r"] >= trig:
                            cand = pos["ent"] + (lk * r_val if is_l else -lk * r_val)
                            if (is_l and cand > pos["sl"]) or (not is_l and cand < pos["sl"]):
                                pos["sl"] = cand
                                if hk == last_bar_ts and latest_event is None and not pos.get("be_hit") and lk >= 0.15:
                                    pos["be_hit"] = True
                                    latest_event = ("BE_LOCK", pos, c, lk * r_val, f"step_lock_{int(trig*10)}r")
            else:
                tr_sl = (pos["ext"] - 2.5 * atr1h) if is_l else (pos["ext"] + 2.5 * atr1h)
                pos["sl"] = max(pos["sl"], tr_sl) if is_l else min(pos["sl"], tr_sl)
                if r_val > 0 and not pos.get("be_hit") and ((is_l and h >= pos["ent"] + r_val) or (not is_l and l <= pos["ent"] - r_val)):
                    pos["be_hit"] = True
                    pos["sl"] = max(pos["sl"], pos["ent"]) if is_l else min(pos["sl"], pos["ent"])
                    if hk == last_bar_ts and latest_event is None:
                        latest_event = ("BE_LOCK", pos, c, r_val, "be_1r")
            if no_btst and hk.hour >= 23:
                pnl_pts = (c - pos["ent"]) if is_l else (pos["ent"] - c)
                if hk == last_bar_ts:
                    latest_event = ("EXIT", pos, c, pnl_pts, "eod")
                pos = None
            continue

        if skip_us and hk.hour >= 18:
            continue
        if skip_midday and 12 <= hk.hour < 15:
            continue
        if max_prev_r14_mult is not None and len(day_rngs) >= 6:
            prev_r = day_rngs[-1]
            r14 = sum(day_rngs[:-1]) / len(day_rngs[:-1])
            if r14 > 0 and prev_r >= max_prev_r14_mult * r14:
                continue
        if c > don_hi and c > ema50:
            pos = {"dir": "long", "opt": "CE", "ent": c, "sl": c - sl_mult * atr1h, "r": sl_mult * atr1h, "be_hit": False, "peak_r": 0.0, "ext": h, "ts": hk}
            if hk == last_bar_ts:
                latest_event = ("ENTRY", pos, c, 0.0, f"donchian{don_period}_breakout")
        elif c < don_lo and c < ema50:
            pos = {"dir": "short", "opt": "PE", "ent": c, "sl": c + sl_mult * atr1h, "r": sl_mult * atr1h, "be_hit": False, "peak_r": 0.0, "ext": l, "ts": hk}
            if hk == last_bar_ts:
                latest_event = ("ENTRY", pos, c, 0.0, f"donchian{don_period}_breakdown")

    return (last_bar_ts, pos, last_close, latest_event)


def run_15m_level_replay(
    bars_15m: list[tuple[dt.datetime, float, float, float, float]], mode: str
) -> tuple[dt.datetime, dict | None, float, tuple | None]:
    atr15 = prev_c = None
    low3, high3 = [], []
    cur_day = None
    day_h = day_l = day_c = None
    hi_lvl = lo_lvl = None
    k_day = 0
    traded_today = False
    pos = None
    latest_event = None
    last_bar_ts = bars_15m[-1][0]
    last_close = bars_15m[-1][4]

    for ts, o, h, l, c in bars_15m:
        if cur_day != ts.date():
            if day_h is not None and day_l is not None and day_c is not None:
                if mode == "pdh":
                    hi_lvl, lo_lvl = day_h, day_l
                else:
                    pp = (day_h + day_l + day_c) / 3.0
                    hi_lvl, lo_lvl = 2.0 * pp - day_l, 2.0 * pp - day_h
            cur_day = ts.date()
            day_h, day_l, day_c = h, l, c
            k_day = 0
            traded_today = False
            if pos is not None:
                # Overnight safety square-off at next day's open if missed EOD
                is_l = pos["dir"] == "long"
                pnl_pts = (o - pos["ent"]) if is_l else (pos["ent"] - o)
                if ts == last_bar_ts:
                    latest_event = ("EXIT", pos, o, pnl_pts, "eod_roll")
                pos = None
        else:
            day_h = max(day_h, h)
            day_l = min(day_l, l)
            day_c = c

        tr = (h - l) if prev_c is None else max(h - l, abs(h - prev_c), abs(l - prev_c))
        atr15 = tr if atr15 is None else ((1.0 / 14.0) * tr + (13.0 / 14.0) * atr15)
        low3.append(l); high3.append(h)
        if len(low3) > 3:
            low3.pop(0); high3.pop(0)

        if pos is not None:
            is_l = pos["dir"] == "long"
            hsl = pos.get("hsl", pos["sl"])
            if (is_l and o <= hsl) or (not is_l and o >= hsl):
                pnl_pts = (o - pos["ent"]) if is_l else (pos["ent"] - o)
                if ts == last_bar_ts:
                    latest_event = ("EXIT", pos, o, pnl_pts, "gap_hard_sl")
                pos = None
            elif (is_l and l <= hsl) or (not is_l and h >= hsl):
                pnl_pts = (hsl - pos["ent"]) if is_l else (pos["ent"] - hsl)
                if ts == last_bar_ts:
                    latest_event = ("EXIT", pos, hsl, pnl_pts, "hard_sl_2r")
                pos = None
            elif ts.time() >= dt.time(23, 0):
                pnl_pts = (c - pos["ent"]) if is_l else (pos["ent"] - c)
                if ts == last_bar_ts:
                    latest_event = ("EXIT", pos, c, pnl_pts, "eod")
                pos = None
            else:
                if (is_l and c <= pos["sl"]) or (not is_l and c >= pos["sl"]):
                    pos["sl_cnt"] = pos.get("sl_cnt", 0) + 1
                else:
                    pos["sl_cnt"] = 0
                if pos["sl_cnt"] >= 2:
                    pnl_pts = (c - pos["ent"]) if is_l else (pos["ent"] - c)
                    if ts == last_bar_ts:
                        latest_event = ("EXIT", pos, c, pnl_pts, "sl_2bar_close")
                    pos = None
            prev_c = c; k_day += 1
            continue

        if (
            hi_lvl is not None and prev_c is not None and atr15 is not None
            and k_day > 0 and not traded_today and ts.time() < dt.time(22, 45)
        ):
            if c > hi_lvl and prev_c <= hi_lvl:
                sl = min(low3) - 0.2 * atr15
                r_pts = c - sl
                pos = {"dir": "long", "opt": "CE", "ent": c, "sl": sl, "hsl": c - 2.0 * r_pts, "sl_cnt": 0, "ts": ts}
                traded_today = True
                if ts == last_bar_ts:
                    latest_event = ("ENTRY", pos, c, 0.0, f"{mode}_breakout")
            elif c < lo_lvl and prev_c >= lo_lvl:
                sl = max(high3) + 0.2 * atr15
                r_pts = sl - c
                pos = {"dir": "short", "opt": "PE", "ent": c, "sl": sl, "hsl": c + 2.0 * r_pts, "sl_cnt": 0, "ts": ts}
                traded_today = True
                if ts == last_bar_ts:
                    latest_event = ("ENTRY", pos, c, 0.0, f"{mode}_breakdown")

        prev_c = c; k_day += 1

    return (last_bar_ts, pos, last_close, latest_event)


def run_15m_bos_replay(
    bars_15m: list[tuple[dt.datetime, float, float, float, float]]
) -> tuple[dt.datetime, dict | None, float, tuple | None]:
    """15m BOS continuation inside PDH/PDL break with Swing SL and 2R fixed target."""
    atr15 = prev_c = None
    cur_day = None
    day_h = day_l = None
    pdh = pdl = None
    swh = swl = None
    k_day = 0
    pos = None
    latest_event = None
    last_bar_ts = bars_15m[-1][0]
    last_close = bars_15m[-1][4]

    for idx, (ts, o, h, l, c) in enumerate(bars_15m):
        if cur_day != ts.date():
            if day_h is not None and day_l is not None:
                pdh, pdl = day_h, day_l
            cur_day = ts.date()
            day_h, day_l = h, l
            k_day = 0
            if pos is not None:
                is_l = pos["dir"] == "long"
                pnl_pts = (o - pos["ent"]) if is_l else (pos["ent"] - o)
                if ts == last_bar_ts:
                    latest_event = ("EXIT", pos, o, pnl_pts, "eod_roll")
                pos = None
        else:
            day_h = max(day_h, h)
            day_l = min(day_l, l)

        tr = (h - l) if prev_c is None else max(h - l, abs(h - prev_c), abs(l - prev_c))
        atr15 = tr if atr15 is None else ((1.0 / 14.0) * tr + (13.0 / 14.0) * atr15)

        if idx >= 4:
            p = idx - 2
            if bars_15m[p][2] == max(x[2] for x in bars_15m[p - 2 : idx + 1]):
                swh = bars_15m[p][2]
            if bars_15m[p][3] == min(x[3] for x in bars_15m[p - 2 : idx + 1]):
                swl = bars_15m[p][3]

        if pos is not None:
            is_l = pos["dir"] == "long"
            if (is_l and o <= pos["sl"]) or (not is_l and o >= pos["sl"]):
                pnl_pts = (o - pos["ent"]) if is_l else (pos["ent"] - o)
                if ts == last_bar_ts:
                    latest_event = ("EXIT", pos, o, pnl_pts, "gap_sl")
                pos = None
            elif (is_l and l <= pos["sl"]) or (not is_l and h >= pos["sl"]):
                pnl_pts = (pos["sl"] - pos["ent"]) if is_l else (pos["ent"] - pos["sl"])
                if ts == last_bar_ts:
                    latest_event = ("EXIT", pos, pos["sl"], pnl_pts, "sl")
                pos = None
            elif (is_l and h >= pos["tp"]) or (not is_l and l <= pos["tp"]):
                pnl_pts = (pos["tp"] - pos["ent"]) if is_l else (pos["ent"] - pos["tp"])
                if ts == last_bar_ts:
                    latest_event = ("EXIT", pos, pos["tp"], pnl_pts, "target_2r")
                pos = None
            elif ts.time() >= dt.time(23, 0):
                pnl_pts = (c - pos["ent"]) if is_l else (pos["ent"] - c)
                if ts == last_bar_ts:
                    latest_event = ("EXIT", pos, c, pnl_pts, "eod")
                pos = None
            prev_c = c; k_day += 1
            continue

        rng = h - l
        body = abs(c - o)
        if (
            pdh is not None and pdl is not None and prev_c is not None and atr15 is not None
            and swh is not None and swl is not None and k_day > 0 and rng > 0 and body > 0.6 * rng
            and ts.time() < dt.time(22, 45)
        ):
            if c > pdh and c > swh and prev_c <= swh:
                sl = swl - 0.1 * atr15
                r = c - sl
                if r > 0.1 * atr15:
                    pos = {"dir": "long", "opt": "CE", "ent": c, "sl": sl, "tp": c + 2.0 * r, "ts": ts}
                    if ts == last_bar_ts:
                        latest_event = ("ENTRY", pos, c, 0.0, "bos_pdh_2r")
            elif c < pdl and c < swl and prev_c >= swl:
                sl = swh + 0.1 * atr15
                r = sl - c
                if r > 0.1 * atr15:
                    pos = {"dir": "short", "opt": "PE", "ent": c, "sl": sl, "tp": c - 2.0 * r, "ts": ts}
                    if ts == last_bar_ts:
                        latest_event = ("ENTRY", pos, c, 0.0, "bos_pdl_2r")

        prev_c = c; k_day += 1

    return (last_bar_ts, pos, last_close, latest_event)


def run_15m_sweep_replay(
    bars_15m: list[tuple[dt.datetime, float, float, float, float]],
    vols_15m: list[float],
    mode: str = "swing",
) -> tuple[dt.datetime, dict | None, float, tuple | None]:
    last_bar_ts = bars_15m[-1][0]
    last_close = bars_15m[-1][4]
    pos = None
    latest_event = None
    atr15 = None
    prev_c = None
    cur_day = None
    day_hi = day_lo = pdh = pdl = None

    for i, (ts, o, h, l, c) in enumerate(bars_15m):
        day = ts.date()
        if day != cur_day:
            if pos is not None:
                pnl = (c - pos["ent"]) * pos["dir"]
                if ts == last_bar_ts:
                    latest_event = ("EXIT", pos, c, pnl, "day_reset")
                pos = None
            if day_hi is not None:
                pdh, pdl = day_hi, day_lo
            cur_day = day
            day_hi, day_lo = h, l
        else:
            day_hi, day_lo = max(day_hi, h), min(day_lo, l)

        tr = (h - l) if prev_c is None else max(h - l, abs(h - prev_c), abs(l - prev_c))
        atr15 = tr if atr15 is None else (13.0 * atr15 + tr) / 14.0
        prev_c = c

        if pos is not None:
            ep = None
            reason = None
            if pos["dir"] == 1:
                if l <= pos["sl"]:
                    ep, reason = pos["sl"], "sl"
                elif h >= pos["tp"]:
                    ep, reason = pos["tp"], "target_2r"
            else:
                if h >= pos["sl"]:
                    ep, reason = pos["sl"], "sl"
                elif l <= pos["tp"]:
                    ep, reason = pos["tp"], "target_2r"
            if ep is None and (ts.hour > 23 or (ts.hour == 23 and ts.minute >= 10)):
                ep, reason = c, "eod_2310"
            if ep is not None:
                pnl = (ep - pos["ent"]) * pos["dir"]
                if ts == last_bar_ts:
                    latest_event = ("EXIT", pos, ep, pnl, reason)
                pos = None
                continue

        if pos is None and i >= 20 and len(vols_15m) == len(bars_15m) and atr15 and atr15 > 0 and 10 <= ts.hour < 22:
            avg_v = sum(vols_15m[i - 10 : i]) / 10.0
            if avg_v > 0 and vols_15m[i] >= 1.5 * avg_v:
                if mode == "pdh_pdl":
                    if pdh is None or pdl is None:
                        continue
                    hi_l, lo_l = pdh, pdl
                else:
                    hi_l = max(x[2] for x in bars_15m[i - 20 : i])
                    lo_l = min(x[3] for x in bars_15m[i - 20 : i])
                if h > hi_l and c < hi_l and c < o:
                    sl = h + 0.2 * atr15
                    r = sl - c
                    if r > 0.2 * atr15:
                        pos = {"dir": -1, "opt": "PE", "ent": c, "sl": sl, "tp": c - 2.0 * r, "ts": ts}
                        if ts == last_bar_ts:
                            latest_event = ("ENTRY", pos, c, 0.0, f"{mode}_absorb_2r")
                elif l < lo_l and c > lo_l and c > o:
                    sl = l - 0.2 * atr15
                    r = c - sl
                    if r > 0.2 * atr15:
                        pos = {"dir": 1, "opt": "CE", "ent": c, "sl": sl, "tp": c + 2.0 * r, "ts": ts}
                        if ts == last_bar_ts:
                            latest_event = ("ENTRY", pos, c, 0.0, f"{mode}_absorb_2r")

    return (last_bar_ts, pos, last_close, latest_event)


def fmt_positions(positions: dict[str, dict | None]) -> str:
    lines = []
    for tag, pos in positions.items():
        if pos:
            icon = "🟢" if pos["dir"] == "long" else "🔴"
            lines.append(f"  {icon} {tag}: {pos['opt']} @ {pos['ent']:.1f} | SL {pos['sl']:.1f}")
        else:
            lines.append(f"  ⚪ {tag}: None")
    return "\n".join(lines)


def _build_conviction_notes(
    tag: str, p_info: dict, bar_ts: dt.datetime, tf_label: str, positions: dict[str, dict | None], vol_ratio: float | None = None
) -> str:
    notes = []
    don10 = positions.get("DON10")
    if tag == "SWEEP15":
        notes.append("🔥 ABSORPTION SWEEP: 15m 20-bar liquidity sweep + >=1.5x vol (115d PF 1.40, 2R target).")
    elif tag == "PDH_SWEEP15":
        notes.append("🔥 SILVER PDH/PDL SWEEP: 15m PDH/PDL liquidity sweep + >=1.5x vol (7m PF 1.65, WR 49.1%, 2R target).")
    elif tag == "NOISE1H":
        notes.append("🔥 NOISE AREA 1H (STEP_LOCK): Zarattini 14d band | BE@1R, +1R@2R, +2R@3R | 2yr PF: Gold 1.20 / Silver 1.26 / Crude 1.18.")
        if p_info.get("g3_note"):
            notes.append(p_info["g3_note"])
    elif tf_label == "15m":
        if bar_ts.hour >= 18:
            notes.append("⚠️ CAUTION: Late US session (>=18:00 IST) — 2yr PF drops to 0.82-0.85 due to US-open whipsaws & less time before 23:10 EOD.")
        elif bar_ts.hour < 13:
            notes.append("🔥 PRIME MORNING WINDOW (09:00-13:00 IST): 6.5m PF 1.86-1.90 (best edge for EOD runners).")
        else:
            notes.append("✅ GOOD WINDOW (13:00-18:00 IST): 6.5m PF 1.46-1.68.")

        if don10 is None:
            notes.append("⚠️ CAUTION: DON10 is flat (no 1H breakout yet — PIV15 drops from PF 1.79 to 1.14 when DON10 is flat).")
        elif don10["dir"] == p_info["dir"]:
            notes.append("✅ HIGH CONVICTION: Aligned with open DON10 1H trend (PF 1.79).")
        else:
            notes.append("⚠️ CAUTION: Counter to open DON10 1H position.")
    else:
        if 14 <= bar_ts.hour <= 16:
            notes.append("⚠️ PRE-US ENTRY (14:00-16:00 IST): Expect US-open spike/bounce around 18:00-19:00; size 1 lot.")
        if tag == "DON20":
            notes.append("📊 Edge: 68–73% hit +0.5R | 56–59% hit +1.0R | PF 1.78–1.90 — move SL to cost @ +0.8R–1.0R!")
        elif tag == "DON10":
            notes.append("✅ G3<1.2x R14 PASS | 09–12h & 15–18h (12–15h trap skipped) | NO-BTST EOD 23:00 IST | TIGHT STEP (+0.15@0.6R, +0.50@1.2R, +1.00@2.0R).")
            notes.append("📊 Edge (2yr 1H NO-BTST): GOLD PF 1.55 (+28.0%, WR 66.9%) | SILVER PF 1.22 (+22.2%, WR 65.7%) after skipping 12–15h.")
            if bar_ts.weekday() == 0:
                notes.append("⚠️ MONDAY CAUTION: Weakest day on both metals (SILVER Mon PF 0.73, GOLD WR 56%).")
            if p_info.get("dir") == "long":
                notes.append("⚠️ CE CAUTION: PE breakdowns beat CE breakouts on both metals (SILVER CE PF 1.00 vs PE PF 1.42).")
        else:
            notes.append("📊 Edge: 68–70% hit +0.5R | 53.5% hit +1.0R | PF 1.49–1.58 — move SL to cost @ +0.8R–1.0R!")

    if vol_ratio is not None:
        if tf_label == "15m" and tag not in ("SWEEP15", "PDH_SWEEP15") and vol_ratio >= 2.5:
            notes.append(f"⚠️ CLIMAX-VOL SPIKE: {vol_ratio:.2f}x avg volume (>=2.5x — exhaustion/stop-run risk).")
        elif vol_ratio >= 1.5:
            notes.append(f"🔥 STRONG-VOL BREAKOUT: {vol_ratio:.2f}x avg volume (>=1.5x — strong participation).")
        elif vol_ratio >= 1.2:
            notes.append(f"✅ HIGH-VOL BREAKOUT: {vol_ratio:.2f}x avg volume (1.2x-1.5x — good participation).")
        else:
            notes.append(f"⚠️ LOW-VOL BREAKOUT: {vol_ratio:.2f}x avg volume (<1.2x — higher snap-back bounce risk; size 1 lot).")
    if tag in ("PDH15", "PIV15") and _SILVER_INTRADAY_DIR is not None:
        gdir = 1 if p_info["dir"] == "long" else -1
        if gdir == _SILVER_INTRADAY_DIR:
            notes.append("✅ SILVERM ALIGNED: Same intraday direction as SILVERM (6.5m PF 1.88, WR 47.6%).")
        else:
            notes.append("⚠️ SILVERM DIVERGING: Opposite to SILVERM intraday direction (6.5m PF 0.74, net loser).")
    return "\n".join(notes)


def run_noise_area_1h_replay(bars_1h: list[tuple], tp_mult: float = 0.8) -> tuple[list[tuple], dict | None, float, tuple | None]:
    """Zarattini (2024) 14d Noise Area 1H breakout — upgraded NO-BTST high-WR rule.

    2yr 1H GC=F/SI=F (net 0.06% MCX cost, 6/6 metal-years GREEN):
      - Rule: 10 <= hr < 16 IST, G3 prevR < 1.0x R14, R = max(0.45%, 0.45% * R14_pct), TP +0.8R / SL -1.0R, EOD 23h (NO BTST)
      - GOLD:   N=208, WR 57.7%, PF 1.22, +12.6%, DD 6.0% (3/3 yrs green!)
      - SILVER: N=204, WR 59.3%, PF 1.23, +24.7%, DD 15.1% (3/3 yrs green!)
    """
    from collections import defaultdict
    by_day: dict[dt.date, list[tuple]] = defaultdict(list)
    for b in bars_1h:
        if 9 <= b[0].hour <= 23:
            by_day[b[0].date()].append(b)
    days = sorted(d for d in by_day if len(by_day[d]) >= 8)
    if len(days) < 15:
        return [], None, 0.0, None
    abs_ret: dict[dt.date, dict[int, float]] = {}
    for d in days:
        db = by_day[d]
        o0 = db[0][1]
        abs_ret[d] = {b[0].hour: abs(b[4] / o0 - 1.0) for b in db if o0 > 0}
    last_d = days[-1]
    prev_ds = days[-15:-1]
    prev_c = by_day[prev_ds[-1]][-1][4]
    db = by_day[last_d]
    o0 = db[0][1]
    up_b, dn_b = max(o0, prev_c), min(o0, prev_c)
    avg_rng = sum((max(x[2] for x in by_day[pd]) - min(x[3] for x in by_day[pd])) / by_day[pd][0][1] for pd in prev_ds) / len(prev_ds)
    pos = None
    ev = None
    last_bar_ts = bars_1h[-1][0]
    for ts, o, h, l, c in db:
        ev = None
        hr = ts.hour
        if pos is not None:
            ds = 1 if pos["dir"] == "long" else -1
            if (ds == 1 and l <= pos["sl"]) or (ds == -1 and h >= pos["sl"]):
                pnl = (pos["sl"] - pos["ent"]) * ds
                if ts == last_bar_ts:
                    ev = ("EXIT", pos, pos["sl"], pnl, "sl")
                pos = None
                continue
            if (ds == 1 and h >= pos["tp"]) or (ds == -1 and l <= pos["tp"]):
                pnl = (pos["tp"] - pos["ent"]) * ds
                if ts == last_bar_ts:
                    ev = ("EXIT", pos, pos["tp"], pnl, "tp_0.8r")
                pos = None
                continue
            if hr >= 23:
                pnl = (c - pos["ent"]) * ds
                if ts == last_bar_ts:
                    ev = ("EXIT", pos, c, pnl, "eod")
                pos = None
            continue
        if hr < 10 or hr >= 16:
            continue
        prev_last_db = by_day[prev_ds[-1]]
        prev_rng = (max(x[2] for x in prev_last_db) - min(x[3] for x in prev_last_db)) / prev_last_db[0][1] if prev_last_db[0][1] > 0 else 0.0
        prev_rng_ratio = (prev_rng / avg_rng) if avg_rng > 0 else 1.0
        if prev_rng_ratio >= 1.0:
            continue
        vals = [abs_ret[pd].get(hr) for pd in prev_ds if hr in abs_ret[pd]]
        if len(vals) < 8:
            continue
        sig = sum(vals) / len(vals)
        d = 1 if c > up_b * (1.0 + sig) else (-1 if c < dn_b * (1.0 - sig) else 0)
        if d == 0:
            continue
        r = c * max(0.0045, 0.0045 * (avg_rng * 100.0))
        sl = c - d * r
        tp = c + d * tp_mult * r
        gp_pct = ((o0 - prev_c) / prev_c * 100.0) if prev_c > 0 else 0.0
        g3_note = f"🟢 G3<1.0 PASS (hr<16, gap {gp_pct*d:+.2f}%, prevR {prev_rng_ratio:.2f}x R14 — TP {tp_mult:.1f}R / R 0.45%)"
        pos = {
            "ts": ts,
            "dir": "long" if d == 1 else "short",
            "opt": "CE" if d == 1 else "PE",
            "ent": c,
            "sl": sl,
            "r": r,
            "peak_r": 0.0,
            "tp": tp,
            "g3_note": g3_note,
        }
        if ts == last_bar_ts:
            ev = ("ENTRY", pos, c, 0.0, "noise1h_08r")
        break
    return [], pos, 0.0, ev


def run_bb20_narrow_1h_replay(
    bars_1h: list[tuple],
    z_min: float = 2.0,
    tp_mult: float = 2.0,
) -> tuple[list[tuple], dict | None, float, tuple | None]:
    """SILVER-only 1H BB(20, z>=2.0) FOLLOW on NARROW days (prevR < RV14), 10:00–16:59 IST, NO-BTST.

    2yr 1H SI=F (-5 bps cost, 5/5 plateau rows GREEN z=1.5..2.5, 2/2 yrs GREEN):
      - All hours (10–21h): N=222 (~9.2/mo), WR 54.1%, PF 1.46, +43.1%, DD 11.6%, R/D 3.71 (TP 2.0R)
      - 10:00–16:59 IST (skip US whipsaw 17h+ PF 0.94): N=150 (~6.3/mo), PF 1.45–1.71!
      - Ultra-tight (<0.60x RV14): N=62, WR 66.1%, PF 2.46, +27.8%, DD 6.1%!
      - Soft caution: Friday PF 0.68 (-7.5%). Paper-alert first (futures spot != MCX options).
    """
    from collections import defaultdict
    by_day: dict[dt.date, list[tuple]] = defaultdict(list)
    for b in bars_1h:
        if 9 <= b[0].hour <= 23:
            by_day[b[0].date()].append(b)
    last_d = max(by_day.keys())
    prior_days = sorted(d for d in by_day if d < last_d and len(by_day[d]) >= 6)
    if len(prior_days) < 15:
        return [], None, 0.0, None
    prev_ds = prior_days[-15:-1]
    avg_rng = sum(
        (max(x[2] for x in by_day[pd]) - min(x[3] for x in by_day[pd])) / by_day[pd][0][1]
        for pd in prev_ds if by_day[pd][0][1] > 0
    ) / len(prev_ds)
    prev_last_db = by_day[prior_days[-1]]
    prev_rng = (max(x[2] for x in prev_last_db) - min(x[3] for x in prev_last_db)) / prev_last_db[0][1] if prev_last_db[0][1] > 0 else 0.0
    prev_ratio = (prev_rng / avg_rng) if avg_rng > 0 else 1.0
    if prev_ratio >= 1.0:
        return [], None, 0.0, None

    closes: list[float] = []
    for pd in prior_days[-3:]:
        closes.extend(b[4] for b in by_day[pd])
    closes = closes[-20:]
    db = by_day[last_d]
    pos = None
    ev = None
    last_bar_ts = bars_1h[-1][0]
    for ts, o, h, l, c in db:
        ev = None
        hr = ts.hour
        if pos is not None:
            ds = 1 if pos["dir"] == "long" else -1
            if (ds == 1 and l <= pos["sl"]) or (ds == -1 and h >= pos["sl"]):
                pnl = (pos["sl"] - pos["ent"]) * ds
                if ts == last_bar_ts:
                    ev = ("EXIT", pos, pos["sl"], pnl, "sl")
                pos = None
                continue
            if (ds == 1 and h >= pos["tp"]) or (ds == -1 and l <= pos["tp"]):
                pnl = (pos["tp"] - pos["ent"]) * ds
                if ts == last_bar_ts:
                    ev = ("EXIT", pos, pos["tp"], pnl, f"tp_{tp_mult:.1f}r")
                pos = None
                continue
            if hr >= 22:
                pnl = (c - pos["ent"]) * ds
                if ts == last_bar_ts:
                    ev = ("EXIT", pos, c, pnl, "eod")
                pos = None
            continue
        if len(closes) >= 20 and 10 <= hr <= 16:
            mu = sum(closes[-20:]) / 20.0
            var = sum((x - mu) ** 2 for x in closes[-20:]) / 20.0
            sd = var ** 0.5
            if sd > 0:
                z = (c - mu) / sd
                if abs(z) >= z_min:
                    d = 1 if z > 0 else -1
                    r = max(h - l, c * 0.003)
                    sl = c - d * r
                    tp = c + d * tp_mult * r
                    flags = []
                    if prev_ratio < 0.60:
                        flags.append("🔥 ULTRA-TIGHT <0.6×RV14 (PF 2.46!)")
                    if last_d.weekday() == 4:
                        flags.append("⚠️ FRIDAY CAUTION (PF 0.68)")
                    flag_txt = (" | " + " | ".join(flags)) if flags else ""
                    g3_note = (
                        f"🥈 SILVER 1H BB20 {z:+.2f}σ FOLLOW | prevR {prev_ratio:.2f}×RV14 (<1.0) | "
                        f"TP {tp_mult:.1f}R / SL -1.0R | EOD 22:00 IST (NO BTST){flag_txt}"
                    )
                    pos = {
                        "ts": ts,
                        "dir": "long" if d == 1 else "short",
                        "opt": "CE" if d == 1 else "PE",
                        "ent": c,
                        "sl": sl,
                        "r": r,
                        "peak_r": 0.0,
                        "tp": tp,
                        "g3_note": g3_note,
                    }
                    if ts == last_bar_ts:
                        ev = ("ENTRY", pos, c, 0.0, "bb20_narrow_1h")
                    break
        closes.append(c)
    return [], pos, 0.0, ev


def _dispatch_alerts(
    token: str,
    fut: dict,
    opts: list[dict],
    bar_ts: dt.datetime,
    tf_label: str,
    events: list[tuple[str, tuple]],
    positions: dict[str, dict | None],
    vol_ratio: float | None = None,
    asset_tag: str = "GOLD",
    lot_mult: float = 10.0,
    unit_lbl: str = "GOLDM 100g",
    sym_lbl: str = "GOLDM",
) -> None:
    if not events:
        return
    ltp, _, _ = fetch_quote(token, fut["instrument_key"])
    opt_cache: dict[str, tuple[str, float, float, float, float]] = {}
    for tag, latest_event in events:
        act, p_info, px, pnl_pts, reason = latest_event
        if act == "ENTRY" and tag in ("PDH15", "PIV15"):
            don10 = positions.get("DON10")
            if bar_ts.hour >= 18 or don10 is None:
                print(
                    f"[SKIPPED LOW-PF ENTRY] {asset_tag} {tag} @ {bar_ts.strftime('%H:%M')} "
                    f"(hour={bar_ts.hour}, don10={'flat' if don10 is None else 'open'})"
                )
                continue
            if vol_ratio is not None and vol_ratio >= 2.5:
                print(
                    f"[SKIPPED CLIMAX-VOL ENTRY] {asset_tag} {tag} @ {bar_ts.strftime('%H:%M')} "
                    f"(vol_ratio={vol_ratio:.2f}x >= 2.5x)"
                )
                continue
        opt_type = p_info["opt"]
        if opt_type not in opt_cache:
            opt_con = find_atm_option(opts, px, opt_type)
            if opt_con:
                oltp, obid, oask = fetch_quote(token, opt_con["instrument_key"])
                ref_px = oask if oask > 0 else oltp
                opt_cache[opt_type] = (opt_con["trading_symbol"], oltp, obid, oask, ref_px)
            else:
                opt_cache[opt_type] = ("N/A", 0.0, 0.0, 0.0, 0.0)
        osym, oltp, obid, oask, opt_ref_px = opt_cache[opt_type]
        if act in ("ENTRY", "REENTRY"):
            dir_emoji = "🟢" if opt_type == "CE" else "🔴"
            risk_pts = abs(px - p_info["sl"])
            if act == "REENTRY":
                style = "🔥 HIGH-VOL CONTINUATION RE-ENTRY (Aligned with open 1H trend)"
                spot_tgt_txt = "2.5x ATR1H Trail"
            elif act == "ENTRY" and tag == "NOISE1H":
                style = "⚡ HIGH-WR INTRADAY (TP +0.8R / SL -1.0R | EOD 23:00 IST, NO BTST)"
                spot_tgt_txt = f"{p_info['tp']:.1f} (+0.8R TP | EOD 23:00 IST)"
            elif act == "ENTRY" and tag == "BB20_NARROW":
                style = "🥈 SILVER BB20 NARROW (TP +2.0R / SL -1.0R | NO BE | EOD 22:00 IST, NO BTST)"
                spot_tgt_txt = f"{p_info['tp']:.1f} (+2.0R TP | EOD 22:00 IST)"
            elif tag == "DON10":
                style = "⚡ HIGH-WR INTRADAY (NO-BTST 23:00 IST | TIGHT STEP +0.15@0.6R, +0.50@1.2R, +1.00@2.0R)"
                spot_tgt_txt = "TIGHT STEP (EOD 23:00 IST, NO BTST)"
            elif tf_label == "1H":
                style = "🚀 TREND RUNNER (Multi-day 2.5x ATR1H trail)"
                spot_tgt_txt = "2.5x ATR1H Trail"
            elif "tp" in p_info:
                style = "⚡ QUICK 2R TARGET (+ 23:10 EOD)"
                spot_tgt_txt = f"{p_info['tp']:.1f} (2R)"
            else:
                style = "⏳ EOD SWING HOLD (Exit @ 23:10 IST)"
                spot_tgt_txt = "23:10 IST EOD"

            opt_sl_str = f"~{max(1.0, round(opt_ref_px - risk_pts * 0.50, 1))}" if opt_ref_px > 0 else "—"
            sgn = 1.0 if opt_type == "CE" else -1.0
            if "tp" in p_info and act == "ENTRY":
                opt_tp_str = f"~{round(opt_ref_px + abs(p_info['tp'] - px) * 0.50, 1)}" if opt_ref_px > 0 else spot_tgt_txt
            elif risk_pts > 0:
                t1r = px + sgn * risk_pts
                t2r = px + sgn * 2.0 * risk_pts
                spot_tgt_txt = f"{t1r:.1f} (+1R) / {t2r:.1f} (+2R) [{spot_tgt_txt}]"
                opt_tp_str = (
                    f"~{round(opt_ref_px + risk_pts * 0.50, 1)} (+1R) / ~{round(opt_ref_px + 2 * risk_pts * 0.50, 1)} (+2R)"
                    if opt_ref_px > 0 else spot_tgt_txt
                )
            else:
                opt_tp_str = spot_tgt_txt
            hard_sl_txt = f" | Hard 2R: {p_info['hsl']:.1f}" if "hsl" in p_info else ""
            lot_cost = opt_ref_px * lot_mult
            if act == "REENTRY":
                vr = vol_ratio if vol_ratio is not None else 0.0
                tier_lbl = "1.5x+" if reason == "1.5x" else "1.2x+"
                notes = (
                    f"🔥 HIGH-VOL 15m BREAKOUT ({tier_lbl}): {vr:.2f}x avg volume + fresh 2H break.\n"
                    f"✅ Aligned with open {tag} 1H trend (started {p_info['ts'].strftime('%d-%b %H:%M')})."
                )
                title = f"[{asset_tag} RE-ENTRY {tier_lbl}][{tag}] {osym} ({opt_type})"
            else:
                notes = _build_conviction_notes(tag, p_info, bar_ts, tf_label, positions, vol_ratio=vol_ratio)
                title = f"[{asset_tag} ENTRY][{tag}] {osym} ({opt_type})"
            body = (
                f"{dir_emoji} BUY {opt_type}  |  {osym}\n"
                f"{style}\n\n"
                f"💵 Opt Ask: {oask}   (LTP: {oltp} | Bid/Ask: {obid}/{oask})\n"
                f"📦 ~Rs {lot_cost:,.0f} / lot ({unit_lbl})\n\n"
                f"🎯 Opt Target: {opt_tp_str}   ({sym_lbl}: {spot_tgt_txt})\n"
                f"🛑 Opt SL:     {opt_sl_str}   ({sym_lbl}: {p_info['sl']:.1f} | Risk {risk_pts:.0f} pts{hard_sl_txt})\n\n"
                f"📊 {sym_lbl} Now: {ltp} ({tf_label} Close: {px:.1f})  |  🕒 {bar_ts.strftime('%H:%M')}\n\n"
                f"🧠 Setup Check:\n{notes}"
            )
        elif act == "BE_LOCK":
            title = f"[{asset_tag} BE LOCKED][{tag}] {fut['trading_symbol']} (+1.0R)"
            body = (
                f"🛡️ BREAKEVEN LOCKED (+1.0R)  |  {tag} ({opt_type})\n\n"
                f"💰 {sym_lbl} Now: {ltp:.1f}  |  Entry: {p_info['ent']:.1f}\n"
                f"🛑 New SL (Cost/Trail): {p_info['sl']:.1f}\n"
                f"📊 Option Now: {osym} | LTP: {oltp} (Bid/Ask: {obid}/{oask})"
            )
        else:
            res_emoji = "✅" if pnl_pts > 0 else "❌"
            title = f"[{asset_tag} EXIT][{tag}] {fut['trading_symbol']} ({reason})"
            body = (
                f"{res_emoji} EXIT ({reason})  |  {tag}\n\n"
                f"💰 {sym_lbl} Exit: {px:.1f}  |  Move: {pnl_pts:+.1f} pts\n"
                f"💵 Est. Futures Eq (1 lot {sym_lbl}): Rs {pnl_pts*lot_mult:+,.0f}\n\n"
                f"📊 Option Now: {osym} | LTP: {oltp} (Bid/Ask: {obid}/{oask})"
            )
        print(f"{title}\n{body}")
        log_mcx_trade({
            "timestamp": bar_ts.isoformat(),
            "asset": asset_tag,
            "strategy": tag,
            "tf": tf_label,
            "action": act,
            "side": opt_type,
            "fut_symbol": fut.get("trading_symbol", ""),
            "opt_symbol": osym,
            "fut_price": round(float(px), 2),
            "sl": round(float(p_info.get("sl", 0.0)), 2) if p_info.get("sl") is not None else "",
            "hsl": round(float(p_info["hsl"]), 2) if "hsl" in p_info and p_info["hsl"] is not None else "",
            "tp": round(float(p_info["tp"]), 2) if "tp" in p_info and p_info["tp"] is not None else "",
            "pnl_pts": round(float(pnl_pts), 2) if act not in ("ENTRY", "REENTRY", "BE_LOCK") else "",
            "fut_pnl_rs": round(float(pnl_pts) * lot_mult, 0) if act not in ("ENTRY", "REENTRY", "BE_LOCK") else "",
            "opt_ltp": oltp,
            "opt_bid": obid,
            "opt_ask": oask,
            "reason": reason,
        })
        notify(title, body)


def eval_once(
    token: str,
    fut: dict,
    opts: list[dict],
    send_alerts: bool = True,
    last_seen_1h: dt.datetime | None = None,
    last_seen_15m: dt.datetime | None = None,
    reentry_sent: set[tuple[str, dt.datetime, str]] | None = None,
    asset_tag: str = "GOLD",
    lot_mult: float = 10.0,
    unit_lbl: str = "GOLDM 100g",
    sym_lbl: str = "GOLDM",
) -> tuple[dt.datetime, dt.datetime, dict[str, dict | None], float]:
    vol_ratios: dict[str, float] = {}
    bars_1h, bars_15m = fetch_bars(token, fut["instrument_key"], days_back=25, vol_out=vol_ratios)
    print(f"Loaded {len(bars_1h)} 1H & {len(bars_15m)} 15m bars for {fut['trading_symbol']} (1H -> {bars_1h[-1][0]}, 15m -> {bars_15m[-1][0]}, VolRatio 1H={vol_ratios.get('1H', 0):.2f}x 15m={vol_ratios.get('15m', 0):.2f}x)")
    if len(bars_1h) < 60 or len(bars_15m) < 60:
        now_t = dt.datetime.now(IST).replace(tzinfo=None)
        return (now_t, now_t, {}, 0.0)

    last_1h_ts = bars_1h[-1][0]
    last_15m_ts = bars_15m[-1][0]
    last_close = bars_15m[-1][4]
    if asset_tag == "SILVER":
        global _SILVER_INTRADAY_DIR
        today_bars = [b for b in bars_15m if b[0].date() == last_15m_ts.date()]
        if today_bars:
            _SILVER_INTRADAY_DIR = 1 if last_close >= today_bars[0][1] else -1
    positions: dict[str, dict | None] = {}
    events_1h: list[tuple[str, tuple]] = []
    events_15m: list[tuple[str, tuple]] = []

    for tag, don_period in STRATEGIES:
        # 2yr 1H diagnostic: No >=18:00 IST + 2.0x ATR1H SL boosted GOLD DON10 (PF 1.20->1.45, +64% ret, lower DD),
        # GOLD DON20 (PF 1.23->1.38, -26% DD), and SILVER DON10 (2025: 0.88->1.00). Keep SILVER DON20 at 1.5x all-hrs (PF 1.35).
        use_wide = (tag == "DON10") or (tag == "DON20" and asset_tag == "GOLD")
        if tag == "DON10":
            # High-WR NO-BTST upgrade (2yr 1H GC=F/SI=F): G3<1.2 + skip 12–15h + <18h + TIGHT STEP
            # GOLD: PF 1.55 (+28.0%, WR 66.9%) | SILVER: PF 1.22 (+22.2%, WR 65.7%)
            _, pos, _, ev = run_donchian_replay(bars_1h, don_period, sl_mult=2.0, skip_us=True,
                                                tight_step=True, max_prev_r14_mult=1.2, no_btst=True,
                                                skip_midday=True)
            positions[tag] = pos
            print(f"[{tag}] 1H {last_1h_ts} | Open: {pos} | Event: {ev}")
            if ev is not None:
                events_1h.append((tag, ev))
        else:
            # DON20 muted for NO-BTST (SILVER 0/3 yrs -19.2%, GOLD PF 1.06); log-only
            _, pos, _, ev = run_donchian_replay(bars_1h, don_period, sl_mult=2.0 if use_wide else 1.5, skip_us=use_wide)
            positions[tag] = pos
            print(f"[{tag} MUTED] 1H {last_1h_ts} | Open: {pos} | Event: {ev}")

    na_tp = 1.5 if asset_tag == "SILVER" else 0.8
    _, pos_na, _, ev_na = run_noise_area_1h_replay(bars_1h, tp_mult=na_tp)
    positions["NOISE1H"] = pos_na
    print(f"[{asset_tag}][NOISE1H] 1H {last_1h_ts} | Open: {pos_na} | Event: {ev_na}")
    if ev_na is not None:
        events_1h.append(("NOISE1H", ev_na))

    if asset_tag == "GOLD":
        for tag, mode in [("PDH15", "pdh"), ("PIV15", "pivot")]:
            _, pos, _, ev = run_15m_level_replay(bars_15m, mode)
            positions[tag] = pos
            print(f"[{asset_tag}][{tag}] 15m {last_15m_ts} | Open: {pos} | Event: {ev}")
            if ev is not None:
                events_15m.append((tag, ev))

        _, pos_bos, _, ev_bos = run_15m_bos_replay(bars_15m)
        positions["BOS15"] = pos_bos
        print(f"[{asset_tag}][BOS15] 15m {last_15m_ts} | Open: {pos_bos} | Event: {ev_bos}")
        if ev_bos is not None:
            events_15m.append(("BOS15", ev_bos))

        _, pos_sw, _, ev_sw = run_15m_sweep_replay(bars_15m, vol_ratios.get("15m_vols", []), mode="swing")
        positions["SWEEP15"] = pos_sw
        print(f"[{asset_tag}][SWEEP15] 15m {last_15m_ts} | Open: {pos_sw} | Event: {ev_sw}")
        if ev_sw is not None:
            events_15m.append(("SWEEP15", ev_sw))
    else:
        _, pos_bb, _, ev_bb = run_bb20_narrow_1h_replay(bars_1h, z_min=2.0, tp_mult=2.0)
        positions["BB20_NARROW"] = pos_bb
        print(f"[{asset_tag}][BB20_NARROW] 1H {last_1h_ts} | Open: {pos_bb} | Event: {ev_bb}")
        if ev_bb is not None:
            events_1h.append(("BB20_NARROW", ev_bb))

        _, pos_sw, _, ev_sw = run_15m_sweep_replay(bars_15m, vol_ratios.get("15m_vols", []), mode="pdh_pdl")
        positions["PDH_SWEEP15"] = pos_sw
        print(f"[{asset_tag}][PDH_SWEEP15] 15m {last_15m_ts} | Open: {pos_sw} | Event: {ev_sw}")
        if ev_sw is not None:
            events_15m.append(("PDH_SWEEP15", ev_sw))

    vr15 = vol_ratios.get("15m", 0.0)
    if len(bars_15m) >= 9 and vr15 >= 1.2:
        ts15, o15, _, _, c15 = bars_15m[-1]
        hi8 = max(x[2] for x in bars_15m[-9:-1])
        lo8 = min(x[3] for x in bars_15m[-9:-1])
        tier = "1.5x" if vr15 >= 1.5 else "1.2x"
        for tag, _ in STRATEGIES:
            dpos = positions.get(tag)
            if dpos is None or ts15 <= dpos["ts"] + dt.timedelta(hours=1):
                continue
            if reentry_sent is not None and (tag, dpos["ts"], tier) in reentry_sent:
                continue
            if (dpos["dir"] == 1 and c15 > hi8 and c15 > o15) or (dpos["dir"] == -1 and c15 < lo8 and c15 < o15):
                if reentry_sent is not None:
                    reentry_sent.add((tag, dpos["ts"], tier))
                    if tier == "1.5x":
                        reentry_sent.add((tag, dpos["ts"], "1.2x"))
                events_15m.append((tag, ("REENTRY", dpos, c15, 0.0, tier)))

    if send_alerts:
        if last_seen_1h is None or last_1h_ts > last_seen_1h:
            _dispatch_alerts(token, fut, opts, last_1h_ts, "1H", events_1h, positions, vol_ratio=vol_ratios.get("1H"), asset_tag=asset_tag, lot_mult=lot_mult, unit_lbl=unit_lbl, sym_lbl=sym_lbl)
        if last_seen_15m is None or last_15m_ts > last_seen_15m:
            _dispatch_alerts(token, fut, opts, last_15m_ts, "15m", events_15m, positions, vol_ratio=vol_ratios.get("15m"), asset_tag=asset_tag, lot_mult=lot_mult, unit_lbl=unit_lbl, sym_lbl=sym_lbl)
    return (last_1h_ts, last_15m_ts, positions, last_close)


def _check_live_mcx_sl(
    token: str,
    fut: dict,
    positions: dict[str, dict | None],
    sym_lbl: str,
    asset_tag: str,
    alerted: set[tuple[str, dt.datetime, str]],
) -> None:
    if not any(v is not None for v in positions.values()):
        return
    ltp, _, _ = fetch_quote(token, fut["instrument_key"])
    if ltp <= 0:
        return
    for tag, p in positions.items():
        if p is None:
            continue
        is_l = p["dir"] in ("long", 1)
        check_sl = p.get("hsl", p["sl"])
        hit_sl = (is_l and ltp <= check_sl) or (not is_l and ltp >= check_sl)
        hit_tp = p.get("tp") is not None and ((is_l and ltp >= p["tp"]) or (not is_l and ltp <= p["tp"]))
        if hit_sl and (tag, p["ts"], "sl") not in alerted:
            alerted.add((tag, p["ts"], "sl"))
            pnl_pts = (ltp - p["ent"]) if is_l else (p["ent"] - ltp)
            lot_mult = 5.0 if asset_tag == "SILVER" else 10.0
            log_mcx_trade({
                "timestamp": dt.datetime.now(IST).isoformat(timespec="seconds"),
                "asset": asset_tag,
                "strategy": tag,
                "tf": "live",
                "action": "LIVE_SL",
                "side": p["opt"],
                "fut_symbol": fut.get("trading_symbol", ""),
                "opt_symbol": "",
                "fut_price": round(float(ltp), 2),
                "sl": round(float(p["sl"]), 2),
                "hsl": round(float(p["hsl"]), 2) if p.get("hsl") is not None else "",
                "tp": round(float(p["tp"]), 2) if p.get("tp") is not None else "",
                "pnl_pts": round(float(pnl_pts), 2),
                "fut_pnl_rs": round(float(pnl_pts) * lot_mult, 0),
                "reason": "live_sl",
            })
            notify(
                f"[{asset_tag} LIVE SL][{tag}] {fut['trading_symbol']} ({p['opt']})",
                f"🚨 LIVE SL HIT ({tag} {p['opt']})\n"
                f"💰 {sym_lbl} Now: {ltp:.1f}  |  SL: {p['sl']:.1f}  |  Move: {pnl_pts:+.1f} pts",
            )
        elif hit_tp and (tag, p["ts"], "tp") not in alerted:
            alerted.add((tag, p["ts"], "tp"))
            pnl_pts = (ltp - p["ent"]) if is_l else (p["ent"] - ltp)
            lot_mult = 5.0 if asset_tag == "SILVER" else 10.0
            log_mcx_trade({
                "timestamp": dt.datetime.now(IST).isoformat(timespec="seconds"),
                "asset": asset_tag,
                "strategy": tag,
                "tf": "live",
                "action": "LIVE_TP",
                "side": p["opt"],
                "fut_symbol": fut.get("trading_symbol", ""),
                "opt_symbol": "",
                "fut_price": round(float(ltp), 2),
                "sl": round(float(p["sl"]), 2),
                "hsl": round(float(p["hsl"]), 2) if p.get("hsl") is not None else "",
                "tp": round(float(p["tp"]), 2) if p.get("tp") is not None else "",
                "pnl_pts": round(float(pnl_pts), 2),
                "fut_pnl_rs": round(float(pnl_pts) * lot_mult, 0),
                "reason": "live_tp",
            })
            notify(
                f"[{asset_tag} LIVE TP][{tag}] {fut['trading_symbol']} ({p['opt']})",
                f"🎯 LIVE TARGET HIT ({tag} {p['opt']})\n"
                f"💰 {sym_lbl} Now: {ltp:.1f}  |  Target: {p['tp']:.1f}  |  Move: {pnl_pts:+.1f} pts",
            )


def is_mcx_session(now: dt.datetime) -> bool:
    return now.weekday() < 5 and dt.time(8, 55) <= now.time() < dt.time(23, 10)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--test-run", action="store_true", help="Replay and print status without sending alerts")
    ap.add_argument("--loop", action="store_true", help="Run 15m/1H watcher loop up to 23:10 IST / 345 mins")
    args = ap.parse_args()

    now_init = dt.datetime.now(IST)
    if not args.test_run and not is_mcx_session(now_init):
        print(f"[SKIP] Outside MCX hours ({now_init.strftime('%a %Y-%m-%d %H:%M IST')}). Exiting.")
        return

    token = load_token()
    fut, opts = fetch_mcx_goldm()
    ag_fut, ag_opts = fetch_mcx_instrument("SILVERM")
    reentry_sent: set[tuple[str, dt.datetime, str]] = set()
    ag_reentry: set[tuple[str, dt.datetime, str]] = set()
    ag_1h, ag_15m, ag_pos, ag_c = eval_once(
        token, ag_fut, ag_opts, send_alerts=not args.test_run, reentry_sent=ag_reentry,
        asset_tag="SILVER", lot_mult=5.0, unit_lbl="SILVERM 5kg", sym_lbl="SILVERM",
    )
    seen_1h, seen_15m, positions, last_c = eval_once(
        token, fut, opts, send_alerts=not args.test_run, reentry_sent=reentry_sent
    )

    if args.test_run or not args.loop:
        return

    start_mono = time_mod.monotonic()
    last_hb = start_mono
    live_alerted: set[tuple[str, dt.datetime, str]] = set()
    ag_live_alerted: set[tuple[str, dt.datetime, str]] = set()
    notify(
        f"[MCX ALIVE] {fut['trading_symbol']} & {ag_fut['trading_symbol']} Started",
        f"✅ Time: {dt.datetime.now(IST).strftime('%Y-%m-%d %H:%M IST')}\n"
        f"💰 GOLDM ({seen_15m.strftime('%H:%M')}): {last_c:.1f} | SILVERM: {ag_c:.1f}\n"
        f"📌 GOLDM:\n{fmt_positions(positions)}\n📌 SILVERM:\n{fmt_positions(ag_pos)}",
    )

    while True:
        now = dt.datetime.now(IST)
        if not is_mcx_session(now) or (time_mod.monotonic() - start_mono) >= 345 * 60:
            notify(
                f"[MCX CLOSED] {fut['trading_symbol']} & {ag_fut['trading_symbol']} Done",
                f"🏁 Time: {now.strftime('%Y-%m-%d %H:%M IST')}\nSession finished cleanly.",
            )
            break
        secs = (15 - (now.minute % 15)) * 60 - now.second + 30
        if secs <= 0:
            secs += 900
        secs = min(secs, 1800)
        rem = secs
        while rem > 0:
            step = min(rem, 180)
            time_mod.sleep(step)
            rem -= step
            if rem > 0:
                try:
                    _check_live_mcx_sl(token, fut, positions, "GOLDM", "GOLD", live_alerted)
                    _check_live_mcx_sl(token, ag_fut, ag_pos, "SILVERM", "SILVER", ag_live_alerted)
                except Exception as e:
                    print(f"[WARN] Live MCX SL check error: {e}")
        try:
            cur_1h, cur_15m, positions, last_c = eval_once(
                token, fut, opts, send_alerts=True, last_seen_1h=seen_1h, last_seen_15m=seen_15m, reentry_sent=reentry_sent,
            )
            if cur_1h > seen_1h:
                seen_1h = cur_1h
            if cur_15m > seen_15m:
                seen_15m = cur_15m

            c_ag_1h, c_ag_15m, ag_pos, ag_c = eval_once(
                token, ag_fut, ag_opts, send_alerts=True, last_seen_1h=ag_1h, last_seen_15m=ag_15m, reentry_sent=ag_reentry,
                asset_tag="SILVER", lot_mult=5.0, unit_lbl="SILVERM 5kg", sym_lbl="SILVERM",
            )
            if c_ag_1h > ag_1h:
                ag_1h = c_ag_1h
            if c_ag_15m > ag_15m:
                ag_15m = c_ag_15m

            if (time_mod.monotonic() - last_hb) >= 5400:
                last_hb = time_mod.monotonic()
                notify(
                    f"[MCX HEARTBEAT] GOLDM & SILVERM",
                    f"💓 Time: {dt.datetime.now(IST).strftime('%H:%M IST')} | GOLDM: {last_c:.1f} | SILVERM: {ag_c:.1f}\n"
                    f"📌 GOLDM:\n{fmt_positions(positions)}\n📌 SILVERM:\n{fmt_positions(ag_pos)}",
                )
        except Exception as e:
            print(f"[WARN] MCX poll error: {e}")


if __name__ == "__main__":
    main()
