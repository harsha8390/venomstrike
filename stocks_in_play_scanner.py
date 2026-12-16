"""Live Morning 'Stocks in Play' Scanner (09:15 - 11:05 IST) for 50 Liquid NSE F&O Stocks.

Runs the 3 setups verified profitable in BOTH 2025 and 2026 (net of 0.127% MIS costs):
  1. GapUp2%_ORB15_Long    (2025 PF 1.95, 2026 PF 1.45, 2.0R target)
  2. GapDn2%_VWAP_Rev_Long (2025 PF 1.71, 2026 PF 1.45, 2.0R target)
  3. RVOL3x_ORB15_Long     (2025 PF 1.06, 2026 PF 1.57, 2.0R target)
"""
import argparse
import datetime as dt
import gzip
import json
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

from gold_paper_trade import api_get, load_token, notify

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

STOCKS_50 = [
    "HAL", "BEL", "DIXON", "TRENT", "ADANIENT", "VEDL", "PFC", "RECLTD", "INDIGO", "BHEL",
    "SAIL", "TATASTEEL", "JSWSTEEL", "HINDALCO", "COALINDIA", "ONGC", "BPCL", "IOC", "POWERGRID", "NTPC",
    "BAJFINANCE", "BAJAJFINSV", "SBIN", "AXISBANK", "ICICIBANK", "HDFCBANK", "KOTAKBANK", "INDUSINDBK", "PNB", "BANKBARODA",
    "CANBK", "RELIANCE", "INFY", "TCS", "WIPRO", "TECHM", "HCLTECH", "LTIM", "PERSISTENT", "COFORGE",
    "LT", "BHARTIARTL", "SUNPHARMA", "DRREDDY", "CIPLA", "DIVISLAB", "MARUTI", "M&M", "EICHERMOT", "TITAN",
]


