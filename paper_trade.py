#!/usr/bin/env python3
"""5-minute live read-only paper-trading watcher for NIFTY (Upstox Analytics Token).

Runs both frozen candidates side-by-side during NSE hours (09:15-15:20 IST):
  1. ifvg_v2_50pt_SL120 : 1-lot ATM option buyer (30m S/R + FVG/IFVG + 5m sweep/CHoCH, +50pt target)
  2. cs_W4_ORBcap05     : 1-lot credit spread (orb_5m_retest_v1, ORB < 0.5%, +/-200pt wings, 40% short SL)

Usage:
  python3 tools/paper_trade.py                  # live 5m loop (09:15-15:20 IST)
  python3 tools/paper_trade.py --test-warmup    # verify Upstox warmup + contract lookup + quote API
"""
import argparse, csv, datetime as dt, html, json, os, re, smtplib, sys, time as time_mod, urllib.parse, urllib.request
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Literal, Optional

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
NIFTY_KEY = "NSE_INDEX|Nifty 50"
SENSEX_KEY = "BSE_INDEX|SENSEX"
FINNIFTY_KEY = "NSE_INDEX|Nifty Fin Service"
BANKNIFTY_KEY = "NSE_INDEX|Nifty Bank"
LEDGER = os.path.join(ROOT, "paper_trades", "trades.csv")
LOT_SIZE = 65
_VRP_LINE = ""
_VIX_15M_CHG: Optional[float] = None
_OR45_LINES: dict[str, str] = {}
_OR45_DIR: dict[str, str] = {}
_MUTED_TRADES: set[tuple[str, str]] = set()
_SP500_PREV_RET: Optional[float] = None


