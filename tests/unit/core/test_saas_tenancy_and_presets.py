from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.api.routers import users
from app.bot.middlewares import DbSessionMiddleware
from app.core.domain.balancer import Player, RoleBasedBalancingStrategy
from app.core.services.saas import assert_chat_feature_enabled
from app.core.timezone import format_tenant_dt
from app.db.models import (
    Chat,
    Game,
    GameStatus,
    Organization,
    Position,
    Signup,
    SignupStatus,
    User,
)


@pytest.mark.asyncio
async def test_get_my_history_isolated_by_chat_id(session):
    c1 = Chat(chat_id=-1004001, title="Club One")
    c2 = Chat(chat_id=-1004002, title="Club Two")
    u = User(user_id=4001, full_name="Multi Tenant Player", player_position=Position.CM)
    session.add_all([c1, c2, u])
    await session.flush()

    now = datetime.now(timezone.utc)
    g1 = Game(
        chat_id=-1004001,
        created_by=4001,
        date_time=now,
        location="Pitch 1",
        status=GameStatus.FINISHED,
        score_a=2,
        score_b=1,
    )
    g2 = Game(
        chat_id=-1004002,
        created_by=4001,
        date_time=now,
        location="Hall 2",
        status=GameStatus.FINISHED,
        score_a=0,
        score_b=3,
    )
    session.add_all([g1, g2])
    await session.flush()
    session.add_all(
        [
            Signup(game_id=g1.id, user_id=4001, status=SignupStatus.ACTIVE),
            Signup(game_id=g2.id, user_id=4001, status=SignupStatus.ACTIVE),
        ]
    )
    await session.commit()

    hist_c1 = await users.get_my_history(chat_id=-1004001, user_id=4001, session=session)
    assert len(hist_c1) == 1
    assert hist_c1[0]["location"] == "Pitch 1"


@pytest.mark.asyncio
async def test_db_session_middleware_preserves_custom_and_anonymized_names():
    db_user_custom = SimpleNamespace(
        user_id=10,
        username="old_user",
        full_name="Custom Profile Name",
        is_anonymized=False,
    )
    db_user_anon = SimpleNamespace(
        user_id=11,
        username=None,
        full_name="Former Participant #00011",
        is_anonymized=True,
    )

    class _FakeSession:
        def __init__(self, obj):
            self.obj = obj
            self.committed = False

        async def get(self, model, pk):
            return self.obj

        async def commit(self):
            self.committed = True

    class _FakePool:
        def __init__(self, obj):
            self.sess = _FakeSession(obj)

        def __call__(self):
            return self

        async def __aenter__(self):
            return self.sess

        async def __aexit__(self, *args):
            return False

    async def _noop_handler(ev, data):
        return "ok"

    # 1. Active user syncs handle and display name from Telegram
    pool1 = _FakePool(db_user_custom)
    mw1 = DbSessionMiddleware(pool1)
    ev1 = SimpleNamespace(
        from_user=SimpleNamespace(id=10, is_bot=False, username="new_user", full_name="TG Display")
    )
    await mw1(_noop_handler, ev1, {})
    assert db_user_custom.full_name == "TG Display"
    assert db_user_custom.username == "new_user"
    assert pool1.sess.committed is True

    # 2. Anonymized user must remain untouched (no username/name restoration)
    pool2 = _FakePool(db_user_anon)
    mw2 = DbSessionMiddleware(pool2)
    ev2 = SimpleNamespace(
        from_user=SimpleNamespace(id=11, is_bot=False, username="real_user", full_name="Real Name")
    )
    await mw2(_noop_handler, ev2, {})
    assert db_user_anon.full_name == "Former Participant #00011"
    assert db_user_anon.username is None
    assert pool2.sess.committed is False


@pytest.mark.asyncio
async def test_assert_chat_feature_enabled_enforces_plan_tiers(session):
    org_free = Organization(slug="free-org", name="Free Club", plan_tier="free")
    org_ent = Organization(slug="ent-org", name="Ent Corp", plan_tier="enterprise")
    session.add_all([org_free, org_ent])
    await session.flush()

    chat_free = Chat(chat_id=-1005101, title="Free Chat", organization_id=org_free.id)
    chat_ent = Chat(chat_id=-1005102, title="Ent Chat", organization_id=org_ent.id)
    session.add_all([chat_free, chat_ent])
    await session.commit()

    with pytest.raises(PermissionError, match="spayd_qr"):
        await assert_chat_feature_enabled(session, -1005101, "spayd_qr")

    with pytest.raises(PermissionError, match="b2b_export"):
        await assert_chat_feature_enabled(session, -1005101, "b2b_export")

    await assert_chat_feature_enabled(session, -1005102, "spayd_qr")
    await assert_chat_feature_enabled(session, -1005102, "b2b_export")


def test_role_based_balancer_spreads_custom_roles_like_drivers():
    participants = [
        Player(user_id=1, full_name="Driver 1", position="DRIVER", rating_override=150),
        Player(user_id=2, full_name="Driver 2", position="DRIVER", rating_override=140),
        Player(user_id=3, full_name="Pax 1", position="PASSENGER", rating_override=100),
        Player(user_id=4, full_name="Pax 2", position="PASSENGER", rating_override=100),
        Player(user_id=5, full_name="Pax 3", position="PASSENGER", rating_override=100),
        Player(user_id=6, full_name="Pax 4", position="PASSENGER", rating_override=100),
    ]
    cars = RoleBasedBalancingStrategy().balance(participants, team_count=2)
    assert len(cars) == 2
    assert len(cars[0]) == 3 and len(cars[1]) == 3
    drivers_car_0 = sum(1 for p in cars[0] if p.position == "DRIVER")
    drivers_car_1 = sum(1 for p in cars[1] if p.position == "DRIVER")
    assert drivers_car_0 == 1 and drivers_car_1 == 1


def test_format_tenant_dt_respects_custom_timezone():
    utc_dt = datetime(2026, 6, 15, 18, 0, tzinfo=timezone.utc)
    assert format_tenant_dt(utc_dt, "%d.%m.%Y %H:%M", tz_name="Europe/Prague") == "15.06.2026 20:00"
    assert format_tenant_dt(utc_dt, "%d.%m.%Y %H:%M", tz_name="America/New_York") == "15.06.2026 14:00"
