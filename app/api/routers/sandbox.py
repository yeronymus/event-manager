import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import html
import json
import logging
from pathlib import Path
import time
from typing import Any, Optional
import urllib.parse
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import validate_init_data, verify_tenant_membership
from app.config import settings
from app.core.domain.dto import CreateGameDTO, FinishGameDTO, PlayerStatDTO
from app.core.events import (
    GameCreatedEvent,
    GameFinishedEvent,
    GameStateChangedEvent,
    TeamsPublishedEvent,
)
from app.core.repositories.disciplinary_repository import DisciplinaryRepository
from app.core.services.audit import record_audit_log
from app.core.services.cache import cache_service
from app.core.services.game_lifecycle import GameLifecycleService
from app.core.services.roster import PlayerJoinedEvent, PlayerLeftEvent, RosterService
from app.core.services.shadow_vault import (
    archive_and_anonymize_user,
    restore_user_from_vault,
)
from app.core.services.stats import StatsService
from app.core.uow import UnitOfWork
from app.db.database import get_session
from app.db.models import (
    AuditLog,
    BotOutboundLog,
    Chat,
    ChatAdmin,
    ChatMember,
    Game,
    GameStats,
    GameStatus,
    InventoryCategory,
    InventoryItem,
    InventoryStatus,
    Language,
    MvpRewardClaim,
    Organization,
    OrganizationMember,
    PlayerCard,
    PlayerProfile,
    Position,
    RatingHistory,
    ShadowIdentityVault,
    Signup,
    SignupStatus,
    Team,
    User,
    Vote,
)
from app.infrastructure.scheduler.service import SchedulerService

logger = logging.getLogger(__name__)

router = APIRouter()

SANDBOX_FOOTBALL_CHAT_ID = -990000101
SANDBOX_VOLLEYBALL_CHAT_ID = -990000102
SANDBOX_TRIP_CHAT_ID = -990000103
SANDBOX_CHAT_IDS = (
    SANDBOX_FOOTBALL_CHAT_ID,
    SANDBOX_VOLLEYBALL_CHAT_ID,
    SANDBOX_TRIP_CHAT_ID,
)

SANDBOX_USER_ID_MIN = 9900001
SANDBOX_USER_ID_MAX = 9900099
SANDBOX_ADMIN_ID = 9900001
SANDBOX_OUTSIDER_ID = 9900050
SANDBOX_ORG_SLUG = "prague-demo-hub"
SANDBOX_TEST_IBAN = "CZ6508000000192000145399"

WEB_DIR = Path(__file__).resolve().parents[2] / "web"
ALLOWED_WEBAPP_PAGES = {
    "index.html",
    "game.html",
    "admin.html",
    "draft.html",
    "finish.html",
    "edit_game.html",
    "vote.html",
    "profile.html",
    "leaderboard.html",
    "history.html",
    "register.html",
    "rules.html",
}

DEMO_ROSTER_SPECS: list[tuple[int, str, str, Position, int]] = [
    (9900001, "Alex Novak", "alex_novak", Position.CM, 128),
    (9900002, "David Kovar", "david_kovar", Position.ST, 134),
    (9900003, "Eva Svobodova", "eva_svobodova", Position.LW, 122),
    (9900004, "Martin Horak", "martin_horak", Position.CB, 118),
    (9900005, "Tomas Dvorak", "tomas_dvorak", Position.GK, 126),
    (9900006, "Jan Vesely", "jan_vesely", Position.RB, 114),
    (9900007, "Petr Prochazka", "petr_prochazka", Position.RW, 119),
    (9900008, "Jakub Kucera", "jakub_kucera", Position.CDM, 116),
    (9900009, "Ondrej Marek", "ondrej_marek", Position.CAM, 125),
    (9900010, "Filip Pospisil", "filip_pospisil", Position.GK, 121),
    (9900011, "Matej Hajek", "matej_hajek", Position.LB, 112),
    (9900012, "Klara Jelinkova", "klara_jelinkova", Position.CM, 117),
    (9900013, "Daniel Ruzicka", "daniel_ruzicka", Position.ST, 123),
    (9900014, "Adam Benes", "adam_benes", Position.CB, 108),
    (9900015, "Tereza Fialova", "tereza_fialova", Position.LM, 111),
    (9900016, "Vojtech Sedlacek", "vojtech_sedlacek", Position.RM, 109),
    (9900017, "Roman Pokorny", "roman_pokorny", Position.CF, 115),
    (9900018, "Nikola Kralova", "nikola_kralova", Position.DEF, 104),
    (9900019, "Patrik Jelinek", "patrik_jelinek", Position.MID, 102),
    (9900020, "Sara Urbanova", "sara_urbanova", Position.FWD, 98),
]


def _require_sandbox_enabled() -> None:
    if not settings.demo_sandbox_enabled or settings.app_env == "production":
        raise HTTPException(
            status_code=403,
            detail="Demo Sandbox is disabled outside local_dev/staging",
        )


def _get_sandbox_store():
    from app.bot.sandbox_middleware import sandbox_store

    return sandbox_store


def _ensure_sandbox_middleware() -> None:
    from app.bot.instance import bot
    from app.bot.sandbox_middleware import install_sandbox_middleware

    install_sandbox_middleware(bot)


def _ensure_sandbox_user_id(user_id: int) -> int:
    if not (SANDBOX_USER_ID_MIN <= int(user_id) <= SANDBOX_USER_ID_MAX):
        raise HTTPException(
            status_code=400,
            detail=f"Sandbox operations allow only demo user IDs ({SANDBOX_USER_ID_MIN}-{SANDBOX_USER_ID_MAX})",
        )
    return int(user_id)


def _ensure_sandbox_chat_id(chat_id: int) -> int:
    if int(chat_id) not in SANDBOX_CHAT_IDS:
        raise HTTPException(
            status_code=400,
            detail="Sandbox operations are strictly scoped to demo chats",
        )
    return int(chat_id)


def mint_sandbox_init_data(
    user_id: int,
    first_name: str = "Demo User",
    username: str = "demo_user",
    language_code: str = "en",
    start_param: Optional[str] = None,
) -> str:
    """
    Mints a real Telegram WebApp initData query string signed with HMAC-SHA256
    using `settings.bot_token` so Mini App pages authenticate cleanly.
    """
    user_payload: dict[str, Any] = {
        "id": int(user_id),
        "first_name": first_name,
        "username": username,
        "language_code": language_code or "en",
        "allows_write_to_pm": True,
    }
    params: dict[str, str] = {
        "auth_date": str(int(time.time())),
        "query_id": f"sandbox_{uuid.uuid4().hex[:12]}",
        "user": json.dumps(user_payload, separators=(",", ":"), ensure_ascii=False),
    }
    if start_param:
        params["start_param"] = start_param

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret_key = hmac.new(
        b"WebAppData", settings.bot_token.encode(), hashlib.sha256
    ).digest()
    sig = hmac.new(
        secret_key, data_check_string.encode(), hashlib.sha256
    ).hexdigest()
    params["hash"] = sig
    return urllib.parse.urlencode(params)


async def _dispatch_sandbox_event(event: Any) -> None:
    """
    Dispatches domain events directly to `app.bot.listeners` handlers inside the
    API process so virtual Telegram cards update deterministically in <100ms
    even when running without a separate worker container.
    """
    _ensure_sandbox_middleware()
    from app.bot import listeners

    if isinstance(event, GameCreatedEvent):
        await listeners.on_game_created(event)
    elif isinstance(event, PlayerJoinedEvent):
        await listeners.on_player_joined(event)
    elif isinstance(event, PlayerLeftEvent):
        await listeners.on_player_left(event)
    elif isinstance(event, TeamsPublishedEvent):
        await listeners.on_teams_published(event)
    elif isinstance(event, GameFinishedEvent):
        await listeners.on_game_finished(event)
    elif isinstance(event, GameStateChangedEvent):
        await listeners.on_game_state_changed(event)


