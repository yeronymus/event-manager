from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiogram.methods import EditMessageText, GetMe, SendDocument, SendMessage
from aiogram.types import BufferedInputFile
from fastapi import HTTPException
import pytest
from sqlalchemy import select

from app.api.routers import bot_logs
from app.bot.outbound_logger import OutboundBotAuditMiddleware, extract_outbound_metadata
from app.core.logging_config import JsonLogFormatter, request_id_var
from app.db.models import BotOutboundLog, Chat, ChatAdmin, PlayerProfile, Position, User
from app.infrastructure.messaging import DLQ_STREAM_NAME, MAX_DELIVERY_RETRIES, MessageConsumer
from app.scheduler.tasks import enforce_data_retention_policy


def test_json_log_formatter_includes_request_id():
    formatter = JsonLogFormatter()
    token = request_id_var.set("req-abc-123")
    try:
        record = logging.LogRecord(
            name="app.test",
            level=logging.INFO,
            pathname=__file__,
            lineno=10,
            msg="Test event %s",
            args=("ok",),
            exc_info=None,
        )
        raw = formatter.format(record)
        parsed = json.loads(raw)
        assert parsed["level"] == "INFO"
        assert parsed["logger"] == "app.test"
        assert parsed["message"] == "Test event ok"
        assert parsed["request_id"] == "req-abc-123"
        assert "timestamp" in parsed
    finally:
        request_id_var.reset(token)


def test_extract_outbound_metadata_covers_methods_and_skips_polling():
    dm_msg = SendMessage(chat_id=123456, text="Hello player!")
    meta_dm = extract_outbound_metadata(dm_msg)
    assert meta_dm == {
        "target_chat_id": 123456,
        "direction": "dm",
        "method": "send_message",
        "content_type": "text",
        "file_name": None,
        "text_preview": "Hello player!",
    }

    doc_msg = SendDocument(
        chat_id=-100999,
        document=BufferedInputFile(b"a,b\n1,2", filename="attendance_999.csv"),
        caption="HR export",
    )
    meta_doc = extract_outbound_metadata(doc_msg)
    assert meta_doc["direction"] == "group_post"
    assert meta_doc["method"] == "send_document"
    assert meta_doc["content_type"] == "document"
    assert meta_doc["file_name"] == "attendance_999.csv"
    assert meta_doc["text_preview"] == "HR export"

    edit_msg = EditMessageText(chat_id=-100999, message_id=42, text="Updated roster")
    meta_edit = extract_outbound_metadata(edit_msg)
    assert meta_edit["method"] == "edit_message_text"
    assert meta_edit["content_type"] == "edit"

    assert extract_outbound_metadata(GetMe()) is None


@pytest.mark.asyncio
async def test_outbound_audit_middleware_logs_success_and_failure(session):
    @asynccontextmanager
    async def _session_maker():
        yield session

    mw = OutboundBotAuditMiddleware(session_maker=_session_maker)
    req_token = request_id_var.set("req-bot-001")
    try:
        # 1. Successful DM
        ok_method = SendMessage(chat_id=777111, text="Match reminder in 3h")

        async def _ok_make_request(bot_arg, meth_arg):
            return SimpleNamespace(message_id=9001)

        res = await mw(_ok_make_request, None, ok_method)
        assert res.message_id == 9001

        # 2. Failed DM (e.g. bot blocked by user) must still raise while persisting error
        fail_method = SendMessage(chat_id=777222, text="Please pay")

        async def _fail_make_request(bot_arg, meth_arg):
            raise RuntimeError("Forbidden: bot was blocked by the user")

        with pytest.raises(RuntimeError, match="blocked by the user"):
            await mw(_fail_make_request, None, fail_method)
    finally:
        request_id_var.reset(req_token)

    rows = (
        await session.execute(select(BotOutboundLog).order_by(BotOutboundLog.id.asc()))
    ).scalars().all()
    assert len(rows) == 2
    assert rows[0].target_chat_id == 777111
    assert rows[0].status == "sent"
    assert rows[0].telegram_message_id == 9001
    assert rows[0].request_id == "req-bot-001"
    assert rows[1].target_chat_id == 777222
    assert rows[1].status == "failed"
    assert "blocked by the user" in rows[1].error_detail

    # 3. Logging DB failure must never swallow or break Telegram delivery
    @asynccontextmanager
    async def _broken_maker():
        raise RuntimeError("DB temporarily down")
        yield session  # pragma: no cover

    broken_mw = OutboundBotAuditMiddleware(session_maker=_broken_maker)
    res_safe = await broken_mw(_ok_make_request, None, ok_method)
    assert res_safe.message_id == 9001


