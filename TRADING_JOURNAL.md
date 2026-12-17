# Trading & Strategy Journal

Datewise record of what worked, what failed, and rules locked in — separated into **Strategy Performance** and **Trader Decisions**.

---

## 2026-12-16 / 2026-12-17 (Wednesday–Thursday — Trend Day, `[TRAP WARNING]` Fix & BTST Lesson)

### Strategy-Wise Review
- **What Worked:**
  - **All 22 Index Engines (`MarketLabEngine`) went `6W / 1L` (`+4.20R`)** on Dec 16's `-175`-pt `NIFTY` selloff: `nifty_5m_pdh_break` hit **`+2.00R`** (`09:25`, never touched `25,886.4` SL), `sensex_15m_orb_2bar` (`+1.16R`), `nifty_5m_pivot_r1` (`+0.95R`), `sensex_15m_order_block` (`+0.71R`), `nifty_1h_cpr_trail` (`+0.37R`).
  - **MCX `GOLDM`/`SILVERM` `1H` `DON10`/`DON20` & `BOS15`** caught the afternoon `PE` drop (`GOLDM` locked `+1.0R` breakeven; `SILVERM` hit `148,555`).
- **What Failed / Fixed:**
  - **`[TRAP WARNING]` caused premature panic-exits (`NIFTY 25750 PE: -₹14,865.50`):** `_check_post_entry_trap` fired on tiny `<1R` snap-backs before Strategy SL on trades that later ran `+117%`. **Removed `[TRAP WARNING]`** in `paper_trade.py` (`403a0a7`).
  - **4 Long `Stocks in Play` (`PATANJALI`, `WAAREEENER`, `BAJAJ-AUTO`, `TVSMOTOR`):** All 4 hit SL (`-₹1,947` on `₹20k` MIS) fighting a red `NIFTY` breakdown.
  - **GitHub Actions `schedule:` crons lagged 5–7 hours:** Added local macOS **`launchd`** (`09:12` & `15:16` IST) + market-hours gating in `run_local_launcher.sh` (`f7daaf6`), and added **`+1.0R` `[BE LOCKED]` alerts** in `gold_paper_trade.py` (`7a474a9`).

### Decision-Wise Review & Permanent Rules Locked In (From `2026-12-17`)
- **Mistakes Made:**
  - **Exited `NIFTY PE` early on `[TRAP WARNING]`** after chasing late (`180` vs `163`).
  - **Took `5` lots (`₹25/pt`) BTST on `SILVERM 150000 PE` @ `5,400` using pledged MFs:** COMEX `SI=F` rallied `+2.72%` overnight (`$41.78` → `$42.92`), flipping `SI=F DON10` to `LONG (CE)` and creating an estimated `~-₹52k` gap loss at `09:00` IST.
- **Strict Non-Negotiable Rules (Starting Today `2026-12-17`):**
  1. **NO BTST — EVER:** Close all intraday/`5m`/option-buyer trades before `15:20` (NSE/BSE) and `23:25` (MCX). Never hold overnight gap risk.
  2. **1 LOT MAX PER TRADE:** Stay strictly at **`1` lot** on every index and MCX setup until consistent multi-week profitability is proven. Never pledge MFs to size up.
  3. **Wait in Trades to Strategy SL or Target:** Do not chase late entries and do not panic-exit mid-trade before Strategy SL or BE-lock.
  4. **Index Alignment for Stocks:** Skip Long `Stocks in Play` alerts when `NIFTY` is actively breaking down.

---

## 2026-12-15 (Tuesday — NIFTY Expiry & MCX Gold)

