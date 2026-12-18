from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

from fastapi import HTTPException
import pytest

from app.api.routers import tenants, users
from app.core.services.shadow_vault import archive_and_anonymize_user, restore_user_from_vault
from app.db.models import (
    AdBanner,
    AdBannerEvent,
    Chat,
    ChatMember,
    Organization,
    OrganizationMember,
    PlayerProfile,
    Position,
    ShadowIdentityVault,
    User,
)
from app.core.services.member_tracking import track_chat_member
from app.scheduler.tasks import enforce_data_retention_policy


@pytest.mark.asyncio
async def test_gdpr_self_export_and_hot_pii_anonymization(session):
    user = User(
        user_id=71001,
        full_name="Jan Novak",
        username="jannovak",
        player_position=Position.CM,
    )
    chat = Chat(chat_id=-10071001, title="Test GDPR Club")
    org = Organization(slug="gdpr-org", name="GDPR Org")
    session.add_all([user, chat, org])
    await session.flush()

    session.add_all(
        [
            PlayerProfile(user_id=71001, chat_id=-10071001, rating=120),
            ChatMember(
                chat_id=-10071001,
                user_id=71001,
                full_name="Jan Novak",
                username="jannovak",
                admin_note="Sensitive medical/late note",
                loyalty_card_id="CARD-999",
                is_registered=True,
            ),
            OrganizationMember(
                organization_id=org.id,
                user_id=71001,
                work_email="jan.novak@corp.example",
            ),
        ]
    )
    await session.commit()

    # 1. Art. 15/20 Data Portability Export
    exported = await users.export_my_personal_data(user_id=71001, session=session)
    assert exported["user"]["full_name"] == "Jan Novak"
    assert exported["chat_memberships"][0]["loyalty_card_id"] == "CARD-999"
    assert exported["organization_memberships"][0]["work_email"] == "jan.novak@corp.example"

    # 2. Art. 17 Irreversible Self-Service Erasure -> hot PII wiped, no decryptable Vault snapshot stored
    del_res = await users.delete_or_anonymize_my_account(user_id=71001, session=session)
    assert del_res["status"] == "erased"
    assert del_res["irreversible"] is True

    await session.refresh(user)
    assert user.is_anonymized is True
    assert user.full_name.startswith("Former Participant #")
    assert user.username is None

    cm = (
        await session.execute(
            ChatMember.__table__.select().where(ChatMember.user_id == 71001)
        )
    ).first()
    assert cm.admin_note is None
    assert cm.loyalty_card_id is None
    assert cm.username is None

    om = (
        await session.execute(
            OrganizationMember.__table__.select().where(OrganizationMember.user_id == 71001)
        )
    ).first()
    assert om.work_email is None

    # 3. Restore must fail because self-erasure leaves no ShadowIdentityVault snapshot
    with pytest.raises(ValueError, match="No ShadowIdentityVault snapshot"):
        await restore_user_from_vault(session, user_id=71001, actor_user_id=71001)

    # 4. Passive chat tracking MUST NOT re-de-anonymize erased users
    await track_chat_member(
        session=session,
        chat_id=-10071001,
        user_id=71001,
        username="leaked_handle",
        full_name="Jan Novak Leaked",
    )
    cm_after = (
        await session.execute(
            ChatMember.__table__.select().where(ChatMember.user_id == 71001)
        )
    ).first()
    assert cm_after.full_name.startswith("Former Participant #")
    assert cm_after.username is None