def load_nse_instruments(symbols: list[str]) -> tuple[dict[str, str], dict[str, list[dict]]]:
    req = urllib.request.Request(
        "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz",
        headers={"User-Agent": "Mozilla/5.0"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(gzip.decompress(resp.read()).decode("utf-8"))
    target = set(symbols)
    eq_keys: dict[str, str] = {}
    ce_map: dict[str, list[dict]] = {}
    for row in data:
        seg = row.get("segment")
        tsym = row.get("trading_symbol")
        if seg == "NSE_EQ" and row.get("instrument_type") == "EQ" and tsym in target:
            eq_keys[tsym] = row["instrument_key"]
        elif seg == "NSE_FO" and row.get("instrument_type") == "CE":
            und = row.get("underlying_symbol")
            if und in target:
                exp_ms = row.get("expiry")
                if not exp_ms:
                    continue
                exp_dt = dt.datetime.fromtimestamp(exp_ms / 1000.0, tz=IST).date()
                ce_map.setdefault(und, []).append({
                    "key": row["instrument_key"],
                    "symbol": tsym,
                    "strike": float(row["strike_price"]),
                    "expiry": exp_dt,
                    "lot": int(row.get("lot_size") or 1),
                })
    return eq_keys, ce_map


def pick_atm_ce(ce_list: list[dict], spot: float, today: dt.date) -> dict | None:
    cands = [c for c in ce_list if c["expiry"] > today] or [c for c in ce_list if c["expiry"] >= today]
    if not cands:
        return None
    nearest_exp = min(c["expiry"] for c in cands)
    exp_cands = [c for c in cands if c["expiry"] == nearest_exp]
    return min(exp_cands, key=lambda c: abs(c["strike"] - spot))


def fetch_opt_quote(token: str, ikey: str) -> tuple[float, float, float]:
    qk = urllib.parse.quote(ikey, safe="")
    try:
        data = api_get(f"https://api.upstox.com/v2/market-quote/quotes?instrument_key={qk}", token).get("data", {})
        q = next(iter(data.values()), {}) if isinstance(data, dict) else {}
        ltp = float(q.get("last_price") or 0.0)
        depth = q.get("depth") or {}
        bid = float((depth.get("buy") or [{}])[0].get("price") or ltp)
        ask = float((depth.get("sell") or [{}])[0].get("price") or ltp)
        return ltp, bid, ask
    except Exception:
        return 0.0, 0.0, 0.0


def parse_candles(raw: list) -> list[tuple[dt.datetime, float, float, float, float, float]]:
    out = []
    for c in raw:
        ts = dt.datetime.fromisoformat(c[0]).astimezone(IST)
        mins = ts.hour * 60 + ts.minute
        if 555 <= mins <= 925:
            out.append((ts, float(c[1]), float(c[2]), float(c[3]), float(c[4]), float(c[5])))
    out.sort(key=lambda x: x[0])
    return out


def fetch_baseline(sym: str, ikey: str, token: str, today: dt.date) -> dict | None:
    qk = urllib.parse.quote(ikey, safe="")
    start = (today - dt.timedelta(days=25)).isoformat()
    end = (today - dt.timedelta(days=1)).isoformat()
    url = f"https://api.upstox.com/v3/historical-candle/{qk}/minutes/5/{end}/{start}"
    bars = parse_candles(api_get(url, token).get("data", {}).get("candles", []))
    if len(bars) < 100:
        return None

    by_day: dict[dt.date, list] = {}
    for b in bars:
        by_day.setdefault(b[0].date(), []).append(b)
    days = sorted(by_day.keys())[-10:]
    if len(days) < 5:
        return None

    prev_close = by_day[days[-1]][-1][4]
    # Average cumulative volume at bar index k (0..25)
    vol_by_k: dict[int, list[float]] = {}
    for d in days:
        cv = 0.0
        for k, b in enumerate(by_day[d][:25]):
            cv += b[5]
            vol_by_k.setdefault(k, []).append(cv)
    avg_cv = {k: (sum(vs) / len(vs)) for k, vs in vol_by_k.items() if vs}

    # Simple ATR14 on recent 5m bars
    trs = []
    for idx in range(1, len(bars)):
        _, _, h, l, _ = bars[idx][:5]
        pc = bars[idx - 1][4]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    atr14 = sum(trs[-14:]) / max(1, len(trs[-14:]))
    return {"sym": sym, "key": ikey, "prev_close": prev_close, "avg_cv": avg_cv, "atr": atr14}


def scan_stock_today(info: dict, token: str, today: dt.date) -> list[dict]:
    qk = urllib.parse.quote(info["key"], safe="")
    url = f"https://api.upstox.com/v3/historical-candle/intraday/{qk}/minutes/5"
    bars = [b for b in parse_candles(api_get(url, token).get("data", {}).get("candles", [])) if b[0].date() == today]
    # Use only completed 5m bars (exclude currently forming bar if within its 5m window)
    now = dt.datetime.now(IST)
    bars = [b for b in bars if b[0] + dt.timedelta(minutes=5) <= now]
    if len(bars) < 2:
        return []

    gap_pct = (bars[0][1] / info["prev_close"] - 1.0) * 100.0
    or15_h = max(b[2] for b in bars[:3]) if len(bars) >= 3 else None
    or15_l = min(b[3] for b in bars[:3]) if len(bars) >= 3 else None

    cv = 0.0
    tp_vol = 0.0
    lod = bars[0][3]
    vwaps = []
    for b in bars:
        _, _, h, l, c, v = b
        lod = min(lod, l)
        w = v if v > 0 else 1.0
        tp_vol += ((h + l + c) / 3.0) * w
        cv += w
        vwaps.append(tp_vol / cv)

    k = len(bars) - 1
    ts, o, h, l, c, _ = bars[-1]
    pc = bars[-2][4]
    vwap = vwaps[-1]
    p_vwap = vwaps[-2]
    avg_v = info["avg_cv"].get(k)
    rvol = (sum(b[5] for b in bars) / avg_v) if (avg_v and avg_v > 0) else 0.0
    mins = ts.hour * 60 + ts.minute

    hits = []
    # 1. GapUp2%_ORB15_Long (09:30 - 10:30)
    if or15_h is not None and k >= 3 and mins <= 630 and gap_pct >= 2.0 and c > or15_h and pc <= or15_h:
        sl = 0.5 * (or15_h + or15_l)
        if c > sl and (c - sl) / c >= 0.0025:
            hits.append({"strat": "GapUp2%_ORB15_Long", "pf": "1.65 (2025: 1.95 | 2026: 1.45)", "gap": gap_pct, "rvol": rvol, "entry": c, "sl": sl, "ts": ts})

    # 2. GapDn2%_VWAP_Rev_Long (09:20 - 10:30)
    if k >= 1 and mins <= 630 and gap_pct <= -2.0 and c > o and c > vwap and pc <= p_vwap:
        sl = lod - 0.1 * info["atr"]
        if c > sl and (c - sl) / c >= 0.0025:
            hits.append({"strat": "GapDn2%_VWAP_Rev_Long", "pf": "1.52 (2025: 1.71 | 2026: 1.45)", "gap": gap_pct, "rvol": rvol, "entry": c, "sl": sl, "ts": ts})

    # 3. RVOL3x_ORB15_Long (09:30 - 11:00)
    if or15_h is not None and k >= 3 and mins <= 660 and rvol >= 3.0 and c > or15_h and pc <= or15_h and c > vwap:
        sl = 0.5 * (or15_h + or15_l)
        if c > sl and (c - sl) / c >= 0.0025:
            hits.append({"strat": "RVOL3x_ORB15_Long", "pf": "1.31 (2025: 1.06 | 2026: 1.57)", "gap": gap_pct, "rvol": rvol, "entry": c, "sl": sl, "ts": ts})

    return hits


def format_alert(sym: str, hit: dict, opt_info: dict | None = None, capital: float = 20000.0) -> tuple[str, str]:
    e, sl = hit["entry"], hit["sl"]
    r = e - sl
    tgt = e + 2.0 * r
    sl_pct = r / e * 100.0
    # 5x MIS sizing: max notional = 5 * capital, max 1R risk = 2.5% of capital (Rs 500 on Rs 20k)
    max_qty_margin = int((capital * 5.0 * 0.95) // e)
    max_qty_risk = int((capital * 0.025) // r) if r > 0 else 1
    qty = max(1, min(max_qty_margin, max_qty_risk))
    risk_rs = qty * r
    tgt_rs = qty * 2.0 * r

    opt_block = ""
    if opt_info:
        ltp, bid, ask = opt_info["ltp"], opt_info["bid"], opt_info["ask"]
        ref = ask if ask > 0 else ltp
        if ref > 0:
            delta = 0.50
            opt_sl = max(0.5, ref - r * delta)
            opt_tgt = ref + 2.0 * r * delta
            lot_cost = ref * opt_info["lot"]
            spread_pct = ((ask - bid) / ref * 100.0) if (ask > 0 and bid > 0) else 0.0
            warn = ""
            if lot_cost > capital:
                warn = f" ⚠️ (>₹{capital:.0f} cap)"
            elif spread_pct > 3.0:
                warn = f" ⚠️ Wide spread ({spread_pct:.1f}%)"
            opt_block = (
                f"\n📞 ATM Call: {opt_info['symbol']}  (Lot: {opt_info['lot']} | 1-Lot ~₹{lot_cost:.0f}{warn})\n"
                f"💵 Opt Ask: {ask:.2f} (LTP: {ltp:.2f} | Bid: {bid:.2f})\n"
                f"🎯 Opt Target: ~{opt_tgt:.2f}   |   🛑 Opt SL: ~{opt_sl:.2f}  [delta ~0.50]\n"
            )
        else:
            opt_block = f"\n📞 ATM Call: {opt_info['symbol']}  (Lot: {opt_info['lot']} — quote N/A)\n"

    title = f"[STOCK IN PLAY] BUY {sym} ({hit['strat']})"
    body = (
        f"🟢 BUY EQUITY MIS / CE  |  {sym}\n"
        f"📊 Setup: {hit['strat']}\n"
        f"📈 2yr Edge: PF {hit['pf']}\n\n"
        f"💵 Spot Entry ~: {e:.2f}   |   🛑 Spot SL: {sl:.2f} (-{sl_pct:.2f}%)\n"
        f"🎯 Spot Target (2.0R): {tgt:.2f} (+{2*sl_pct:.2f}%)\n"
        f"📦 MIS Qty (₹20k 5x): {qty} sh  (Risk ~₹{risk_rs:.0f} | Tgt ~₹{tgt_rs:.0f})"
        f"{opt_block}\n"
        f"⚡ Gap: {hit['gap']:+.2f}%  |  RVOL: {hit['rvol']:.1f}x  |  🕒 {hit['ts'].strftime('%H:%M')} IST"
    )
    return title, body


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="Run one scan pass and exit")
    args = ap.parse_args()

    token = load_token()
    today = dt.datetime.now(IST).date()
    keys, ce_map = load_nse_instruments(STOCKS_50)
    print(f"[INIT] Resolved {len(keys)}/{len(STOCKS_50)} F&O stocks ({len(ce_map)} with CE chains)", flush=True)

    baselines: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {ex.submit(fetch_baseline, sym, ikey, token, today): sym for sym, ikey in keys.items()}
        for fut in as_completed(futs):
            try:
                res = fut.result()
                if res:
                    baselines[res["sym"]] = res
            except Exception as e:
                print(f"[WARN] baseline {futs[fut]}: {e}", flush=True)
    print(f"[INIT] Loaded 10-day volume/prev_close baselines for {len(baselines)} stocks", flush=True)

    alerted: set[tuple[str, str]] = set()
    hb_sent = False

    while True:
        now = dt.datetime.now(IST)
        if not args.once and now.time() < dt.time(9, 20):
            time.sleep(10)
            continue
        if not args.once and now.time() > dt.time(11, 5):
            print("[DONE] 11:05 IST window closed.", flush=True)
            break

        with ThreadPoolExecutor(max_workers=6) as ex:
            futs = {ex.submit(scan_stock_today, info, token, today): sym for sym, info in baselines.items()}
            for fut in as_completed(futs):
                sym = futs[fut]
                try:
                    for hit in fut.result():
                        k_id = (sym, hit["strat"])
                        if k_id not in alerted:
                            alerted.add(k_id)
                            opt_info = None
                            con = pick_atm_ce(ce_map.get(sym, []), hit["entry"], today)
                            if con:
                                ltp, bid, ask = fetch_opt_quote(token, con["key"])
                                opt_info = {**con, "ltp": ltp, "bid": bid, "ask": ask}
                            title, body = format_alert(sym, hit, opt_info)
                            print(f"\n{title}\n{body}", flush=True)
                            notify(title, body)
                except Exception as e:
                    print(f"[WARN] scan {sym}: {e}", flush=True)

        if not hb_sent and not args.once:
            hb_sent = True
            notify("[HEARTBEAT] Stocks-in-Play Scanner Active", f"Monitoring {len(baselines)} NSE F&O stocks (09:20-11:05 IST) for Gap>=2% & RVOL>=3x.")

        if args.once:
            break

        # Sleep until next 5m candle close + 6s
        nxt_min = ((now.minute // 5) + 1) * 5
        nxt = now.replace(minute=0, second=6, microsecond=0) + dt.timedelta(minutes=nxt_min)
        time.sleep(max(5.0, (nxt - dt.datetime.now(IST)).total_seconds()))


if __name__ == "__main__":
    main()
