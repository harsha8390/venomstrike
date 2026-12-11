#!/usr/bin/env python3
"""Hourly MCX Gold 1H Donchian(20) + EMA(50) + 2.5x ATR(1H) Paper Trader.

- Auto-resolves front-month GOLDM Futures & nearest GOLDM ATM Option from Upstox MCX master.
- Replays last 25 days of 5m -> 1H bars deterministically (works statelessly in hourly cron).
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


def fetch_1h_bars(token: str, instrument_key: str, days_back: int = 25) -> list[tuple[dt.datetime, float, float, float, float]]:
    today = dt.datetime.now(IST).date()
    start = today - dt.timedelta(days=days_back)
    qk = urllib.parse.quote(instrument_key, safe="")
    hist = api_get(f"https://api.upstox.com/v3/historical-candle/{qk}/minutes/5/{today}/{start}", token).get("data", {}).get("candles", [])
    intra = api_get(f"https://api.upstox.com/v3/historical-candle/intraday/{qk}/minutes/5", token).get("data", {}).get("candles", [])
    seen = {}
    for row in hist + intra:
        ts = dt.datetime.fromisoformat(row[0]).astimezone(IST).replace(tzinfo=None)
        seen[ts] = (float(row[1]), float(row[2]), float(row[3]), float(row[4]))

    # Resample 5m -> 1H bars keyed by hour start
    hourly = {}
    for ts in sorted(seen):
        o, h, l, c = seen[ts]
        hk = ts.replace(minute=0, second=0, microsecond=0)
        if hk not in hourly:
            hourly[hk] = [o, h, l, c]
        else:
            hourly[hk][1] = max(hourly[hk][1], h)
            hourly[hk][2] = min(hourly[hk][2], l)
            hourly[hk][3] = c

    now_floor = dt.datetime.now(IST).replace(tzinfo=None, minute=0, second=0, microsecond=0)
    # Exclude current in-progress hour so we only act on completed 1H bars
    return [(hk, *hourly[hk]) for hk in sorted(hourly) if hk < now_floor]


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


def eval_once(token: str, fut: dict, opts: list[dict], send_alerts: bool = True) -> tuple[dt.datetime, dict | None, float]:
    bars = fetch_1h_bars(token, fut["instrument_key"], days_back=25)
    print(f"Loaded {len(bars)} 1H bars for {fut['trading_symbol']} ({bars[0][0]} -> {bars[-1][0]})")
    if len(bars) < 60:
        return (dt.datetime.now(IST).replace(tzinfo=None), None, 0.0)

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
        don_hi = max(highs[-20:]) if len(highs) >= 20 else None
        don_lo = min(lows[-20:]) if len(lows) >= 20 else None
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
                latest_event = ("ENTRY", pos, c, 0.0, "donchian_breakout")
        elif c < don_lo and c < ema50:
            pos = {"dir": "short", "opt": "PE", "ent": c, "sl": c + 1.5 * atr1h, "ext": l, "ts": hk}
            if hk == last_bar_ts:
                latest_event = ("ENTRY", pos, c, 0.0, "donchian_breakdown")

    print(f"Latest closed 1H bar: {last_bar_ts} | Open position: {pos} | Event: {latest_event}")
    if send_alerts and latest_event is not None:
        act, p_info, px, pnl_pts, reason = latest_event
        ltp, bid, ask = fetch_quote(token, fut["instrument_key"])
        opt_con = find_atm_option(opts, px, p_info["opt"])
        opt_line = ""
        if opt_con:
            oltp, obid, oask = fetch_quote(token, opt_con["instrument_key"])
            opt_line = f"\nOption to Buy: {opt_con['trading_symbol']} | LTP={oltp} Bid/Ask={obid}/{oask}"
        if act == "ENTRY":
            title = f"[GOLD {act}] {fut['trading_symbol']} ({p_info['dir'].upper()})"
            body = f"1H Close: {last_bar_ts}\nGOLDM: {px:.1f} (Live LTP={ltp})\nTrail SL: {p_info['sl']:.1f} (1.5x ATR1H SL / 2.5x ATR1H trail){opt_line}"
        else:
            title = f"[GOLD {act}] {fut['trading_symbol']} ({reason})"
            body = f"1H Bar: {last_bar_ts}\nExit: {px:.1f} | Pts: {pnl_pts:+.1f} (2 lots GOLDM=Rs{pnl_pts*20:+,.0f}, 2 lots GOLDTEN=Rs{pnl_pts*2:+,.0f}){opt_line}"
        print(f"{title}\n{body}")
        notify(title, body)
    return (last_bar_ts, pos, last_close)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--test-run", action="store_true", help="Replay and print status without sending alerts")
    ap.add_argument("--loop", action="store_true", help="Run hourly watcher loop up to 23:10 IST / 345 mins")
    args = ap.parse_args()

    token = load_token()
    fut, opts = fetch_mcx_goldm()
    last_bar_ts, pos, last_c = eval_once(token, fut, opts, send_alerts=not args.test_run)

    if args.test_run or not args.loop:
        return

    start_mono = time_mod.monotonic()
    last_hb = start_mono
    pos_txt = f"{pos['dir'].upper()} @ {pos['ent']:.1f} (SL {pos['sl']:.1f})" if pos else "None"
    notify(
        f"[GOLD ALIVE] {fut['trading_symbol']} Watcher Started",
        f"Time: {dt.datetime.now(IST).strftime('%Y-%m-%d %H:%M IST')}\n"
        f"Last 1H ({last_bar_ts.strftime('%H:%M')}): {last_c:.1f}\nOpen: {pos_txt}",
    )

    seen_bar = last_bar_ts
    while True:
        now = dt.datetime.now(IST)
        if now.time() >= dt.time(23, 10) or (time_mod.monotonic() - start_mono) >= 345 * 60:
            notify(
                f"[GOLD CLOSED] {fut['trading_symbol']} Watcher Done",
                f"Time: {now.strftime('%Y-%m-%d %H:%M IST')}\nFinished cleanly.",
            )
            break
        secs = (60 - now.minute) * 60 - now.second + 30
        if secs <= 0:
            secs += 3600
        time_mod.sleep(min(secs, 5400))
        try:
            cur_ts, pos, last_c = eval_once(token, fut, opts, send_alerts=True)
            if cur_ts > seen_bar:
                seen_bar = cur_ts
            if (time_mod.monotonic() - last_hb) >= 5400:
                last_hb = time_mod.monotonic()
                pos_txt = f"{pos['dir'].upper()} @ {pos['ent']:.1f} (SL {pos['sl']:.1f})" if pos else "None"
                notify(
                    f"[GOLD HEARTBEAT] {fut['trading_symbol']}",
                    f"Time: {dt.datetime.now(IST).strftime('%H:%M IST')} | Last 1H: {last_c:.1f}\nOpen: {pos_txt}",
                )
        except Exception as e:
            print(f"[WARN] Gold poll error: {e}")


if __name__ == "__main__":
    main()
