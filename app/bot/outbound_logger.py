import logging
from pathlib import Path
import time
from typing import Any, Optional

from aiogram.client.session.middlewares.base import BaseRequestMiddleware, NextRequestMiddlewareType
from aiogram.methods import TelegramMethod
from aiogram.methods.base import Response

from app.core.logging_config import request_id_var, tenant_chat_id_var
from app.core.metrics import (
    BOT_OUTBOUND_DURATION_SECONDS,
    BOT_OUTBOUND_MESSAGES_TOTAL,
)

logger = logging.getLogger(__name__)

AUDITED_METHOD_TYPES: dict[str, tuple[str, str]] = {
    "SendMessage": ("send_message", "text"),
    "SendDocument": ("send_document", "document"),
    "SendPhoto": ("send_photo", "photo"),
    "SendVideo": ("send_video", "video"),
    "SendPoll": ("send_poll", "poll"),
    "EditMessageText": ("edit_message_text", "edit"),
    "DeleteMessage": ("delete_message", "delete"),
    "CopyMessage": ("copy_message", "other"),
    "ForwardMessage": ("forward_message", "other"),
}


def extract_outbound_metadata(method: Any) -> Optional[dict[str, Any]]:
    """Extracts structured audit metadata for significant outbound Telegram methods."""
    cls_name = type(method).__name__
    mapped = AUDITED_METHOD_TYPES.get(cls_name)
    if mapped is None:
        return None

    method_name, content_type = mapped
    raw_chat_id = getattr(method, "chat_id", None)
    target_chat_id: Optional[int] = None
    if raw_chat_id is not None:
        try:
            target_chat_id = int(raw_chat_id)
        except (TypeError, ValueError):
            target_chat_id = None

    if target_chat_id is None:
        return None

    direction = "dm" if target_chat_id > 0 else "group_post"

    raw_text = (
        getattr(method, "text", None)
        or getattr(method, "caption", None)
        or getattr(method, "question", None)
        or ""
    )
    text_preview = str(raw_text)[:1500] if raw_text else None

    file_name: Optional[str] = None
    media_obj = (
        getattr(method, "document", None)
        or getattr(method, "photo", None)
        or getattr(method, "video", None)
    )
    if media_obj is not None:
        fname = getattr(media_obj, "filename", None)
        if fname:
            file_name = str(fname)[:255]
        elif isinstance(media_obj, str):
            file_name = Path(media_obj).name[:255] or media_obj[:255]

    return {
        "target_chat_id": target_chat_id,
        "direction": direction,
        "method": method_name,
        "content_type": content_type,
        "file_name": file_name,
        "text_preview": text_preview,
    }


class OutboundBotAuditMiddleware(BaseRequestMiddleware):
    """
    Aiogram client session middleware capturing all outbound messages, files,
    group posts, edits, and delivery errors into `bot_outbound_logs`.
    """

    def __init__(self, session_maker=None):
        self._session_maker = session_maker

    def _resolve_session_maker(self):
        if self._session_maker is not None:
            return self._session_maker
        from app.db.database import async_session_maker

        return async_session_maker

    async def __call__(
        self,
        make_request: NextRequestMiddlewareType[Any],
        bot: Any,
        method: TelegramMethod[Any],
    ) -> Response[Any]:
        meta = extract_outbound_metadata(method)
        if meta is None:
            return await make_request(bot, method)

        t0 = time.monotonic()
        status = "sent"
        error_detail: Optional[str] = None
        telegram_message_id: Optional[int] = None

        try:
            result = await make_request(bot, method)
            msg_id = getattr(result, "message_id", None)
            if msg_id is not None:
                try:
                    telegram_message_id = int(msg_id)
                except (TypeError, ValueError):
                    telegram_message_id = None
            return result
        except Exception as exc:
            status = "failed"
            error_detail = str(exc)[:500]
            raise
        finally:
            elapsed_s = max(0.0, time.monotonic() - t0)
            duration_ms = int(elapsed_s * 1000)
            BOT_OUTBOUND_MESSAGES_TOTAL.labels(
                direction=meta["direction"],
                method=meta["method"],
                status=status,
            ).inc()
            BOT_OUTBOUND_DURATION_SECONDS.labels(method=meta["method"]).observe(elapsed_s)
            req_id = request_id_var.get()
            source_chat_id = (
                meta["target_chat_id"]
                if meta["direction"] == "group_post"
                else tenant_chat_id_var.get()
            )
            try:
                from app.db.models import BotOutboundLog

                maker = self._resolve_session_maker()
                async with maker() as session:
                    session.add(
                        BotOutboundLog(
                            target_chat_id=meta["target_chat_id"],
                            source_chat_id=source_chat_id,
                            direction=meta["direction"],
                            method=meta["method"],
                            content_type=meta["content_type"],
                            file_name=meta["file_name"],
                            text_preview=meta["text_preview"],
                            status=status,
                            error_detail=error_detail,
                            telegram_message_id=telegram_message_id,
                            request_id=req_id,
                            duration_ms=duration_ms,
                        )
                    )
                    await session.commit()
            except Exception as log_exc:
                logger.debug(f"Failed to persist BotOutboundLog: {log_exc}")


def install_outbound_audit_middleware(bot_instance: Any) -> bool:
    """Idempotently attaches OutboundBotAuditMiddleware to `bot.session`."""
    session = getattr(bot_instance, "session", None)
    if session is None or getattr(session, "_outbound_audit_installed", False):
        return False
    middleware_registry = getattr(session, "middleware", None)
    if middleware_registry is None:
        return False
    middleware_registry(OutboundBotAuditMiddleware())
    setattr(session, "_outbound_audit_installed", True)
    return True