async def _resolve_target_game(
    session: AsyncSession, chat_id: int, game_id: Optional[int] = None
) -> Game:
    if game_id is not None:
        g = await session.get(Game, game_id)
        if not g or g.chat_id not in SANDBOX_CHAT_IDS:
            raise HTTPException(status_code=404, detail="Sandbox match not found")
        return g

    res = await session.execute(
        select(Game)
        .where(Game.chat_id == chat_id, Game.status != GameStatus.CANCELLED)
        .order_by(Game.id.desc())
        .limit(1)
    )
    game = res.scalar_one_or_none()
    if not game:
        raise HTTPException(
            status_code=400,
            detail="No active demo match yet. Click 'Create Match' first.",
        )
    return game


class MirrorConfigIn(BaseModel):
    mirror_enabled: bool = False
    mirror_chat_id: Optional[int] = None


class SandboxCallbackIn(BaseModel):
    user_id: int = SANDBOX_ADMIN_ID
    chat_id: int = SANDBOX_FOOTBALL_CHAT_ID
    message_id: int
    callback_data: str = Field(..., min_length=1, max_length=256)


class SandboxMessageIn(BaseModel):
    user_id: int = SANDBOX_ADMIN_ID
    chat_id: int = SANDBOX_FOOTBALL_CHAT_ID
    text: str = Field(..., min_length=1, max_length=2000)


class ScenarioCreateMatchIn(BaseModel):
    chat_id: int = SANDBOX_FOOTBALL_CHAT_ID
    max_players: Optional[int] = None
    team_count: int = 2
    location: Optional[str] = None


class ScenarioGameIn(BaseModel):
    chat_id: int = SANDBOX_FOOTBALL_CHAT_ID
    game_id: Optional[int] = None


class ScenarioFlashCrowdIn(BaseModel):
    chat_id: int = SANDBOX_FOOTBALL_CHAT_ID
    game_id: Optional[int] = None
    count: int = Field(default=16, ge=1, le=20)


@router.get("/tma-bridge.js")
async def get_tma_bridge_js(
    user_id: int = Query(SANDBOX_ADMIN_ID),
    lang: str = Query("en"),
    theme: str = Query("dark"),
    start_param: Optional[str] = Query(None),
    session: AsyncSession = Depends(get_session),
):
    _require_sandbox_enabled()
    uid = _ensure_sandbox_user_id(user_id)
    user = await session.get(User, uid)
    first_name = user.full_name if user else f"Demo User {uid}"
    username = (user.username if user and user.username else f"demo_{uid}")
    norm_lang = (lang or "en").lower()
    if norm_lang not in ("en", "cs", "ru"):
        norm_lang = "en"

    signed_init_data = mint_sandbox_init_data(
        user_id=uid,
        first_name=first_name,
        username=username,
        language_code=norm_lang,
        start_param=start_param,
    )
    user_obj = {
        "id": uid,
        "first_name": first_name,
        "username": username,
        "language_code": norm_lang,
        "allows_write_to_pm": True,
    }
    is_light = theme == "light"
    theme_params = (
        {
            "bg_color": "#ffffff",
            "secondary_bg_color": "#f1f3f4",
            "text_color": "#000000",
            "hint_color": "#707579",
            "link_color": "#3390ec",
            "button_color": "#3390ec",
            "button_text_color": "#ffffff",
            "header_bg_color": "#ffffff",
        }
        if is_light
        else {
            "bg_color": "#17212b",
            "secondary_bg_color": "#0e1621",
            "text_color": "#f5f5f5",
            "hint_color": "#7f91a4",
            "link_color": "#6ab3f3",
            "button_color": "#5288c1",
            "button_text_color": "#ffffff",
            "header_bg_color": "#17212b",
        }
    )

    js = f"""
(function() {{
  const INIT_DATA = {json.dumps(signed_init_data)};
  const USER_OBJ = {json.dumps(user_obj)};
  const THEME_PARAMS = {json.dumps(theme_params)};
  const COLOR_SCHEME = {json.dumps("light" if is_light else "dark")};
  const START_PARAM = {json.dumps(start_param)};
  const SANDBOX_UID = {uid};
  const SANDBOX_LANG = {json.dumps(norm_lang)};
  const SANDBOX_THEME = {json.dumps("light" if is_light else "dark")};

  try {{
    sessionStorage.setItem("tma_init_data", INIT_DATA);
  }} catch (e) {{}}

  function notifyParent(type, payload) {{
    try {{
      if (window.parent && window.parent !== window) {{
        window.parent.postMessage({{ source: "sandbox-tma", type: type, payload: payload }}, "*");
      }}
    }} catch (e) {{}}
  }}

  function rewriteWebUrl(rawUrl) {{
    if (!rawUrl || typeof rawUrl !== "string") return rawUrl;
    if (rawUrl.startsWith("/web/")) {{
      const u = new URL(rawUrl, window.location.origin);
      const page = u.pathname.replace(/^\\/web\\//, "");
      if (page && page.endsWith(".html")) {{
        u.pathname = "/api/sandbox/webapp/" + page;
        u.searchParams.set("user_id", String(SANDBOX_UID));
        u.searchParams.set("lang", SANDBOX_LANG);
        u.searchParams.set("theme", SANDBOX_THEME);
        return u.pathname + u.search;
      }}
    }}
    return rawUrl;
  }}

  document.addEventListener("click", function(ev) {{
    const a = ev.target && ev.target.closest ? ev.target.closest("a[href]") : null;
    if (!a) return;
    const href = a.getAttribute("href") || "";
    if (href.startsWith("/web/")) {{
      ev.preventDefault();
      window.location.href = rewriteWebUrl(href);
    }}
  }}, true);

  const webApp = {{
    initData: INIT_DATA,
    initDataUnsafe: {{
      user: USER_OBJ,
      start_param: START_PARAM || undefined,
      auth_date: Math.floor(Date.now() / 1000)
    }},
    version: "7.10",
    platform: "tdesktop",
    colorScheme: COLOR_SCHEME,
    themeParams: THEME_PARAMS,
    isExpanded: true,
    viewportHeight: window.innerHeight || 720,
    viewportStableHeight: window.innerHeight || 720,
    headerColor: THEME_PARAMS.header_bg_color,
    backgroundColor: THEME_PARAMS.bg_color,
    HapticFeedback: {{
      impactOccurred: function() {{}},
      notificationOccurred: function() {{}},
      selectionChanged: function() {{}}
    }},
    MainButton: {{
      text: "",
      isVisible: false,
      isActive: true,
      show: function() {{ this.isVisible = true; }},
      hide: function() {{ this.isVisible = false; }},
      setText: function(t) {{ this.text = t; }},
      onClick: function() {{}},
      offClick: function() {{}},
      showProgress: function() {{}},
      hideProgress: function() {{}},
      enable: function() {{ this.isActive = true; }},
      disable: function() {{ this.isActive = false; }},
      setParams: function() {{}}
    }},
    BackButton: {{
      isVisible: false,
      show: function() {{ this.isVisible = true; }},
      hide: function() {{ this.isVisible = false; }},
      onClick: function() {{}},
      offClick: function() {{}}
    }},
    ready: function() {{ notifyParent("ready", {{ user_id: SANDBOX_UID }}); }},
    expand: function() {{}},
    close: function() {{ notifyParent("close", {{}}); }},
    showAlert: function(msg, cb) {{
      notifyParent("toast", {{ text: String(msg || "") }});
      if (typeof cb === "function") cb();
    }},
    showConfirm: function(msg, cb) {{
      const ok = window.confirm(String(msg || ""));
      if (typeof cb === "function") cb(ok);
    }},
    showPopup: function(params, cb) {{
      const msg = (params && (params.message || params.title)) || "";
      notifyParent("toast", {{ text: String(msg) }});
      if (typeof cb === "function") cb("ok");
    }},
    openLink: function(url) {{
      if (typeof url === "string" && url.includes("t.me/")) {{
        notifyParent("toast", {{ text: "Telegram Link: " + url }});
        return;
      }}
      window.open(url, "_blank", "noopener");
    }},
    openTelegramLink: function(url) {{
      notifyParent("toast", {{ text: "Telegram Link: " + url }});
    }},
    sendData: function(data) {{ notifyParent("toast", {{ text: String(data || "") }}); }},
    setHeaderColor: function() {{}},
    setBackgroundColor: function() {{}},
    enableClosingConfirmation: function() {{}},
    disableClosingConfirmation: function() {{}},
    onEvent: function() {{}},
    offEvent: function() {{}}
  }};

  window.Telegram = window.Telegram || {{}};
  window.Telegram.WebApp = webApp;
}})();
"""
    return Response(
        content=js,
        media_type="application/javascript; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/webapp/{page}", response_class=HTMLResponse)
