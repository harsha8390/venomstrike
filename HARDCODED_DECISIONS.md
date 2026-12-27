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
- **Alert-priority re-tiering from REAL 1m option premiums (`2025–2026`, `roll_0dte=True`, alert labels ONLY)**
  - Downgraded to `[P3 LOW]`: `nifty_5m_pdh_break` (`Opt PF 0.91`, `-₹14.8k`), `nifty_5m_pivot_r1` (`0.93`, `-₹14.0k`), `nifty_15m_bb_squeeze` (`0.92`, `-₹4.4k`), `nifty_15m_or_low_sweep` (`0.90`, `-₹10.4k`), `sensex_15m_marubozu_hod` (`0.91`, `-₹6.5k`).
  - Kept `[P1 HIGH]`: `sensex_15m_order_block` (`1.25`, `+₹24.0k`), `sensex_15m_bb_squeeze_08r` (`1.15`, `60.6%` WR, green both yrs), `nifty_1h_cpr_trail` (`1.13`, `+₹29.9k`), `sensex_5m_pdh_break_08r` (`1.09`, `+₹10.7k`), `nifty_15m_nr7_orb` (`1.09`, `+₹2.2k`), `sensex_15m_orb_2bar` (`1.06`, `+₹18.1k`).
  - Zero strategy entry/exit logic was modified.
- **`OR45 / RV5` Auction-State badge (`paper_trade.py`) — flag only, NOT a hard block**
  - Computed once causally after `10:00 IST` (`09:15–09:59` 45m range ÷ prior-5-day avg `(H-L)/O` range `RV5`).
  - *Real 1m option premiums (`2025–2026`, `roll_0dte=True`, `1,507` trades):*
    - `NIFTY`: `NARROW (<0.45x)` `n=220, Opt WR 32.7%, PF 0.63 (25:0.77 / 26:0.40), -₹89,368` vs `WIDE (>=0.45x)` `n=504, Opt WR 42.9%, PF 1.13 (25:0.91 / 26:1.77), +₹76,876`.
    - `SENSEX`: `NARROW (<0.45x)` `n=221, Opt WR 43.9%, PF 0.83 (25:0.69 / 26:1.23), -₹33,608` vs `WIDE (>=0.45x)` `n=562, Opt WR 47.5%, PF 1.15 (25:1.10 / 26:1.28), +₹86,891`.
  - Won on `10/12` strategies individually; peak real option `MFE >= +30%` nearly doubled on `SENSEX` (`33.5%` vs `18.1%`).
- **`nifty_5m_iv_low_break_pe` & `sensex_5m_iv_low_break_pe` (`paper_trade.py`, `[P1 HIGH]`)**
  - Rules: causal rolling 20d `India VIX <= Q25`, `10:00–14:00 IST`, closed red 5m bar breaks below `OR45` low (`09:15–09:59`), SL = 4-bar high, TP = `2.0R`, 1 lot, `roll_0dte=True`.
  - *Real 1m option premiums (`2025–2026`, `roll_0dte=True`, monotonic plateau `Q20 > Q25 > Q30 > Q35 > Q50 > ALL`):*
    - Base `Q25 | 2.0R`: `NIFTY` `n=71, WR 40.8%, PF 1.27 (25:1.10/26:1.57), +₹16,848 (DD ₹10.5k)`; `SENSEX` `n=56, WR 46.4%, PF 1.35 (25:1.49/26:1.04), +₹16,795 (DD ₹8.7k)` — vs `ALL` without IV filter: **`-₹108,181` combined (`PF 0.71 / 0.82`)**.
    - Best copy variants (kept for prospective comparison): **`PE Q25 + WIDE OR45 | 2.0R`** (`NIFTY`: `n=48, WR 50.0%, PF 2.04, +₹37,193, DD ₹6.1k`; `SENSEX`: `n=42, WR 50.0%, PF 1.52, +₹16,156, DD ₹5.1k`) and **`SCALP PE Q25 | 1.2R`** (`NIFTY`: `n=71, WR 50.7%, PF 1.18, +₹9,666`; `SENSEX`: `n=56, WR 58.9%, PF 1.57, +₹20,943`).
