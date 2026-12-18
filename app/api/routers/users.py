import datetime
import inspect
import json
import logging
import urllib.parse

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy import desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import get_user_from_header, verify_tenant_membership
from app.core.domain.sport_presets import get_sport_preset
from app.core.domain.tenant_policy import (
    resolve_billing_mode,
    resolve_effective_modules,
    resolve_tenant_policy,
)
from app.core.i18n import normalize_locale_code
from app.core.repositories.user_repository import UserRepository
from app.core.services.cache import cache_service
from app.core.services.shadow_vault import is_anonymized_alias
from app.db.database import get_session
from app.db.models import (
    Chat,
    ChatAdmin,
    ChatMember,
    Game,
    GameStats,
    GameStatus,
    PlayerCard,
    PlayerProfile,
    Position,
    RatingHistory,
    Signup,
    SignupStatus,
    User,
)

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/chat/{chat_id}/admins")
async def get_chat_admins(
    chat_id: int,
    user_id: int = Depends(get_user_from_header),
    session: AsyncSession = Depends(get_session),
):
    await verify_tenant_membership(chat_id, user_id, session)
    cache_key = f"chat_admins_tg:{chat_id}"
    try:
        cached = await cache_service.get(cache_key)
        if isinstance(cached, list):
            return cached
    except Exception:
        pass

    try:
        from app.bot.instance import bot

        admins = await bot.get_chat_administrators(chat_id)

        admin_user_ids = [a.user.id for a in admins if not a.user.is_bot]
        users_map = {}
        if admin_user_ids:
            res = await session.execute(select(User).where(User.user_id.in_(admin_user_ids)))
            users_map = {u.user_id: u for u in res.scalars().all()}

        result = []
        for a in admins:
            if not a.user.is_bot:
                db_user = users_map.get(a.user.id)
                first_name = db_user.full_name if db_user else a.user.first_name
                username = db_user.username if db_user else a.user.username
                result.append(
                    {
                        "id": a.user.id,
                        "first_name": first_name,
                        "username": username,
                    }
                )
        try:
            await cache_service.set(cache_key, result, ttl=120)
        except Exception:
            pass
        return result
    except Exception as e:
        logger.error(f"Failed to fetch admins: {e}")
        raise HTTPException(status_code=400, detail="Failed to fetch admins")


@router.get("/chats")
async def get_chats(
    user_id: int = Depends(get_user_from_header),
    session: AsyncSession = Depends(get_session),
):
    """Returns active chats for the Mini-App scoped to the caller's tenant memberships."""
    from app.config import settings
    from app.db.models import ChatAdmin

    games_sub = (
        select(Game.chat_id, func.count(Game.id).label("game_count")).group_by(Game.chat_id)
    ).subquery()

    stmt = (
        select(Chat)
        .outerjoin(games_sub, Chat.chat_id == games_sub.c.chat_id)
        .where(Chat.chat_id != -1000000000001)
        .where(~Chat.title.ilike("%unknown%"))
    )

    if user_id not in settings.admin_ids and user_id != settings.system_owner_id:
        admin_chats_sq = select(ChatAdmin.chat_id).where(ChatAdmin.user_id == user_id)
        profile_chats_sq = select(PlayerProfile.chat_id).where(PlayerProfile.user_id == user_id)
        signup_chats_sq = (
            select(Game.chat_id)
            .join(Signup, Signup.game_id == Game.id)
            .where(Signup.user_id == user_id)
        )
        superadmin_sq = select(User.user_id).where(
            User.user_id == user_id, User.is_superadmin == True  # noqa: E712
        )
        stmt = stmt.where(
            or_(
                Chat.chat_id.in_(admin_chats_sq),
                Chat.chat_id.in_(profile_chats_sq),
                Chat.chat_id.in_(signup_chats_sq),
                superadmin_sq.exists(),
            )
        )

    stmt = stmt.order_by(desc(func.coalesce(games_sub.c.game_count, 0)), Chat.chat_id.desc())
    result = await session.execute(stmt)
    chats = result.scalars().all()

    out = []
    for c in chats:
        norm_lang = normalize_locale_code(c.language, default="en")
        sport_code = (
            c.sport_type
            if isinstance(getattr(c, "sport_type", None), str)
            else "football"
        )
        preset = get_sport_preset(sport_code)
        modules = resolve_effective_modules(c)
        terminology = preset.localized_terminology(norm_lang)
        out.append(
            {
                "id": c.chat_id,
                "chat_id": c.chat_id,
                "title": c.title,
                "type": getattr(c, "chat_type", "supergroup"),
                "is_active": c.is_active,
                "language": norm_lang,
                "currency": getattr(c, "currency", None) or "CZK",
                "timezone": getattr(c, "timezone", None) or "Europe/Prague",
                "sport_type": preset.code,
                "preset_category": preset.category,
                "preset_icon": preset.icon,
                "preset_name": preset.localized_name(norm_lang),
                "modules": modules,
                "terminology": terminology,
                "roles": preset.roles,
                "has_goalkeeper": preset.has_goalkeeper,
                "card_system_enabled": preset.card_system_enabled,
                "billing_mode": resolve_billing_mode(getattr(c, "billing_mode", None)).value,
                "policy": resolve_tenant_policy(c).model_dump(),
                "payment_info": c.payment_info,
                "default_location": c.default_location,
                "default_price": c.default_price,
                "default_team_count": c.default_team_count,
                "default_max_players": c.default_max_players,
                "default_main_players_count": c.default_main_players_count,
                "default_duration": c.default_duration,
                "default_gk_hours": c.default_gk_hours,
                "default_registration_hours": c.default_registration_hours,
                "default_signup_limit": c.default_signup_limit,
            }
        )
    return out


