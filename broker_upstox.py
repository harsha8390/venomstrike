#!/usr/bin/env python3
"""Safe Upstox execution linkage skeleton (DRY-RUN / READ-ONLY ONLY).

Safety locks (double-locked — zero live orders can be placed by this module):
  1. LIVE_ORDERS_ENABLED is hardcoded False AND requires UPSTOX_ENABLE_LIVE=YES_I_APPROVE.
  2. Strict RiskLimits:
       - max_lots = 1
       - g3_pass_only = True
       - max_daily_loss_rs = 4000.0 (daily kill-switch)
       - product = 'I' (intraday MIS only — NO BTST / NRML)
       - mandatory broker SL price > 0 and < entry_price (for long options)
       - entry window 09:15-14:30 IST
  3. All dry-run order intents are appended to paper_trades/dry_run_orders.jsonl.

Note on current Upstox token:
  - Analytics/extended token in .env works for historical/quote data (market data).
  - Private account/funds/order endpoints return HTTP 401 until a daily OAuth
    Trading API token is configured.

Usage:
  python3 broker_upstox.py --check
  python3 broker_upstox.py --self-test
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

# HARD SAFETY LOCK: never flip without explicit user approval + live testing.
LIVE_ORDERS_ENABLED: bool = False
ROOT = Path(__file__).resolve().parent
DRY_RUN_LOG = ROOT.parent / "paper_trades" / "dry_run_orders.jsonl"


@dataclass(frozen=True)
class RiskLimits:
    max_lots: int = 1
    g3_pass_only: bool = True
    max_daily_loss_rs: float = 4000.0
    product: str = "I"  # Intraday MIS only — NO BTST
    entry_start: dt.time = dt.time(9, 15)
    entry_end: dt.time = dt.time(14, 30)
    squareoff_time: dt.time = dt.time(15, 15)


@dataclass(frozen=True)
class OrderIntent:
    strategy: str
    instrument_key: str
    symbol: str
    side: str          # "CE" or "PE" (option buyer — always BUY to open)
    qty: int
    lots: int
    entry_price: float
    sl_price: float
    g3_pass: bool
    ts: dt.datetime


class UpstoxDryRunAdapter:
    """Read-only + DRY-RUN Upstox broker linkage with strict pre-trade risk gates."""

    def __init__(self, token: str | None = None, limits: RiskLimits | None = None, log_path: Path | None = None):
        self.token = token if token is not None else self._load_token()
        self.limits = limits or RiskLimits()
        self.log_path = log_path or DRY_RUN_LOG
        self.live_armed = bool(
            LIVE_ORDERS_ENABLED and os.environ.get("UPSTOX_ENABLE_LIVE") == "YES_I_APPROVE"
        )

    @staticmethod
    def _load_token() -> str:
        tok = os.environ.get("UPSTOX_ACCESS_TOKEN") or os.environ.get("UPSTOX_TOKEN") or ""
        if tok:
            return tok.strip()
        for env_path in (ROOT / ".env", ROOT.parent / "market-intelligence-lab" / ".env"):
            if env_path.exists():
                for line in env_path.read_text().splitlines():
                    if line.startswith(("UPSTOX_ACCESS_TOKEN=", "UPSTOX_TOKEN=")):
                        return line.split("=", 1)[1].strip().strip("\"'")
        return ""

    def _get(self, url: str) -> tuple[int, dict[str, Any]]:
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/json",
                "User-Agent": "Mozilla/5.0",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, {}

    def check_connection(self) -> dict[str, Any]:
        """Read-only health check across profile, funds, and market quote."""
        if not self.token:
            return {"status": "NO_TOKEN", "live_armed": False}
        p_code, p_data = self._get("https://api.upstox.com/v2/user/profile")
        f_code, f_data = self._get("https://api.upstox.com/v2/user/get-funds-and-margin")
        q_code, q_data = self._get(
            "https://api.upstox.com/v2/market-quote/ltp?instrument_key=NSE_INDEX%7CNifty%2050"
        )
        result: dict[str, Any] = {
            "live_armed": self.live_armed,
            "market_data_http": q_code,
            "profile_http": p_code,
            "funds_http": f_code,
        }
        if p_code == 200 and f_code == 200:
            eq = (f_data.get("data") or {}).get("equity") or {}
            result["status"] = "TRADING_SCOPE_OK"
            result["user_id"] = (p_data.get("data") or {}).get("user_id")
            result["available_margin"] = eq.get("available_margin")
        elif q_code == 200 and p_code == 401:
            result["status"] = "ANALYTICS_ONLY_TOKEN"
            result["note"] = "Market data works; private trading endpoints need a daily OAuth Trading API token."
        else:
            result["status"] = "CHECK_FAILED"
        return result

    def validate_intent(self, intent: OrderIntent, daily_pnl_rs: float = 0.0) -> tuple[bool, list[str]]:
        """Enforce all hard pre-trade safety gates."""
        reasons: list[str] = []
        if intent.lots <= 0 or intent.lots > self.limits.max_lots:
            reasons.append(f"lots={intent.lots} exceeds max_lots={self.limits.max_lots}")
        if intent.qty <= 0:
            reasons.append(f"invalid qty={intent.qty}")
        if self.limits.g3_pass_only and not (intent.g3_pass or intent.strategy.endswith("_g3")):
            reasons.append("g3_pass_only: entry did not pass G1+G2+G3")
        if daily_pnl_rs <= -abs(self.limits.max_daily_loss_rs):
            reasons.append(f"daily kill-switch hit (daily_pnl={daily_pnl_rs:.0f} <= -{self.limits.max_daily_loss_rs:.0f})")
        t = intent.ts.time()
        if not (self.limits.entry_start <= t <= self.limits.entry_end):
            reasons.append(f"outside entry window ({t.strftime('%H:%M')} not in {self.limits.entry_start.strftime('%H:%M')}-{self.limits.entry_end.strftime('%H:%M')})")
        if intent.entry_price <= 0:
            reasons.append(f"invalid entry_price={intent.entry_price}")
        if intent.sl_price <= 0 or intent.sl_price >= intent.entry_price:
            reasons.append(f"mandatory SL invalid for long option (sl={intent.sl_price}, entry={intent.entry_price})")
        if intent.side not in ("CE", "PE"):
            reasons.append(f"invalid option side={intent.side}")
        return (len(reasons) == 0), reasons

    def build_upstox_payloads(self, intent: OrderIntent) -> dict[str, dict[str, Any]]:
        """Construct the exact Upstox v2 BUY + immediate SL order payloads (not sent)."""
        entry_payload = {
            "quantity": intent.qty,
            "product": self.limits.product,
            "validity": "DAY",
            "price": round(intent.entry_price, 1),
            "tag": f"{intent.strategy[:16]}_EN",
            "instrument_token": intent.instrument_key,
            "order_type": "LIMIT",
            "transaction_type": "BUY",
            "disclosed_quantity": 0,
            "trigger_price": 0,
            "is_amo": False,
        }
        sl_payload = {
            "quantity": intent.qty,
            "product": self.limits.product,
            "validity": "DAY",
            "price": round(max(0.5, intent.sl_price - 1.0), 1),
            "tag": f"{intent.strategy[:16]}_SL",
            "instrument_token": intent.instrument_key,
            "order_type": "SL",
            "transaction_type": "SELL",
            "disclosed_quantity": 0,
            "trigger_price": round(intent.sl_price, 1),
            "is_amo": False,
        }
        return {"entry": entry_payload, "sl": sl_payload}

    def place_entry_with_sl(self, intent: OrderIntent, daily_pnl_rs: float = 0.0) -> dict[str, Any]:
        """Validate and record a DRY-RUN entry+SL pair. NEVER places live orders."""
        ok, reasons = self.validate_intent(intent, daily_pnl_rs=daily_pnl_rs)
        record: dict[str, Any] = {
            "logged_at": dt.datetime.now().isoformat(timespec="seconds"),
            "mode": "DRY_RUN",
            "live_armed": False,
            "accepted": ok,
            "reject_reasons": reasons,
            "daily_pnl_rs": daily_pnl_rs,
            "intent": {**asdict(intent), "ts": intent.ts.isoformat()},
        }
        if ok:
            record["payloads"] = self.build_upstox_payloads(intent)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.log_path, "a") as f:
            f.write(json.dumps(record) + "\n")
        return record


def _self_test() -> None:
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        ad = UpstoxDryRunAdapter(token="", log_path=Path(td) / "dry.jsonl")
        assert not ad.live_armed, "Must NEVER be live armed by default!"

        good = OrderIntent(
            strategy="nifty_5m_noise_area_g3",
            instrument_key="NSE_FO|TEST",
            symbol="NIFTY 2027-01-05 25300 CE",
            side="CE",
            qty=65,
            lots=1,
            entry_price=150.0,
            sl_price=125.0,
            g3_pass=True,
            ts=dt.datetime(2026, 12, 30, 10, 15),
        )
        r_ok = ad.place_entry_with_sl(good, daily_pnl_rs=0.0)
        assert r_ok["accepted"] and r_ok["mode"] == "DRY_RUN"
        assert r_ok["payloads"]["entry"]["product"] == "I"
        assert r_ok["payloads"]["sl"]["transaction_type"] == "SELL"

        # Verify every safety gate blocks bad intents
        assert not ad.place_entry_with_sl(OrderIntent(**{**asdict(good), "lots": 2}))["accepted"]
        assert not ad.place_entry_with_sl(OrderIntent(**{**asdict(good), "strategy": "nifty_5m_pdh_break", "g3_pass": False}))["accepted"]
        assert not ad.place_entry_with_sl(OrderIntent(**{**asdict(good), "sl_price": 0.0}))["accepted"]
        assert not ad.place_entry_with_sl(OrderIntent(**{**asdict(good), "ts": dt.datetime(2026, 12, 30, 14, 45)}))["accepted"]
        assert not ad.place_entry_with_sl(good, daily_pnl_rs=-4000.0)["accepted"]
    print("ALL BROKER DRY-RUN SAFETY TESTS PASSED!")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="Read-only Upstox API scope check")
    ap.add_argument("--self-test", action="store_true", help="Run dry-run risk-gate self-tests")
    args = ap.parse_args()
    if args.self_test:
        _self_test()
    if args.check:
        print(json.dumps(UpstoxDryRunAdapter().check_connection(), indent=2))
    if not (args.check or args.self_test):
        ap.print_help()


if __name__ == "__main__":
    main()
