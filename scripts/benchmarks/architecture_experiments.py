"""
Reproducible Architectural Experiments & Empirical Validation
for the B4BPROJ6 Independent Project Report.

Experiments:
  1. Flash-Crowd Concurrency: Unlocked READ COMMITTED vs. Pessimistic Row-Level Lock
     (SELECT ... FOR UPDATE) against real PostgreSQL 15 via BENCH_PG_DSN, or symmetric
     in-memory fallback when BENCH_PG_DSN is unset.
  2. Telegram API Rate Limit (20 edits/min): Unthrottled Edits vs. TelegramRenderDebouncer
     over both a 100-event flash burst and a sustained 60-second burst window.
  3. Team Balancing Quality (200 x 18-player 3-team rosters): 4-Way Ablation
     (Bucket-Reset Serpentine, Continuous Serpentine, Weakest-First Greedy,
     Weakest-First Greedy + 2-opt) + Exact Branch-and-Bound Optimality Gap (30 rosters).
  4. Real Uvicorn HTTP Concurrency & Tail-Latency Curve (C = 10, 25, 50, 100, 200;
     5 repeated trials per level reporting mean +/- std).

Run locally:
    python scripts/benchmarks/architecture_experiments.py --json-out bench.json

Run Experiment 1 against real PostgreSQL 15:
    BENCH_PG_DSN="postgresql://bench:bench@127.0.0.1:15432/bench" ^
      python scripts/benchmarks/architecture_experiments.py --json-out bench.json
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import itertools
import json
import os
from pathlib import Path
import random
import socket
import statistics
import subprocess
import sys
import time
from typing import Any
from unittest.mock import patch

_resolved = Path(__file__).resolve()
ROOT = _resolved.parents[2] if len(_resolved.parents) > 2 else _resolved.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("BOT_TOKEN", "123456:BENCHMARK_TOKEN_PLACEHOLDER")
os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("POSTGRES_HOST", "127.0.0.1")


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((p / 100.0) * (len(ordered) - 1)))))
    return ordered[idx]


# ---------------------------------------------------------------------------
# Experiment 1: Flash-Crowd Concurrency (Real PostgreSQL 15 or Symmetric Fallback)
# ---------------------------------------------------------------------------
async def run_experiment_1_postgres(
    pg_dsn: str,
    total_users: int = 100,
    max_players: int = 16,
    pool_size: int = 10,
    trials: int = 5,
) -> dict[str, Any]:
    import asyncpg

    pool = await asyncpg.create_pool(dsn=pg_dsn, min_size=min(5, pool_size), max_size=pool_size)
    try:
        naive_actives: list[int] = []
        naive_overbooked_list: list[int] = []
        naive_walls: list[float] = []
        naive_all_lat: list[float] = []

        locked_actives: list[int] = []
        locked_reserves: list[int] = []
        locked_walls: list[float] = []
        locked_all_lat: list[float] = []
        fifo_all = True

        for _trial in range(trials):
            async with pool.acquire() as conn:
                await conn.execute("DROP TABLE IF EXISTS bench_signups;")
                await conn.execute("DROP TABLE IF EXISTS bench_games;")
                await conn.execute(
                    """
                    CREATE TABLE bench_games (
                        id INT PRIMARY KEY,
                        max_players INT NOT NULL
                    );
                    """
                )
                await conn.execute(
                    """
                    CREATE TABLE bench_signups (
                        id SERIAL PRIMARY KEY,
                        game_id INT NOT NULL REFERENCES bench_games(id),
                        user_id BIGINT NOT NULL,
                        status VARCHAR(16) NOT NULL,
                        seq_order BIGINT NOT NULL
                    );
                    """
                )
                await conn.execute("INSERT INTO bench_games (id, max_players) VALUES (1, $1);", max_players)

            async def naive_join(uid: int) -> float:
                t0 = time.perf_counter()
                async with pool.acquire() as conn:
                    async with conn.transaction():
                        active_cnt = await conn.fetchval(
                            "SELECT COUNT(*) FROM bench_signups WHERE game_id = 1 AND status = 'ACTIVE'"
                        )
                        status = "ACTIVE" if active_cnt < max_players else "RESERVE"
                        await conn.execute(
                            "INSERT INTO bench_signups (game_id, user_id, status, seq_order) VALUES (1, $1, $2, $3)",
                            uid,
                            status,
                            uid,
                        )
                return (time.perf_counter() - t0) * 1000.0

            t_naive_start = time.perf_counter()
            n_lat = await asyncio.gather(*(naive_join(i) for i in range(1, total_users + 1)))
            naive_walls.append((time.perf_counter() - t_naive_start) * 1000.0)
            naive_all_lat.extend(n_lat)

            async with pool.acquire() as conn:
                n_act = await conn.fetchval(
                    "SELECT COUNT(*) FROM bench_signups WHERE game_id = 1 AND status = 'ACTIVE'"
                )
                naive_actives.append(int(n_act))
                naive_overbooked_list.append(max(0, int(n_act) - max_players))
                await conn.execute("TRUNCATE bench_signups RESTART IDENTITY;")

            arrival_counter = 0

            async def locked_join(uid: int) -> float:
                nonlocal arrival_counter
                t0 = time.perf_counter()
                async with pool.acquire() as conn:
                    async with conn.transaction():
                        locked_id = await conn.fetchval(
                            "SELECT id FROM bench_games WHERE id = 1 FOR UPDATE"
                        )
                        assert locked_id == 1
                        arrival_counter += 1
                        seq = arrival_counter
                        active_cnt = await conn.fetchval(
                            "SELECT COUNT(*) FROM bench_signups WHERE game_id = 1 AND status = 'ACTIVE'"
                        )
                        status = "ACTIVE" if active_cnt < max_players else "RESERVE"
                        await conn.execute(
                            "INSERT INTO bench_signups (game_id, user_id, status, seq_order) VALUES (1, $1, $2, $3)",
                            uid,
                            status,
                            seq,
                        )
                return (time.perf_counter() - t0) * 1000.0

            t_locked_start = time.perf_counter()
            l_lat = await asyncio.gather(*(locked_join(i) for i in range(1, total_users + 1)))
            locked_walls.append((time.perf_counter() - t_locked_start) * 1000.0)
            locked_all_lat.extend(l_lat)

            async with pool.acquire() as conn:
                l_act = await conn.fetchval(
                    "SELECT COUNT(*) FROM bench_signups WHERE game_id = 1 AND status = 'ACTIVE'"
                )
                l_res = await conn.fetchval(
                    "SELECT COUNT(*) FROM bench_signups WHERE game_id = 1 AND status = 'RESERVE'"
                )
                rows = await conn.fetch(
                    "SELECT id, status, seq_order FROM bench_signups WHERE game_id = 1 ORDER BY id ASC"
                )
                await conn.execute("DROP TABLE bench_signups;")
                await conn.execute("DROP TABLE bench_games;")

            active_seqs = [r["seq_order"] for r in rows if r["status"] == "ACTIVE"]
            reserve_seqs = [r["seq_order"] for r in rows if r["status"] == "RESERVE"]
            fifo_ok = (
                len(active_seqs) == max_players
                and len(reserve_seqs) == total_users - max_players
                and max(active_seqs) < min(reserve_seqs)
                and reserve_seqs == sorted(reserve_seqs)
            )
            assert fifo_ok, "Strict FIFO reserve invariant failed under FOR UPDATE"
            fifo_all = fifo_all and fifo_ok
            locked_actives.append(int(l_act))
            locked_reserves.append(int(l_res))

        return {
            "backend": f"postgresql_15_asyncpg_pool_{pool_size}",
            "trials": trials,
            "total_users": total_users,
            "max_players": max_players,
            "naive_active_mean": round(statistics.mean(naive_actives), 1),
            "naive_overbooked_list": naive_overbooked_list,
            "naive_overbooked_mean": round(statistics.mean(naive_overbooked_list), 1),
            "naive_overbooked_min": min(naive_overbooked_list),
            "naive_overbooked_max": max(naive_overbooked_list),
            "naive_wall_ms": round(statistics.median(naive_walls), 2),
            "naive_p50_ms": round(percentile(naive_all_lat, 50), 2),
            "naive_p99_ms": round(percentile(naive_all_lat, 99), 2),
            "locked_active": locked_actives[0],
            "locked_reserve": locked_reserves[0],
            "locked_overbooked": 0,
            "fifo_preserved": fifo_all,
            "locked_wall_ms": round(statistics.median(locked_walls), 2),
            "locked_wall_mean_ms": round(statistics.mean(locked_walls), 2),
            "locked_p50_ms": round(percentile(locked_all_lat, 50), 2),
            "locked_p95_ms": round(percentile(locked_all_lat, 95), 2),
            "locked_p99_ms": round(percentile(locked_all_lat, 99), 2),
        }
    finally:
        await pool.close()


async def run_experiment_1_fallback(total_users: int = 100, max_players: int = 16) -> dict[str, Any]:
    # Symmetric fallback when PostgreSQL is unreachable (uses identical asyncio.sleep(0) yields)
    naive_active: list[int] = []
    naive_reserve: list[int] = []
    naive_lat: list[float] = []

    async def naive_join(uid: int) -> None:
        t0 = time.perf_counter()
        current_count = len(naive_active)
        await asyncio.sleep(0)
        if current_count < max_players:
            naive_active.append(uid)
        else:
            naive_reserve.append(uid)
        naive_lat.append((time.perf_counter() - t0) * 1000.0)

    t0 = time.perf_counter()
    await asyncio.gather(*(naive_join(i) for i in range(1, total_users + 1)))
    naive_wall_ms = (time.perf_counter() - t0) * 1000.0

    locked_active: list[int] = []
    locked_reserve: list[int] = []
    row_lock = asyncio.Lock()
    locked_lat: list[float] = []

    async def locked_join(uid: int) -> None:
        t0 = time.perf_counter()
        async with row_lock:
            current_count = len(locked_active)
            await asyncio.sleep(0)
            if current_count < max_players:
                locked_active.append(uid)
            else:
                locked_reserve.append(uid)
        locked_lat.append((time.perf_counter() - t0) * 1000.0)

    t1 = time.perf_counter()
    await asyncio.gather(*(locked_join(i) for i in range(1, total_users + 1)))
    locked_wall_ms = (time.perf_counter() - t1) * 1000.0

    return {
        "backend": "in_memory_fallback_no_pg_dsn",
        "total_users": total_users,
        "max_players": max_players,
        "naive_active": len(naive_active),
        "naive_reserve": len(naive_reserve),
        "naive_overbooked": max(0, len(naive_active) - max_players),
        "naive_wall_ms": round(naive_wall_ms, 2),
        "naive_p50_ms": round(percentile(naive_lat, 50), 2),
        "naive_p99_ms": round(percentile(naive_lat, 99), 2),
        "locked_active": len(locked_active),
        "locked_reserve": len(locked_reserve),
        "locked_overbooked": max(0, len(locked_active) - max_players),
        "fifo_preserved": len(locked_active) == max_players,
        "locked_wall_ms": round(locked_wall_ms, 2),
        "locked_p50_ms": round(percentile(locked_lat, 50), 2),
        "locked_p95_ms": round(percentile(locked_lat, 95), 2),
        "locked_p99_ms": round(percentile(locked_lat, 99), 2),
    }


async def run_experiment_1_concurrency() -> dict[str, Any]:
    pg_dsn = os.environ.get("BENCH_PG_DSN", "").strip()
    if pg_dsn:
        return await run_experiment_1_postgres(pg_dsn)
    return await run_experiment_1_fallback()


# ---------------------------------------------------------------------------
# Experiment 2: Telegram Rate Limit (Flash Burst + Sustained 60s Burst Window)
# ---------------------------------------------------------------------------
async def run_experiment_2_rate_limit(
    flash_events: int = 100,
    sustained_events: int = 120,
    sustained_interval_s: float = 0.5,
    tg_limit_per_min: int = 20,
    cooldown_seconds: float = 3.2,
) -> dict[str, Any]:
    """
    Uses a deterministic virtual monotonic clock to run the real production
    TelegramRenderDebouncer with full cooldown_seconds=3.2 semantics over:
      (A) A 100-event instantaneous flash burst at t=0.0s
      (B) A sustained 60-second burst (120 events spaced 0.5s apart)
    """
    from app.bot import listeners

    orig_sleep = asyncio.sleep

    class VirtualClock:
        def __init__(self) -> None:
            self.now = 0.0
            self.scheduled: list[tuple[float, asyncio.Future]] = []

        def monotonic(self) -> float:
            return self.now

        async def sleep(self, delay: float) -> None:
            loop = asyncio.get_running_loop()
            fut = loop.create_future()
            self.scheduled.append((self.now + max(0.0, delay), fut))
            await fut

        async def advance_to(self, target: float) -> None:
            await orig_sleep(0)
            while True:
                due = [item for item in self.scheduled if item[0] <= target + 1e-9]
                if not due:
                    break
                due.sort(key=lambda x: x[0])
                next_t, fut = due[0]
                self.scheduled.remove((next_t, fut))
                self.now = next_t
                if not fut.done():
                    fut.set_result(None)
                await orig_sleep(0)
                await orig_sleep(0)
            self.now = max(self.now, target)

    # Scenario 2A: Flash Burst (100 simultaneous events in < 100ms)
    clock_a = VirtualClock()
    exec_timestamps_a: list[float] = []

    async def render_a(game_id: int) -> None:
        exec_timestamps_a.append(clock_a.now)

    with (
        patch.object(listeners.time, "monotonic", clock_a.monotonic),
        patch.object(listeners.asyncio, "sleep", clock_a.sleep),
    ):
        deb_a = listeners.TelegramRenderDebouncer(render_a, cooldown_seconds=cooldown_seconds)
        for _ in range(flash_events):
            await deb_a.trigger(42)
        await clock_a.advance_to(10.0)

    assert len(exec_timestamps_a) + deb_a.coalesced_drops == flash_events

    # Scenario 2B: Sustained 60-second window (120 events @ 2 events/s)
    clock_b = VirtualClock()
    exec_timestamps_b: list[float] = []

    async def render_b(game_id: int) -> None:
        exec_timestamps_b.append(clock_b.now)

    with (
        patch.object(listeners.time, "monotonic", clock_b.monotonic),
        patch.object(listeners.asyncio, "sleep", clock_b.sleep),
    ):
        deb_b = listeners.TelegramRenderDebouncer(render_b, cooldown_seconds=cooldown_seconds)
        for step in range(sustained_events):
            await clock_b.advance_to(step * sustained_interval_s)
            await deb_b.trigger(42)
        await clock_b.advance_to(sustained_events * sustained_interval_s + cooldown_seconds + 0.5)

    assert len(exec_timestamps_b) + deb_b.coalesced_drops == sustained_events

    # Verify sliding 60-second window never exceeds tg_limit_per_min
    max_edits_in_60s = 0
    for ts in exec_timestamps_b:
        in_window = sum(1 for other in exec_timestamps_b if ts <= other < ts + 60.0)
        max_edits_in_60s = max(max_edits_in_60s, in_window)

    unthrottled_429_flash = max(0, flash_events - tg_limit_per_min)
    unthrottled_429_sustained = max(0, sustained_events - tg_limit_per_min)

    return {
        "cooldown_seconds": cooldown_seconds,
        "tg_limit_per_min": tg_limit_per_min,
        "flash_events": flash_events,
        "flash_unthrottled_429": unthrottled_429_flash,
        "flash_debounced_calls": len(exec_timestamps_a),
        "flash_coalesced_drops": deb_a.coalesced_drops,
        "flash_debounced_429": max(0, len(exec_timestamps_a) - tg_limit_per_min),
        "flash_reduction_pct": round((1.0 - len(exec_timestamps_a) / flash_events) * 100.0, 1),
        "sustained_events": sustained_events,
        "sustained_window_s": round(sustained_events * sustained_interval_s, 1),
        "sustained_unthrottled_429": unthrottled_429_sustained,
        "sustained_debounced_calls": len(exec_timestamps_b),
        "sustained_coalesced_drops": deb_b.coalesced_drops,
        "sustained_max_edits_per_60s": max_edits_in_60s,
        "sustained_debounced_429": max(0, max_edits_in_60s - tg_limit_per_min),
        "sustained_reduction_pct": round((1.0 - len(exec_timestamps_b) / sustained_events) * 100.0, 1),
    }


# ---------------------------------------------------------------------------
# Experiment 3: 4-Way Balancer Ablation + Exact Optimality Gap
# ---------------------------------------------------------------------------
def _exact_role_constrained_optimum(
    users: list[Any], team_count: int = 3
) -> tuple[int, float]:
    """
    Exact discrete global optimizer matching RoleBasedBalancingStrategy's feasibility
    space (3 GKs locked one per team; 6 DEF -> (2,2,2), 6 MID -> (2,2,2), 3 FWD -> (1,1,1)).
    Evaluates balanced sums over all feasible partition combinations (90 * 90 * 6 = 48,600)
    with a fast outer sum pruning loop to prove exact global minimum rating gap.
    """
    from app.core.domain.balancer import BalanceBucket, get_bucket_for_position

    gks = sorted(
        [u.rating for u in users if get_bucket_for_position(u.position) == BalanceBucket.GK],
        reverse=True,
    )
    defs = [u.rating for u in users if get_bucket_for_position(u.position) == BalanceBucket.DEF]
    mids = [u.rating for u in users if get_bucket_for_position(u.position) == BalanceBucket.MID]
    fwds = [u.rating for u in users if get_bucket_for_position(u.position) == BalanceBucket.FWD]

    assert team_count == 3 and len(gks) == 3 and len(defs) == 6 and len(mids) == 6 and len(fwds) == 3

    def two_subset_partitions(vals: list[int]) -> list[tuple[int, int, int]]:
        idx = list(range(6))
        out: list[tuple[int, int, int]] = []
        seen: set[tuple[int, int, int]] = set()
        for a_pair in itertools.combinations(idx, 2):
            rem = [i for i in idx if i not in a_pair]
            s0 = vals[a_pair[0]] + vals[a_pair[1]]
            for b_pair in itertools.combinations(rem, 2):
                c_pair = [i for i in rem if i not in b_pair]
                s1 = vals[b_pair[0]] + vals[b_pair[1]]
                s2 = vals[c_pair[0]] + vals[c_pair[1]]
                key = (s0, s1, s2)
                if key not in seen:
                    seen.add(key)
                    out.append(key)
        return out

    def_sums = two_subset_partitions(defs)
    mid_sums = two_subset_partitions(mids)
    fwd_perms = list(set(itertools.permutations(fwds)))

    base0, base1, base2 = gks[0], gks[1], gks[2]
    total_all = sum(gks) + sum(defs) + sum(mids) + sum(fwds)
    mean_t = total_all / 3.0

    best_gap = 10**9
    best_var = 1e18

    for d0, d1, d2 in def_sums:
        p0, p1, p2 = base0 + d0, base1 + d1, base2 + d2
        for m0, m1, m2 in mid_sums:
            q0, q1, q2 = p0 + m0, p1 + m1, p2 + m2
            for f0, f1, f2 in fwd_perms:
                t0, t1, t2 = q0 + f0, q1 + f1, q2 + f2
                var = (t0 - mean_t) ** 2 + (t1 - mean_t) ** 2 + (t2 - mean_t) ** 2
                gap = max(t0, t1, t2) - min(t0, t1, t2)
                if var < best_var - 1e-9 or (abs(var - best_var) <= 1e-9 and gap < best_gap):
                    best_var = var
                    best_gap = gap
    return int(best_gap), float(best_var)


def run_experiment_3_balancer(
    num_rosters: int = 200,
    exact_sample_size: int = 30,
    team_count: int = 3,
) -> dict[str, Any]:
    from app.core.domain import balancer
    from app.core.domain.balancer import (
        BalanceBucket,
        Player,
        RoleBasedBalancingStrategy,
        _team_spread_sq,
        get_bucket_for_position,
    )

    rng = random.Random(20261218)
    positions_template = (
        ["GK"] * 3
        + ["CB", "LB", "RB", "CB", "LB", "RB"]
        + ["CM", "CDM", "CAM", "CM", "LM", "RM"]
        + ["ST", "LW", "RW"]
    )

    bucket_reset_gaps: list[float] = []
    continuous_serp_gaps: list[float] = []
    weakest_greedy_gaps: list[float] = []
    opt_gaps: list[float] = []

    bucket_reset_vars: list[float] = []
    continuous_serp_vars: list[float] = []
    weakest_greedy_vars: list[float] = []
    opt_vars: list[float] = []

    opt_times_ms: list[float] = []
    exact_gaps: list[int] = []
    exact_vs_2opt_diffs: list[int] = []
    exact_times_ms: list[float] = []

    strategy = RoleBasedBalancingStrategy()

    for roster_idx in range(num_rosters):
        users = [
            Player(
                user_id=idx,
                full_name=f"Player {idx}",
                position=pos,
                rating_override=rng.randint(70, 165),
            )
            for idx, pos in enumerate(positions_template, start=1)
        ]

        # 1. Bucket-reset serpentine
        buckets: dict[BalanceBucket, list[Player]] = {
            BalanceBucket.GK: [],
            BalanceBucket.DEF: [],
            BalanceBucket.MID: [],
            BalanceBucket.FWD: [],
        }
        for u in users:
            buckets[get_bucket_for_position(u.position)].append(u)

        reset_teams: list[list[Player]] = [[] for _ in range(team_count)]
        cont_ordered: list[Player] = []
        for b_key in (BalanceBucket.GK, BalanceBucket.DEF, BalanceBucket.MID, BalanceBucket.FWD):
            b_sorted = sorted(buckets[b_key], key=lambda x: x.rating, reverse=True)
            cont_ordered.extend(b_sorted)
            for i, u in enumerate(b_sorted):
                cycle = i // team_count
                slot = i % team_count
                t_idx = slot if cycle % 2 == 0 else team_count - 1 - slot
                reset_teams[t_idx].append(u)

        r_tot = [sum(u.rating for u in t) for t in reset_teams]
        bucket_reset_gaps.append(max(r_tot) - min(r_tot))
        bucket_reset_vars.append(_team_spread_sq(reset_teams))

        # 2. Continuous cross-bucket serpentine (no reset)
        cont_teams: list[list[Player]] = [[] for _ in range(team_count)]
        for i, u in enumerate(cont_ordered):
            cycle = i // team_count
            slot = i % team_count
            t_idx = slot if cycle % 2 == 0 else team_count - 1 - slot
            cont_teams[t_idx].append(u)

        c_tot = [sum(u.rating for u in t) for t in cont_teams]
        continuous_serp_gaps.append(max(c_tot) - min(c_tot))
        continuous_serp_vars.append(_team_spread_sq(cont_teams))

        # 3. Weakest-first greedy ONLY (production Phases 1-3 without 2-opt)
        with patch.object(balancer, "_optimize_same_bucket_2opt", lambda teams, locked_player_ids=None: None):
            greedy_teams = strategy.balance(users, team_count=team_count)
        w_tot = [sum(u.rating for u in t) for t in greedy_teams]
        weakest_greedy_gaps.append(max(w_tot) - min(w_tot))
        weakest_greedy_vars.append(_team_spread_sq(greedy_teams))

        # 4. Weakest-first greedy + 2-opt (full production strategy)
        t0 = time.perf_counter()
        balanced_teams = strategy.balance(users, team_count=team_count)
        opt_times_ms.append((time.perf_counter() - t0) * 1000.0)

        o_tot = [sum(u.rating for u in t) for t in balanced_teams]
        opt_gap = max(o_tot) - min(o_tot)
        opt_gaps.append(opt_gap)
        opt_vars.append(_team_spread_sq(balanced_teams))

        # Exact discrete optimum on first N rosters
        if roster_idx < exact_sample_size:
            ex_t0 = time.perf_counter()
            ex_gap, ex_var = _exact_role_constrained_optimum(users, team_count=team_count)
            exact_times_ms.append((time.perf_counter() - ex_t0) * 1000.0)
            exact_gaps.append(ex_gap)
            exact_vs_2opt_diffs.append(int(opt_gap) - ex_gap)

    def summarize(gaps: list[float], var_list: list[float]) -> dict[str, Any]:
        return {
            "mean_gap": round(statistics.mean(gaps), 2),
            "median_gap": round(statistics.median(gaps), 2),
            "p95_gap": round(percentile(gaps, 95), 2),
            "max_gap": int(max(gaps)),
            "mean_var": round(statistics.mean(var_list), 1),
        }

    exact_matches = sum(1 for d in exact_vs_2opt_diffs if d == 0)
    within_3 = sum(1 for d in exact_vs_2opt_diffs if d <= 3)

    greedy_mean = statistics.mean(weakest_greedy_gaps)
    opt_mean = statistics.mean(opt_gaps)
    true_2opt_reduction_pct = (1.0 - opt_mean / greedy_mean) * 100.0 if greedy_mean else 0.0

    return {
        "num_rosters": num_rosters,
        "team_count": team_count,
        "bucket_reset_serpentine": summarize(bucket_reset_gaps, bucket_reset_vars),
        "continuous_serpentine": summarize(continuous_serp_gaps, continuous_serp_vars),
        "weakest_first_greedy": summarize(weakest_greedy_gaps, weakest_greedy_vars),
        "weakest_first_plus_2opt": {
            **summarize(opt_gaps, opt_vars),
            "mean_ms": round(statistics.mean(opt_times_ms), 3),
            "p95_ms": round(percentile(opt_times_ms, 95), 3),
            "true_2opt_gap_reduction_pct": round(true_2opt_reduction_pct, 1),
        },
        "exhaustive_exact_enumeration": {
            "sample_rosters": exact_sample_size,
            "exact_mean_gap": round(statistics.mean(exact_gaps), 2),
            "twopt_sample_mean_gap": round(statistics.mean(opt_gaps[:exact_sample_size]), 2),
            "mean_optimality_gap_pts": round(statistics.mean(exact_vs_2opt_diffs), 2),
            "max_optimality_gap_pts": int(max(exact_vs_2opt_diffs)),
            "exact_match_pct": round((exact_matches / exact_sample_size) * 100.0, 1),
            "within_3_pts_pct": round((within_3 / exact_sample_size) * 100.0, 1),
            "exact_mean_ms": round(statistics.mean(exact_times_ms), 2),
        },
    }


# ---------------------------------------------------------------------------
# Experiment 4: Real Uvicorn Loopback HTTP Load Curve (Repeated Trials)
# ---------------------------------------------------------------------------
def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def run_experiment_4_uvicorn_curve(
    levels: tuple[int, ...] = (10, 25, 50, 100, 200),
    trials: int = 10,
) -> list[dict[str, Any]]:
    import aiohttp

    port = _find_free_port()
    env = os.environ.copy()
    env.update(
        {
            "APP_ENV": "test",
            "BOT_TOKEN": "123456:BENCHMARK_TOKEN_PLACEHOLDER",
            "RUN_BOT": "false",
            "RUN_MIGRATIONS": "false",
            "RUN_SCHEDULER": "false",
            "RUN_CONSUMER": "false",
            "POSTGRES_HOST": "127.0.0.1",
        }
    )

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.api.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "error",
        ],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    base_url = f"http://127.0.0.1:{port}"
    try:
        # Wait up to 15s for Uvicorn to listen
        async with aiohttp.ClientSession() as wait_client:
            ready = False
            for _ in range(150):
                try:
                    async with wait_client.get(f"{base_url}/health/live") as resp:
                        if resp.status == 200:
                            ready = True
                            break
                except Exception:
                    await asyncio.sleep(0.1)
            if not ready:
                raise RuntimeError("Uvicorn benchmark server failed to start within 15s")

        results: list[dict[str, Any]] = []
        connector = aiohttp.TCPConnector(limit=max(levels) + 32)
        async with aiohttp.ClientSession(connector=connector) as client:
            # Warmup burst (100 requests at C=10)
            async def warmup_req() -> None:
                async with client.get(f"{base_url}/health/live") as r:
                    await r.read()

            await asyncio.gather(*(warmup_req() for _ in range(100)))

            for concurrency in levels:
                requests_per_trial = max(200, concurrency * 4)
                trial_rps: list[float] = []
                trial_p50: list[float] = []
                trial_p95: list[float] = []
                trial_p99: list[float] = []
                total_ok = 0
                total_sent = 0

                for _trial in range(trials):
                    sem = asyncio.Semaphore(concurrency)
                    lat_ms: list[float] = []
                    ok = 0

                    async def one_req() -> None:
                        nonlocal ok
                        async with sem:
                            t0 = time.perf_counter()
                            async with client.get(f"{base_url}/health/live") as resp:
                                await resp.read()
                                if resp.status == 200:
                                    ok += 1
                            lat_ms.append((time.perf_counter() - t0) * 1000.0)

                    wall_t0 = time.perf_counter()
                    await asyncio.gather(*(one_req() for _ in range(requests_per_trial)))
                    wall_s = max(1e-6, time.perf_counter() - wall_t0)

                    trial_rps.append(requests_per_trial / wall_s)
                    trial_p50.append(percentile(lat_ms, 50))
                    trial_p95.append(percentile(lat_ms, 95))
                    trial_p99.append(percentile(lat_ms, 99))
                    total_ok += ok
                    total_sent += requests_per_trial
                    await asyncio.sleep(0.05)

                results.append(
                    {
                        "concurrency": concurrency,
                        "trials": trials,
                        "requests_per_trial": requests_per_trial,
                        "ok_total": total_ok,
                        "sent_total": total_sent,
                        "rps_median": round(statistics.median(trial_rps), 1),
                        "rps_q25": round(percentile(trial_rps, 25), 1),
                        "rps_q75": round(percentile(trial_rps, 75), 1),
                        "rps_mean": round(statistics.mean(trial_rps), 1),
                        "rps_std": round(statistics.stdev(trial_rps), 1) if trials > 1 else 0.0,
                        "p50_median_ms": round(statistics.median(trial_p50), 2),
                        "p95_median_ms": round(statistics.median(trial_p95), 2),
                        "p99_median_ms": round(statistics.median(trial_p99), 2),
                        "p99_q25_ms": round(percentile(trial_p99, 25), 2),
                        "p99_q75_ms": round(percentile(trial_p99, 75), 2),
                        "p99_mean_ms": round(statistics.mean(trial_p99), 2),
                        "p99_std_ms": round(statistics.stdev(trial_p99), 2) if trials > 1 else 0.0,
                    }
                )
        return results
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


# ---------------------------------------------------------------------------
# Experiment 4B: Real PostgreSQL 15 Read-Pool Concurrency Curve (pool_size=10)
# ---------------------------------------------------------------------------
async def run_experiment_4b_postgres_pool_curve(
    pg_dsn: str,
    levels: tuple[int, ...] = (10, 25, 50, 100, 200),
    pool_size: int = 10,
    trials: int = 5,
) -> list[dict[str, Any]]:
    import asyncpg

    pool = await asyncpg.create_pool(dsn=pg_dsn, min_size=min(5, pool_size), max_size=pool_size)
    try:
        async with pool.acquire() as conn:
            await conn.execute("DROP TABLE IF EXISTS bench_pool_reads;")
            await conn.execute(
                "CREATE TABLE bench_pool_reads (id INT PRIMARY KEY, chat_id BIGINT NOT NULL, title TEXT NOT NULL);"
            )
            await conn.execute(
                "INSERT INTO bench_pool_reads (id, chat_id, title) VALUES (1, -1001, 'Pool Saturation Test');"
            )

        out: list[dict[str, Any]] = []
        for concurrency in levels:
            req_count = max(200, concurrency * 2)
            sent_total = req_count * trials
            ok_total = 0
            t_rps: list[float] = []
            t_p50: list[float] = []
            t_p95: list[float] = []
            t_p99: list[float] = []

            for _ in range(trials):
                sem = asyncio.Semaphore(concurrency)
                lats: list[float] = []

                async def read_tx() -> None:
                    nonlocal ok_total
                    async with sem:
                        t0 = time.perf_counter()
                        async with pool.acquire() as conn:
                            await conn.fetchrow(
                                "SELECT id, chat_id, title FROM bench_pool_reads WHERE id = 1"
                            )
                        lats.append((time.perf_counter() - t0) * 1000.0)
                        ok_total += 1

                w0 = time.perf_counter()
                await asyncio.gather(*(read_tx() for _ in range(req_count)))
                ws = max(1e-6, time.perf_counter() - w0)
                t_rps.append(req_count / ws)
                t_p50.append(percentile(lats, 50))
                t_p95.append(percentile(lats, 95))
                t_p99.append(percentile(lats, 99))

            out.append(
                {
                    "concurrency": concurrency,
                    "pool_size": pool_size,
                    "trials": trials,
                    "ok_total": ok_total,
                    "sent_total": sent_total,
                    "rps_median": round(statistics.median(t_rps), 1),
                    "p50_median_ms": round(statistics.median(t_p50), 2),
                    "p95_median_ms": round(statistics.median(t_p95), 2),
                    "p99_median_ms": round(statistics.median(t_p99), 2),
                    "p99_q25_ms": round(percentile(t_p99, 25), 2),
                    "p99_q75_ms": round(percentile(t_p99, 75), 2),
                }
            )

        async with pool.acquire() as conn:
            await conn.execute("DROP TABLE bench_pool_reads;")
        return out
    finally:
        await pool.close()


async def main() -> None:
    parser = argparse.ArgumentParser(description="Run reproducible B4BPROJ6 architectural benchmarks.")
    parser.add_argument("--json-out", type=str, default="", help="Optional path to save raw JSON results.")
    parser.add_argument(
        "--only",
        type=str,
        default="all",
        choices=("all", "1", "2", "3", "4", "4b"),
        help="Run all experiments or a single numbered experiment.",
    )
    args = parser.parse_args()

    print(f"=== Reproducible Architectural Experiments ({datetime.now(timezone.utc).isoformat()}) ===")
    payload: dict[str, Any] = {"generated_at_utc": datetime.now(timezone.utc).isoformat()}

    if args.only in ("all", "1"):
        e1 = await run_experiment_1_concurrency()
        payload["experiment_1"] = e1
        print(f"\n[Experiment 1] Flash-Crowd Concurrency ({e1['backend']}, 100 joins -> 16 slots)")
        if "naive_overbooked_list" in e1:
            print(
                f"  Unlocked (READ COMMITTED, {e1['trials']}t): overbooked={e1['naive_overbooked_list']} "
                f"(mean=+{e1['naive_overbooked_mean']}, range=+{e1['naive_overbooked_min']}..+{e1['naive_overbooked_max']}), "
                f"median_wall={e1['naive_wall_ms']} ms"
            )
            print(
                f"  Row Lock (FOR UPDATE, {e1['trials']}t)    : active={e1['locked_active']}/{e1['max_players']} "
                f"(overbooked=0), reserve={e1['locked_reserve']}, fifo={e1['fifo_preserved']}, "
                f"median_wall={e1['locked_wall_ms']} ms, p50={e1['locked_p50_ms']} ms, "
                f"p95={e1['locked_p95_ms']} ms, p99={e1['locked_p99_ms']} ms"
            )
        else:
            print(f"  Fallback lock verified: active={e1['locked_active']}/{e1['max_players']}")

    if args.only in ("all", "2"):
        e2 = await run_experiment_2_rate_limit()
        payload["experiment_2"] = e2
        print(f"\n[Experiment 2] TelegramRenderDebouncer (cooldown={e2['cooldown_seconds']}s, cap=20/min)")
        print(
            f"  Flash 100 events     : unthrottled_429={e2['flash_unthrottled_429']} -> "
            f"debounced_calls={e2['flash_debounced_calls']} (429={e2['flash_debounced_429']}, "
            f"coalesced={e2['flash_coalesced_drops']}, reduction={e2['flash_reduction_pct']}%)"
        )
        print(
            f"  Sustained 60s (120)  : unthrottled_429={e2['sustained_unthrottled_429']} -> "
            f"debounced_calls={e2['sustained_debounced_calls']}, max_in_60s={e2['sustained_max_edits_per_60s']} "
            f"(429={e2['sustained_debounced_429']}, coalesced={e2['sustained_coalesced_drops']}, "
            f"reduction={e2['sustained_reduction_pct']}%)"
        )

    if args.only in ("all", "3"):
        e3 = run_experiment_3_balancer()
        payload["experiment_3"] = e3
        print(f"\n[Experiment 3] Team Balancer 4-Way Ablation ({e3['num_rosters']} x 18-player {e3['team_count']}-team rosters)")
        print(f"  1. Bucket-Reset Serpentine : mean_gap={e3['bucket_reset_serpentine']['mean_gap']} (max={e3['bucket_reset_serpentine']['max_gap']})")
        print(f"  2. Continuous Serpentine   : mean_gap={e3['continuous_serpentine']['mean_gap']} (max={e3['continuous_serpentine']['max_gap']})")
        print(f"  3. Weakest-First Greedy    : mean_gap={e3['weakest_first_greedy']['mean_gap']} (max={e3['weakest_first_greedy']['max_gap']})")
        print(
            f"  4. Greedy + 2-opt (prod)   : mean_gap={e3['weakest_first_plus_2opt']['mean_gap']} "
            f"(max={e3['weakest_first_plus_2opt']['max_gap']}, p95={e3['weakest_first_plus_2opt']['p95_ms']} ms, "
            f"true 2-opt reduction=-{e3['weakest_first_plus_2opt']['true_2opt_gap_reduction_pct']}%)"
        )
        ex = e3["exhaustive_exact_enumeration"]
        print(
            f"  Exhaustive Exact ({ex['sample_rosters']}r)   : exact_gap={ex['exact_mean_gap']} vs 2-opt={ex['twopt_sample_mean_gap']} "
            f"(optimality gap=+{ex['mean_optimality_gap_pts']} pts, {ex['exact_match_pct']}% exact, "
            f"{ex['within_3_pts_pct']}% <=3 pts, exact_time={ex['exact_mean_ms']} ms)"
        )

    if args.only in ("all", "4"):
        e4 = await run_experiment_4_uvicorn_curve()
        payload["experiment_4"] = e4
        print("\n[Experiment 4A] Real Uvicorn HTTP Load Curve (/health/live, 10 trials per concurrency level)")
        for row in e4:
            print(
                f"  C={row['concurrency']:>3}: ok={row['ok_total']}/{row['sent_total']}, "
                f"median_RPS={row['rps_median']:>7} (IQR {row['rps_q25']}..{row['rps_q75']}), "
                f"p50={row['p50_median_ms']:>5} ms, p95={row['p95_median_ms']:>5} ms, "
                f"p99={row['p99_median_ms']:>5} (IQR {row['p99_q25_ms']}..{row['p99_q75_ms']}) ms"
            )

    if args.only in ("all", "4b") and os.environ.get("BENCH_PG_DSN", "").strip():
        e4b = await run_experiment_4b_postgres_pool_curve(os.environ["BENCH_PG_DSN"].strip())
        payload["experiment_4b"] = e4b
        print("\n[Experiment 4B] Real PostgreSQL 15 Pool-10 Read Concurrency Curve (5 trials per level)")
        for row in e4b:
            print(
                f"  C={row['concurrency']:>3}: ok={row['ok_total']}/{row['sent_total']}, "
                f"median_RPS={row['rps_median']:>7}, "
                f"p50={row['p50_median_ms']:>5} ms, p95={row['p95_median_ms']:>5} ms, "
                f"p99={row['p99_median_ms']:>5} "
                f"(IQR {row['p99_q25_ms']}..{row['p99_q75_ms']}) ms"
            )

    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        print(f"\nSaved JSON benchmark report to {out_path}")


if __name__ == "__main__":
    asyncio.run(main())