@pytest.mark.asyncio
async def test_bot_logs_api_tenant_isolation_and_filters(session, monkeypatch):
    from app.api.routers import dashboard

    monkeypatch.setattr(dashboard, "check_admin_rights", AsyncMock(return_value=True))

    admin_u = User(user_id=9101, full_name="Group Admin", username="gadmin", player_position=Position.CM)
    player_a = User(user_id=9102, full_name="Ivan Petrov", username="ivanp", player_position=Position.ST)
    outsider_b = User(user_id=9103, full_name="Other Club User", username="outsider", player_position=Position.GK)
    super_u = User(
        user_id=9199,
        full_name="Platform Owner",
        username="owner",
        player_position=Position.MID,
        is_superadmin=True,
    )
    chat_a = Chat(chat_id=-1009100, title="Alpha Club")
    chat_b = Chat(chat_id=-1009200, title="Beta Club")
    session.add_all([admin_u, player_a, outsider_b, super_u, chat_a, chat_b])
    await session.flush()

    session.add_all(
        [
            ChatAdmin(chat_id=-1009100, user_id=9101),
            PlayerProfile(chat_id=-1009100, user_id=9102, rating=120),
            PlayerProfile(chat_id=-1009200, user_id=9102, rating=115),
            PlayerProfile(chat_id=-1009200, user_id=9103, rating=110),
            BotOutboundLog(
                target_chat_id=9102,
                source_chat_id=-1009100,
                direction="dm",
                method="send_message",
                content_type="text",
                text_preview="Payment reminder to Ivan",
                status="failed",
                error_detail="Forbidden: bot was blocked",
            ),
            BotOutboundLog(
                target_chat_id=-1009100,
                source_chat_id=-1009100,
                direction="group_post",
                method="send_message",
                content_type="text",
                text_preview="Match #5 Teams published!",
                status="sent",
            ),
            BotOutboundLog(
                target_chat_id=9102,
                source_chat_id=-1009200,
                direction="dm",
                method="send_message",
                content_type="text",
                text_preview="Confidential Beta Club DM to shared user Ivan",
                status="sent",
            ),
            BotOutboundLog(
                target_chat_id=9103,
                source_chat_id=-1009200,
                direction="dm",
                method="send_message",
                content_type="text",
                text_preview="Secret message to outsider",
                status="sent",
            ),
        ]
    )
    await session.commit()

    # 1. Group admin sees Alpha Club & Alpha-sourced Ivan DM, NEVER Beta Club DMs to shared user 9102 or outsider_b
    res_admin = await bot_logs.get_group_bot_logs(
        chat_id=-1009100,
        scope="all",
        user_id=9101,
        session=session,
    )
    assert res_admin["is_superadmin"] is False
    assert res_admin["total"] == 2
    assert {item["target_chat_id"] for item in res_admin["items"]} == {9102, -1009100}
    assert all("Confidential Beta Club" not in (item["text_preview"] or "") for item in res_admin["items"])

    # 2. Search & status filtering resolves user name/username
    res_search = await bot_logs.get_group_bot_logs(
        chat_id=-1009100,
        status="failed",
        search="@ivanp",
        user_id=9101,
        session=session,
    )
    assert res_search["total"] == 1
    assert res_search["items"][0]["recipient_name"] == "Ivan Petrov"
    assert res_search["items"][0]["recipient_username"] == "ivanp"

    # 3. Superadmin can toggle scope="all" and inspect all 4 logs
    res_super = await bot_logs.get_group_bot_logs(
        chat_id=-1009100,
        scope="all",
        user_id=9199,
        session=session,
    )
    assert res_super["is_superadmin"] is True
    assert res_super["total"] == 4


