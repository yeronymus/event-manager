import json
from typing import Any, Dict, Optional

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.services.audit import record_audit_log
from app.core.services.saas import decrypt_secret_envelope, encrypt_secret_envelope
from app.db.models import Chat, ChatMember, OrganizationMember, Position, ShadowIdentityVault, User

ANONYMIZED_ALIAS_PREFIX = "Former Participant #"


def is_anonymized_alias(name: Optional[str]) -> bool:
    """Returns True if the stored name matches a redacted GDPR alias."""
    return isinstance(name, str) and name.startswith(ANONYMIZED_ALIAS_PREFIX)


async def archive_and_anonymize_user(
    session: AsyncSession,
    user_id: int,
    actor_user_id: Optional[int] = None,
    organization_id: Optional[int] = None,
    chat_id: Optional[int] = None,
    reason: str = "gdpr_erasure",
) -> Dict[str, Any]:
    """
    Two-tier GDPR & Archival Identity Vault workflow:
    1. Captures the user's complete identity and historical metadata into an encrypted
       `ShadowIdentityVault` record (cold vault).
    2. Anonymizes the public `User` and `ChatMember` records in the hot production schema
       (`Former Participant #ID`) without deleting foreign-key references in `Signup`,
       `GameStats`, or `RatingHistory`.
    """
    user = await session.get(User, user_id)
    if not user:
        raise ValueError(f"User {user_id} not found")

    pos_val = (
        user.player_position.value
        if hasattr(user.player_position, "value")
        else str(user.player_position or "CM")
    )
    cm_stmt = select(ChatMember).where(ChatMember.user_id == user_id)
    if chat_id is not None:
        cm_stmt = cm_stmt.where(ChatMember.chat_id == chat_id)
    cm_rows = (await session.execute(cm_stmt)).scalars().all()

    if chat_id is None and getattr(user, "is_anonymized", False):
        return {
            "status": "already_anonymized",
            "user_id": user_id,
            "anonymized_alias": user.full_name,
        }
    if chat_id is not None and cm_rows and all(
        (getattr(cm, "full_name", None) or "").startswith("Former Participant #")
        for cm in cm_rows
    ):
        return {
            "status": "already_anonymized",
            "user_id": user_id,
            "anonymized_alias": cm_rows[0].full_name,
        }

    org_rows = []
    if chat_id is None or organization_id is not None:
        org_stmt = select(OrganizationMember).where(OrganizationMember.user_id == user_id)
        if organization_id is not None:
            org_stmt = org_stmt.where(OrganizationMember.organization_id == organization_id)
        org_rows = (await session.execute(org_stmt)).scalars().all()

    snapshot = {
        "user_id": user.user_id,
        "full_name": user.full_name,
        "username": user.username,
        "player_position": pos_val,
        "alt_positions": list(user.alt_positions or []),
        "rating": user.rating,
        "games_played": user.games_played,
        "stats_matches": user.stats_matches,
        "stats_mvp": user.stats_mvp,
        "has_multisport_card": bool(getattr(user, "has_multisport_card", False)),
        "chat_member_pii": {
            str(cm.chat_id): {
                "full_name": cm.full_name,
                "username": cm.username,
                "admin_note": getattr(cm, "admin_note", None),
                "loyalty_card_id": getattr(cm, "loyalty_card_id", None),
            }
            for cm in cm_rows
        },
        "org_member_emails": {
            str(om.organization_id): om.work_email
            for om in org_rows
            if getattr(om, "work_email", None)
        },
    }

    encrypted_blob = encrypt_secret_envelope(json.dumps(snapshot, ensure_ascii=False))
    alias = f"{ANONYMIZED_ALIAS_PREFIX}{abs(int(user_id)) % 100000:05d}"

    vault_entry = ShadowIdentityVault(
        original_user_id=user_id,
        organization_id=organization_id,
        chat_id=chat_id,
        encrypted_payload=encrypted_blob,
        anonymized_alias=alias,
        archived_reason=reason,
        archived_by_user_id=actor_user_id,
    )
    session.add(vault_entry)

    # Global User fields are only overwritten on platform-wide archival (chat_id is None) so
    # an admin in Group A never wipes Alice's public identity in Group B.
    if chat_id is None:
        user.full_name = alias
        user.username = None
        user.is_anonymized = True

    for cm in cm_rows:
        cm.full_name = alias
        cm.username = None
        cm.admin_note = None
        cm.loyalty_card_id = None

    if chat_id is not None and not cm_rows:
        existing_chat = await session.get(Chat, chat_id)
        if existing_chat is not None:
            session.add(
                ChatMember(
                    chat_id=chat_id,
                    user_id=user_id,
                    full_name=alias,
                    username=None,
                    status="left",
                    is_registered=False,
                )
            )

    for om in org_rows:
        om.work_email = None

    record_audit_log(
        session,
        action="USER_ARCHIVED_TO_SHADOW_VAULT",
        actor_user_id=actor_user_id,
        chat_id=chat_id,
        target_type="user",
        target_id=user_id,
        payload={"anonymized_alias": alias, "reason": reason},
    )

    await session.flush()
    return {
        "status": "anonymized",
        "user_id": user_id,
        "anonymized_alias": alias,
        "vault_id": vault_entry.id,
    }