### Strategy-Wise Review
- **What Worked / Avoided Chop:**
  - **All `BANKNIFTY 30m` & `SENSEX 10:15+` engines** stayed flat during `10:15–15:15` inside-day chop (correct behavior).
  - **`DON10` (Gold `19:00` entry):** Fired a `3.94x` high-volume `PE` breakdown (`125,211.0`, `SL 126,006.2`) right on the hot US PPI drop (`-1,125` pts to `124,875`).
  - **System Upgrades Shipped Today:**
    - Added **`sensex_15m_orb_2bar`** (`09:30–13:45`, `0.75x SL`, `2R`, `2026 PF 1.44` — would have caught today's `09:55` `SENSEX` `PE`).
    - Added **`sensex_fut_5m_ema_vwap`** (`11:30–14:00`, `MaxR=200`, `2R`, `2yr PF 1.30`).
    - Added **`SWEEP15`** on `GOLDM` (`PF 1.45`) and **`SILVERM`** (`DON10`/`DON20`/`PDH_SWEEP15`, `PF 1.58–1.90`).
    - Added **`Wick-Trap` `Setup Check` + post-entry `[TRAP WARNING]`** (within `15m` of entry) + hardened GitHub Actions schedules (`+10m` backup crons).
- **What Failed / Missed:**
  - **GitHub Actions Cron Skips:** `09:05`, `09:20`, and `14:45` crons were dropped by GitHub, delaying morning starts until manual trigger (`09:27`, `18:23`).
  - **`nifty_1h_cpr_trail` (`13:10` `CE` @ `25,980.3`):** Entered after a `+165`-pt rally straight into `26,000` resistance (`26,001` high), then drifted to `25,912` by `15:15` EOD (`-68` spot pts + 0DTE theta). *(Post-entry `[TRAP WARNING]` would have flagged `13:25` closing back below `25,980.3`.)*
  - **Gold `DON20` (`13:00` `126,075`) & `DON10` (`18:45` `126,000`):** Both hit trailing SLs before `GOLDM` dumped `-700` pts at `19:00`.

### Decision-Wise Review (Your Trades)
- **What You Did Right:**
  - **6 out of 7 NIFTY expiry trades were winners (`+₹47,895.25`):** Caught `25950 CE` (`+₹16,305`), `26000 PE` (`+₹9,240` + `+₹7,855`), `25950 PE` (`+₹5,272`), `26050 CE` (`+₹4,908`), `26000 CE` (`+₹4,316`) — overall F&O realised **`+₹11,904.75`**.
  - **Honored Gold SL at `19:02`:** Cut the earlier Gold trade at your planned SL right into the `19:00` spike.
- **Mistakes Made:**
  - **Held `NIFTY 25800 PE` to `0.10` (`-₹35,990.50`):** One unstopped 0DTE loser erased **75%** of all 6 NIFTY winners.
  - **Didn't lock `+₹10k` morning Gold profit (`08:38 IST`):** Held `2` lots through the `09:00` gap-up without moving SL to breakeven.
  - **Re-entered & averaged Gold up to `3` lots (`₹30/pt`) at `21:24`:** Pulled Total P&L from `+₹11.9k` down to `< +₹1k` and created heavy overnight stress.
- **Rules Locked In for Tomorrow:**
  1. **Hard SL on every 0DTE index trade:** Max **`-₹6k to -₹8k`** loss — never hold to `0.10`.
  2. **Max `1` lot on Gold (`₹10/pt`):** Never average a losing MCX position.
  3. **Protect `+₹5k+` morning gains:** Move SL to **breakeven** at `09:00` open when up `+₹5k+`.

---

## 2026-12-14 (Monday — NIFTY, SENSEX & MCX Gold)

### Strategy-Wise Review
- **What Worked:**
  - **`DON10` (`15:00` `PE` @ `125,332.0`, `SL 126,365.4`) & `DON20` (`21:00` `PE` @ `125,057.0`, `SL 126,023.4`):** Caught the `125,332 → 124,700` drop (`+632` pts), surviving the `18:15` US spike (`126,325.0`) by `40` pts.
  - **Added `[GOLD RE-ENTRY]` (`1.2x+`/`1.5x+`) & `Setup Check` (`Vol >= 1.2x`, `Pre-US 14:00–16:00` warning)** after observing `15:00` was a `0.77x` low-volume pre-US entry.
- **What Failed:**
  - Rejected `5m/15m` VWAP Retest (`PF 0.43–0.94` over `115d`) and `5m/15m` Flag Breakout (`PF 0.73–1.22`) in backtests — saved us from adding noisy scalpers.

### Decision-Wise Review (Your Trades)
- **What You Did Right:**
  - **F&O (`FON FO` ledger):** Realised **`+₹14,996.24`** net profit across index trades (including quick NIFTY scalp `+₹3.5k`).
- **Mistakes Made:**
  - **Exited `2` lots `GOLDM 125000 PE` early at `2,400` (`-₹8,540`):** `2`-lot sizing (`₹10,840` risk) felt too heavy during the `18:15` US bounce, forcing an exit `115` pts above the `2,285` SL — right before Gold dumped to `124,700` (`PE 2,970` next morning).
