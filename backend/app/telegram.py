"""Telegram control-plane helpers.

The bot is intentionally a thin interface over allow-listed, server-side functions.
It never evaluates SQL, shell commands, or arbitrary Python from Telegram input.
"""
from __future__ import annotations

import hashlib
import hmac
from html import escape
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .config import get_settings
from .models import AuditLog, CustomerMessage, Order, Project, SiteLink, SiteSetting, TelegramAdmin, User, VisitEvent

logger = logging.getLogger(__name__)
_pending_confirmations: dict[int, tuple[str, float]] = {}


def _esc(value: Any) -> str:
    return escape(str(value), quote=False)


def _settings():
    return get_settings()


def allowed_chat_ids(db: Session | None = None) -> set[int]:
    raw = _settings().telegram_admin_chat_id
    result: set[int] = set()
    for value in raw.split(","):
        value = value.strip()
        if value:
            try:
                result.add(int(value))
            except ValueError:
                logger.warning("Ignoring malformed Telegram chat id")
    if db is not None:
        result.update(db.scalars(select(TelegramAdmin.chat_id).where(TelegramAdmin.is_active.is_(True))))
    return result


def is_allowed_chat(chat_id: int | str | None, db: Session | None = None) -> bool:
    try:
        return int(chat_id) in allowed_chat_ids(db)
    except (TypeError, ValueError):
        return False


def telegram_role(chat_id: int | str | None, db: Session | None = None) -> str:
    try:
        chat_key = str(int(chat_id))
    except (TypeError, ValueError):
        return "none"
    try:
        mapping = json.loads(_settings().telegram_rbac_json or "{}")
    except json.JSONDecodeError:
        mapping = {}
    role = mapping.get(chat_key)
    if role in {"super_admin", "admin", "moderator", "analyst"}:
        return role
    if db is not None:
        admin = db.get(TelegramAdmin, int(chat_key))
        if admin and admin.is_active and admin.role in {"super_admin", "admin", "moderator", "analyst"}:
            return admin.role
    return "super_admin" if int(chat_key) in allowed_chat_ids(db) else "none"


def can_write(chat_id: int | str | None, db: Session | None = None) -> bool:
    return telegram_role(chat_id, db) in {"super_admin", "admin", "moderator"}


def can_manage_admins(chat_id: int | str | None, db: Session | None = None) -> bool:
    return telegram_role(chat_id, db) == "super_admin"


def valid_webhook_secret(value: str | None) -> bool:
    expected = _settings().telegram_webhook_secret
    return bool(expected and value and hmac.compare_digest(value, expected))


def audit(db: Session, *, actor: str, action: str, target: str = "", details: dict[str, Any] | None = None) -> None:
    db.add(AuditLog(actor=actor[:160], action=action[:120], target=target[:160], details_json=json.dumps(details or {}, ensure_ascii=False)))
    db.commit()


def _api_url(method: str) -> str:
    token = _settings().telegram_bot_token
    return f"{_settings().telegram_api_base}/bot{token}/{method}"


def telegram_call(method: str, payload: dict[str, Any]) -> dict[str, Any]:
    if not _settings().telegram_bot_token:
        raise RuntimeError("Telegram bot is not configured")
    response = httpx.post(_api_url(method), json=payload, timeout=12.0)
    response.raise_for_status()
    data = response.json()
    if not data.get("ok"):
        raise RuntimeError("Telegram API rejected the request")
    return data


def configure_webhook() -> bool:
    """Register the production webhook using Render-only environment secrets."""
    settings = _settings()
    if not settings.telegram_enabled or not settings.telegram_bot_token or not settings.telegram_webhook_secret:
        return False
    telegram_call(
        "setWebhook",
        {
            "url": "https://spatialos-portfolio.onrender.com/api/telegram/webhook",
            "secret_token": settings.telegram_webhook_secret,
            "allowed_updates": ["message", "callback_query"],
        },
    )
    logger.info("Telegram webhook configured")
    return True


