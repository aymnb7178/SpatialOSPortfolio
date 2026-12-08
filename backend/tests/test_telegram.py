import os
import sys
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("APP_ENV", "development")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/spatialos-telegram-test.db")
os.environ.setdefault("ADMIN_EMAIL", "admin@example.com")

from backend.app.config import get_settings
from backend.app.database import Base, engine
from backend.app.main import app
from backend.app.database import get_db
from backend.app.models import SiteSetting, TelegramAdmin
from backend.app.routers.telegram import _update_attempts
from backend.app.telegram import _execute_confirmed, allowed_chat_ids, can_manage_admins, can_write, is_allowed_chat, render_reports, telegram_role, valid_webhook_secret

Path("/tmp/spatialos-telegram-test.db").unlink(missing_ok=True)
Base.metadata.create_all(engine)


def test_allowlist_and_secret_are_strict():
    settings = get_settings()
    previous = (settings.telegram_admin_chat_id, settings.telegram_webhook_secret, settings.telegram_enabled, settings.telegram_rbac_json)
    settings.telegram_admin_chat_id = "12345"
    settings.telegram_webhook_secret = "local-test-secret-123456"
    settings.telegram_enabled = True
    settings.telegram_rbac_json = '{"12345":"analyst"}'
    try:
        assert allowed_chat_ids() == {12345}
        assert is_allowed_chat(12345)
        assert not is_allowed_chat(99999)
        assert valid_webhook_secret("local-test-secret-123456")
        assert not valid_webhook_secret("wrong")
        assert not valid_webhook_secret(None)
        assert telegram_role(12345) == "analyst"
        assert not can_write(12345)
    finally:
        settings.telegram_admin_chat_id, settings.telegram_webhook_secret, settings.telegram_enabled, settings.telegram_rbac_json = previous


def test_webhook_rejects_disabled_or_wrong_secret_without_processing(monkeypatch):
    settings = get_settings()
    previous = (settings.telegram_webhook_secret, settings.telegram_enabled)
    settings.telegram_webhook_secret = "local-test-secret-123456"
    settings.telegram_enabled = True
    called = []
    monkeypatch.setattr("backend.app.routers.telegram.process_update", lambda update, db: called.append(update))
    try:
        with TestClient(app) as client:
            wrong = client.post("/api/telegram/webhook", headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"}, json={"update_id": 1})
            assert wrong.status_code == 404
            assert called == []
    finally:
        settings.telegram_webhook_secret, settings.telegram_enabled = previous
        _update_attempts.clear()


def test_webhook_processes_valid_update_without_exposing_secret(monkeypatch):
    settings = get_settings()
    previous = (settings.telegram_webhook_secret, settings.telegram_enabled)
    settings.telegram_webhook_secret = "local-test-secret-123456"
    settings.telegram_enabled = True
    called = []
    monkeypatch.setattr("backend.app.routers.telegram.process_update", lambda update, db: called.append(update))
    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/telegram/webhook",
                headers={"X-Telegram-Bot-Api-Secret-Token": "local-test-secret-123456"},
                json={"update_id": 7, "message": {"chat": {"id": 12345}}},
            )
            assert response.status_code == 204
            assert called == [{"update_id": 7, "message": {"chat": {"id": 12345}}}]
    finally:
        settings.telegram_webhook_secret, settings.telegram_enabled = previous
        _update_attempts.clear()


def test_webhook_rate_limits_repeated_invalid_secret_requests():
    settings = get_settings()
    previous = (settings.telegram_webhook_secret, settings.telegram_enabled)
    settings.telegram_webhook_secret = "local-test-secret-123456"
    settings.telegram_enabled = True
    try:
        with TestClient(app) as client:
            responses = [client.post("/api/telegram/webhook", headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"}, json={}) for _ in range(61)]
            assert responses[0].status_code == 404
            assert responses[-1].status_code == 429
    finally:
        settings.telegram_webhook_secret, settings.telegram_enabled = previous
        _update_attempts.clear()


def test_maintenance_mode_blocks_public_but_not_health_or_admin():
    db = next(get_db())
    item = db.get(SiteSetting, "maintenance_mode") or SiteSetting(key="maintenance_mode", value="false")
    item.value = "true"
    db.add(item)
    db.commit()
    try:
        with TestClient(app) as client:
            assert client.get("/api/projects").status_code == 503
            assert client.get("/health").status_code == 200
            assert client.get("/api/admin/summary").status_code in {401, 403}
    finally:
        item.value = "false"
        db.commit()
        db.close()


def test_reports_render_without_external_services():
    db = next(get_db())
    try:
        text, keyboard = render_reports(db)
        assert "التقارير والتحليلات" in text
        assert "حالة قاعدة البيانات" in text
        assert keyboard[-1][0]["callback_data"] == "home"
    finally:
        db.close()


def test_super_admin_can_add_admin_but_cannot_remove_render_rescue_account():
    settings = get_settings()
    previous = settings.telegram_admin_chat_id
    settings.telegram_admin_chat_id = "12345"
    db = next(get_db())
    try:
        result = _execute_confirmed("admin_add:777:analyst", db, "12345")
        assert "تمت إضافة" in result
        item = db.get(TelegramAdmin, 777)
        assert item and item.role == "analyst" and item.is_active
        blocked = _execute_confirmed("admin_remove:12345", db, "12345")
        assert "حساب الإنقاذ" in blocked
        blocked_toggle = _execute_confirmed("ask:telegram_admin_toggle:12345", db, "12345")
        assert "حساب الإنقاذ" in blocked_toggle
    finally:
        db.query(TelegramAdmin).filter(TelegramAdmin.chat_id == 777).delete()
        db.commit()
        db.close()
        settings.telegram_admin_chat_id = previous


def test_analyst_cannot_manage_admins_and_invalid_role_is_not_accepted():
    settings = get_settings()
    previous_rbac = settings.telegram_rbac_json
    settings.telegram_rbac_json = '{"888":"analyst"}'
    db = next(get_db())
    try:
        assert not can_manage_admins(888, db)
        assert not can_write(888, db)
        assert _execute_confirmed("admin_add:889:owner", db, "12345") == "الدور غير صالح."
    finally:
        db.close()
        settings.telegram_rbac_json = previous_rbac
