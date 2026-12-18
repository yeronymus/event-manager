# Enterprise Architecture & Domain Design (`v3.0`)

## 1. Architectural Overview (Hexagonal / Ports & Adapters)

The **Multi-Tenant Event & Community Management Platform** is engineered around a strict **Hexagonal Architecture (Ports & Adapters)** with Domain-Driven Design (DDD) tactical patterns:

- **Presentation & Transport Adapters (`app/api/`, `app/bot/`, `app/web/`)**:
  - **FastAPI REST & Telegram Mini App (TMA) Backend (`app/api/routers/`)**: Decomposed into focused, domain-aligned routers (`tenants`, `leaderboards`, `disciplinary`, `rosters`, `voting`, `billing`, `games`, `users`, `inventory`, `community`, `bot_logs`, `admin`, `sandbox`, `live`).
  - **Aiogram 3.x Bot Adapter (`app/bot/`)**: Handles conversational state machines (`FSM`), inline callback queries, `OutboundBotAuditMiddleware`, and coalesced live-message rendering (`TelegramRenderDebouncer`).
- **Application & Domain Core (`app/core/`)**:
  - **Zero Outer-Layer Coupling**: Enforced in CI via `scripts/health_check.py` and `tests/unit/test_architecture_boundaries.py` — `app/core/` never imports `app.bot` or `app.api`.
  - **Pure Domain Models & Strategies (`app/core/domain/`)**:
    - `TenantPolicy` (`tenant_policy.py`): Typed per-tenant JSON policy governing rating systems (`simple_points` vs. `dynamic_elo`, default `elo_k_base = 24`), cancellation deadlines, auto-balance rules, and billing modes (`manual`, `spayd_qr`, `free_corporate`).
    - `SportPreset` (`sport_presets.json`): Nine multi-domain presets (`football`, `futsal`, `volleyball`, `basketball`, `padel`, `trip`, `book_club`, `board_games`, `generic`) defining terminology, roles, and active modules.
    - `RoleBasedBalancingStrategy` + `2-opt` Local Search (`balancer.py`): Multi-team (`2..3`) weakest-first greedy initialization followed by first-improvement within-bucket `2-opt` swap optimization minimizing inter-team rating variance while keeping primary goalkeepers locked.
    - `IRatingStrategy` (`ratings.py`): Pluggable rating engines (`SimplePointsRatingStrategy` and `DynamicEloRatingStrategy` using `0.5 * team_avg + 0.5 * player_rating`).
    - `SPAYD 1.0 & IBAN Synthesis` (`app/core/services/billing.py`, `qr_svg.py`): Pure Czech Banking Standard (`SPD*1.0`) QR payload generator with CNB Modulo-11 / ISO 7064 MOD-97-10 validation and `X-VS = str(game.id)`.
- **Persistence & Unit of Work (`app/core/uow.py`, `app/core/repositories/`)**:
  - Atomic `UnitOfWork` coordinating 8 repositories (`GameRepository`, `UserRepository`, `TenantRepository`, `SignupRepository`, `VoteRepository`, `DisciplinaryRepository`, `StatsRepository`, `AnnouncementRepository`) over a single `AsyncSession`, with post-commit Redis cache eviction (`defer_cache_eviction`) and post-commit domain event hooks.
- **Distributed Infrastructure (`app/infrastructure/`)**:
  - **Redis 7 Three-DB Logical Isolation**: Dedicated logical databases for Aiogram FSM & APScheduler jobs (`DB 0`), Look-Aside Read Cache & Distributed Rate Limiting (`DB 1`), and Redis Streams Outbox (`DB 2`).
  - **Redis Streams Consumer Group (`messaging.py`)**: Dynamic pod-unique consumer identity (`consumer-{hostname}-{pid}`), `XAUTOCLAIM` stale message recovery, `domain_events_dlq` counter (`redis_stream_dlq_total`), and bounded idempotency deduplication.

```mermaid
flowchart TB
    subgraph Clients["Client Tier"]
        TG["Telegram Client (Groups / Channels / DMs)"]
        TMA["Telegram Mini App (SPA Dashboard)"]
    end

    subgraph Edge["Stateless API & Bot Tier (Kubernetes)"]
        API["FastAPI Pods (RUN_BOT=false, HPA 2..8)"]
        WORKER["Bot + Scheduler + Stream Consumer Worker (RUN_BOT=true)"]
    end

    subgraph Core["Hexagonal Domain Core (app/core/)"]
        UOW["UnitOfWork + 8 Domain Repositories"]
        DOM["Pure Domain (TenantPolicy, SportPresets, 2-opt Balancer, Dynamic Elo, SPAYD)"]
        I18N["Core I18n Engine (EN Default + RU/CS Locales)"]
    end

    subgraph Data["Persistence & Messaging Tier"]
        PG[("PostgreSQL 15 (SELECT FOR UPDATE + AuditLog)")]
        REDIS_CACHE[("Redis DB 1 (Look-Aside Cache)")]
        REDIS_STREAM[("Redis DB 2 (Streams Outbox + XAUTOCLAIM)")]
    end

    TG --> WORKER
    TMA --> API
    API --> UOW
    WORKER --> UOW
    UOW --> DOM
    UOW --> I18N
    UOW --> PG
    UOW --> REDIS_CACHE
    API -. "Publish Domain Event" .-> REDIS_STREAM
    REDIS_STREAM -. "XREADGROUP / XAUTOCLAIM" .-> WORKER
```

---

## 2. Architecture Decision Records (Summary)

| ADR | Decision | Architectural Rationale |
| :--- | :--- | :--- |
| **ADR-01** | Strict Hexagonal Layer Boundaries | Prevents circular dependencies and allows stateless API replicas to scale independently of the Telegram Bot worker. |
| **ADR-02** | `TenantPolicy` & `SportPreset` Parameterization | Replaces hardcoded football/currency/rating constants with validated per-tenant JSON policies (`chats.policy`). |
| **ADR-03** | Universal English (`en`) Default + JSON Dictionary i18n | Ensures international B2B readiness with three-tier locale resolution (`user.language -> chat.language -> 'en'`). |
| **ADR-04** | Lossless Schema Constraints & `O(1)` Event Sequence | Persists `games.sequence_number` at creation time and enforces `UniqueConstraint(game_id, user_id)` on `game_stats` and `rating_history`. |
| **ADR-05** | Post-Commit Cache Eviction & Debounced Renderer | Evicts Redis keys strictly after `session.commit()` and coalesces Telegram message edits (`<= 19` edits/60 s/chat). |
| **ADR-06** | `2-opt` Local-Search Balancer & Dynamic Elo | Minimizes inter-team rating variance across `2..3` teams while preserving positional bucket counts; supports pairwise multi-team blended Elo. |
| **ADR-07** | Pluggable Billing (`manual`, `spayd_qr`, `free_corporate`) | Automates Czech domestic QR banking (`SPD*1.0`) with deterministic `VS` (`str(game.id)`). |
| **ADR-08** | Cloud-Native Split Deployment (`deploy/k8s/`) | Separates horizontally autoscaled API pods (`HPA`) from singleton/consumer workers under Zero-Trust `NetworkPolicy`. |
| **ADR-09** | BOLA/IDOR Tenant Guards & Audit Ledgers | Enforces tenant membership verification, 103-route CI introspection, immutable audit trails (`audit_logs`), and `source_chat_id`-scoped `bot_outbound_logs`. |
