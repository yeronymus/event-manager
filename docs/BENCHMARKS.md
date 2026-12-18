# Concurrency, Matchmaking & Rate-Limiting Benchmarks

All architectural benchmarks can be reproduced via:

```bash
# Run Experiments 2, 3, and 4 locally (Experiment 1 falls back unless BENCH_PG_DSN is set)
python scripts/benchmarks/architecture_experiments.py --json-out bench.json

# Run Experiment 1 against a real PostgreSQL 15 instance
BENCH_PG_DSN="postgresql://bench:bench@127.0.0.1:5432/bench" \
  python scripts/benchmarks/architecture_experiments.py --only 1
```

---

## 1. Flash-Crowd Signup Concurrency (`100` Concurrent Requests -> `16` Active Slots)

### Methodology
Simulates **100 concurrent players** submitting registration requests simultaneously for an event with `max_players = 16` against a live **PostgreSQL 15** (`asyncpg`, pool size `10`, matching Kubernetes `DB_POOL_SIZE=5 + DB_MAX_OVERFLOW=5`). Compares unlocked `READ COMMITTED` check-then-insert against transactional `SELECT ... FOR UPDATE` pessimistic row locking.

### Empirical Results (PostgreSQL 15 Loopback)
| Metric | Unlocked `READ COMMITTED` | Pessimistic `SELECT ... FOR UPDATE` | Target / Invariant |
| :--- | :--- | :--- | :--- |
| **Concurrent Requests** | `100` | `100` | `100` |
| **Allocated `ACTIVE` Slots** | `20` (**+4 overbooked**) | `16` (**0 overbooked**) | Exactly `16` |
| **Allocated `RESERVE` Slots** | `80` (non-deterministic order) | `84` (**strictly FIFO verified**) | Strictly FIFO (`84`) |
| **Total Wall-Clock Time** | `512.85 ms` | `684.47 ms` | `< 1000 ms` |
| **Latency `p50` / `p95` / `p99`** | `420.74 ms` / — / `497.54 ms` | `356.70 ms` / `645.63 ms` / `672.43 ms` | Bounded serial queue on hot row |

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

## 3. Team Balancer 4-Way Ablation & Exact Optimality Gap (`200` Synthetic 3-Team Rosters)

### Methodology
Evaluates four allocation variants on **200 deterministic 18-player rosters** (`seed = 20261218`, `m = 3` teams, `3 GK / 6 DEF / 6 MID / 3 FWD`) and compares against an **exact discrete branch-and-bound optimum** on the first `30` rosters.

### Empirical Results
| Strategy | Mean Rating Gap | Median Gap | Max Gap | Mean Variance (`_team_spread_sq`) | Notes |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **1. Bucket-Reset Serpentine** | `100.78` | `99.0` | `242` | `6594.0` | Resets snake order per role bucket |
| **2. Continuous Cross-Bucket Serpentine** | `51.69` | `53.0` | `161` | `1820.4` | Cross-bucket snake without `2-opt` |
| **3. Weakest-First Greedy Only** | `35.13` | `33.0` | `89` | `922.6` | Constructive phase without `2-opt` |
| **4. Weakest-First Greedy + `2-opt` (Production)** | **`7.21`** | **`6.0`** | **`30`** | **`45.2`** | **`-79.5%` true `2-opt` gain** (`p95 = 0.701 ms`) |
| **Exact Global Optimum (30-roster subset)** | `0.90` | — | — | — | Exact time `5.76 ms`; `2-opt` gap `+7.0` ELO (`30% <= 3` pts) |

---

## 4. Real Uvicorn HTTP Concurrency & Tail-Latency Curve (5 Repeated Trials / Level)

### Methodology
Spawns `uvicorn app.api.main:app` over loopback TCP and executes **5 repeated bursts per concurrency level** (`1,000`–`4,000` total requests per level after warm-up) against `GET /health/live`, reporting mean `± 1σ` standard deviation.

### Empirical Results
| Concurrency (`C`) | Success Rate | Throughput (RPS) | `p50` (ms) | `p95` (ms) | `p99` (ms) |
| :---: | :---: | :---: | :---: | :---: | :---: |
| `10` | `1000/1000` (`100%`) | `1559.2 ± 429.9` | `5.58` | `6.08` | `33.40 ± 60.94` |
| `25` | `1000/1000` (`100%`) | `1781.0 ± 175.1` | `13.55` | `15.48` | `15.88 ± 4.25` |
| `50` | `1000/1000` (`100%`) | **`1949.4 ± 15.9`** | `24.84` | `25.99` | `26.13 ± 0.45` |
| `100` | `2000/2000` (`100%`) | `1735.2 ± 330.7` | `47.83` | `108.84` | `112.81 ± 81.14` |
| `200` | `4000/4000` (`100%`) | `1549.6 ± 298.8` | `96.65` | `266.50` | `271.73 ± 203.40` |
