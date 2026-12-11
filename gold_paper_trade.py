#!/usr/bin/env python3
"""Hourly MCX Gold 1H Donchian(10 & 20) + EMA(50) + 2.5x ATR(1H) Paper Trader.

- Auto-resolves front-month GOLDM Futures & nearest GOLDM ATM Option from Upstox MCX master.
- Replays last 25 days of 5m -> 1H bars deterministically for both Donchian(10) and Donchian(20).
- Sends Telegram + ntfy alerts whenever the latest closed 1H bar triggers an ENTRY or EXIT.
"""
import argparse
import datetime as dt
import gzip
import json
import os
import sys
import time as time_mod
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
HERE = os.path.dirname(os.path.abspath(__file__))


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


def notify(title: str, body: str) -> None:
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
            payload = urllib.parse.urlencode({"chat_id": tg_chat, "text": f"{title}\n{body}"}).encode("utf-8")
            urllib.request.urlopen(f"https://api.telegram.org/bot{tg_tok}/sendMessage", data=payload, timeout=10)
        except Exception as e:
            print(f"[WARN] Telegram failed: {e}")


def fetch_mcx_goldm() -> tuple[dict, list[dict]]:
    req = urllib.request.Request(
        "https://assets.upstox.com/market-quote/instruments/exchange/MCX.json.gz",
        headers={"User-Agent": "Mozilla/5.0"},
    )
    with urllib.request.urlopen(req, timeout=25) as r:
        data = json.loads(gzip.decompress(r.read()))
    now_ms = int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000)
    futs = [
        x for x in data
        if (x.get("name") == "GOLDM" or str(x.get("trading_symbol", "")).startswith("GOLDM "))
        and x.get("instrument_type") == "FUT" and int(x.get("expiry", 0)) > now_ms
    ]
    futs.sort(key=lambda x: int(x.get("expiry", 0)))
    opts = [
        x for x in data
        if (x.get("name") == "GOLDM" or str(x.get("trading_symbol", "")).startswith("GOLDM "))
        and x.get("instrument_type") in ("CE", "PE") and int(x.get("expiry", 0)) > now_ms
    ]
    return futs[0], opts


