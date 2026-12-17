import asyncio
from datetime import datetime, timezone
import json
import logging
from typing import Any, Optional
import weakref

from aiogram.client.session.middlewares.base import (
    BaseRequestMiddleware,
    NextRequestMiddlewareType,
)
from aiogram.methods import (
    AnswerCallbackQuery,
    DeleteMessage,
    EditMessageReplyMarkup,
    EditMessageText,
    GetChat,
    PinChatMessage,
    SendChatAction,
    SendDocument,
    SendMessage,
    SendPhoto,
    TelegramMethod,
    UnpinChatMessage,
)
from aiogram.methods.base import Response
from aiogram.types import Chat as TgChat
from aiogram.types import Message as TgMessage

from app.config import settings

logger = logging.getLogger(__name__)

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

SANDBOX_EVENTS_CHANNEL = "sandbox:events"
SANDBOX_ACTIVE_CHATS_KEY = "sandbox:active_chats"
SANDBOX_XRAY_KEY = "sandbox:xray"
SANDBOX_CONFIG_KEY = "sandbox:config"


def is_sandbox_target(chat_id: Any) -> bool:
    """Returns True if `chat_id` belongs to the isolated demo sandbox space."""
    if chat_id is None:
        return False
    try:
        cid = int(chat_id)
    except (TypeError, ValueError):
        return False
    return (
        cid in SANDBOX_CHAT_IDS
        or cid <= -990000000
        or (SANDBOX_USER_ID_MIN <= cid <= SANDBOX_USER_ID_MAX)
    )


