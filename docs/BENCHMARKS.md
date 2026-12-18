# Concurrency, Matchmaking & Rate-Limiting Benchmarks

All architectural benchmarks can be reproduced via:

```bash
# Run Experiments 2, 3, and 4A locally (Experiment 1 falls back unless BENCH_PG_DSN is set)
python scripts/benchmarks/architecture_experiments.py --json-out bench.json

# Run Experiments 1 and 4B against a real PostgreSQL 15 instance
BENCH_PG_DSN="postgresql://bench:bench@127.0.0.1:5432/bench" \
  python scripts/benchmarks/architecture_experiments.py --only 1
BENCH_PG_DSN="postgresql://bench:bench@127.0.0.1:5432/bench" \
  python scripts/benchmarks/architecture_experiments.py --only 4b
```

---

## 1. Flash-Crowd Signup Concurrency (`100` Concurrent Requests -> `16` Active Slots, 5 Trials)

### Methodology
Executes **5 repeated trials** of **100 concurrent players** submitting registration requests simultaneously for an event with `max_players = 16` against a live **PostgreSQL 15** (`asyncpg`, pool size `10`, matching Kubernetes `DB_POOL_SIZE=5 + DB_MAX_OVERFLOW=5`). Compares unlocked `READ COMMITTED` check-then-insert against transactional `SELECT ... FOR UPDATE` pessimistic row locking.

### Empirical Results (PostgreSQL 15 Loopback, 5 Trials)
| Metric | Unlocked `READ COMMITTED` | Pessimistic `SELECT ... FOR UPDATE` | Target / Invariant |
| :--- | :--- | :--- | :--- |
| **Concurrent Requests / Trial** | `100` | `100` | `100` |
| **Allocated `ACTIVE` Slots (Mean)** | `20.4` | `16.0` (**0 overbooked**) | Exactly `16` |
| **Overbooked Slots Across 5 Trials** | `+4.4` mean (`[0, 5, 6, 3, 8]`) | **`0` across all 5 trials** | Zero overbooking |
| **Allocated `RESERVE` Slots** | Nondeterministic | `84` (**strictly FIFO 5/5 trials**) | Strictly FIFO (`84`) |
| **Median Wall-Clock Time** | `211.39 ms` | `703.31 ms` | `< 1000 ms` |
| **Latency `p50` / `p95` / `p99`** | `131.66 ms` / — / `494.37 ms` | `357.48 ms` / `665.08 ms` / `697.49 ms` | Bounded serial queue on hot row |

---

## 2. Telegram Live-Message Coalescing (`TelegramRenderDebouncer`)

### Methodology
Exercises the real production `TelegramRenderDebouncer` (`cooldown_seconds = 3.2 s`) under a deterministic virtual monotonic clock across two traffic profiles: (A) an instantaneous **100-event flash burst** and (B) a **sustained 60-second stream** (`120` state mutations spaced `0.5 s` apart).

### Empirical Results
| Profile | Unthrottled (`20/min` cap) | `TelegramRenderDebouncer` (`cooldown=3.2s`) | Traffic Reduction |
| :--- | :--- | :--- | :--- |
| **Flash Burst (100 simultaneous triggers)** | `20` OK, **`80` failed (`HTTP 429`)** | `2` calls (leading + trailing), `98` coalesced, **`0` failed** | `-98.0%` |
| **Sustained 60 s Stream (`120` events @ `0.5 s`)** | `20` OK, **`100` failed (`HTTP 429`)** | `20` total calls (`max 19` in any 60 s window), `100` coalesced, **`0` failed** | `-83.3%` |

---

## 3. Team Balancer 4-Way Ablation & Exhaustive Enumeration Gap (`200` Synthetic 3-Team Rosters)

### Methodology
Evaluates four allocation variants on **200 deterministic 18-player rosters** (`seed = 20261218`, `m = 3` teams, `3 GK / 6 DEF / 6 MID / 3 FWD`) and compares against **exhaustive discrete enumeration over deduplicated role-partition sums** (`48,600` combinations per roster, minimizing sum-of-squares variance with gap tie-break) on the first `30` rosters.

### Empirical Results
| Strategy | Mean Rating Gap | Median Gap | Max Gap | Mean Variance (`_team_spread_sq`) | Notes |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **1. Bucket-Reset Serpentine** | `100.78` | `99.0` | `242` | `6594.0` | Resets snake order per role bucket |
| **2. Continuous Cross-Bucket Serpentine** | `51.69` | `53.0` | `161` | `1820.4` | Cross-bucket snake without `2-opt` |
| **3. Weakest-First Greedy Only** | `35.13` | `33.0` | `89` | `922.6` | Constructive phase without `2-opt` |
| **4. Weakest-First Greedy + `2-opt` (Production)** | **`7.21`** | **`6.0`** | **`30`** | **`45.2`** | **`-79.5%` true `2-opt` gain** (`p95 = 0.715 ms`) |
| **Exhaustive Exact Enumeration (30-roster subset)** | `0.90` | — | — | — | Exact time `14.45 ms`; `2-opt` gap `+7.0` ELO (`30% <= 3` pts) |

---

## 4A. Real Uvicorn HTTP Concurrency & Tail-Latency Curve (10 Repeated Trials / Level)

### Methodology
Spawns `uvicorn app.api.main:app` over loopback TCP and executes **10 repeated bursts per concurrency level** (`2,000`–`8,000` total requests per level after 100-req warm-up) against `GET /health/live`, reporting **median and IQR (`Q25..Q75`)**.

### Empirical Results
| Concurrency (`C`) | Success Rate | Median RPS (`IQR`) | `p50` (ms) | `p95` (ms) | `p99` (`IQR`) (ms) |
| :---: | :---: | :---: | :---: | :---: | :---: |
| `10` | `2000/2000` (`100%`) | `1447.1` (`1435.4..1453.7`) | `6.74` | `7.20` | `7.40` (`7.31..7.82`) |
| `25` | `2000/2000` (`100%`) | `1543.3` (`1536.6..1547.9`) | `15.74` | `16.58` | `16.93` (`16.76..17.31`) |
| `50` | `2000/2000` (`100%`) | `1592.5` (`1582.8..1599.9`) | `30.10` | `31.26` | `31.98` (`31.22..32.33`) |
| `100` | `4000/4000` (`100%`) | **`1621.2`** (`1539.9..1625.5`) | `59.83` | `61.86` | `62.84` (`61.89..71.69`) |
| `200` | `8000/8000` (`100%`) | `1197.2` (`1190.3..1564.4`) | `123.66` | `281.12` | **`282.96`** (`129.99..290.04`) |

---

## 4B. Real PostgreSQL 15 Pool-10 Read Concurrency Curve (`pool_size = 10`, 5 Trials / Level)

### Empirical Results
| Concurrency (`C`) | Pool Size | OK / Sent | Median RPS | `p50` (ms) | `p95` (ms) | `p99` (`IQR`) (ms) |
| :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `10` | `10` | `1000/1000` | `763.1` | `11.96` | `18.48` | `23.03` (`19.93..28.65`) |
| `25` | `10` | `1000/1000` | `791.4` | `30.27` | `40.58` | `45.52` (`42.86..47.53`) |
| `50` | `10` | `1000/1000` | `810.2` | `58.72` | `67.13` | `70.95` (`66.24..71.87`) |
| `100` | `10` | `1000/1000` | `826.0` | `108.63` | `121.52` | `125.29` (`118.34..126.24`) |
| `200` | `10` | `2000/2000` | `877.8` | `217.32` | `231.44` | `235.25` (`232.22..240.16`) |
