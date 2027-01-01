"""Live Morning 'Stocks in Play' Scanner (09:15 - 11:05 IST) for ALL NSE F&O Stocks (~218).

Runs the 3 setups verified profitable in BOTH 2025 and 2026 (net of 0.127% MIS costs):
  1. GapUp2%_ORB5_Long     (2025 PF 2.18, 2026 PF 1.53, 2.0R target)
  2. GapDn2%_VWAP_Rev_Long (2025 PF 1.71, 2026 PF 1.45, 2.0R target)
  3. RVOL3x_ORB5_Long      (2025 PF 1.04, 2026 PF 1.53, 2.0R target)
"""
import argparse
import datetime as dt
import gzip
import json
import sys
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

from gold_paper_trade import api_get, load_token, notify

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
_RATE_LOCK = threading.Lock()
_LAST_REQ = 0.0

# Default high-liquidity universe: NIFTY 50 constituents + DLF (4x faster startup than 218 F&O stocks)
NIFTY50_PLUS_DLF = [
    "ADANIENT", "ADANIPORTS", "APOLLOHOSP", "ASIANPAINT", "AXISBANK",
    "BAJAJ-AUTO", "BAJFINANCE", "BAJAJFINSV", "BEL", "BHARTIARTL",
    "BPCL", "BRITANNIA", "CIPLA", "COALINDIA", "DRREDDY",
    "EICHERMOT", "ETERNAL", "GRASIM", "HCLTECH", "HDFCBANK",
    "HDFCLIFE", "HEROMOTOCO", "HINDALCO", "HINDUNILVR", "ICICIBANK",
    "INDUSINDBK", "INFY", "ITC", "JIOFIN", "JSWSTEEL",
    "KOTAKBANK", "LT", "M&M", "MARUTI", "NESTLEIND",
    "NTPC", "ONGC", "POWERGRID", "RELIANCE", "SBILIFE",
    "SBIN", "SHRIRAMFIN", "SUNPHARMA", "TATACONSUM", "TATAMOTORS",
    "TATASTEEL", "TCS", "TECHM", "TITAN", "TRENT",
    "ULTRACEMCO", "WIPRO", "DLF",
]


def api_get_safe(url: str, token: str, retries: int = 4) -> dict:
    global _LAST_REQ
    for attempt in range(retries):
        with _RATE_LOCK:
            wait = 0.40 - (time.monotonic() - _LAST_REQ)
            if wait > 0:
                time.sleep(wait)
            _LAST_REQ = time.monotonic()
        try:
            return api_get(url, token)
        except Exception:
            if attempt == retries - 1:
                raise
            time.sleep(5.0 * (attempt + 1))
    return {}