@pytest.mark.asyncio
async def test_tenant_isolation_for_search_and_leaderboard(session):
    c1 = Chat(chat_id=-1008001, title="Group Alpha")
    c2 = Chat(chat_id=-1008002, title="Group Beta")
    u1 = User(user_id=8001, full_name="Alice Shared", username="alice", player_position=Position.ST)
    u2 = User(user_id=8002, full_name="Bob Outsider", username="bob_secret", player_position=Position.GK)
    session.add_all([c1, c2, u1, u2])
    await session.flush()
    session.add_all(
        [
            PlayerProfile(user_id=8001, chat_id=-1008001, rating=100),
            PlayerProfile(user_id=8002, chat_id=-1008002, rating=100),
        ]
    )
    await session.commit()

    # Cross-tenant search must NOT leak Bob Outsider from Group Beta to Alice
    res = await users.search_users(query="Bob", user_id=8001, session=session)
    assert res == []

    # Cross-tenant leaderboard access must raise 403
    with pytest.raises(HTTPException) as exc_info:
        await users.get_leaderboard(chat_id=-1008002, user_id=8001, session=session)
    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_enforce_data_retention_policy_purges_expired_records(session):
    chat = Chat(
        chat_id=-1008100,
        title="Retention Club",
        policy={"data_retention_months": 6},
    )
    banner = AdBanner(id=501, text="Promo", is_active=True)
    session.add_all([chat, banner])
    await session.flush()

    old_ts = datetime.now(timezone.utc) - timedelta(days=250)
    recent_ts = datetime.now(timezone.utc) - timedelta(days=10)

    session.add_all(
        [
            ChatMember(
                chat_id=-1008100,
                user_id=9101,
                full_name="Old Left User",
                status="left",
                first_seen_at=old_ts,
                last_seen_at=old_ts,
            ),
            ChatMember(
                chat_id=-1008100,
                user_id=9102,
                full_name="Active Member",
                status="member",
                first_seen_at=old_ts,
                last_seen_at=old_ts,
            ),
            AdBannerEvent(
                banner_id=501,
                chat_id=-1008100,
                user_id=9101,
                event_type="click",
                created_at=old_ts,
            ),
            AdBannerEvent(
                banner_id=501,
                chat_id=-1008100,
                user_id=9102,
                event_type="impression",
                created_at=recent_ts,
            ),
            ShadowIdentityVault(
                original_user_id=9101,
                chat_id=-1008100,
                encrypted_payload="expired-ciphertext",
                anonymized_alias="Former Participant #09101",
                archived_reason="admin_archive",
                archived_at=datetime.now(timezone.utc) - timedelta(days=45),
            ),
        ]
    )
    await session.commit()

    stats = await enforce_data_retention_policy(session=session)
    assert stats["purged_members"] == 1
    assert stats["purged_events"] == 1
    assert stats["purged_vault_entries"] == 1


def test_vault_key_fails_closed_in_production_without_master_key(monkeypatch):
    from app.config import settings
    from app.core.services.saas import _derive_fernet_key

    monkeypatch.setattr(settings, "app_env", "production")
    monkeypatch.setattr(settings, "vault_master_key", "")
    with pytest.raises(RuntimeError, match="VAULT_MASTER_KEY"):
        _derive_fernet_key()


@pytest.mark.asyncio
async def test_csv_export_neutralizes_formula_injection(monkeypatch):
    dash_mock = MagicMock()
    dash_mock.check_admin_rights = AsyncMock()
    monkeypatch.setattr(tenants, "_dash", lambda: dash_mock)

    game = MagicMock(id=1, sequence_number=1, date_time=None, location="=CMD()", price=100)
    signup = MagicMock(status="active", team=None, is_paid=True, is_late=False)
    user = MagicMock(user_id=42, full_name="=HYPERLINK(\"http://evil\")", username="+evil")
    stats = MagicMock(goals=1, assists=0, is_mvp=False)

    session = AsyncMock()
    session.get.return_value = Chat(chat_id=-100, title="Club", currency="CZK")
    exec_res = MagicMock()
    exec_res.all.return_value = [(game, signup, user, stats)]
    session.execute.return_value = exec_res

    resp = await tenants.export_group_attendance_csv(chat_id=-100, user_id=1, session=session)
    csv_text = resp.body.decode("utf-8")
    assert "'=CMD()" in csv_text
    assert "'=HYPERLINK" in csv_text
    assert "'+evil" in csv_text
