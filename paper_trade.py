#!/usr/bin/env python3
"""5-minute live read-only paper-trading watcher for NIFTY (Upstox Analytics Token).

Runs both frozen candidates side-by-side during NSE hours (09:15-15:20 IST):
  1. ifvg_v2_50pt_SL120 : 1-lot ATM option buyer (30m S/R + FVG/IFVG + 5m sweep/CHoCH, +50pt target)
  2. cs_W4_ORBcap05     : 1-lot credit spread (orb_5m_retest_v1, ORB < 0.5%, +/-200pt wings, 40% short SL)

Usage:
  python3 tools/paper_trade.py                  # live 5m loop (09:15-15:20 IST)
  python3 tools/paper_trade.py --test-warmup    # verify Upstox warmup + contract lookup + quote API
"""
import argparse, csv, datetime as dt, json, os, smtplib, sys, time as time_mod, urllib.parse, urllib.request
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Literal, Optional

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
NIFTY_KEY = "NSE_INDEX|Nifty 50"
SENSEX_KEY = "BSE_INDEX|SENSEX"
FINNIFTY_KEY = "NSE_INDEX|Nifty Fin Service"
LEDGER = os.path.join(ROOT, "paper_trades", "trades.csv")
LOT_SIZE = 65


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


def fetch_5m_candles(token: str, instrument_key: str = NIFTY_KEY, days_back: int = 25) -> list[tuple[dt.datetime, float, float, float, float]]:
    end = dt.date.today()
    start = end - dt.timedelta(days=days_back)
    url = f"https://api.upstox.com/v3/historical-candle/{urllib.parse.quote(instrument_key, safe='')}/minutes/5/{end}/{start}"
    hist = api_get(url, token).get("data", {}).get("candles", [])
    intra_url = f"https://api.upstox.com/v3/historical-candle/intraday/{urllib.parse.quote(instrument_key, safe='')}/minutes/5"
    intra = api_get(intra_url, token).get("data", {}).get("candles", [])
    seen = {}
    for row in hist + intra:
        ts = dt.datetime.fromisoformat(row[0])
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


