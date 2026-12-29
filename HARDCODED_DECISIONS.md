# Hardcoded Decisions & Rationale

Every hardcoded rule/override in `paper_trade.py`, `gold_paper_trade.py`, and `stocks_in_play_scanner.py` — and the data behind it.

## 1. Position Sizing
- **`Index1015Bb15Engine` (`sensex_1015_otm3_bb15`, `finnifty_1015_otm3_bb15`): Fixed `lots = 1`**
  - *Previously:* `alloc_pct = 0.20` on `₹1,00,000` rounded to even lots (`min(50, max(2, (raw_lots // 2) * 2))`) to split `50/50` at `T1`. On cheap `OTM-3` strikes (e.g. `₹193.35`), that silently jumped to `4` lots (`-₹4,232` SL on `2026-12-23` vs `-₹1,058` on `1` lot).
  - *Now:* Fixed `1` lot with `half_lots = 0` guarded cleanly; hitting `T1` moves SL to breakeven and trails `1.5x ATR15`.
- **`MarketLabEngine` & `Ifvg50ptEngine`: Fixed `1` lot** (`65` qty `NIFTY`, `20` qty `SENSEX`, `30` qty `BANKNIFTY`).

## 2. Entry Timing & Session Guards
- **Skip `< 09:45 IST` in `MarketLabEngine` (`paper_trade.py`)**
  - *Why (2yr, 512 days):* `SENSEX < 09:45` was net negative (**`PF 0.95`**, `-746.4` pts vs `>=09:45` `PF 1.37`, `+29,631.4` pts). `NIFTY` improved **`PF 1.36 → 1.48`** by skipping weak early entries (`PF 1.14`).