def serialize_reply_markup(reply_markup: Any) -> list[list[dict[str, Any]]]:
    """Converts Aiogram InlineKeyboardMarkup into JSON-serializable button rows."""
    if reply_markup is None:
        return []
    inline_kb = getattr(reply_markup, "inline_keyboard", None)
    if not inline_kb:
        return []
    rows: list[list[dict[str, Any]]] = []
    for row in inline_kb:
        btn_row: list[dict[str, Any]] = []
        for btn in row:
            web_app = getattr(btn, "web_app", None)
            btn_row.append(
                {
                    "text": getattr(btn, "text", ""),
                    "callback_data": getattr(btn, "callback_data", None),
                    "url": getattr(btn, "url", None),
                    "web_app_url": getattr(web_app, "url", None) if web_app else None,
                }
            )
        if btn_row:
            rows.append(btn_row)
    return rows


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class SandboxStore:
    """
    Hybrid Redis + in-memory store for virtual Telegram messages, inline keyboards,
    X-Ray telemetry logs, hybrid mirroring config, and SSE Pub/Sub fan-out.
    """

    def __init__(self) -> None:
        self._loop_redis: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, Any
        ] = weakref.WeakKeyDictionary()
        self._loop_redis_dead: weakref.WeakSet[asyncio.AbstractEventLoop] = (
            weakref.WeakSet()
        )
        # In-memory fallback (used in unit tests without Redis)
        self._mem_seq: dict[int, int] = {}
        self._mem_messages: dict[int, dict[int, dict[str, Any]]] = {}
        self._mem_active_chats: set[int] = set()
        self._mem_xray: list[dict[str, Any]] = []
        self._mem_config: dict[str, Any] = {
            "mirror_enabled": bool(settings.sandbox_mirror_chat_id),
            "mirror_chat_id": settings.sandbox_mirror_chat_id,
        }
        self._mem_mirror_map: dict[int, dict[int, int]] = {}
        self._mem_last_toast: dict[str, dict[str, Any]] = {}
        self._mem_queues: set[asyncio.Queue[str]] = set()

    async def _get_redis(self):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None

        if loop in self._loop_redis_dead:
            return None

        client = self._loop_redis.get(loop)
        if client is not None:
            return client

        try:
            import redis.asyncio as aioredis

            client = aioredis.from_url(
                settings.REDIS_CACHE_URL,
                decode_responses=True,
                socket_connect_timeout=0.35,
                socket_timeout=0.5,
            )
            await client.ping()
            self._loop_redis[loop] = client
            return client
        except Exception:
            self._loop_redis_dead.add(loop)
            return None

    async def publish_event(self, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, default=str)
        r = await self._get_redis()
        if r is not None:
            try:
                await r.publish(SANDBOX_EVENTS_CHANNEL, raw)
            except Exception as exc:
                logger.debug(f"Sandbox Redis publish failed: {exc}")

        for q in list(self._mem_queues):
            try:
                q.put_nowait(raw)
            except asyncio.QueueFull:
                pass

    async def subscribe_events(self):
        """Async generator yielding JSON event strings for SSE clients."""
        r = await self._get_redis()
        if r is not None:
            pubsub = r.pubsub()
            try:
                await pubsub.subscribe(SANDBOX_EVENTS_CHANNEL)
                while True:
                    msg = await pubsub.get_message(
                        ignore_subscribe_messages=True, timeout=10.0
                    )
                    if msg and msg.get("data"):
                        yield str(msg["data"])
                    else:
                        yield None
            finally:
                try:
                    await pubsub.unsubscribe(SANDBOX_EVENTS_CHANNEL)
                    await pubsub.close()
                except Exception:
                    pass
            return

        q: asyncio.Queue[str] = asyncio.Queue(maxsize=100)
        self._mem_queues.add(q)
        try:
            while True:
                try:
                    item = await asyncio.wait_for(q.get(), timeout=10.0)
                    yield item
                except asyncio.TimeoutError:
                    yield None
        finally:
            self._mem_queues.discard(q)

    async def clear(self) -> None:
        self._mem_seq.clear()
        self._mem_messages.clear()
        self._mem_active_chats.clear()
        self._mem_xray.clear()
        self._mem_mirror_map.clear()
        self._mem_last_toast.clear()

        r = await self._get_redis()
        if r is not None:
            try:
                keys = []
                async for k in r.scan_iter(match="sandbox:*"):
                    if k != SANDBOX_CONFIG_KEY:
                        keys.append(k)
                if keys:
                    await r.delete(*keys)
            except Exception as exc:
                logger.debug(f"Sandbox Redis clear failed: {exc}")

        await self.publish_event({"type": "sandbox_reset", "ts": _now_iso()})

    async def _next_msg_id(self, chat_id: int) -> int:
        r = await self._get_redis()
        if r is not None:
            try:
                seq_key = f"sandbox:msg_seq:{chat_id}"
                val = await r.incr(seq_key)
                if val == 1:
                    val = await r.incrby(seq_key, 1000)
                return int(val)
            except Exception:
                pass
        nxt = self._mem_seq.get(chat_id, 1000) + 1
        self._mem_seq[chat_id] = nxt
        return nxt

    async def add_message(
        self,
        *,
        chat_id: int,
        sender_type: str,
        sender_id: int,
        sender_name: str,
        text: str,
        reply_markup: Optional[list[list[dict[str, Any]]]] = None,
        media_type: Optional[str] = None,
        file_name: Optional[str] = None,
    ) -> dict[str, Any]:
        cid = int(chat_id)
        msg_id = await self._next_msg_id(cid)
        now = _now_iso()
        record = {
            "message_id": msg_id,
            "chat_id": cid,
            "sender_type": sender_type,
            "sender_id": int(sender_id),
            "sender_name": sender_name,
            "text": text or "",
            "reply_markup": reply_markup or [],
            "is_pinned": False,
            "is_deleted": False,
            "media_type": media_type,
            "file_name": file_name,
            "created_at": now,
            "updated_at": now,
        }

        r = await self._get_redis()
        if r is not None:
            try:
                await r.hset(f"sandbox:chat:{cid}:messages", str(msg_id), json.dumps(record))
                await r.sadd(SANDBOX_ACTIVE_CHATS_KEY, str(cid))
            except Exception:
                self._mem_messages.setdefault(cid, {})[msg_id] = record
                self._mem_active_chats.add(cid)
        else:
            self._mem_messages.setdefault(cid, {})[msg_id] = record
            self._mem_active_chats.add(cid)

        await self.publish_event(
            {"type": "message_new", "chat_id": cid, "message": record}
        )
        return record

    async def edit_message(
        self,
        *,
        chat_id: int,
        message_id: int,
        text: Optional[str] = None,
        reply_markup: Optional[list[list[dict[str, Any]]]] = None,
    ) -> Optional[dict[str, Any]]:
        cid = int(chat_id)
        mid = int(message_id)
        record: Optional[dict[str, Any]] = None

        r = await self._get_redis()
        if r is not None:
            try:
                raw = await r.hget(f"sandbox:chat:{cid}:messages", str(mid))
                if raw:
                    record = json.loads(raw)
            except Exception:
                record = None

        if record is None:
            record = self._mem_messages.get(cid, {}).get(mid)

        if record is None:
            return None

        if text is not None:
            record["text"] = text
        if reply_markup is not None:
            record["reply_markup"] = reply_markup
        record["updated_at"] = _now_iso()

        if r is not None:
            try:
                await r.hset(f"sandbox:chat:{cid}:messages", str(mid), json.dumps(record))
            except Exception:
                self._mem_messages.setdefault(cid, {})[mid] = record
        else:
            self._mem_messages.setdefault(cid, {})[mid] = record

        await self.publish_event(
            {"type": "message_edit", "chat_id": cid, "message": record}
        )
        return record

    async def delete_message(self, *, chat_id: int, message_id: int) -> bool:
        cid = int(chat_id)
        mid = int(message_id)
        r = await self._get_redis()
        if r is not None:
            try:
                await r.hdel(f"sandbox:chat:{cid}:messages", str(mid))
            except Exception:
                pass
        self._mem_messages.get(cid, {}).pop(mid, None)
        await self.publish_event(
            {"type": "message_delete", "chat_id": cid, "message_id": mid}
        )
        return True

    async def set_pinned(self, *, chat_id: int, message_id: int, pinned: bool) -> None:
        cid = int(chat_id)
        mid = int(message_id)
        msgs = await self.get_messages(cid)
        r = await self._get_redis()
        for m in msgs:
            new_pin = (m["message_id"] == mid) if pinned else (False if m["message_id"] == mid else m.get("is_pinned", False))
            if m.get("is_pinned", False) != new_pin:
                m["is_pinned"] = new_pin
                if r is not None:
                    try:
                        await r.hset(
                            f"sandbox:chat:{cid}:messages",
                            str(m["message_id"]),
                            json.dumps(m),
                        )
                    except Exception:
                        pass
                self._mem_messages.setdefault(cid, {})[m["message_id"]] = m
        await self.publish_event(
            {"type": "message_pin", "chat_id": cid, "message_id": mid, "is_pinned": pinned}
        )

    async def get_messages(self, chat_id: int) -> list[dict[str, Any]]:
        cid = int(chat_id)
        r = await self._get_redis()
        if r is not None:
            try:
                raw_map = await r.hgetall(f"sandbox:chat:{cid}:messages")
                items = [json.loads(v) for v in raw_map.values()]
                items.sort(key=lambda x: int(x.get("message_id", 0)))
                return items
            except Exception:
                pass
        items = list(self._mem_messages.get(cid, {}).values())
        items.sort(key=lambda x: int(x.get("message_id", 0)))
        return items

    async def get_all_messages(self) -> dict[str, list[dict[str, Any]]]:
        r = await self._get_redis()
        chat_ids: set[int] = set(self._mem_active_chats)
        if r is not None:
            try:
                raw_ids = await r.smembers(SANDBOX_ACTIVE_CHATS_KEY)
                for raw_id in raw_ids:
                    chat_ids.add(int(raw_id))
            except Exception:
                pass

        result: dict[str, list[dict[str, Any]]] = {}
        for cid in sorted(chat_ids):
            msgs = await self.get_messages(cid)
            if msgs:
                result[str(cid)] = msgs
        return result

    async def add_xray(
        self,
        category: str,
        title: str,
        detail: str,
        metrics: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        entry = {
            "ts": _now_iso(),
            "category": category,
            "title": title,
            "detail": detail,
            "metrics": metrics or {},
        }
        r = await self._get_redis()
        if r is not None:
            try:
                await r.lpush(SANDBOX_XRAY_KEY, json.dumps(entry))
                await r.ltrim(SANDBOX_XRAY_KEY, 0, 149)
            except Exception:
                self._mem_xray.insert(0, entry)
                self._mem_xray = self._mem_xray[:150]
        else:
            self._mem_xray.insert(0, entry)
            self._mem_xray = self._mem_xray[:150]

        await self.publish_event({"type": "xray", "entry": entry})
        return entry

    async def get_xray(self, limit: int = 60) -> list[dict[str, Any]]:
        r = await self._get_redis()
        if r is not None:
            try:
                raw_list = await r.lrange(SANDBOX_XRAY_KEY, 0, max(0, limit - 1))
                return [json.loads(item) for item in raw_list]
            except Exception:
                pass
        return self._mem_xray[:limit]

    async def get_mirror_config(self) -> dict[str, Any]:
        r = await self._get_redis()
        if r is not None:
            try:
                cfg = await r.hgetall(SANDBOX_CONFIG_KEY)
                if cfg:
                    raw_cid = cfg.get("mirror_chat_id") or ""
                    return {
                        "mirror_enabled": cfg.get("mirror_enabled") == "1",
                        "mirror_chat_id": int(raw_cid) if raw_cid else None,
                    }
            except Exception:
                pass
        return dict(self._mem_config)

    async def set_mirror_config(
        self, enabled: bool, chat_id: Optional[int]
    ) -> dict[str, Any]:
        self._mem_config = {
            "mirror_enabled": bool(enabled),
            "mirror_chat_id": int(chat_id) if chat_id is not None else None,
        }
        r = await self._get_redis()
        if r is not None:
            try:
                await r.hset(
                    SANDBOX_CONFIG_KEY,
                    mapping={
                        "mirror_enabled": "1" if enabled else "0",
                        "mirror_chat_id": str(chat_id) if chat_id is not None else "",
                    },
                )
            except Exception:
                pass
        await self.publish_event({"type": "mirror_config", **self._mem_config})
        return self._mem_config

    async def set_mirror_msg_id(
        self, virtual_chat_id: int, virtual_msg_id: int, real_msg_id: int
    ) -> None:
        self._mem_mirror_map.setdefault(int(virtual_chat_id), {})[
            int(virtual_msg_id)
        ] = int(real_msg_id)
        r = await self._get_redis()
        if r is not None:
            try:
                await r.hset(
                    f"sandbox:mirror_map:{int(virtual_chat_id)}",
                    str(int(virtual_msg_id)),
                    str(int(real_msg_id)),
                )
            except Exception:
                pass

    async def get_mirror_msg_id(
        self, virtual_chat_id: int, virtual_msg_id: int
    ) -> Optional[int]:
        r = await self._get_redis()
        if r is not None:
            try:
                val = await r.hget(
                    f"sandbox:mirror_map:{int(virtual_chat_id)}",
                    str(int(virtual_msg_id)),
                )
                if val:
                    return int(val)
            except Exception:
                pass
        return self._mem_mirror_map.get(int(virtual_chat_id), {}).get(
            int(virtual_msg_id)
        )

    async def record_callback_toast(
        self, callback_query_id: str, text: Optional[str], show_alert: bool
    ) -> None:
        payload = {"text": text or "", "show_alert": bool(show_alert)}
        self._mem_last_toast[callback_query_id] = payload
        r = await self._get_redis()
        if r is not None:
            try:
                await r.set(
                    f"sandbox:toast:{callback_query_id}",
                    json.dumps(payload),
                    ex=30,
                )
            except Exception:
                pass
        await self.publish_event(
            {
                "type": "callback_answer",
                "callback_query_id": callback_query_id,
                **payload,
            }
        )

    async def pop_callback_toast(
        self, callback_query_id: str
    ) -> Optional[dict[str, Any]]:
        val = self._mem_last_toast.pop(callback_query_id, None)
        if val is not None:
            return val
        r = await self._get_redis()
        if r is not None:
            try:
                raw = await r.get(f"sandbox:toast:{callback_query_id}")
                if raw:
                    await r.delete(f"sandbox:toast:{callback_query_id}")
                    return json.loads(raw)
            except Exception:
                pass
        return None


sandbox_store = SandboxStore()


def _make_tg_message(
    chat_id: int,
    message_id: int,
    text: str = "",
) -> TgMessage:
    cid = int(chat_id)
    chat_type = "private" if cid > 0 else "supergroup"
    return TgMessage(
        message_id=int(message_id),
        date=datetime.now(timezone.utc),
        chat=TgChat(id=cid, type=chat_type),
        text=text or "",
    )


class SandboxTelegramMiddleware(BaseRequestMiddleware):
    """
    Aiogram session middleware that intercepts outbound Telegram API calls
    targeting virtual sandbox chats/users (`is_sandbox_target`), stores them in
    `SandboxStore`, pushes live SSE events, and optionally mirrors the primary
    demo group to a configured real Telegram test chat.
    """

    def __init__(self, store: Optional[SandboxStore] = None) -> None:
        self._store = store or sandbox_store

    async def _maybe_mirror(
        self,
        make_request: NextRequestMiddlewareType[Any],
        bot: Any,
        method: TelegramMethod[Any],
        virtual_chat_id: int,
        virtual_msg_id: Optional[int] = None,
    ) -> None:
        if int(virtual_chat_id) != SANDBOX_FOOTBALL_CHAT_ID:
            return
        cfg = await self._store.get_mirror_config()
        target_chat_id = cfg.get("mirror_chat_id")
        if not cfg.get("mirror_enabled") or not target_chat_id:
            return

        try:
            if isinstance(method, SendMessage):
                cloned = method.model_copy(update={"chat_id": target_chat_id})
                res = await make_request(bot, cloned)
                real_mid = getattr(res, "message_id", None)
                if virtual_msg_id and real_mid:
                    await self._store.set_mirror_msg_id(
                        virtual_chat_id, virtual_msg_id, int(real_mid)
                    )
            elif isinstance(method, (EditMessageText, EditMessageReplyMarkup)):
                if virtual_msg_id is None:
                    return
                real_mid = await self._store.get_mirror_msg_id(
                    virtual_chat_id, virtual_msg_id
                )
                if not real_mid:
                    return
                cloned = method.model_copy(
                    update={"chat_id": target_chat_id, "message_id": real_mid}
                )
                await make_request(bot, cloned)
            elif isinstance(method, (DeleteMessage, PinChatMessage, UnpinChatMessage)):
                if virtual_msg_id is None:
                    return
                real_mid = await self._store.get_mirror_msg_id(
                    virtual_chat_id, virtual_msg_id
                )
                if not real_mid:
                    return
                cloned = method.model_copy(
                    update={"chat_id": target_chat_id, "message_id": real_mid}
                )
                await make_request(bot, cloned)
        except Exception as exc:
            await self._store.add_xray(
                "mirror",
                "Hybrid Mirror Warning",
                f"Real Telegram mirror call skipped/failed: {str(exc)[:180]}",
            )

    async def __call__(
        self,
        make_request: NextRequestMiddlewareType[Any],
        bot: Any,
        method: TelegramMethod[Any],
    ) -> Response[Any]:
        if isinstance(method, AnswerCallbackQuery):
            cb_id = str(getattr(method, "callback_query_id", "") or "")
            if cb_id.startswith("sandbox_"):
                await self._store.record_callback_toast(
                    cb_id,
                    getattr(method, "text", None),
                    bool(getattr(method, "show_alert", False)),
                )
                return True  # type: ignore[return-value]
            return await make_request(bot, method)

        raw_chat_id = getattr(method, "chat_id", None)
        if not is_sandbox_target(raw_chat_id):
            return await make_request(bot, method)

        if isinstance(method, GetChat):
            cid = int(raw_chat_id)
            chat_type = "private" if cid > 0 else "supergroup"
            return TgChat(id=cid, type=chat_type, title=f"Sandbox Chat {cid}")  # type: ignore[return-value]

        chat_id = int(raw_chat_id)
        bot_name = getattr(settings, "bot_username", "sports_manager_bot") or "sports_manager_bot"
        sender_label = f"Event Manager Bot (@{bot_name})"

        if isinstance(method, SendMessage):
            kb = serialize_reply_markup(getattr(method, "reply_markup", None))
            rec = await self._store.add_message(
                chat_id=chat_id,
                sender_type="bot",
                sender_id=0,
                sender_name=sender_label,
                text=str(getattr(method, "text", "") or ""),
                reply_markup=kb,
            )
            await self._maybe_mirror(
                make_request, bot, method, chat_id, rec["message_id"]
            )
            return _make_tg_message(chat_id, rec["message_id"], rec["text"])  # type: ignore[return-value]

        if isinstance(method, EditMessageText):
            mid = int(getattr(method, "message_id", 0) or 0)
            kb = serialize_reply_markup(getattr(method, "reply_markup", None))
            rec = await self._store.edit_message(
                chat_id=chat_id,
                message_id=mid,
                text=str(getattr(method, "text", "") or ""),
                reply_markup=kb,
            )
            if rec is None:
                rec = await self._store.add_message(
                    chat_id=chat_id,
                    sender_type="bot",
                    sender_id=0,
                    sender_name=sender_label,
                    text=str(getattr(method, "text", "") or ""),
                    reply_markup=kb,
                )
            await self._maybe_mirror(make_request, bot, method, chat_id, mid)
            return _make_tg_message(chat_id, rec["message_id"], rec["text"])  # type: ignore[return-value]

        if isinstance(method, EditMessageReplyMarkup):
            mid = int(getattr(method, "message_id", 0) or 0)
            kb = serialize_reply_markup(getattr(method, "reply_markup", None))
            rec = await self._store.edit_message(
                chat_id=chat_id,
                message_id=mid,
                reply_markup=kb,
            )
            await self._maybe_mirror(make_request, bot, method, chat_id, mid)
            if rec:
                return _make_tg_message(chat_id, rec["message_id"], rec["text"])  # type: ignore[return-value]
            return _make_tg_message(chat_id, mid, "")  # type: ignore[return-value]

        if isinstance(method, DeleteMessage):
            mid = int(getattr(method, "message_id", 0) or 0)
            await self._store.delete_message(chat_id=chat_id, message_id=mid)
            await self._maybe_mirror(make_request, bot, method, chat_id, mid)
            return True  # type: ignore[return-value]

        if isinstance(method, PinChatMessage):
            mid = int(getattr(method, "message_id", 0) or 0)
            await self._store.set_pinned(chat_id=chat_id, message_id=mid, pinned=True)
            await self._maybe_mirror(make_request, bot, method, chat_id, mid)
            return True  # type: ignore[return-value]

        if isinstance(method, UnpinChatMessage):
            mid = int(getattr(method, "message_id", 0) or 0)
            await self._store.set_pinned(chat_id=chat_id, message_id=mid, pinned=False)
            await self._maybe_mirror(make_request, bot, method, chat_id, mid)
            return True  # type: ignore[return-value]

        if isinstance(method, (SendPhoto, SendDocument)):
            media_type = "photo" if isinstance(method, SendPhoto) else "document"
            media_obj = getattr(method, media_type, None)
            file_name = getattr(media_obj, "filename", None) or (
                media_type + (".png" if media_type == "photo" else ".dat")
            )
            caption = str(getattr(method, "caption", "") or "")
            kb = serialize_reply_markup(getattr(method, "reply_markup", None))
            rec = await self._store.add_message(
                chat_id=chat_id,
                sender_type="bot",
                sender_id=0,
                sender_name=sender_label,
                text=caption or f"[{media_type.title()}: {file_name}]",
                reply_markup=kb,
                media_type=media_type,
                file_name=str(file_name),
            )
            return _make_tg_message(chat_id, rec["message_id"], rec["text"])  # type: ignore[return-value]

        if isinstance(method, SendChatAction):
            return True  # type: ignore[return-value]

        return True  # type: ignore[return-value]


def install_sandbox_middleware(bot_instance: Any) -> bool:
    """Idempotently attaches SandboxTelegramMiddleware when demo_sandbox_enabled is True."""
    if not getattr(settings, "demo_sandbox_enabled", False):
        return False
    session = getattr(bot_instance, "session", None)
    if session is None or getattr(session, "_sandbox_middleware_installed", False):
        return False
    middleware_registry = getattr(session, "middleware", None)
    if middleware_registry is None:
        return False
    middleware_registry(SandboxTelegramMiddleware())
    setattr(session, "_sandbox_middleware_installed", True)
    return True