def load_nse_instruments(symbols: list[str] | None = None) -> tuple[dict[str, str], dict[str, list[dict]]]:
    req = urllib.request.Request(
        "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz",
        headers={"User-Agent": "Mozilla/5.0"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(gzip.decompress(resp.read()).decode("utf-8"))
    target = set(symbols) if symbols else None
    all_eq: dict[str, str] = {}
    ce_map: dict[str, list[dict]] = {}
    for row in data:
        seg = row.get("segment")
        tsym = row.get("trading_symbol")
        if seg == "NSE_EQ" and row.get("instrument_type") == "EQ" and tsym:
            all_eq[tsym] = row["instrument_key"]
        elif seg == "NSE_FO" and row.get("instrument_type") == "CE":
            und = row.get("underlying_symbol")
            if und and (target is None or und in target):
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
    eq_keys = {u: all_eq[u] for u in sorted(ce_map) if u in all_eq}
    ce_map = {u: ce_map[u] for u in eq_keys}
    return eq_keys, ce_map


def pick_atm_ce(ce_list: list[dict], spot: float, today: dt.date) -> dict | None:
    cands = [c for c in ce_list if c["expiry"] > today] or [c for c in ce_list if c["expiry"] >= today]
    if not cands:
        return None
    nearest_exp = min(c["expiry"] for c in cands)
    exp_cands = [c for c in cands if c["expiry"] == nearest_exp]
    return min(exp_cands, key=lambda c: abs(c["strike"] - spot))


def fetch_opt_quote(token: str, ikey: str) -> tuple[float, float, float]:
    ltp, bid, ask, _, _ = fetch_opt_quote_full(token, ikey)
    return ltp, bid, ask


def fetch_opt_quote_full(token: str, ikey: str) -> tuple[float, float, float, float, float]:
    """Return (ltp, bid, ask, volume, oi). Uses 0.0 for missing depth prices (never spoofs ltp as bid/ask)."""
    qk = urllib.parse.quote(ikey, safe="")
    try:
        data = api_get(f"https://api.upstox.com/v2/market-quote/quotes?instrument_key={qk}", token).get("data", {})
        q = next(iter(data.values()), {}) if isinstance(data, dict) else {}
        ltp = float(q.get("last_price") or 0.0)
        depth = q.get("depth") or {}
        buy0 = (depth.get("buy") or [{}])[0]
        sell0 = (depth.get("sell") or [{}])[0]
        bid = float(buy0.get("price") or 0.0)
        ask = float(sell0.get("price") or 0.0)
        vol = float(q.get("volume") or 0.0)
        oi = float(q.get("oi") or 0.0)
        return ltp, bid, ask, vol, oi
    except Exception:
        return 0.0, 0.0, 0.0, 0.0, 0.0


def is_option_liquid(ltp: float, bid: float, ask: float, oi: float, max_spread_pct: float = 5.0) -> tuple[bool, str]:
    """Hard liquidity gate to prevent illiquid/stale option alerts (e.g. AMBUJACEM LTP=0, Vol=0, OI=0)."""
    if ltp <= 0:
        return False, "LTP=0"
    if bid <= 0 or ask <= 0:
        return False, f"No Bid/Ask ({bid:.2f}/{ask:.2f})"
    if ask < bid:
        return False, f"Crossed ({bid:.2f}/{ask:.2f})"
    if oi <= 0:
        return False, "OI=0"
    mid = 0.5 * (bid + ask)
    spread_pct = (ask - bid) / mid * 100.0 if mid > 0 else 999.0
    if spread_pct > max_spread_pct:
        return False, f"Spread {spread_pct:.1f}% > {max_spread_pct:.0f}%"
    return True, f"Spread {spread_pct:.1f}%"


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
    bars = parse_candles(api_get_safe(url, token).get("data", {}).get("candles", []))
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


def batch_prefilter(baselines: dict[str, dict], token: str, now: dt.datetime) -> list[str]:
    """Use 3 batch quote calls to find which of the 218 F&O stocks have |Gap|>=1.8% or RVOL>=2.2x."""
    syms = list(baselines.keys())
    k_est = max(0, min(22, (now.hour * 60 + now.minute - 555) // 5))
    candidates = []
    for i in range(0, len(syms), 80):
        chunk = syms[i:i + 80]
        iks = ",".join(urllib.parse.quote(baselines[s]["key"], safe="") for s in chunk)
        try:
            data = api_get_safe(f"https://api.upstox.com/v2/market-quote/quotes?instrument_key={iks}", token).get("data", {})
        except Exception:
            candidates.extend(chunk)
            continue
        by_tok = {v.get("instrument_token"): v for v in data.values() if isinstance(v, dict)}
        for s in chunk:
            info = baselines[s]
            q = by_tok.get(info["key"]) or data.get(f"NSE_EQ:{s}") or {}
            op = float((q.get("ohlc") or {}).get("open") or 0.0)
            vol = float(q.get("volume") or 0.0)
            if op <= 0:
                continue
            gap_pct = (op / info["prev_close"] - 1.0) * 100.0
            avg_v = info["avg_cv"].get(k_est) or 0.0
            rvol = (vol / avg_v) if avg_v > 0 else 0.0
            if abs(gap_pct) >= 1.8 or rvol >= 2.2:
                candidates.append(s)
    return candidates


def scan_stock_today(info: dict, token: str, today: dt.date) -> list[dict]:
    qk = urllib.parse.quote(info["key"], safe="")
    url = f"https://api.upstox.com/v3/historical-candle/intraday/{qk}/minutes/5"
    bars = [b for b in parse_candles(api_get_safe(url, token).get("data", {}).get("candles", [])) if b[0].date() == today]
    # Use only completed 5m bars (exclude currently forming bar if within its 5m window)
    now = dt.datetime.now(IST)
    bars = [b for b in bars if b[0] + dt.timedelta(minutes=5) <= now]
    if len(bars) < 2:
        return []

    gap_pct = (bars[0][1] / info["prev_close"] - 1.0) * 100.0
    or5_h, or5_l = bars[0][2], bars[0][3]
    or15_h = max(b[2] for b in bars[:3]) if len(bars) >= 3 else None
    or15_l = min(b[3] for b in bars[:3]) if len(bars) >= 3 else None

    cv = 0.0
    tp_vol = 0.0
    lod = bars[0][3]
    hod = bars[0][2]
    vwaps = []
    for b in bars:
        _, _, h, l, c, v = b
        lod = min(lod, l)
        hod = max(hod, h)
        w = v if v > 0 else 1.0
        tp_vol += ((h + l + c) / 3.0) * w
        cv += w
        vwaps.append(tp_vol / cv)

    k = len(bars) - 1
    ts, o, h, l, c, cur_vol = bars[-1]
    pc = bars[-2][4]
    vwap = vwaps[-1]
    p_vwap = vwaps[-2]
    avg_v = info["avg_cv"].get(k)
    rvol = (sum(b[5] for b in bars) / avg_v) if (avg_v and avg_v > 0) else 0.0
    prev_vols = [b[5] for b in bars[max(0, k - 3):k]]
    avg_prev3_v = (sum(prev_vols) / len(prev_vols)) if prev_vols else 0.0
    vol_alive = (avg_prev3_v > 0 and cur_vol >= 0.50 * avg_prev3_v)
    mins = ts.hour * 60 + ts.minute

    hits = []
    # 1. GapUp2% (ORB5 primary, ORB15 fallback, EARLY window 09:20 - 09:35 IST)
    # 60d 56-stock check: 09:20-09:35 PF 1.92 (66.7% WR) vs 09:40-10:15 PF 0.15 (16.7% WR)
    if k >= 1 and mins <= 575 and gap_pct >= 2.0 and c > or5_h and pc <= or5_h and (c - or5_h) / or5_h <= 0.01:
        sl = 0.5 * (or5_h + or5_l)
        if c > sl and (c - sl) / c >= 0.0025:
            hits.append({"strat": "GapUp2%_ORB5_Long", "pf": "1.80 (25:2.18|26:1.53; early<=09:35 PF 1.92)", "gap": gap_pct, "rvol": rvol, "entry": c, "sl": sl, "ts": ts})
    elif or15_h is not None and k >= 3 and mins <= 575 and gap_pct >= 2.0 and c > or15_h and pc <= or15_h and (c - or15_h) / or15_h <= 0.01:
        sl = 0.5 * (or15_h + or15_l)
        if c > sl and (c - sl) / c >= 0.0025:
            hits.append({"strat": "GapUp2%_ORB15_Long", "pf": "1.65 (25:1.95|26:1.45; early<=09:35)", "gap": gap_pct, "rvol": rvol, "entry": c, "sl": sl, "ts": ts})

    # 2. GapDn2%_VWAP_Rev_Long (EARLY <= 09:45 IST; 60d PF 2.33 vs >09:45 PF 0.27)
    if k >= 1 and mins <= 585 and gap_pct <= -2.0 and c > o and c > vwap and pc <= p_vwap:
        sl = lod - 0.1 * info["atr"]
        if c > sl and (c - sl) / c >= 0.0025:
            hits.append({"strat": "GapDn2%_VWAP_Rev_Long", "side": "LONG", "pf": "1.52 (2025: 1.71 | 2026: 1.45; early<=09:45 60d PF 2.33)", "gap": gap_pct, "rvol": rvol, "entry": c, "sl": sl, "ts": ts})

    # 2b. GapUp2%_VWAP_Rev_Short (<= 10:30 IST; 60d 54-stock mirror: N=32, WR 46.9%, PF 1.40, +4.82%)
    if k >= 1 and mins <= 630 and gap_pct >= 2.0 and c < o and c < vwap and pc >= p_vwap:
        sl = hod + 0.1 * info["atr"]
        if sl > c and (sl - c) / c >= 0.0025:
            hits.append({"strat": "GapUp2%_VWAP_Rev_Short", "side": "SHORT", "pf": "60d PF 1.40 (N=32, WR 46.9% — SHORT mirror)", "gap": gap_pct, "rvol": rvol, "entry": c, "sl": sl, "ts": ts})

    # 3. RVOL3x (ORB5 primary, ORB15 fallback, <= 10:15 IST + ext <= 1.0% + vol_alive >= 0.5x prev 3 bars)
    # 60d 56-stock check: ALL PF 1.44 -> EARLY+CLEAN PF 2.42 (1.5R: WR 64.3%, PF 2.34)
    if k >= 1 and mins <= 615 and rvol >= 3.0 and vol_alive and c > or5_h and pc <= or5_h and (c - or5_h) / or5_h <= 0.01 and c > vwap:
        sl = 0.5 * (or5_h + or5_l)
        if c > sl and (c - sl) / c >= 0.0025:
            hits.append({"strat": "RVOL3x_ORB5_Long", "side": "LONG", "pf": "1.27 (EARLY+CLEAN 60d: 1.5R PF 2.34, WR 64.3% | 2.0R PF 2.11)", "gap": gap_pct, "rvol": rvol, "entry": c, "sl": sl, "ts": ts})
    elif or15_h is not None and k >= 3 and mins <= 615 and rvol >= 3.0 and vol_alive and c > or15_h and pc <= or15_h and (c - or15_h) / or15_h <= 0.01 and c > vwap:
        sl = 0.5 * (or15_h + or15_l)
        if c > sl and (c - sl) / c >= 0.0025:
            hits.append({"strat": "RVOL3x_ORB15_Long", "pf": "1.31 (EARLY+CLEAN)", "gap": gap_pct, "rvol": rvol, "entry": c, "sl": sl, "ts": ts})

    return hits


def format_alert(sym: str, hit: dict, opt_info: dict | None = None, capital: float = 20000.0) -> tuple[str, str]:
    e, sl = hit["entry"], hit["sl"]
    is_short = hit.get("side") == "SHORT"
    r = (sl - e) if is_short else (e - sl)
    tgt = (e - 2.0 * r) if is_short else (e + 2.0 * r)
    tgt_15 = (e - 1.5 * r) if is_short else (e + 1.5 * r)
    sl_pct = r / e * 100.0
    # 5x MIS sizing: max notional = 5 * capital, max 1R risk = 2.5% of capital (Rs 500 on Rs 20k)
    max_qty_margin = int((capital * 5.0 * 0.95) // e)
    max_qty_risk = int((capital * 0.025) // r) if r > 0 else 1
    qty = max(1, min(max_qty_margin, max_qty_risk))
    risk_rs = qty * r
    tgt_rs = qty * 2.0 * r

    opt_block = ""
    if opt_info and not is_short:
        ltp, bid, ask = opt_info["ltp"], opt_info["bid"], opt_info["ask"]
        oi = float(opt_info.get("oi") or 0.0)
        vol = float(opt_info.get("vol") or 0.0)
        liq_ok, liq_reason = is_option_liquid(ltp, bid, ask, oi, max_spread_pct=5.0)
        if not liq_ok:
            opt_block = (
                f"\n🚫 OPTION ILLIQUID ({liq_reason}, Vol={vol:.0f}, OI={oi:.0f}) — EQUITY MIS ONLY\n"
                f"   Contract skipped: {opt_info['symbol']} (Lot: {opt_info['lot']})\n"
            )
        else:
            ref = ask
            delta = 0.50
            opt_sl = max(0.5, ref - r * delta)
            opt_tgt = ref + 2.0 * r * delta
            lot_cost = ref * opt_info["lot"]
            warn = f" ⚠️ (>₹{capital:.0f} cap)" if lot_cost > capital else ""
            opt_block = (
                f"\n📞 ATM Call: {opt_info['symbol']}  (Lot: {opt_info['lot']} | 1-Lot ~₹{lot_cost:.0f}{warn})\n"
                f"💵 Opt Ask: {ask:.2f} (LTP: {ltp:.2f} | Bid: {bid:.2f} | {liq_reason} | Vol: {vol:.0f} | OI: {oi:.0f})\n"
                f"🎯 Opt Target: ~{opt_tgt:.2f}   |   🛑 Opt SL: ~{opt_sl:.2f}  [delta ~0.50]\n"
            )

    act_lbl = "SELL" if is_short else "BUY"
    icon = "🔴 SELL EQUITY MIS / PE" if is_short else "🟢 BUY EQUITY MIS / CE"
    title = f"[STOCK IN PLAY] {act_lbl} {sym} ({hit['strat']})"
    sl_sign = "+" if is_short else "-"
    tp_sign = "-" if is_short else "+"
    body = (
        f"{icon}  |  {sym}\n"
        f"📊 Setup: {hit['strat']}\n"
        f"📈 Edge: PF {hit['pf']}\n\n"
        f"💵 Spot Entry ~: {e:.2f}   |   🛑 Spot SL: {sl:.2f} ({sl_sign}{sl_pct:.2f}%)\n"
        f"🎯 Spot Target: {tgt_15:.2f} (1.5R book) / {tgt:.2f} (2.0R, {tp_sign}{2*sl_pct:.2f}%)\n"
        f"📦 MIS Qty (₹20k 5x): {qty} sh  (Risk ~₹{risk_rs:.0f} | Tgt ~₹{tgt_rs:.0f})"
        f"{opt_block}\n"
        f"⚡ Gap: {hit['gap']:+.2f}%  |  RVOL: {hit['rvol']:.1f}x  |  🕒 {hit['ts'].strftime('%H:%M')} IST"
    )
    return title, body


def check_open_stock_exits(
    open_positions: dict[tuple[str, str], dict], token: str, now: dt.datetime
) -> None:
    """Monitor alerted stocks for 2R Target, SL, or 15:15 EOD and send exit alerts."""
    if not open_positions:
        return
    is_eod = now.time() >= dt.time(15, 15)
    for k_id in list(open_positions.keys()):
        p = open_positions[k_id]
        ltp, _, _ = fetch_opt_quote(token, p["key"])
        if ltp <= 0 and not is_eod:
            continue
        is_short = p.get("side") == "SHORT"
        hit_tgt = ltp > 0 and ((ltp <= p["tgt"]) if is_short else (ltp >= p["tgt"]))
        hit_sl = ltp > 0 and ((ltp >= p["sl"]) if is_short else (ltp <= p["sl"]))
        if not (hit_tgt or hit_sl or is_eod):
            continue
        reason = "TARGET 2.0R" if hit_tgt else ("SL" if hit_sl else "EOD 15:15")
        raw_mv = ((ltp - p["entry"]) / p["entry"] * 100.0) if (ltp > 0 and p["entry"] > 0) else 0.0
        move_pct = -raw_mv if is_short else raw_mv
        icon = "✅" if (hit_tgt or (is_eod and move_pct > 0)) else "❌"
        opt_line = ""
        if p.get("opt_key"):
            oltp, obid, _ = fetch_opt_quote(token, p["opt_key"])
            opt_line = f"\n📞 Option Now: {p['opt_symbol']} | LTP: {oltp:.2f} (Bid: {obid:.2f})"
        title = f"[STOCK EXIT][{reason}] {p['sym']} ({p['strat']})"
        body = (
            f"{icon} EXIT ({reason})  |  {p['sym']}\n"
            f"📊 Setup: {p['strat']}\n\n"
            f"💵 Spot Exit: {ltp:.2f} ({move_pct:+.2f}% vs Entry {p['entry']:.2f})\n"
            f"🎯 Target: {p['tgt']:.2f}   |   🛑 SL: {p['sl']:.2f}"
            f"{opt_line}\n"
            f"🕒 {now.strftime('%H:%M')} IST"
        )
        print(f"\n{title}\n{body}", flush=True)
        notify(title, body)
        del open_positions[k_id]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="Run one scan pass and exit")
    ap.add_argument("--all-fno", action="store_true", help="Scan all ~218 NSE F&O stocks instead of NIFTY 50 + DLF")
    args = ap.parse_args()

    now_init = dt.datetime.now(IST)
    if not args.once and (now_init.weekday() >= 5 or not (dt.time(9, 0) <= now_init.time() <= dt.time(11, 5))):
        print(f"[SKIP] Outside Stocks-in-Play window ({now_init.strftime('%a %Y-%m-%d %H:%M IST')}). Exiting.", flush=True)
        return

    token = load_token()
    today = dt.datetime.now(IST).date()
    target_syms = None if args.all_fno else NIFTY50_PLUS_DLF
    keys, ce_map = load_nse_instruments(symbols=target_syms)
    uni_lbl = "all NSE F&O" if args.all_fno else "NIFTY 50 + DLF"
    print(f"[INIT] Resolved {len(keys)} active {uni_lbl} stocks", flush=True)

    baselines: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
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
    open_positions: dict[tuple[str, str], dict] = {}
    hb_sent = False

    while True:
        now = dt.datetime.now(IST)
        if not args.once and now.time() < dt.time(9, 20):
            time.sleep(10)
            continue
        if not args.once and now.time() > dt.time(11, 5) and not open_positions:
            print("[DONE] 11:05 IST window closed & no open stock positions.", flush=True)
            break

        if args.once or now.time() <= dt.time(11, 5):
            cands = list(baselines.keys()) if args.once else batch_prefilter(baselines, token, now)
            if not args.once:
                print(f"[SCAN] {now.strftime('%H:%M:%S')} pre-filtered {len(cands)}/{len(baselines)} stocks in play", flush=True)
            with ThreadPoolExecutor(max_workers=4) as ex:
                futs = {ex.submit(scan_stock_today, baselines[sym], token, today): sym for sym in cands}
                for fut in as_completed(futs):
                    sym = futs[fut]
                    try:
                        for hit in fut.result():
                            k_id = (sym, hit["strat"].split("_")[0])
                            if k_id not in alerted:
                                alerted.add(k_id)
                                opt_info = None
                                opt_liq_ok = False
                                if hit.get("side", "LONG") != "SHORT":
                                    con = pick_atm_ce(ce_map.get(sym, []), hit["entry"], today)
                                    if con:
                                        ltp, bid, ask, vol, oi = fetch_opt_quote_full(token, con["key"])
                                        opt_info = {**con, "ltp": ltp, "bid": bid, "ask": ask, "vol": vol, "oi": oi}
                                        opt_liq_ok, _ = is_option_liquid(ltp, bid, ask, oi, max_spread_pct=5.0)
                                open_positions[k_id] = {
                                    "sym": sym,
                                    "key": baselines[sym]["key"],
                                    "strat": hit["strat"],
                                    "side": hit.get("side", "LONG"),
                                    "entry": hit["entry"],
                                    "sl": hit["sl"],
                                    "tgt": hit.get("tgt", hit["entry"] + 2.0 * (hit["entry"] - hit["sl"])),
                                    "opt_key": opt_info["key"] if (opt_info and opt_liq_ok) else None,
                                    "opt_symbol": opt_info["symbol"] if (opt_info and opt_liq_ok) else None,
                                }
                                title, body = format_alert(sym, hit, opt_info)
                                print(f"\n{title}\n{body}", flush=True)
                                notify(title, body)
                    except Exception as e:
                        print(f"[WARN] scan {sym}: {e}", flush=True)

        if not args.once:
            check_open_stock_exits(open_positions, token, dt.datetime.now(IST))
            if dt.datetime.now(IST).time() >= dt.time(15, 16):
                print("[DONE] 15:16 IST EOD exit check finished.", flush=True)
                break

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