@router.get("/users/search")
async def search_users(
    query: str,
    chat_id: int | None = None,
    user_id: int = Depends(get_user_from_header),
    session: AsyncSession = Depends(get_session),
):
    from app.config import settings
    from app.db.models import ChatAdmin

    caller = await session.get(User, user_id)
    is_privileged = (
        user_id == settings.system_owner_id
        or user_id in settings.admin_ids
        or bool(caller and getattr(caller, "is_superadmin", False))
    )

    if chat_id is not None and not is_privileged:
        await verify_tenant_membership(chat_id, user_id, session=session)

    user_repo = UserRepository(session)
    users = await user_repo.search_users(query)

    if not is_privileged:
        if chat_id is not None:
            allowed_chats = set(_resolve_chat_ids(chat_id))
        else:
            prof_chats = (
                await session.execute(
                    select(PlayerProfile.chat_id).where(PlayerProfile.user_id == user_id)
                )
            ).scalars().all()
            admin_chats = (
                await session.execute(
                    select(ChatAdmin.chat_id).where(ChatAdmin.user_id == user_id)
                )
            ).scalars().all()
            allowed_chats = set(prof_chats) | set(admin_chats)

        if not allowed_chats:
            users = [u for u in users if u.user_id == user_id]
        else:
            candidate_ids = [u.user_id for u in users]
            if candidate_ids:
                shared_ids = set(
                    (
                        await session.execute(
                            select(PlayerProfile.user_id).where(
                                PlayerProfile.chat_id.in_(allowed_chats),
                                PlayerProfile.user_id.in_(candidate_ids),
                            )
                        )
                    ).scalars().all()
                ) | {user_id}
                users = [u for u in users if u.user_id in shared_ids]

    return [
        {
            "id": u.user_id,
            "name": u.full_name,
            "username": u.username,
            "position": u.player_position.value if u.player_position else "DEF",
        }
        for u in users
    ]


def _resolve_chat_ids(chat_id: int) -> list[int]:
    """Resolves chat_id variations including legacy positive IDs."""
    chat_id_str = str(chat_id)
    alt_chat_id = (
        int(chat_id_str.replace("-100", "-"))
        if "-100" in chat_id_str
        else int("-100" + chat_id_str.replace("-", ""))
    )
    return list(set([chat_id, alt_chat_id, abs(chat_id), abs(alt_chat_id)]))


