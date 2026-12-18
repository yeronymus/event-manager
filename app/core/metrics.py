"""
Domain-level Prometheus metrics exported on the default `/metrics` endpoint
alongside `prometheus-fastapi-instrumentator` HTTP metrics.
"""

from __future__ import annotations

from prometheus_client import Counter, Histogram

BOT_OUTBOUND_MESSAGES_TOTAL = Counter(
    "bot_outbound_messages_total",
    "Total outbound Telegram Bot API messages by direction, method, and delivery status.",
    labelnames=("direction", "method", "status"),
)

BOT_OUTBOUND_DURATION_SECONDS = Histogram(
    "bot_outbound_duration_seconds",
    "Latency of outbound Telegram Bot API calls in seconds.",
    labelnames=("method",),
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)

TENANT_RATE_LIMIT_REJECTIONS_TOTAL = Counter(
    "tenant_rate_limit_rejections_total",
    "Total API requests rejected with HTTP 429 by the per-tenant rate limiter.",
)

REDIS_STREAM_DLQ_TOTAL = Counter(
    "redis_stream_dlq_total",
    "Total domain events routed to the Redis Streams dead-letter queue (DLQ).",
    labelnames=("event_type",),
)
