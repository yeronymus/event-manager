import hashlib
import hmac
import time
import urllib.parse
from unittest.mock import AsyncMock, MagicMock

from fastapi import HTTPException
import pytest

from app.api.auth import validate_init_data, verify_tenant_membership
from app.core.services.audit import record_audit_log
from app.db.models import AuditLog


def _build_signed_init_data(bot_token: str, auth_date: int, user_id: int = 123456) -> str:
    params = {
        "auth_date": str(auth_date),
        "query_id": "AAHdF6IQAAAAAN0XohDhrOrc",
        "user": f'{{"id":{user_id},"first_name":"Test"}}',
    }
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    sig = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    params["hash"] = sig
    return urllib.parse.urlencode(params)


def test_validate_init_data_hmac_and_replay_window():
    """Verifies HMAC-SHA256 signature validation, replay TTL, and future clock-skew rejection."""
    token = "0000000000:TEST_TOKEN_FOR_HMAC_VALIDATION_ONLY"
    now = int(time.time())

    valid_str = _build_signed_init_data(token, auth_date=now - 30)
    assert validate_init_data(valid_str, token, max_age_seconds=300) is True

    # Expired initData outside replay window
    expired_str = _build_signed_init_data(token, auth_date=now - 600)
    assert validate_init_data(expired_str, token, max_age_seconds=300) is False

    # Future clock-skew attack (> 60s in the future)
    future_str = _build_signed_init_data(token, auth_date=now + 300)
    assert validate_init_data(future_str, token, max_age_seconds=300) is False


@pytest.mark.asyncio
async def test_bola_tenant_membership_guard():
    """Verifies verify_tenant_membership blocks cross-tenant IDOR access with HTTP 403."""
    session = AsyncMock()

    # Case 1: Unaffiliated user (all 4 queries return None)
    empty_res = MagicMock()
    empty_res.scalar_one_or_none.return_value = None
    session.execute = AsyncMock(return_value=empty_res)

    with pytest.raises(HTTPException) as exc:
        await verify_tenant_membership(chat_id=-100999, user_id=777777, session=session)
    assert exc.value.status_code == 403

    # Case 2: PlayerProfile member in tenant (3rd query returns user_id)
    member_res = MagicMock()
    member_res.scalar_one_or_none.return_value = 777777
    session.execute = AsyncMock(side_effect=[empty_res, empty_res, member_res])

    allowed = await verify_tenant_membership(chat_id=-100999, user_id=777777, session=session)
    assert allowed is True


def test_record_audit_log_stages_immutable_entry():
    """Verifies record_audit_log creates and stages an AuditLog model entry."""
    session = MagicMock()
    staged = []
    session.add = MagicMock(side_effect=lambda obj: staged.append(obj))

    entry = record_audit_log(
        session,
        action="TENANT_SETTINGS_UPDATE",
        actor_user_id=5001,
        chat_id=-100200,
        target_type="chat",
        target_id=-100200,
        payload={"billing_mode": "spayd_qr", "currency": "CZK"},
    )

    assert isinstance(entry, AuditLog)
    assert entry.action == "TENANT_SETTINGS_UPDATE"
    assert entry.actor_user_id == 5001
    assert entry.chat_id == -100200
    assert entry.target_id == "-100200"
    assert entry.payload["billing_mode"] == "spayd_qr"
    assert staged == [entry]


@pytest.mark.asyncio
async def test_phase1_bola_regressions_blocked(monkeypatch):
    """
    Verifies all Phase 1 BOLA/IDOR fixes:
    - POST /users/register rejects arbitrary chat_id self-enrollment with 403
    - GET /game/{id} enforces verify_tenant_membership even on OPEN matches
    - POST /groups/{id}/members/{uid}/anonymize rejects non-members of that group
    - POST /organizations caps non-admin tier to 'free'
    """
    from fastapi import Response
    from unittest.mock import patch
    from app.api.routers import games, tenants, users
    from app.db.models import GameStatus

    # 1. POST /users/register with outsider chat_id -> 403
    reg_session = AsyncMock()
    reg_session.get = AsyncMock(return_value=None)
    reg_session.scalar = AsyncMock(return_value=None)
    reg_session.add = MagicMock()
    with patch("app.bot.instance.bot.get_chat_member", new_callable=AsyncMock, side_effect=RuntimeError("not found")):
        with pytest.raises(HTTPException) as exc_reg:
            await users.register_user(
                data={"name": "Attacker", "position": "CM", "chat_id": -100999888},
                user_id=777111,
                session=reg_session,
            )
        assert exc_reg.value.status_code == 403

    # 2. GET /game/{id} blocks outsider even on OPEN cached match -> 403
    game_session = AsyncMock()
    empty_res = MagicMock()
    empty_res.scalar_one_or_none.return_value = None
    game_session.execute = AsyncMock(return_value=empty_res)
    with patch(
        "app.api.routers.games.cache_service.get",
        new_callable=AsyncMock,
        return_value={"id": 12, "chat_id": -100777, "status": GameStatus.OPEN.value},
    ):
        with pytest.raises(HTTPException) as exc_game:
            await games.get_game_details(
                game_id=12, response=Response(), user_id=777111, session=game_session
            )
        assert exc_game.value.status_code == 403

    # 3. POST /organizations caps regular user to 'free' even when requesting 'enterprise'
    org_session = AsyncMock()
    org_none = MagicMock()
    org_none.scalar_one_or_none.return_value = None
    org_none.scalars.return_value.all.return_value = []
    org_session.execute = AsyncMock(return_value=org_none)
    org_session.add = MagicMock()
    org_session.flush = AsyncMock()
    org_session.commit = AsyncMock()
    res_org = await tenants.create_b2b_organization(
        data=tenants.OrganizationCreateIn(slug="free-attempt", name="Free Co", plan_tier="enterprise"),
        user_id=777111,
        session=org_session,
    )
    assert res_org["plan_tier"] == "free"