async def _fetch_profile_summary(session: AsyncSession, user_id: int, chat_ids: list[int]):
    """Fetches rating, games played count, MVP count, and total goals for a profile."""
    profile = await session.scalar(
        select(PlayerProfile).where(
            PlayerProfile.user_id == user_id, PlayerProfile.chat_id.in_(chat_ids)
        )
    )

    games_count_res = await session.scalar(
        select(func.count(func.distinct(Game.id)))
        .join(Signup, Signup.game_id == Game.id)
        .where(
            Signup.user_id == user_id,
            Game.chat_id.in_(chat_ids),
            Signup.status.in_([SignupStatus.ACTIVE, SignupStatus.RESERVE]),
        )
    )
    games_played = (
        games_count_res
        if games_count_res and games_count_res > 0
        else (profile.games_played if profile else 0)
    )

    total_goals = await session.scalar(
        select(func.sum(GameStats.goals))
        .join(Game, Game.id == GameStats.game_id)
        .where(GameStats.user_id == user_id, Game.chat_id.in_(chat_ids))
    )

    mvps = profile.stats_mvp if profile else 0
    rating = profile.rating if profile else 100

    return rating, games_played, mvps, int(total_goals or 0)


@router.get("/users/me/profile")
async def get_my_profile(
    chat_id: int,
    user_id: int = Depends(get_user_from_header),
    authorization: str | None = Header(None),
    session: AsyncSession = Depends(get_session),
):
    chat_ids = _resolve_chat_ids(chat_id)
    user = await session.get(User, user_id)

    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    try:
        if authorization and authorization.startswith("tma ") and getattr(user, "is_anonymized", False) is not True:
            raw_init = authorization.split(" ", 1)[1]
            params = dict(urllib.parse.parse_qsl(raw_init))
            if "user" in params:
                tg_u = json.loads(params["user"])
                cur_un = tg_u.get("username")
                if cur_un and user.username != cur_un:
                    user.username = cur_un
                    await session.commit()
    except Exception:
        pass

    rating, games_played, mvps, total_goals = await _fetch_profile_summary(
        session, user_id, chat_ids
    )

    card_res = await session.execute(
        select(PlayerCard)
        .where(
            PlayerCard.user_id == user_id,
            PlayerCard.chat_id.in_(chat_ids),
            PlayerCard.is_active == True,
            PlayerCard.expires_at > func.now(),
        )
        .order_by(PlayerCard.id.desc())
        .limit(1)
    )
    active_card_obj = card_res.scalar_one_or_none()
    if inspect.iscoroutine(active_card_obj):
        active_card_obj = await active_card_obj
    active_card_data = None
    if (
        active_card_obj
        and isinstance(active_card_obj, PlayerCard)
        and hasattr(getattr(active_card_obj, "expires_at", None), "date")
    ):
        days_left = max(0, (active_card_obj.expires_at.date() - datetime.date.today()).days)
        active_card_data = {
            "id": active_card_obj.id,
            "card_type": active_card_obj.card_type,
            "weeks": active_card_obj.weeks,
            "reason": active_card_obj.reason,
            "expires_at": active_card_obj.expires_at.isoformat(),
            "days_left": days_left,
        }

    user_lang = normalize_locale_code(getattr(user, "language", None), default="en")

    return {
        "user_id": user.user_id,
        "name": user.full_name,
        "username": user.username,
        "position": user.player_position.value if user.player_position else "DEF",
        "alt_positions": user.alt_positions or [],
        "rating": rating,
        "games_played": games_played,
        "mvp_count": mvps,
        "total_goals": total_goals,
        "language": user_lang,
        "active_card": active_card_data,
    }


@router.get("/chats/{chat_id}/leaderboard")
async def get_leaderboard(
    chat_id: int,
    user_id: int = Depends(get_user_from_header),
    session: AsyncSession = Depends(get_session),
):
    """Returns top players in the group for the Mini-App with goals."""
    await verify_tenant_membership(chat_id, user_id, session=session)
    chat_ids = _resolve_chat_ids(chat_id)

    goals_sub = (
        select(GameStats.user_id, func.sum(GameStats.goals).label("total_goals"))
        .join(Game, Game.id == GameStats.game_id)
        .where(Game.chat_id.in_(chat_ids))
        .group_by(GameStats.user_id)
    ).subquery()

    profiles = await session.execute(
        select(PlayerProfile, goals_sub.c.total_goals, User, ChatMember)
        .join(User, User.user_id == PlayerProfile.user_id)
        .outerjoin(goals_sub, PlayerProfile.user_id == goals_sub.c.user_id)
        .outerjoin(
            ChatMember,
            (ChatMember.user_id == User.user_id) & (ChatMember.chat_id == PlayerProfile.chat_id),
        )
        .where(PlayerProfile.chat_id.in_(chat_ids))
        .order_by(
            desc(PlayerProfile.rating),
            desc(PlayerProfile.games_played),
            desc(func.coalesce(goals_sub.c.total_goals, 0)),
            User.full_name.asc(),
        )
        .limit(500)
    )

    result = []
    for row in profiles.all():
        if len(row) == 4:
            p, goals, user, cm = row
        else:
            p, goals, user = row
            cm = None
        if user:
            eff_name = (
                cm.full_name
                if (cm is not None and is_anonymized_alias(getattr(cm, "full_name", None)))
                else user.full_name
            )
            result.append(
                {
                    "user_id": user.user_id,
                    "name": eff_name,
                    "rating": p.rating,
                    "games": p.games_played,
                    "goals": int(goals or 0),
                }
            )
    return result