def notify(title: str, body: str) -> None:
    """Send mobile/email alert via ntfy.sh, Telegram, and/or Gmail SMTP if configured in .env."""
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
            print(f"[WARN] ntfy alert failed: {e}")

    tg_tok = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if tg_tok and tg_chat:
        try:
            payload = urllib.parse.urlencode({"chat_id": tg_chat, "text": f"{title}\n{body}"}).encode("utf-8")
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
    sym = row.get("symbol", "")
    strat = row.get("strategy", "")
    pnl = row.get("pnl_realistic", "")
    lots = row.get("lots", "")
    spot_sl = row.get("spot_sl", "")
    spot_tp1 = row.get("spot_tp1", "")
    lines = [
        f"Time: {row.get('timestamp','')}",
        f"Spot: {row.get('spot')} | Opt LTP: {row.get('ltp')} | Bid/Ask: {row.get('bid')}/{row.get('ask')}",
    ]
    if lots:
        lines.append(f"Lots: {lots}")
    if spot_sl or spot_tp1:
        lines.append(f"Spot SL: {spot_sl} | Spot TP1: {spot_tp1}")
    lines.append(f"Reason: {row.get('reason')}" + (f" | PnL: Rs {pnl}" if pnl != "" else ""))
    notify(f"[{act}] {sym} ({strat})", "\n".join(lines))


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
                    sym = f"NIFTY{con['expiry']}{int(con['strike_price'])}{opt}"
                    self.pos = {"key": con["instrument_key"], "symbol": sym, "opt": opt, "dir": d_str,
                                "sl": sl, "tgt": tgt, "entry_ltp": ltp, "entry_ask": ask}
                    print(f"[PAPER ENTRY] {ts} ifvg_v2_50pt BUY {sym} @ Spot={c:.1f} | LTP={ltp} Ask={ask} (spread={ask-bid:.2f}) SL={sl:.1f} Tgt={tgt:.1f}")
                    log_trade({"strategy": "ifvg_v2_50pt_SL120", "side": opt, "symbol": sym,
                               "instrument_key": con["instrument_key"], "action": "ENTRY", "timestamp": ts.isoformat(),
                               "spot": c, "ltp": ltp, "bid": bid, "ask": ask, "fill_price": ask, "reason": "signal",
                               "lots": "1 (65 qty)", "spot_sl": f"{sl:.1f}", "spot_tp1": f"{tgt:.1f}"})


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
                ltp, bid, ask = fetch_quote(token, p["key"])
                half = p["half_lots"]
                qty = half * p["lot_size"]
                pnl_ltp = (ltp - p["entry_ltp"]) * qty
                pnl_real = (bid - p["entry_ask"]) * qty
                self.cash += pnl_real
                p["rem_lots"] -= half
                p["t1_hit"] = True
                p["sl"] = p["entry_spot"]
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
            raw_lots = int((self.cash * self.alloc_pct) // (px * lot_sz))
            lots = min(50, max(2, (raw_lots // 2) * 2))
            sym = f"{self.tag.split('_')[0].upper()}{con['expiry']}{int(con['strike_price'])}{opt}"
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
                       "spot_tp1": f"{(c + t1_pts) if direction == 'long' else (c - t1_pts):.1f} (+1.5x ATR15 runner)"})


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
    candles = fetch_5m_candles(token, NIFTY_KEY, days_back=25)
    contracts = fetch_contracts(token, NIFTY_KEY)
    sx_candles = fetch_5m_candles(token, SENSEX_KEY, days_back=25)
    sx_contracts = fetch_contracts(token, SENSEX_KEY)
    fn_candles = fetch_5m_candles(token, FINNIFTY_KEY, days_back=25)
    fn_contracts = fetch_contracts(token, FINNIFTY_KEY)
    print(f"Loaded 5m candles: NIFTY={len(candles)}, SENSEX={len(sx_candles)}, FINNIFTY={len(fn_candles)}")

    eng = Ifvg50ptEngine()
    sx_eng = Index1015Bb15Engine("sensex_1015_otm3_bb15", step=100, sl_pts=100.0, bb_min=100.0, bb_max=250.0, alloc_pct=0.20, starting_cash=100000.0)
    fn_eng = Index1015Bb15Engine("finnifty_1015_otm3_bb15", step=50, sl_pts=40.0, bb_min=40.0, bb_max=100.0, alloc_pct=0.20, starting_cash=300000.0)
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

    print(f"Warmup complete: NIFTY {len(eng.known_sr)} S/R, {len(eng.zones)} zones | SENSEX EMA20={sx_eng.ema20:.1f} | FINNIFTY EMA20={fn_eng.ema20:.1f}")
    if args.test_warmup:
        for nm, c_list, c_cons, step, off in [
            ("NIFTY", candles, contracts, 50, 0),
            ("SENSEX", sx_candles, sx_contracts, 100, 3),
            ("FINNIFTY", fn_candles, fn_contracts, 50, 3),
        ]:
            con = resolve_contract(c_cons, today, c_list[-1][4], "CE", step, off, True)
            if con:
                ltp, bid, ask = fetch_quote(token, con["instrument_key"])
                print(f"{nm} sample: {con['instrument_key']} exp={con['expiry']} strike={con['strike_price']} lot={con.get('lot_size')} | LTP={ltp} Bid={bid} Ask={ask}")
        return

    seen_ts = {ts for ts, *_ in candles if ts.date() == today}
    seen_sx = {ts for ts, *_ in sx_candles if ts.date() == today}
    seen_fn = {ts for ts, *_ in fn_candles if ts.date() == today}
    for ts, o, h, l, c in candles:
        if ts.date() == today:
            eng.step_5m(ts, o, h, l, c, live=True, token=token, contracts=contracts)
    for ts, o, h, l, c in sx_candles:
        if ts.date() == today:
            sx_eng.step_5m(ts, o, h, l, c, live=True, token=token, contracts=sx_contracts)
    for ts, o, h, l, c in fn_candles:
        if ts.date() == today:
            fn_eng.step_5m(ts, o, h, l, c, live=True, token=token, contracts=fn_contracts)

    print("Live 3m polling paper-trading loop active (NIFTY + SENSEX + FINNIFTY, 09:15-15:20 IST).")
    last_hb = time_mod.monotonic()
    notify(
        "[ALIVE] Live Paper Trader Started",
        f"Time: {dt.datetime.now().strftime('%Y-%m-%d %H:%M IST')}\n"
        f"Spots: NIFTY={candles[-1][4]:.1f} | SENSEX={sx_candles[-1][4]:.1f} | FINNIFTY={fn_candles[-1][4]:.1f}\n"
        f"NIFTY Zones={len(eng.zones)} | Polling every 3m until 15:22 IST.",
    )
    while True:
        now = dt.datetime.now()
        if now.time() > dt.time(15, 22):
            print("Market closed for today. Exiting.")
            notify(
                "[CLOSED] Paper Trader Done for Today",
                f"Time: {now.strftime('%Y-%m-%d %H:%M IST')}\nAll engines finished cleanly.",
            )
            break
        secs = (3 - (now.minute % 3)) * 60 - now.second + 5
        if secs <= 0:
            secs += 180
        time_mod.sleep(secs)
        try:
            nf_list = fetch_5m_candles(token, NIFTY_KEY, days_back=2)
            for ts, o, h, l, c in nf_list:
                if ts.date() == today and ts not in seen_ts:
                    seen_ts.add(ts)
                    eng.step_5m(ts, o, h, l, c, live=True, token=token, contracts=contracts)
            sx_list = fetch_5m_candles(token, SENSEX_KEY, days_back=2)
            for ts, o, h, l, c in sx_list:
                if ts.date() == today and ts not in seen_sx:
                    seen_sx.add(ts)
                    sx_eng.step_5m(ts, o, h, l, c, live=True, token=token, contracts=sx_contracts)
            fn_list = fetch_5m_candles(token, FINNIFTY_KEY, days_back=2)
            for ts, o, h, l, c in fn_list:
                if ts.date() == today and ts not in seen_fn:
                    seen_fn.add(ts)
                    fn_eng.step_5m(ts, o, h, l, c, live=True, token=token, contracts=fn_contracts)

            if (time_mod.monotonic() - last_hb) >= 5400:  # 90 minutes
                last_hb = time_mod.monotonic()
                nf_p = eng.pos["symbol"] if eng.pos else "None"
                sx_p = sx_eng.pos["symbol"] if sx_eng.pos else "None"
                fn_p = fn_eng.pos["symbol"] if fn_eng.pos else "None"
                notify(
                    "[HEARTBEAT] Paper Trader Running",
                    f"Time: {dt.datetime.now().strftime('%H:%M IST')}\n"
                    f"Spots: NIFTY={nf_list[-1][4]:.1f} | SENSEX={sx_list[-1][4]:.1f} | FINNIFTY={fn_list[-1][4]:.1f}\n"
                    f"Open: NIFTY={nf_p} | SENSEX={sx_p} | FINNIFTY={fn_p}",
                )
        except Exception as e:
            print(f"[WARN] Poll error: {e}")


if __name__ == "__main__":
    main()