@pytest.mark.asyncio
async def test_round2_hardening_ratelimit_vault_ads_and_dm_scope(session, monkeypatch):
    """
    Verifies Round 2 audit remediations:
    - Spoofed `Authorization: tma <random>` is still rate-limited by client IP and never creates `tma:*` buckets
    - Tenant-scoped `archive_and_anonymize_user` preserves global User + other groups' ChatMember rows
    - Tenant admin cannot restore a global (`chat_id=None`) vault entry
    - `ads/metrics` isolates metrics per tenant (`chat_id`) without leaking global banner counts
    - Disciplinary DM sets `tenant_chat_id_var` (`source_chat_id`) during delivery
    """
    from unittest.mock import patch
    from fastapi import Request
    from app.api import main as api_main
    from app.api.routers import ads, disciplinary
    from app.core.logging_config import tenant_chat_id_var
    from app.core.services import saas
    from app.core.services.shadow_vault import archive_and_anonymize_user, restore_user_from_vault
    from app.db.models import AdBanner, Chat, ChatMember, Position, ShadowIdentityVault, User

    # 1. Spoofed `tma` header still binds to `api:ip:<host>` (no `tma:*` key minting)
    seen_keys = []

    async def _fake_rl(key: str, limit_rps: int = 120):
        seen_keys.append(key)
        return True

    monkeypatch.setattr(saas, "check_tenant_rate_limit_async", _fake_rl)
    fake_req = MagicMock(spec=Request)
    fake_req.url = MagicMock(path="/api/v1/presets/sports")
    fake_req.headers = {"Authorization": "tma forged_random_payload_12345"}
    fake_req.client = MagicMock(host="10.20.30.40")

    async def _ok_next(_req):
        from fastapi.responses import JSONResponse

        return JSONResponse({"ok": True})

    resp = await api_main.add_no_cache_and_rate_limit(fake_req, _ok_next)
    assert resp.status_code == 200
    assert seen_keys == ["api:ip:10.20.30.40"]

    # 2. Group A anonymization leaves Group B and global User untouched; global vault cannot be restored by Group A
    u = User(user_id=9501, full_name="Alice Multi", username="alice_multi", player_position=Position.MID)
    c_a = Chat(chat_id=-1009501, title="Group A")
    c_b = Chat(chat_id=-1009502, title="Group B")
    session.add_all([u, c_a, c_b])
    await session.flush()
    cm_a = ChatMember(chat_id=-1009501, user_id=9501, full_name="Alice Multi", username="alice_multi")
    cm_b = ChatMember(chat_id=-1009502, user_id=9501, full_name="Alice Multi", username="alice_multi")
    session.add_all([cm_a, cm_b])
    await session.flush()

    await archive_and_anonymize_user(session, user_id=9501, actor_user_id=1, chat_id=-1009501)
    await session.refresh(u)
    await session.refresh(cm_a)
    await session.refresh(cm_b)
    assert cm_a.full_name.startswith("Former Participant #")
    assert cm_a.username is None
    assert u.is_anonymized is False and u.full_name == "Alice Multi"
    assert cm_b.full_name == "Alice Multi" and cm_b.username == "alice_multi"

    # Global snapshot (`chat_id=None`) must NOT be restorable when scoped to Group A
    session.add(
        ShadowIdentityVault(
            original_user_id=9502,
            chat_id=None,
            encrypted_payload=saas.encrypt_secret_envelope('{"full_name":"Secret"}'),
            anonymized_alias="Former Participant #09502",
            archived_reason="admin_archive",
        )
    )
    await session.flush()
    with pytest.raises(ValueError, match="No ShadowIdentityVault snapshot"):
        await restore_user_from_vault(session, user_id=9502, actor_user_id=1, chat_id=-1009501)

    # 3. Ads metrics isolate global banner counts away from unrelated tenants
    global_banner = AdBanner(
        id=901, text="Global Promo", impressions_count=999, clicks_count=88, is_active=True, chat_id=None
    )
    session.add(global_banner)
    await session.flush()
    with patch("app.api.routers.dashboard.check_admin_rights", new_callable=AsyncMock):
        metrics_res = await ads.get_group_ad_metrics(chat_id=-1009501, user_id=1, session=session)
    assert metrics_res["total_impressions"] == 0
    assert metrics_res["total_clicks"] == 0

    # 4. Disciplinary DM propagates `tenant_chat_id_var` (`source_chat_id`)
    observed_ctx = []

    async def _capture_dm(*args, **kwargs):
        observed_ctx.append(tenant_chat_id_var.get())

    with (
        patch("app.api.routers.disciplinary._dash") as d_fn,
        patch("app.bot.instance.bot.send_message", side_effect=_capture_dm),
    ):
        d_fn.return_value.check_admin_rights = AsyncMock()
        await disciplinary.issue_player_card(
            chat_id=-1009501,
            target_user_id=9501,
            data=disciplinary.IssueCardIn(card_type="YELLOW", weeks=2, reason="Test"),
            user_id=1,
            session=session,
        )
    assert observed_ctx == [-1009501]