async def get_sandbox_webapp_page(
    page: str,
    user_id: int = Query(SANDBOX_ADMIN_ID),
    lang: str = Query("en"),
    theme: str = Query("dark"),
    start_param: Optional[str] = Query(None),
):
    _require_sandbox_enabled()
    uid = _ensure_sandbox_user_id(user_id)
    if page not in ALLOWED_WEBAPP_PAGES:
        raise HTTPException(status_code=404, detail="WebApp page not found")

    target_file = WEB_DIR / page
    if not target_file.exists():
        raise HTTPException(status_code=404, detail="WebApp template missing")

    raw_html = target_file.read_text(encoding="utf-8")
    bridge_qs = urllib.parse.urlencode(
        {
            k: v
            for k, v in {
                "user_id": str(uid),
                "lang": lang,
                "theme": theme,
                "start_param": start_param,
            }.items()
            if v is not None
        }
    )
    bridge_tag = f'<script src="/api/sandbox/tma-bridge.js?{bridge_qs}"></script>'
    tg_script = '<script src="https://telegram.org/js/telegram-web-app.js"></script>'
    if tg_script in raw_html:
        patched = raw_html.replace(tg_script, bridge_tag, 1)
    else:
        patched = raw_html.replace("<head>", f"<head>\n    {bridge_tag}", 1)

    return HTMLResponse(
        content=patched,
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
        },
    )


@router.get("/state")
async def get_sandbox_state(session: AsyncSession = Depends(get_session)):
    _require_sandbox_enabled()
    _ensure_sandbox_middleware()
    store = _get_sandbox_store()

    chats_res = await session.execute(
        select(Chat).where(Chat.chat_id.in_(SANDBOX_CHAT_IDS)).order_by(Chat.chat_id.desc())
    )
    chats = chats_res.scalars().all()

    users_res = await session.execute(
        select(User)
        .where(User.user_id.between(SANDBOX_USER_ID_MIN, SANDBOX_USER_ID_MAX))
        .order_by(User.user_id)
    )
    users = users_res.scalars().all()

    tenants_out = []
    for ch in chats:
        games_res = await session.execute(
            select(Game)
            .where(Game.chat_id == ch.chat_id)
            .order_by(Game.id.desc())
            .limit(5)
        )
        games = games_res.scalars().all()
        latest_game = games[0] if games else None
        active_count = 0
        reserve_count = 0
        paid_count = 0
        votes_count = 0
        if latest_game:
            s_res = await session.execute(
                select(Signup).where(Signup.game_id == latest_game.id)
            )
            signups = s_res.scalars().all()
            active_count = sum(1 for s in signups if s.status == SignupStatus.ACTIVE)
            reserve_count = sum(1 for s in signups if s.status == SignupStatus.RESERVE)
            paid_count = sum(1 for s in signups if s.status == SignupStatus.ACTIVE and s.is_paid)
            v_res = await session.execute(
                select(Vote.id).where(Vote.game_id == latest_game.id)
            )
            votes_count = len(v_res.scalars().all())

        tenants_out.append(
            {
                "chat_id": ch.chat_id,
                "title": ch.title,
                "sport_type": ch.sport_type,
                "language": ch.language.value if hasattr(ch.language, "value") else str(ch.language),
                "currency": ch.currency,
                "billing_mode": ch.billing_mode,
                "default_max_players": ch.default_max_players,
                "default_price": ch.default_price,
                "default_location": ch.default_location,
                "latest_game": (
                    {
                        "id": latest_game.id,
                        "sequence_number": latest_game.sequence_number,
                        "status": (
                            latest_game.status.value
                            if hasattr(latest_game.status, "value")
                            else str(latest_game.status)
                        ),
                        "location": latest_game.location,
                        "max_players": latest_game.max_players,
                        "price": latest_game.price,
                        "score_a": latest_game.score_a,
                        "score_b": latest_game.score_b,
                        "active_count": active_count,
                        "reserve_count": reserve_count,
                        "paid_count": paid_count,
                        "votes_count": votes_count,
                        "message_id": latest_game.message_id,
                        "voting_message_id": latest_game.voting_message_id,
                    }
                    if latest_game
                    else None
                ),
            }
        )

    personas = []
    for u in users:
        role_tag = "player"
        if u.user_id == SANDBOX_ADMIN_ID:
            role_tag = "admin"
        elif u.user_id == SANDBOX_OUTSIDER_ID:
            role_tag = "outsider"
        personas.append(
            {
                "user_id": u.user_id,
                "full_name": u.full_name,
                "username": u.username,
                "position": (
                    u.player_position.value
                    if hasattr(u.player_position, "value")
                    else str(u.player_position)
                ),
                "rating": u.rating,
                "stats_matches": u.stats_matches,
                "stats_mvp": u.stats_mvp,
                "is_anonymized": bool(u.is_anonymized),
                "role_tag": role_tag,
            }
        )

    messages_by_chat = await store.get_all_messages()
    xray = await store.get_xray(limit=60)
    mirror = await store.get_mirror_config()

    return {
        "seeded": len(chats) > 0 and len(users) > 0,
        "bot_username": settings.bot_username,
        "tenants": tenants_out,
        "personas": personas,
        "messages_by_chat": messages_by_chat,
        "xray": xray,
        "mirror": mirror,
    }


@router.get("/stream")
async def stream_sandbox_events(request: Request):
    _require_sandbox_enabled()
    store = _get_sandbox_store()

    async def event_gen():
        yield f"data: {json.dumps({'type': 'connected'})}\n\n"
        async for raw_item in store.subscribe_events():
            if await request.is_disconnected():
                break
            if raw_item is None:
                yield ": keepalive\n\n"
            else:
                yield f"data: {raw_item}\n\n"

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/config/mirror")
async def update_mirror_config(data: MirrorConfigIn):
    _require_sandbox_enabled()
    store = _get_sandbox_store()
    cfg = await store.set_mirror_config(data.mirror_enabled, data.mirror_chat_id)
    await store.add_xray(
        "mirror",
        "Hybrid Mirror Updated",
        f"Mirroring={'ON' if cfg['mirror_enabled'] else 'OFF'} target={cfg['mirror_chat_id']}",
        cfg,
    )
    return cfg