@router.post("/users/me/profile")
async def update_my_profile(
    data: dict,
    user_id: int = Depends(get_user_from_header),
    session: AsyncSession = Depends(get_session),
):
    """Updates user's display name and/or positions (and syncs ChatMember full_name)."""
    new_pos = data.get("position")
    raw_name = data.get("name")
    alt_positions = data.get("alt_positions")

    if not new_pos and raw_name is None:
        raise HTTPException(status_code=400, detail="Position required")

    user = await session.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    if raw_name is not None:
        clean_name = str(raw_name).strip()
        if len(clean_name) < 2 or len(clean_name) > 64:
            raise HTTPException(status_code=400, detail="Name must be between 2 and 64 characters")
        user.full_name = clean_name
        from sqlalchemy import update
        from app.db.models import ChatMember

        await session.execute(
            update(ChatMember)
            .where(ChatMember.user_id == user_id)
            .values(full_name=clean_name)
        )

    if new_pos:
        try:
            user.player_position = Position(new_pos)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid position")

    if alt_positions is not None:
        user.alt_positions = alt_positions

    await session.commit()
    return {"status": "ok", "name": user.full_name}


@router.post("/users/register")
async def register_user(
    data: dict,
    user_id: int = Depends(get_user_from_header),
    session: AsyncSession = Depends(get_session),
):
    """Registers a new user and creates an initial profile if chat_id provided."""
    name = data.get("name")
    pos = data.get("position")
    chat_id = data.get("chat_id")
    alt_positions = data.get("alt_positions", [])

    if not name or not pos:
        raise HTTPException(status_code=400, detail="Name and position are required")

    user = await session.get(User, user_id)
    if not user:
        user = User(
            user_id=user_id,
            full_name=name,
            player_position=Position(pos),
            alt_positions=alt_positions,
            rating=100,
        )
        session.add(user)
    else:
        user.full_name = name
        user.player_position = Position(pos)
        user.alt_positions = alt_positions

    if chat_id:
        resolved_cids = _resolve_chat_ids(int(chat_id))
        chat_stmt = select(Chat).where(Chat.chat_id.in_(resolved_cids))
        chat = await session.scalar(chat_stmt)
        target_chat_id = chat.chat_id if chat else int(chat_id)

        # Verify that the caller is genuinely a member of the requested Telegram group
        # to prevent self-enrollment BOLA bypasses via arbitrary chat_id submission.
        is_group_member = False
        existing_cm = await session.scalar(
            select(ChatMember.id).where(
                ChatMember.chat_id.in_(resolved_cids),
                ChatMember.user_id == user_id,
                ChatMember.status.notin_(["left", "kicked"]),
            )
        )
        if existing_cm is not None:
            is_group_member = True
        else:
            existing_prof = await session.scalar(
                select(PlayerProfile.id).where(
                    PlayerProfile.chat_id.in_(resolved_cids),
                    PlayerProfile.user_id == user_id,
                )
            )
            if existing_prof is not None:
                is_group_member = True
            else:
                existing_adm = await session.scalar(
                    select(ChatAdmin.id).where(
                        ChatAdmin.chat_id.in_(resolved_cids),
                        ChatAdmin.user_id == user_id,
                    )
                )
                if existing_adm is not None:
                    is_group_member = True
                else:
                    try:
                        from app.bot.instance import bot

                        tg_member = await bot.get_chat_member(target_chat_id, user_id)
                        if getattr(tg_member, "status", None) in (
                            "member",
                            "administrator",
                            "creator",
                            "restricted",
                        ):
                            is_group_member = True
                    except Exception:
                        is_group_member = False

        if not is_group_member:
            raise HTTPException(
                status_code=403,
                detail="Access denied: user is not a verified member of this group",
            )

        stmt = select(PlayerProfile).where(
            PlayerProfile.user_id == user_id,
            PlayerProfile.chat_id == target_chat_id,
        )
        profile = await session.scalar(stmt)
        if not profile:
            profile = PlayerProfile(user_id=user_id, chat_id=target_chat_id, rating=100)
            session.add(profile)

    await session.commit()
    from app.core.services.member_tracking import sync_registered_user_to_chat_members

    await sync_registered_user_to_chat_members(
        session=session,
        user_id=user_id,
        full_name=name,
        username=user.username if user else None,
    )
    return {"status": "ok", "user_id": user_id}