def fetch_bars(
    token: str, instrument_key: str, days_back: int = 25
) -> tuple[list[tuple[dt.datetime, float, float, float, float]], list[tuple[dt.datetime, float, float, float, float]]]:
    today = dt.datetime.now(IST).date()
    start = today - dt.timedelta(days=days_back)
    qk = urllib.parse.quote(instrument_key, safe="")
    hist = api_get(f"https://api.upstox.com/v3/historical-candle/{qk}/minutes/5/{today}/{start}", token).get("data", {}).get("candles", [])
    intra = api_get(f"https://api.upstox.com/v3/historical-candle/intraday/{qk}/minutes/5", token).get("data", {}).get("candles", [])
    seen = {}
    for row in hist + intra:
        ts = dt.datetime.fromisoformat(row[0]).astimezone(IST).replace(tzinfo=None)
        seen[ts] = (float(row[1]), float(row[2]), float(row[3]), float(row[4]))

    now_ist = dt.datetime.now(IST).replace(tzinfo=None)
    now_1h_floor = now_ist.replace(minute=0, second=0, microsecond=0)
    now_15m_floor = now_ist.replace(minute=(now_ist.minute // 15) * 15, second=0, microsecond=0)

    hourly, b15 = {}, {}
    for ts in sorted(seen):
        o, h, l, c = seen[ts]
        for bucket_map, key in (
            (hourly, ts.replace(minute=0, second=0, microsecond=0)),
            (b15, ts.replace(minute=(ts.minute // 15) * 15, second=0, microsecond=0)),
        ):
            if key not in bucket_map:
                bucket_map[key] = [o, h, l, c]
            else:
                bucket_map[key][1] = max(bucket_map[key][1], h)
                bucket_map[key][2] = min(bucket_map[key][2], l)
                bucket_map[key][3] = c

    bars_1h = [(k, *hourly[k]) for k in sorted(hourly) if k < now_1h_floor]
    bars_15m = [(k, *b15[k]) for k in sorted(b15) if k < now_15m_floor]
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
    bars: list[tuple[dt.datetime, float, float, float, float]], don_period: int
) -> tuple[dt.datetime, dict | None, float, tuple | None]:
    ema50 = atr1h = prev_c = None
    highs, lows = [], []
    pos = None
    latest_event = None
    last_bar_ts = bars[-1][0]
    last_close = bars[-1][4]

    for hk, o, h, l, c in bars:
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
                    latest_event = ("EXIT", pos, pos["sl"], pnl_pts, "trail_sl")
                pos = None; continue
            tr_sl = (pos["ext"] - 2.5 * atr1h) if is_l else (pos["ext"] + 2.5 * atr1h)
            pos["sl"] = max(pos["sl"], tr_sl) if is_l else min(pos["sl"], tr_sl)
            continue

        if c > don_hi and c > ema50:
            pos = {"dir": "long", "opt": "CE", "ent": c, "sl": c - 1.5 * atr1h, "ext": h, "ts": hk}
            if hk == last_bar_ts:
                latest_event = ("ENTRY", pos, c, 0.0, f"donchian{don_period}_breakout")
        elif c < don_lo and c < ema50:
            pos = {"dir": "short", "opt": "PE", "ent": c, "sl": c + 1.5 * atr1h, "ext": l, "ts": hk}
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
            elif ts.time() >= dt.time(23, 0):
                pnl_pts = (c - pos["ent"]) if is_l else (pos["ent"] - c)
                if ts == last_bar_ts:
                    latest_event = ("EXIT", pos, c, pnl_pts, "eod")
                pos = None
            prev_c = c; k_day += 1
            continue

        if (
            hi_lvl is not None and prev_c is not None and atr15 is not None
            and k_day > 0 and not traded_today and ts.time() < dt.time(22, 45)
        ):
            if c > hi_lvl and prev_c <= hi_lvl:
                sl = min(low3) - 0.2 * atr15
                pos = {"dir": "long", "opt": "CE", "ent": c, "sl": sl, "ts": ts}
                traded_today = True
                if ts == last_bar_ts:
                    latest_event = ("ENTRY", pos, c, 0.0, f"{mode}_breakout")
            elif c < lo_lvl and prev_c >= lo_lvl:
                sl = max(high3) + 0.2 * atr15
                pos = {"dir": "short", "opt": "PE", "ent": c, "sl": sl, "ts": ts}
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


def fmt_positions(positions: dict[str, dict | None]) -> str:
    parts = []
    for tag, pos in positions.items():
        if pos:
            parts.append(f"{tag}: {pos['dir'].upper()} @ {pos['ent']:.1f} (SL {pos['sl']:.1f})")
        else:
            parts.append(f"{tag}: None")
    return " | ".join(parts)


def _dispatch_alerts(
    token: str, fut: dict, opts: list[dict], bar_ts: dt.datetime, tf_label: str, events: list[tuple[str, tuple]]
) -> None:
    if not events:
        return
    ltp, _, _ = fetch_quote(token, fut["instrument_key"])
    opt_cache: dict[str, str] = {}
    for tag, latest_event in events:
        act, p_info, px, pnl_pts, reason = latest_event
        opt_type = p_info["opt"]
        if opt_type not in opt_cache:
            opt_con = find_atm_option(opts, px, opt_type)
            if opt_con:
                oltp, obid, oask = fetch_quote(token, opt_con["instrument_key"])
                opt_cache[opt_type] = f"\nOption to Buy: {opt_con['trading_symbol']} | LTP={oltp} Bid/Ask={obid}/{oask}"
            else:
                opt_cache[opt_type] = ""
        opt_line = opt_cache[opt_type]
        if act == "ENTRY":
            if tf_label == "1H":
                sl_desc = "1.5x ATR1H SL / 2.5x ATR1H trail"
            elif "tp" in p_info:
                sl_desc = f"Target: {p_info['tp']:.1f} (2R) | EOD 23:10"
            else:
                sl_desc = "low3/high3 +- 0.2x ATR15 / EOD 23:10"
            title = f"[GOLD {act}][{tag}] {fut['trading_symbol']} ({p_info['dir'].upper()})"
            body = f"{tf_label} Close: {bar_ts}\nGOLDM: {px:.1f} (Live LTP={ltp})\nSL: {p_info['sl']:.1f} ({sl_desc}){opt_line}"
        else:
            title = f"[GOLD {act}][{tag}] {fut['trading_symbol']} ({reason})"
            body = f"{tf_label} Bar: {bar_ts}\nExit: {px:.1f} | Pts: {pnl_pts:+.1f} (2 lots GOLDM=Rs{pnl_pts*20:+,.0f}, 2 lots GOLDTEN=Rs{pnl_pts*2:+,.0f}){opt_line}"
        print(f"{title}\n{body}")
        notify(title, body)


def eval_once(
    token: str,
    fut: dict,
    opts: list[dict],
    send_alerts: bool = True,
    last_seen_1h: dt.datetime | None = None,
    last_seen_15m: dt.datetime | None = None,
) -> tuple[dt.datetime, dt.datetime, dict[str, dict | None], float]:
    bars_1h, bars_15m = fetch_bars(token, fut["instrument_key"], days_back=25)
    print(f"Loaded {len(bars_1h)} 1H & {len(bars_15m)} 15m bars for {fut['trading_symbol']} (1H -> {bars_1h[-1][0]}, 15m -> {bars_15m[-1][0]})")
    if len(bars_1h) < 60 or len(bars_15m) < 60:
        now_t = dt.datetime.now(IST).replace(tzinfo=None)
        return (now_t, now_t, {}, 0.0)

    last_1h_ts = bars_1h[-1][0]
    last_15m_ts = bars_15m[-1][0]
    last_close = bars_15m[-1][4]
    positions: dict[str, dict | None] = {}
    events_1h: list[tuple[str, tuple]] = []
    events_15m: list[tuple[str, tuple]] = []

    for tag, don_period in STRATEGIES:
        _, pos, _, ev = run_donchian_replay(bars_1h, don_period)
        positions[tag] = pos
        print(f"[{tag}] 1H {last_1h_ts} | Open: {pos} | Event: {ev}")
        if ev is not None:
            events_1h.append((tag, ev))

    for tag, mode in [("PDH15", "pdh"), ("PIV15", "pivot")]:
        _, pos, _, ev = run_15m_level_replay(bars_15m, mode)
        positions[tag] = pos
        print(f"[{tag}] 15m {last_15m_ts} | Open: {pos} | Event: {ev}")
        if ev is not None:
            events_15m.append((tag, ev))

    _, pos_bos, _, ev_bos = run_15m_bos_replay(bars_15m)
    positions["BOS15"] = pos_bos
    print(f"[BOS15] 15m {last_15m_ts} | Open: {pos_bos} | Event: {ev_bos}")
    if ev_bos is not None:
        events_15m.append(("BOS15", ev_bos))

    if send_alerts:
        if last_seen_1h is None or last_1h_ts > last_seen_1h:
            _dispatch_alerts(token, fut, opts, last_1h_ts, "1H", events_1h)
        if last_seen_15m is None or last_15m_ts > last_seen_15m:
            _dispatch_alerts(token, fut, opts, last_15m_ts, "15m", events_15m)
    return (last_1h_ts, last_15m_ts, positions, last_close)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--test-run", action="store_true", help="Replay and print status without sending alerts")
    ap.add_argument("--loop", action="store_true", help="Run 15m/1H watcher loop up to 23:10 IST / 345 mins")
    args = ap.parse_args()

    token = load_token()
    fut, opts = fetch_mcx_goldm()
    seen_1h, seen_15m, positions, last_c = eval_once(token, fut, opts, send_alerts=not args.test_run)

    if args.test_run or not args.loop:
        return

    start_mono = time_mod.monotonic()
    last_hb = start_mono
    notify(
        f"[GOLD ALIVE] {fut['trading_symbol']} Watcher Started (DON10+DON20 + PDH15+PIV15+BOS15)",
        f"Time: {dt.datetime.now(IST).strftime('%Y-%m-%d %H:%M IST')}\n"
        f"Last 15m ({seen_15m.strftime('%H:%M')}): {last_c:.1f}\nOpen: {fmt_positions(positions)}",
    )

    while True:
        now = dt.datetime.now(IST)
        if now.time() >= dt.time(23, 10) or (time_mod.monotonic() - start_mono) >= 345 * 60:
            notify(
                f"[GOLD CLOSED] {fut['trading_symbol']} Watcher Done",
                f"Time: {now.strftime('%Y-%m-%d %H:%M IST')}\nFinished cleanly.",
            )
            break
        secs = (15 - (now.minute % 15)) * 60 - now.second + 30
        if secs <= 0:
            secs += 900
        time_mod.sleep(min(secs, 1800))
        try:
            cur_1h, cur_15m, positions, last_c = eval_once(
                token, fut, opts, send_alerts=True, last_seen_1h=seen_1h, last_seen_15m=seen_15m
            )
            if cur_1h > seen_1h:
                seen_1h = cur_1h
            if cur_15m > seen_15m:
                seen_15m = cur_15m
            if (time_mod.monotonic() - last_hb) >= 5400:
                last_hb = time_mod.monotonic()
                notify(
                    f"[GOLD HEARTBEAT] {fut['trading_symbol']}",
                    f"Time: {dt.datetime.now(IST).strftime('%H:%M IST')} | Last 15m: {last_c:.1f}\nOpen: {fmt_positions(positions)}",
                )
        except Exception as e:
            print(f"[WARN] Gold poll error: {e}")


if __name__ == "__main__":
    main()