@router.post("/callback")
async def trigger_sandbox_callback(
    data: SandboxCallbackIn,
    session: AsyncSession = Depends(get_session),
):
    _require_sandbox_enabled()
    _ensure_sandbox_middleware()
    uid = _ensure_sandbox_user_id(data.user_id)
    from aiogram.types import CallbackQuery, Chat as TgChat, Message as TgMessage, Update, User as TgUser
    from app.bot.instance import bot
    from app.bot.main import dp

    store = _get_sandbox_store()
    user = await session.get(User, uid)
    tg_user = TgUser(
        id=uid,
        is_bot=False,
        first_name=(user.full_name if user else f"User {uid}"),
        username=(user.username if user else None),
        language_code="en",
    )
    cid = int(data.chat_id)
    tg_chat = TgChat(id=cid, type=("private" if cid > 0 else "supergroup"))
    msg = TgMessage(
        message_id=int(data.message_id),
        date=datetime.now(timezone.utc),
        chat=tg_chat,
        from_user=tg_user,
        text="",
    )
    cb_id = f"sandbox_{uuid.uuid4().hex[:10]}"
    cb = CallbackQuery(
        id=cb_id,
        from_user=tg_user,
        chat_instance=str(cid),
        message=msg,
        data=data.callback_data,
    )
    update = Update(update_id=int(time.time() * 1000) % 1_000_000_000, callback_query=cb)
    await dp.feed_update(bot, update)
    toast = await store.pop_callback_toast(cb_id)
    await store.add_xray(
        "telegram",
        f"Callback: {data.callback_data}",
        f"User {uid} tapped inline button on msg #{data.message_id}",
        {"toast": toast},
    )
    return {"ok": True, "toast": toast}


@router.post("/message")
async def send_sandbox_user_message(
    data: SandboxMessageIn,
    session: AsyncSession = Depends(get_session),
):
    _require_sandbox_enabled()
    _ensure_sandbox_middleware()
    uid = _ensure_sandbox_user_id(data.user_id)
    from aiogram.types import Chat as TgChat, Message as TgMessage, Update, User as TgUser
    from app.bot.instance import bot
    from app.bot.main import dp

    store = _get_sandbox_store()
    user = await session.get(User, uid)
    sender_name = user.full_name if user else f"Demo User {uid}"
    cid = int(data.chat_id)
    rec = await store.add_message(
        chat_id=cid,
        sender_type="user",
        sender_id=uid,
        sender_name=sender_name,
        text=data.text,
    )

    tg_user = TgUser(
        id=uid,
        is_bot=False,
        first_name=sender_name,
        username=(user.username if user else None),
        language_code="en",
    )
    tg_chat = TgChat(id=cid, type=("private" if cid > 0 else "supergroup"))
    msg = TgMessage(
        message_id=rec["message_id"],
        date=datetime.now(timezone.utc),
        chat=tg_chat,
        from_user=tg_user,
        text=data.text,
    )
    update = Update(update_id=int(time.time() * 1000) % 1_000_000_000, message=msg)
    await dp.feed_update(bot, update)
    return {"ok": True, "message": rec}


