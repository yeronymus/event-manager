from datetime import datetime, timezone
from unittest.mock import AsyncMock

from aiogram.methods import AnswerCallbackQuery, EditMessageText, PinChatMessage, SendMessage
from aiogram.types import Chat as TgChat, InlineKeyboardButton, InlineKeyboardMarkup, Message as TgMessage
from pydantic import ValidationError
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.auth import get_user_from_init_data, validate_init_data
from app.api.routers import sandbox as sandbox_router_mod
from app.bot.sandbox_middleware import (
    SANDBOX_ADMIN_ID,
    SANDBOX_FOOTBALL_CHAT_ID,
    SANDBOX_VOLLEYBALL_CHAT_ID,
    SandboxStore,
    SandboxTelegramMiddleware,
)
from app.config import Settings, settings
from app.db.database import Base


def test_demo_sandbox_forbidden_in_production():
    with pytest.raises(ValidationError):
        Settings(
            bot_token="123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi",
            app_env="production",
            demo_sandbox_enabled=True,
        )

    ok_staging = Settings(
        bot_token="123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi",
        app_env="staging",
        demo_sandbox_enabled=True,
    )
    assert ok_staging.demo_sandbox_enabled is True


@pytest.mark.asyncio
async def test_sandbox_middleware_intercepts_and_passes_real():
    store = SandboxStore()
    mw = SandboxTelegramMiddleware(store=store)
    bot_mock = AsyncMock()
    real_downstream = AsyncMock(
        return_value=TgMessage(
            message_id=777,
            date=datetime.now(timezone.utc),
            chat=TgChat(id=-10012345, type="supergroup"),
            text="real",
        )
    )

    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Join", callback_data="join_1")]]
    )
    sent = await mw(
        real_downstream,
        bot_mock,
        SendMessage(chat_id=SANDBOX_FOOTBALL_CHAT_ID, text="<b>Match #1</b>", reply_markup=kb),
    )
    assert sent.message_id >= 1001
    real_downstream.assert_not_called()

    edited = await mw(
        real_downstream,
        bot_mock,
        EditMessageText(
            chat_id=SANDBOX_FOOTBALL_CHAT_ID,
            message_id=sent.message_id,
            text="<b>Match #1 Updated</b>",
            reply_markup=kb,
        ),
    )
    assert edited.message_id == sent.message_id
    await mw(
        real_downstream,
        bot_mock,
        PinChatMessage(chat_id=SANDBOX_FOOTBALL_CHAT_ID, message_id=sent.message_id),
    )

    msgs = await store.get_messages(SANDBOX_FOOTBALL_CHAT_ID)
    assert len(msgs) == 1
    assert msgs[0]["text"] == "<b>Match #1 Updated</b>"
    assert msgs[0]["is_pinned"] is True
    assert msgs[0]["reply_markup"][0][0]["callback_data"] == "join_1"

    ans = await mw(
        real_downstream,
        bot_mock,
        AnswerCallbackQuery(callback_query_id="sandbox_abc123", text="Joined!", show_alert=False),
    )
    assert ans is True
    toast = await store.pop_callback_toast("sandbox_abc123")
    assert toast == {"text": "Joined!", "show_alert": False}

    # Non-sandbox chat_id must pass straight through to real Telegram API transport
    real_res = await mw(
        real_downstream,
        bot_mock,
        SendMessage(chat_id=-10012345, text="Production message"),
    )
    assert real_res.message_id == 777
    real_downstream.assert_called_once()


def test_mint_sandbox_init_data_passes_hmac():
    init_data = sandbox_router_mod.mint_sandbox_init_data(
        user_id=SANDBOX_ADMIN_ID,
        first_name="Alex Novak",
        username="alex_novak",
        language_code="en",
        start_param="game_42",
    )
    assert validate_init_data(init_data, settings.bot_token) is True
    assert get_user_from_init_data(init_data) == SANDBOX_ADMIN_ID
    assert validate_init_data(init_data.replace("alex_novak", "evil"), settings.bot_token) is False