def send_message(chat_id: int | str, text: str, keyboard: list[list[dict[str, str]]] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    if keyboard:
        payload["reply_markup"] = {"inline_keyboard": keyboard}
    return telegram_call("sendMessage", payload)


def edit_message(chat_id: int | str, message_id: int, text: str, keyboard: list[list[dict[str, str]]] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"chat_id": chat_id, "message_id": message_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    if keyboard:
        payload["reply_markup"] = {"inline_keyboard": keyboard}
    return telegram_call("editMessageText", payload)


def answer_callback(callback_id: str) -> None:
    try:
        telegram_call("answerCallbackQuery", {"callback_query_id": callback_id})
    except Exception:
        logger.exception("Could not acknowledge Telegram callback")


def _button(label: str, action: str) -> dict[str, str]:
    return {"text": label, "callback_data": action}


def main_keyboard() -> list[list[dict[str, str]]]:
    return [
        [_button("📊 الإحصائيات", "stats"), _button("👥 المستخدمون", "users:0")],
        [_button("📩 الرسائل", "messages:0"), _button("🛠️ الطلبات", "orders:0")],
        [_button("📁 المشاريع", "projects"), _button("🔗 الروابط", "links")],
        [_button("📈 الزيارات", "visits"), _button("🔔 آخر الأحداث", "audit:0")],
        [_button("⚙️ إعدادات الموقع", "settings")],
        [_button("📊 التقارير", "reports")],
        [_button("👨‍💻 المشرفون", "admins")],
    ]


def menu_text() -> str:
    return "<b>لوحة تحكم SpatialOS</b>\nاختر عملية آمنة من القائمة التالية."


def _safe_text_intent(text: str) -> str | None:
    normalized = text.casefold()
    if normalized in {"/stats", "stats", "احصائيات", "إحصائيات", "الاحصائيات", "الإحصائيات"} or "عدد المستخدمين" in normalized:
        return "stats"
    if normalized in {"/users", "users", "المستخدمين", "آخر المستخدمين", "اخر المستخدمين"}:
        return "users:0"
    if normalized in {"/messages", "messages", "الرسائل", "الاستفسارات"}:
        return "messages:0"
    if normalized in {"/orders", "orders", "الطلبات"}:
        return "orders:0"
    return None


def _page_buttons(kind: str, page: int, has_next: bool = True) -> list[list[dict[str, str]]]:
    row: list[dict[str, str]] = []
    if page > 0:
        row.append(_button("‹ السابق", f"{kind}:{page - 1}"))
    if has_next:
        row.append(_button("التالي ›", f"{kind}:{page + 1}"))
    return [row, [_button("↩ القائمة الرئيسية", "home")]]


def _confirm_keyboard(action: str) -> list[list[dict[str, str]]]:
    return [[_button("تأكيد", f"confirm:{action}"), _button("إلغاء", "cancel")]]


def _queue_confirmation(chat_id: int, action: str) -> None:
    _pending_confirmations[chat_id] = (action, time.monotonic() + 120)


def render_stats(db: Session) -> str:
    users = db.scalar(select(func.count(User.id))) or 0
    active = db.scalar(select(func.count(User.id)).where(User.is_active.is_(True))) or 0
    messages = db.scalar(select(func.count(CustomerMessage.id))) or 0
    orders = db.scalar(select(func.count(Order.id))) or 0
    visits = db.scalar(select(func.count(VisitEvent.id))) or 0
    projects = db.scalar(select(func.count(Project.id)).where(Project.is_visible.is_(True))) or 0
    return ("<b>📊 الإحصائيات العامة</b>\n\n"
            f"المستخدمون: <b>{users}</b> (نشطون: {active})\n"
            f"الرسائل: <b>{messages}</b>\nالطلبات: <b>{orders}</b>\n"
            f"الزيارات: <b>{visits}</b>\nالمشاريع الظاهرة: <b>{projects}</b>")


def render_users(db: Session, page: int) -> tuple[str, list[list[dict[str, str]]]]:
    rows = list(db.scalars(select(User).order_by(User.created_at.desc()).offset(page * 8).limit(9)))
    text = "<b>👥 أحدث المستخدمين</b>\n\n"
    for item in rows[:8]:
        state = "نشط" if item.is_active else "معطل"
        text += f"#{item.id} {_esc(item.name)} — {_esc(item.email)} ({state})\n"
    keys = _page_buttons("users", page, len(rows) > 8)
    if rows:
        keys.insert(-1, [_button("تفعيل/تعطيل مستخدم", f"ask:user_toggle:{rows[0].id}")])
    return text if rows else text + "لا توجد نتائج.", keys


def render_messages(db: Session, page: int) -> tuple[str, list[list[dict[str, str]]]]:
    rows = list(db.scalars(select(CustomerMessage).order_by(CustomerMessage.created_at.desc()).offset(page * 5).limit(6)))
    text = "<b>📩 الرسائل والاستفسارات</b>\n\n"
    for item in rows[:5]:
        subject = item.subject or "بدون عنوان"
        text += f"#{item.id} <b>{_esc(subject)}</b> — {_esc(item.status)}\n{_esc(item.name)}: {_esc(item.message[:120])}\n\n"
    keys = _page_buttons("messages", page, len(rows) > 5)
    if rows:
        keys.insert(-1, [_button("تعليم أول رسالة كمقروءة", f"ask:message_read:{rows[0].id}")])
    return text if rows else text + "لا توجد رسائل.", keys


def render_orders(db: Session, page: int) -> tuple[str, list[list[dict[str, str]]]]:
    rows = list(db.scalars(select(Order).order_by(Order.created_at.desc()).offset(page * 5).limit(6)))
    text = "<b>🛠️ الطلبات</b>\n\n"
    for item in rows[:5]:
        text += f"#{item.id} <b>{_esc(item.service)}</b> — {_esc(item.status)}\n{_esc(item.details[:120])}\n\n"
    keys = _page_buttons("orders", page, len(rows) > 5)
    if rows:
        keys.insert(-1, [_button("تحديث حالة أول طلب", f"ask:order_next:{rows[0].id}")])
    return text if rows else text + "لا توجد طلبات.", keys


def render_projects(db: Session) -> tuple[str, list[list[dict[str, str]]]]:
    rows = list(db.scalars(select(Project).order_by(Project.sort_order, Project.id)))
    text = "<b>📁 المشاريع</b>\n\n"
    for item in rows:
        visibility = "ظاهر" if item.is_visible else "مخفي"
        text += f"#{item.id} {_esc(item.title)} — {visibility}\n"
    keys = [[_button("تبديل ظهور أول مشروع", f"ask:project_toggle:{rows[0].id}")]] if rows else []
    keys.append([_button("↩ القائمة الرئيسية", "home")])
    return text if rows else text + "لا توجد مشاريع.", keys


def render_links(db: Session) -> tuple[str, list[list[dict[str, str]]]]:
    rows = list(db.scalars(select(SiteLink).order_by(SiteLink.sort_order, SiteLink.id)))
    text = "<b>🔗 روابط الموقع</b>\n\n"
    for item in rows:
        state = "نشط" if item.is_active else "مخفي"
        text += f"#{item.id} {_esc(item.label)} — {state}\n"
    keys = [[_button("تبديل ظهور أول رابط", f"ask:link_toggle:{rows[0].id}")]] if rows else []
    keys.append([_button("↩ القائمة الرئيسية", "home")])
    return text if rows else text + "لا توجد روابط.", keys


def render_visits(db: Session) -> tuple[str, list[list[dict[str, str]]]]:
    total = db.scalar(select(func.count(VisitEvent.id))) or 0
    unique = db.scalar(select(func.count(func.distinct(VisitEvent.session_key)))) or 0
    return f"<b>📈 الزيارات</b>\n\nالإجمالي: <b>{total}</b>\nالجلسات الفريدة: <b>{unique}</b>", [[_button("↩ القائمة الرئيسية", "home")]]


def render_audit(db: Session, page: int) -> tuple[str, list[list[dict[str, str]]]]:
    rows = list(db.scalars(select(AuditLog).order_by(AuditLog.created_at.desc()).offset(page * 8).limit(9)))
    text = "<b>🔔 سجل الأحداث</b>\n\n"
    for item in rows[:8]:
        text += f"{item.created_at:%Y-%m-%d %H:%M} — {_esc(item.actor)}: {_esc(item.action)}\n"
    return text if rows else text + "لا توجد أحداث.", _page_buttons("audit", page, len(rows) > 8)


def render_settings(db: Session) -> tuple[str, list[list[dict[str, str]]]]:
    item = db.get(SiteSetting, "maintenance_mode")
    enabled = bool(item and item.value.lower() == "true")
    state = "مفعّل" if enabled else "متوقف"
    return f"<b>⚙️ إعدادات الموقع</b>\n\nوضع الصيانة: <b>{state}</b>", [
        [_button("تبديل وضع الصيانة", "ask:maintenance_toggle:1")],
        [_button("↩ القائمة الرئيسية", "home")],
    ]


def render_reports(db: Session) -> tuple[str, list[list[dict[str, str]]]]:
    now = datetime.now(timezone.utc)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week = now - timedelta(days=7)
    month = now - timedelta(days=30)

    def count(model: Any, since: datetime | None = None) -> int:
        query = select(func.count(model.id))
        if since is not None:
            query = query.where(model.created_at >= since)
        return int(db.scalar(query) or 0)

    text = (
        "<b>📊 التقارير والتحليلات</b>\n\n"
        f"اليوم — مستخدمون: {count(User, today)} | رسائل: {count(CustomerMessage, today)} | طلبات: {count(Order, today)}\n"
        f"آخر 7 أيام — مستخدمون: {count(User, week)} | رسائل: {count(CustomerMessage, week)} | طلبات: {count(Order, week)}\n"
        f"آخر 30 يومًا — مستخدمون: {count(User, month)} | رسائل: {count(CustomerMessage, month)} | طلبات: {count(Order, month)}\n\n"
        f"إجمالي الزيارات: {count(VisitEvent)}\n"
        "حالة قاعدة البيانات: متصلة"
    )
    return text, [[_button("↩ القائمة الرئيسية", "home")]]


def render_admins(db: Session) -> tuple[str, list[list[dict[str, str]]]]:
    rows = list(db.scalars(select(TelegramAdmin).order_by(TelegramAdmin.created_at)))
    text = "<b>👨‍💻 مشرفو Telegram</b>\n\n"
    for item in rows:
        state = "نشط" if item.is_active else "معطل"
        label = item.label or "بدون اسم"
        text += f"<code>{item.chat_id}</code> — {_esc(label)} — {_esc(item.role)} — {state}\n"
    keys = []
    if rows:
        keys.append([_button("تعطيل/تفعيل أول مشرف", f"ask:telegram_admin_toggle:{rows[0].chat_id}")])
    keys.append([_button("↩ القائمة الرئيسية", "home")])
    return text if rows else text + "لا يوجد مشرفون مضافون من قاعدة البيانات.\nالمشرف الأساسي يحدد من Render.", keys


def _execute_confirmed(action: str, db: Session, actor: str) -> str:
    parts = action.split(":")
    if parts and parts[0] in {"admin_add", "admin_remove"}:
        try:
            target_id = int(parts[1])
        except (IndexError, ValueError):
            return "معرّف المشرف غير صالح."
        if parts[0] == "admin_add":
            role = parts[2] if len(parts) > 2 else "admin"
            if role not in {"super_admin", "admin", "moderator", "analyst"}:
                return "الدور غير صالح."
            item = db.get(TelegramAdmin, target_id) or TelegramAdmin(chat_id=target_id)
            item.role = role
            item.is_active = True
            db.add(item)
            result = f"تمت إضافة المشرف {target_id} بدور {role}."
        else:
            if target_id in allowed_chat_ids():
                return "لا يمكن تعطيل حساب الإنقاذ الموجود في Render."
            item = db.get(TelegramAdmin, target_id)
            if not item:
                return "المشرف غير موجود."
            item.is_active = False
            result = f"تم تعطيل المشرف {target_id}."
        db.commit()
        audit(db, actor=actor, action=f"telegram.{parts[0]}", target=str(target_id), details={"role": parts[2] if len(parts) > 2 else ""})
        return result
    if len(parts) != 3:
        return "العملية غير صالحة."
    kind, raw_id = parts[1], parts[2]
    try:
        item_id = int(raw_id)
    except ValueError:
        return "المعرّف غير صالح."
    if kind == "user_toggle":
        item = db.get(User, item_id)
        if not item:
            return "المستخدم غير موجود."
        item.is_active = not item.is_active
        result = f"تم {'تفعيل' if item.is_active else 'تعطيل'} المستخدم #{item.id}."
    elif kind == "message_read":
        item = db.get(CustomerMessage, item_id)
        if not item:
            return "الرسالة غير موجودة."
        item.status = "read"
        result = f"تم تعليم الرسالة #{item.id} كمقروءة."
    elif kind == "order_next":
        item = db.get(Order, item_id)
        if not item:
            return "الطلب غير موجود."
        transitions = {"pending": "in_progress", "in_progress": "completed", "paid": "completed"}
        item.status = transitions.get(item.status, item.status)
        result = f"حالة الطلب #{item.id}: {item.status}."
    elif kind == "project_toggle":
        item = db.get(Project, item_id)
        if not item:
            return "المشروع غير موجود."
        item.is_visible = not item.is_visible
        result = f"تم {'إظهار' if item.is_visible else 'إخفاء'} المشروع #{item.id}."
    elif kind == "link_toggle":
        item = db.get(SiteLink, item_id)
        if not item:
            return "الرابط غير موجود."
        item.is_active = not item.is_active
        result = f"تم {'تفعيل' if item.is_active else 'إخفاء'} الرابط #{item.id}."
    elif kind == "maintenance_toggle":
        item = db.get(SiteSetting, "maintenance_mode")
        if not item:
            item = SiteSetting(key="maintenance_mode", value="false")
            db.add(item)
        item.value = "false" if item.value.lower() == "true" else "true"
        result = f"وضع الصيانة الآن: {'مفعّل' if item.value == 'true' else 'متوقف'}."
    elif kind == "telegram_admin_toggle":
        if item_id in allowed_chat_ids():
            return "لا يمكن تعطيل حساب الإنقاذ الموجود في Render."
        item = db.get(TelegramAdmin, item_id)
        if not item:
            return "المشرف غير موجود."
        item.is_active = not item.is_active
        result = f"تم {'تفعيل' if item.is_active else 'تعطيل'} المشرف #{item.chat_id}."
    else:
        return "العملية غير مسموحة."
    db.commit()
    audit(db, actor=actor, action=f"telegram.{kind}", target=str(item_id))
    return result


def handle_update(update: dict[str, Any], db: Session) -> None:
    message = update.get("message") or {}
    callback = update.get("callback_query")
    chat_id = (message.get("chat") or {}).get("id") if message else ((callback or {}).get("message") or {}).get("chat", {}).get("id")
    early_text = str(message.get("text", "")).strip() if message else ""
    if early_text == "/id" and chat_id is not None:
        send_message(chat_id, f"معرّف المحادثة: <code>{_esc(chat_id)}</code>")
        return
    if not is_allowed_chat(chat_id, db):
        if callback:
            answer_callback(callback.get("id", ""))
        return
    actor = str((message.get("from") or (callback or {}).get("from") or {}).get("id", chat_id))
    if callback:
        answer_callback(callback.get("id", ""))
        action = str(callback.get("data", ""))
        target_message = (callback.get("message") or {})
        message_id = target_message.get("message_id")
        if action == "cancel":
            _pending_confirmations.pop(int(chat_id), None)
            edit_message(chat_id, message_id, menu_text(), main_keyboard())
        elif action.startswith("ask:"):
            if action[4:].startswith("telegram_admin_toggle:") and not can_manage_admins(chat_id, db):
                edit_message(chat_id, message_id, "إدارة المشرفين متاحة لـ Super Admin فقط.", [[_button("↩ القائمة الرئيسية", "home")]])
                return
            if not can_write(chat_id, db):
                edit_message(chat_id, message_id, "صلاحيتك للقراءة فقط.", [[_button("↩ القائمة الرئيسية", "home")]])
                return
            _queue_confirmation(int(chat_id), action)
            edit_message(chat_id, message_id, "<b>تأكيد العملية</b>\nهذه العملية ستغيّر بيانات الموقع. هل تريد المتابعة؟", _confirm_keyboard(action))
        elif action.startswith("confirm:"):
            if not can_write(chat_id, db):
                edit_message(chat_id, message_id, "صلاحيتك للقراءة فقط.", [[_button("↩ القائمة الرئيسية", "home")]])
                return
            if action[8:].startswith(("admin_add:", "admin_remove:")) and not can_manage_admins(chat_id, db):
                edit_message(chat_id, message_id, "هذه العملية متاحة لـ Super Admin فقط.", [[_button("↩ القائمة الرئيسية", "home")]])
                return
            if action[8:].startswith("telegram_admin_toggle:") and not can_manage_admins(chat_id, db):
                edit_message(chat_id, message_id, "إدارة المشرفين متاحة لـ Super Admin فقط.", [[_button("↩ القائمة الرئيسية", "home")]])
                return
            pending = _pending_confirmations.pop(int(chat_id), None)
            if not pending or pending[1] < time.monotonic() or pending[0] != action[8:]:
                edit_message(chat_id, message_id, "انتهت صلاحية التأكيد. أعد المحاولة من القائمة.", [[_button("↩ القائمة الرئيسية", "home")]])
            else:
                result = _execute_confirmed(pending[0], db, actor)
                edit_message(chat_id, message_id, _esc(result), [[_button("↩ القائمة الرئيسية", "home")]])
        elif action == "home":
            edit_message(chat_id, message_id, menu_text(), main_keyboard())
        elif action == "stats":
            edit_message(chat_id, message_id, render_stats(db), [[_button("↩ القائمة الرئيسية", "home")]])
        elif action.startswith("users:"):
            page = int(action.split(":", 1)[1]); text, keys = render_users(db, page); edit_message(chat_id, message_id, text, keys)
        elif action.startswith("messages:"):
            page = int(action.split(":", 1)[1]); text, keys = render_messages(db, page); edit_message(chat_id, message_id, text, keys)
        elif action.startswith("orders:"):
            page = int(action.split(":", 1)[1]); text, keys = render_orders(db, page); edit_message(chat_id, message_id, text, keys)
        elif action == "projects":
            text, keys = render_projects(db); edit_message(chat_id, message_id, text, keys)
        elif action == "links":
            text, keys = render_links(db); edit_message(chat_id, message_id, text, keys)
        elif action == "settings":
            text, keys = render_settings(db); edit_message(chat_id, message_id, text, keys)
        elif action == "reports":
            text, keys = render_reports(db); edit_message(chat_id, message_id, text, keys)
        elif action == "admins":
            text, keys = render_admins(db); edit_message(chat_id, message_id, text, keys)
        elif action == "visits":
            text, keys = render_visits(db); edit_message(chat_id, message_id, text, keys)
        elif action.startswith("audit:"):
            page = int(action.split(":", 1)[1]); text, keys = render_audit(db, page); edit_message(chat_id, message_id, text, keys)
        audit(db, actor=actor, action="telegram.callback", target=action)
        return
    text = early_text
    if text in {"/start", "/menu", "القائمة"}:
        send_message(chat_id, menu_text(), main_keyboard())
        audit(db, actor=actor, action="telegram.start")
    else:
        add_match = re.fullmatch(r"/addadmin\s+(-?\d+)\s+(super_admin|admin|moderator|analyst)", text, flags=re.IGNORECASE)
        remove_match = re.fullmatch(r"/removeadmin\s+(-?\d+)", text, flags=re.IGNORECASE)
        if add_match or remove_match:
            if not can_manage_admins(chat_id, db):
                send_message(chat_id, "هذه العملية متاحة لـ Super Admin فقط.")
                return
            action = f"admin_add:{add_match.group(1)}:{add_match.group(2).lower()}" if add_match else f"admin_remove:{remove_match.group(1)}"
            _queue_confirmation(int(chat_id), action)
            send_message(chat_id, "<b>تأكيد إدارة المشرفين</b>\nسيتم تغيير صلاحيات الوصول إلى البوت.", _confirm_keyboard(action))
            return
        intent = _safe_text_intent(text)
        if intent == "stats":
            send_message(chat_id, render_stats(db), [[_button("↩ القائمة الرئيسية", "home")]])
        elif intent == "users:0":
            body, keys = render_users(db, 0); send_message(chat_id, body, keys)
        elif intent == "messages:0":
            body, keys = render_messages(db, 0); send_message(chat_id, body, keys)
        elif intent == "orders:0":
            body, keys = render_orders(db, 0); send_message(chat_id, body, keys)
        elif text.casefold() in {"/reports", "reports", "التقارير", "تقرير"}:
            body, keys = render_reports(db); send_message(chat_id, body, keys)
        else:
            send_message(chat_id, "استخدم /start لفتح لوحة التحكم.", main_keyboard())


def process_update(update: dict[str, Any], db: Session) -> None:
    try:
        handle_update(update, db)
    except Exception:
        logger.exception("Telegram update failed")
        chat_id = ((update.get("message") or {}).get("chat") or {}).get("id")
        if is_allowed_chat(chat_id):
            try:
                send_message(chat_id, "حدث خطأ داخلي. لم يتم تنفيذ أي عملية.")
            except Exception:
                logger.exception("Could not send Telegram error message")


def notify_admins(text: str) -> None:
    for chat_id in allowed_chat_ids():
        try:
            send_message(chat_id, text)
        except Exception:
            logger.exception("Telegram notification failed")