async def restore_user_from_vault(
    session: AsyncSession,
    user_id: int,
    actor_user_id: Optional[int] = None,
    chat_id: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Restores a previously anonymized user's real identity from the latest encrypted
    `ShadowIdentityVault` snapshot.
    """
    stmt = (
        select(ShadowIdentityVault)
        .where(ShadowIdentityVault.original_user_id == user_id)
        .order_by(ShadowIdentityVault.id.desc())
        .limit(1)
    )
    if chat_id is not None:
        stmt = (
            select(ShadowIdentityVault)
            .where(
                ShadowIdentityVault.original_user_id == user_id,
                ShadowIdentityVault.chat_id == chat_id,
            )
            .order_by(ShadowIdentityVault.id.desc())
            .limit(1)
        )
    vault_entry = (await session.execute(stmt)).scalar_one_or_none()
    if not vault_entry:
        raise ValueError(f"No ShadowIdentityVault snapshot found for user {user_id}")
    if vault_entry.archived_reason == "user_self_gdpr_erasure" and actor_user_id != user_id:
        raise PermissionError("Cannot restore a user who requested self-service GDPR erasure")
    if chat_id is not None and vault_entry.chat_id != chat_id:
        raise PermissionError("Vault snapshot belongs to a different tenant")

    decrypted_json = decrypt_secret_envelope(vault_entry.encrypted_payload)
    snapshot = json.loads(decrypted_json)

    user = await session.get(User, user_id)
    if not user:
        raise ValueError(f"User {user_id} not found")

    restored_full_name = snapshot.get("full_name") or user.full_name
    restored_username = snapshot.get("username")
    if chat_id is None:
        user.full_name = restored_full_name
        user.username = restored_username
        pos_str = snapshot.get("player_position", "CM")
        if pos_str in Position.__members__:
            user.player_position = Position[pos_str]
        user.alt_positions = snapshot.get("alt_positions", [])
        user.has_multisport_card = bool(snapshot.get("has_multisport_card", False))
        user.is_anonymized = False

    cm_pii = snapshot.get("chat_member_pii") or {}
    cm_stmt = select(ChatMember).where(ChatMember.user_id == user_id)
    if chat_id is not None:
        cm_stmt = cm_stmt.where(ChatMember.chat_id == chat_id)
    cm_rows = (await session.execute(cm_stmt)).scalars().all()
    for cm in cm_rows:
        saved_cm = cm_pii.get(str(cm.chat_id))
        if isinstance(saved_cm, dict):
            cm.full_name = saved_cm.get("full_name") or restored_full_name
            cm.username = saved_cm.get("username", restored_username)
            if "admin_note" in saved_cm:
                cm.admin_note = saved_cm["admin_note"]
            if "loyalty_card_id" in saved_cm:
                cm.loyalty_card_id = saved_cm["loyalty_card_id"]
        else:
            cm.full_name = restored_full_name
            cm.username = restored_username

    if chat_id is None:
        org_emails = snapshot.get("org_member_emails") or {}
        if org_emails:
            org_rows = (
                await session.execute(select(OrganizationMember).where(OrganizationMember.user_id == user_id))
            ).scalars().all()
            for om in org_rows:
                if str(om.organization_id) in org_emails:
                    om.work_email = org_emails[str(om.organization_id)]

    record_audit_log(
        session,
        action="USER_RESTORED_FROM_SHADOW_VAULT",
        actor_user_id=actor_user_id,
        chat_id=chat_id,
        target_type="user",
        target_id=user_id,
        payload={"status": "restored"},
    )

    await session.flush()
    return {
        "status": "restored",
        "user_id": user_id,
        "full_name": user.full_name,
        "username": user.username,
    }


async def erase_user_permanently(
    session: AsyncSession,
    user_id: int,
    actor_user_id: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Irreversible GDPR Art. 17 self-service erasure workflow:
    - Anonymizes all hot PII (`User`, `ChatMember`, `OrganizationMember`) while preserving
      non-PII foreign-key statistics (`Signup`, `GameStats`, `RatingHistory`).
    - Permanently purges any existing `ShadowIdentityVault` recovery snapshots so erased
      personal identity can never be re-identified or restored.
    """
    user = await session.get(User, user_id)
    if not user:
        raise ValueError(f"User {user_id} not found")

    alias = f"Former Participant #{abs(int(user_id)) % 100000:05d}"

    await session.execute(
        delete(ShadowIdentityVault).where(ShadowIdentityVault.original_user_id == user_id)
    )

    user.full_name = alias
    user.username = None
    user.is_anonymized = True

    cm_rows = (
        await session.execute(select(ChatMember).where(ChatMember.user_id == user_id))
    ).scalars().all()
    for cm in cm_rows:
        cm.full_name = alias
        cm.username = None
        cm.admin_note = None
        cm.loyalty_card_id = None

    org_rows = (
        await session.execute(
            select(OrganizationMember).where(OrganizationMember.user_id == user_id)
        )
    ).scalars().all()
    for om in org_rows:
        om.work_email = None

    record_audit_log(
        session,
        action="USER_GDPR_ERASED_PERMANENTLY",
        actor_user_id=actor_user_id or user_id,
        chat_id=None,
        target_type="user",
        target_id=user_id,
        payload={"anonymized_alias": alias, "irreversible": True},
    )

    await session.flush()
    return {
        "status": "erased",
        "user_id": user_id,
        "anonymized_alias": alias,
        "irreversible": True,
    }