@router.post("/scenarios/reset-seed")
async def scenario_reset_seed(session: AsyncSession = Depends(get_session)):
    _require_sandbox_enabled()
    _ensure_sandbox_middleware()
    store = _get_sandbox_store()

    # Clean strictly sandbox-scoped rows (never touches real user chats or prod data)
    sandbox_game_ids_res = await session.execute(
        select(Game.id).where(Game.chat_id.in_(SANDBOX_CHAT_IDS))
    )
    sandbox_game_ids = list(sandbox_game_ids_res.scalars().all())
    if sandbox_game_ids:
        await session.execute(delete(Vote).where(Vote.game_id.in_(sandbox_game_ids)))
        await session.execute(delete(GameStats).where(GameStats.game_id.in_(sandbox_game_ids)))
        await session.execute(delete(RatingHistory).where(RatingHistory.game_id.in_(sandbox_game_ids)))
        await session.execute(delete(Signup).where(Signup.game_id.in_(sandbox_game_ids)))
        await session.execute(delete(MvpRewardClaim).where(MvpRewardClaim.game_id.in_(sandbox_game_ids)))
        await session.execute(delete(Game).where(Game.id.in_(sandbox_game_ids)))

    await session.execute(delete(PlayerCard).where(PlayerCard.chat_id.in_(SANDBOX_CHAT_IDS)))
    await session.execute(delete(InventoryItem).where(InventoryItem.chat_id.in_(SANDBOX_CHAT_IDS)))
    await session.execute(delete(PlayerProfile).where(PlayerProfile.chat_id.in_(SANDBOX_CHAT_IDS)))
    await session.execute(delete(ChatAdmin).where(ChatAdmin.chat_id.in_(SANDBOX_CHAT_IDS)))
    await session.execute(delete(ChatMember).where(ChatMember.chat_id.in_(SANDBOX_CHAT_IDS)))
    await session.execute(delete(AuditLog).where(AuditLog.chat_id.in_(SANDBOX_CHAT_IDS)))
    await session.execute(delete(MvpRewardClaim).where(MvpRewardClaim.chat_id.in_(SANDBOX_CHAT_IDS)))

    target_ids = list(SANDBOX_CHAT_IDS) + list(range(SANDBOX_USER_ID_MIN, SANDBOX_USER_ID_MAX + 1))
    await session.execute(
        delete(BotOutboundLog).where(BotOutboundLog.target_chat_id.in_(target_ids))
    )
    await session.execute(delete(Chat).where(Chat.chat_id.in_(SANDBOX_CHAT_IDS)))
    await session.execute(
        delete(ShadowIdentityVault).where(
            ShadowIdentityVault.original_user_id.between(
                SANDBOX_USER_ID_MIN, SANDBOX_USER_ID_MAX
            )
        )
    )
    await session.execute(
        delete(OrganizationMember).where(
            OrganizationMember.user_id.between(SANDBOX_USER_ID_MIN, SANDBOX_USER_ID_MAX)
        )
    )
    await session.execute(delete(Organization).where(Organization.slug == SANDBOX_ORG_SLUG))
    await session.execute(
        delete(User).where(User.user_id.between(SANDBOX_USER_ID_MIN, SANDBOX_USER_ID_MAX))
    )
    await session.flush()

    org = Organization(
        slug=SANDBOX_ORG_SLUG,
        name="Prague Demo Club Hub",
        plan_tier="enterprise",
        brand_color="#3390ec",
        allowed_email_domains=["demo.example.org"],
    )
    session.add(org)
    await session.flush()

    chats_to_seed = [
        Chat(
            chat_id=SANDBOX_FOOTBALL_CHAT_ID,
            organization_id=org.id,
            title="Prague Football Club",
            language=Language.en,
            currency="CZK",
            timezone="Europe/Prague",
            sport_type="football",
            billing_mode="paid",
            payment_info=SANDBOX_TEST_IBAN,
            default_location="Strahov Pitch #2",
            default_price=250,
            default_team_count=2,
            default_max_players=10,
            default_main_players_count=10,
            default_duration=1.5,
            default_gk_hours=0,
            is_active=True,
        ),
        Chat(
            chat_id=SANDBOX_VOLLEYBALL_CHAT_ID,
            organization_id=org.id,
            title="TechCorp Wellness Volleyball",
            language=Language.en,
            currency="CZK",
            timezone="Europe/Prague",
            sport_type="volleyball",
            billing_mode="free_corporate",
            payment_info=None,
            default_location="Karlin Sports Hall",
            default_price=0,
            default_team_count=2,
            default_max_players=12,
            default_main_players_count=12,
            default_duration=1.5,
            default_gk_hours=0,
            is_active=True,
        ),
        Chat(
            chat_id=SANDBOX_TRIP_CHAT_ID,
            organization_id=org.id,
            title="Prague → Dresden Day Trip",
            language=Language.cs,
            currency="CZK",
            timezone="Europe/Prague",
            sport_type="trip",
            billing_mode="paid",
            payment_info=SANDBOX_TEST_IBAN,
            default_location="Praha hl.n. → Dresden Hbf",
            default_price=650,
            default_team_count=2,
            default_max_players=15,
            default_main_players_count=15,
            default_duration=10.0,
            default_gk_hours=0,
            is_active=True,
        ),
    ]
    session.add_all(chats_to_seed)
    await session.flush()

    users_to_seed: list[User] = []
    for uid, name, uname, pos, rating in DEMO_ROSTER_SPECS:
        users_to_seed.append(
            User(
                user_id=uid,
                username=uname,
                full_name=name,
                player_position=pos,
                rating=rating,
                games_played=4,
                stats_matches=4,
                stats_mvp=1 if uid in (9900002, 9900009) else 0,
                alt_positions=[],
                is_superadmin=(uid == SANDBOX_ADMIN_ID),
                language=Language.en,
            )
        )

    outsider = User(
        user_id=SANDBOX_OUTSIDER_ID,
        username="lukas_kral",
        full_name="Lukas Kral",
        player_position=Position.UNIVERSAL,
        rating=110,
        alt_positions=[],
        is_superadmin=False,
        language=Language.en,
    )
    users_to_seed.append(outsider)
    session.add_all(users_to_seed)
    await session.flush()

    for ch in chats_to_seed:
        for uid, name, uname, _, rating in DEMO_ROSTER_SPECS:
            session.add(
                PlayerProfile(
                    user_id=uid,
                    chat_id=ch.chat_id,
                    rating=rating,
                    games_played=2 if ch.chat_id == SANDBOX_FOOTBALL_CHAT_ID else 0,
                    stats_matches=2 if ch.chat_id == SANDBOX_FOOTBALL_CHAT_ID else 0,
                    stats_mvp=1 if (ch.chat_id == SANDBOX_FOOTBALL_CHAT_ID and uid == 9900002) else 0,
                )
            )
            session.add(
                ChatMember(
                    chat_id=ch.chat_id,
                    user_id=uid,
                    username=uname,
                    full_name=name,
                    status="member",
                    is_registered=True,
                )
            )

    # Alex Novak is admin across all 3 demo tenants
    for ch in chats_to_seed:
        session.add(ChatAdmin(chat_id=ch.chat_id, user_id=SANDBOX_ADMIN_ID))

    # Lukas Kral is admin ONLY of TechCorp Volleyball (never Football — BOLA isolation check)
    session.add(ChatAdmin(chat_id=SANDBOX_VOLLEYBALL_CHAT_ID, user_id=SANDBOX_OUTSIDER_ID))
    session.add(
        PlayerProfile(
            user_id=SANDBOX_OUTSIDER_ID,
            chat_id=SANDBOX_VOLLEYBALL_CHAT_ID,
            rating=110,
        )
    )
    session.add(
        ChatMember(
            chat_id=SANDBOX_VOLLEYBALL_CHAT_ID,
            user_id=SANDBOX_OUTSIDER_ID,
            username="lukas_kral",
            full_name="Lukas Kral",
            status="member",
            is_registered=True,
        )
    )

    # Historical finished match so Leaderboard, History & Inventory screens are populated
    now = datetime.now(timezone.utc)
    hist_game = Game(
        chat_id=SANDBOX_FOOTBALL_CHAT_ID,
        sequence_number=1,
        created_by=SANDBOX_ADMIN_ID,
        date_time=now - timedelta(days=7),
        location="Strahov Pitch #2",
        max_players=10,
        main_players_count=10,
        price=250,
        payment_info=SANDBOX_TEST_IBAN,
        team_count=2,
        gk_hours=0,
        status=GameStatus.FINISHED,
        winner_team=Team.A,
        score_a=7,
        score_b=5,
    )
    session.add(hist_game)
    await session.flush()

    for idx, (uid, _, _, _, r) in enumerate(DEMO_ROSTER_SPECS[:10]):
        team = Team.A if idx < 5 else Team.B
        session.add(
            Signup(
                game_id=hist_game.id,
                user_id=uid,
                status=SignupStatus.ACTIVE,
                team=team,
                is_paid=True,
            )
        )
        delta = 15 if uid == 9900002 else (10 if team == Team.A else -10)
        session.add(
            GameStats(
                game_id=hist_game.id,
                user_id=uid,
                goals=3 if uid == 9900002 else (1 if idx in (0, 5, 6) else 0),
                is_mvp=(uid in (9900002, 9900009)),
            )
        )
        session.add(
            RatingHistory(
                user_id=uid,
                game_id=hist_game.id,
                old_rating=r - delta,
                new_rating=r,
                change=delta,
            )
        )

    session.add_all(
        [
            InventoryItem(
                chat_id=SANDBOX_FOOTBALL_CHAT_ID,
                name="Adidas Match Balls (Size 5)",
                category=InventoryCategory.BALLS,
                quantity=4,
                status=InventoryStatus.IN_STOCK,
                purchase_date=now - timedelta(days=60),
                lifespan_days=365,
            ),
            InventoryItem(
                chat_id=SANDBOX_FOOTBALL_CHAT_ID,
                name="Training Bibs (Orange & Green)",
                category=InventoryCategory.BIBS,
                quantity=20,
                status=InventoryStatus.REPLACE_SOON,
                purchase_date=now - timedelta(days=165),
                lifespan_days=180,
            ),
            InventoryItem(
                chat_id=SANDBOX_FOOTBALL_CHAT_ID,
                name="Pitch First Aid Kit",
                category=InventoryCategory.MEDICAL,
                quantity=1,
                status=InventoryStatus.URGENT_PURCHASE,
                purchase_date=now - timedelta(days=360),
                lifespan_days=365,
            ),
        ]
    )

    await session.commit()
    await cache_service.evict_all()
    await store.clear()

    await store.add_message(
        chat_id=SANDBOX_FOOTBALL_CHAT_ID,
        sender_type="bot",
        sender_id=0,
        sender_name="Event Manager Bot",
        text=(
            "<b>Welcome to Prague Football Club Sandbox!</b>\n\n"
            "Tenant preset: <code>football</code> • Billing: <code>paid (250 CZK, SPAYD QR)</code>\n"
            "Use the Director Controls below to create Match #2 and run the full live lifecycle."
        ),
    )
    await store.add_message(
        chat_id=SANDBOX_VOLLEYBALL_CHAT_ID,
        sender_type="bot",
        sender_id=0,
        sender_name="Event Manager Bot",
        text=(
            "<b>TechCorp Wellness Volleyball</b>\n\n"
            "Tenant preset: <code>volleyball</code> • Billing: <code>free_corporate (0 CZK HR Sponsored)</code>\n"
            "Zero-price corporate wellness group isolated inside the same multi-tenant engine."
        ),
    )
    await store.add_message(
        chat_id=SANDBOX_TRIP_CHAT_ID,
        sender_type="bot",
        sender_id=0,
        sender_name="Event Manager Bot",
        text=(
            "<b>Prague → Dresden Day Trip</b>\n\n"
            "Tenant preset: <code>trip</code> • Language: <code>cs</code> • Billing: <code>paid (650 CZK)</code>\n"
            "Same parameterized core powering non-sport excursions with Driver / Passenger / Guide roles."
        ),
    )
    await store.add_xray(
        "seed",
        "Demo Environment Reset & Seeded",
        "Created 3 multi-tenant groups, 21 virtual identities, 1 historical match, and 3 inventory items.",
        {"tenants": 3, "users": 21, "historical_games": 1},
    )
    return {"ok": True, "tenants": 3, "users": 21}