def _fetch_sp500_prev_ret() -> Optional[float]:
    """Fetch previous completed US session S&P 500 (^GSPC) close-to-close % return (causal)."""
    try:
        req = urllib.request.Request(
            "https://query1.finance.yahoo.com/v8/finance/chart/%5EGSPC?range=10d&interval=1d",
            headers={"User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(req, timeout=8) as r:
            res = json.loads(r.read())["chart"]["result"][0]
        closes = [float(c) for c in res["indicators"]["quote"][0]["close"] if c is not None]
        if len(closes) >= 2 and closes[-2] > 0:
            return (closes[-1] - closes[-2]) / closes[-2] * 100.0
    except Exception:
        pass
    return None


def _sp500_badge(side: str) -> str:
    """Flag-only overnight S&P 500 badge (5yr NIFTY NA_G3: Counter PF 2.10 vs Aligned PF 0.99; BNF GF: Counter PF 4.22)."""
    if _SP500_PREV_RET is None:
        return ""
    sp_al = _SP500_PREV_RET if side == "CE" else -_SP500_PREV_RET
    if sp_al <= 0:
        return f"🇺🇸 S&P COUNTER (US {_SP500_PREV_RET:+.2f}% — A+ domestic flow!)"
    return f"🇺🇸 S&P ALIGNED (US {_SP500_PREV_RET:+.2f}% — consensus)"


def compute_or45_dir(bars: list[tuple], today: dt.date) -> str:
    """Strictly causal 09:15-10:00 IST direction: 'CE' if 09:55 close >= 09:15 open else 'PE'."""
    try:
        or_bars = sorted(
            (b for b in bars if b[0].date() == today and dt.time(9, 15) <= b[0].time() < dt.time(10, 0)),
            key=lambda x: x[0],
        )
        if len(or_bars) < 9:  # 45m completed = 9 five-minute bars
            return ""
        t_open = float(or_bars[0][1])
        t_close = float(or_bars[-1][4])
        if t_open <= 0:
            return ""
        return "CE" if t_close >= t_open else "PE"
    except Exception:
        return ""


def compute_or45_badge(bars: list[tuple], today: dt.date) -> str:
    """Strictly causal 09:15-09:59 opening range / prior-5-day avg range (RV5)."""
    try:
        by_day: dict[dt.date, list[tuple]] = {}
        for b in bars:
            by_day.setdefault(b[0].date(), []).append(b)
        prev_days = sorted(d for d in by_day if d < today)[-5:]
        if len(prev_days) < 3 or today not in by_day:
            return ""
        or_bars = [b for b in by_day[today] if dt.time(9, 15) <= b[0].time() < dt.time(10, 0)]
        if len(or_bars) < 9:  # 45m completed = 9 five-minute bars
            return ""
        rngs = []
        for d in prev_days:
            db = by_day[d]
            op = float(db[0][1])
            if op > 0:
                rngs.append((max(float(x[2]) for x in db) - min(float(x[3]) for x in db)) / op * 100.0)
        if not rngs:
            return ""
        rv5 = sum(rngs) / len(rngs)
        t_open = float(or_bars[0][1])
        if rv5 <= 0 or t_open <= 0:
            return ""
        or45_pct = (max(float(x[2]) for x in or_bars) - min(float(x[3]) for x in or_bars)) / t_open * 100.0
        ratio = or45_pct / rv5
        if ratio < 0.45:
            return f"⚠️ NARROW OR45 ({ratio:.2f}x RV5): Sleeping chop day — real-opt PF 0.63 (NIFTY) / 0.83 (SENSEX)."
        return f"🟢 WIDE OR45 ({ratio:.2f}x RV5): Active imbalance day — real-opt PF 1.13 (NIFTY) / 1.15 (SENSEX)."
    except Exception:
        return ""


def compute_vix_15m_chg(token: str) -> Optional[float]:
    """Compute causal 15m (3-bar) % change of India VIX from completed 5m bars."""
    try:
        vbars = fetch_5m_candles(token, "NSE_INDEX|India VIX", days_back=2)
        if len(vbars) < 4:
            return None
        today = vbars[-1][0].date()
        same_day = [b for b in vbars if b[0].date() == today]
        if len(same_day) < 4:
            return None
        c_now, c_prev = float(same_day[-1][4]), float(same_day[-4][4])
        if c_prev <= 0:
            return None
        return (c_now - c_prev) / c_prev * 100.0
    except Exception:
        return None


def compute_vrp_line(token: str, today: dt.date) -> str:
    """Compute strictly causal prior-close VRP (India VIX - RV20) regime badge."""
    import math
    try:
        end = today - dt.timedelta(days=1)
        start = today - dt.timedelta(days=60)
        def _daily(k: str) -> dict[dt.date, float]:
            qk = urllib.parse.quote(k, safe="")
            cs = api_get(f"https://api.upstox.com/v3/historical-candle/{qk}/days/1/{end}/{start}", token).get("data", {}).get("candles", [])
            return {dt.datetime.fromisoformat(r[0]).date(): float(r[4]) for r in cs}
        vix = _daily("NSE_INDEX|India VIX")
        nif = _daily(NIFTY_KEY)
        dates = sorted(set(vix) & set(nif))
        if len(dates) < 22:
            return ""
        rets = [math.log(nif[dates[i]] / nif[dates[i - 1]]) for i in range(len(dates) - 20, len(dates))]
        rv20 = math.sqrt(sum(r * r for r in rets) / len(rets) * 252.0) * 100.0
        vix_last = vix[dates[-1]]
        vrp = vix_last - rv20
        if vrp <= 0:
            return f"🟢 VRP {vrp:+.2f} (VIX {vix_last:.1f} vs RV20 {rv20:.1f}): Prime buyer regime (2yr PF 1.82–1.93)."
        if vrp > 3.0:
            return f"⚠️ HIGH VRP {vrp:+.2f} (VIX {vix_last:.1f} vs RV20 {rv20:.1f}): Expensive opts (SENSEX PF 1.11)."
        return f"🟡 VRP {vrp:+.2f} (VIX {vix_last:.1f} vs RV20 {rv20:.1f}): Normal regime (PF 1.39)."
    except Exception:
        return ""


def load_token() -> str:
    env = os.path.join(ROOT, ".env")
    if os.path.exists(env):
        for line in open(env):
            if "=" in line and not line.startswith("#"):
                k, v = line.strip().split("=", 1)
                os.environ.setdefault(k, v)
    tok = os.environ.get("UPSTOX_TOKEN") or os.environ.get("UPSTOX_API_KEY")
    if not tok:
        sys.exit("Missing UPSTOX_TOKEN in .env")
    return tok


def api_get(url: str, token: str) -> dict:
    req = urllib.request.Request(
        url,
        headers={"Authorization": "Bearer " + token, "User-Agent": "Mozilla/5.0", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def fetch_3m_today(token: str, instrument_key: str) -> list[tuple]:
    """Fetch today's completed 3m candles (09:15-aligned) from Upstox 1m intraday endpoint."""
    intra_url = f"https://api.upstox.com/v3/historical-candle/intraday/{urllib.parse.quote(instrument_key, safe='')}/minutes/1"
    intra = api_get(intra_url, token).get("data", {}).get("candles", [])
    now_ist = dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30)))
    cur_3m_start = now_ist.replace(minute=(now_ist.minute // 3) * 3, second=0, microsecond=0)
    buckets: dict[dt.datetime, list[tuple]] = {}
    for row in intra:
        ts = dt.datetime.fromisoformat(row[0])
        bts = ts.replace(minute=(ts.minute // 3) * 3, second=0, microsecond=0)
        if bts >= cur_3m_start:
            continue
        buckets.setdefault(bts, []).append((ts, float(row[1]), float(row[2]), float(row[3]), float(row[4])))
    out = []
    for bts in sorted(buckets):
        grp = sorted(buckets[bts], key=lambda x: x[0])
        out.append((bts, grp[0][1], max(x[2] for x in grp), min(x[3] for x in grp), grp[-1][4]))
    return out


def fetch_5m_candles(token: str, instrument_key: str = NIFTY_KEY, days_back: int = 25, include_vol: bool = False) -> list[tuple]:
    end = dt.date.today()
    start = end - dt.timedelta(days=days_back)
    url = f"https://api.upstox.com/v3/historical-candle/{urllib.parse.quote(instrument_key, safe='')}/minutes/5/{end}/{start}"
    hist = api_get(url, token).get("data", {}).get("candles", [])
    intra_url = f"https://api.upstox.com/v3/historical-candle/intraday/{urllib.parse.quote(instrument_key, safe='')}/minutes/5"
    intra = api_get(intra_url, token).get("data", {}).get("candles", [])
    seen = {}
    for row in hist + intra:
        ts = dt.datetime.fromisoformat(row[0])
        if include_vol:
            seen[ts] = (ts, float(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5]) if len(row) > 5 else 0.0)
        else:
            seen[ts] = (ts, float(row[1]), float(row[2]), float(row[3]), float(row[4]))
    now_ist = dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30)))
    cur_5m_start = now_ist.replace(minute=(now_ist.minute // 5) * 5, second=0, microsecond=0)
    return [seen[k] for k in sorted(seen) if k < cur_5m_start]


def fetch_contracts(token: str, instrument_key: str = NIFTY_KEY) -> list[dict]:
    url = f"https://api.upstox.com/v2/option/contract?instrument_key={urllib.parse.quote(instrument_key, safe='')}"
    return api_get(url, token).get("data", [])


def resolve_contract(contracts: list[dict], trade_date: dt.date, spot: float, opt_type: str,
                     step: int = 50, strike_offset: int = 0, roll_0dte: bool = True) -> Optional[dict]:
    exps = sorted({dt.date.fromisoformat(c["expiry"]) for c in contracts if dt.date.fromisoformat(c["expiry"]) >= trade_date})
    if not exps:
        return None
    exp = exps[1] if (roll_0dte and (exps[0] - trade_date).days < 1 and len(exps) > 1) else exps[0]
    atm = int(round(spot / float(step)) * step)
    strike = atm + strike_offset * step
    for c in contracts:
        if c["expiry"] == exp.isoformat() and int(round(float(c["strike_price"]))) == strike and c["instrument_type"] == opt_type:
            return c
    return None


def fetch_quote(token: str, instrument_key: str) -> tuple[float, float, float]:
    """Returns (ltp, best_bid, best_ask)."""
    url = f"https://api.upstox.com/v2/market-quote/quotes?instrument_key={urllib.parse.quote(instrument_key, safe='')}"
    data = api_get(url, token).get("data", {})
    if not data:
        return (0.0, 0.0, 0.0)
    q = next(iter(data.values()))
    ltp = float(q.get("last_price") or 0.0)
    buys = q.get("depth", {}).get("buy", [])
    sells = q.get("depth", {}).get("sell", [])
    bid = float(buys[0]["price"]) if buys and buys[0].get("price") else ltp
    ask = float(sells[0]["price"]) if sells and sells[0].get("price") else ltp
    return (ltp, bid, ask)


def _fmt_sym(sym: str) -> str:
    """Insert spaces between index, expiry date, strike, and CE/PE (e.g. SENSEX 2026-12-24 83200 PE)."""
    return re.sub(r"^([A-Z]+)(\d{4}-\d{2}-\d{2})(\d+)(CE|PE)$", r"\1 \2 \3 \4", str(sym))


def _to_telegram_html(title: str, body: str) -> str:
    """Render safe Telegram HTML (bold labels + tinted <code> highlights; no RGB colors in Telegram API)."""
    out_lines = [f"<b>{html.escape(title)}</b>"]
    for raw in body.splitlines():
        line = html.escape(raw)
        if line.startswith(("🎯 Opt Target:", "🛑 Opt SL:", "💵 Opt Ask:")):
            lbl, _, rest = line.partition(":")
            # Highlight key numeric values inside tinted monospace pills
            rest_hl = re.sub(r"(~?\d+(?:\.\d+)?(?:\s*\(\+[12]R\))?)", r"<code>\1</code>", rest, count=2)
            line = f"<b>{lbl}:</b>{rest_hl}"
        elif " |  " in line and ("BUY CE" in line or "BUY PE" in line):
            left, _, right = line.partition("  |  ")
            line = f"<b>{left}</b>  |  <code>{right}</code>"
        elif line.startswith(("📊 ", "📦 ", "📝 ", "🕒 ")):
            lbl, _, rest = line.partition(":")
            if rest:
                line = f"<b>{lbl}:</b>{rest}"
        elif line.startswith("🧠 Setup Check:"):
            line = f"<b>{line}</b>"
        out_lines.append(line)
    return "\n".join(out_lines)


def notify(title: str, body: str) -> None:
    """Send mobile/email alert via ntfy.sh, Telegram, and/or Gmail SMTP if configured in .env."""
    stamp = dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d %H:%M:%S IST")
    if "Sent:" not in body:
        body = f"{body.rstrip()}\n🕒 Sent: {stamp}"
    ntfy_topic = os.environ.get("NTFY_TOPIC", "").strip()
    if ntfy_topic:
        try:
            ntfy_title = title.encode("latin-1", "ignore").decode("latin-1").strip() or "VenomStrike Alert"
            req = urllib.request.Request(
                f"https://ntfy.sh/{urllib.parse.quote(ntfy_topic)}",
                data=body.encode("utf-8"),
                headers={"Title": ntfy_title, "Priority": "high"},
                method="POST",
            )
            urllib.request.urlopen(req, timeout=10)
        except Exception as e:
            print(f"[WARN] ntfy alert failed: {e}")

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
            print(f"[WARN] Telegram alert failed: {e}")

    mail_to = os.environ.get("ALERT_EMAIL_TO", "").strip()
    smtp_user = os.environ.get("SMTP_USER", "").strip()
    smtp_pass = os.environ.get("SMTP_APP_PASSWORD", "").strip()
    if mail_to and smtp_user and smtp_pass:
        try:
            msg = EmailMessage()
            msg["Subject"] = title
            msg["From"] = smtp_user
            msg["To"] = mail_to
            msg.set_content(body)
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=15) as s:
                s.login(smtp_user, smtp_pass)
                s.send_message(msg)
        except Exception as e:
            print(f"[WARN] Email alert failed: {e}")


STRATEGY_EDGE = {
    "sensex_15m_order_block": "📊 Edge (2yr): 66.4% hit +0.5R | WR 49.0% | PF 1.48 — lock BE @ +0.6R.",
    "nifty_1h_cpr_trail": "📊 Edge (2yr): 39.2% hit +0.5R | WR 54.1% | PF 1.36 — trail/EOD hold.",
    "sensex_1h_bos_trail": "📊 Edge (2yr): 19.1% hit +0.5R | WR 53.7% | PF 1.36 — trail/EOD hold.",
    "banknifty_30m_nr7_orb": "📊 Edge (2yr): 68.5% hit +0.5R | WR 50.0% | PF 1.37 — lock BE @ +0.6R.",
    "nifty_15m_nr7_orb": "📊 Edge (2yr): 67.7% hit +0.5R | WR 49.2% | PF 1.27 — lock BE @ +0.6R.",
    "sensex_fut_5m_ema_vwap": "📊 Edge (2yr): Midday 11:30-14:00 | WR 48.3% | PF 1.30 — 2R target.",
    "nifty_5m_iv_low_break_pe": "⚠️ 5yr Real-Opt (22-26, Q25): N=179 | WR 36.9% | Opt PF 1.03 (23:0.50 / 24:0.65) — low-sample paper-watch only.",
    "sensex_5m_iv_low_break_pe": "⚠️ Real-Opt (25-26, Q25): N=56 | WR 46.4% | Opt PF 1.35 (low sample) — paper-watch only.",
    "nifty_5m_noise_area": "📊 5yr Real-Opt (22-26, 1-lot ITM-1, R=0.20%): N=675 | WR 35.4% | PF 1.12 (+₹77k, 22-24:1.06/25-26:1.22, DD ₹59k) — STEP_LOCK.",
    "sensex_5m_noise_area": "📊 Real-Opt (25-26, 1-lot ITM-1, R=0.25%): N=219 | WR 36.5% | PF 1.33 (+₹83k, DD ₹33k) — ⚠️ BE_ONLY_EOD (exit 15:15 IST, NO BTST!).",
    "nifty_5m_noise_area_g3": "📊 5yr Real-Opt (22-26, 5m G1+G2+G3, ITM-1): N=362 | WR 39.8% | PF 1.42 (+₹1.42L, DD ₹43k) — STEP_LOCK (3/3 idx proven).",
    "sensex_5m_noise_area_g3": "📊 Real-Opt (25-26, 5m G1+G2+G3, ITM-1): N=140 | WR 43.6% | PF 1.73 (+₹1.02L, DD ₹17k) — ⚠️ BE_ONLY_EOD (exit 15:15 IST, NO BTST!).",
    "nifty_5m_or10_g3": "📊 5yr Real-Opt (22-26, OR10 <09:45 + G2+G3, ITM-1, R=0.25%): N=347 | WR 36.0% | PF 1.28 (+₹1.09L, DD ₹39k, 4/5 green; 3/3 idx proven!) — STEP_LOCK.",
    "sensex_5m_or10_g3": "📊 Real-Opt (25-26, OR10 <09:45 + G2+G3, ITM-1, R=0.25%): N=118 | WR 41.5% | PF 1.60 (+₹79k, DD ₹19k, 2/2 green!) — ⚠️ BE_ONLY_EOD (exit 15:15 IST, NO BTST!).",
    "banknifty_5m_noise_area_g3": "📊 Unseen OOS (24-26, 5m G1+G2+G3, ITM-1, R=0.20%): N=108 | WR 37.0% | PF 1.30 (+₹30k, DD ₹27k) — STEP_LOCK (3/3 idx proven).",
    "banknifty_5m_or10_g3": "📊 Unseen OOS (24-26, OR10 <09:45 + G2+G3, ITM-1, R=0.25%): N=94 | WR 42.6% | PF 1.22 (+₹22k, DD ₹29k) — STEP_LOCK (3/3 idx proven).",
    "banknifty_5m_round500_bounce": "⚠️ BNF-ONLY (24-26, prevR>=1.15%, 500-pt flush): N=116 | WR 53.4% | PF 1.29 (+₹55k, 3/3 green) — +15%/-15% opt SL (lost on NIFTY/SENSEX!).",
    "banknifty_5m_gapfade_snap": "📊 BNF-ONLY (24-26, prevR>=1.00×RV14, Gap>±0.05% + Fade±0.30% <=11:30): N=89 | WR 69.7% | PF 3.75 (+₹80.9k, 24:4.29/25:3.30/26:4.10!) — +10%/-10% opt SL, 30m exit (0% BTST).",
    "nifty_5m_open_drive_g3": "📊 5yr Real-Opt (22-26, 09:20 |bar|>=0.30% + prevR<1.15%, ITM-1): N=69 | WR 52.2% | PF 1.34 (+₹17.8k, DD ₹9.5k, 4/5 green; 3/3 idx PF 1.34–1.35!) — +20%/-15% opt SL, 45m exit (0% BTST).",
    "sensex_5m_open_drive_g3": "📊 Real-Opt (25-26, 09:20 |bar|>=0.30% + prevR<1.15%, ITM-1): N=42 | WR 50.0% | PF 1.35 (+₹11.0k, DD ₹14.9k; 3/3 idx PF 1.34–1.35!) — +20%/-15% opt SL, 45m exit (0% BTST).",
    "banknifty_5m_open_drive_g3": "📊 Real-Opt (24-26, 09:20 |bar|>=0.30% + prevR<1.15%, ITM-1): N=43 | WR 46.5% | PF 1.35 (+₹11.1k, DD ₹8.0k; 3/3 idx PF 1.34–1.35!) — +20%/-15% opt SL, 45m exit (0% BTST).",
    "nifty_5m_ifvg_g3": "📊 5yr Real-Opt (22-26, 5m IFVG gap>=0.05% + <12:30 + prevR<1.15%, ITM-1): N=420 (~7/mo) | WR 49.3% | PF 1.22 (+₹55.5k, DD ₹12.8k, 5/5 green! 75% kept w/o top 3) — +20%/-15% opt SL, 60m exit (0% BTST).",
    "nifty_5m_pm_drive_g3": "📊 5yr Real-Opt (22-26, 13:30-14:45 |bar|>=0.18% + prevR<1.15%, ITM-1): N=95 (~1.8/mo) | WR 49.5% | PF 1.25 (+₹19.0k, DD ₹14.2k, R/D 1.33, 4/5 green; MaxCL=8, 39.6% kept w/o top 3) — +20%/-15% opt SL, 60m/EOD (0% BTST).",
    "sensex_5m_pm_drive_g3": "📊 Real-Opt (25-26, 13:30-14:45 |bar|>=0.18% + prevR<1.15%, ITM-1): N=34 (~1.9/mo), WR 58.8% | PF 1.60 (+₹13.5k, DD ₹6.5k, R/D 2.08; MaxCL=4, 16.6% kept w/o top 3) — +20%/-15% opt SL, 60m/EOD (0% BTST).",
    "nifty_5m_prevc_bounce_wide": "📊 5yr Real-Opt (22-26, prevR>=1.00×RV14, |gap|>=0.10%, SW>=0.35%, cross prevC bounce, ATM): N=121 (~2.2/mo) | WR 54.5% | PF 1.32 (+₹21.6k, DD ₹10.2k, R/D 2.13, 5/5 green! 67% kept w/o top 3) — +20%/-15% opt SL, 60m/EOD (0% BTST).",
    "sensex_5m_prevc_bounce_wide": "📊 Real-Opt (25-26, prevR>=1.00×RV14, |gap|>=0.10%, SW>=0.35%, cross prevC bounce, ATM): N=41 (~2.3/mo) | WR 56.1% | PF 2.74 (+₹27.0k, DD ₹4.7k, R/D 5.75, 3/3 green! 57% kept w/o top 3) — +20%/-15% opt SL, 60m/EOD (0% BTST).",
    "nifty_5m_bb30_follow_narrow": "📊 5yr Real-Opt (22-26, prevR<1.00×RV14, BB20 z>=3.0σ FOLLOW, |c-EMA9|>=0.12%, ITM-1): N=250 (~5.1/mo) | WR 55.2% | PF 1.62 (+₹87.8k, DD ₹12.5k, R/D 6.99, K3 86.2%; +0.5%/side slip PF 1.39 +₹59.9k!) — +20%/-15% opt SL, 45m/EOD (0% BTST).",
    "nifty_5m_imp3_follow": "📊 5yr Real-Opt (22-26, 3 same-color 5m bars >=0.40% FOLLOW, ALL regimes, ITM-1): N=240 (~4.4/mo) | WR 52.1% | PF 1.28 (+₹55.6k, DD ₹19.8k, R/D 2.80, MCL=4, 73.9% kept w/o top 3, 4/5 green!) — +20%/-15% opt SL, 45m/EOD (0% BTST).",
    "sensex_5m_imp3_follow": "📊 Real-Opt (25-26, 3 same-color 5m bars >=0.40% FOLLOW, ALL regimes, ITM-1): N=76 (~4.2/mo) | WR 53.9% | PF 1.53 (+₹33.3k, DD ₹8.5k, R/D 3.94, MCL=5, 52.2% kept w/o top 3, 3/3 green!) — +20%/-15% opt SL, 45m/EOD (0% BTST).",
    "nifty_3m_ema9_twap_narrow": "📊 5yr Real-Opt (22-26, 3m EMA9×TWAP cross, prevR<RV14, |c-EMA9|<0.15%, max 1/d, ITM-1): N=482 (~9.8/mo) | WR 33.6% | PF 1.49 (+₹102.5k; +0.5%/side slip PF 1.23 +₹54.1k!) — 2 consec 3m EMA9 close breaches / -25% SL / EOD 15:15 (0% BTST).",
    "sensex_3m_ema9_twap_narrow": "📊 Real-Opt (24-26, 3m EMA9×TWAP cross, prevR<RV14, |c-EMA9|<0.15%, max 1/d, ITM-1): N=145 (~6.3/mo) | WR 38.6% | PF 1.66 (+₹42.5k; +0.5%/side slip PF 1.36 +₹26.7k!) — [P2 MED], 2 consec 3m EMA9 close breaches / -25% SL / EOD 15:15 (0% BTST).",
    "nifty_5m_narcpr_pdh": "📊 5yr Real-Opt (22-26, Narrow CPR<0.15% + PDH/PDL BO + Gap-Aligned, <=12:30, ITM-1): 5L+0.5%/side PF 1.10 (+₹22.8k; 2025 PF 1.41, 2026 WR 69.2% PF 2.58; Jun-Jul26 3W/1L 75% WR!) — +15%/-10% opt SL, 45m/EOD (0% BTST). Watchlist: demote if 2024-style chop returns.",
    "sensex_5m_narcpr_pdh": "📊 Real-Opt (24-26, Narrow CPR<0.15% + PDH/PDL BO + Gap-Aligned, <=12:30, ITM-1): 5L+0.5%/side PF 1.55 (+₹36.1k, WR 56.1%; Gap-Aligned PF 1.62; 2026 WR 72.4% PF 2.83!) — +15%/-10% opt SL, 45m/EOD (0% BTST).",
    "nifty_0dte_ifvg_g3_step3": "📊 5yr TRUE 0DTE Real-Opt (22-26, NIFTY expiry days ONLY, ATM, STEP3 +15@30/+35@60/+70@100, -30% SL, EOD): N=63 | WR 55.6% | PF 2.30 (+₹35.6k, DD ₹5.2k, Ret/DD 6.85, 5/5 green! 22:2.03 23:2.46 24:3.09 25:1.66 26:2.93 | 0% BTST).",
    "sensex_5m_ifvg_g3": "📊 Real-Opt (25-26, 5m IFVG gap>=0.05% + <12:30 + prevR<1.15%, ITM-1): N=135 (~7.5/mo) | WR 51.1% | PF 1.46 (+₹38.4k, DD ₹8.6k, all yrs green! 65% kept w/o top 3) — +20%/-15% opt SL, 60m exit (0% BTST).",
    "sensex_15m_orb_2bar": "📊 Edge (2yr): 61.4% hit +0.5R | WR 52.5% | PF 1.16 (2026 PF 1.44) — lock BE @ +0.6R.",
    "nifty_15m_open_drive": "📊 Edge (2yr): 73.5% hit +0.5R | WR 53.0% | PF 1.16 — lock BE @ +0.5R!",
    "banknifty_30m_open_drive": "⚠️ WEAK 2YR EDGE: 54.1% hit +0.5R | WR 56.8% | PF 0.92 — size tiny or skip!",
    "banknifty_30m_double_bottom": "⚠️ VERY WEAK 2YR EDGE: N=16 | 18.8% hit +0.5R | WR 31.2% | PF 0.32 — skip/paper only!",
    "nifty_5m_nr7_orb": "📊 Edge (2yr): N=48 | 79.2% hit +0.5R | PF 2.39 — BE @ +0.6R -> 2.0R.",
    "nifty_5m_pivot_r1": "📊 Edge (2yr): N=259 | 68.3% hit +0.5R | WR 47.5% | PF 1.23 — 2.0R target.",
    "nifty_15m_or_low_sweep": "📊 Edge (2yr): N=99 | 72.7% hit +0.5R | PF 1.11 — BE @ +0.5R -> 1.5R.",
    "nifty_5m_pdh_break": "📊 Edge (2yr): N=248 | 67.3% hit +0.5R | WR 44.8% | PF 1.08 — 2.0R target.",
    "nifty_15m_bb_squeeze": "📊 Edge (2yr): N=58 | 67.2% hit +0.5R | PF 1.31 — BE @ +0.6R -> 2.0R.",
    "nifty_5m_marubozu_hod": "📊 Edge (2yr): N=258 | 72.9% hit +0.5R | WR 43.0% | PF 1.06 — 2.0R target.",
    "sensex_5m_nr7_orb": "📊 Edge (2yr): N=49 | 75.5% hit +0.5R | PF 1.74 — BE @ +0.5R -> 1.5R.",
    "sensex_15m_nr7_orb": "📊 Edge (2yr): N=35 | 65.7% hit +0.5R | PF 1.73 — BE @ +0.6R -> 2.0R.",
    "sensex_5m_pivot_r1": "📊 Edge (2yr): N=270 | 69.3% hit +0.5R | WR 47.0% | PF 1.21 — 2.0R target.",
    "sensex_15m_or_low_sweep": "📊 Edge (2yr): N=95 | 63.2% hit +0.5R | WR 45.3% | PF 1.23 — 2.0R target.",
    "sensex_5m_pdh_break": "📊 Edge (2yr): N=251 | 69.7% hit +0.5R | PF 1.20 — BE @ +0.6R -> 1.5R.",
    "sensex_15m_bb_squeeze": "📊 Edge (2yr): N=59 | 59.3% hit +0.5R | WR 47.5% | PF 1.12 — 2.0R target.",
    "sensex_15m_marubozu_hod": "📊 Edge (2yr): N=115 | 68.7% hit +0.5R | WR 62.6% | PF 1.12 — 0.8R quick scalp.",
}


def _strategy_priority(strat: str) -> tuple[str, str]:
    # Alert-label priority only (no strategy logic changed).
    # Real 1m option PnL (2025-2026, roll_0dte=True) moved 4 net losers to P3.
    p3 = (
        "banknifty_30m_open_drive",
        "banknifty_30m_double_bottom",
        "nifty_5m_pdh_break",
        "nifty_5m_pivot_r1",
        "nifty_15m_bb_squeeze",
        "nifty_15m_or_low_sweep",
        "sensex_15m_marubozu_hod",
        "iv_low_break_pe",
        "analyst_reclaim_watch",
        "banknifty_5m_noise_area_g3",
    )
    p1 = (
        "sensex_15m_order_block",
        "sensex_15m_bb_squeeze_08r",
        "sensex_15m_orb_2bar",
        "sensex_5m_pdh_break_08r",
        "sensex_5m_noise_area",
        "nifty_5m_noise_area_g3",
        "banknifty_5m_gapfade_snap",
        "open_drive_g3",
        "ifvg_g3",
        "prevc_bounce_wide",
        "bb30_follow_narrow",
        "imp3_follow",
        "nifty_3m_ema9_twap_narrow",
        "narcpr_pdh",
        "or10_g3",
        "nifty_1h_cpr_trail",
        "nifty_15m_nr7_orb",
        "sensex_15m_or_low_sweep",
        "bos_trail",
        "ifvg",
        "1015",
    )
    if any(k in strat for k in p3):
        return "[P3 LOW]", "⚠️ PRIORITY 3 (WEAK REAL-OPT EDGE — Paper / Skip)"
    if any(k in strat for k in p1):
        return "[P1 HIGH]", "🔥 PRIORITY 1 (HIGH CONVICTION — Take)"
    return "[P2 MED]", "⚡ PRIORITY 2 (MEDIUM — Take Selectively)"


def _strategy_style(strat: str) -> str:
    if "ifvg" in strat:
        return "⚡ QUICK SCALP (+50pt fixed target)"
    if "marubozu" in strat and "sensex" in strat:
        return "⚡ QUICK SCALP (0.8R fixed target)"
    if "1015" in strat:
        return "⚖️ 50/50 SPLIT (Partial @ T1 + 1.5x ATR15 trail)"
    if "iv_low_break_pe" in strat:
        return "⚠️ PAPER WATCH (Low-IV Q25 OR45 PE, 5yr PF 1.03 — low sample)"
    if "noise_area" in strat and "sensex" in strat:
        return "⚠️ EOD HOLD (BE@1R only — NO step lock! Exit @ 15:15 IST, NO BTST)"
    if "noise_area" in strat:
        return "⚡ STEP_LOCK (Zarattini 14d Noise Area | R=0.20% | BE@1R, +1R@2R, +2R@3R, EOD 15:15)"
    if "order_block" in strat:
        return "⏳ EOD SWING HOLD (Exit @ 15:15 IST)"
    if "ema_vwap" in strat:
        return "⚡ MIDDAY 2R TARGET (11:30-14:00, 2yr PF 1.30)"
    if "orb_2bar" in strat or "pivot_r1" in strat or ("pdh_break" in strat and "nifty" in strat) or ("bb_squeeze" in strat and "sensex" in strat) or ("or_low_sweep" in strat and "sensex" in strat) or ("marubozu" in strat and "nifty" in strat):
        return "⚡ 2.0R TARGET (+ 15:15 EOD)"
    if "be05" in strat or ("or_low_sweep" in strat and "nifty" in strat) or ("nr7_orb" in strat and "sensex_5m" in strat):
        return "🛡️ BE @ +0.5R -> 1.5R TARGET"
    if ("pdh_break" in strat and "sensex" in strat):
        return "🛡️ BE @ +0.6R -> 1.5R TARGET"
    if ("nr7_orb" in strat and ("nifty_5m" in strat or "sensex_15m" in strat)) or ("bb_squeeze" in strat and "nifty" in strat):
        return "🛡️ BE @ +0.6R -> 2.0R TARGET"
    if "open_drive" in strat and "banknifty" in strat:
        return "⚡ QUICK 1.5R TARGET (+ 15:15 EOD)"
    if "nr7_orb" in strat and "banknifty" in strat:
        return "⚡ QUICK 3R TARGET (+ 15:15 EOD)"
    return "🚀 TREND RUNNER (BE @ +1R + 2.5x ATR trail)"


def _wick_check_note(o: float, h: float, l: float, c: float, is_long: bool) -> str:
    rng = max(h - l, 1e-9)
    wick = (h - c) / rng if is_long else (c - l) / rng
    if wick > 0.35:
        return f"⚠️ WICK-TRAP RISK: {wick*100:.0f}% rejection wick (>35% — wait 1 bar to confirm hold)."
    return f"✅ STRONG CLOSE: {wick*100:.0f}% wick (<=35% — clean close)."


def log_trade(row: dict) -> None:
    os.makedirs(os.path.dirname(LEDGER), exist_ok=True)
    exists = os.path.exists(LEDGER)
    cols = ["strategy", "side", "symbol", "instrument_key", "action", "timestamp",
            "spot", "ltp", "bid", "ask", "fill_price", "reason", "pnl_ltp", "pnl_realistic"]
    with open(LEDGER, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        if not exists:
            w.writeheader()
        w.writerow({c: row.get(c, "") for c in cols})

    act = row.get("action", "")
    sym = _fmt_sym(row.get("symbol", ""))
    strat = row.get("strategy", "")
    side = row.get("side", "")
    pnl = row.get("pnl_realistic", "")
    lots = row.get("lots", "")
    spot_sl = row.get("spot_sl", "")
    spot_tp1 = row.get("spot_tp1", "")
    ts_str = str(row.get("timestamp", ""))[:19].replace("T", " ")

    if act == "ENTRY":
        icon = "🟢" if side == "CE" else "🔴"
        spot_f = float(row.get("spot") or 0.0)
        ask_f = float(row.get("ask") or row.get("ltp") or 0.0)
        ltp_f = float(row.get("ltp") or 0.0)
        bid_f = float(row.get("bid") or 0.0)
        delta = 0.35 if "otm3" in strat else 0.50

        opt_sl_str, opt_tp_str = "—", "Trailing / EOD"
        spot_tp_disp = spot_tp1 or "Trail/EOD"
        try:
            sl_f = float(str(spot_sl).split()[0]) if spot_sl else 0.0
            r_pts = abs(spot_f - sl_f) if (spot_f > 0 and sl_f > 0) else 0.0
            if spot_f > 0 and ask_f > 0 and sl_f > 0:
                opt_sl_str = f"~{max(1.0, round(ask_f - r_pts * delta, 1))}"
            if spot_f > 0 and ask_f > 0 and spot_tp1:
                try:
                    tp_f = float(str(spot_tp1).split()[0])
                    opt_tp_str = f"~{round(ask_f + abs(tp_f - spot_f) * delta, 1)}"
                except ValueError:
                    if r_pts > 0:
                        sgn = 1.0 if side == "CE" else -1.0
                        opt_tp_str = f"~{round(ask_f + r_pts * delta, 1)} (+1R) / ~{round(ask_f + 2 * r_pts * delta, 1)} (+2R)"
                        spot_tp_disp = f"{spot_f + sgn * r_pts:.1f} (+1R) / {spot_f + sgn * 2 * r_pts:.1f} (+2R)"
        except Exception:
            pass

        prio_tag, prio_line = _strategy_priority(strat)
        g3_val = row.get("g3_pass")
        if g3_val is True or strat.endswith("_g3"):
            top_line = "⭐ IMPORTANT · G3 PASS — HIGH CONVICTION"
        elif g3_val is False:
            top_line = "⚠️ SKIP? · G3 FAIL — LOW CONVICTION"
        else:
            top_line = ""
        sp_line = _sp500_badge(side)
        lines = ([top_line] if top_line else []) + [
            f"{icon} BUY {side}  |  {sym}",
            prio_line,
            _strategy_style(strat),
        ] + ([sp_line] if sp_line else []) + [
            "",
            f"💵 Opt Ask: {ask_f}   (LTP: {ltp_f} | Bid/Ask: {bid_f}/{ask_f})",
            f"📦 Size: {lots or '1 lot'}",
            "",
            f"🎯 Opt Target: {opt_tp_str}   (Spot: {spot_tp_disp})",
            f"🛑 Opt SL:     {opt_sl_str}   (Spot: {spot_sl})  [delta ~{delta:.2f}]",
            "",
            f"📊 Spot Now: {spot_f}  |  🕒 {ts_str}",
            f"📝 Strategy: {strat}",
        ]
        setup_lines = [row["wick_note"]] if row.get("wick_note") else []
        if strat in STRATEGY_EDGE:
            setup_lines.append(STRATEGY_EDGE[strat])
        if ts_str[11:16] < "09:45":
            setup_lines.append("⚠️ EARLY SESSION (<09:45 IST): High opening whipsaw risk — respect Strategy SL; avoid chasing late.")
        if "orb_2bar" in strat:
            setup_lines.append("⚠️ 2026-REGIME ENGINE: PF 1.44 in 2026 (0.94 in choppy 2025) — size carefully.")
        if strat.endswith("_08r"):
            hhmm = ts_str[11:16]
            if "10:30" <= hhmm < "12:00":
                setup_lines.append("⚠️ CHOP WINDOW (10:30-12:00 IST): 2yr SENSEX 0.75R PF drops to 1.01.")
            elif "12:00" <= hhmm <= "14:35":
                setup_lines.append("🔥 PRIME SCALP WINDOW (12:00-14:35 IST): 2yr SENSEX 0.75R PF 1.72-2.00.")
        if _VRP_LINE:
            setup_lines.append(_VRP_LINE)
        if _VIX_15M_CHG is not None and side in ("CE", "PE"):
            is_div = (side == "CE" and _VIX_15M_CHG > 0) or (side == "PE" and _VIX_15M_CHG <= 0)
            if is_div:
                setup_lines.append(f"🔥 VIX DIVERGENCE (15m {_VIX_15M_CHG:+.2f}%): Uncrowded fuel — 2yr PF 1.76 (NIFTY) / 1.96 (SENSEX).")
            else:
                setup_lines.append(f"🟡 VIX CROWDED (15m {_VIX_15M_CHG:+.2f}%): Chasing move — 2yr PF 1.12 (NIFTY) / 1.25 (SENSEX).")
        for pfx in ("nifty", "sensex", "banknifty", "finnifty"):
            if strat.startswith(pfx):
                if _OR45_LINES.get(pfx):
                    setup_lines.append(_OR45_LINES[pfx])
                or_d = _OR45_DIR.get(pfx)
                if or_d and side in ("CE", "PE"):
                    if side == or_d:
                        setup_lines.append(f"🧭 OR45 Dir: ALIGN ({or_d}) — agrees with 09:15–10:00 direction.")
                    else:
                        setup_lines.append(f"⚠️ OR45 Dir: COUNTER ({side} vs {or_d}) — fighting 09:15–10:00 direction.")
                break
        if setup_lines:
            lines.extend(["", "🧠 Setup Check:\n" + "\n".join(setup_lines)])
    else:
        icon = "⚡" if act == "PARTIAL" else ("✅" if (pnl != "" and float(pnl) > 0) else "❌")
        lines = [
            f"{icon} {act}  |  {sym}  ({row.get('reason', '')})",
            "",
            f"💵 Opt Bid: {row.get('bid')}   (LTP: {row.get('ltp')})",
            f"💵 PnL: Rs {pnl}" if pnl != "" else "",
            "",
            f"📊 Spot: {row.get('spot')}  |  🕒 {ts_str}",
            f"📝 Strategy: {strat}",
        ]
        lines = [x for x in lines if x != "" or lines.count("") <= 2]
    prio_tag, prio_line = _strategy_priority(strat)
    # Conditional G1+G2+G3 promotion for proven NIFTY strategies
    if strat in ("nifty_5m_pivot_r1", "nifty_15m_or_low_sweep") and row.get("g3_pass") is True:
        prio_tag = "[P1 HIGH]"
    g3_val = row.get("g3_pass")
    is_g3_pass = ((g3_val is True) or strat.endswith("_g3") or (strat == "banknifty_5m_gapfade_snap")) and (strat != "banknifty_5m_noise_area_g3")
    trade_key = (strat, row.get("symbol", ""))
    if act == "ENTRY":
        if not is_g3_pass:
            _MUTED_TRADES.add(trade_key)
            print(f"[MUTED NON-G3] [{act}] {sym} ({strat}) — logged to CSV only")
            return
        _MUTED_TRADES.discard(trade_key)
        subj_prefix = f"⭐ [IMPORTANT · G3 PASS] {prio_tag} "
    else:
        if trade_key in _MUTED_TRADES or not (is_g3_pass or prio_tag != "[P3 LOW]"):
            _MUTED_TRADES.discard(trade_key)
            print(f"[MUTED NON-G3] [{act}] {sym} ({strat}) — logged to CSV only")
            return
        subj_prefix = ""
    notify(f"{subj_prefix}[{act}] {sym} ({strat})", "\n".join(lines))


@dataclass
class Zone30m:
    zone_type: Literal["fvg", "ifvg"]
    direction: Literal["bullish", "bearish"]
    top: float
    bottom: float
    sr_level: float
    flip_count: int = 0
    active: bool = True


class Ifvg50ptEngine:
    """5-minute stateful engine for ifvg_v2_50pt_SL120."""
    def __init__(self):
        self.b30, self.cur30 = [], None
        self.b5, self.known_sr, self.zones = [], [], []
        self.r5_hi, self.r5_lo = [], []
        self.setup_zone = self.sweep_ext = self.choch_lvl = None
        self.pos = None  # dict with key, symbol, dir, spot_sl, spot_tgt, entry_ltp, entry_ask

    def new_day(self):
        self.setup_zone = self.sweep_ext = self.choch_lvl = None
        self.pos = None

    def _on_30m(self, o, h, l, c):
        self.b30.append((o, h, l, c))
        i = len(self.b30) - 1
        n = 3
        if i >= 2 * n:
            p = i - n
            ph, pl_ = self.b30[p][1], self.b30[p][2]
            if ph == max(x[1] for x in self.b30[p - n : i + 1]):
                self.known_sr.append(ph)
            if pl_ == min(x[2] for x in self.b30[p - n : i + 1]):
                self.known_sr.append(pl_)
        rng = h - l
        br = abs(c - o) / rng if rng > 0 else 0.0
        nxt = []
        for z in self.zones:
            if not z.active:
                continue
            if z.direction == "bullish" and c < z.bottom:
                z.active = False
                if self.setup_zone is z:
                    self.setup_zone = None
                if z.flip_count < 1 and c < o and br >= 0.60 and (z.bottom - c) >= 15.0:
                    nxt.append(Zone30m("ifvg", "bearish", z.top, z.bottom, z.sr_level, 1))
            elif z.direction == "bearish" and c > z.top:
                z.active = False
                if self.setup_zone is z:
                    self.setup_zone = None
                if z.flip_count < 1 and c > o and br >= 0.60 and (c - z.top) >= 15.0:
                    nxt.append(Zone30m("ifvg", "bullish", z.top, z.bottom, z.sr_level, 1))
            else:
                nxt.append(z)
        self.zones = nxt
        if i >= 2 and self.known_sr:
            c0, c1, c2 = self.b30[i - 2], self.b30[i - 1], self.b30[i]
            if c2[2] - c0[1] >= 5.0 and c1[3] > c1[0]:
                fb, ft = c0[1], c2[2]
                if any(fb - 100 <= lvl <= ft + 100 for lvl in self.known_sr[-20:]):
                    self.zones.append(Zone30m("fvg", "bullish", ft, fb, self.known_sr[-1]))
            elif c0[2] - c2[1] >= 5.0 and c1[3] < c1[0]:
                ft, fb = c0[2], c2[1]
                if any(fb - 100 <= lvl <= ft + 100 for lvl in self.known_sr[-20:]):
                    self.zones.append(Zone30m("fvg", "bearish", ft, fb, self.known_sr[-1]))

    def step_5m(self, ts: dt.datetime, o: float, h: float, l: float, c: float, live: bool, token: str, contracts: list[dict]):
        mins = ts.hour * 60 + ts.minute - (9 * 60 + 15)
        if mins < 0:
            return
        if mins % 30 == 0 or self.cur30 is None:
            self.cur30 = [o, h, l, c]
        else:
            self.cur30[1] = max(self.cur30[1], h)
            self.cur30[2] = min(self.cur30[2], l)
            self.cur30[3] = c
        if mins % 30 == 25:  # 5m bar starting at :25/:55 closes the 30m bar
            self._on_30m(*self.cur30)

        self.b5.append((o, h, l, c))
        i = len(self.b5) - 1
        if i >= 4:
            p = i - 2
            if self.b5[p][1] == max(x[1] for x in self.b5[p - 2 : i + 1]):
                self.r5_hi.append(self.b5[p][1])
            if self.b5[p][2] == min(x[2] for x in self.b5[p - 2 : i + 1]):
                self.r5_lo.append(self.b5[p][2])

        if not live:
            return

        if self.pos is not None:
            hit_sl = (self.pos["dir"] == "long" and l <= self.pos["sl"]) or (self.pos["dir"] == "short" and h >= self.pos["sl"])
            hit_tg = (self.pos["dir"] == "long" and h >= self.pos["tgt"]) or (self.pos["dir"] == "short" and l <= self.pos["tgt"])
            hit_eod = ts.time() >= dt.time(15, 15)
            if hit_sl or hit_tg or hit_eod:
                reason = "sl" if hit_sl else ("target" if hit_tg else "eod_square_off")
                ltp, bid, ask = fetch_quote(token, self.pos["key"])
                pnl_ltp = (ltp - self.pos["entry_ltp"]) * LOT_SIZE
                pnl_real = (bid - self.pos["entry_ask"]) * LOT_SIZE
                print(f"[PAPER EXIT] {ts} ifvg_v2_50pt {self.pos['symbol']} ({reason}) | LTP={ltp} Bid={bid} | PnL_LTP=Rs{pnl_ltp:.0f} PnL_Real=Rs{pnl_real:.0f}")
                log_trade({"strategy": "ifvg_v2_50pt_SL120", "side": self.pos["opt"], "symbol": self.pos["symbol"],
                           "instrument_key": self.pos["key"], "action": "EXIT", "timestamp": ts.isoformat(),
                           "spot": c, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": bid,
                           "reason": reason, "pnl_ltp": round(pnl_ltp, 2), "pnl_realistic": round(pnl_real, 2)})
                self.pos = None
                return
            return

        if not (dt.time(9, 20) <= ts.time() <= dt.time(14, 0)) or not self.r5_hi or not self.r5_lo:
            self.setup_zone = None
            return

        if self.setup_zone is None:
            for z in reversed(self.zones):
                if z.direction == "bullish" and l <= z.top and c >= z.bottom and l < self.r5_lo[-1]:
                    self.setup_zone, self.sweep_ext, self.choch_lvl = z, l, self.r5_hi[-1]
                    break
                if z.direction == "bearish" and h >= z.bottom and c <= z.top and h > self.r5_hi[-1]:
                    self.setup_zone, self.sweep_ext, self.choch_lvl = z, h, self.r5_lo[-1]
                    break
        else:
            side = None
            if self.setup_zone.direction == "bullish":
                self.sweep_ext = min(self.sweep_ext, l)
                if c > self.choch_lvl:
                    sl = self.sweep_ext - 15.0
                    if 0 < (c - sl) <= 160.0:
                        side = ("long", "CE", sl, c + 50.0)
                    self.setup_zone = None
            else:
                self.sweep_ext = max(self.sweep_ext, h)
                if c < self.choch_lvl:
                    sl = self.sweep_ext + 15.0
                    if 0 < (sl - c) <= 160.0:
                        side = ("short", "PE", sl, c - 50.0)
                    self.setup_zone = None

            if side:
                d_str, opt, sl, tgt = side
                con = resolve_contract(contracts, ts.date(), c, opt, step=50, strike_offset=0, roll_0dte=True)
                if con:
                    ltp, bid, ask = fetch_quote(token, con["instrument_key"])
                    sym = f"NIFTY {con['expiry']} {int(con['strike_price'])} {opt}"
                    self.pos = {"key": con["instrument_key"], "symbol": sym, "opt": opt, "dir": d_str,
                                "sl": sl, "tgt": tgt, "entry_spot": c, "entry_ltp": ltp, "entry_ask": ask}
                    print(f"[PAPER ENTRY] {ts} ifvg_v2_50pt BUY {sym} @ Spot={c:.1f} | LTP={ltp} Ask={ask} (spread={ask-bid:.2f}) SL={sl:.1f} Tgt={tgt:.1f}")
                    log_trade({"strategy": "ifvg_v2_50pt_SL120", "side": opt, "symbol": sym,
                               "instrument_key": con["instrument_key"], "action": "ENTRY", "timestamp": ts.isoformat(),
                               "spot": c, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": ask, "reason": "signal",
                               "lots": "1 (65 qty)", "spot_sl": f"{sl:.1f}", "spot_tp1": f"{tgt:.1f}",
                               "wick_note": _wick_check_note(o, h, l, c, d_str == "bullish")})


class Index1015Bb15Engine:
    """5-minute stateful engine for 10:15+ Day High/Low Breakout (OTM3, BB15 TP1, 2-lot Chandelier)."""
    def __init__(self, tag: str, step: int = 100, sl_pts: float = 100.0, bb_min: float = 100.0,
                 bb_max: float = 250.0, alloc_pct: float = 0.20, starting_cash: float = 100000.0):
        self.tag = tag
        self.step = step
        self.sl_pts = sl_pts
        self.bb_min = bb_min
        self.bb_max = bb_max
        self.alloc_pct = alloc_pct
        self.cash = starting_cash
        self.ema20: Optional[float] = None
        self.cur15 = None
        self.closes15: list[float] = []
        self.prev15_c: Optional[float] = None
        self.atr15: Optional[float] = None
        self.day_hi: Optional[float] = None
        self.day_lo: Optional[float] = None
        self.traded_today = False
        self.pos = None

    def _bb15_bands(self):
        if len(self.closes15) < 20:
            return None, None
        w = self.closes15[-20:]
        mu = sum(w) / 20.0
        sd = (sum((x - mu) ** 2 for x in w) / 20.0) ** 0.5
        return mu + 2.0 * sd, mu - 2.0 * sd

    def new_day(self):
        self.cur15 = None
        self.day_hi = self.day_lo = None
        self.traded_today = False
        self.pos = None

    def step_5m(self, ts: dt.datetime, o: float, h: float, l: float, c: float, live: bool, token: str, contracts: list[dict]):
        mins = ts.hour * 60 + ts.minute - (9 * 60 + 15)
        if mins < 0:
            return
        if mins % 15 == 0 or self.cur15 is None:
            self.cur15 = [o, h, l, c]
        else:
            self.cur15[1], self.cur15[2], self.cur15[3] = max(self.cur15[1], h), min(self.cur15[2], l), c
        if mins % 15 == 10:  # 5m bar starting at :10/:25/:40/:55 closes 15m bar
            _, ch15, cl15, cc15 = self.cur15
            self.closes15.append(cc15)
            pc15 = self.prev15_c if self.prev15_c is not None else cc15
            tr15 = max(ch15 - cl15, abs(ch15 - pc15), abs(cl15 - pc15))
            self.atr15 = tr15 if self.atr15 is None else ((1.0 / 14.0) * tr15 + (13.0 / 14.0) * self.atr15)
            self.prev15_c = cc15

        self.ema20 = c if self.ema20 is None else ((2.0 / 21.0) * c + (19.0 / 21.0) * self.ema20)

        if live and self.pos is not None:
            p = self.pos
            is_l = p["dir"] == "long"
            p["ext"] = max(p["ext"], h) if is_l else min(p["ext"], l)
            hit_sl = (is_l and l <= p["sl"]) or (not is_l and h >= p["sl"])
            hit_eod = ts.time() >= dt.time(15, 15)
            if hit_sl or hit_eod:
                reason = "eod" if hit_eod else ("be_or_trail" if p["t1_hit"] else "sl")
                ltp, bid, ask = fetch_quote(token, p["key"])
                qty = p["rem_lots"] * p["lot_size"]
                pnl_ltp = (ltp - p["entry_ltp"]) * qty
                pnl_real = (bid - p["entry_ask"]) * qty
                self.cash += pnl_real
                print(f"[PAPER EXIT] {ts} {self.tag} {p['symbol']} ({reason}) x{p['rem_lots']} | LTP={ltp} Bid={bid} | PnL_Real=Rs{pnl_real:.0f}")
                log_trade({"strategy": self.tag, "side": p["opt"], "symbol": p["symbol"],
                           "instrument_key": p["key"], "action": "EXIT", "timestamp": ts.isoformat(),
                           "spot": c, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": bid,
                           "reason": reason, "pnl_ltp": round(pnl_ltp, 2), "pnl_realistic": round(pnl_real, 2)})
                self.pos = None
                return


            if not p["t1_hit"] and ((is_l and h >= p["entry_spot"] + p["t1_pts"]) or (not is_l and l <= p["entry_spot"] - p["t1_pts"])):
                half = p["half_lots"]
                p["t1_hit"] = True
                p["sl"] = p["entry_spot"]
                if half > 0:
                    ltp, bid, ask = fetch_quote(token, p["key"])
                    qty = half * p["lot_size"]
                    pnl_ltp = (ltp - p["entry_ltp"]) * qty
                    pnl_real = (bid - p["entry_ask"]) * qty
                    self.cash += pnl_real
                    p["rem_lots"] -= half
                    print(f"[PAPER PARTIAL] {ts} {self.tag} {p['symbol']} (t1_partial) x{half} | LTP={ltp} Bid={bid} | PnL_Real=Rs{pnl_real:.0f}")
                    log_trade({"strategy": self.tag, "side": p["opt"], "symbol": p["symbol"],
                               "instrument_key": p["key"], "action": "PARTIAL", "timestamp": ts.isoformat(),
                               "spot": c, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": bid,
                               "reason": "t1_partial", "pnl_ltp": round(pnl_ltp, 2), "pnl_realistic": round(pnl_real, 2)})

            if p["t1_hit"] and self.atr15:
                trail = (p["ext"] - 1.5 * self.atr15) if is_l else (p["ext"] + 1.5 * self.atr15)
                p["sl"] = max(p["sl"], trail) if is_l else min(p["sl"], trail)
            return

        prev_hi, prev_lo = self.day_hi, self.day_lo
        self.day_hi = h if self.day_hi is None else max(self.day_hi, h)
        self.day_lo = l if self.day_lo is None else min(self.day_lo, l)

        if not live or not (dt.time(10, 15) <= ts.time() <= dt.time(14, 0)) or self.traded_today or prev_hi is None or prev_lo is None:
            return

        direction = None
        if c > prev_hi and o <= prev_hi and c > self.ema20:
            direction = "long"
        elif c < prev_lo and o >= prev_lo and c < self.ema20:
            direction = "short"
        if direction is None:
            return

        opt = "CE" if direction == "long" else "PE"
        offset = 3 if direction == "long" else -3
        bb_up, bb_dn = self._bb15_bands()
        t1_pts = (self.bb_min + self.bb_max) * 0.5
        if bb_up is not None:
            raw_t = (bb_up - c) if direction == "long" else (c - bb_dn)
            t1_pts = max(self.bb_min, min(self.bb_max, raw_t))
        con = resolve_contract(contracts, ts.date(), c, opt, step=self.step, strike_offset=offset, roll_0dte=True)
        if con:
            ltp, bid, ask = fetch_quote(token, con["instrument_key"])
            lot_sz = int(con.get("lot_size") or 20)
            px = ask if ask > 0 else ltp
            if px <= 0:
                return
            # Fixed 1-lot cap (prevents 4+ lot OTM-3 spikes on small accounts; see HARDCODED_DECISIONS.md)
            lots = 1
            sym = f"{self.tag.split('_')[0].upper()} {con['expiry']} {int(con['strike_price'])} {opt}"
            sl = (c - self.sl_pts) if direction == "long" else (c + self.sl_pts)
            self.pos = {"key": con["instrument_key"], "symbol": sym, "opt": opt, "dir": direction,
                        "sl": sl, "t1_pts": t1_pts, "entry_spot": c, "ext": c, "t1_hit": False, "entry_ltp": ltp, "entry_ask": ask,
                        "lot_size": lot_sz, "half_lots": lots // 2, "rem_lots": lots}
            self.traded_today = True
            print(f"[PAPER ENTRY] {ts} {self.tag} BUY {sym} x{lots} @ Spot={c:.1f} | LTP={ltp} Ask={ask} (spread={ask-bid:.2f}) SL={sl:.1f} T1={t1_pts:.0f}")
            log_trade({"strategy": self.tag, "side": opt, "symbol": sym,
                       "instrument_key": con["instrument_key"], "action": "ENTRY", "timestamp": ts.isoformat(),
                       "spot": c, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": ask, "reason": "signal",
                       "lots": f"{lots} ({lots * lot_sz} qty, 50/50 split)",
                       "spot_sl": f"{sl:.1f}",
                       "spot_tp1": f"{(c + t1_pts) if direction == 'long' else (c - t1_pts):.1f} (+1.5x ATR15 runner)",
                       "wick_note": _wick_check_note(o, h, l, c, direction == "long")})


class MarketLabEngine:
    """Pure-Python causal engine for market-lab strategies (CPR breakout, Opening drive, NR7+ORB, BOS, Order block)."""
    def __init__(self, tag: str, rule: str, tf_min: int, exit_mode: str = "trail", step: int = 50, lot_size: int = 65):
        self.tag = tag
        self.rule = rule
        self.tf_min = tf_min
        self.exit_mode = exit_mode
        self.step = step
        self.lot_size = lot_size

        self.cur_bar = None
        self.bars: list[tuple[dt.datetime, float, float, float, float]] = []
        self.atr: Optional[float] = None
        self.prev_c: Optional[float] = None
        self.low3: list[float] = []
        self.high3: list[float] = []

        # Daily / CPR / NR7 state
        self.cur_day: Optional[dt.date] = None
        self.day_o = self.day_h = self.day_l = self.day_c = None
        self.prev_day_c: Optional[float] = None
        self.prev_rng_pct: Optional[float] = None
        self.daily_ranges: list[float] = []
        self.daily_rng_pcts: list[float] = []
        self.is_nr7 = False
        self.cpr_top: Optional[float] = None
        self.cpr_bot: Optional[float] = None
        self.or15_h: Optional[float] = None
        self.or15_l: Optional[float] = None
        self.orb_pend: Optional[str] = None
        self.day_bar_idx = 0

        # Swing / BOS / Order-block / Double-bottom state
        self.swh: Optional[float] = None
        self.swl: Optional[float] = None
        self.day_lows: list[float] = []
        self.day_highs: list[float] = []
        self.ob_long: Optional[tuple[float, float, int]] = None   # (hi, lo, born_idx)
        self.ob_short: Optional[tuple[float, float, int]] = None  # (hi, lo, born_idx)

        # Intraday trend, pivots, BB squeeze, HOD/LOD state
        self.ema20: Optional[float] = None
        self.ema21: Optional[float] = None
        self.ema50: Optional[float] = None
        self.vwap_sum = 0.0
        self.vwap_cnt = 0
        self.pdh: Optional[float] = None
        self.pdl: Optional[float] = None
        self.r1: Optional[float] = None
        self.s1: Optional[float] = None
        self.hod: Optional[float] = None
        self.lod: Optional[float] = None
        self.prev_squeeze = False

        self.traded_today = False
        self.pos: Optional[dict] = None

    def new_day(self):
        if self.day_h is not None and self.day_l is not None and self.day_c is not None:
            rng = self.day_h - self.day_l
            self.daily_ranges.append(rng)
            self.prev_day_c = self.day_c
            self.prev_rng_pct = (rng / self.day_o * 100.0) if (self.day_o and self.day_o > 0) else None
            if self.prev_rng_pct is not None:
                self.daily_rng_pcts.append(self.prev_rng_pct)
            if len(self.daily_ranges) >= 7:
                self.is_nr7 = rng <= min(self.daily_ranges[-7:])
            self.pdh, self.pdl = self.day_h, self.day_l
            pp = (self.day_h + self.day_l + self.day_c) / 3.0
            bc = (self.day_h + self.day_l) / 2.0
            tc = 2.0 * pp - bc
            self.cpr_top = max(tc, bc)
            self.cpr_bot = min(tc, bc)
            self.r1 = 2.0 * pp - self.day_l
            self.s1 = 2.0 * pp - self.day_h
        self.cur_bar = None
        self.day_o = self.day_h = self.day_l = self.day_c = None
        self.or15_h = self.or15_l = None
        self.orb_pend = None
        self.day_bar_idx = 0
        self.vwap_sum = 0.0
        self.vwap_cnt = 0
        self.hod = self.lod = None
        self.day_lows = []
        self.day_highs = []
        self.ob_long = self.ob_short = None
        self.traded_today = False
        self.pos = None

    def _on_tf_bar(self, ts: dt.datetime, o: float, h: float, l: float, c: float) -> Optional[tuple[str, float]]:
        tr = (h - l) if self.prev_c is None else max(h - l, abs(h - self.prev_c), abs(l - self.prev_c))
        self.atr = tr if self.atr is None else ((1.0 / 14.0) * tr + (13.0 / 14.0) * self.atr)
        self.ema20 = c if self.ema20 is None else (2.0 / 21.0) * c + (19.0 / 21.0) * self.ema20
        self.ema21 = c if self.ema21 is None else (2.0 / 22.0) * c + (20.0 / 22.0) * self.ema21
        self.ema50 = c if self.ema50 is None else (2.0 / 51.0) * c + (49.0 / 51.0) * self.ema50
        self.vwap_sum += (h + l + c) / 3.0
        self.vwap_cnt += 1
        vwap = self.vwap_sum / self.vwap_cnt
        hod_prev, lod_prev = self.hod, self.lod
        self.hod = h if self.hod is None else max(self.hod, h)
        self.lod = l if self.lod is None else min(self.lod, l)
        prev_c_val = self.prev_c
        self.prev_c = c
        self.bars.append((ts, o, h, l, c))
        self.low3.append(l)
        self.high3.append(h)
        if len(self.low3) > 3:
            self.low3.pop(0)
            self.high3.pop(0)

        i = len(self.bars) - 1
        prev_swh, prev_swl = self.swh, self.swl
        if i >= 4:
            p = i - 2
            if self.bars[p][2] == max(x[2] for x in self.bars[p - 2 : i + 1]):
                self.swh = self.bars[p][2]
                if self.swh != prev_swh:
                    self.day_highs = self.day_highs[-1:] + [self.swh]
            if self.bars[p][3] == min(x[3] for x in self.bars[p - 2 : i + 1]):
                self.swl = self.bars[p][3]
                if self.swl != prev_swl:
                    self.day_lows = self.day_lows[-1:] + [self.swl]

        nb15 = max(1, 15 // self.tf_min)
        if self.day_bar_idx < nb15:
            self.or15_h = h if self.or15_h is None else max(self.or15_h, h)
            self.or15_l = l if self.or15_l is None else min(self.or15_l, l)
        k_idx = self.day_bar_idx
        self.day_bar_idx += 1

        # BB / Keltner squeeze state (updated every bar so prev_squeeze is causal)
        was_squeeze = self.prev_squeeze
        bbu = bbl = bbm = None
        if len(self.bars) >= 20 and self.atr is not None:
            closes20 = [x[4] for x in self.bars[-20:]]
            bbm = sum(closes20) / 20.0
            sd = (sum((x - bbm) ** 2 for x in closes20) / 19.0) ** 0.5
            bbu, bbl = bbm + 2.0 * sd, bbm - 2.0 * sd
            kcu, kcl = self.ema20 + 1.5 * self.atr, self.ema20 - 1.5 * self.atr
            self.prev_squeeze = (bbu < kcu) and (bbl > kcl)

        if self.atr is None or self.atr <= 0 or prev_c_val is None or i < 3:
            return None

        atr = self.atr
        rng = h - l
        body = abs(c - o)
        trend_up = (c > vwap) and (self.ema21 > self.ema50)
        trend_dn = (c < vwap) and (self.ema21 < self.ema50)
        low3 = min(self.low3)
        high3 = max(self.high3)

        if self.rule == "cpr_breakout":
            if self.cpr_top is None or self.cpr_bot is None or c <= 0:
                return None
            narrow = (self.cpr_top - self.cpr_bot) / c < 0.004
            if not narrow:
                return None
            if c > self.cpr_top and prev_c_val <= self.cpr_top:
                return ("long", min(self.cpr_bot, low3) - 0.1 * atr)
            if c < self.cpr_bot and prev_c_val >= self.cpr_bot:
                return ("short", max(self.cpr_top, high3) + 0.1 * atr)

        elif self.rule == "open_drive":
            if k_idx == 0 and rng > atr and body > 0.7 * rng:
                gap = (o / prev_c_val - 1.0) * 100.0
                if c > o and gap > -0.2:
                    return ("long", l)
                if c < o and gap < 0.2:
                    return ("short", h)

        elif self.rule == "nr7_orb":
            if not self.is_nr7 or self.or15_h is None or self.or15_l is None or k_idx < nb15:
                return None
            mid = 0.5 * (self.or15_h + self.or15_l)
            if c > self.or15_h and prev_c_val <= self.or15_h and (self.tf_min == 30 or trend_up):
                return ("long", mid)
            if c < self.or15_l and prev_c_val >= self.or15_l and (self.tf_min == 30 or trend_dn):
                return ("short", mid)

        elif self.rule == "pivot_r1":
            if k_idx <= 0 or self.r1 is None or self.s1 is None:
                return None
            if trend_up and c > self.r1 and prev_c_val <= self.r1:
                return ("long", low3 - 0.2 * atr)
            if trend_dn and c < self.s1 and prev_c_val >= self.s1:
                return ("short", high3 + 0.2 * atr)

        elif self.rule == "pdh_break":
            if k_idx <= 0 or self.pdh is None or self.pdl is None:
                return None
            if trend_up and c > self.pdh and prev_c_val <= self.pdh:
                return ("long", low3 - 0.2 * atr)
            if trend_dn and c < self.pdl and prev_c_val >= self.pdl:
                return ("short", high3 + 0.2 * atr)

        elif self.rule == "or_low_sweep":
            if k_idx < nb15 or self.or15_h is None or self.or15_l is None:
                return None
            if trend_up and l < self.or15_l and c > self.or15_l:
                return ("long", l - 0.1 * atr)
            if trend_dn and h > self.or15_h and c < self.or15_h:
                return ("short", h + 0.1 * atr)

        elif self.rule == "bb_squeeze":
            if not was_squeeze or bbu is None or bbl is None or bbm is None:
                return None
            if trend_up and c > bbu:
                return ("long", bbm)
            if trend_dn and c < bbl:
                return ("short", bbm)

        elif self.rule == "marubozu_hod":
            if hod_prev is None or lod_prev is None or rng <= 1.2 * atr or body < 0.8 * rng:
                return None
            if trend_up and c > o and c > hod_prev:
                return ("long", l)
            if trend_dn and c < o and c < lod_prev:
                return ("short", h)

        elif self.rule == "bos":
            if self.swh is not None and rng > 0 and body > 0.6 * rng:
                if c > self.swh and prev_c_val <= self.swh and self.swl is not None:
                    return ("long", self.swl - 0.1 * atr)
                if self.swl is not None and c < self.swl and prev_c_val >= self.swl:
                    return ("short", self.swh + 0.1 * atr)

        elif self.rule == "order_block":
            # Expire stale zones (>30 bars or closed through)
            if self.ob_long is not None and (i - self.ob_long[2] > 30 or c < self.ob_long[1]):
                self.ob_long = None
            if self.ob_short is not None and (i - self.ob_short[2] > 30 or c > self.ob_short[0]):
                self.ob_short = None

            bos_l = self.swh is not None and rng > 0 and body > 0.6 * rng and c > self.swh and prev_c_val <= self.swh
            bos_s = self.swl is not None and rng > 0 and body > 0.6 * rng and c < self.swl and prev_c_val >= self.swl
            if bos_l:
                for j in range(i - 1, max(i - 12, -1), -1):
                    if self.bars[j][0].date() == ts.date() and self.bars[j][4] < self.bars[j][1]:
                        self.ob_long = (self.bars[j][2], self.bars[j][3], i)
                        break
            elif bos_s:
                for j in range(i - 1, max(i - 12, -1), -1):
                    if self.bars[j][0].date() == ts.date() and self.bars[j][4] > self.bars[j][1]:
                        self.ob_short = (self.bars[j][2], self.bars[j][3], i)
                        break
            elif self.ob_long is not None and l <= self.ob_long[0] and c > self.ob_long[0]:
                sl = self.ob_long[1] - 0.1 * atr
                self.ob_long = None
                return ("long", sl)
            elif self.ob_short is not None and h >= self.ob_short[1] and c < self.ob_short[1]:
                sl = self.ob_short[0] + 0.1 * atr
                self.ob_short = None
                return ("short", sl)

        elif self.rule == "double_bottom":
            if (
                len(self.day_lows) == 2 and abs(self.day_lows[0] - self.day_lows[1]) < 0.3 * atr
                and self.swh is not None and c > self.swh and prev_c_val <= self.swh
                and self.swh > max(self.day_lows[0], self.day_lows[1]) + 0.5 * atr
            ):
                sl = min(self.day_lows[0], self.day_lows[1]) - 0.1 * atr
                self.day_lows = []
                return ("long", sl)
            if (
                len(self.day_highs) == 2 and abs(self.day_highs[0] - self.day_highs[1]) < 0.3 * atr
                and self.swl is not None and c < self.swl and prev_c_val >= self.swl
                and self.swl < min(self.day_highs[0], self.day_highs[1]) - 0.5 * atr
            ):
                sl = max(self.day_highs[0], self.day_highs[1]) + 0.1 * atr
                self.day_highs = []
                return ("short", sl)

        if self.rule == "orb_2bar" and k_idx >= 1 and self.or15_h is not None and self.or15_l is not None:
            if self.orb_pend == "long" and c > self.or15_h and c > o:
                self.orb_pend = None
                return ("long", c - 0.75 * (c - self.or15_l))
            if self.orb_pend == "short" and c < self.or15_l and c < o:
                self.orb_pend = None
                return ("short", c + 0.75 * (self.or15_h - c))
            self.orb_pend = None
            if ts.hour < 14:
                if c > self.or15_h and c > o:
                    self.orb_pend = "long"
                elif c < self.or15_l and c < o:
                    self.orb_pend = "short"

        return None

    def check_live_spot(self, spot: float, ts: dt.datetime, token: str) -> None:
        """Check live spot against open position SL/TP between bar closes so exits alert immediately."""
        if self.pos is None or spot <= 0:
            return
        p = self.pos
        is_l = p["dir"] == "long"
        hit_sl = (is_l and spot <= p["sl"]) or (not is_l and spot >= p["sl"])
        hit_tp = p.get("tp") is not None and ((is_l and spot >= p["tp"]) or (not is_l and spot <= p["tp"]))
        if not (hit_sl or hit_tp):
            return
        reason = "target" if hit_tp else ("be_or_trail" if p["be_hit"] else "sl")
        ltp, bid, ask = fetch_quote(token, p["key"])
        pnl_ltp = (ltp - p["entry_ltp"]) * self.lot_size
        pnl_real = (bid - p["entry_ask"]) * self.lot_size
        print(f"[PAPER EXIT LIVE] {ts} {self.tag} {p['symbol']} ({reason}) | Spot={spot:.1f} | LTP={ltp} Bid={bid} | PnL_Real=Rs{pnl_real:.0f}")
        log_trade({"strategy": self.tag, "side": p["opt"], "symbol": p["symbol"],
                   "instrument_key": p["key"], "action": "EXIT", "timestamp": ts.isoformat(),
                   "spot": spot, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": bid,
                   "reason": reason, "pnl_ltp": round(pnl_ltp, 2), "pnl_realistic": round(pnl_real, 2)})
        self.pos = None

    def step_5m(self, ts: dt.datetime, o: float, h: float, l: float, c: float, live: bool, token: str, contracts: list[dict]):
        mins = ts.hour * 60 + ts.minute - (9 * 60 + 15)
        if mins < 0:
            return
        self.day_o = o if self.day_o is None else self.day_o
        self.day_h = h if self.day_h is None else max(self.day_h, h)
        self.day_l = l if self.day_l is None else min(self.day_l, l)
        self.day_c = c

        # Update open position on 5m bar
        if live and self.pos is not None:
            p = self.pos
            is_l = p["dir"] == "long"
            p["ext"] = max(p["ext"], h) if is_l else min(p["ext"], l)
            hit_sl = (is_l and l <= p["sl"]) or (not is_l and h >= p["sl"])
            hit_tp = p.get("tp") is not None and ((is_l and h >= p["tp"]) or (not is_l and l <= p["tp"]))
            hit_eod = ts.time() >= dt.time(15, 15)
            if hit_sl or hit_tp or hit_eod:
                reason = "eod" if hit_eod else ("target" if hit_tp else ("be_or_trail" if p["be_hit"] else "sl"))
                ltp, bid, ask = fetch_quote(token, p["key"])
                pnl_ltp = (ltp - p["entry_ltp"]) * self.lot_size
                pnl_real = (bid - p["entry_ask"]) * self.lot_size
                print(f"[PAPER EXIT] {ts} {self.tag} {p['symbol']} ({reason}) | LTP={ltp} Bid={bid} | PnL_Real=Rs{pnl_real:.0f}")
                log_trade({"strategy": self.tag, "side": p["opt"], "symbol": p["symbol"],
                           "instrument_key": p["key"], "action": "EXIT", "timestamp": ts.isoformat(),
                           "spot": c, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": bid,
                           "reason": reason, "pnl_ltp": round(pnl_ltp, 2), "pnl_realistic": round(pnl_real, 2)})
                self.pos = None
                return

            if self.exit_mode == "trail" and self.atr:
                if not p["be_hit"] and ((is_l and h >= p["ent"] + p["r"]) or (not is_l and l <= p["ent"] - p["r"])):
                    p["be_hit"] = True
                    p["sl"] = max(p["sl"], p["ent"]) if is_l else min(p["sl"], p["ent"])
                if p["be_hit"]:
                    tr_sl = (p["ext"] - 2.5 * self.atr) if is_l else (p["ext"] + 2.5 * self.atr)
                    p["sl"] = max(p["sl"], tr_sl) if is_l else min(p["sl"], tr_sl)
            elif self.exit_mode in ("be05_rr15", "be06_rr15", "be06_rr2"):
                be_mult = 0.5 if self.exit_mode == "be05_rr15" else 0.6
                if not p["be_hit"] and ((is_l and h >= p["ent"] + be_mult * p["r"]) or (not is_l and l <= p["ent"] - be_mult * p["r"])):
                    p["be_hit"] = True
                    p["sl"] = max(p["sl"], p["ent"]) if is_l else min(p["sl"], p["ent"])
            elif self.exit_mode in ("step_lock", "step_lock_td") and p["r"] > 0:
                fav = ((p["ext"] - p["ent"]) if is_l else (p["ent"] - p["ext"])) / p["r"]
                step = 0.5 if (self.exit_mode == "step_lock_td" and ts.time() >= dt.time(14, 15)) else 1.0
                if fav >= step:
                    lock = (int(fav / step) - 1) * step * p["r"]
                    if lock >= 0:
                        p["be_hit"] = True
                        p["sl"] = max(p["sl"], p["ent"] + lock) if is_l else min(p["sl"], p["ent"] - lock)

        if mins % self.tf_min == 0 or self.cur_bar is None:
            self.cur_bar = [ts, o, h, l, c]
        else:
            self.cur_bar[2] = max(self.cur_bar[2], h)
            self.cur_bar[3] = min(self.cur_bar[3], l)
            self.cur_bar[4] = c

        if mins % self.tf_min != (self.tf_min - 5):
            return

        sig = self._on_tf_bar(*self.cur_bar)
        if not live or sig is None or self.traded_today or self.pos is not None:
            return
        if not (dt.time(9, 45) <= ts.time() <= dt.time(14, 30)):
            return

        direction, sl = sig
        if self.tag.endswith("_08r") and (h - l) > 0:
            wick_ratio = ((h - c) / (h - l)) if direction == "long" else ((c - l) / (h - l))
            if wick_ratio > 0.35:
                return
        r = (c - sl) if direction == "long" else (sl - c)
        if self.atr is None or r <= 0.1 * self.atr:
            return

        opt = "CE" if direction == "long" else "PE"
        con = resolve_contract(contracts, ts.date(), c, opt, step=self.step, strike_offset=-1, roll_0dte=True)
        if con:
            ltp, bid, ask = fetch_quote(token, con["instrument_key"])
            sym_pfx = self.tag.split("_")[0].upper()
            sym = f"{sym_pfx} {con['expiry']} {int(con['strike_price'])} {opt}"
            tp_spot = None
            if self.exit_mode == "rr08":
                tp_spot = c + 0.8 * r if direction == "long" else c - 0.8 * r
                tp_desc = f"{tp_spot:.1f} (0.8R)"
            elif self.exit_mode in ("rr15", "be05_rr15", "be06_rr15"):
                tp_spot = c + 1.5 * r if direction == "long" else c - 1.5 * r
                be_note = "BE@0.5R->" if self.exit_mode == "be05_rr15" else ("BE@0.6R->" if self.exit_mode == "be06_rr15" else "")
                tp_desc = f"{tp_spot:.1f} ({be_note}1.5R)"
            elif self.exit_mode in ("rr2", "be06_rr2"):
                tp_spot = c + 2.0 * r if direction == "long" else c - 2.0 * r
                be_note = "BE@0.6R->" if self.exit_mode == "be06_rr2" else ""
                tp_desc = f"{tp_spot:.1f} ({be_note}2R)"
            elif self.exit_mode == "rr3":
                tp_spot = c + 3.0 * r if direction == "long" else c - 3.0 * r
                tp_desc = f"{tp_spot:.1f} (3R)"
            elif self.exit_mode == "trail":
                tp_desc = f"BE @ +1R ({r:.0f}pts) / Trail 2.5x ATR"
            elif self.exit_mode == "step_lock":
                tp_desc = f"Step-Lock (BE@1R, +1R@2R, +2R@3R | R={r:.0f}pts)"
            elif self.exit_mode == "step_lock_td":
                tp_desc = f"Step-Lock TD (1R steps, 0.5R >=14:15 | R={r:.0f}pts)"
            else:
                tp_desc = "EOD 15:15 IST"
            self.pos = {"key": con["instrument_key"], "symbol": sym, "opt": opt, "dir": direction,
                        "ent": c, "sl": sl, "tp": tp_spot, "r": r, "ext": h if direction == "long" else l,
                        "be_hit": False, "entry_ltp": ltp, "entry_ask": ask}
            self.traded_today = True
            g1_ok = ts.time() < dt.time(12, 30)
            gp = ((self.day_o - self.prev_day_c) / self.prev_day_c * 100.0) if (self.day_o and self.prev_day_c and self.prev_day_c > 0) else 0.0
            gap_al = gp if direction == "long" else -gp
            g2_ok = gap_al >= -0.15
            g3_ok = (self.prev_rng_pct is not None and self.prev_rng_pct < 1.15)
            g3_pass = bool(g1_ok and g2_ok and g3_ok)
            if g3_pass:
                g3_note = f"🟢 G3 PASS (<12:30, gap {gap_al:+.2f}%, prevR {self.prev_rng_pct:.2f}%)"
            else:
                fails = []
                if not g1_ok: fails.append(">=12:30")
                if not g2_ok: fails.append(f"gap {gap_al:+.2f}%")
                if not g3_ok: fails.append(f"prevR {self.prev_rng_pct:.2f}%" if self.prev_rng_pct is not None else "prevR N/A")
                g3_note = f"⚠️ G3 FAIL ({', '.join(fails)})"
            if self.prev_rng_pct is not None and len(self.daily_rng_pcts) >= 6:
                rv5_pct = sum(self.daily_rng_pcts[-6:-1]) / 5.0
                if rv5_pct > 0:
                    ratio_rv = self.prev_rng_pct / rv5_pct
                    if ratio_rv < 1.0:
                        g3_note += f" | 🔥 COILED SPRING (prevR {ratio_rv:.2f}x RV5)"
            print(f"[PAPER ENTRY] {ts} {self.tag} BUY {sym} @ Spot={c:.1f} | LTP={ltp} Ask={ask} SL={sl:.1f} ({tp_desc}) | {g3_note}")
            log_trade({"strategy": self.tag, "side": opt, "symbol": sym,
                       "instrument_key": con["instrument_key"], "action": "ENTRY", "timestamp": ts.isoformat(),
                       "spot": c, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": ask, "reason": "signal",
                       "lots": f"1 ({self.lot_size} qty)", "spot_sl": f"{sl:.1f}", "spot_tp1": tp_desc,
                       "g3_pass": g3_pass,
                       "wick_note": f"{_wick_check_note(o, h, l, c, direction == 'long')} | {g3_note}"})


class SensexFutEmaVwapEngine:
    """5-minute SENSEX FUT EMA 9/15 + Session VWAP crossover engine (11:30-14:00, MaxR=200, 2R target)."""
    def __init__(self, tag: str = "sensex_fut_5m_ema_vwap", step: int = 100, lot_size: int = 20):
        self.tag = tag
        self.step = step
        self.lot_size = lot_size
        self.pv = self.vv = 0.0
        self.e9 = self.e15 = self.pe9 = self.pe15 = None
        self.lows: list[float] = []
        self.highs: list[float] = []
        self.cross_dir = 0
        self.cross_age = 0
        self.sig_dir = 0
        self.sig_lvl = self.sig_sl = None
        self.traded_today = False
        self.pos: Optional[dict] = None

    def new_day(self):
        self.pv = self.vv = 0.0
        self.lows = []
        self.highs = []
        self.cross_dir = self.cross_age = 0
        self.sig_dir = 0
        self.sig_lvl = self.sig_sl = None
        self.traded_today = False
        self.pos = None

    def step_5m(self, ts: dt.datetime, o: float, h: float, l: float, c: float, v: float, live: bool, token: str, contracts: list[dict], spot_ref: Optional[float] = None):
        self.pv += ((h + l + c) / 3.0) * v
        self.vv += v
        vwap = self.pv / self.vv if self.vv > 0 else c
        self.pe9, self.pe15 = self.e9, self.e15
        self.e9 = c if self.e9 is None else (2.0 / 10.0) * c + (8.0 / 10.0) * self.e9
        self.e15 = c if self.e15 is None else (2.0 / 16.0) * c + (14.0 / 16.0) * self.e15
        self.lows.append(l)
        self.highs.append(h)

        if live and self.pos is not None:
            p = self.pos
            is_l = p["dir"] == "long"
            hit_sl = (is_l and l <= p["sl"]) or (not is_l and h >= p["sl"])
            hit_tp = (is_l and h >= p["tp"]) or (not is_l and l <= p["tp"])
            hit_eod = ts.time() >= dt.time(15, 15)
            if hit_sl or hit_tp or hit_eod:
                reason = "eod" if hit_eod else ("target" if hit_tp else "sl")
                ltp, bid, ask = fetch_quote(token, p["key"])
                pnl_ltp = (ltp - p["entry_ltp"]) * self.lot_size
                pnl_real = (bid - p["entry_ask"]) * self.lot_size
                log_trade({"strategy": self.tag, "side": p["opt"], "symbol": p["symbol"],
                           "instrument_key": p["key"], "action": "EXIT", "timestamp": ts.isoformat(),
                           "spot": c, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": bid,
                           "reason": reason, "pnl_ltp": round(pnl_ltp, 2), "pnl_realistic": round(pnl_real, 2)})
                self.pos = None
                return
            return

        hm = ts.hour * 100 + ts.minute
        if self.traded_today or self.pe9 is None or self.pe15 is None or not (1130 <= hm < 1400):
            return

        if live and self.sig_dir != 0:
            direction = None
            sl = self.sig_sl
            if self.sig_dir == 1 and c > self.sig_lvl and c > o:
                r = c - sl
                if 5.0 <= r <= 200.0:
                    direction = "long"
            elif self.sig_dir == -1 and c < self.sig_lvl and c < o:
                r = sl - c
                if 5.0 <= r <= 200.0:
                    direction = "short"
            self.sig_dir = 0
            if direction:
                opt = "CE" if direction == "long" else "PE"
                strike_ref = spot_ref if (spot_ref is not None and spot_ref > 0) else c
                con = resolve_contract(contracts, ts.date(), strike_ref, opt, step=self.step, strike_offset=0, roll_0dte=True)
                if con:
                    ltp, bid, ask = fetch_quote(token, con["instrument_key"])
                    sym = f"SENSEX {con['expiry']} {int(con['strike_price'])} {opt}"
                    r = (c - sl) if direction == "long" else (sl - c)
                    tp = c + 2.0 * r if direction == "long" else c - 2.0 * r
                    self.pos = {"key": con["instrument_key"], "symbol": sym, "opt": opt, "dir": direction,
                                "ent": c, "sl": sl, "tp": tp, "entry_ltp": ltp, "entry_ask": ask}
                    self.traded_today = True
                    log_trade({"strategy": self.tag, "side": opt, "symbol": sym,
                               "instrument_key": con["instrument_key"], "action": "ENTRY", "timestamp": ts.isoformat(),
                               "spot": c, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": ask, "reason": "signal",
                               "lots": f"1 ({self.lot_size} qty)", "spot_sl": f"{sl:.1f}", "spot_tp1": f"{tp:.1f} (2R)",
                               "wick_note": _wick_check_note(o, h, l, c, direction == "long")})
            return

        if self.pe9 <= self.pe15 and self.e9 > self.e15:
            self.cross_dir, self.cross_age = 1, 0
        elif self.pe9 >= self.pe15 and self.e9 < self.e15:
            self.cross_dir, self.cross_age = -1, 0
        elif self.cross_dir != 0:
            self.cross_age += 1
            if self.cross_age > 6:
                self.cross_dir = 0

        if self.cross_dir == 1 and c > o and c > self.e9 and c > self.e15 and c > vwap and len(self.lows) >= 3:
            sl = min(self.lows[-3:])
            if 5.0 <= (h - sl) <= 200.0:
                self.sig_dir, self.sig_lvl, self.sig_sl, self.cross_dir = 1, h, sl, 0
        elif self.cross_dir == -1 and c < o and c < self.e9 and c < self.e15 and c < vwap and len(self.highs) >= 3:
            sl = max(self.highs[-3:])
            if 5.0 <= (sl - l) <= 200.0:
                self.sig_dir, self.sig_lvl, self.sig_sl, self.cross_dir = -1, l, sl, 0


class IvLowBreakPeEngine:
    """5m Low-IV (rolling 20d India VIX <= Q25) + OR45-low red breakdown PE buyer (2.0R target, 1 lot)."""
    def __init__(self, tag: str, step: int, lot_size: int, sym_prefix: str,
                 r_pct: float = 0.0025, be_only_eod: bool = False, use_g3: bool = False):
        self.tag = tag
        self.step = step
        self.lot_size = lot_size
        self.sym_prefix = sym_prefix
        self.r_pct = r_pct
        self.be_only_eod = be_only_eod
        self.use_g3 = use_g3
        self.or45_l: Optional[float] = None
        self.highs: list[float] = []
        self.prev_c: Optional[float] = None
        self.traded_today = False
        self.pos: Optional[dict] = None

    def new_day(self):
        self.or45_l = None
        self.highs = []
        self.prev_c = None
        self.traded_today = False
        self.pos = None

    def check_live_spot(self, spot: float, ts: dt.datetime, token: str) -> None:
        if self.pos is None or spot <= 0:
            return
        p = self.pos
        hit_sl = spot >= p["sl"]
        hit_tp = spot <= p["tp"]
        if not (hit_sl or hit_tp):
            return
        reason = "target" if hit_tp else "sl"
        ltp, bid, ask = fetch_quote(token, p["key"])
        pnl_ltp = (ltp - p["entry_ltp"]) * self.lot_size
        pnl_real = (bid - p["entry_ask"]) * self.lot_size
        print(f"[PAPER EXIT LIVE] {ts} {self.tag} {p['symbol']} ({reason}) | Spot={spot:.1f} | PnL_Real=Rs{pnl_real:.0f}")
        log_trade({"strategy": self.tag, "side": "PE", "symbol": p["symbol"],
                   "instrument_key": p["key"], "action": "EXIT", "timestamp": ts.isoformat(),
                   "spot": spot, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": bid,
                   "reason": reason, "pnl_ltp": round(pnl_ltp, 2), "pnl_realistic": round(pnl_real, 2)})
        self.pos = None

    def step_5m(self, ts: dt.datetime, o: float, h: float, l: float, c: float, live: bool,
                token: str, contracts: list[dict], vix_now: Optional[float], vix_q25: Optional[float]):
        self.highs.append(h)
        if dt.time(9, 15) <= ts.time() < dt.time(10, 0):
            self.or45_l = l if self.or45_l is None else min(self.or45_l, l)
            self.prev_c = c
            return

        if live and self.pos is not None:
            p = self.pos
            hit_sl = h >= p["sl"]
            hit_tp = l <= p["tp"]
            hit_eod = ts.time() >= dt.time(15, 15)
            if hit_sl or hit_tp or hit_eod:
                reason = "eod" if hit_eod else ("target" if hit_tp else "sl")
                ltp, bid, ask = fetch_quote(token, p["key"])
                pnl_ltp = (ltp - p["entry_ltp"]) * self.lot_size
                pnl_real = (bid - p["entry_ask"]) * self.lot_size
                log_trade({"strategy": self.tag, "side": "PE", "symbol": p["symbol"],
                           "instrument_key": p["key"], "action": "EXIT", "timestamp": ts.isoformat(),
                           "spot": c, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": bid,
                           "reason": reason, "pnl_ltp": round(pnl_ltp, 2), "pnl_realistic": round(pnl_real, 2)})
                self.pos = None
                self.prev_c = c
                return

        prev_c = self.prev_c
        self.prev_c = c
        if (not live or self.traded_today or self.pos is not None or self.or45_l is None
                or prev_c is None or vix_now is None or vix_q25 is None):
            return
        if not (dt.time(10, 0) <= ts.time() <= dt.time(14, 0)):
            return
        if vix_now > vix_q25:
            return
        if not (c < self.or45_l and prev_c >= self.or45_l and c < o):
            return
        sl = max(self.highs[-4:])
        r = sl - c
        if r <= 0:
            return
        con = resolve_contract(contracts, ts.date(), c, "PE", step=self.step, strike_offset=0, roll_0dte=True)
        if not con:
            return
        ltp, bid, ask = fetch_quote(token, con["instrument_key"])
        sym = f"{self.sym_prefix} {con['expiry']} {int(con['strike_price'])} PE"
        tp = c - 2.0 * r
        self.pos = {"key": con["instrument_key"], "symbol": sym, "opt": "PE", "dir": "short",
                    "ent": c, "sl": sl, "tp": tp, "entry_ltp": ltp, "entry_ask": ask}
        self.traded_today = True
        print(f"[PAPER ENTRY] {ts} {self.tag} BUY {sym} @ Spot={c:.1f} | SL={sl:.1f} TP={tp:.1f} (VIX={vix_now:.2f}<=Q25={vix_q25:.2f})")
        log_trade({"strategy": self.tag, "side": "PE", "symbol": sym,
                   "instrument_key": con["instrument_key"], "action": "ENTRY", "timestamp": ts.isoformat(),
                   "spot": c, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": ask, "reason": "signal",
                   "lots": f"1 ({self.lot_size} qty)", "spot_sl": f"{sl:.1f}", "spot_tp1": f"{tp:.1f} (2R)",
                   "wick_note": _wick_check_note(o, h, l, c, False)})


class NoiseAreaStepEngine:
    """Zarattini, Aziz & Barbon (2024) PAPER_MAXMIN 14-day Noise Area Breakout with STEP_LOCK.

    - Causal 14-day avg |close[bm]/open[09:15] - 1| at each exact 5m clock time.
    - Upper = max(open, prev_close) * (1 + sigma), Lower = min(open, prev_close) * (1 - sigma).
    - First 5m close outside (09:30-14:00 IST, max 1 trade/day) buys 1 lot ITM-1 CE/PE (roll_0dte=True).
    - Risk unit R = 0.25% of spot entry; STEP_LOCK: BE@1R, +1R@2R, +2R@3R, EOD 15:15 IST.
    """

    def __init__(self, tag: str, step: int, lot_size: int, sym_prefix: str,
                 r_pct: float = 0.0025, be_only_eod: bool = False, use_g3: bool = False,
                 gb_15_50_alert: bool = False):
        self.tag = tag
        self.step = step
        self.lot_size = lot_size
        self.sym_prefix = sym_prefix
        self.r_pct = r_pct
        self.be_only_eod = be_only_eod
        self.use_g3 = use_g3
        self.gb_15_50_alert = gb_15_50_alert
        self.hist_abs: list[dict[int, float]] = []  # last 14 completed days
        self.hist_rng_pct: list[float] = []  # last 5 completed days (H-L)/O %
        self.cur_day_abs: dict[int, float] = {}
        self.cur_bars: list[tuple[float, float, float, float]] = []  # (o, h, l, c)
        self.cur_open: Optional[float] = None
        self.cur_h: Optional[float] = None
        self.cur_l: Optional[float] = None
        self.prev_close: Optional[float] = None
        self.cur_last_c: Optional[float] = None
        self.traded_today = False
        self.pos: Optional[dict] = None

    def new_day(self):
        if len(self.cur_day_abs) >= 40 and self.cur_last_c is not None:
            self.hist_abs.append(self.cur_day_abs)
            if len(self.hist_abs) > 14:
                self.hist_abs = self.hist_abs[-14:]
            if self.cur_open and self.cur_open > 0 and self.cur_h is not None and self.cur_l is not None:
                self.hist_rng_pct.append((self.cur_h - self.cur_l) / self.cur_open * 100.0)
                if len(self.hist_rng_pct) > 5:
                    self.hist_rng_pct = self.hist_rng_pct[-5:]
            self.prev_close = self.cur_last_c
        self.cur_day_abs = {}
        self.cur_bars = []
        self.cur_open = None
        self.cur_h = None
        self.cur_l = None
        self.cur_last_c = None
        self.traded_today = False
        self.pos = None

    def _core4_prob(self, c: float, d: str) -> Optional[float]:
        """Frozen CORE-4 LogReg P(win) fit strictly on 2022-2024 DEV (rv5, gk_vol, move_so_far, gap_aligned).
        Flag-only informational score; does NOT change lot size or order execution.
        """
        import math
        if len(self.hist_rng_pct) < 5 or not self.cur_open or not self.prev_close or len(self.cur_bars) < 2:
            return None
        rv5 = sum(self.hist_rng_pct) / len(self.hist_rng_pct)
        recent = self.cur_bars[-6:]
        gk_vals = []
        for bo, bh, bl, bc in recent:
            if bo > 0 and bh > 0 and bl > 0 and bc > 0:
                hl, co = math.log(bh / bl), math.log(bc / bo)
                gk_vals.append(max(0.0, 0.5 * hl * hl - (2.0 * math.log(2.0) - 1.0) * co * co))
        gk = math.sqrt(sum(gk_vals) / len(gk_vals)) * 100.0 if gk_vals else 0.0
        msf = abs(c - self.cur_open) / self.cur_open * 100.0
        gp = (self.cur_open - self.prev_close) / self.prev_close * 100.0
        gap_al = gp if d == "long" else -gp
        if self.sym_prefix == "SENSEX":
            mean = (1.020815, 0.098377, 0.4465, 0.158051)
            std = (0.360927, 0.060696, 0.253311, 0.460153)
            coef = (-0.255394, -0.253101, 0.211532, 0.116853)
            b = -0.678161
        else:
            mean = (1.022146, 0.098325, 0.424, 0.158319)
            std = (0.37162, 0.059068, 0.241299, 0.460854)
            coef = (-0.344709, -0.126688, 0.05198, 0.027698)
            b = -0.750969
        z = b + sum(cf * ((xv - mv) / sv) for xv, mv, sv, cf in zip((rv5, gk, msf, gap_al), mean, std, coef))
        z = max(-20.0, min(20.0, z))
        return 1.0 / (1.0 + math.exp(-z))

    def _sigma(self, bm: int) -> Optional[float]:
        if len(self.hist_abs) < 10:
            return None
        # Match nearest 5m warmup bucket when running on 3m live bars
        key = (bm // 5) * 5
        vals = [d[bm] if bm in d else d[key] for d in self.hist_abs if bm in d or key in d]
        if len(vals) < 10:
            return None
        return sum(vals) / len(vals)

    def _update_step_lock(self, p: dict, fav_px: float) -> None:
        r = p["r"]
        fav_r = (fav_px - p["ent"]) / r if p["dir"] == "long" else (p["ent"] - fav_px) / r
        if fav_r > p["peak_r"]:
            p["peak_r"] = fav_r
        pk = p["peak_r"]
        if self.be_only_eod:
            if pk >= 1.0:
                lock = p["ent"]
            else:
                return
        elif pk >= 3.0:
            lock = p["ent"] + 2.0 * r if p["dir"] == "long" else p["ent"] - 2.0 * r
        elif pk >= 2.0:
            lock = p["ent"] + 1.0 * r if p["dir"] == "long" else p["ent"] - 1.0 * r
        elif pk >= 1.0:
            lock = p["ent"]
        else:
            return
        p["sl"] = max(p["sl"], lock) if p["dir"] == "long" else min(p["sl"], lock)

    def check_live_spot(self, spot: float, ts: dt.datetime, token: str) -> None:
        if self.pos is None or spot <= 0:
            return
        p = self.pos
        hit_sl = (spot <= p["sl"]) if p["dir"] == "long" else (spot >= p["sl"])
        if hit_sl:
            ltp, bid, ask = fetch_quote(token, p["key"])
            pnl_ltp = (ltp - p["entry_ltp"]) * self.lot_size
            pnl_real = (bid - p["entry_ask"]) * self.lot_size
            reason = "step_sl" if p["peak_r"] >= 1.0 else "sl"
            print(f"[PAPER EXIT LIVE] {ts} {self.tag} {p['symbol']} ({reason}) | Spot={spot:.1f} | PnL_Real=Rs{pnl_real:.0f}")
            log_trade({"strategy": self.tag, "side": p["opt"], "symbol": p["symbol"],
                       "instrument_key": p["key"], "action": "EXIT", "timestamp": ts.isoformat(),
                       "spot": spot, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": bid,
                       "reason": reason, "pnl_ltp": round(pnl_ltp, 2), "pnl_realistic": round(pnl_real, 2)})
            self.pos = None
            return
        self._update_step_lock(p, spot)

    def step_5m(self, ts: dt.datetime, o: float, h: float, l: float, c: float, live: bool,
                token: str, contracts: list[dict]):
        bm = ts.hour * 60 + ts.minute
        if self.cur_open is None:
            self.cur_open = o
        self.cur_h = h if self.cur_h is None else max(self.cur_h, h)
        self.cur_l = l if self.cur_l is None else min(self.cur_l, l)
        self.cur_bars.append((o, h, l, c))
        if len(self.cur_bars) > 10:
            self.cur_bars = self.cur_bars[-10:]
        self.cur_last_c = c
        if self.cur_open > 0:
            self.cur_day_abs[bm] = abs(c / self.cur_open - 1.0)

        if live and self.pos is not None:
            p = self.pos
            hit_sl = (l <= p["sl"]) if p["dir"] == "long" else (h >= p["sl"])
            hit_eod = ts.time() >= dt.time(15, 15)
            if hit_sl or hit_eod:
                reason = "eod" if hit_eod else ("step_sl" if p["peak_r"] >= 1.0 else "sl")
                ltp, bid, ask = fetch_quote(token, p["key"])
                pnl_ltp = (ltp - p["entry_ltp"]) * self.lot_size
                pnl_real = (bid - p["entry_ask"]) * self.lot_size
                print(f"[PAPER EXIT] {ts} {self.tag} {p['symbol']} ({reason}) | Spot={c:.1f} | PnL_Real=Rs{pnl_real:.0f}")
                log_trade({"strategy": self.tag, "side": p["opt"], "symbol": p["symbol"],
                           "instrument_key": p["key"], "action": "EXIT", "timestamp": ts.isoformat(),
                           "spot": c, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": bid,
                           "reason": reason, "pnl_ltp": round(pnl_ltp, 2), "pnl_realistic": round(pnl_real, 2)})
                self.pos = None
                return
            self._update_step_lock(p, h if p["dir"] == "long" else l)
            if self.gb_15_50_alert and p.get("entry_ask", 0.0) > 0 and not p.get("gb15_alert_sent"):
                try:
                    ltp, bid, _ = fetch_quote(token, p["key"])
                    px = bid if bid > 0 else ltp
                    if px > 0:
                        ret = (px - p["entry_ask"]) / p["entry_ask"]
                        p["peak_opt_pct"] = max(p.get("peak_opt_pct", 0.0), ret)
                        pop = p["peak_opt_pct"]
                        if pop >= 0.15 and ret <= pop * 0.50:
                            p["gb15_alert_sent"] = True
                            notify(
                                f"[EXIT ALERT - GB_15_50] {p['symbol']} ({self.tag})",
                                f"Advisory only (position NOT auto-closed):\n"
                                f"Gave back >=50% of peak opt gain!\n"
                                f"Peak opt: {pop*100:+.1f}% | Now: {ret*100:+.1f}% (px {px:.1f} vs entry {p['entry_ask']:.1f})\n"
                                f"Spot: {c:.1f} | Consider booking profit on reversal.",
                            )
                except Exception:
                    pass
            return

        if not live or self.traded_today or self.pos is not None or self.prev_close is None:
            return
        max_bm = 870 if self.use_g3 else 840  # <= 14:30 IST (afternoon NA G3 PF 1.32 NIFTY / 1.27 SENSEX)
        if bm < 570 or bm > max_bm:
            return
        if self.use_g3 and self.hist_rng_pct and self.hist_rng_pct[-1] >= 1.15:  # G3: prev day < 1.15%
            return
        sig = self._sigma(bm)
        if sig is None or sig <= 0:
            return
        up_base = max(self.cur_open, self.prev_close)
        dn_base = min(self.cur_open, self.prev_close)
        upper = up_base * (1.0 + sig)
        lower = dn_base * (1.0 - sig)
        if c > upper:
            opt, d = "CE", "long"
        elif c < lower:
            opt, d = "PE", "short"
        else:
            return
        if self.use_g3 and self.cur_open and self.prev_close > 0:
            gp = (self.cur_open - self.prev_close) / self.prev_close * 100.0
            gap_al = gp if d == "long" else -gp
            if gap_al < -0.15:  # G2: no counter-gap < -0.15%
                return
        r = c * self.r_pct
        sl = c - r if d == "long" else c + r
        tp1 = c + r if d == "long" else c - r
        tp2 = c + 2.0 * r if d == "long" else c - 2.0 * r
        eod_warn = " | ⚠️ EOD HOLD (BE@1R only — exit 15:15, NO BTST!)" if self.be_only_eod else ""
        wed_warn = " | ⚠️ WEDNESDAY (4/5 yrs red on NIFTY!)" if ts.weekday() == 2 else ""
        con = resolve_contract(contracts, ts.date(), c, opt, step=self.step, strike_offset=-1, roll_0dte=True)
        if not con:
            return
        ltp, bid, ask = fetch_quote(token, con["instrument_key"])
        sym = f"{self.sym_prefix} {con['expiry']} {int(con['strike_price'])} {opt}"
        self.pos = {"key": con["instrument_key"], "symbol": sym, "opt": opt, "dir": d,
                    "ent": c, "sl": sl, "r": r, "peak_r": 0.0, "entry_ltp": ltp, "entry_ask": ask}
        self.traded_today = True
        ml_p = self._core4_prob(c, d)
        ml_note = ""
        if ml_p is not None:
            pct = ml_p * 100.0
            band = "SKIP?" if pct < 28 else ("1x" if pct < 33 else ("2x" if pct < 38 else ("3x" if pct < 43 else "4x")))
            ml_note = f" | 🤖 ML Prob: {pct:.1f}% (info: {band}; trade 1 lot)"
        dte0_note = ""
        if self.sym_prefix == "NIFTY":
            con0 = resolve_contract(contracts, ts.date(), c, opt, step=self.step, strike_offset=-1, roll_0dte=False)
            if con0 and str(con0.get("expiry")) == ts.date().isoformat():
                try:
                    l0, b0, a0 = fetch_quote(token, con0["instrument_key"])
                    ref0 = a0 if a0 > 0 else l0
                    dte0_note = (
                        f"\n⚡ 0DTE ITM-1 (PF 1.36, STEP_LOCK — NOT +100%/-50%): "
                        f"{self.sym_prefix} {con0['expiry']} {int(con0['strike_price'])} {opt} | "
                        f"Ask {a0:.1f} (LTP {l0:.1f} / Bid {b0:.1f}) | 1-lot ~₹{ref0 * self.lot_size:,.0f}"
                    )
                except Exception:
                    pass
        print(f"[PAPER ENTRY] {ts} {self.tag} BUY {sym} @ Spot={c:.1f} | SL={sl:.1f} R={r:.1f} (sigma={sig*100:.2f}%){ml_note}{eod_warn}{wed_warn}{dte0_note}")
        log_trade({"strategy": self.tag, "side": opt, "symbol": sym,
                   "instrument_key": con["instrument_key"], "action": "ENTRY", "timestamp": ts.isoformat(),
                   "spot": c, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": ask, "reason": "signal",
                   "lots": f"1 ({self.lot_size} qty)", "spot_sl": f"{sl:.1f}",
                   "spot_tp1": f"{tp1:.1f} (BE@1R) | EOD 15:15" if self.be_only_eod else f"{tp1:.1f} (BE@1R) | {tp2:.1f} (+1R@2R)",
                   "wick_note": f"{_wick_check_note(o, h, l, c, d == 'long')}{ml_note}{eod_warn}{wed_warn}{dte0_note}"})


class AnalystReclaimWatchEngine:
    """Shadow paper-watch ([P3 LOW], CSV-only) modeling the analyst's morning dip-and-reclaim.

    Rules (strictly causal, 1 lot ITM-1, roll_0dte=True, HARD safety SL — NEVER no-SL):
      - CE: 09:15 bar closed red & dipped below PrevC -> green 5m close > PrevC in 09:25-09:50 IST.
      - PE: 09:15 bar closed green & spiked above PrevC -> red 5m close < PrevC in 09:25-09:50 IST.
      - SL: clamped [0.10%, 0.35%] spot (based on morning high/low).
      - Exits: +15% option TP (live bid check), hard spot SL, or 10:30 IST time exit.
    """

    def __init__(self, tag: str, step: int, lot_size: int, sym_prefix: str):
        self.tag = tag
        self.step = step
        self.lot_size = lot_size
        self.sym_prefix = sym_prefix
        self.cur_day: Optional[dt.date] = None
        self.prev_close: Optional[float] = None
        self.day_last_close: Optional[float] = None
        self.bars_today: list[tuple] = []
        self.dipped_below = False
        self.spiked_above = False
        self.traded_today = False
        self.pos: Optional[dict] = None

    def step_5m(self, ts: dt.datetime, o: float, h: float, l: float, c: float,
                live: bool, token: str, contracts: list[dict]) -> None:
        d_cur = ts.date()
        if self.cur_day != d_cur:
            if self.pos is not None and live:
                self._close_pos(ts, c, "eod_roll", token)
            if self.day_last_close is not None:
                self.prev_close = self.day_last_close
            self.cur_day = d_cur
            self.bars_today = []
            self.dipped_below = False
            self.spiked_above = False
            self.traded_today = False
            self.pos = None
        self.day_last_close = c
        self.bars_today.append((ts, o, h, l, c))
        if self.prev_close is None or self.prev_close <= 0:
            return
        if l < self.prev_close:
            self.dipped_below = True
        if h > self.prev_close:
            self.spiked_above = True

        # Manage open shadow position
        if self.pos is not None:
            p = self.pos
            is_l = p["dir"] == "long"
            hit_sl = (is_l and l <= p["sl"]) or (not is_l and h >= p["sl"])
            hit_time = ts.time() >= dt.time(10, 30)
            if hit_sl or hit_time:
                if live:
                    self._close_pos(ts, c, "sl" if hit_sl else "time_1030", token)
                else:
                    self.pos = None
                return
            if live and p["entry_ask"] > 0:
                ltp, bid, _ = fetch_quote(token, p["key"])
                px = bid if bid > 0 else ltp
                if px >= p["entry_ask"] * 1.15:
                    self._close_pos(ts, c, "tp_15pct", token, q=(ltp, bid, 0.0))
            return

        if not live or self.traded_today or len(self.bars_today) < 3:
            return
        if not (dt.time(9, 25) <= ts.time() <= dt.time(9, 50)):
            return
        b0 = self.bars_today[0]
        side_d: Optional[str] = None
        if self.dipped_below and b0[4] < b0[1] and c > o and c > self.prev_close:
            side_d = "long"
        elif self.spiked_above and b0[4] > b0[1] and c < o and c < self.prev_close:
            side_d = "short"
        if side_d is None:
            return
        opt = "CE" if side_d == "long" else "PE"
        ext = min(x[3] for x in self.bars_today) if side_d == "long" else max(x[2] for x in self.bars_today)
        r = min(max(abs(c - ext), c * 0.0010), c * 0.0035)
        sl = c - r if side_d == "long" else c + r
        con = resolve_contract(contracts, d_cur, c, opt, step=self.step, strike_offset=-1, roll_0dte=True)
        if not con:
            return
        ltp, bid, ask = fetch_quote(token, con["instrument_key"])
        sym = f"{self.sym_prefix} {con['expiry']} {int(con['strike_price'])} {opt}"
        self.pos = {"key": con["instrument_key"], "symbol": sym, "opt": opt, "dir": side_d,
                    "ent": c, "sl": sl, "r": r, "entry_ltp": ltp, "entry_ask": ask}
        self.traded_today = True
        log_trade({"strategy": self.tag, "side": opt, "symbol": sym,
                   "instrument_key": con["instrument_key"], "action": "ENTRY", "timestamp": ts.isoformat(),
                   "spot": c, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": ask, "reason": "shadow_reclaim",
                   "lots": f"1 ({self.lot_size} qty)", "spot_sl": f"{sl:.1f}",
                   "spot_tp1": f"+15% opt TP (~{ask*1.15:.1f}) | 10:30 exit"})

    def _close_pos(self, ts: dt.datetime, spot: float, reason: str, token: str,
                   q: Optional[tuple[float, float, float]] = None) -> None:
        p = self.pos
        if not p:
            return
        ltp, bid, ask = q if q is not None else fetch_quote(token, p["key"])
        ex_px = bid if bid > 0 else ltp
        pnl_r = (ex_px - p["entry_ask"]) * self.lot_size if (ex_px > 0 and p["entry_ask"] > 0) else 0.0
        pnl_l = (ltp - p["entry_ltp"]) * self.lot_size if (ltp > 0 and p["entry_ltp"] > 0) else 0.0
        log_trade({"strategy": self.tag, "side": p["opt"], "symbol": p["symbol"],
                   "instrument_key": p["key"], "action": "EXIT", "timestamp": ts.isoformat(),
                   "spot": spot, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": ex_px, "reason": reason,
                   "pnl_ltp": f"{pnl_l:.1f}", "pnl_realistic": f"{pnl_r:.1f}"})
        self.pos = None


class Or10G3Engine:
    """Dedicated <09:45 IST Opening-Range 10m (09:15-09:20) breakout with G2+G3 (R=0.25%, 1 lot ITM-1).

    Verified 3/3 indices in real 1m ITM-1 option rupees (roll_0dte=True):
      - NIFTY  (2022-26, STEP_LOCK):   N=347, PF 1.28 (+₹108.8k, DD ₹38.8k, 4/5 green)
      - SENSEX (2025-26, BE_ONLY_EOD): N=118, PF 1.60 (+₹79.4k,  DD ₹19.3k, 2/2 green)
      - BNF    (2024-26, STEP_LOCK):   N=94,  PF 1.22 (+₹21.8k,  DD ₹28.7k, unseen!)
    """

    def __init__(self, tag: str, step: int, lot_size: int, sym_prefix: str,
                 r_pct: float = 0.0025, be_only_eod: bool = False,
                 use_bar_sl: bool = False, opt_step2_alert: bool = False,
                 max_trades_per_day: int = 1, rv14_mult: Optional[float] = None):
        self.tag = tag
        self.step = step
        self.lot_size = lot_size
        self.sym_prefix = sym_prefix
        self.r_pct = r_pct
        self.be_only_eod = be_only_eod
        self.use_bar_sl = use_bar_sl
        self.opt_step2_alert = opt_step2_alert
        self.max_trades_per_day = max_trades_per_day
        self.rv14_mult = rv14_mult
        self.hist_rng_pct: list[float] = []
        self.cur_day: Optional[dt.date] = None
        self.day_o: Optional[float] = None
        self.day_h: Optional[float] = None
        self.day_l: Optional[float] = None
        self.day_c: Optional[float] = None
        self.prev_c: Optional[float] = None
        self.prev_rng_pct: Optional[float] = None
        self.or10_h: Optional[float] = None
        self.or10_l: Optional[float] = None
        self.bars_today = 0
        self.trades_today = 0
        self.traded_today = False
        self.pos: Optional[dict] = None

    def step_5m(self, ts: dt.datetime, o: float, h: float, l: float, c: float,
                live: bool, token: str, contracts: list[dict]) -> None:
        d_cur = ts.date()
        if self.cur_day != d_cur:
            if self.pos is not None and live:
                self._close(ts, c, "eod_roll", token)
            if self.day_o and self.day_h is not None and self.day_l is not None and self.day_c is not None:
                self.prev_c = self.day_c
                rp = (self.day_h - self.day_l) / self.day_o * 100.0 if self.day_o > 0 else None
                self.prev_rng_pct = rp
                if rp is not None:
                    self.hist_rng_pct.append(rp)
                    if len(self.hist_rng_pct) > 15:
                        self.hist_rng_pct = self.hist_rng_pct[-15:]
            self.cur_day = d_cur
            self.day_o = o
            self.day_h = h
            self.day_l = l
            self.day_c = c
            self.or10_h = h
            self.or10_l = l
            self.bars_today = 0
            self.trades_today = 0
            self.traded_today = False
            self.pos = None
        self.bars_today += 1
        self.day_h = h if self.day_h is None else max(self.day_h, h)
        self.day_l = l if self.day_l is None else min(self.day_l, l)
        self.day_c = c
        if self.bars_today <= 2:
            self.or10_h = h if self.or10_h is None else max(self.or10_h, h)
            self.or10_l = l if self.or10_l is None else min(self.or10_l, l)
            return

        if self.pos is not None:
            p = self.pos
            is_l = p["dir"] == "long"
            hit_sl = (is_l and l <= p["sl"]) or (not is_l and h >= p["sl"])
            hit_eod = ts.time() >= dt.time(15, 15)
            if hit_sl or hit_eod:
                if live:
                    reason = "eod" if hit_eod else ("step_sl" if p["peak_r"] >= 1.0 else "sl")
                    self._close(ts, p["sl"] if hit_sl else c, reason, token)
                else:
                    self.pos = None
                return
            fav = ((h - p["ent"]) if is_l else (p["ent"] - l)) / p["r"]
            p["peak_r"] = max(p["peak_r"], fav)
            pk = p["peak_r"]
            if self.be_only_eod:
                lk = p["ent"] if pk >= 1.0 else p["sl"]
            else:
                lk = (p["ent"] + (2.0 if is_l else -2.0) * p["r"]) if pk >= 3.0 else (
                    (p["ent"] + (1.0 if is_l else -1.0) * p["r"]) if pk >= 2.0 else (p["ent"] if pk >= 1.0 else p["sl"])
                )
            p["sl"] = max(p["sl"], lk) if is_l else min(p["sl"], lk)
            if live and self.opt_step2_alert and p.get("entry_ask", 0.0) > 0:
                try:
                    ltp, bid, _ = fetch_quote(token, p["key"])
                    px = bid if bid > 0 else ltp
                    if px > 0:
                        ret = (px - p["entry_ask"]) / p["entry_ask"]
                        p["peak_opt_pct"] = max(p.get("peak_opt_pct", 0.0), ret)
                        pop = p["peak_opt_pct"]
                        sent = p.setdefault("opt_step2_sent", set())
                        for trig, flr, lbl in ((0.50, 0.25, "+25%@+50%"), (0.30, 0.10, "+10%@+30%"), (0.20, 0.00, "BE@+20%")):
                            if pop >= trig and ret <= flr and lbl not in sent:
                                sent.add(lbl)
                                notify(
                                    f"[EXIT ALERT - OPT_STEP2] {p['symbol']} ({self.tag})",
                                    f"Advisory only (position NOT auto-closed):\n"
                                    f"Tier hit: {lbl}\n"
                                    f"Peak opt: {pop*100:+.1f}% | Now: {ret*100:+.1f}% (px {px:.1f} vs entry {p['entry_ask']:.1f})\n"
                                    f"Spot: {c:.1f} | Consider booking/trailing to protect gains.",
                                )
                                break
                except Exception:
                    pass
            return

        if not live or self.trades_today >= self.max_trades_per_day or self.or10_h is None or self.or10_l is None:
            return
        if not (dt.time(9, 25) <= ts.time() <= dt.time(9, 40)):
            return
        if self.prev_c is None or self.prev_c <= 0 or self.prev_rng_pct is None:
            return
        base_rv = self.hist_rng_pct[:-1]
        if self.rv14_mult is not None and len(base_rv) >= 5:
            g3_thr = (sum(base_rv) / len(base_rv)) * self.rv14_mult
        else:
            g3_thr = 1.15
        if self.prev_rng_pct >= g3_thr:
            return
        d = "long" if (c > self.or10_h and c > o) else ("short" if (c < self.or10_l and c < o) else None)
        if not d:
            return
        gp = (self.day_o - self.prev_c) / self.prev_c * 100.0 if (self.day_o and self.prev_c) else 0.0
        gap_al = gp if d == "long" else -gp
        if gap_al < -0.15:
            return
        opt = "CE" if d == "long" else "PE"
        r = c * self.r_pct
        sl = (l if d == "long" else h) if self.use_bar_sl else (c - r if d == "long" else c + r)
        tp1 = c + r if d == "long" else c - r
        tp2 = c + 2.0 * r if d == "long" else c - 2.0 * r
        con = resolve_contract(contracts, d_cur, c, opt, step=self.step, strike_offset=-1, roll_0dte=True)
        if not con:
            return
        ltp, bid, ask = fetch_quote(token, con["instrument_key"])
        sym = f"{self.sym_prefix} {con['expiry']} {int(con['strike_price'])} {opt}"
        self.pos = {"key": con["instrument_key"], "symbol": sym, "opt": opt, "dir": d,
                    "ent": c, "sl": sl, "r": r, "peak_r": 0.0, "entry_ltp": ltp, "entry_ask": ask}
        self.trades_today += 1
        self.traded_today = self.trades_today >= self.max_trades_per_day
        eod_warn = " | ⚠️ EOD HOLD (BE@1R only — exit 15:15, NO BTST!)" if self.be_only_eod else ""
        wed_warn = " | ⚠️ WEDNESDAY" if ts.weekday() == 2 else ""
        dte0_note = ""
        if self.sym_prefix == "NIFTY":
            con0 = resolve_contract(contracts, d_cur, c, opt, step=self.step, strike_offset=-1, roll_0dte=False)
            if con0 and str(con0.get("expiry")) == d_cur.isoformat():
                try:
                    l0, b0, a0 = fetch_quote(token, con0["instrument_key"])
                    ref0 = a0 if a0 > 0 else l0
                    dte0_note = (
                        f"\n⚡ 0DTE ITM-1 (STEP_LOCK only): {self.sym_prefix} {con0['expiry']} {int(con0['strike_price'])} {opt} | "
                        f"Ask {a0:.1f} (LTP {l0:.1f} / Bid {b0:.1f}) | 1-lot ~₹{ref0 * self.lot_size:,.0f}"
                    )
                except Exception:
                    pass
        log_trade({"strategy": self.tag, "side": opt, "symbol": sym,
                   "instrument_key": con["instrument_key"], "action": "ENTRY", "timestamp": ts.isoformat(),
                   "spot": c, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": ask, "reason": "or10_g3",
                   "lots": f"1 ({self.lot_size} qty)",
                   "spot_sl": f"{sl:.1f} (SL_BAR_WICK)" if self.use_bar_sl else f"{sl:.1f}",
                   "spot_tp1": f"{tp1:.1f} (BE@1R) | EOD 15:15" if self.be_only_eod else f"{tp1:.1f} (BE@1R) | {tp2:.1f} (+1R@2R)",
                   "wick_note": f"{_wick_check_note(o, h, l, c, d == 'long')} | 🟢 G2+G3 PASS (gap {gap_al:+.2f}%, prevR {self.prev_rng_pct:.2f}%){eod_warn}{wed_warn}{dte0_note}"})

    def _close(self, ts: dt.datetime, spot: float, reason: str, token: str) -> None:
        p = self.pos
        if not p:
            return
        ltp, bid, ask = fetch_quote(token, p["key"])
        ex_px = bid if bid > 0 else ltp
        pnl_r = (ex_px - p["entry_ask"]) * self.lot_size if (ex_px > 0 and p["entry_ask"] > 0) else 0.0
        pnl_l = (ltp - p["entry_ltp"]) * self.lot_size if (ltp > 0 and p["entry_ltp"] > 0) else 0.0
        log_trade({"strategy": self.tag, "side": p["opt"], "symbol": p["symbol"],
                   "instrument_key": p["key"], "action": "EXIT", "timestamp": ts.isoformat(),
                   "spot": spot, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": ex_px, "reason": reason,
                   "pnl_ltp": round(pnl_l, 2), "pnl_realistic": round(pnl_r, 2)})
        self.pos = None


class Round500BounceEngine:
    """BANKNIFTY-only 500-pt round-number flush bounce (prevR >= 1.15%, +15% / -15% opt SL).

    Verified 3/3 green years on BANKNIFTY (2024-26, ITM-1, 1 lot=30, roll_0dte=True):
      N=116, WR 53.4%, PF 1.29 (+₹55.0k, DD ₹29.0k | 24:1.50 / 25:1.01 / 26:1.41).
    NOTE: Lost 16/16 on NIFTY & SENSEX — strictly BANKNIFTY only! [P2 MED] forward proof.
    """

    def __init__(self, tag: str = "banknifty_5m_round500_bounce", step: int = 100,
                 lot_size: int = 30, sym_prefix: str = "BANKNIFTY", rstep: int = 500):
        self.tag = tag
        self.step = step
        self.lot_size = lot_size
        self.sym_prefix = sym_prefix
        self.rstep = rstep
        self.cur_day: Optional[dt.date] = None
        self.day_o: Optional[float] = None
        self.day_h: Optional[float] = None
        self.day_l: Optional[float] = None
        self.prev_rng_pct: Optional[float] = None
        self.bars_today: list[tuple] = []
        self.traded_today = False
        self.pos: Optional[dict] = None

    def step_5m(self, ts: dt.datetime, o: float, h: float, l: float, c: float,
                live: bool, token: str, contracts: list[dict]) -> None:
        d_cur = ts.date()
        if self.cur_day != d_cur:
            if self.pos is not None and live:
                self._close(ts, c, "eod_roll", token)
            if self.day_o and self.day_h is not None and self.day_l is not None and self.day_o > 0:
                self.prev_rng_pct = (self.day_h - self.day_l) / self.day_o * 100.0
            self.cur_day = d_cur
            self.day_o, self.day_h, self.day_l = o, h, l
            self.bars_today = []
            self.traded_today = False
            self.pos = None
        self.day_h = h if self.day_h is None else max(self.day_h, h)
        self.day_l = l if self.day_l is None else min(self.day_l, l)
        self.bars_today.append((ts, o, h, l, c))

        if self.pos is not None:
            p = self.pos
            if live and p["entry_ask"] > 0:
                ltp, bid, _ = fetch_quote(token, p["key"])
                px = bid if bid > 0 else ltp
                if px > 0 and px <= p["entry_ask"] * 0.85:
                    self._close(ts, c, "opt_sl_15pct", token, q=(ltp, bid, 0.0))
                    return
                if px > 0 and px >= p["entry_ask"] * 1.15:
                    self._close(ts, c, "opt_tp_15pct", token, q=(ltp, bid, 0.0))
                    return
            if ts.time() >= dt.time(15, 15):
                if live:
                    self._close(ts, c, "eod", token)
                else:
                    self.pos = None
            return

        if not live or self.traded_today or len(self.bars_today) < 4:
            return
        if not (dt.time(9, 30) <= ts.time() <= dt.time(14, 30)):
            return
        if self.prev_rng_pct is None or self.prev_rng_pct < 1.15:
            return
        win = self.bars_today[-13:]
        wh, wl = max(x[2] for x in win), min(x[3] for x in win)
        side_d: Optional[str] = None
        lvl: Optional[int] = None
        if wh > 0 and (wh - l) / wh * 100.0 >= 0.40 and c > o:
            cand = int(round(l / float(self.rstep)) * self.rstep)
            if l <= cand and c > cand and o <= cand + self.rstep * 0.15:
                side_d, lvl = "long", cand
        elif wl > 0 and (h - wl) / wl * 100.0 >= 0.40 and c < o:
            cand = int(round(h / float(self.rstep)) * self.rstep)
            if h >= cand and c < cand and o >= cand - self.rstep * 0.15:
                side_d, lvl = "short", cand
        if side_d is None:
            return
        opt = "CE" if side_d == "long" else "PE"
        con = resolve_contract(contracts, d_cur, c, opt, step=self.step, strike_offset=-1, roll_0dte=True)
        if not con:
            return
        ltp, bid, ask = fetch_quote(token, con["instrument_key"])
        sym = f"{self.sym_prefix} {con['expiry']} {int(con['strike_price'])} {opt}"
        self.pos = {"key": con["instrument_key"], "symbol": sym, "opt": opt, "dir": side_d,
                    "ent": c, "entry_ltp": ltp, "entry_ask": ask}
        self.traded_today = True
        r_est = c * 0.0020
        sl_spot = c - r_est if side_d == "long" else c + r_est
        log_trade({"strategy": self.tag, "side": opt, "symbol": sym,
                   "instrument_key": con["instrument_key"], "action": "ENTRY", "timestamp": ts.isoformat(),
                   "spot": c, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": ask, "reason": "round500_bounce",
                   "lots": f"1 ({self.lot_size} qty)", "spot_sl": f"{sl_spot:.1f} (-15% opt SL ~{ask*0.85:.1f})",
                   "spot_tp1": f"+15% opt TP (~{ask*1.15:.1f}) | EOD 15:15",
                   "wick_note": f"🔁 ROUND {lvl} FLUSH BOUNCE | prevR {self.prev_rng_pct:.2f}% >= 1.15% (digestion day, BNF-only!)"})

    def _close(self, ts: dt.datetime, spot: float, reason: str, token: str,
               q: Optional[tuple[float, float, float]] = None) -> None:
        p = self.pos
        if not p:
            return
        ltp, bid, ask = q if q is not None else fetch_quote(token, p["key"])
        ex_px = bid if bid > 0 else ltp
        pnl_r = (ex_px - p["entry_ask"]) * self.lot_size if (ex_px > 0 and p["entry_ask"] > 0) else 0.0
        pnl_l = (ltp - p["entry_ltp"]) * self.lot_size if (ltp > 0 and p["entry_ltp"] > 0) else 0.0
        log_trade({"strategy": self.tag, "side": p["opt"], "symbol": p["symbol"],
                   "instrument_key": p["key"], "action": "EXIT", "timestamp": ts.isoformat(),
                   "spot": spot, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": ex_px, "reason": reason,
                   "pnl_ltp": round(pnl_l, 2), "pnl_realistic": round(pnl_r, 2)})
        self.pos = None


class GapUpDipCeEngine:
    """BANKNIFTY-only 2-sided morning Gap-Fade Snapback engine (CE + PE, prevR >= 1.15%).

    Reverse-engineered from real Dec 2026 Groww orders and verified 3/3 green years
    on BANKNIFTY (2024-03-18 -> 2026-06-30, real 1m ITM-1 options, 1 lot=30, after costs):
      prevR >= 1.15%, <=11:30 IST, +10% TP / -10% SL / 30m max hold (0% BTST):
        - GapUp > +0.05% + Dip <= -0.30% -> CE : N=42, WR 76.2%, PF 3.36 (+₹41,841)
        - GapDn < -0.05% + Spike >= +0.30% -> PE: N=42, WR 61.9%, PF 2.71 (+₹34,982)
        - Combined (CE+PE): N=84 (~3.1/mo), WR 69.0%, PF 3.01 (+₹76,823, DD ₹3,517 | 24:3.80 / 25:3.02 / 26:2.82).
    NOTE: Strictly BANKNIFTY only (NIFTY 5yr was thin PF 1.15; SENSEX failed).
    """

    def __init__(self, tag: str = "banknifty_5m_gapfade_snap", step: int = 100,
                 lot_size: int = 30, sym_prefix: str = "BANKNIFTY",
                 gap_min_pct: float = 0.05, dip_pct: float = 0.30,
                 prev_rng_min_pct: float = 1.15, opt_tp_pct: float = 0.10,
                 opt_sl_pct: float = 0.10, max_hold_min: int = 30):
        self.tag = tag
        self.step = step
        self.lot_size = lot_size
        self.sym_prefix = sym_prefix
        self.gap_min_pct = gap_min_pct
        self.dip_pct = dip_pct
        self.prev_rng_min_pct = prev_rng_min_pct
        self.opt_tp_pct = opt_tp_pct
        self.opt_sl_pct = opt_sl_pct
        self.max_hold_min = max_hold_min
        self.cur_day: Optional[dt.date] = None
        self.prev_close: Optional[float] = None
        self.last_close: Optional[float] = None
        self.prev_rng_pct: Optional[float] = None
        self.day_o: Optional[float] = None
        self.day_h: Optional[float] = None
        self.day_l: Optional[float] = None
        self.hist_rng_pct: list[float] = []
        self.traded_today = False
        self.pos: Optional[dict] = None

    def new_day(self) -> None:
        if self.last_close is not None and self.last_close > 0:
            self.prev_close = self.last_close
        if self.day_o and self.day_h is not None and self.day_l is not None and self.day_o > 0:
            r_p = (self.day_h - self.day_l) / self.day_o * 100.0
            self.prev_rng_pct = r_p
            self.hist_rng_pct.append(r_p)
            if len(self.hist_rng_pct) > 15:
                self.hist_rng_pct = self.hist_rng_pct[-15:]
        self.cur_day = None
        self.day_o = None
        self.day_h = None
        self.day_l = None
        self.traded_today = False
        self.pos = None

    def step_5m(self, ts: dt.datetime, o: float, h: float, l: float, c: float,
                live: bool, token: str, contracts: list[dict]) -> None:
        d_cur = ts.date()
        if self.cur_day != d_cur:
            if self.pos is not None and live:
                self._close(ts, c, "eod_roll", token)
            if self.last_close is not None and self.last_close > 0:
                self.prev_close = self.last_close
            if self.day_o and self.day_h is not None and self.day_l is not None and self.day_o > 0:
                r_p = (self.day_h - self.day_l) / self.day_o * 100.0
                self.prev_rng_pct = r_p
                self.hist_rng_pct.append(r_p)
                if len(self.hist_rng_pct) > 14:
                    self.hist_rng_pct = self.hist_rng_pct[-14:]
            self.cur_day = d_cur
            self.day_o, self.day_h, self.day_l = o, h, l
            self.traded_today = False
            self.pos = None
        else:
            self.day_h = h if self.day_h is None else max(self.day_h, h)
            self.day_l = l if self.day_l is None else min(self.day_l, l)
        self.last_close = c

        if self.pos is not None:
            p = self.pos
            elapsed_min = (ts - p["entry_ts"]).total_seconds() / 60.0
            if live and p["entry_ask"] > 0:
                ltp, bid, _ = fetch_quote(token, p["key"])
                px = bid if bid > 0 else ltp
                if px > 0 and px <= p["entry_ask"] * (1.0 - self.opt_sl_pct):
                    self._close(ts, c, f"opt_sl_{int(self.opt_sl_pct*100)}pct", token, q=(ltp, bid, 0.0))
                    return
                if px > 0 and px >= p["entry_ask"] * (1.0 + self.opt_tp_pct):
                    self._close(ts, c, f"opt_tp_{int(self.opt_tp_pct*100)}pct", token, q=(ltp, bid, 0.0))
                    return
            if elapsed_min >= self.max_hold_min:
                if live:
                    self._close(ts, c, f"time_{self.max_hold_min}m", token)
                else:
                    self.pos = None
                return
            if ts.time() >= dt.time(15, 15):
                if live:
                    self._close(ts, c, "eod", token)
                else:
                    self.pos = None
            return

        if not live or self.traded_today:
            return
        if not (dt.time(9, 15) <= ts.time() <= dt.time(11, 30)):
            return
        if self.prev_close is None or self.prev_close <= 0 or self.day_o is None or self.day_o <= 0:
            return
        if self.prev_rng_pct is None:
            return
        if len(self.hist_rng_pct) >= 5:
            # Exclude today's not-yet-appended range; RV14 is mean of prior completed days
            rv14 = sum(self.hist_rng_pct) / len(self.hist_rng_pct)
            if rv14 <= 0 or self.prev_rng_pct < 1.00 * rv14:
                return
        elif self.prev_rng_pct < self.prev_rng_min_pct:
            return
        gap_pct = (self.day_o - self.prev_close) / self.prev_close * 100.0
        opt: Optional[str] = None
        if gap_pct > self.gap_min_pct and c <= self.day_o * (1.0 - self.dip_pct / 100.0):
            opt = "CE"
        elif gap_pct < -self.gap_min_pct and c >= self.day_o * (1.0 + self.dip_pct / 100.0):
            opt = "PE"
        if opt is None:
            return

        con = resolve_contract(contracts, d_cur, c, opt, step=self.step, strike_offset=-1, roll_0dte=True)
        if not con:
            return
        ltp, bid, ask = fetch_quote(token, con["instrument_key"])
        sym = f"{self.sym_prefix} {con['expiry']} {int(con['strike_price'])} {opt}"
        self.pos = {"key": con["instrument_key"], "symbol": sym, "opt": opt,
                    "dir": "long" if opt == "CE" else "short",
                    "ent": c, "entry_ts": ts, "entry_ltp": ltp, "entry_ask": ask}
        self.traded_today = True
        move_now = (c - self.day_o) / self.day_o * 100.0
        tp_p, sl_p = int(self.opt_tp_pct * 100), int(self.opt_sl_pct * 100)
        log_trade({"strategy": self.tag, "side": opt, "symbol": sym,
                   "instrument_key": con["instrument_key"], "action": "ENTRY", "timestamp": ts.isoformat(),
                   "spot": c, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": ask, "reason": f"gapfade_snap_{opt.lower()}",
                   "lots": f"1 ({self.lot_size} qty)",
                   "spot_sl": f"-{sl_p}% opt SL (~{ask*(1.0-self.opt_sl_pct):.1f})",
                   "spot_tp1": f"+{tp_p}% opt TP (~{ask*(1.0+self.opt_tp_pct):.1f}) | {self.max_hold_min}m time exit",
                   "g3_pass": True,
                   "wick_note": f"🪂 GAP-FADE SNAP {opt} | prevR {self.prev_rng_pct:.2f}% >= {self.prev_rng_min_pct:.2f}% | Gap {gap_pct:+.2f}% | Move {move_now:+.2f}% vs open | BNF-only, {self.max_hold_min}m (0% BTST)"})

    def _close(self, ts: dt.datetime, spot: float, reason: str, token: str,
               q: Optional[tuple[float, float, float]] = None) -> None:
        p = self.pos
        if not p:
            return
        ltp, bid, ask = q if q is not None else fetch_quote(token, p["key"])
        ex_px = bid if bid > 0 else ltp
        pnl_r = (ex_px - p["entry_ask"]) * self.lot_size if (ex_px > 0 and p["entry_ask"] > 0) else 0.0
        pnl_l = (ltp - p["entry_ltp"]) * self.lot_size if (ltp > 0 and p["entry_ltp"] > 0) else 0.0
        log_trade({"strategy": self.tag, "side": p["opt"], "symbol": p["symbol"],
                   "instrument_key": p["key"], "action": "EXIT", "timestamp": ts.isoformat(),
                   "spot": spot, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": ex_px, "reason": reason,
                   "g3_pass": True,
                   "pnl_ltp": round(pnl_l, 2), "pnl_realistic": round(pnl_r, 2)})
        self.pos = None


class OpenDriveG3Engine:
    """First-5m opening drive continuation on coiled-spring (adaptive prevR < 1.10×RV14) days.

    Verified real 1m ITM-1 options, 1 lot, 0% BTST, after costs (gap_aligned >= -0.05%):
      Rule: prevR < 1.10 × RV14 (fallback 1.15% if <5 warmup days), 09:15-09:20 bar |c-o|/o >= 0.30%,
            CE if green / PE if red, exit +20% opt TP / -15% opt SL / 45m max hold:
        - NIFTY  (2022-26): FIXED <1.15% PF 1.61 (+₹11.1k, DD ₹5.7k, R/D 1.94)
                         -> RV14 <1.10×  PF 2.21 (+₹19.1k, DD ₹5.2k, R/D 3.69, WR 60.7%, 4/5 green!)
        - SENSEX (2025-26): FIXED <1.15% PF 2.25 (+₹18.6k, DD ₹8.9k, R/D 2.09)
                         -> RV14 <1.10×  PF 2.91 (+₹26.0k, DD ₹6.2k, R/D 4.17, WR 70.8%!)
      Contrast: NO G3 dropped sharply (NIFTY PF 1.19, SENSEX PF 1.48).
    """

    def __init__(self, tag: str, step: int, lot_size: int, sym_prefix: str,
                 bar_pct: float = 0.30, prev_rng_max_pct: float = 1.15,
                 rv14_mult: float = 1.10,
                 opt_tp_pct: float = 0.20, opt_sl_pct: float = 0.15,
                 max_hold_min: int = 45):
        self.tag = tag
        self.step = step
        self.lot_size = lot_size
        self.sym_prefix = sym_prefix
        self.bar_pct = bar_pct
        self.prev_rng_max_pct = prev_rng_max_pct
        self.rv14_mult = rv14_mult
        self.opt_tp_pct = opt_tp_pct
        self.opt_sl_pct = opt_sl_pct
        self.max_hold_min = max_hold_min
        self.cur_day: Optional[dt.date] = None
        self.prev_close: Optional[float] = None
        self.last_close: Optional[float] = None
        self.prev_rng_pct: Optional[float] = None
        self.day_o: Optional[float] = None
        self.day_h: Optional[float] = None
        self.day_l: Optional[float] = None
        self.hist_rng_pct: list[float] = []
        self.traded_today = False
        self.pos: Optional[dict] = None

    def new_day(self) -> None:
        if self.last_close is not None and self.last_close > 0:
            self.prev_close = self.last_close
        if self.day_o and self.day_h is not None and self.day_l is not None and self.day_o > 0:
            r_p = (self.day_h - self.day_l) / self.day_o * 100.0
            self.prev_rng_pct = r_p
            self.hist_rng_pct.append(r_p)
            if len(self.hist_rng_pct) > 15:
                self.hist_rng_pct = self.hist_rng_pct[-15:]
        self.cur_day = None
        self.day_o = None
        self.day_h = None
        self.day_l = None
        self.traded_today = False
        self.pos = None

    def step_5m(self, ts: dt.datetime, o: float, h: float, l: float, c: float,
                live: bool, token: str, contracts: list[dict]) -> None:
        d_cur = ts.date()
        if self.cur_day != d_cur:
            if self.pos is not None and live:
                self._close(ts, c, "eod_roll", token)
            if self.last_close is not None and self.last_close > 0:
                self.prev_close = self.last_close
            if self.day_o and self.day_h is not None and self.day_l is not None and self.day_o > 0:
                r_p = (self.day_h - self.day_l) / self.day_o * 100.0
                self.prev_rng_pct = r_p
                self.hist_rng_pct.append(r_p)
                if len(self.hist_rng_pct) > 14:
                    self.hist_rng_pct = self.hist_rng_pct[-14:]
            self.cur_day = d_cur
            self.day_o, self.day_h, self.day_l = o, h, l
            self.traded_today = False
            self.pos = None
        else:
            self.day_h = h if self.day_h is None else max(self.day_h, h)
            self.day_l = l if self.day_l is None else min(self.day_l, l)
        self.last_close = c

        if self.pos is not None:
            p = self.pos
            elapsed_min = (ts - p["entry_ts"]).total_seconds() / 60.0
            if live and p["entry_ask"] > 0:
                ltp, bid, _ = fetch_quote(token, p["key"])
                px = bid if bid > 0 else ltp
                if px > 0 and px <= p["entry_ask"] * (1.0 - self.opt_sl_pct):
                    self._close(ts, c, f"opt_sl_{int(self.opt_sl_pct*100)}pct", token, q=(ltp, bid, 0.0))
                    return
                if px > 0 and px >= p["entry_ask"] * (1.0 + self.opt_tp_pct):
                    self._close(ts, c, f"opt_tp_{int(self.opt_tp_pct*100)}pct", token, q=(ltp, bid, 0.0))
                    return
            if elapsed_min >= self.max_hold_min:
                if live:
                    self._close(ts, c, f"time_{self.max_hold_min}m", token)
                else:
                    self.pos = None
                return
            if ts.time() >= dt.time(15, 15):
                if live:
                    self._close(ts, c, "eod", token)
                else:
                    self.pos = None
            return

        if not live or self.traded_today or ts.time() != dt.time(9, 15):
            return
        if self.prev_rng_pct is None or o <= 0:
            return
        # Causal RV14 baseline excluding yesterday's prevR so prevR isn't double-counted.
        base_rv = self.hist_rng_pct[:-1]
        if len(base_rv) >= 5:
            rv14_val = sum(base_rv) / len(base_rv)
            rng_thr = rv14_val * self.rv14_mult
            thr_lbl = f"{rng_thr:.2f}% ({self.rv14_mult:.2f}×RV14 {rv14_val:.2f}%)"
        else:
            rng_thr = self.prev_rng_max_pct
            thr_lbl = f"{rng_thr:.2f}% (fallback)"
        if self.prev_rng_pct >= rng_thr:
            return
        chg_pct = (c - o) / o * 100.0
        if abs(chg_pct) < self.bar_pct:
            return
        if self.prev_close is None or self.prev_close <= 0:
            return
        gp = (o - self.prev_close) / self.prev_close * 100.0
        opt = "CE" if chg_pct > 0 else "PE"
        gap_al = gp if opt == "CE" else -gp
        if gap_al < -0.05:  # All-years pooled: Counter PF 0.91 (-₹7.4k) vs Flat+Aligned PF 2.31 (+₹47.2k, 62.7% WR)
            return
        con = resolve_contract(contracts, d_cur, c, opt, step=self.step, strike_offset=-1, roll_0dte=True)
        if not con:
            return
        ltp, bid, ask = fetch_quote(token, con["instrument_key"])
        sym = f"{self.sym_prefix} {con['expiry']} {int(con['strike_price'])} {opt}"
        self.pos = {"key": con["instrument_key"], "symbol": sym, "opt": opt,
                    "dir": "long" if opt == "CE" else "short",
                    "ent": c, "entry_ts": ts, "entry_ltp": ltp, "entry_ask": ask}
        self.traded_today = True
        tp_p, sl_p = int(self.opt_tp_pct * 100), int(self.opt_sl_pct * 100)
        log_trade({"strategy": self.tag, "side": opt, "symbol": sym,
                   "instrument_key": con["instrument_key"], "action": "ENTRY", "timestamp": ts.isoformat(),
                   "spot": c, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": ask, "reason": "open_drive_5m_g3",
                   "lots": f"1 ({self.lot_size} qty)",
                   "spot_sl": f"-{sl_p}% opt SL (~{ask*(1.0-self.opt_sl_pct):.1f})",
                   "spot_tp1": f"+{tp_p}% opt TP (~{ask*(1.0+self.opt_tp_pct):.1f}) | {self.max_hold_min}m time exit",
                   "g3_pass": True,
                   "wick_note": f"🚀 09:20 OPEN DRIVE G3 | 5m bar {chg_pct:+.2f}% | prevR {self.prev_rng_pct:.2f}% < {thr_lbl} | {self.max_hold_min}m max hold (0% BTST)"})

    def _close(self, ts: dt.datetime, spot: float, reason: str, token: str,
               q: Optional[tuple[float, float, float]] = None) -> None:
        p = self.pos
        if not p:
            return
        ltp, bid, ask = q if q is not None else fetch_quote(token, p["key"])
        ex_px = bid if bid > 0 else ltp
        pnl_r = (ex_px - p["entry_ask"]) * self.lot_size if (ex_px > 0 and p["entry_ask"] > 0) else 0.0
        pnl_l = (ltp - p["entry_ltp"]) * self.lot_size if (ltp > 0 and p["entry_ltp"] > 0) else 0.0
        log_trade({"strategy": self.tag, "side": p["opt"], "symbol": p["symbol"],
                   "instrument_key": p["key"], "action": "EXIT", "timestamp": ts.isoformat(),
                   "spot": spot, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": ex_px, "reason": reason,
                   "g3_pass": True,
                   "pnl_ltp": round(pnl_l, 2), "pnl_realistic": round(pnl_r, 2)})
        self.pos = None


_IFVG_TODAY_FIRST: dict[str, tuple[dt.date, dt.datetime, str]] = {}


class IfvgG3Engine:
    """Pure 5m IFVG (Inversion FVG) reversal on coiled-spring (prevR < 1.15%) mornings.

    Verified across EVERY year & exit variant (real 1m ITM-1 options, 1 lot, 0% BTST, after costs):
      Rule: prevR < 1.15%, <=12:25 IST, 3-bar 5m FVG gap >= 0.05%, first closed 5m bar closing
            completely through the opposite side (bullish FVG -> close < bot => PE;
            bearish FVG -> close > top => CE), max 1 trade/day, TP +20% / SL -15% / 60m exit:
        - NIFTY  (2022-26): N=420 (~7.2/mo), WR 49.3%, PF 1.22 (+₹55,474, DD ₹12,804, Ret/DD 4.33 | 22:1.30 23:1.17 24:1.10 25:1.33 26:1.23)
        - SENSEX (2025-26): N=135 (~7.5/mo), WR 51.1%, PF 1.46 (+₹38,352, DD ₹8,582,  Ret/DD 4.47 | 24:1.51 25:1.50 26:1.30)
      Stress: 75% (NIFTY) / 65% (SENSEX) profit kept without top 3 winners!
      NOTE: Excluded BANKNIFTY (PF 0.80); classic FVG retest failed 12/12 across all 3 indices.
    """

    def __init__(self, tag: str, step: int, lot_size: int, sym_prefix: str,
                 gap_min_pct: float = 0.05, prev_rng_max_pct: float = 1.15,
                 opt_tp_pct: float = 0.20, opt_sl_pct: float = 0.15,
                 max_hold_min: int = 60, max_entry_time: dt.time = dt.time(12, 25),
                 max_trades_per_day: int = 2):
        self.tag = tag
        self.step = step
        self.lot_size = lot_size
        self.sym_prefix = sym_prefix
        self.gap_min_pct = gap_min_pct
        self.prev_rng_max_pct = prev_rng_max_pct
        self.opt_tp_pct = opt_tp_pct
        self.opt_sl_pct = opt_sl_pct
        self.max_hold_min = max_hold_min
        self.max_entry_time = max_entry_time
        self.max_trades_per_day = max_trades_per_day
        self.cur_day: Optional[dt.date] = None
        self.prev_close: Optional[float] = None
        self.last_close: Optional[float] = None
        self.prev_rng_pct: Optional[float] = None
        self.day_o: Optional[float] = None
        self.day_h: Optional[float] = None
        self.day_l: Optional[float] = None
        self.bars_today: list[tuple] = []
        self.fvgs: list[tuple[int, float, float, int]] = []
        self.trades_today = 0
        self.pos: Optional[dict] = None

    def new_day(self) -> None:
        if self.last_close is not None and self.last_close > 0:
            self.prev_close = self.last_close
        if self.day_o and self.day_h is not None and self.day_l is not None and self.day_o > 0:
            self.prev_rng_pct = (self.day_h - self.day_l) / self.day_o * 100.0
        self.cur_day = None
        self.day_o = None
        self.day_h = None
        self.day_l = None
        self.bars_today = []
        self.fvgs = []
        self.trades_today = 0
        self.pos = None

    def step_5m(self, ts: dt.datetime, o: float, h: float, l: float, c: float,
                live: bool, token: str, contracts: list[dict]) -> None:
        d_cur = ts.date()
        if self.cur_day != d_cur:
            if self.pos is not None and live:
                self._close(ts, c, "eod_roll", token)
            if self.last_close is not None and self.last_close > 0:
                self.prev_close = self.last_close
            if self.day_o and self.day_h is not None and self.day_l is not None and self.day_o > 0:
                self.prev_rng_pct = (self.day_h - self.day_l) / self.day_o * 100.0
            self.cur_day = d_cur
            self.day_o, self.day_h, self.day_l = o, h, l
            self.bars_today = []
            self.fvgs = []
            self.trades_today = 0
            self.pos = None
        else:
            self.day_h = h if self.day_h is None else max(self.day_h, h)
            self.day_l = l if self.day_l is None else min(self.day_l, l)
        self.last_close = c

        idx = len(self.bars_today)
        self.bars_today.append((ts, o, h, l, c))

        if self.pos is not None:
            p = self.pos
            elapsed_min = (ts - p["entry_ts"]).total_seconds() / 60.0
            if live and p["entry_ask"] > 0:
                ltp, bid, _ = fetch_quote(token, p["key"])
                px = bid if bid > 0 else ltp
                if px > 0 and px <= p["entry_ask"] * (1.0 - self.opt_sl_pct):
                    self._close(ts, c, f"opt_sl_{int(self.opt_sl_pct*100)}pct", token, q=(ltp, bid, 0.0))
                    return
                if px > 0 and px >= p["entry_ask"] * (1.0 + self.opt_tp_pct):
                    self._close(ts, c, f"opt_tp_{int(self.opt_tp_pct*100)}pct", token, q=(ltp, bid, 0.0))
                    return
            if elapsed_min >= self.max_hold_min:
                if live:
                    self._close(ts, c, f"time_{self.max_hold_min}m", token)
                else:
                    self.pos = None
                return
            if ts.time() >= dt.time(15, 15):
                if live:
                    self._close(ts, c, "eod", token)
                else:
                    self.pos = None
            return

        if idx >= 2 and self.trades_today < self.max_trades_per_day and ts.time() <= self.max_entry_time:
            gap_ok = (self.prev_close is not None and self.prev_close > 0 and self.day_o is not None
                      and abs((self.day_o - self.prev_close) / self.prev_close * 100.0) < 0.40)  # 5yr: |gap|<0.40% PF 1.35 vs >=0.40% PF 0.92
            if live and gap_ok and self.prev_rng_pct is not None and self.prev_rng_pct < self.prev_rng_max_pct:
                for z in list(self.fvgs):
                    zdir, ztop, zbot, cidx = z
                    if idx <= cidx:
                        continue
                    opt: Optional[str] = None
                    if zdir == 1 and c < zbot:
                        opt = "PE"
                    elif zdir == -1 and c > ztop:
                        opt = "CE"
                    if opt is not None:
                        con = resolve_contract(contracts, d_cur, c, opt, step=self.step, strike_offset=-1, roll_0dte=True)
                        self.fvgs.remove(z)
                        if con:
                            ltp, bid, ask = fetch_quote(token, con["instrument_key"])
                            sym = f"{self.sym_prefix} {con['expiry']} {int(con['strike_price'])} {opt}"
                            self.pos = {"key": con["instrument_key"], "symbol": sym, "opt": opt,
                                        "dir": "long" if opt == "CE" else "short",
                                        "ent": c, "entry_ts": ts, "entry_ltp": ltp, "entry_ask": ask}
                            self.trades_today += 1
                            tp_p, sl_p = int(self.opt_tp_pct * 100), int(self.opt_sl_pct * 100)
                            # Causal cross-index IFVG_G3 confirmation badge (zero lookahead: compares only vs already-fired other index today)
                            if self.sym_prefix not in _IFVG_TODAY_FIRST or _IFVG_TODAY_FIRST[self.sym_prefix][0] != d_cur:
                                _IFVG_TODAY_FIRST[self.sym_prefix] = (d_cur, ts, opt)
                            other_pfx = "SENSEX" if self.sym_prefix == "NIFTY" else ("NIFTY" if self.sym_prefix == "SENSEX" else None)
                            x_badge = ""
                            if other_pfx and other_pfx in _IFVG_TODAY_FIRST and _IFVG_TODAY_FIRST[other_pfx][0] == d_cur:
                                _, o_ts, o_opt = _IFVG_TODAY_FIRST[other_pfx]
                                lag_m = int((ts - o_ts).total_seconds() // 60)
                                if o_opt == opt:
                                    x_badge = f" | 🔥 CROSS-IDX CONFIRM ({other_pfx} {o_opt}, +{lag_m}m — PF 2.64/3.50)"
                                else:
                                    x_badge = f" | ⚠️ CROSS-IDX CONFLICT ({other_pfx} {o_opt}, +{lag_m}m — PF 0.75 SKIP!)"
                            log_trade({"strategy": self.tag, "side": opt, "symbol": sym,
                                       "instrument_key": con["instrument_key"], "action": "ENTRY", "timestamp": ts.isoformat(),
                                       "spot": c, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": ask, "reason": f"ifvg_g3_{opt.lower()}",
                                       "lots": f"1 ({self.lot_size} qty)",
                                       "spot_sl": f"-{sl_p}% opt SL (~{ask*(1.0-self.opt_sl_pct):.1f})",
                                       "spot_tp1": f"+{tp_p}% opt TP (~{ask*(1.0+self.opt_tp_pct):.1f}) | {self.max_hold_min}m time exit",
                                       "g3_pass": True,
                                       "wick_note": f"🔁 5m IFVG G3 {opt} | Inverted [{zbot:.1f}–{ztop:.1f}] | prevR {self.prev_rng_pct:.2f}% < {self.prev_rng_max_pct:.2f}% | {self.max_hold_min}m max hold (0% BTST){x_badge}"})
                            break

        if idx >= 2 and c > 0:
            _, _, h0, l0, _ = self.bars_today[idx - 2]
            if l > h0 and (l - h0) / c * 100.0 >= self.gap_min_pct:
                self.fvgs.append((1, l, h0, idx))
            elif h < l0 and (l0 - h) / c * 100.0 >= self.gap_min_pct:
                self.fvgs.append((-1, l0, h, idx))
            if len(self.fvgs) > 10:
                self.fvgs = self.fvgs[-10:]

    def _close(self, ts: dt.datetime, spot: float, reason: str, token: str,
               q: Optional[tuple[float, float, float]] = None) -> None:
        p = self.pos
        if not p:
            return
        ltp, bid, ask = q if q is not None else fetch_quote(token, p["key"])
        ex_px = bid if bid > 0 else ltp
        pnl_r = (ex_px - p["entry_ask"]) * self.lot_size if (ex_px > 0 and p["entry_ask"] > 0) else 0.0
        pnl_l = (ltp - p["entry_ltp"]) * self.lot_size if (ltp > 0 and p["entry_ltp"] > 0) else 0.0
        log_trade({"strategy": self.tag, "side": p["opt"], "symbol": p["symbol"],
                   "instrument_key": p["key"], "action": "EXIT", "timestamp": ts.isoformat(),
                   "spot": spot, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": ex_px, "reason": reason,
                   "g3_pass": True,
                   "pnl_ltp": round(pnl_l, 2), "pnl_realistic": round(pnl_r, 2)})
        self.pos = None


class IfvgG3ZeroDteStep3Engine(IfvgG3Engine):
    """NIFTY TRUE 0DTE expiry-day IFVG G3 using ATM strike + STEP3 trailing lock.

    Verified across 2022-2026 (real 1m ATM options, 1 lot=65, 0% BTST, after costs):
      - N=63 (~1/mo), WR 55.6%, PF 2.30, Net +₹35,615, DD ₹5,199, Ret/DD 6.85
      - 5/5 green years: 2022:2.03 2023:2.46 2024:3.09 2025:1.66 2026:2.93
      - Beat OTM-1 STEP3 (+₹18.3k, PF 2.21), ITM-1 ~0.65Δ (PF 1.67, DD ₹10.1k), and all split/lottery exits.
      - Rules: expiry == today, prevR < 1.15%, |gap| < 0.40%, <=12:25 IST, 5m FVG gap >= 0.05%,
               ATM (offset=0, roll_0dte=False), initial SL -30%, STEP3 locks:
               peak +30% -> lock +15%, +60% -> +35%, +100% -> +70%, EOD exit 15:15 IST.
    """

    STEP3_LOCKS = ((0.30, 0.15), (0.60, 0.35), (1.00, 0.70))

    def __init__(self, tag: str = "nifty_0dte_ifvg_g3_step3", step: int = 50,
                 lot_size: int = 65, sym_prefix: str = "NIFTY"):
        super().__init__(tag=tag, step=step, lot_size=lot_size, sym_prefix=sym_prefix,
                         opt_tp_pct=0.0, opt_sl_pct=0.30, max_hold_min=360,
                         max_trades_per_day=1)

    def step_5m(self, ts: dt.datetime, o: float, h: float, l: float, c: float,
                live: bool, token: str, contracts: list[dict]) -> None:
        d_cur = ts.date()
        if self.cur_day != d_cur:
            if self.pos is not None and live:
                self._close(ts, c, "eod_roll", token)
            if self.last_close is not None and self.last_close > 0:
                self.prev_close = self.last_close
            if self.day_o and self.day_h is not None and self.day_l is not None and self.day_o > 0:
                self.prev_rng_pct = (self.day_h - self.day_l) / self.day_o * 100.0
            self.cur_day = d_cur
            self.day_o, self.day_h, self.day_l = o, h, l
            self.bars_today = []
            self.fvgs = []
            self.trades_today = 0
            self.pos = None
        else:
            self.day_h = h if self.day_h is None else max(self.day_h, h)
            self.day_l = l if self.day_l is None else min(self.day_l, l)
        self.last_close = c

        idx = len(self.bars_today)
        self.bars_today.append((ts, o, h, l, c))

        if self.pos is not None:
            p = self.pos
            if live and p["entry_ask"] > 0:
                ltp, bid, _ = fetch_quote(token, p["key"])
                px = bid if bid > 0 else ltp
                if px > 0:
                    if px <= p["sl_px"]:
                        lk = p.get("lock_pct")
                        reason = f"step_lock_{int(lk*100)}pct" if lk is not None else "opt_sl_30pct"
                        self._close(ts, c, reason, token, q=(ltp, bid, 0.0))
                        return
                    ret = (px - p["entry_ask"]) / p["entry_ask"]
                    if ret > p["peak_pct"]:
                        p["peak_pct"] = ret
                        for trig, lk in self.STEP3_LOCKS:
                            if p["peak_pct"] >= trig:
                                new_sl = p["entry_ask"] * (1.0 + lk)
                                if new_sl > p["sl_px"]:
                                    p["sl_px"] = new_sl
                                    p["lock_pct"] = lk
            if ts.time() >= dt.time(15, 15):
                if live:
                    self._close(ts, c, "eod", token)
                else:
                    self.pos = None
            return

        is_0dte = any(str(ct.get("expiry")) == d_cur.isoformat() for ct in contracts)
        if idx >= 2 and self.trades_today < self.max_trades_per_day and ts.time() <= self.max_entry_time and is_0dte:
            gap_ok = (self.prev_close is not None and self.prev_close > 0 and self.day_o is not None
                      and abs((self.day_o - self.prev_close) / self.prev_close * 100.0) < 0.40)
            if live and gap_ok and self.prev_rng_pct is not None and self.prev_rng_pct < self.prev_rng_max_pct:
                for z in list(self.fvgs):
                    zdir, ztop, zbot, cidx = z
                    if idx <= cidx:
                        continue
                    opt: Optional[str] = None
                    if zdir == 1 and c < zbot:
                        opt = "PE"
                    elif zdir == -1 and c > ztop:
                        opt = "CE"
                    if opt is not None:
                        con = resolve_contract(contracts, d_cur, c, opt, step=self.step, strike_offset=0, roll_0dte=False)
                        self.fvgs.remove(z)
                        if con and str(con.get("expiry")) == d_cur.isoformat():
                            ltp, bid, ask = fetch_quote(token, con["instrument_key"])
                            if ask <= 2.0:
                                continue
                            sym = f"{self.sym_prefix} {con['expiry']} {int(con['strike_price'])} {opt}"
                            sl_px = ask * (1.0 - self.opt_sl_pct)
                            self.pos = {"key": con["instrument_key"], "symbol": sym, "opt": opt,
                                        "dir": "long" if opt == "CE" else "short",
                                        "ent": c, "entry_ts": ts, "entry_ltp": ltp, "entry_ask": ask,
                                        "sl_px": sl_px, "peak_pct": 0.0, "lock_pct": None}
                            self.trades_today += 1
                            log_trade({"strategy": self.tag, "side": opt, "symbol": sym,
                                       "instrument_key": con["instrument_key"], "action": "ENTRY", "timestamp": ts.isoformat(),
                                       "spot": c, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": ask,
                                       "reason": f"0dte_ifvg_g3_{opt.lower()}",
                                       "lots": f"1 ({self.lot_size} qty)",
                                       "spot_sl": f"-30% init SL (~{sl_px:.1f})",
                                       "spot_tp1": "STEP3: +15%@+30%, +35%@+60%, +70%@+100% | EOD 15:15",
                                       "g3_pass": True,
                                       "wick_note": f"⚡ TRUE 0DTE 5m IFVG G3 {opt} (ATM) | Inverted [{zbot:.1f}–{ztop:.1f}] | prevR {self.prev_rng_pct:.2f}% < 1.15% | STEP3 trail (0% BTST)"})
                            break

        if idx >= 2 and c > 0:
            _, _, h0, l0, _ = self.bars_today[idx - 2]
            if l > h0 and (l - h0) / c * 100.0 >= self.gap_min_pct:
                self.fvgs.append((1, l, h0, idx))
            elif h < l0 and (l0 - h) / c * 100.0 >= self.gap_min_pct:
                self.fvgs.append((-1, l0, h, idx))
            if len(self.fvgs) > 10:
                self.fvgs = self.fvgs[-10:]


class AfternoonDriveG3Engine:
    """First 5m afternoon institutional impulse (|bar|>=0.18%) in 13:30-14:45 IST on G3 (<1.15%) days.

    [P2 MED] — stress-audited real 1m ITM-1 options, 1 lot, 0% BTST, after costs:
      - NIFTY  (2022-26): N=95 (~1.8/mo), WR 49.5%, PF 1.25, +₹18,956, DD ₹14,217, R/D 1.33 (4/5 green, MaxCL=8, 39.6% kept w/o top 3)
      - SENSEX (2025-26): N=34 (~1.9/mo), WR 58.8%, PF 1.60, +₹13,502, DD ₹6,485,  R/D 2.08 (MaxCL=4, 16.6% kept w/o top 3)
      - Broad plateau 0.15%..0.25% green 8/8 cells across both indices; graded [P2 MED] pending live paper trades.
    """

    def __init__(self, tag: str, step: int, lot_size: int, sym_prefix: str,
                 bar_pct: float = 0.18, prev_rng_max_pct: float = 1.15,
                 opt_tp_pct: float = 0.20, opt_sl_pct: float = 0.15,
                 max_hold_min: int = 60,
                 win_start: dt.time = dt.time(13, 30), win_end: dt.time = dt.time(14, 45)):
        self.tag = tag
        self.step = step
        self.lot_size = lot_size
        self.sym_prefix = sym_prefix
        self.bar_pct = bar_pct
        self.prev_rng_max_pct = prev_rng_max_pct
        self.opt_tp_pct = opt_tp_pct
        self.opt_sl_pct = opt_sl_pct
        self.max_hold_min = max_hold_min
        self.win_start = win_start
        self.win_end = win_end
        self.cur_day: Optional[dt.date] = None
        self.last_close: Optional[float] = None
        self.prev_rng_pct: Optional[float] = None
        self.day_o: Optional[float] = None
        self.day_h: Optional[float] = None
        self.day_l: Optional[float] = None
        self.traded_today = False
        self.pos: Optional[dict] = None

    def new_day(self) -> None:
        if self.day_o and self.day_h is not None and self.day_l is not None and self.day_o > 0:
            self.prev_rng_pct = (self.day_h - self.day_l) / self.day_o * 100.0
        self.cur_day = None
        self.day_o = None
        self.day_h = None
        self.day_l = None
        self.traded_today = False
        self.pos = None

    def step_5m(self, ts: dt.datetime, o: float, h: float, l: float, c: float,
                live: bool, token: str, contracts: list[dict]) -> None:
        d_cur = ts.date()
        if self.cur_day != d_cur:
            if self.pos is not None and live:
                self._close(ts, c, "eod_roll", token)
            if self.day_o and self.day_h is not None and self.day_l is not None and self.day_o > 0:
                self.prev_rng_pct = (self.day_h - self.day_l) / self.day_o * 100.0
            self.cur_day = d_cur
            self.day_o, self.day_h, self.day_l = o, h, l
            self.traded_today = False
            self.pos = None
        else:
            self.day_h = h if self.day_h is None else max(self.day_h, h)
            self.day_l = l if self.day_l is None else min(self.day_l, l)
        self.last_close = c

        if self.pos is not None:
            p = self.pos
            elapsed_min = (ts - p["entry_ts"]).total_seconds() / 60.0
            if live and p["entry_ask"] > 0:
                ltp, bid, _ = fetch_quote(token, p["key"])
                px = bid if bid > 0 else ltp
                if px > 0 and px <= p["entry_ask"] * (1.0 - self.opt_sl_pct):
                    self._close(ts, c, f"opt_sl_{int(self.opt_sl_pct*100)}pct", token, q=(ltp, bid, 0.0))
                    return
                if px > 0 and px >= p["entry_ask"] * (1.0 + self.opt_tp_pct):
                    self._close(ts, c, f"opt_tp_{int(self.opt_tp_pct*100)}pct", token, q=(ltp, bid, 0.0))
                    return
            if elapsed_min >= self.max_hold_min or ts.time() >= dt.time(15, 15):
                if live:
                    reason = "eod" if ts.time() >= dt.time(15, 15) else f"time_{self.max_hold_min}m"
                    self._close(ts, c, reason, token)
                else:
                    self.pos = None
            return

        if not live or self.traded_today or not (self.win_start <= ts.time() <= self.win_end):
            return
        if self.prev_rng_pct is None or self.prev_rng_pct >= self.prev_rng_max_pct or o <= 0:
            return
        chg_pct = (c - o) / o * 100.0
        if abs(chg_pct) < self.bar_pct:
            return
        opt = "CE" if chg_pct > 0 else "PE"
        con = resolve_contract(contracts, d_cur, c, opt, step=self.step, strike_offset=-1, roll_0dte=True)
        if not con:
            return
        ltp, bid, ask = fetch_quote(token, con["instrument_key"])
        sym = f"{self.sym_prefix} {con['expiry']} {int(con['strike_price'])} {opt}"
        self.pos = {"key": con["instrument_key"], "symbol": sym, "opt": opt,
                    "dir": "long" if opt == "CE" else "short",
                    "ent": c, "entry_ts": ts, "entry_ltp": ltp, "entry_ask": ask}
        self.traded_today = True
        tp_p, sl_p = int(self.opt_tp_pct * 100), int(self.opt_sl_pct * 100)
        log_trade({"strategy": self.tag, "side": opt, "symbol": sym,
                   "instrument_key": con["instrument_key"], "action": "ENTRY", "timestamp": ts.isoformat(),
                   "spot": c, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": ask, "reason": "pm_drive_5m_g3",
                   "lots": f"1 ({self.lot_size} qty)",
                   "spot_sl": f"-{sl_p}% opt SL (~{ask*(1.0-self.opt_sl_pct):.1f})",
                   "spot_tp1": f"+{tp_p}% opt TP (~{ask*(1.0+self.opt_tp_pct):.1f}) | {self.max_hold_min}m / EOD 15:15",
                   "g3_pass": True,
                   "wick_note": f"🌇 PM DRIVE G3 (13:30-14:45) | 5m bar {chg_pct:+.2f}% | prevR {self.prev_rng_pct:.2f}% < {self.prev_rng_max_pct:.2f}% | [P2 MED] 0% BTST"})

    def _close(self, ts: dt.datetime, spot: float, reason: str, token: str,
               q: Optional[tuple[float, float, float]] = None) -> None:
        p = self.pos
        if not p:
            return
        ltp, bid, ask = q if q is not None else fetch_quote(token, p["key"])
        ex_px = bid if bid > 0 else ltp
        pnl_r = (ex_px - p["entry_ask"]) * self.lot_size if (ex_px > 0 and p["entry_ask"] > 0) else 0.0
        pnl_l = (ltp - p["entry_ltp"]) * self.lot_size if (ltp > 0 and p["entry_ltp"] > 0) else 0.0
        log_trade({"strategy": self.tag, "side": p["opt"], "symbol": p["symbol"],
                   "instrument_key": p["key"], "action": "EXIT", "timestamp": ts.isoformat(),
                   "spot": spot, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": ex_px, "reason": reason,
                   "g3_pass": True,
                   "pnl_ltp": round(pnl_l, 2), "pnl_realistic": round(pnl_r, 2)})
        self.pos = None


class PrevCBounceWideEngine:
    """Wide-day (prevR >= 1.00×RV14) mean-reversion bounce when a >=0.35% swing crosses back through prevC.

    [P1 HIGH] — 24/24 sensitivity grid GREEN across both indices (real 1m ATM options, 1 lot, 0% BTST, after costs):
      - NIFTY  (2022-26): N=121 (~2.2/mo), WR 54.5%, PF 1.32, +₹21,618, DD ₹10,173, R/D 2.13, 5/5 green (22:1.12..26:2.53)
      - SENSEX (2025-26): N=41  (~2.3/mo), WR 56.1%, PF 2.74, +₹27,024, DD ₹4,700,  R/D 5.75, 3/3 green (24:99, 25:1.90, 26:4.36)
      - Zero overlap with G3 engines (runs strictly on WIDE >= RV14 digestion days).
      - Strictly 1 trade/day (NIFTY T2 lost PF 0.92, -₹4.4k).
    """

    def __init__(self, tag: str, step: int, lot_size: int, sym_prefix: str,
                 gap_min_pct: float = 0.10, swing_min_pct: float = 0.35,
                 rv14_mult: float = 1.00, fallback_prev_rng_pct: float = 1.15,
                 opt_tp_pct: float = 0.20, opt_sl_pct: float = 0.15,
                 max_hold_min: int = 60, max_entry_time: dt.time = dt.time(14, 15)):
        self.tag = tag
        self.step = step
        self.lot_size = lot_size
        self.sym_prefix = sym_prefix
        self.gap_min_pct = gap_min_pct
        self.swing_min_pct = swing_min_pct
        self.rv14_mult = rv14_mult
        self.fallback_prev_rng_pct = fallback_prev_rng_pct
        self.opt_tp_pct = opt_tp_pct
        self.opt_sl_pct = opt_sl_pct
        self.max_hold_min = max_hold_min
        self.max_entry_time = max_entry_time
        self.cur_day: Optional[dt.date] = None
        self.prev_close: Optional[float] = None
        self.last_close: Optional[float] = None
        self.prev_rng_pct: Optional[float] = None
        self.hist_rng_pct: list[float] = []
        self.day_o: Optional[float] = None
        self.day_h: Optional[float] = None
        self.day_l: Optional[float] = None
        self.prior_hi: Optional[float] = None
        self.prior_lo: Optional[float] = None
        self.bars_count = 0
        self.traded_today = False
        self.pos: Optional[dict] = None

    def _roll_day(self) -> None:
        if self.last_close is not None and self.last_close > 0:
            self.prev_close = self.last_close
        if self.day_o and self.day_h is not None and self.day_l is not None and self.day_o > 0:
            rp = (self.day_h - self.day_l) / self.day_o * 100.0
            self.prev_rng_pct = rp
            self.hist_rng_pct.append(rp)
            if len(self.hist_rng_pct) > 15:
                self.hist_rng_pct = self.hist_rng_pct[-15:]
        self.cur_day = None
        self.day_o = None
        self.day_h = None
        self.day_l = None
        self.prior_hi = None
        self.prior_lo = None
        self.bars_count = 0
        self.traded_today = False
        self.pos = None

    def new_day(self) -> None:
        self._roll_day()

    def step_5m(self, ts: dt.datetime, o: float, h: float, l: float, c: float,
                live: bool, token: str, contracts: list[dict]) -> None:
        d_cur = ts.date()
        if self.cur_day != d_cur:
            if self.pos is not None and live:
                self._close(ts, c, "eod_roll", token)
            self._roll_day()
            self.cur_day = d_cur
            self.day_o, self.day_h, self.day_l = o, h, l
        else:
            self.day_h = h if self.day_h is None else max(self.day_h, h)
            self.day_l = l if self.day_l is None else min(self.day_l, l)
        self.last_close = c

        idx = self.bars_count
        prev_hi, prev_lo = self.prior_hi, self.prior_lo
        self.prior_hi = h if self.prior_hi is None else max(self.prior_hi, h)
        self.prior_lo = l if self.prior_lo is None else min(self.prior_lo, l)
        self.bars_count += 1

        if self.pos is not None:
            p = self.pos
            elapsed_min = (ts - p["entry_ts"]).total_seconds() / 60.0
            if live and p["entry_ask"] > 0:
                ltp, bid, _ = fetch_quote(token, p["key"])
                px = bid if bid > 0 else ltp
                if px > 0 and px <= p["entry_ask"] * (1.0 - self.opt_sl_pct):
                    self._close(ts, c, f"opt_sl_{int(self.opt_sl_pct*100)}pct", token, q=(ltp, bid, 0.0))
                    return
                if px > 0 and px >= p["entry_ask"] * (1.0 + self.opt_tp_pct):
                    self._close(ts, c, f"opt_tp_{int(self.opt_tp_pct*100)}pct", token, q=(ltp, bid, 0.0))
                    return
            if elapsed_min >= self.max_hold_min or ts.time() >= dt.time(15, 15):
                if live:
                    reason = "eod" if ts.time() >= dt.time(15, 15) else f"time_{self.max_hold_min}m"
                    self._close(ts, c, reason, token)
                else:
                    self.pos = None
            return

        if not live or self.traded_today or idx < 6 or ts.time() > self.max_entry_time:
            return
        if self.prev_rng_pct is None or self.prev_close is None or self.prev_close <= 0 or not self.day_o:
            return
        base_rv = self.hist_rng_pct[:-1]
        if len(base_rv) >= 5:
            rv14 = sum(base_rv) / len(base_rv)
            thr = rv14 * self.rv14_mult
            thr_lbl = f"{thr:.2f}% ({self.rv14_mult:.2f}×RV14 {rv14:.2f}%)"
        else:
            thr = self.fallback_prev_rng_pct
            thr_lbl = f"{thr:.2f}% (fallback)"
        if self.prev_rng_pct < thr:
            return
        gp = (self.day_o - self.prev_close) / self.prev_close * 100.0
        if abs(gp) < self.gap_min_pct:
            return
        # GapUp crosses below prevC -> CE bounce; GapDn crosses above prevC -> PE bounce
        if gp > 0:
            if not (c < self.prev_close) or prev_hi is None:
                return
            swing = (prev_hi - self.prev_close) / self.prev_close * 100.0
            opt = "CE"
        else:
            if not (c > self.prev_close) or prev_lo is None:
                return
            swing = (self.prev_close - prev_lo) / self.prev_close * 100.0
            opt = "PE"
        if swing < self.swing_min_pct:
            return
        con = resolve_contract(contracts, d_cur, c, opt, step=self.step, strike_offset=0, roll_0dte=True)
        if not con:
            return
        ltp, bid, ask = fetch_quote(token, con["instrument_key"])
        sym = f"{self.sym_prefix} {con['expiry']} {int(con['strike_price'])} {opt}"
        self.pos = {"key": con["instrument_key"], "symbol": sym, "opt": opt,
                    "dir": "long" if opt == "CE" else "short",
                    "ent": c, "entry_ts": ts, "entry_ltp": ltp, "entry_ask": ask}
        self.traded_today = True
        tp_p, sl_p = int(self.opt_tp_pct * 100), int(self.opt_sl_pct * 100)
        log_trade({"strategy": self.tag, "side": opt, "symbol": sym,
                   "instrument_key": con["instrument_key"], "action": "ENTRY", "timestamp": ts.isoformat(),
                   "spot": c, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": ask, "reason": "prevc_bounce_wide",
                   "lots": f"1 ({self.lot_size} qty)",
                   "spot_sl": f"-{sl_p}% opt SL (~{ask*(1.0-self.opt_sl_pct):.1f})",
                   "spot_tp1": f"+{tp_p}% opt TP (~{ask*(1.0+self.opt_tp_pct):.1f}) | {self.max_hold_min}m / EOD 15:15",
                   "g3_pass": True,
                   "wick_note": f"🧲 WIDE-DAY prevC BOUNCE {opt} (ATM) | Gap {gp:+.2f}% | Swing {swing:.2f}% -> prevC {self.prev_close:.1f} | prevR {self.prev_rng_pct:.2f}% >= {thr_lbl} | 0% BTST"})

    def _close(self, ts: dt.datetime, spot: float, reason: str, token: str,
               q: Optional[tuple[float, float, float]] = None) -> None:
        p = self.pos
        if not p:
            return
        ltp, bid, ask = q if q is not None else fetch_quote(token, p["key"])
        ex_px = bid if bid > 0 else ltp
        pnl_r = (ex_px - p["entry_ask"]) * self.lot_size if (ex_px > 0 and p["entry_ask"] > 0) else 0.0
        pnl_l = (ltp - p["entry_ltp"]) * self.lot_size if (ltp > 0 and p["entry_ltp"] > 0) else 0.0
        log_trade({"strategy": self.tag, "side": p["opt"], "symbol": p["symbol"],
                   "instrument_key": p["key"], "action": "EXIT", "timestamp": ts.isoformat(),
                   "spot": spot, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": ex_px, "reason": reason,
                   "g3_pass": True,
                   "pnl_ltp": round(pnl_l, 2), "pnl_realistic": round(pnl_r, 2)})
        self.pos = None


class BbFollowNarrowEngine:
    """NARROW-day (prevR < 1.00×RV14) BB(20, 3.0σ) extreme-stretch FOLLOW (trend continuation).

    [P1 HIGH] — 5/5 plateau rows (z=2.0..3.0) GREEN on NIFTY (real 1m ITM-1 options, 1 lot, 0% BTST, after costs):
      - NIFTY (2022-26, z>=3.0): N=421 (~7.8/mo), WR 50.4%, PF 1.33, +₹71,725, DD ₹15,914, R/D 4.51, MCL=4, K3=83.1%!
      - Mirror opposite (FADE) LOST -₹1,62,513 (PF 0.54, 0/5 green) on identical days.
      - NIFTY-only [P1 HIGH] (SENSEX K3 was negative over 18m).
    """

    def __init__(self, tag: str = "nifty_5m_bb30_follow_narrow", step: int = 50,
                 lot_size: int = 65, sym_prefix: str = "NIFTY",
                 z_min: float = 3.0, lookback: int = 20, fallback_prev_rng_pct: float = 1.15,
                 opt_tp_pct: float = 0.20, opt_sl_pct: float = 0.15,
                 max_hold_min: int = 45, max_entry_time: dt.time = dt.time(14, 0),
                 min_ema_dist_pct: float = 0.12, ema_len: int = 9):
        self.tag = tag
        self.step = step
        self.lot_size = lot_size
        self.sym_prefix = sym_prefix
        self.z_min = z_min
        self.lookback = lookback
        self.fallback_prev_rng_pct = fallback_prev_rng_pct
        self.opt_tp_pct = opt_tp_pct
        self.opt_sl_pct = opt_sl_pct
        self.max_hold_min = max_hold_min
        self.max_entry_time = max_entry_time
        self.min_ema_dist_pct = min_ema_dist_pct
        self.k_ema = 2.0 / (ema_len + 1.0)
        self.cur_day: Optional[dt.date] = None
        self.prev_rng_pct: Optional[float] = None
        self.hist_rng_pct: list[float] = []
        self.day_o: Optional[float] = None
        self.day_h: Optional[float] = None
        self.day_l: Optional[float] = None
        self.closes_today: list[float] = []
        self.ema: Optional[float] = None
        self.traded_today = False
        self.pos: Optional[dict] = None

    def _roll_day(self) -> None:
        if self.day_o and self.day_h is not None and self.day_l is not None and self.day_o > 0:
            rp = (self.day_h - self.day_l) / self.day_o * 100.0
            self.prev_rng_pct = rp
            self.hist_rng_pct.append(rp)
            if len(self.hist_rng_pct) > 15:
                self.hist_rng_pct = self.hist_rng_pct[-15:]
        self.cur_day = None
        self.day_o = self.day_h = self.day_l = None
        self.closes_today = []
        self.ema = None
        self.traded_today = False
        self.pos = None

    def new_day(self) -> None:
        self._roll_day()

    def step_5m(self, ts: dt.datetime, o: float, h: float, l: float, c: float,
                live: bool, token: str, contracts: list[dict]) -> None:
        d_cur = ts.date()
        if self.cur_day != d_cur:
            if self.pos is not None and live:
                self._close(ts, c, "eod_roll", token)
            self._roll_day()
            self.cur_day = d_cur
            self.day_o, self.day_h, self.day_l = o, h, l
        else:
            self.day_h = h if self.day_h is None else max(self.day_h, h)
            self.day_l = l if self.day_l is None else min(self.day_l, l)

        win = self.closes_today[-self.lookback:]
        self.closes_today.append(c)
        self.ema = c if self.ema is None else (c * self.k_ema + self.ema * (1.0 - self.k_ema))

        if self.pos is not None:
            p = self.pos
            elapsed_min = (ts - p["entry_ts"]).total_seconds() / 60.0
            if live and p["entry_ask"] > 0:
                ltp, bid, _ = fetch_quote(token, p["key"])
                px = bid if bid > 0 else ltp
                if px > 0 and px <= p["entry_ask"] * (1.0 - self.opt_sl_pct):
                    self._close(ts, c, f"opt_sl_{int(self.opt_sl_pct*100)}pct", token, q=(ltp, bid, 0.0))
                    return
                if px > 0 and px >= p["entry_ask"] * (1.0 + self.opt_tp_pct):
                    self._close(ts, c, f"opt_tp_{int(self.opt_tp_pct*100)}pct", token, q=(ltp, bid, 0.0))
                    return
            if elapsed_min >= self.max_hold_min or ts.time() >= dt.time(15, 15):
                if live:
                    reason = "eod" if ts.time() >= dt.time(15, 15) else f"time_{self.max_hold_min}m"
                    self._close(ts, c, reason, token)
                else:
                    self.pos = None
            return

        if not live or self.traded_today or len(win) < self.lookback or ts.time() > self.max_entry_time:
            return
        if self.prev_rng_pct is None:
            return
        base_rv = self.hist_rng_pct[:-1]
        thr = (sum(base_rv) / len(base_rv)) if len(base_rv) >= 5 else self.fallback_prev_rng_pct
        if self.prev_rng_pct >= thr:
            return
        mu = sum(win) / len(win)
        var = sum((x - mu) ** 2 for x in win) / len(win)
        sd = var ** 0.5
        if sd <= 0:
            return
        z = (c - mu) / sd
        if abs(z) < self.z_min:
            return
        ema_dist_pct = abs(c - self.ema) / c * 100.0 if (self.ema is not None and c > 0) else 0.0
        if self.min_ema_dist_pct is not None and ema_dist_pct < self.min_ema_dist_pct:
            print(f"[{self.tag}] skip dead-squeeze BB30 {ts.isoformat()}: |c-EMA9|={ema_dist_pct:.3f}% < {self.min_ema_dist_pct:.2f}%")
            return
        opt = "CE" if z > 0 else "PE"
        con = resolve_contract(contracts, d_cur, c, opt, step=self.step, strike_offset=-1, roll_0dte=True)
        if not con:
            return
        ltp, bid, ask = fetch_quote(token, con["instrument_key"])
        sym = f"{self.sym_prefix} {con['expiry']} {int(con['strike_price'])} {opt}"
        self.pos = {"key": con["instrument_key"], "symbol": sym, "opt": opt,
                    "dir": "long" if opt == "CE" else "short",
                    "ent": c, "entry_ts": ts, "entry_ltp": ltp, "entry_ask": ask}
        self.traded_today = True
        tp_p, sl_p = int(self.opt_tp_pct * 100), int(self.opt_sl_pct * 100)
        log_trade({"strategy": self.tag, "side": opt, "symbol": sym,
                   "instrument_key": con["instrument_key"], "action": "ENTRY", "timestamp": ts.isoformat(),
                   "spot": c, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": ask, "reason": "bb30_follow_narrow",
                   "lots": f"1 ({self.lot_size} qty)",
                   "spot_sl": f"-{sl_p}% opt SL (~{ask*(1.0-self.opt_sl_pct):.1f})",
                   "spot_tp1": f"+{tp_p}% opt TP (~{ask*(1.0+self.opt_tp_pct):.1f}) | {self.max_hold_min}m / EOD 15:15",
                   "g3_pass": True,
                   "wick_note": f"⚡ BB20 {z:+.2f}σ FOLLOW (NARROW {self.prev_rng_pct:.2f}% < RV14 {thr:.2f}% | |c-EMA9| {ema_dist_pct:.2f}%) | K3 86.2% | 0% BTST"})

    def _close(self, ts: dt.datetime, spot: float, reason: str, token: str,
               q: Optional[tuple[float, float, float]] = None) -> None:
        p = self.pos
        if not p:
            return
        ltp, bid, ask = q if q is not None else fetch_quote(token, p["key"])
        ex_px = bid if bid > 0 else ltp
        pnl_r = (ex_px - p["entry_ask"]) * self.lot_size if (ex_px > 0 and p["entry_ask"] > 0) else 0.0
        pnl_l = (ltp - p["entry_ltp"]) * self.lot_size if (ltp > 0 and p["entry_ltp"] > 0) else 0.0
        log_trade({"strategy": self.tag, "side": p["opt"], "symbol": p["symbol"],
                   "instrument_key": p["key"], "action": "EXIT", "timestamp": ts.isoformat(),
                   "spot": spot, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": ex_px, "reason": reason,
                   "g3_pass": True,
                   "pnl_ltp": round(pnl_l, 2), "pnl_realistic": round(pnl_r, 2)})
        self.pos = None


class Imp3FollowEngine:
    """3 consecutive same-color 5m bars totaling >= 0.40% — FOLLOW institutional impulse (ALL regimes).

    [P1 HIGH] — 10/10 plateau rows (0.35%..0.55%) GREEN across both indices (real 1m ITM-1, 1 lot, 0% BTST):
      - NIFTY  (2022-26): N=240 (~4.4/mo), WR 52.1%, PF 1.28, +₹55,597, DD ₹19,843, R/D 2.80, MCL=4, K3=73.9%
      - SENSEX (2025-26): N=76  (~4.2/mo), WR 53.9%, PF 1.53, +₹33,308, DD ₹8,451,  R/D 3.94, MCL=5, K3=52.2%, 3/3 green!
      - Mirror opposite (FADE) LOST -₹50,455 (PF 0.50).
    """

    def __init__(self, tag: str, step: int, lot_size: int, sym_prefix: str,
                 min_mv_pct: float = 0.40, opt_tp_pct: float = 0.20, opt_sl_pct: float = 0.15,
                 max_hold_min: int = 45, max_entry_time: dt.time = dt.time(14, 0)):
        self.tag = tag
        self.step = step
        self.lot_size = lot_size
        self.sym_prefix = sym_prefix
        self.min_mv_pct = min_mv_pct
        self.opt_tp_pct = opt_tp_pct
        self.opt_sl_pct = opt_sl_pct
        self.max_hold_min = max_hold_min
        self.max_entry_time = max_entry_time
        self.cur_day: Optional[dt.date] = None
        self.bars_today: list[tuple[float, float]] = []  # (o, c)
        self.traded_today = False
        self.pos: Optional[dict] = None

    def new_day(self) -> None:
        self.cur_day = None
        self.bars_today = []
        self.traded_today = False
        self.pos = None

    def step_5m(self, ts: dt.datetime, o: float, h: float, l: float, c: float,
                live: bool, token: str, contracts: list[dict]) -> None:
        d_cur = ts.date()
        if self.cur_day != d_cur:
            if self.pos is not None and live:
                self._close(ts, c, "eod_roll", token)
            self.cur_day = d_cur
            self.bars_today = []
            self.traded_today = False
            self.pos = None

        self.bars_today.append((o, c))
        if len(self.bars_today) > 5:
            self.bars_today = self.bars_today[-5:]

        if self.pos is not None:
            p = self.pos
            elapsed_min = (ts - p["entry_ts"]).total_seconds() / 60.0
            if live and p["entry_ask"] > 0:
                ltp, bid, _ = fetch_quote(token, p["key"])
                px = bid if bid > 0 else ltp
                if px > 0 and px <= p["entry_ask"] * (1.0 - self.opt_sl_pct):
                    self._close(ts, c, f"opt_sl_{int(self.opt_sl_pct*100)}pct", token, q=(ltp, bid, 0.0))
                    return
                if px > 0 and px >= p["entry_ask"] * (1.0 + self.opt_tp_pct):
                    self._close(ts, c, f"opt_tp_{int(self.opt_tp_pct*100)}pct", token, q=(ltp, bid, 0.0))
                    return
            if elapsed_min >= self.max_hold_min or ts.time() >= dt.time(15, 15):
                if live:
                    reason = "eod" if ts.time() >= dt.time(15, 15) else f"time_{self.max_hold_min}m"
                    self._close(ts, c, reason, token)
                else:
                    self.pos = None
            return

        if not live or self.traded_today or len(self.bars_today) < 3 or ts.time() > self.max_entry_time:
            return
        b3 = self.bars_today[-3:]
        if b3[0][0] <= 0:
            return
        all_g = all(bc > bo for bo, bc in b3)
        all_r = all(bc < bo for bo, bc in b3)
        mv = (b3[-1][1] - b3[0][0]) / b3[0][0] * 100.0
        if not (all_g or all_r) or abs(mv) < self.min_mv_pct:
            return
        opt = "CE" if all_g else "PE"
        con = resolve_contract(contracts, d_cur, c, opt, step=self.step, strike_offset=-1, roll_0dte=True)
        if not con:
            return
        ltp, bid, ask = fetch_quote(token, con["instrument_key"])
        sym = f"{self.sym_prefix} {con['expiry']} {int(con['strike_price'])} {opt}"
        self.pos = {"key": con["instrument_key"], "symbol": sym, "opt": opt,
                    "dir": "long" if opt == "CE" else "short",
                    "ent": c, "entry_ts": ts, "entry_ltp": ltp, "entry_ask": ask}
        self.traded_today = True
        tp_p, sl_p = int(self.opt_tp_pct * 100), int(self.opt_sl_pct * 100)
        log_trade({"strategy": self.tag, "side": opt, "symbol": sym,
                   "instrument_key": con["instrument_key"], "action": "ENTRY", "timestamp": ts.isoformat(),
                   "spot": c, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": ask, "reason": "imp3_follow",
                   "lots": f"1 ({self.lot_size} qty)",
                   "spot_sl": f"-{sl_p}% opt SL (~{ask*(1.0-self.opt_sl_pct):.1f})",
                   "spot_tp1": f"+{tp_p}% opt TP (~{ask*(1.0+self.opt_tp_pct):.1f}) | {self.max_hold_min}m / EOD 15:15",
                   "g3_pass": True,
                   "wick_note": f"🚀 3-BAR IMPULSE FOLLOW ({mv:+.2f}%) | ALL regimes | MCL 4–5 | 0% BTST"})

    def _close(self, ts: dt.datetime, spot: float, reason: str, token: str,
               q: Optional[tuple[float, float, float]] = None) -> None:
        p = self.pos
        if not p:
            return
        ltp, bid, ask = q if q is not None else fetch_quote(token, p["key"])
        ex_px = bid if bid > 0 else ltp
        pnl_r = (ex_px - p["entry_ask"]) * self.lot_size if (ex_px > 0 and p["entry_ask"] > 0) else 0.0
        pnl_l = (ltp - p["entry_ltp"]) * self.lot_size if (ltp > 0 and p["entry_ltp"] > 0) else 0.0
        log_trade({"strategy": self.tag, "side": p["opt"], "symbol": p["symbol"],
                   "instrument_key": p["key"], "action": "EXIT", "timestamp": ts.isoformat(),
                   "spot": spot, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": ex_px, "reason": reason,
                   "g3_pass": True,
                   "pnl_ltp": round(pnl_l, 2), "pnl_realistic": round(pnl_r, 2)})
        self.pos = None


class Ema9TwapNarrowEngine:
    """3m EMA9 x TWAP cross on NARROW days (prevR < RV14), max 1/d, exit on 3m EMA9 close breach or -25% SL.

    NOTE: Index spot has no genuine traded volume -> uses TWAP (equal-weighted intraday mean of (H+L+C)/3).
    Verified 10/10 plateau (EMA 7/9/11, SL -20%/-25%/-30%) on real 1m ITM-1 options, 0% BTST:
      - NIFTY  [P1 HIGH]: N=525, WR 32.2%, PF 1.32 (+₹67.6k, DD ₹24.2k, K3 49.2%; non-OR10 PF 1.52!)
      - SENSEX [P2 MED] : N=161, WR 33.5%, PF 1.56 (+₹36.7k, DD ₹7.5k, R/D 4.88, 3/3 green; K3 26.4%)
    """

    def __init__(self, tag: str, step: int, lot_size: int, sym_prefix: str,
                 ema_len: int = 9, opt_sl_pct: float = 0.25, max_ema_dist_pct: float = 0.15):
        self.tag = tag
        self.step = step
        self.lot_size = lot_size
        self.sym_prefix = sym_prefix
        self.ema_len = ema_len
        self.k_ema = 2.0 / (ema_len + 1.0)
        self.opt_sl_pct = opt_sl_pct
        self.max_ema_dist_pct = max_ema_dist_pct
        self.cur_day: Optional[dt.date] = None
        self.bars_today = 0
        self.ema: Optional[float] = None
        self.tp_sum = 0.0
        self.prev_diff: Optional[float] = None
        self.traded_today = False
        self.pos: Optional[dict] = None

    def step_3m(self, ts: dt.datetime, o: float, h: float, l: float, c: float,
                prev_rng_pct: Optional[float], rv14: Optional[float],
                live: bool, token: str, contracts: list[dict]) -> None:
        d_cur = ts.date()
        if self.cur_day != d_cur:
            if self.pos is not None and live:
                self._close(ts, c, "eod_roll", token)
            self.cur_day = d_cur
            self.bars_today = 0
            self.ema = None
            self.tp_sum = 0.0
            self.prev_diff = None
            self.traded_today = False
            self.pos = None

        self.tp_sum += (h + l + c) / 3.0
        twap = self.tp_sum / (self.bars_today + 1)
        self.ema = c if self.ema is None else (c * self.k_ema + self.ema * (1.0 - self.k_ema))
        diff = self.ema - twap
        idx = self.bars_today
        self.bars_today += 1
        prev_diff = self.prev_diff
        self.prev_diff = diff

        if self.pos is not None:
            p = self.pos
            is_l = p["dir"] == "long"
            if live and p.get("entry_ask", 0.0) > 0:
                ltp, bid, _ = fetch_quote(token, p["key"])
                px = bid if bid > 0 else ltp
                if px > 0 and px <= p["entry_ask"] * (1.0 - self.opt_sl_pct):
                    self._close(ts, c, f"opt_sl_{int(self.opt_sl_pct*100)}pct", token, q=(ltp, bid, 0.0))
                    return
            breach = (c < self.ema) if is_l else (c > self.ema)
            p["breach_streak"] = (p.get("breach_streak", 0) + 1) if breach else 0
            hit_eod = ts.time() >= dt.time(15, 15)
            if p["breach_streak"] >= 2 or hit_eod:
                if live:
                    self._close(ts, c, "eod" if hit_eod else "ema9_2bar", token)
                else:
                    self.pos = None
            return

        if not live or self.traded_today or idx < self.ema_len or prev_diff is None:
            return
        if not (dt.time(9, 25) <= ts.time() <= dt.time(14, 45)):
            return
        if prev_rng_pct is None:
            return
        thr = rv14 if (rv14 is not None and rv14 > 0) else 1.00
        if prev_rng_pct >= thr:
            return

        opt = "CE" if (prev_diff <= 0 and diff > 0) else ("PE" if (prev_diff >= 0 and diff < 0) else None)
        if not opt:
            return
        ema_dist_pct = abs(c - self.ema) / c * 100.0 if c > 0 else 999.0
        if self.max_ema_dist_pct is not None and ema_dist_pct >= self.max_ema_dist_pct:
            print(f"[{self.tag}] skip extended entry {ts.isoformat()}: |c-EMA9|={ema_dist_pct:.3f}% >= {self.max_ema_dist_pct:.2f}%")
            return
        con = resolve_contract(contracts, d_cur, c, opt, step=self.step, strike_offset=-1, roll_0dte=True)
        if not con:
            return
        ltp, bid, ask = fetch_quote(token, con["instrument_key"])
        sym = f"{self.sym_prefix} {con['expiry']} {int(con['strike_price'])} {opt}"
        self.pos = {"key": con["instrument_key"], "symbol": sym, "opt": opt,
                    "dir": "long" if opt == "CE" else "short",
                    "ent": c, "entry_ts": ts, "entry_ltp": ltp, "entry_ask": ask}
        self.traded_today = True
        sl_p = int(self.opt_sl_pct * 100)
        log_trade({"strategy": self.tag, "side": opt, "symbol": sym,
                   "instrument_key": con["instrument_key"], "action": "ENTRY", "timestamp": ts.isoformat(),
                   "spot": c, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": ask, "reason": "ema9_twap_narrow",
                   "lots": f"1 ({self.lot_size} qty)",
                   "spot_sl": f"2 consec 3m closes breach EMA9 ({self.ema:.1f}) | -{sl_p}% opt SL (~{ask*(1.0-self.opt_sl_pct):.1f})",
                   "spot_tp1": "Trail EMA9 (2 consec 3m closes) | EOD 15:15",
                   "g3_pass": True,
                   "wick_note": f"📈 3m EMA9×TWAP NARROW ({prev_rng_pct:.2f}% < RV14 {thr:.2f}%) | TWAP {twap:.1f} | max 1/d | 0% BTST"})

    def _close(self, ts: dt.datetime, spot: float, reason: str, token: str,
               q: Optional[tuple[float, float, float]] = None) -> None:
        p = self.pos
        if not p:
            return
        ltp, bid, ask = q if q is not None else fetch_quote(token, p["key"])
        ex_px = bid if bid > 0 else ltp
        pnl_r = (ex_px - p["entry_ask"]) * self.lot_size if (ex_px > 0 and p["entry_ask"] > 0) else 0.0
        pnl_l = (ltp - p["entry_ltp"]) * self.lot_size if (ltp > 0 and p["entry_ltp"] > 0) else 0.0
        log_trade({"strategy": self.tag, "side": p["opt"], "symbol": p["symbol"],
                   "instrument_key": p["key"], "action": "EXIT", "timestamp": ts.isoformat(),
                   "spot": spot, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": ex_px, "reason": reason,
                   "g3_pass": True,
                   "pnl_ltp": round(pnl_l, 2), "pnl_realistic": round(pnl_r, 2)})
        self.pos = None


class NarCprPdhEngine:
    """Narrow CPR (<0.15% width) + PDH/PDL close breakout + Gap-Aligned (<=12:30 IST, max 1/d).

    Real 1m ITM-1 options (+15%/-10% opt TP/SL, 45m/EOD 15:15, 0% BTST):
      - SENSEX (24-26): 5L+0.5%/side PF 1.55 (+₹36.1k, WR 56.1%); Gap-Aligned PF 1.62; 2026 WR 72.4% PF 2.83!
      - NIFTY  (22-26): 5L+0.5%/side PF 1.10 (+₹22.8k, WR 49.0%); 2025 PF 1.41, 2026 WR 69.2% PF 2.58!
      - Latest real-opt 2mo (Jun-Jul 2026): NIFTY 3W/1L (75% WR, +₹2.5k), SENSEX 1W/0L (100% WR, +₹1.9k).
    """

    def __init__(self, tag: str, step: int, lot_size: int, sym_prefix: str,
                 max_cpr_pct: float = 0.15, opt_tp_pct: float = 0.15, opt_sl_pct: float = 0.10,
                 max_hold_min: int = 45, max_entry_time: dt.time = dt.time(12, 30)):
        self.tag = tag
        self.step = step
        self.lot_size = lot_size
        self.sym_prefix = sym_prefix
        self.max_cpr_pct = max_cpr_pct
        self.opt_tp_pct = opt_tp_pct
        self.opt_sl_pct = opt_sl_pct
        self.max_hold_min = max_hold_min
        self.max_entry_time = max_entry_time
        self.cur_day: Optional[dt.date] = None
        self.pdh: Optional[float] = None
        self.pdl: Optional[float] = None
        self.prev_close: Optional[float] = None
        self.cpr_pct: Optional[float] = None
        self.day_o: Optional[float] = None
        self.day_h: Optional[float] = None
        self.day_l: Optional[float] = None
        self.last_c: Optional[float] = None
        self.traded_today = False
        self.pos: Optional[dict] = None

    def _roll_day(self) -> None:
        if self.day_h is not None and self.day_l is not None and self.last_c is not None:
            p = (self.day_h + self.day_l + self.last_c) / 3.0
            bc = (self.day_h + self.day_l) / 2.0
            tc = 2.0 * p - bc
            self.pdh = self.day_h
            self.pdl = self.day_l
            self.prev_close = self.last_c
            self.cpr_pct = abs(tc - bc) / p * 100.0 if p > 0 else 99.0
        self.cur_day = None
        self.day_o = self.day_h = self.day_l = self.last_c = None
        self.traded_today = False
        self.pos = None

    def new_day(self) -> None:
        self._roll_day()

    def step_5m(self, ts: dt.datetime, o: float, h: float, l: float, c: float,
                live: bool, token: str, contracts: list[dict]) -> None:
        d_cur = ts.date()
        if self.cur_day != d_cur:
            if self.pos is not None and live:
                self._close(ts, c, "eod_roll", token)
            self._roll_day()
            self.cur_day = d_cur
            self.day_o, self.day_h, self.day_l, self.last_c = o, h, l, c
        else:
            self.day_h = h if self.day_h is None else max(self.day_h, h)
            self.day_l = l if self.day_l is None else min(self.day_l, l)
            self.last_c = c

        if self.pos is not None:
            p = self.pos
            elapsed_min = (ts - p["entry_ts"]).total_seconds() / 60.0
            if live and p.get("entry_ask", 0.0) > 0:
                ltp, bid, _ = fetch_quote(token, p["key"])
                px = bid if bid > 0 else ltp
                if px > 0 and px <= p["entry_ask"] * (1.0 - self.opt_sl_pct):
                    self._close(ts, c, f"opt_sl_{int(self.opt_sl_pct*100)}pct", token, q=(ltp, bid, 0.0))
                    return
                if px > 0 and px >= p["entry_ask"] * (1.0 + self.opt_tp_pct):
                    self._close(ts, c, f"opt_tp_{int(self.opt_tp_pct*100)}pct", token, q=(ltp, bid, 0.0))
                    return
            if elapsed_min >= self.max_hold_min or ts.time() >= dt.time(15, 15):
                if live:
                    reason = "eod" if ts.time() >= dt.time(15, 15) else f"time_{self.max_hold_min}m"
                    self._close(ts, c, reason, token)
                else:
                    self.pos = None
            return

        if not live or self.traded_today or ts.time() > self.max_entry_time:
            return
        if self.cpr_pct is None or self.cpr_pct >= self.max_cpr_pct:
            return
        if self.pdh is None or self.pdl is None or self.prev_close is None or self.prev_close <= 0 or self.day_o is None:
            return

        opt = "CE" if (c > self.pdh and c > o) else ("PE" if (c < self.pdl and c < o) else None)
        if not opt:
            return
        gap_pct = (self.day_o - self.prev_close) / self.prev_close * 100.0
        sgn = 1.0 if opt == "CE" else -1.0
        if gap_pct * sgn < 0.0:
            self.traded_today = True  # first PDH/PDL break was counter-gap; skip day
            return
        con = resolve_contract(contracts, d_cur, c, opt, step=self.step, strike_offset=-1, roll_0dte=True)
        if not con:
            return
        ltp, bid, ask = fetch_quote(token, con["instrument_key"])
        sym = f"{self.sym_prefix} {con['expiry']} {int(con['strike_price'])} {opt}"
        self.pos = {"key": con["instrument_key"], "symbol": sym, "opt": opt,
                    "dir": "long" if opt == "CE" else "short",
                    "ent": c, "entry_ts": ts, "entry_ltp": ltp, "entry_ask": ask}
        self.traded_today = True
        tp_p, sl_p = int(self.opt_tp_pct * 100), int(self.opt_sl_pct * 100)
        lvl = self.pdh if opt == "CE" else self.pdl
        log_trade({"strategy": self.tag, "side": opt, "symbol": sym,
                   "instrument_key": con["instrument_key"], "action": "ENTRY", "timestamp": ts.isoformat(),
                   "spot": c, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": ask, "reason": "narcpr_pdh_bo",
                   "lots": f"1 ({self.lot_size} qty)",
                   "spot_sl": f"-{sl_p}% opt SL (~{ask*(1.0-self.opt_sl_pct):.1f})",
                   "spot_tp1": f"+{tp_p}% opt TP (~{ask*(1.0+self.opt_tp_pct):.1f}) | {self.max_hold_min}m / EOD 15:15",
                   "g3_pass": True,
                   "wick_note": f"📐 NARROW CPR ({self.cpr_pct:.3f}% < {self.max_cpr_pct:.2f}%) + {'PDH' if opt=='CE' else 'PDL'} BO ({lvl:.1f}) | Gap {gap_pct:+.2f}% ALIGNED | 0% BTST"})

    def _close(self, ts: dt.datetime, spot: float, reason: str, token: str,
               q: Optional[tuple[float, float, float]] = None) -> None:
        p = self.pos
        if not p:
            return
        ltp, bid, ask = q if q is not None else fetch_quote(token, p["key"])
        ex_px = bid if bid > 0 else ltp
        pnl_r = (ex_px - p["entry_ask"]) * self.lot_size if (ex_px > 0 and p["entry_ask"] > 0) else 0.0
        pnl_l = (ltp - p["entry_ltp"]) * self.lot_size if (ltp > 0 and p["entry_ltp"] > 0) else 0.0
        log_trade({"strategy": self.tag, "side": p["opt"], "symbol": p["symbol"],
                   "instrument_key": p["key"], "action": "EXIT", "timestamp": ts.isoformat(),
                   "spot": spot, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": ex_px, "reason": reason,
                   "g3_pass": True,
                   "pnl_ltp": round(pnl_l, 2), "pnl_realistic": round(pnl_r, 2)})
        self.pos = None


def _fmt_regime_and_notify(today: dt.date, od_nf: OpenDriveG3Engine, ifvg_nf: IfvgG3Engine,
                           nf_contracts: list[dict], od_sx: OpenDriveG3Engine, ifvg_sx: IfvgG3Engine,
                           od_bn: OpenDriveG3Engine, gf_bn: GapUpDipCeEngine,
                           sp500_ret: Optional[float]) -> str:
    """Send a one-shot 09:20 IST morning regime summary showing exact Upstox thresholds & ARMED/BLOCKED."""
    def _od_line(lbl: str, od: OpenDriveG3Engine) -> tuple[str, str]:
        pr = od.prev_rng_pct
        base = od.hist_rng_pct[:-1]
        if len(base) >= 5:
            rv = sum(base) / len(base)
            thr = rv * od.rv14_mult
            thr_s = f"{thr:.2f}% (1.10×RV14 {rv:.2f}%)"
        else:
            thr = od.prev_rng_max_pct
            thr_s = f"{thr:.2f}% (fallback)"
        gap = ((od.day_o - od.prev_close) / od.prev_close * 100.0) if (od.day_o and od.prev_close) else None
        g_s = f"{gap:+.2f}%" if gap is not None else "n/a"
        pr_s = f"{pr:.2f}%" if pr is not None else "n/a"
        od_ok = (pr is not None and pr < thr)
        head = f"{lbl}: prevR {pr_s} | Gap {g_s} | OD_thr {thr_s}"
        return head, ("✅" if od_ok else f"❌(prevR>={thr:.2f}%)")

    def _ifvg_st(ifvg: IfvgG3Engine) -> str:
        pr = ifvg.prev_rng_pct
        gap = ((ifvg.day_o - ifvg.prev_close) / ifvg.prev_close * 100.0) if (ifvg.day_o and ifvg.prev_close) else None
        if pr is None or pr >= ifvg.prev_rng_max_pct:
            return f"❌(prevR {pr:.2f}%>=1.15%)" if pr is not None else "❌(no prevR)"
        if gap is None or abs(gap) >= 0.40:
            return f"❌(|gap| {abs(gap):.2f}%>=0.40%)" if gap is not None else "❌(no gap)"
        return "✅"

    def _premkt_bias(od: OpenDriveG3Engine) -> str:
        tags: list[str] = []
        pr = od.prev_rng_pct
        base = od.hist_rng_pct[:-1]
        rv = (sum(base) / len(base)) if len(base) >= 5 else None
        ratio = (pr / rv) if (pr is not None and rv is not None and rv > 0) else None
        gap = ((od.day_o - od.prev_close) / od.prev_close * 100.0) if (od.day_o and od.prev_close) else None
        if gap is not None:
            if gap < -0.50:
                tags.append("BIG GAP DN: Rebound bias (57-59% CE, PE fakeout 55-56%, low chop 20%)")
            elif 0.10 <= gap < 0.50:
                tags.append("SM GAP UP: PE-drift/chop (57% PE, chop 35-36%)")
            elif gap >= 0.50:
                tags.append("BIG GAP UP: High OR fakeout (53%)")
        if ratio is not None:
            if ratio >= 1.40:
                tags.append(f"BLOWOUT {ratio:.2f}xRV14: Hangover chop (OR fk 51-54%)")
            elif ratio < 0.60:
                tags.append(f"ULTRA-TIGHT {ratio:.2f}xRV14: Quiet/PE lean (59% PE)")
            elif ratio < 1.00:
                tags.append(f"NARROW {ratio:.2f}xRV14: Cleanest OR breaks (fk 44-46%)")
        return (" | ".join(tags)) if tags else "NEUTRAL (flat/normal)"

    is_nf_0dte = any(str(ct.get("expiry")) == today.isoformat() for ct in nf_contracts)
    nf_h, nf_od = _od_line("NIFTY", od_nf)
    sx_h, sx_od = _od_line("SENSEX", od_sx)
    bn_h, bn_od = _od_line("BNF", od_bn)

    bn_pr = gf_bn.prev_rng_pct
    bn_base = getattr(gf_bn, "hist_rng_pct", [])[:-1]
    bn_thr = (sum(bn_base) / len(bn_base)) if len(bn_base) >= 5 else 1.15
    bn_gf = "✅" if (bn_pr is not None and bn_pr >= bn_thr) else f"❌(prevR<{bn_thr:.2f}%)"

    sp_line = f"\n🇺🇸 S&P 500 prev night: {sp500_ret:+.2f}%" if sp500_ret is not None else ""
    msg = (
        f"{nf_h}\n  OD_G3:{nf_od} | IFVG:{_ifvg_st(ifvg_nf)} | 0DTE:{'YES' if is_nf_0dte else 'NO'}\n"
        f"  PRE-MKT BIAS (5yr): {_premkt_bias(od_nf)}\n"
        f"{sx_h}\n  OD_G3:{sx_od} | IFVG:{_ifvg_st(ifvg_sx)}\n"
        f"{bn_h}\n  GAPFADE:{bn_gf} (thr {bn_thr:.2f}%) | OD_G3:{bn_od}"
        f"{sp_line}"
    )
    title = f"[MORNING REGIME] {today.isoformat()} — Exact Upstox Gates"
    print(f"\n{title}\n{msg}", flush=True)
    notify(title, msg)
    return msg


def compute_vix_q25(token: str) -> tuple[Optional[float], Optional[float]]:
    """Return (latest_vix_close, causal_rolling_20d_q25) from completed 5m India VIX bars."""
    try:
        vbars = fetch_5m_candles(token, "NSE_INDEX|India VIX", days_back=30)
        if len(vbars) < 200:
            return (vbars[-1][4], None) if vbars else (None, None)
        vals = sorted(float(b[4]) for b in vbars[-1201:-1])
        q25 = vals[int(0.25 * (len(vals) - 1))]
        return float(vbars[-1][4]), q25
    except Exception:
        return None, None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--test-warmup", action="store_true", help="Verify Upstox 5m warmup + contract + quote lookup and exit")
    ap.add_argument("--test-notify", action="store_true", help="Send a test mobile/email notification and exit")
    args = ap.parse_args()

    token = load_token()
    if args.test_notify:
        notify("[TEST] Paper Trader Alert", "Notifications from paper_trade.py are working!")
        print("Sent test notification (check ntfy / Telegram / email).")
        return
    now_ist = dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30)))
    if not args.test_warmup and (now_ist.weekday() >= 5 or not (dt.time(9, 0) <= now_ist.time() <= dt.time(15, 20))):
        print(f"[SKIP] Outside NSE/BSE hours ({now_ist.strftime('%a %Y-%m-%d %H:%M IST')}). Exiting.")
        return
    candles = fetch_5m_candles(token, NIFTY_KEY, days_back=25)
    contracts = fetch_contracts(token, NIFTY_KEY)
    sx_candles = fetch_5m_candles(token, SENSEX_KEY, days_back=25)
    sx_contracts = fetch_contracts(token, SENSEX_KEY)
    fn_candles = fetch_5m_candles(token, FINNIFTY_KEY, days_back=25)
    fn_contracts = fetch_contracts(token, FINNIFTY_KEY)
    bnf_candles = fetch_5m_candles(token, BANKNIFTY_KEY, days_back=25)
    bnf_contracts = fetch_contracts(token, BANKNIFTY_KEY)
    sx_fut_key = None
    sx_fut_candles = []
    try:
        import orderflow_absorption
        sxf = orderflow_absorption.find_front_future("https://assets.upstox.com/market-quote/instruments/exchange/BSE.json.gz", "SENSEX")
        if sxf:
            sx_fut_key = sxf["instrument_key"]
            sx_fut_candles = fetch_5m_candles(token, sx_fut_key, days_back=25, include_vol=True)
    except Exception as e:
        print(f"[WARN] SENSEX FUT fetch skipped: {e}")
    print(f"Loaded 5m candles: NIFTY={len(candles)}, SENSEX={len(sx_candles)}, SENSEX_FUT={len(sx_fut_candles)}, FINNIFTY={len(fn_candles)}, BANKNIFTY={len(bnf_candles)}")

    eng = Ifvg50ptEngine()
    sx_eng = Index1015Bb15Engine("sensex_1015_otm3_bb15", step=100, sl_pts=100.0, bb_min=100.0, bb_max=250.0, alloc_pct=0.20, starting_cash=100000.0)
    fn_eng = Index1015Bb15Engine("finnifty_1015_otm3_bb15", step=50, sl_pts=40.0, bb_min=40.0, bb_max=100.0, alloc_pct=0.20, starting_cash=300000.0)
    ml_nifty_engines = [
        MarketLabEngine("nifty_1h_cpr_trail", "cpr_breakout", tf_min=60, exit_mode="step_lock", step=50, lot_size=65),
        MarketLabEngine("nifty_15m_open_drive", "open_drive", tf_min=15, exit_mode="step_lock", step=50, lot_size=65),
        MarketLabEngine("nifty_15m_nr7_orb", "nr7_orb", tf_min=15, exit_mode="step_lock", step=50, lot_size=65),
        MarketLabEngine("nifty_5m_nr7_orb", "nr7_orb", tf_min=5, exit_mode="be06_rr2", step=50, lot_size=65),
        MarketLabEngine("nifty_5m_pivot_r1", "pivot_r1", tf_min=5, exit_mode="rr2", step=50, lot_size=65),
        MarketLabEngine("nifty_15m_or_low_sweep", "or_low_sweep", tf_min=15, exit_mode="be05_rr15", step=50, lot_size=65),
        MarketLabEngine("nifty_5m_pdh_break", "pdh_break", tf_min=5, exit_mode="rr2", step=50, lot_size=65),
        MarketLabEngine("nifty_15m_bb_squeeze", "bb_squeeze", tf_min=15, exit_mode="be06_rr2", step=50, lot_size=65),
        MarketLabEngine("nifty_5m_marubozu_hod", "marubozu_hod", tf_min=5, exit_mode="rr2", step=50, lot_size=65),
    ]
    ml_sensex_engines = [
        MarketLabEngine("sensex_1h_bos_trail", "bos", tf_min=60, exit_mode="trail", step=100, lot_size=20),
        MarketLabEngine("sensex_15m_order_block", "order_block", tf_min=15, exit_mode="step_lock_td", step=100, lot_size=20),
        MarketLabEngine("sensex_15m_orb_2bar", "orb_2bar", tf_min=15, exit_mode="step_lock_td", step=100, lot_size=20),
        MarketLabEngine("sensex_5m_nr7_orb", "nr7_orb", tf_min=5, exit_mode="be05_rr15", step=100, lot_size=20),
        MarketLabEngine("sensex_15m_nr7_orb", "nr7_orb", tf_min=15, exit_mode="be06_rr2", step=100, lot_size=20),
        MarketLabEngine("sensex_5m_pivot_r1", "pivot_r1", tf_min=5, exit_mode="rr2", step=100, lot_size=20),
        MarketLabEngine("sensex_15m_or_low_sweep", "or_low_sweep", tf_min=15, exit_mode="rr2", step=100, lot_size=20),
        MarketLabEngine("sensex_5m_pdh_break", "pdh_break", tf_min=5, exit_mode="be06_rr15", step=100, lot_size=20),
        MarketLabEngine("sensex_15m_bb_squeeze", "bb_squeeze", tf_min=15, exit_mode="rr2", step=100, lot_size=20),
        MarketLabEngine("sensex_15m_bb_squeeze_08r", "bb_squeeze", tf_min=15, exit_mode="rr08", step=100, lot_size=20),
        MarketLabEngine("sensex_5m_pdh_break_08r", "pdh_break", tf_min=5, exit_mode="rr08", step=100, lot_size=20),
        MarketLabEngine("sensex_15m_marubozu_hod", "marubozu_hod", tf_min=15, exit_mode="rr08", step=100, lot_size=20),
    ]
    ml_bnf_engines = [
        MarketLabEngine("banknifty_30m_open_drive", "open_drive", tf_min=30, exit_mode="rr15", step=100, lot_size=30),
        MarketLabEngine("banknifty_30m_nr7_orb", "nr7_orb", tf_min=30, exit_mode="rr3", step=100, lot_size=30),
        MarketLabEngine("banknifty_30m_double_bottom", "double_bottom", tf_min=30, exit_mode="trail", step=100, lot_size=30),
    ]
    sx_fut_eng = SensexFutEmaVwapEngine("sensex_fut_5m_ema_vwap", step=100, lot_size=20)
    iv_nifty_eng = IvLowBreakPeEngine("nifty_5m_iv_low_break_pe", step=50, lot_size=65, sym_prefix="NIFTY")
    iv_sensex_eng = IvLowBreakPeEngine("sensex_5m_iv_low_break_pe", step=100, lot_size=20, sym_prefix="SENSEX")
    na_nifty_eng = NoiseAreaStepEngine("nifty_5m_noise_area", step=50, lot_size=65, sym_prefix="NIFTY", r_pct=0.0020, be_only_eod=False)
    na_sensex_eng = NoiseAreaStepEngine("sensex_5m_noise_area", step=100, lot_size=20, sym_prefix="SENSEX", r_pct=0.0025, be_only_eod=True)
    na_nifty_g3 = NoiseAreaStepEngine("nifty_5m_noise_area_g3", step=50, lot_size=65, sym_prefix="NIFTY", r_pct=0.0020, be_only_eod=False, use_g3=True, gb_15_50_alert=True)
    na_sensex_g3 = NoiseAreaStepEngine("sensex_5m_noise_area_g3", step=100, lot_size=20, sym_prefix="SENSEX", r_pct=0.0025, be_only_eod=True, use_g3=True)
    ar_nifty = AnalystReclaimWatchEngine("nifty_analyst_reclaim_watch", step=50, lot_size=65, sym_prefix="NIFTY")
    ar_sensex = AnalystReclaimWatchEngine("sensex_analyst_reclaim_watch", step=100, lot_size=20, sym_prefix="SENSEX")
    ar_bnf = AnalystReclaimWatchEngine("banknifty_analyst_reclaim_watch", step=100, lot_size=30, sym_prefix="BANKNIFTY")
    or10_nifty = Or10G3Engine("nifty_5m_or10_g3", step=50, lot_size=65, sym_prefix="NIFTY", r_pct=0.0025, be_only_eod=False, use_bar_sl=True, opt_step2_alert=True, max_trades_per_day=2, rv14_mult=1.10)
    or10_sensex = Or10G3Engine("sensex_5m_or10_g3", step=100, lot_size=20, sym_prefix="SENSEX", r_pct=0.0025, be_only_eod=True, use_bar_sl=True, max_trades_per_day=2, rv14_mult=1.10)
    na_bnf_g3 = NoiseAreaStepEngine("banknifty_5m_noise_area_g3", step=100, lot_size=30, sym_prefix="BANKNIFTY", r_pct=0.0020, be_only_eod=False, use_g3=True)
    or10_bnf = Or10G3Engine("banknifty_5m_or10_g3", step=100, lot_size=30, sym_prefix="BANKNIFTY", r_pct=0.0025, be_only_eod=False)
    r500_bnf = Round500BounceEngine("banknifty_5m_round500_bounce", step=100, lot_size=30, sym_prefix="BANKNIFTY", rstep=500)
    gapdip_bnf = GapUpDipCeEngine("banknifty_5m_gapfade_snap", step=100, lot_size=30, sym_prefix="BANKNIFTY")
    od_nifty = OpenDriveG3Engine("nifty_5m_open_drive_g3", step=50, lot_size=65, sym_prefix="NIFTY")
    od_sensex = OpenDriveG3Engine("sensex_5m_open_drive_g3", step=100, lot_size=20, sym_prefix="SENSEX")
    od_bnf = OpenDriveG3Engine("banknifty_5m_open_drive_g3", step=100, lot_size=30, sym_prefix="BANKNIFTY")
    ifvg_nifty = IfvgG3Engine("nifty_5m_ifvg_g3", step=50, lot_size=65, sym_prefix="NIFTY")
    ifvg_nifty_0dte = IfvgG3ZeroDteStep3Engine("nifty_0dte_ifvg_g3_step3", step=50, lot_size=65, sym_prefix="NIFTY")
    ifvg_sensex = IfvgG3Engine("sensex_5m_ifvg_g3", step=100, lot_size=20, sym_prefix="SENSEX")
    pm_nifty = AfternoonDriveG3Engine("nifty_5m_pm_drive_g3", step=50, lot_size=65, sym_prefix="NIFTY")
    pm_sensex = AfternoonDriveG3Engine("sensex_5m_pm_drive_g3", step=100, lot_size=20, sym_prefix="SENSEX")
    pb_nifty = PrevCBounceWideEngine("nifty_5m_prevc_bounce_wide", step=50, lot_size=65, sym_prefix="NIFTY")
    pb_sensex = PrevCBounceWideEngine("sensex_5m_prevc_bounce_wide", step=100, lot_size=20, sym_prefix="SENSEX")
    bb_nifty = BbFollowNarrowEngine("nifty_5m_bb30_follow_narrow", step=50, lot_size=65, sym_prefix="NIFTY")
    imp_nifty = Imp3FollowEngine("nifty_5m_imp3_follow", step=50, lot_size=65, sym_prefix="NIFTY")
    imp_sensex = Imp3FollowEngine("sensex_5m_imp3_follow", step=100, lot_size=20, sym_prefix="SENSEX")
    cpr_nifty = NarCprPdhEngine("nifty_5m_narcpr_pdh", step=50, lot_size=65, sym_prefix="NIFTY")
    cpr_sensex = NarCprPdhEngine("sensex_5m_narcpr_pdh", step=100, lot_size=20, sym_prefix="SENSEX")
    ema9_twap_nf = Ema9TwapNarrowEngine("nifty_3m_ema9_twap_narrow", step=50, lot_size=65, sym_prefix="NIFTY")
    ema9_twap_sx = Ema9TwapNarrowEngine("sensex_3m_ema9_twap_narrow", step=100, lot_size=20, sym_prefix="SENSEX")
    seen_nf_3m: set[dt.datetime] = set()
    seen_sx_3m: set[dt.datetime] = set()
    _SP500_PREV_RET = _fetch_sp500_prev_ret()
    if _SP500_PREV_RET is not None:
        print(f"Pre-market S&P 500 (^GSPC) prev close return: {_SP500_PREV_RET:+.2f}%")
    today = dt.date.today()

    def _warmup(engine, c_list, c_cons):
        last_d = None
        for ts, o, h, l, c in c_list:
            if ts.date() != last_d:
                last_d = ts.date()
                engine.new_day()
            if ts.date() < today:
                engine.step_5m(ts, o, h, l, c, live=False, token=token, contracts=c_cons)

    _warmup(eng, candles, contracts)
    _warmup(sx_eng, sx_candles, sx_contracts)
    _warmup(fn_eng, fn_candles, fn_contracts)
    _warmup(na_nifty_eng, candles, contracts)
    _warmup(na_sensex_eng, sx_candles, sx_contracts)
    _warmup(na_nifty_g3, candles, contracts)
    _warmup(na_sensex_g3, sx_candles, sx_contracts)
    _warmup(gapdip_bnf, bnf_candles, bnf_contracts)
    _warmup(od_nifty, candles, contracts)
    _warmup(od_sensex, sx_candles, sx_contracts)
    _warmup(od_bnf, bnf_candles, bnf_contracts)
    _warmup(ifvg_nifty, candles, contracts)
    _warmup(ifvg_nifty_0dte, candles, contracts)
    _warmup(ifvg_sensex, sx_candles, sx_contracts)
    _warmup(pm_nifty, candles, contracts)
    _warmup(pm_sensex, sx_candles, sx_contracts)
    _warmup(pb_nifty, candles, contracts)
    _warmup(pb_sensex, sx_candles, sx_contracts)
    _warmup(bb_nifty, candles, contracts)
    _warmup(imp_nifty, candles, contracts)
    _warmup(imp_sensex, sx_candles, sx_contracts)
    _warmup(cpr_nifty, candles, contracts)
    _warmup(cpr_sensex, sx_candles, sx_contracts)
    for me in ml_nifty_engines:
        _warmup(me, candles, contracts)
    for me in ml_sensex_engines:
        _warmup(me, sx_candles, sx_contracts)
    for me in ml_bnf_engines:
        _warmup(me, bnf_candles, bnf_contracts)
    if sx_fut_candles:
        last_d = None
        for ts, o, h, l, c, v in sx_fut_candles:
            if ts.date() != last_d:
                last_d = ts.date()
                sx_fut_eng.new_day()
            if ts.date() < today:
                sx_fut_eng.step_5m(ts, o, h, l, c, v, live=False, token=token, contracts=sx_contracts)

    print(f"Warmup complete: NIFTY {len(eng.known_sr)} S/R, {len(eng.zones)} zones | SENSEX EMA20={sx_eng.ema20:.1f} | FINNIFTY EMA20={fn_eng.ema20:.1f} | +8 MarketLab engines")
    if args.test_warmup:
        for nm, c_list, c_cons, step, off in [
            ("NIFTY", candles, contracts, 50, 0),
            ("SENSEX", sx_candles, sx_contracts, 100, 3),
            ("FINNIFTY", fn_candles, fn_contracts, 50, 3),
            ("BANKNIFTY", bnf_candles, bnf_contracts, 100, 0),
        ]:
            con = resolve_contract(c_cons, today, c_list[-1][4], "CE", step, off, True)
            if con:
                ltp, bid, ask = fetch_quote(token, con["instrument_key"])
                print(f"{nm} sample: {con['instrument_key']} exp={con['expiry']} strike={con['strike_price']} lot={con.get('lot_size')} | LTP={ltp} Bid={bid} Ask={ask}")
        return

    seen_ts = {ts for ts, *_ in candles if ts.date() == today}
    seen_sx = {ts for ts, *_ in sx_candles if ts.date() == today}
    seen_fn = {ts for ts, *_ in fn_candles if ts.date() == today}
    seen_bnf = {ts for ts, *_ in bnf_candles if ts.date() == today}
    _regime_sent = False
    seen_sxf = {ts for ts, *_ in sx_fut_candles if ts.date() == today}
    for ts, o, h, l, c in candles:
        if ts.date() == today:
            eng.step_5m(ts, o, h, l, c, live=False, token=token, contracts=contracts)
            for me in ml_nifty_engines:
                me.step_5m(ts, o, h, l, c, live=False, token=token, contracts=contracts)
            na_nifty_eng.step_5m(ts, o, h, l, c, live=False, token=token, contracts=contracts)
            na_nifty_g3.step_5m(ts, o, h, l, c, live=False, token=token, contracts=contracts)
            ar_nifty.step_5m(ts, o, h, l, c, live=False, token=token, contracts=contracts)
    for ts, o, h, l, c in sx_candles:
        if ts.date() == today:
            sx_eng.step_5m(ts, o, h, l, c, live=False, token=token, contracts=sx_contracts)
            for me in ml_sensex_engines:
                me.step_5m(ts, o, h, l, c, live=False, token=token, contracts=sx_contracts)
            na_sensex_eng.step_5m(ts, o, h, l, c, live=False, token=token, contracts=sx_contracts)
            na_sensex_g3.step_5m(ts, o, h, l, c, live=False, token=token, contracts=sx_contracts)
            ar_sensex.step_5m(ts, o, h, l, c, live=False, token=token, contracts=sx_contracts)
    for ts, o, h, l, c in fn_candles:
        if ts.date() == today:
            fn_eng.step_5m(ts, o, h, l, c, live=False, token=token, contracts=fn_contracts)
    for ar, c_list, c_cons in [(ar_nifty, candles, contracts), (ar_sensex, sx_candles, sx_contracts), (ar_bnf, bnf_candles, bnf_contracts)]:
        for ts, o, h, l, c in c_list:
            if ts.date() < today:
                ar.step_5m(ts, o, h, l, c, live=False, token=token, contracts=c_cons)
    for o10, c_list, c_cons in [(or10_nifty, candles, contracts), (or10_sensex, sx_candles, sx_contracts), (or10_bnf, bnf_candles, bnf_contracts)]:
        for ts, o, h, l, c in c_list:
            o10.step_5m(ts, o, h, l, c, live=False, token=token, contracts=c_cons)
    _warmup(na_bnf_g3, bnf_candles, bnf_contracts)
    for ts, o, h, l, c in bnf_candles:
        na_bnf_g3.step_5m(ts, o, h, l, c, live=False, token=token, contracts=bnf_contracts)
        r500_bnf.step_5m(ts, o, h, l, c, live=False, token=token, contracts=bnf_contracts)
    for ts, o, h, l, c in bnf_candles:
        if ts.date() == today:
            for me in ml_bnf_engines:
                me.step_5m(ts, o, h, l, c, live=False, token=token, contracts=bnf_contracts)
            ar_bnf.step_5m(ts, o, h, l, c, live=False, token=token, contracts=bnf_contracts)
    for ts, o, h, l, c, v in sx_fut_candles:
        if ts.date() == today:
            sx_fut_eng.step_5m(ts, o, h, l, c, v, live=False, token=token, contracts=sx_contracts)

    print("Live 3m polling paper-trading loop active (NIFTY + SENSEX + FINNIFTY + BANKNIFTY, 09:15-15:20 IST).")
    try:
        import orderflow_absorption
        orderflow_absorption.start_background_recorder(token, notify)
    except Exception as e:
        print(f"[WARN] Orderflow recorder skipped: {e}")
    last_hb = time_mod.monotonic()
    global _VRP_LINE
    _VRP_LINE = compute_vrp_line(token, today)
    vrp_msg = f"\n{_VRP_LINE}" if _VRP_LINE else ""
    notify(
        "[ALIVE] Live Paper Trader Started",
        f"✅ Time: {dt.datetime.now().strftime('%Y-%m-%d %H:%M IST')}\n"
        f"📊 NIFTY: {candles[-1][4]:.1f} | SENSEX: {sx_candles[-1][4]:.1f} | FIN: {fn_candles[-1][4]:.1f} | BNF: {bnf_candles[-1][4]:.1f}\n"
        f"🧠 Active: 13 engines (3 existing + 8 MarketLab + orb_2bar + ema_vwap) | 3m polling until 15:22 IST.{vrp_msg}",
    )
    while True:
        now = dt.datetime.now()
        if now.time() > dt.time(15, 16):
            print("Market closed for today. Exiting.")
            notify(
                "[CLOSED] Paper Trader Done for Today",
                f"🏁 Time: {now.strftime('%Y-%m-%d %H:%M IST')}\nAll engines finished cleanly.",
            )
            break
        s5 = (5 - (now.minute % 5)) * 60 - now.second + 6
        if s5 <= 0:
            s5 += 300
        time_mod.sleep(s5)
        try:
            global _VIX_15M_CHG
            _VIX_15M_CHG = compute_vix_15m_chg(token)
            vix_now, vix_q25 = compute_vix_q25(token)
            nf_list = fetch_5m_candles(token, NIFTY_KEY, days_back=2)
            for ts, o, h, l, c in nf_list:
                if ts.date() == today and ts not in seen_ts:
                    seen_ts.add(ts)
                    eng.step_5m(ts, o, h, l, c, live=True, token=token, contracts=contracts)
                    for me in ml_nifty_engines:
                        me.step_5m(ts, o, h, l, c, live=True, token=token, contracts=contracts)
                    iv_nifty_eng.step_5m(ts, o, h, l, c, live=True, token=token, contracts=contracts, vix_now=vix_now, vix_q25=vix_q25)
                    na_nifty_eng.step_5m(ts, o, h, l, c, live=True, token=token, contracts=contracts)
                    na_nifty_g3.step_5m(ts, o, h, l, c, live=True, token=token, contracts=contracts)
                    ar_nifty.step_5m(ts, o, h, l, c, live=True, token=token, contracts=contracts)
                    or10_nifty.step_5m(ts, o, h, l, c, live=True, token=token, contracts=contracts)
                    od_nifty.step_5m(ts, o, h, l, c, live=True, token=token, contracts=contracts)
                    ifvg_nifty.step_5m(ts, o, h, l, c, live=True, token=token, contracts=contracts)
                    ifvg_nifty_0dte.step_5m(ts, o, h, l, c, live=True, token=token, contracts=contracts)
                    pm_nifty.step_5m(ts, o, h, l, c, live=True, token=token, contracts=contracts)
                    pb_nifty.step_5m(ts, o, h, l, c, live=True, token=token, contracts=contracts)
                    bb_nifty.step_5m(ts, o, h, l, c, live=True, token=token, contracts=contracts)
                    imp_nifty.step_5m(ts, o, h, l, c, live=True, token=token, contracts=contracts)
                    cpr_nifty.step_5m(ts, o, h, l, c, live=True, token=token, contracts=contracts)
            try:
                _nf_base = od_nifty.hist_rng_pct[:-1]
                _nf_rv14 = (sum(_nf_base) / len(_nf_base)) if len(_nf_base) >= 5 else None
                for ts3, o3, h3, l3, c3 in fetch_3m_today(token, NIFTY_KEY):
                    if ts3.date() == today and ts3 not in seen_nf_3m:
                        seen_nf_3m.add(ts3)
                        ema9_twap_nf.step_3m(ts3, o3, h3, l3, c3, od_nifty.prev_rng_pct, _nf_rv14, True, token, contracts)
            except Exception as _e3:
                print(f"[ema9_twap_nf] 3m poll error: {_e3}")
            sx_list = fetch_5m_candles(token, SENSEX_KEY, days_back=2)
            for ts, o, h, l, c in sx_list:
                if ts.date() == today and ts not in seen_sx:
                    seen_sx.add(ts)
                    sx_eng.step_5m(ts, o, h, l, c, live=True, token=token, contracts=sx_contracts)
                    for me in ml_sensex_engines:
                        me.step_5m(ts, o, h, l, c, live=True, token=token, contracts=sx_contracts)
                    iv_sensex_eng.step_5m(ts, o, h, l, c, live=True, token=token, contracts=sx_contracts, vix_now=vix_now, vix_q25=vix_q25)
                    na_sensex_eng.step_5m(ts, o, h, l, c, live=True, token=token, contracts=sx_contracts)
                    na_sensex_g3.step_5m(ts, o, h, l, c, live=True, token=token, contracts=sx_contracts)
                    ar_sensex.step_5m(ts, o, h, l, c, live=True, token=token, contracts=sx_contracts)
                    or10_sensex.step_5m(ts, o, h, l, c, live=True, token=token, contracts=sx_contracts)
                    od_sensex.step_5m(ts, o, h, l, c, live=True, token=token, contracts=sx_contracts)
                    ifvg_sensex.step_5m(ts, o, h, l, c, live=True, token=token, contracts=sx_contracts)
                    pm_sensex.step_5m(ts, o, h, l, c, live=True, token=token, contracts=sx_contracts)
                    pb_sensex.step_5m(ts, o, h, l, c, live=True, token=token, contracts=sx_contracts)
                    imp_sensex.step_5m(ts, o, h, l, c, live=True, token=token, contracts=sx_contracts)
                    cpr_sensex.step_5m(ts, o, h, l, c, live=True, token=token, contracts=sx_contracts)
            try:
                _sx_base = od_sensex.hist_rng_pct[:-1]
                _sx_rv14 = (sum(_sx_base) / len(_sx_base)) if len(_sx_base) >= 5 else None
                for ts3, o3, h3, l3, c3 in fetch_3m_today(token, SENSEX_KEY):
                    if ts3.date() == today and ts3 not in seen_sx_3m:
                        seen_sx_3m.add(ts3)
                        ema9_twap_sx.step_3m(ts3, o3, h3, l3, c3, od_sensex.prev_rng_pct, _sx_rv14, True, token, sx_contracts)
            except Exception as _e3s:
                print(f"[ema9_twap_sx] 3m poll error: {_e3s}")
            fn_list = fetch_5m_candles(token, FINNIFTY_KEY, days_back=2)
            for ts, o, h, l, c in fn_list:
                if ts.date() == today and ts not in seen_fn:
                    seen_fn.add(ts)
                    fn_eng.step_5m(ts, o, h, l, c, live=True, token=token, contracts=fn_contracts)
            bnf_list = fetch_5m_candles(token, BANKNIFTY_KEY, days_back=2)
            for ts, o, h, l, c in bnf_list:
                if ts.date() == today and ts not in seen_bnf:
                    seen_bnf.add(ts)
                    for me in ml_bnf_engines:
                        me.step_5m(ts, o, h, l, c, live=True, token=token, contracts=bnf_contracts)
                    ar_bnf.step_5m(ts, o, h, l, c, live=True, token=token, contracts=bnf_contracts)
                    na_bnf_g3.step_5m(ts, o, h, l, c, live=True, token=token, contracts=bnf_contracts)
                    or10_bnf.step_5m(ts, o, h, l, c, live=True, token=token, contracts=bnf_contracts)
                    r500_bnf.step_5m(ts, o, h, l, c, live=True, token=token, contracts=bnf_contracts)
                    gapdip_bnf.step_5m(ts, o, h, l, c, live=True, token=token, contracts=bnf_contracts)
                    od_bnf.step_5m(ts, o, h, l, c, live=True, token=token, contracts=bnf_contracts)
            if (not _regime_sent
                    and od_nifty.cur_day == today and od_sensex.cur_day == today and od_bnf.cur_day == today
                    and od_nifty.day_o and od_sensex.day_o and od_bnf.day_o):
                _regime_sent = True
                try:
                    _fmt_regime_and_notify(today, od_nifty, ifvg_nifty, contracts,
                                           od_sensex, ifvg_sensex,
                                           od_bnf, gapdip_bnf, _SP500_PREV_RET)
                except Exception as _re:
                    print(f"[regime_summary] error: {_re}")
            if sx_fut_key:
                sx_spot_ref = sx_list[-1][4] if sx_list else None
                sxf_list = fetch_5m_candles(token, sx_fut_key, days_back=2, include_vol=True)
                for ts, o, h, l, c, v in sxf_list:
                    if ts.date() == today and ts not in seen_sxf:
                        seen_sxf.add(ts)
                        sx_fut_eng.step_5m(ts, o, h, l, c, v, live=True, token=token, contracts=sx_contracts, spot_ref=sx_spot_ref)
            for pfx, ikey in (("nifty", NIFTY_KEY), ("sensex", SENSEX_KEY)):
                if (pfx not in _OR45_LINES or pfx not in _OR45_DIR) and dt.datetime.now().time() >= dt.time(10, 0):
                    or_src = fetch_5m_candles(token, ikey, days_back=12)
                    if pfx not in _OR45_LINES:
                        b = compute_or45_badge(or_src, today)
                        if b:
                            _OR45_LINES[pfx] = b
                    if pfx not in _OR45_DIR:
                        od = compute_or45_dir(or_src, today)
                        if od:
                            _OR45_DIR[pfx] = od

            live_ts = dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30)))
            for ikey, eng_list in [(NIFTY_KEY, ml_nifty_engines + [iv_nifty_eng]), (SENSEX_KEY, ml_sensex_engines + [iv_sensex_eng]), (BANKNIFTY_KEY, ml_bnf_engines)]:
                if any(me.pos is not None for me in eng_list):
                    spot_px, _, _ = fetch_quote(token, ikey)
                    if spot_px > 0:
                        for me in eng_list:
                            me.check_live_spot(spot_px, live_ts, token)

            if (time_mod.monotonic() - last_hb) >= 5400:  # 90 minutes
                last_hb = time_mod.monotonic()
                all_open = [
                    f"{t}: {e.pos['symbol']}"
                    for t, e in [("NIFTY_IFVG", eng), ("SENSEX_1015", sx_eng), ("FIN_1015", fn_eng), ("SENSEX_EMA_VWAP", sx_fut_eng)]
                    + [(m.tag, m) for m in ml_nifty_engines + ml_sensex_engines + ml_bnf_engines]
                    if e.pos
                ]
                open_txt = "\n  • ".join(all_open) if all_open else "None"
                notify(
                    "[HEARTBEAT] Paper Trader Running",
                    f"💓 Time: {dt.datetime.now().strftime('%H:%M IST')}\n"
                    f"📊 NIFTY: {nf_list[-1][4]:.1f} | SENSEX: {sx_list[-1][4]:.1f} | FIN: {fn_list[-1][4]:.1f} | BNF: {bnf_list[-1][4]:.1f}\n"
                    f"📌 Open:\n  • {open_txt}" if all_open else
                    f"💓 Time: {dt.datetime.now().strftime('%H:%M IST')}\n"
                    f"📊 NIFTY: {nf_list[-1][4]:.1f} | SENSEX: {sx_list[-1][4]:.1f} | FIN: {fn_list[-1][4]:.1f} | BNF: {bnf_list[-1][4]:.1f}\n"
                    f"📌 Open: None",
                )
        except Exception as e:
            print(f"[WARN] Poll error: {e}")


if __name__ == "__main__":
    main()