- **Strict Mon–Fri market-hours startup guards (all 3 scripts)**
  - `paper_trade.py`: `09:00–15:20 IST` (+ silent startup replay `live=False` for today's earlier bars).
  - `gold_paper_trade.py`: `08:55–23:10 IST`.
  - `stocks_in_play_scanner.py`: `09:00–11:05 IST` (monitors already-alerted open stocks until `15:15 IST`).
  - *Why:* Delayed GitHub Actions crons previously started at `15:30–16:08` and `00:44` Sat, causing after-hours alert dumps and overnight MCX loops.
- **Polling aligned to `5m` bar close + `6s` (`paper_trade.py`)**
  - *Why:* Reduces worst-case alert latency from `180s` (unaligned 3m timer) to `~6s` with fewer API calls.

## 3. Exit Logic
- **`NIFTY` `step_lock` (`nifty_1h_cpr_trail`, `nifty_15m_open_drive`, `nifty_15m_nr7_orb`)**
  - `BE@1R`, Lock `+1R@2R`, `+2R@3R`. *2yr (n=302, cost=2pts):* **`PF 1.46`** (`Y1: 1.37 / Y2: 1.53`, `+4,444.8` pts) vs `trail` `PF 1.42`.
- **`SENSEX` `step_lock_td` (`sensex_15m_orb_2bar`, `sensex_15m_order_block`)**
  - `1.0R` steps until `14:15`, then `0.5R` steps. *2yr (n=560, cost=6pts):* **`PF 1.48`** (`Y1: 1.47 / Y2: 1.48`, `+23,276.0` pts) vs `trail` `PF 1.37`.
- **`SENSEX` quick-scalp engines (`sensex_15m_bb_squeeze_08r`, `sensex_5m_pdh_break_08r`)**
  - `rr08` (`0.8R` TP, `1.0R` SL) + **`wick <= 35%` clean-close gate**. *2yr (n=228, cost=6pts):* **`PF 1.18`** (`Y1: 1.13 / Y2: 1.23`, `+3,049.1` pts vs `+1,346.2` baseline `PF 1.06`).
- **MCX `PDH15` & `PIV15` (`gold_paper_trade.py`): `2-Bar Close + 2.0R Hard Catastrophe Stop`**
  - *6.5m:* `GOLDM` WR **`36.0% → 46.5%`**, net **`+12,973 → +20,425` (`+57%`)**, **`PF 1.54`**. `SILVERM` WR **`38.6% → 44.1%`**, net **`+66,492 → +81,369` (`+22%`)**, **`PF 1.83`**.
  - *Why no `BE@1R` on `PDH15`/`PIV15`:* Gold/Silver routinely retest entry; adding `BE@1R` dropped `GOLDM` net `+20,425 → +14,751`.

## 4. Suppression & Informational Flags
- **Daily causal `VRP` badge (`India VIX - RV20`) — flag only, NOT a hard block**
  - *2yr (475d):* `VRP <= 0` → `NIFTY PF 1.82` / `SENSEX PF 1.93` (prime buyer regime). `VRP > +3` → `SENSEX PF 1.11` (still net positive `+3,295`, so flagged rather than blocked).
- **MCX `PDH15`/`PIV15` entry suppression (`gold_paper_trade.py`)**
  - Skip if `hour >= 18` (`PF 0.82–0.85`), `DON10 is None` (`PIV15` drops `1.79 → 1.14`), or `vol_ratio >= 2.5x` (28d climax traps: `GOLDM PDH PF 0.54`, `SILVERM PDH PF 0.69`).
  - Morning window (`09:00–13:00 IST`) tagged `PRIME` (`6.5m PF 1.86–1.90` vs `13:00–18:00` `PF 1.46–1.68`).
  - **`SILVERM` intraday direction flag on `GOLDM` `PDH15`/`PIV15` — flag only, NOT a hard block** (`6.5m`, `2-Bar Close`): Aligned w/ `SILVERM` (`n=84`, `47.6%` WR, `+23,392.9` pts, **`PF 1.88`**) vs Diverging (`n=30`, `43.3%` WR, `-2,967.7` pts, **`PF 0.74`**). `SILVERM` runs first each cycle so the direction flag is fresh.
- **All notifications carry `🕒 Sent: YYYY-MM-DD HH:MM:SS IST`** inside `notify()`.
- **3m live Spot/Futures SL & TP checks** between bar closes (`paper_trade.py` checks Spot; `gold_paper_trade.py` checks `2.0R` hard stop for `PDH15`/`PIV15` and normal SL for others).
- **15m India VIX Divergence badge (`paper_trade.py`) — flag only, NOT a hard block**
  - Compares entry side against completed 3-bar (`15m`) `%` change in `NSE_INDEX|India VIX` (`_VIX_15M_CHG`).
  - `CE` w/ `VIX 15m > 0%` or `PE` w/ `VIX 15m <= 0%` → `🔥 VIX DIVERGENCE` (uncrowded fuel); opposite → `🟡 VIX CROWDED`.
  - *2yr (`2024-12-23 -> 2026-12-22`, `<09:45` gate):* `NIFTY` (`n=294`, cost `2.0`): uncrowded **`PF 1.76`** (`Y1: 1.27 / Y2: 2.24`, `+2,922.7 pts`) vs crowded `PF 1.12` (`+734.6 pts`). `SENSEX` (`n=539`, cost `6.0`): uncrowded **`PF 1.96`** (`Y1: 1.47 / Y2: 2.71`, `+12,254.6 pts`) vs crowded `PF 1.25` (`+8,825.7 pts`). Held on all 4 subsets (`NIFTY CE/PE`, `SENSEX CE/PE`).
- **`sensex_fut_5m_ema_vwap` close confirmation + Spot strike fix + P1 -> P2 (`paper_trade.py`)**
  - Fixed wick-only confirmation bug (`h > sig_lvl` / `l < sig_lvl` entered a `CE` on `2026-12-24 13:25`'s `-151.4 pt` red dump bar). Now requires **`c > sig_lvl and c > o`** (long) / **`c < sig_lvl and c < o`** (short).
  - *5yr SENSEX spot-TWAP proxy (`2022-01-03 -> 2026-12-22`, cost `6.0 pts`):* `wick_only` `n=663, WR 37.6%, PF 0.98 (-880.8 pts, DD 4,344.7)` vs **`close_and_color` `n=366, WR 41.5%, PF 1.07 (+1,734.1 pts, DD 1,728.2)`** — cut Max DD by **60%** and turned a net loser positive.
  - Passes `spot_ref` (`SENSEX` spot) instead of futures price to `resolve_contract()` so strike selection isn't shifted OTM by the futures basis.
  - Downgraded from `[P1 HIGH]` to `[P2 MED]` based on 5yr `PF 1.07`.
- **Strict `G3 PASS`-only phone alerts (`paper_trade.py`):**
  - Every `ENTRY` that is **NOT** `g3_pass=True` or `*_g3` (including `G3 FAIL` `[P1 HIGH]` entries, legacy non-G3 engines, `[P3 LOW]`, and shadow watches) is **muted to `trades.csv` ONLY** (and its corresponding `EXIT` is muted too via `_MUTED_TRADES`).
  - Only **`⭐ [IMPORTANT · G3 PASS]`** trades ever buzz the phone — eliminating misleading `[P1 HIGH]` alerts on counter-gap or post-`12:30` chop setups.
- **Upstox Dry-Run Execution Linkage (`broker_upstox.py`, NO live orders):**
  - Hard double-lock: `LIVE_ORDERS_ENABLED = False` + requires `UPSTOX_ENABLE_LIVE=YES_I_APPROVE`.
  - Enforces `max_lots=1`, `g3_pass_only=True`, `max_daily_loss_rs=4000`, intraday `product='I'` (NO BTST), mandatory paired `SL` payload, and `09:15–14:30 IST` window.
  - Current `.env` token is `ANALYTICS_ONLY` (market data HTTP 200; profile/funds/orders HTTP 401 — daily OAuth Trading API token required later when ready for live execution).
  - **Market-wide `G1+G2+G3` badge + top-of-alert lock-screen tag (`paper_trade.py`):** Every `ENTRY` puts **`⭐ [IMPORTANT · G3 PASS]`** (for `g3_pass=True` or `*_g3` engines) or **`⚠️ [SKIP? · G3 FAIL]`** (for `g3_pass=False`) right at the **start of the title and line 1 of the body** so conviction is readable in 0.5 seconds without scrolling.
  - **Conditional `[P1 HIGH]` promotion:** `nifty_5m_pivot_r1` and `nifty_15m_or_low_sweep` fire live phone alerts **ONLY when `g3_pass=True`** (stay muted to CSV otherwise).
  - **Bonus `COILED SPRING` badge (`prevR / RV5 < 1.0x`)** added to `MarketLabEngine` alerts (`NIFTY PF 1.42`, `SENSEX PF 1.62` combined; `SENSEX noise_area PF 1.95`).
  - **`MCX` `NOISE1H` `G1+G2+G3` badge (`hr < 18, gap >= -0.15%, prevR < 1.2×R14`, flag-only):** `GOLDM 2026` `PF 0.98 -> 1.29`, `SILVERM 2026` `PF 1.37 -> 1.56` (`G3` alone `1.62`).
- **`BANKNIFTY` 3-Engine Uncorrelated Portfolio (`paper_trade.py`, `2024–26`, 1 lot = `30`, `ITM-1`, `roll_0dte=True`, `Ret/DD 2.21, +₹106.6k`):**
  - `banknifty_5m_noise_area_g3` (`[P1 HIGH]`, `prevR < 1.15%`, `R=0.20%`, `STEP_LOCK`): `n=108, PF 1.30 (+₹29.7k, DD ₹26.6k)` — unseen 3rd index!
  - `banknifty_5m_or10_g3` (`[P1 HIGH]`, `prevR < 1.15%`, `R=0.25%`, `STEP_LOCK`): `n=94, PF 1.22 (+₹21.8k, DD ₹28.7k)` — 3/3 indices passed!
  - `banknifty_5m_round500_bounce` (`[P2 MED]`, **`prevR >= 1.15%` ONLY**, `500`-pt flush bounce, `+15% / -15%` option SL): `n=116, WR 53.4%, PF 1.29 (+₹55.0k, DD ₹29.0k | 24:1.50 / 25:1.01 / 26:1.41)`. **0 days overlap** with `G3/OR10`. *Strictly `BANKNIFTY` only — lost 16/16 on `NIFTY`/`SENSEX`.*
- **`banknifty_5m_gapup_dip_ce` (`paper_trade.py`, `[P1 HIGH]`, `BANKNIFTY` ONLY, `0% BTST`):**
  - Reverse-engineered directly from real Dec 2026 Groww orders (`FADE_DIP/FADE_DAY`: `8W/2L, 80.0% WR, +₹30,883`).
  - Rule: `GapUp > +0.05%`, `09:15–11:30 IST`, first closed `5m` bar with `close <= day_open * 0.997` (`dip <= -0.30%`), buy `ITM-1 CE` (1 lot = `30`, `roll_0dte=True`), exit `+15%` opt TP / `-15%` opt SL / **`30m` time stop** (`0% BTST`).
  - Real 1m `ITM-1` option validation (`2024–26`, after brokerage/STT/slippage): `n=90, WR 63.3%, PF 1.82 (+₹43,109, DD ₹14,908 | 24:1.09 / 25:1.52 / 26:3.79)`, `9/9` variants green on `BANKNIFTY` (`Gap<=0` control lost `PF 0.55, -₹34.8k`).
  - *Strictly `BANKNIFTY` only:* lost `0/9` on `NIFTY` (`22–26`, though `26` alone was `8/9` green) and `0/9` on `SENSEX` (`25–26`).
  - Alerts enabled on phone via `[P1 HIGH]` + `g3_pass=True`.
- **`Or10G3Engine` (`nifty_5m_or10_g3` & `sensex_5m_or10_g3`, `[P1 HIGH]`, dedicated `< 09:45` morning engine)**
  - Rules: `09:15–09:20` range broken by closed `5m` bar in `09:25–09:40 IST` (same color as breakout), **`G2` (`gap_aligned >= -0.15%`) + `G3` (`prev_day_range < 1.15%`)**, **`R=0.25%`**, `ITM-1`, 1 lot max, `roll_0dte=True` (side-by-side `0DTE ITM-1` quote on `NIFTY` expiry). `NIFTY` uses `STEP_LOCK`; `SENSEX` uses `BE_ONLY_EOD` (w/ EOD warning).
  - *Real 1m `ITM-1` (3/3 indices passed!):* `NIFTY (2022–26)`: `n=347, PF 1.28 (+₹108.8k, DD ₹38.8k, 4/5 green)`; `SENSEX (2025–26)`: `n=118, PF 1.60 (+₹79.4k, DD ₹19.3k, 2/2 green)`; `BANKNIFTY (2024–26, unseen)`: `n=94, PF 1.22 (+₹21.8k, DD ₹28.7k)`.
- **`AnalystReclaimWatchEngine` (`nifty_/sensex_/banknifty_analyst_reclaim_watch`, `[P3 LOW]` CSV-only shadow watch)**
  - Models the analyst's `09:25–09:50` opening dip-and-reclaim (`PrevC` reclaim after red/green `09:15` bar) + `+15%` option TP + **`10:30` exit** + **HARD clamped `[0.10%, 0.35%]` safety SL** (NEVER `NO SL`). Collected silently in `trades.csv` until live behavior matches or is rejected.
  - *Real 1m `ITM-1` (2022–26):* did **not** generalize mechanically (`NIFTY A1 PF 0.79–0.91`, `BANKNIFTY 20/20 red PF 0.63–0.97`). Kept strictly shadow-only.
  - Downgraded to `[P3 LOW]`: `nifty_5m_pdh_break` (`Opt PF 0.91`, `-₹14.8k`), `nifty_5m_pivot_r1` (`0.93`, `-₹14.0k`), `nifty_15m_bb_squeeze` (`0.92`, `-₹4.4k`), `nifty_15m_or_low_sweep` (`0.90`, `-₹10.4k`), `sensex_15m_marubozu_hod` (`0.91`, `-₹6.5k`).
  - Kept `[P1 HIGH]`: `sensex_15m_order_block` (`1.25`, `+₹24.0k`), `sensex_15m_bb_squeeze_08r` (`1.15`, `60.6%` WR, green both yrs), `nifty_1h_cpr_trail` (`1.13`, `+₹29.9k`), `sensex_5m_pdh_break_08r` (`1.09`, `+₹10.7k`), `nifty_15m_nr7_orb` (`1.09`, `+₹2.2k`), `sensex_15m_orb_2bar` (`1.06`, `+₹18.1k`).
  - Zero strategy entry/exit logic was modified.
- **`OR45 / RV5` Auction-State & `OR45 Dir` badges (`paper_trade.py`) — flag only, NOT a hard block**
  - Computed once causally after `10:00 IST` (`09:15–09:59` 45m range ÷ prior-5-day avg `(H-L)/O` range `RV5`).
  - `OR45 Dir` (`compute_or45_dir`): `'CE'` if `09:55` close >= `09:15` open else `'PE'`. Surfaced as `🧭 OR45 Dir: ALIGN (...)` or `⚠️ OR45 Dir: COUNTER (...)` in `Setup Check` (zero entry/exit logic change).
  - *Spot strategy matrix (`2022–2026`, `test_strategy_combos.py`):* `G3` (`NIFTY PF 1.78 vs 0.94`, `SENSEX PF 1.77 vs 1.07`), `or_low_sweep` (`1.84 vs 1.02`, `1.93 vs 0.95`), `sensex orb_2bar` (`1.40 vs 0.93`), `sensex order_block` (`1.27 vs 0.91`), `sensex bb_squeeze_08r` (`1.42 vs 0.57`). Real-option verification across all `MarketLabEngine` strategies pending.
  - *Real 1m option premiums (`2025–2026`, `roll_0dte=True`, `1,507` trades):*
    - `NIFTY`: `NARROW (<0.45x)` `n=220, Opt WR 32.7%, PF 0.63 (25:0.77 / 26:0.40), -₹89,368` vs `WIDE (>=0.45x)` `n=504, Opt WR 42.9%, PF 1.13 (25:0.91 / 26:1.77), +₹76,876`.
    - `SENSEX`: `NARROW (<0.45x)` `n=221, Opt WR 43.9%, PF 0.83 (25:0.69 / 26:1.23), -₹33,608` vs `WIDE (>=0.45x)` `n=562, Opt WR 47.5%, PF 1.15 (25:1.10 / 26:1.28), +₹86,891`.
  - Won on `10/12` strategies individually; peak real option `MFE >= +30%` nearly doubled on `SENSEX` (`33.5%` vs `18.1%`).
- **`nifty_5m_iv_low_break_pe` & `sensex_5m_iv_low_break_pe` (`paper_trade.py`, downgraded `[P1 HIGH]` → `[P3 LOW]` paper-watch)**
  - Rules: causal rolling 20d `India VIX <= Q25`, `10:00–14:00 IST`, closed red 5m bar breaks below `OR45` low (`09:15–09:59`), SL = 4-bar high, TP = `2.0R`, 1 lot, `roll_0dte=True`.
  - *5yr REAL 1m `NIFTY` option test (`2022–2026`, `236` expiries, `₹1L`/trade):* `BASE PE Q25 | 2.0R` **`n=179, WR 36.9%, PF 1.03 (+₹61.6k)`** (`2023: 0.50`, `2024: 0.65`) — too low sample and regime-fragile for `[P1 HIGH]`. `SCALP 1.2R/0.8R` failed over 5 years (`PF 0.90–1.07`). Kept as `[P3 LOW]` paper-watch only.
- **`NoiseAreaStepEngine` (`nifty_5m_noise_area` `[P2 MED]` & `sensex_5m_noise_area` `[P1 HIGH]` in `paper_trade.py`; `NOISE1H` in `gold_paper_trade.py`)**
  - Rules (Zarattini, Aziz & Barbon 2024, **zero tuning**): causal 14-day rolling time-of-day `σ = avg(|close[bm]/open - 1|)`. Upper = `max(open, prev_close) * (1 + σ)`, Lower = `min(open, prev_close) * (1 - σ)`. First close outside (max 1 trade/day, both `CE` & `PE`), `R = 0.25%` spot (`max(0.25%, 0.30 × 14d_avg_range)` on MCX 1H), **`STEP_LOCK`** (`BE@1R, +1R@2R, +2R@3R, EOD 15:15 IST`), strictly **1 lot max**, `roll_0dte=True`, **`strike_offset=-1` (`ITM-1`)** on `paper_trade.py`.
  - *Cross-asset & strike verification (5/5 markets positive, zero tuning):*
    - **Monotonic strike ladder (`ITM-2 > ITM-1 > ATM > OTM-1`)** on BOTH indices (`ITM-1` chosen as liquidity + theta-protection sweet spot; spreads lost `PF 0.67–0.97` from double legs/capped upside):
      - **`NIFTY` real 1m options (`2022–2026`, `n=675`, `roll_0dte=True`):** `ITM-1` 1-lot **`PF 1.09 (+₹70,927, DD ₹75,083)`** vs `ATM` `PF 1.08 (+₹52,960)`; 5-lot **`PF 1.12 (+₹462,636, DEV 22–24: 1.01 / TEST 25–26: 1.32)`**. **0DTE expiry (`n=145`):** `ITM-1 STEP_LOCK PF 1.36 (+₹70,582, DD ₹19,100; DEV 1.21 / TEST 1.69)`.
      - **`SENSEX` real 1m options (`2025–2026`, `n=219`, `roll_0dte=True`):** `ITM-1` 1-lot `STEP_LOCK` `PF 1.27 (+₹67,361, DD ₹32,665)`; **`BE_ONLY_EOD` (`BE@1R` -> `15:15`, NO step lock, flagged with EOD warning) `PF 1.33 (+₹82,563, DD ₹32,836)`**. `max 2/day` destroyed profit (`PF 1.00, −₹1,664`).
    - **`NIFTY` `R=0.20%` (`STEP_LOCK`, `max 1/day`):** `PF 1.09 → 1.12 (+₹76,739, DD ₹75k → ₹59k; 22–24: 1.06 / 25–26: 1.22)`. `max 2/day` dropped profit `−₹42k` (`PF 1.03`).
    - **Separate guarded copy (`nifty_5m_noise_area_g3` & `sensex_5m_noise_area_g3`, `[P1 HIGH]`, `use_g3=True`, running on `5m` bar closes):** Originals kept untouched on `5m` for side-by-side live comparison. Adds **`G1` (`< 12:30 IST`) + `G2` (`gap_aligned >= −0.15%`) + `G3` (`prev_day_range < 1.15%`)**, plus flag-only `⚠️ WEDNESDAY` warning (4/5 yrs red on `NIFTY`).
      - *Real 1m `ITM-1` (1 lot, `roll_0dte=True`, `5m` — passed 3/3 indices including unseen `BANKNIFTY`):* `NIFTY` (`2022–26`): `n=362, WR 39.8%, PF 1.42 (+₹142,210, DD ₹43,362)`; `SENSEX` (`2025–26`): `n=140, WR 43.6%, PF 1.73 (+₹101,665, DD ₹17,105)`; `BANKNIFTY` (`2024–26`, unseen): `n=108, WR 37.0%, PF 1.30 (+₹29,721, DD ₹26,617)`.
      - *Side-by-side `NIFTY` `0DTE ITM-1` alert note:* Keeps `roll_0dte=True` as tracked position, and on `NIFTY` expiry days (`exp == today`) also prints the live `0DTE ITM-1` quote (`Ask/LTP/Bid`, 1-lot cost) inside the alert (`NIFTY 0DTE n=145, PF 1.36, +₹70.6k, STEP_LOCK only`). `SENSEX` `0DTE` remains rolled only (`PF 0.84–0.88`).
      - *Why moved back from `3m` → `5m`:* `3m` failed on unseen `BANKNIFTY` (`PF 1.30 → 0.95, -₹5,026`) and `3m-only` fakeouts lost **`0 / 25` (`-₹45,458`)** across all 3 indices (`NIFTY 0/14, SENSEX 0/6, BANKNIFTY 0/5`), while median wait cost for `5m` was only `₹0–₹61`/trade.
      - *Why NO mid-trade early-exit rule added:* Tested 9 causal early-exit rules (`BAND_CLOSE_1/2`, `BAND_BAR1/2`, `TIME_30M/60M_RED`, `TIME_60M_LT05R`, `HALF_R_CLOSE_B2`, `OPP_BAR_BIG`) across all 3 indices; **9/9 lost combined `-₹57,130` to `-₹164,281`** by cutting winning retests early.
    - **MCX `DON10` & `GOLD DON20` (`gold_paper_trade.py`):** `skip_us=True` (`hour < 18:00 IST`) + `2.0× ATR1H` SL (`2yr 1H`): `GOLD DON10` `PF 1.20 → 1.45` (`+25.9% → +42.4%`, DD `12.8% → 10.6%`), `GOLD DON20` `PF 1.23 → 1.38` (DD `12.6% → 9.3%`), `SILVER DON10` `PF 1.12 → 1.17` (`2025: 0.88 → 1.00`). `SILVER DON20` stays `1.5× ATR` all-hrs (`PF 1.35`).
    - **Frozen `CORE-4` `LogReg` meta-labeling badge (`rv5`, `gk_vol`, `move_so_far`, `gap_aligned`, fit strictly on `2022–2024` DEV, pure math, FLAG-ONLY — live size stays strictly 1 lot max):**
      - *Expanding NIFTY walk-forward (`ITM-1`):* improved **4/4 unseen years** (`2023: 0.70 → 1.04`, `2024: 1.04 → 1.06`, `2025: 1.08 → 1.26`, `2026: 1.91 → 4.30`).
      - *Unseen `2025–2026` real 1m `ITM-1`:* `NIFTY CORE-4` **`AUC 0.641`** (`Flat 1: PF 1.29` → `Skip<30%: PF 1.55` → `Scaled 0..5 (5% step): PF 1.67, Ret/DD 6.17`); `SENSEX CORE-4` **`AUC 0.609`** (`Flat 1: PF 1.31` → `Skip<30%: PF 1.59` → `Scaled 0..5 (5% step): PF 1.63, Ret/DD 4.10`). Not applied to other `paper_trade.py` engines (weak/mixed `AUC 0.42–0.59`).
    - **Commodities (2yr 1H futures `2025–2026`, MCX `09:00–23:00 IST`):** `GOLD (GC=F)` `n=331, PF 1.20 (+15.0%)` | `SILVER (SI=F)` `n=338, PF 1.26 (+37.4%)` | `CRUDE (CL=F)` `n=348, PF 1.18 (+27.8%)` — all green in **both** `2025` and `2026`.