@pytest.mark.asyncio
async def test_retention_policy_purges_old_bot_logs(session):
    old_ts = datetime.now(timezone.utc) - timedelta(days=45)
    fresh_ts = datetime.now(timezone.utc) - timedelta(days=2)
    session.add_all(
        [
            BotOutboundLog(
                target_chat_id=101,
                direction="dm",
                method="send_message",
                content_type="text",
                text_preview="Old log",
                status="sent",
                created_at=old_ts,
            ),
            BotOutboundLog(
                target_chat_id=102,
                direction="dm",
                method="send_message",
                content_type="text",
                text_preview="Fresh log",
                status="sent",
                created_at=fresh_ts,
            ),
        ]
    )
    await session.commit()

    stats = await enforce_data_retention_policy(session=session)
    assert stats["purged_bot_logs"] == 1
    remaining = (await session.execute(select(BotOutboundLog))).scalars().all()
    assert len(remaining) == 1
    assert remaining[0].target_chat_id == 102


@pytest.mark.asyncio
async def test_messaging_consumer_retries_and_moves_poison_pill_to_dlq():
    consumer = MessageConsumer(consumer_name="test-worker")
    consumer.process_event = AsyncMock(side_effect=RuntimeError("Transient processing error"))

    client = AsyncMock()
    payload = {"event_id": "evt-poison-1", "topic": "GameFinishedEvent", "data": "{}"}

    # Attempts 1 and 2 must NOT xack and must NOT send to DLQ yet
    for _ in range(MAX_DELIVERY_RETRIES - 1):
        await consumer._handle_raw_entry(client, "1-0", payload)
        client.xack.assert_not_awaited()
        client.xadd.assert_not_awaited()

    # Attempt 3 moves payload to DLQ and xacks original message
    await consumer._handle_raw_entry(client, "1-0", payload)
    client.xadd.assert_awaited_once()
    assert client.xadd.call_args.args[0] == DLQ_STREAM_NAME
    client.xack.assert_awaited_once()


def test_prometheus_metrics_expose_domain_counters():
    from prometheus_client import generate_latest

    from app.core.metrics import (
        BOT_OUTBOUND_DURATION_SECONDS,
        BOT_OUTBOUND_MESSAGES_TOTAL,
        TENANT_RATE_LIMIT_REJECTIONS_TOTAL,
    )

    BOT_OUTBOUND_MESSAGES_TOTAL.labels(direction="dm", method="send_message", status="sent").inc()
    BOT_OUTBOUND_DURATION_SECONDS.labels(method="send_message").observe(0.042)
    TENANT_RATE_LIMIT_REJECTIONS_TOTAL.inc()

    payload = generate_latest().decode("utf-8")
    assert "bot_outbound_messages_total" in payload
    assert "bot_outbound_duration_seconds_bucket" in payload
    assert "tenant_rate_limit_rejections_total" in payload