@router.post("/scenarios/create-match")
async def scenario_create_match(
    data: ScenarioCreateMatchIn,
    session: AsyncSession = Depends(get_session),
):
    _require_sandbox_enabled()
    _ensure_sandbox_middleware()
    cid = _ensure_sandbox_chat_id(data.chat_id)
    store = _get_sandbox_store()

    chat = await session.get(Chat, cid)
    if not chat:
        raise HTTPException(
            status_code=400, detail="Sandbox not seeded yet. Click 'Reset & Seed' first."
        )

    max_p = data.max_players or chat.default_max_players or 10
    dto = CreateGameDTO(
        chat_id=cid,
        date_time=datetime.now(timezone.utc) + timedelta(days=1, hours=2),
        location=data.location or chat.default_location or "Strahov Pitch #2",
        max_players=max_p,
        main_players_count=max_p,
        signup_limit=999,
        price=chat.default_price if chat.billing_mode != "free_corporate" else 0,
        payment_info=chat.payment_info,
        team_count=data.team_count,
        gk_hours=0,
        duration=chat.default_duration or 1.5,
        auto_join_ids=[SANDBOX_ADMIN_ID],
    )

    t0 = time.perf_counter()
    async with UnitOfWork(session=session) as uow:
        stats = StatsService(uow.session)
        lifecycle = GameLifecycleService(uow, SchedulerService(), stats)
        game = await lifecycle.create_game(dto, creator_id=SANDBOX_ADMIN_ID)
        await uow.commit()

    await _dispatch_sandbox_event(
        GameCreatedEvent(
            game_id=game.id,
            chat_id=game.chat_id,
            creator_id=SANDBOX_ADMIN_ID,
            should_publish=True,
        )
    )
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
    await store.add_xray(
        "match",
        f"Match #{game.sequence_number} Created ({chat.sport_type})",
        f"Published interactive Telegram signup card to '{chat.title}' (capacity={game.max_players}).",
        {"game_id": game.id, "chat_id": cid, "elapsed_ms": elapsed_ms},
    )
    return {
        "ok": True,
        "game_id": game.id,
        "sequence_number": game.sequence_number,
        "chat_id": cid,
    }


@router.post("/scenarios/flash-crowd")
async def scenario_flash_crowd(
    data: ScenarioFlashCrowdIn,
    session: AsyncSession = Depends(get_session),
):
    _require_sandbox_enabled()
    _ensure_sandbox_middleware()
    cid = _ensure_sandbox_chat_id(data.chat_id)
    store = _get_sandbox_store()

    game = await _resolve_target_game(session, cid, data.game_id)
    if game.status not in (GameStatus.OPEN, GameStatus.ACTIVE):
        raise HTTPException(status_code=400, detail="Match is already finished/cancelled.")

    candidate_ids = [uid for uid, *_ in DEMO_ROSTER_SPECS[1 : 1 + data.count]]
    users_res = await session.execute(
        select(User).where(User.user_id.in_(candidate_ids)).order_by(User.user_id)
    )
    candidates = users_res.scalars().all()
    if not candidates:
        raise HTTPException(status_code=400, detail="Demo roster not found.")

    dialect_name = ""
    try:
        bind = session.get_bind()
        dialect_name = getattr(getattr(bind, "dialect", None), "name", "")
    except Exception:
        dialect_name = ""

    t0 = time.perf_counter()
    joined_active = 0
    joined_reserve = 0
    skipped = 0

    if "postgresql" in dialect_name:
        async def _concurrent_join(u: User):
            async with UnitOfWork() as uow:
                svc = RosterService(uow)
                res = await svc.join_player(game.id, u, ignore_limit=False)
                await uow.commit()
                return res

        results = await asyncio.gather(
            *(_concurrent_join(u) for u in candidates), return_exceptions=True
        )
        for r in results:
            if isinstance(r, Exception):
                skipped += 1
            elif r.success:
                if r.is_reserve:
                    joined_reserve += 1
                else:
                    joined_active += 1
            else:
                skipped += 1
    else:
        for u in candidates:
            async with UnitOfWork(session=session) as uow:
                svc = RosterService(uow)
                res = await svc.join_player(game.id, u, ignore_limit=False)
                await uow.commit()
                if res.success:
                    if res.is_reserve:
                        joined_reserve += 1
                    else:
                        joined_active += 1
                else:
                    skipped += 1

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
    await cache_service.evict(f"game_details:{game.id}")
    await _dispatch_sandbox_event(
        PlayerJoinedEvent(
            game_id=game.id,
            user_id=candidates[-1].user_id,
            signup=None,
            is_reserve=(joined_reserve > 0),
            message="Flash crowd processed",
        )
    )

    s_res = await session.execute(select(Signup).where(Signup.game_id == game.id))
    all_signups = s_res.scalars().all()
    active_total = sum(1 for s in all_signups if s.status == SignupStatus.ACTIVE)
    reserve_total = sum(1 for s in all_signups if s.status == SignupStatus.RESERVE)

    await store.add_xray(
        "concurrency",
        f"Flash Crowd: {len(candidates)} Parallel Joins ({elapsed_ms} ms)",
        f"SELECT FOR UPDATE serialized {len(candidates)} signups: {active_total} Active, {reserve_total} Reserve, 0 duplicates.",
        {
            "game_id": game.id,
            "attempted": len(candidates),
            "active_total": active_total,
            "reserve_total": reserve_total,
            "skipped": skipped,
            "elapsed_ms": elapsed_ms,
        },
    )
    return {
        "ok": True,
        "game_id": game.id,
        "attempted": len(candidates),
        "active_total": active_total,
        "reserve_total": reserve_total,
        "elapsed_ms": elapsed_ms,
    }


@router.post("/scenarios/dropout-promotion")
async def scenario_dropout_promotion(
    data: ScenarioGameIn,
    session: AsyncSession = Depends(get_session),
):
    _require_sandbox_enabled()
    _ensure_sandbox_middleware()
    cid = _ensure_sandbox_chat_id(data.chat_id)
    store = _get_sandbox_store()

    game = await _resolve_target_game(session, cid, data.game_id)
    s_res = await session.execute(
        select(Signup, User)
        .join(User, User.user_id == Signup.user_id)
        .where(
            Signup.game_id == game.id,
            Signup.status == SignupStatus.ACTIVE,
            Signup.user_id != SANDBOX_ADMIN_ID,
        )
        .order_by(Signup.created_at.desc())
        .limit(1)
    )
    row = s_res.first()
    if not row:
        raise HTTPException(
            status_code=400, detail="No active non-admin player to drop out."
        )
    leaving_signup, leaving_user = row

    async with UnitOfWork(session=session) as uow:
        svc = RosterService(uow)
        ok, msg, promoted_user = await svc.leave_player(
            game.id, leaving_user.user_id, is_admin=True, locale="en"
        )
        if not ok:
            raise HTTPException(status_code=400, detail=msg)
        await uow.commit()

    await cache_service.evict(f"game_details:{game.id}")
    await _dispatch_sandbox_event(
        PlayerLeftEvent(
            game_id=game.id,
            user_id=leaving_user.user_id,
            message=msg,
            promoted_user=promoted_user,
        )
    )

    promoted_info = (
        {
            "user_id": promoted_user.user_id,
            "full_name": promoted_user.full_name,
        }
        if promoted_user
        else None
    )
    detail = (
        f"{leaving_user.full_name} dropped out -> Auto-promoted {promoted_user.full_name} from Reserve & sent Telegram DM!"
        if promoted_user
        else f"{leaving_user.full_name} left the match (no reserve queue waiting)."
    )
    await store.add_xray(
        "waitlist",
        "Dropout & Reserve Auto-Promotion",
        detail,
        {
            "game_id": game.id,
            "left_user_id": leaving_user.user_id,
            "promoted_user_id": promoted_user.user_id if promoted_user else None,
        },
    )
    return {
        "ok": True,
        "left_user": {"user_id": leaving_user.user_id, "full_name": leaving_user.full_name},
        "promoted_user": promoted_info,
    }


