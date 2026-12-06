from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import get_user_from_header
from app.config import settings
from app.core.timezone import format_tenant_dt
from app.db.database import get_session
from app.db.models import BotOutboundLog, Chat, ChatAdmin, ChatMember, PlayerProfile, User

router = APIRouter(tags=["dashboard-bot-logs"])


def _dash():
    import app.api.routers.dashboard as dash_mod

    return dash_mod


@router.get("/groups/{chat_id}/bot-logs")
async def get_group_bot_logs(
    chat_id: int,
    direction: Annotated[Optional[str], Query()] = None,
    status: Annotated[Optional[str], Query()] = None,
    content_type: Annotated[Optional[str], Query()] = None,
    target_user_id: Annotated[Optional[int], Query()] = None,
    search: Annotated[Optional[str], Query()] = None,
    scope: Annotated[str, Query()] = "group",
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    user_id: int = Depends(get_user_from_header),
    session: AsyncSession = Depends(get_session),
):
    """
    Returns tenant-scoped outbound Telegram bot audit logs (`BotOutboundLog`)
    so admins can inspect DMs, group posts, file deliveries, and errors from Mini App.
    """
    await _dash().check_admin_rights(chat_id, user_id, session=session)

    caller = await session.get(User, user_id)
    is_superadmin = bool(
        user_id == settings.system_owner_id
        or user_id in settings.admin_ids
        or (caller and getattr(caller, "is_superadmin", False))
    )
    use_global_scope = scope == "all" and is_superadmin

    chat_obj = await session.get(Chat, chat_id)
    chat_tz = getattr(chat_obj, "timezone", None) if isinstance(chat_obj, Chat) else None

    filters = []

    if not use_global_scope:
        allowed_targets: set[int] = {int(chat_id)}
        if chat_obj and getattr(chat_obj, "channel_id", None):
            allowed_targets.add(int(chat_obj.channel_id))

        prof_uids = (
            await session.execute(
                select(PlayerProfile.user_id).where(PlayerProfile.chat_id == chat_id)
            )
        ).scalars().all()
        member_uids = (
            await session.execute(
                select(ChatMember.user_id).where(ChatMember.chat_id == chat_id)
            )
        ).scalars().all()
        admin_uids = (
            await session.execute(
                select(ChatAdmin.user_id).where(ChatAdmin.chat_id == chat_id)
            )
        ).scalars().all()
        allowed_targets.update(int(uid) for uid in prof_uids if uid is not None)
        allowed_targets.update(int(uid) for uid in member_uids if uid is not None)
        allowed_targets.update(int(uid) for uid in admin_uids if uid is not None)

        filters.append(BotOutboundLog.target_chat_id.in_(allowed_targets))

    if direction in ("dm", "group_post"):
        filters.append(BotOutboundLog.direction == direction)
    if status in ("sent", "failed"):
        filters.append(BotOutboundLog.status == status)
    if content_type:
        filters.append(BotOutboundLog.content_type == content_type)
    if target_user_id is not None:
        filters.append(BotOutboundLog.target_chat_id == int(target_user_id))

    if search and search.strip():
        q_raw = search.strip()
        q_clean = q_raw.lstrip("@")
        like_pat = f"%{q_raw}%"
        search_clauses = [
            BotOutboundLog.text_preview.ilike(like_pat),
            BotOutboundLog.file_name.ilike(like_pat),
            BotOutboundLog.error_detail.ilike(like_pat),
        ]
        try:
            search_clauses.append(BotOutboundLog.target_chat_id == int(q_raw))
        except ValueError:
            pass

        matched_users = (
            await session.execute(
                select(User.user_id).where(
                    or_(
                        User.full_name.ilike(like_pat),
                        User.username.ilike(f"%{q_clean}%"),
                    )
                )
            )
        ).scalars().all()
        if matched_users:
            search_clauses.append(BotOutboundLog.target_chat_id.in_(matched_users))

        matched_chats = (
            await session.execute(
                select(Chat.chat_id).where(Chat.title.ilike(like_pat))
            )
        ).scalars().all()
        if matched_chats:
            search_clauses.append(BotOutboundLog.target_chat_id.in_(matched_chats))

        filters.append(or_(*search_clauses))

    total_stmt = select(func.count(BotOutboundLog.id)).where(*filters)
    total = int((await session.execute(total_stmt)).scalar() or 0)

    rows_stmt = (
        select(BotOutboundLog)
        .where(*filters)
        .order_by(BotOutboundLog.created_at.desc(), BotOutboundLog.id.desc())
        .offset(offset)
        .limit(limit)
    )
    logs = (await session.execute(rows_stmt)).scalars().all()

    user_ids_needed = {int(r.target_chat_id) for r in logs if r.target_chat_id > 0}
    chat_ids_needed = {int(r.target_chat_id) for r in logs if r.target_chat_id < 0}

    users_map: dict[int, User] = {}
    if user_ids_needed:
        u_rows = (
            await session.execute(select(User).where(User.user_id.in_(user_ids_needed)))
        ).scalars().all()
        users_map = {int(u.user_id): u for u in u_rows}

    chats_map: dict[int, Chat] = {}
    if chat_ids_needed:
        c_rows = (
            await session.execute(
                select(Chat).where(
                    or_(
                        Chat.chat_id.in_(chat_ids_needed),
                        Chat.channel_id.in_(chat_ids_needed),
                    )
                )
            )
        ).scalars().all()
        for c in c_rows:
            chats_map[int(c.chat_id)] = c
            if getattr(c, "channel_id", None) is not None:
                chats_map[int(c.channel_id)] = c

    items = []
    for row in logs:
        tid = int(row.target_chat_id)
        if tid > 0:
            u_obj = users_map.get(tid)
            rec_name = (u_obj.full_name if u_obj else None) or f"User #{tid}"
            rec_username = u_obj.username if u_obj else None
        else:
            c_obj = chats_map.get(tid)
            rec_name = (c_obj.title if c_obj else None) or f"Chat {tid}"
            rec_username = None

        items.append(
            {
                "id": row.id,
                "target_chat_id": tid,
                "direction": row.direction,
                "method": row.method,
                "content_type": row.content_type,
                "file_name": row.file_name,
                "text_preview": row.text_preview,
                "status": row.status,
                "error_detail": row.error_detail,
                "telegram_message_id": row.telegram_message_id,
                "request_id": row.request_id,
                "duration_ms": row.duration_ms,
                "recipient_name": rec_name,
                "recipient_username": rec_username,
                "created_at": row.created_at.isoformat() if row.created_at else None,
                "created_at_local": format_tenant_dt(
                    row.created_at, "%d.%m.%Y %H:%M:%S", tz_name=chat_tz
                ),
            }
        )

    return {
        "items": items,
        "total": total,
        "has_more": (offset + len(items)) < total,
        "is_superadmin": is_superadmin,
    }