async def _fetch_history_details(session: AsyncSession, game_ids: list[int], user_id: int):
    """Pre-fetches signups, stats, and ELO history maps to prevent N+1 queries."""
    signups_map = {}
    gamestats_map = {}
    history_map = {}
    if game_ids:
        s_res = await session.execute(
            select(Signup).where(Signup.game_id.in_(game_ids), Signup.user_id == user_id)
        )
        signups_map = {s.game_id: s for s in s_res.scalars().all()}

        gs_res = await session.execute(
            select(GameStats).where(
                GameStats.game_id.in_(game_ids), GameStats.user_id == user_id
            )
        )
        gamestats_map = {gs.game_id: gs for gs in gs_res.scalars().all()}

        rh_res = await session.execute(
            select(RatingHistory).where(
                RatingHistory.game_id.in_(game_ids), RatingHistory.user_id == user_id
            )
        )
        history_map = {rh.game_id: rh for rh in rh_res.scalars().all()}
    return signups_map, gamestats_map, history_map


async def _format_game_history(games, signups_map, history_map, session: AsyncSession) -> list[dict]:
    """Formats games list with user's specific performance details."""
    from app.bot.utils import get_group_game_number

    result = []
    for game in games:
        s = signups_map.get(game.id)
        my_team = s.team.value if s and s.team else None
        history_record = history_map.get(game.id)
        g_num = await get_group_game_number(session, game)

        result.append(
            {
                "game_id": game.id,
                "game_number": g_num,
                "date": game.date_time.isoformat(),
                "location": game.location,
                "score_a": game.score_a,
                "score_b": game.score_b,
                "score_c": game.score_c,
                "team_count": game.team_count,
                "my_team": my_team,
                "winner_team": game.winner_team.value if game.winner_team else None,
                "rating_change": history_record.change if history_record else 0,
            }
        )
    return result


@router.get("/users/me/history")
async def get_my_history(
    chat_id: int,
    user_id: int = Depends(get_user_from_header),
    session: AsyncSession = Depends(get_session),
):
    from sqlalchemy.orm import selectinload

    chat_ids = _resolve_chat_ids(chat_id) if chat_id else []
    where_clauses = [
        or_(
            Signup.id.isnot(None),
            GameStats.id.isnot(None),
            RatingHistory.id.isnot(None),
        ),
        or_(
            Game.status == GameStatus.FINISHED,
            Game.score_a.isnot(None),
        ),
    ]
    if chat_ids:
        where_clauses.append(Game.chat_id.in_(chat_ids))

    games_res = await session.execute(
        select(Game)
        .outerjoin(Chat, Game.chat_id == Chat.chat_id)
        .outerjoin(Signup, (Signup.game_id == Game.id) & (Signup.user_id == user_id))
        .outerjoin(GameStats, (GameStats.game_id == Game.id) & (GameStats.user_id == user_id))
        .outerjoin(
            RatingHistory,
            (RatingHistory.game_id == Game.id) & (RatingHistory.user_id == user_id),
        )
        .options(selectinload(Game.chat))
        .where(*where_clauses)
        .distinct()
        .order_by(desc(Game.date_time))
    )

    games = games_res.scalars().all()
    game_ids = [game.id for game in games]
    signups_map, gamestats_map, history_map = await _fetch_history_details(
        session, game_ids, user_id
    )
    return await _format_game_history(games, signups_map, history_map, session)