def test_all_api_routes_enforce_auth_or_explicit_allowlist():
    """
    Application-level tenant-isolation & auth CI guard:
    unpacks every FastAPI APIRoute (including `_IncludedRouter.effective_route_contexts()`)
    and verifies every `/api/` endpoint either:
      1. Declares an authentication/tenant `Depends(...)` in `sub.dependencies` (not endpoint name!),
      2. Enforces inline HMAC/token checks (e.g. legacy TMA body/query `validate_init_data` or signed SSE/iCal token), OR
      3. Is in the minimal explicit public allowlist.
    """
    import inspect

    from fastapi.routing import APIRoute

    from app.api.main import app

    def _unpack_api_routes(routes):
        unpacked = []
        for r in routes:
            if isinstance(r, APIRoute):
                unpacked.append((r.path, r))
            elif hasattr(r, "effective_route_contexts"):
                for ctx in r.effective_route_contexts():
                    if hasattr(ctx, "path") and hasattr(ctx, "dependant"):
                        unpacked.append((ctx.path, ctx))
        return [(p, rt) for p, rt in unpacked if p.startswith("/api/")]

    def _collect_depends_only(dependant) -> set[str]:
        names: set[str] = set()
        for sub in getattr(dependant, "dependencies", []):
            if sub.call is not None:
                names.add(getattr(sub.call, "__name__", str(sub.call)))
            names |= _collect_depends_only(sub)
        return names

    public_allowlist = {
        "/api/webhook",
        "/api/locales",
        "/api/locales/{lang}",
        "/api/presets/sports",
        "/api/tenants/public-rules",
        "/api/v1/locales",
        "/api/v1/locales/{lang}",
        "/api/v1/presets/sports",
        "/api/v1/tenants/public-rules",
        "/api/v1/calendar/{token}.ics",
    }

    api_routes = _unpack_api_routes(app.routes)
    # Guard against trivial empty-loop passes on FastAPI internals changes
    assert len(api_routes) >= 90, f"Expected >= 90 /api/ routes unpacked, got {len(api_routes)}"

    unprotected: list[str] = []
    for full_path, route in api_routes:
        if full_path in public_allowlist or full_path.startswith("/api/sandbox"):
            continue
        dep_names = _collect_depends_only(route.dependant)
        has_auth_dep = any(
            any(tok in name.lower() for tok in ("auth", "user", "admin", "tenant", "owner", "header", "stream"))
            for name in dep_names
        )
        if has_auth_dep:
            continue
        # Legacy body/query HMAC routes (admin.py, voting.py, live.py) must explicitly verify initData / stream token
        src = inspect.getsource(route.endpoint)
        has_inline_hmac = (
            "validate_init_data" in src
            or "verify_admin" in src
            or "_resolve_stream_user_id" in src
        )
        if not has_inline_hmac:
            unprotected.append(f"{sorted(route.methods)} {full_path}")

    assert not unprotected, f"Unprotected API routes detected: {unprotected}"


@pytest.mark.asyncio
async def test_distributed_tenant_rate_limiter_uses_redis_and_falls_back():
    from app.core.services.saas import (
        check_tenant_rate_limit_async,
        reset_rate_limit_buckets,
    )

    reset_rate_limit_buckets()

    # 1. Shared Redis counter enforces global limit across multiple stateless API pods
    redis_mock = AsyncMock()
    redis_mock.incr = AsyncMock(side_effect=[1, 2, 3])
    redis_mock.expire = AsyncMock(return_value=True)

    assert await check_tenant_rate_limit_async("tenant:42", limit_rps=2, redis_client=redis_mock) is True
    assert await check_tenant_rate_limit_async("tenant:42", limit_rps=2, redis_client=redis_mock) is True
    assert await check_tenant_rate_limit_async("tenant:42", limit_rps=2, redis_client=redis_mock) is False
    redis_mock.expire.assert_awaited_once()

    # 2. If Redis is unavailable, gracefully falls back to in-memory token bucket
    broken_redis = AsyncMock()
    broken_redis.incr = AsyncMock(side_effect=ConnectionError("Redis offline"))
    assert await check_tenant_rate_limit_async("tenant:fallback", limit_rps=1, redis_client=broken_redis) is True
    assert await check_tenant_rate_limit_async("tenant:fallback", limit_rps=1, redis_client=broken_redis) is False