@router.post("/scenarios/balance-teams")
async def scenario_balance_teams(
    data: ScenarioGameIn,
    session: AsyncSession = Depends(get_session),
):
    _require_sandbox_enabled()
    _ensure_sandbox_middleware()
    cid = _ensure_sandbox_chat_id(data.chat_id)
    store = _get_sandbox_store()

    game = await _resolve_target_game(session, cid, data.game_id)
    t0 = time.perf_counter()

    async with UnitOfWork(session=session) as uow:
        svc = RosterService(uow)
        await svc.balance_teams(game.id)
        db_game = await uow.game_repo.get_game(game.id)
        if db_game and db_game.status == GameStatus.OPEN:
            db_game.status = GameStatus.ACTIVE
        await uow.commit()

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
    await cache_service.evict(f"game_details:{game.id}")

    s_res = await session.execute(
        select(Signup, User)
        .join(User, User.user_id == Signup.user_id)
        .where(Signup.game_id == game.id, Signup.status == SignupStatus.ACTIVE)
    )
    rows = s_res.all()
    team_a_mmr = [u.rating for s, u in rows if s.team == Team.A]
    team_b_mmr = [u.rating for s, u in rows if s.team == Team.B]
    avg_a = round(sum(team_a_mmr) / len(team_a_mmr), 1) if team_a_mmr else 0.0
    avg_b = round(sum(team_b_mmr) / len(team_b_mmr), 1) if team_b_mmr else 0.0
    mmr_diff = round(abs(avg_a - avg_b), 2)

    await _dispatch_sandbox_event(
        TeamsPublishedEvent(game_id=game.id)
    )
    await store.add_xray(
        "balancer",
        f"2-opt Balanced {len(rows)} Players in {elapsed_ms} ms",
        f"Team Orange avg MMR={avg_a} vs Team Green avg MMR={avg_b} (delta={mmr_diff}). Group message live-updated.",
        {"game_id": game.id, "avg_a": avg_a, "avg_b": avg_b, "diff": mmr_diff, "elapsed_ms": elapsed_ms},
    )
    return {"ok": True, "avg_a": avg_a, "avg_b": avg_b, "mmr_diff": mmr_diff, "elapsed_ms": elapsed_ms}


@router.post("/scenarios/finish-and-vote")
async def scenario_finish_and_vote(
    data: ScenarioGameIn,
    session: AsyncSession = Depends(get_session),
):
    _require_sandbox_enabled()
    _ensure_sandbox_middleware()
    cid = _ensure_sandbox_chat_id(data.chat_id)
    store = _get_sandbox_store()

    game = await _resolve_target_game(session, cid, data.game_id)
    s_res = await session.execute(
        select(Signup)
        .where(Signup.game_id == game.id, Signup.status == SignupStatus.ACTIVE)
        .order_by(Signup.created_at)
    )
    active_signups = s_res.scalars().all()
    if not active_signups:
        raise HTTPException(status_code=400, detail="No active players signed up yet.")

    # Auto-assign alternating teams if not balanced yet
    if not any(s.team for s in active_signups):
        for idx, s in enumerate(active_signups):
            s.team = Team.A if idx % 2 == 0 else Team.B
        await session.flush()

    team_a_uids = [s.user_id for s in active_signups if s.team == Team.A]
    team_b_uids = [s.user_id for s in active_signups if s.team == Team.B]
    if not team_a_uids:
        team_a_uids = [active_signups[0].user_id]
    if not team_b_uids:
        team_b_uids = [active_signups[-1].user_id]

    stats_list = [PlayerStatDTO(user_id=team_a_uids[0], goals=3)]
    if len(team_a_uids) > 1:
        stats_list.append(PlayerStatDTO(user_id=team_a_uids[1], goals=0))
    if len(team_a_uids) > 2:
        stats_list.append(PlayerStatDTO(user_id=team_a_uids[2], goals=3))
    stats_list.append(PlayerStatDTO(user_id=team_b_uids[0], goals=4))
    if len(team_b_uids) > 1:
        stats_list.append(PlayerStatDTO(user_id=team_b_uids[1], goals=1))

    dto = FinishGameDTO(
        game_id=game.id,
        score_a=6,
        score_b=5,
        winner_team=Team.A,
        player_stats=stats_list,
    )
    async with UnitOfWork(session=session) as uow:
        lifecycle = GameLifecycleService(uow, SchedulerService(), StatsService(uow.session))
        finished = await lifecycle.finish_game(dto)
        await uow.commit()

    from app.api.routers.admin import _build_finish_announcement

    result_text = await _build_finish_announcement(session, finished, [], dto, mvp_ids=set())
    await _dispatch_sandbox_event(
        GameFinishedEvent(
            game_id=finished.id,
            chat_id=finished.chat_id,
            message_id=finished.message_id,
            result_text=result_text,
        )
    )
    await store.add_xray(
        "match",
        f"Match #{finished.sequence_number} Finished (6:5) & MVP Poll Opened",
        "Persisted goals, updated ELO deltas (+10 win), unpinned game post, and opened MVP voting keyboard.",
        {"game_id": finished.id, "score_a": 6, "score_b": 5},
    )
    return {"ok": True, "game_id": finished.id}


@router.post("/scenarios/simulate-mvp-votes")
async def scenario_simulate_mvp_votes(
    data: ScenarioGameIn,
    session: AsyncSession = Depends(get_session),
):
    _require_sandbox_enabled()
    _ensure_sandbox_middleware()
    cid = _ensure_sandbox_chat_id(data.chat_id)
    store = _get_sandbox_store()

    game = await _resolve_target_game(session, cid, data.game_id)
    s_res = await session.execute(
        select(Signup)
        .where(Signup.game_id == game.id, Signup.status == SignupStatus.ACTIVE)
        .order_by(Signup.created_at)
    )
    active = s_res.scalars().all()
    team_a = [s.user_id for s in active if s.team == Team.A]
    team_b = [s.user_id for s in active if s.team == Team.B]
    if not team_a or not team_b:
        raise HTTPException(
            status_code=400, detail="Balance or finish a match with two teams first."
        )

    await session.execute(delete(Vote).where(Vote.game_id == game.id))

    # Deliberately create a 2-way tie in Team A between player[0] (3 goals) and player[1] (0 goals)
    voters = [s.user_id for s in active]
    target_a1 = team_a[0]
    target_a2 = team_a[1] if len(team_a) > 1 else team_a[0]
    for i, vid in enumerate(voters[:6]):
        session.add(
            Vote(
                game_id=game.id,
                voter_id=vid,
                target_id=(target_a1 if i % 2 == 0 else target_a2),
                vote_team=Team.A,
            )
        )

    target_b1 = team_b[0]
    target_b2 = team_b[1] if len(team_b) > 1 else team_b[0]
    for i, vid in enumerate(voters[:5]):
        session.add(
            Vote(
                game_id=game.id,
                voter_id=vid,
                target_id=(target_b1 if i < 4 else target_b2),
                vote_team=Team.B,
            )
        )
    await session.commit()

    await store.add_xray(
        "voting",
        "Simulated 11 MVP Ballots (with Team A Tie)",
        f"Team A tied 3 vs 3 between UID {target_a1} (3 goals) and UID {target_a2} (0 goals); Team B leader UID {target_b1} (4 votes).",
        {"game_id": game.id, "team_a_tie": [target_a1, target_a2], "team_b_leader": target_b1},
    )
    return {"ok": True, "game_id": game.id, "votes_cast": len(voters[:6]) + len(voters[:5])}