@pytest.mark.asyncio
async def test_sandbox_full_scenario_flow(monkeypatch):
    test_engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)

    monkeypatch.setattr(settings, "app_env", "local_dev")
    monkeypatch.setattr(settings, "demo_sandbox_enabled", True)
    monkeypatch.setattr("app.db.database.async_session_maker", maker)
    monkeypatch.setattr("app.bot.listeners.async_session_maker", maker)
    monkeypatch.setattr("app.scheduler.tasks.async_session_maker", maker)

    local_store = SandboxStore()
    monkeypatch.setattr("app.bot.sandbox_middleware.sandbox_store", local_store)
    monkeypatch.setattr(sandbox_router_mod, "_get_sandbox_store", lambda: local_store)
    monkeypatch.setattr("app.core.services.cache.cache_service.evict", AsyncMock(return_value=True))
    monkeypatch.setattr("app.core.services.cache.cache_service.evict_all", AsyncMock(return_value=True))

    from app.bot.instance import bot

    mw = SandboxTelegramMiddleware(store=local_store)
    orig_middlewares = list(bot.session.middleware._middlewares)
    bot.session.middleware._middlewares.clear()
    bot.session.middleware(mw)

    try:
        async with maker() as s0:
            r0 = await sandbox_router_mod.get_sandbox_state(session=s0)
            assert r0["seeded"] is False

        async with maker() as s_seed:
            r_seed = await sandbox_router_mod.scenario_reset_seed(session=s_seed)
            assert r_seed["tenants"] == 3
            assert r_seed["users"] == 21

        async with maker() as s_create:
            r_create = await sandbox_router_mod.scenario_create_match(
                sandbox_router_mod.ScenarioCreateMatchIn(chat_id=SANDBOX_FOOTBALL_CHAT_ID),
                session=s_create,
            )
            game_id = r_create["game_id"]

        async with maker() as s_flash:
            r_flash = await sandbox_router_mod.scenario_flash_crowd(
                sandbox_router_mod.ScenarioFlashCrowdIn(
                    chat_id=SANDBOX_FOOTBALL_CHAT_ID, game_id=game_id, count=16
                ),
                session=s_flash,
            )
            assert r_flash["active_total"] == 10
            assert r_flash["reserve_total"] == 7

        async with maker() as s_drop:
            r_drop = await sandbox_router_mod.scenario_dropout_promotion(
                sandbox_router_mod.ScenarioGameIn(
                    chat_id=SANDBOX_FOOTBALL_CHAT_ID, game_id=game_id
                ),
                session=s_drop,
            )
            promoted = r_drop["promoted_user"]
            assert promoted is not None
            dm_msgs = await local_store.get_messages(promoted["user_id"])
            assert len(dm_msgs) >= 1

        async with maker() as s_bal:
            r_bal = await sandbox_router_mod.scenario_balance_teams(
                sandbox_router_mod.ScenarioGameIn(
                    chat_id=SANDBOX_FOOTBALL_CHAT_ID, game_id=game_id
                ),
                session=s_bal,
            )
            assert "mmr_diff" in r_bal

        async with maker() as s_fin:
            r_fin = await sandbox_router_mod.scenario_finish_and_vote(
                sandbox_router_mod.ScenarioGameIn(
                    chat_id=SANDBOX_FOOTBALL_CHAT_ID, game_id=game_id
                ),
                session=s_fin,
            )
            assert r_fin["ok"] is True

        async with maker() as s_votes:
            r_votes = await sandbox_router_mod.scenario_simulate_mvp_votes(
                sandbox_router_mod.ScenarioGameIn(
                    chat_id=SANDBOX_FOOTBALL_CHAT_ID, game_id=game_id
                ),
                session=s_votes,
            )
            assert r_votes["votes_cast"] == 11

        async with maker() as s_mvp:
            r_mvp = await sandbox_router_mod.scenario_close_mvp(
                sandbox_router_mod.ScenarioGameIn(
                    chat_id=SANDBOX_FOOTBALL_CHAT_ID, game_id=game_id
                ),
                session=s_mvp,
            )
            assert len(r_mvp["winners"]) == 2

        async with maker() as s_bill:
            r_bill = await sandbox_router_mod.scenario_discipline_and_billing(
                sandbox_router_mod.ScenarioGameIn(
                    chat_id=SANDBOX_FOOTBALL_CHAT_ID, game_id=game_id
                ),
                session=s_bill,
            )
            assert r_bill["paid_count"] >= 1

        async with maker() as s_sec:
            r_sec = await sandbox_router_mod.scenario_security_check(session=s_sec)
            checks = r_sec["checks"]
            assert checks["bola_isolation"]["passed"] is True
            assert checks["hmac_validation"]["passed"] is True
            assert checks["gdpr_shadow_vault"]["passed"] is True

        # Verify multi-tenant DM card title uses dynamic chat.title (TechCorp Wellness Volleyball)
        async with maker() as s_v_create:
            v_match = await sandbox_router_mod.scenario_create_match(
                sandbox_router_mod.ScenarioCreateMatchIn(chat_id=SANDBOX_VOLLEYBALL_CHAT_ID),
                session=s_v_create,
            )
            v_game_id = v_match["game_id"]

        async with maker() as s_v_flash:
            await sandbox_router_mod.scenario_flash_crowd(
                sandbox_router_mod.ScenarioFlashCrowdIn(
                    chat_id=SANDBOX_VOLLEYBALL_CHAT_ID, game_id=v_game_id, count=4
                ),
                session=s_v_flash,
            )

        async with maker() as s_v_bill:
            v_bill = await sandbox_router_mod.scenario_discipline_and_billing(
                sandbox_router_mod.ScenarioGameIn(
                    chat_id=SANDBOX_VOLLEYBALL_CHAT_ID, game_id=v_game_id
                ),
                session=s_v_bill,
            )
            assert v_bill["ok"] is True

        # First non-admin player in flash-crowd (count=4) is 9900002
        v_dm_msgs = await local_store.get_messages(9900002)
        assert any("TechCorp Wellness Volleyball" in m["text"] for m in v_dm_msgs)

        async with maker() as s_br:
            r_bridge = await sandbox_router_mod.get_tma_bridge_js(
                user_id=SANDBOX_ADMIN_ID,
                lang="en",
                theme="dark",
                start_param=None,
                session=s_br,
            )
            assert r_bridge.status_code == 200
            assert b"window.Telegram" in r_bridge.body

        r_page = await sandbox_router_mod.get_sandbox_webapp_page(
            page="game.html",
            user_id=SANDBOX_ADMIN_ID,
            lang="en",
            theme="dark",
            start_param=None,
        )
        assert r_page.status_code == 200
        assert b"/api/sandbox/tma-bridge.js" in r_page.body
    finally:
        bot.session.middleware._middlewares[:] = orig_middlewares
        await test_engine.dispose()


@pytest.mark.asyncio
async def test_sandbox_hidden_from_openapi_and_blocked_when_disabled():
    from fastapi import HTTPException
    from app.api import main as api_main

    assert settings.demo_sandbox_enabled is False
    openapi_paths = set((api_main.app.openapi().get("paths") or {}).keys())
    assert not any(p.startswith("/api/sandbox") for p in openapi_paths)

    blocked_paths = {
        getattr(route, "path", "")
        for route in api_main.app.routes
        if getattr(route, "name", "") == "block_sandbox_static_when_disabled"
    }
    assert {
        "/web/sandbox.html",
        "/web/js/sandbox.js",
        "/web/css/sandbox.css",
    }.issubset(blocked_paths)

    with pytest.raises(HTTPException) as exc_info:
        await api_main.block_sandbox_static_when_disabled()
    assert exc_info.value.status_code == 404