@router.get("/users/me/export")
async def export_my_personal_data(
    user_id: int = Depends(get_user_from_header),
    session: AsyncSession = Depends(get_session),
):
    """
    GDPR Art. 15 (Right of Access) & Art. 20 (Data Portability):
    Exports all personal data stored for the authenticated user in structured JSON.
    """
    from app.db.models import ChatMember, MvpRewardClaim, OrganizationMember

    user = await session.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    profiles = (
        await session.execute(select(PlayerProfile).where(PlayerProfile.user_id == user_id))
    ).scalars().all()
    memberships = (
        await session.execute(select(ChatMember).where(ChatMember.user_id == user_id))
    ).scalars().all()
    org_memberships = (
        await session.execute(select(OrganizationMember).where(OrganizationMember.user_id == user_id))
    ).scalars().all()
    signups = (
        await session.execute(select(Signup).where(Signup.user_id == user_id))
    ).scalars().all()
    stats = (
        await session.execute(select(GameStats).where(GameStats.user_id == user_id))
    ).scalars().all()
    cards = (
        await session.execute(select(PlayerCard).where(PlayerCard.user_id == user_id))
    ).scalars().all()
    rewards = (
        await session.execute(select(MvpRewardClaim).where(MvpRewardClaim.user_id == user_id))
    ).scalars().all()

    return {
        "exported_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "user": {
            "user_id": user.user_id,
            "full_name": user.full_name,
            "username": user.username,
            "player_position": user.player_position.value if user.player_position else None,
            "alt_positions": list(user.alt_positions or []),
            "language": user.language.value if hasattr(user.language, "value") else user.language,
            "rating": user.rating,
            "games_played": user.games_played,
            "stats_matches": user.stats_matches,
            "stats_mvp": user.stats_mvp,
            "has_multisport_card": bool(getattr(user, "has_multisport_card", False)),
            "is_anonymized": bool(getattr(user, "is_anonymized", False)),
            "created_at": user.created_at.isoformat() if user.created_at else None,
        },
        "group_profiles": [
            {
                "chat_id": p.chat_id,
                "rating": p.rating,
                "games_played": p.games_played,
                "stats_matches": p.stats_matches,
                "stats_mvp": p.stats_mvp,
            }
            for p in profiles
        ],
        "chat_memberships": [
            {
                "chat_id": m.chat_id,
                "status": m.status,
                "is_registered": m.is_registered,
                "loyalty_card_id": m.loyalty_card_id,
                "first_seen_at": m.first_seen_at.isoformat() if m.first_seen_at else None,
                "last_seen_at": m.last_seen_at.isoformat() if m.last_seen_at else None,
            }
            for m in memberships
        ],
        "organization_memberships": [
            {
                "organization_id": om.organization_id,
                "role": om.role,
                "work_email": om.work_email,
                "is_verified_employee": om.is_verified_employee,
                "has_multisport_card": om.has_multisport_card,
            }
            for om in org_memberships
        ],
        "signups": [
            {
                "game_id": s.game_id,
                "status": s.status.value if hasattr(s.status, "value") else str(s.status),
                "team": s.team.value if getattr(s, "team", None) and hasattr(s.team, "value") else None,
                "is_paid": bool(s.is_paid),
                "is_late": bool(s.is_late),
            }
            for s in signups
        ],
        "match_stats": [
            {"game_id": st.game_id, "goals": st.goals, "assists": st.assists, "is_mvp": st.is_mvp}
            for st in stats
        ],
        "disciplinary_cards": [
            {
                "chat_id": c.chat_id,
                "card_type": c.card_type,
                "weeks": c.weeks,
                "reason": c.reason,
                "is_active": c.is_active,
            }
            for c in cards
        ],
        "mvp_rewards": [
            {
                "code": r.code,
                "chat_id": r.chat_id,
                "sponsor_name": r.sponsor_name,
                "reward_title": r.reward_title,
                "status": r.status,
            }
            for r in rewards
        ],
    }


@router.delete("/users/me")
async def delete_or_anonymize_my_account(
    user_id: int = Depends(get_user_from_header),
    session: AsyncSession = Depends(get_session),
):
    """
    Irreversible GDPR Art. 17 self-service erasure workflow:
    Anonymizes hot PII across User, ChatMember, and OrganizationMember and purges any
    ShadowIdentityVault recovery snapshots while preserving aggregate relational integrity.
    """
    from app.core.services.shadow_vault import erase_user_permanently

    try:
        res = await erase_user_permanently(
            session,
            user_id=user_id,
            actor_user_id=user_id,
        )
        await session.commit()
        return res
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