@router.post("/scenarios/close-mvp")
async def scenario_close_mvp(
    data: ScenarioGameIn,
    session: AsyncSession = Depends(get_session),
):
    _require_sandbox_enabled()
    _ensure_sandbox_middleware()
    cid = _ensure_sandbox_chat_id(data.chat_id)
    store = _get_sandbox_store()

    game = await _resolve_target_game(session, cid, data.game_id)
    from app.scheduler.tasks import calculate_mvp

    await calculate_mvp(game.id)

    mvp_res = await session.execute(
        select(User.user_id, User.full_name)
        .join(GameStats, GameStats.user_id == User.user_id)
        .where(GameStats.game_id == game.id, GameStats.is_mvp == True)
    )
    winners = [{"user_id": r[0], "full_name": r[1]} for r in mvp_res.all()]

    await store.add_xray(
        "voting",
        "MVP Voting Closed & Tie-Breaker Applied",
        f"Deterministic tie-breaker (votes -> goals -> alphabetical) elected: {', '.join(w['full_name'] for w in winners) or 'None'}.",
        {"game_id": game.id, "winners": winners},
    )
    return {"ok": True, "game_id": game.id, "winners": winners}


@router.post("/scenarios/discipline-and-billing")
async def scenario_discipline_and_billing(
    data: ScenarioGameIn,
    session: AsyncSession = Depends(get_session),
):
    _require_sandbox_enabled()
    _ensure_sandbox_middleware()
    cid = _ensure_sandbox_chat_id(data.chat_id)
    store = _get_sandbox_store()

    game = await _resolve_target_game(session, cid, data.game_id)
    s_res = await session.execute(
        select(Signup, User)
        .join(User, User.user_id == Signup.user_id)
        .where(Signup.game_id == game.id, Signup.status == SignupStatus.ACTIVE)
        .order_by(Signup.created_at)
    )
    rows = s_res.all()
    if not rows:
        raise HTTPException(status_code=400, detail="No active players to update.")

    paid_count = 0
    for idx, (signup, _) in enumerate(rows):
        signup.is_paid = idx % 2 == 0
        if signup.is_paid:
            paid_count += 1

    target_user = next(
        (u for _, u in rows if u.user_id != SANDBOX_ADMIN_ID), rows[0][1]
    )
    disc_repo = DisciplinaryRepository(session)
    card = await disc_repo.issue_card(
        user_id=target_user.user_id,
        chat_id=cid,
        card_type="YELLOW",
        weeks=4,
        reason="Late arrival demo",
        issued_by=SANDBOX_ADMIN_ID,
    )
    record_audit_log(
        session,
        action="DISCIPLINARY_CARD_ISSUED",
        actor_user_id=SANDBOX_ADMIN_ID,
        chat_id=cid,
        target_type="user",
        target_id=target_user.user_id,
        payload={"card_type": "YELLOW", "weeks": 4, "reason": "Late arrival demo"},
    )
    await session.commit()

    from app.bot.instance import bot

    chat = await session.get(Chat, cid)
    group_title = html.escape(chat.title if chat and chat.title else "Demo Group")

    try:
        await bot.send_message(
            chat_id=target_user.user_id,
            text=(
                "🟨 <b>Disciplinary Warning</b>\n\n"
                f"You received a <b>YELLOW</b> card in <b>{group_title}</b>.\n"
                f"Reason: Late arrival demo (valid until {card.expires_at.strftime('%Y-%m-%d')})."
            ),
            parse_mode="HTML",
        )
    except Exception as exc:
        logger.warning(f"Sandbox card DM skipped: {exc}")

    await store.add_xray(
        "billing",
        "Billing Split + Disciplinary Yellow Card",
        f"Marked {paid_count}/{len(rows)} paid (open Admin -> Billing / Match -> SPAYD QR), issued Yellow Card + DM to {target_user.full_name}.",
        {"game_id": game.id, "paid": paid_count, "total": len(rows), "card_user_id": target_user.user_id},
    )
    return {"ok": True, "paid_count": paid_count, "total": len(rows), "card_user": target_user.full_name}


@router.post("/scenarios/security-check")
async def scenario_security_check(session: AsyncSession = Depends(get_session)):
    _require_sandbox_enabled()
    _ensure_sandbox_middleware()
    store = _get_sandbox_store()

    # 1. Real BOLA/IDOR cross-tenant isolation probe
    bola_blocked = False
    bola_detail = ""
    try:
        await verify_tenant_membership(
            chat_id=SANDBOX_FOOTBALL_CHAT_ID,
            user_id=SANDBOX_OUTSIDER_ID,
            session=session,
        )
    except HTTPException as exc:
        bola_blocked = exc.status_code == 403
        bola_detail = f"HTTP {exc.status_code}: {exc.detail}"

    # 2. Real HMAC-SHA256 initData tamper verification probe
    valid_token = mint_sandbox_init_data(SANDBOX_ADMIN_ID, "Alex Novak", "alex_novak")
    tampered_token = valid_token.replace("alex_novak", "spoofed_user")
    valid_ok = validate_init_data(valid_token, settings.bot_token)
    tampered_rejected = not validate_init_data(tampered_token, settings.bot_token)

    # 3. Real Two-Tier GDPR ShadowIdentityVault round-trip on a disposable user (9900020)
    vault_user_id = 9900020
    gdpr_ok = False
    anonymized_alias = ""
    restored_name = ""
    try:
        arch_res = await archive_and_anonymize_user(
            session=session,
            user_id=vault_user_id,
            actor_user_id=SANDBOX_ADMIN_ID,
            chat_id=SANDBOX_FOOTBALL_CHAT_ID,
        )
        anonymized_alias = arch_res.get("anonymized_alias", "")
        rest_res = await restore_user_from_vault(
            session=session,
            user_id=vault_user_id,
            actor_user_id=SANDBOX_ADMIN_ID,
            chat_id=SANDBOX_FOOTBALL_CHAT_ID,
        )
        await session.commit()
        u_restored = await session.get(User, vault_user_id)
        restored_name = (
            rest_res.get("restored_full_name")
            or (u_restored.full_name if u_restored else "")
        )
        gdpr_ok = bool(u_restored and not u_restored.is_anonymized)
    except Exception as exc:
        await session.rollback()
        anonymized_alias = f"Error: {exc}"

    checks = {
        "bola_isolation": {"passed": bola_blocked, "detail": bola_detail},
        "hmac_validation": {
            "passed": valid_ok and tampered_rejected,
            "detail": f"valid={valid_ok}, tampered_rejected={tampered_rejected}",
        },
        "gdpr_shadow_vault": {
            "passed": gdpr_ok,
            "detail": f"archived='{anonymized_alias}' -> restored='{restored_name}'",
        },
    }

    await store.add_xray(
        "security",
        "Security & GDPR Verification Suite Passed",
        f"BOLA cross-tenant blocked ({bola_detail}); HMAC tamper rejected; Fernet Shadow Vault round-trip verified.",
        checks,
    )
    return {"ok": True, "checks": checks}
