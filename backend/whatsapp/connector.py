import httpx
from config import config


class WhatsAppConnector:
    """Two modes:
    - HTTP connector mode: WHATSAPP_CONNECTOR_URL is set (local Docker / VPS)
    - Queue mode: WHATSAPP_CONNECTOR_URL empty (Vercel serverless) — messages are
      enqueued in Postgres; api/sync.js drains them through a WhatsApp session.
    """

    def __init__(self):
        self.base_url = (config.WHATSAPP_CONNECTOR_URL or "").rstrip("/")
        self.timeout = 30.0

    @property
    def queue_mode(self) -> bool:
        return not self.base_url

    def headers(self) -> dict:
        if config.WHATSAPP_CONNECTOR_API_KEY:
            return {"X-Connector-Key": config.WHATSAPP_CONNECTOR_API_KEY}
        return {}

    async def send_message(self, phone: str = None, message: str = None, chat_id: str = None) -> bool:
        if self.queue_mode:
            return self._enqueue(phone=phone, message=message, chat_id=chat_id)
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                payload = {"message": message}
                if chat_id:
                    payload["chatId"] = chat_id
                else:
                    payload["phone"] = phone
                response = await client.post(
                    f"{self.base_url}/api/send",
                    json=payload,
                    headers=self.headers(),
                )
                return response.status_code == 200
        except Exception as e:
            print(f"[WhatsApp Connector] Failed to send message to {phone}: {e}")
            return False

    def _enqueue(self, phone: str = None, message: str = None, chat_id: str = None) -> bool:
        if not message:
            return False
        try:
            from database.db import SessionLocal
            from whatsapp.queue import enqueue_outbound

            db = SessionLocal()
            try:
                enqueue_outbound(db, phone=phone or "", chat_id=chat_id, message=message)
            finally:
                db.close()
            return True
        except Exception as e:
            print(f"[WhatsApp Queue] Enqueue failed: {e}")
            return False

    async def get_status(self) -> dict:
        if self.queue_mode:
            return self._queue_status()
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                response = await client.get(f"{self.base_url}/api/status", headers=self.headers())
                if response.status_code == 200:
                    return response.json()
                return {"connected": False, "error": "Status check failed"}
        except Exception as e:
            return {"connected": False, "error": str(e)}

    def _queue_status(self) -> dict:
        try:
            from datetime import datetime, timezone
            from database.db import SessionLocal
            from whatsapp.queue import get_state

            db = SessionLocal()
            try:
                state = get_state(db)
                last_ready = state.last_ready_at
                fresh_ready = False
                if last_ready:
                    if last_ready.tzinfo is None:
                        last_ready = last_ready.replace(tzinfo=timezone.utc)
                    fresh_ready = (datetime.now(timezone.utc) - last_ready).total_seconds() < 180
                return {
                    "connected": bool(state.connected and fresh_ready),
                    "mode": "queue",
                    "qr_pending": bool(state.qr and not state.connected),
                    "last_sync_at": state.last_sync_at.isoformat() if state.last_sync_at else None,
                    "last_error": state.last_error,
                }
            finally:
                db.close()
        except Exception as e:
            return {"connected": False, "mode": "queue", "error": str(e)}

    async def get_qr(self) -> str | None:
        if self.queue_mode:
            try:
                from database.db import SessionLocal
                from whatsapp.queue import get_state

                db = SessionLocal()
                try:
                    return get_state(db).qr
                finally:
                    db.close()
            except Exception:
                return None
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                response = await client.get(f"{self.base_url}/api/qr", headers=self.headers())
                if response.status_code == 200:
                    data = response.json()
                    return data.get("qr")
                return None
        except Exception:
            return None

    async def logout(self) -> bool:
        if self.queue_mode:
            try:
                from database.db import SessionLocal
                from whatsapp.queue import get_state

                db = SessionLocal()
                try:
                    state = get_state(db)
                    state.qr = None
                    state.connected = False
                    state.session_blob = None
                    state.session_updated_at = None
                    db.commit()
                finally:
                    db.close()
                return True
            except Exception:
                return False
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.post(f"{self.base_url}/api/logout", headers=self.headers())
                return response.status_code == 200
        except Exception:
            return False


whatsapp_connector = WhatsAppConnector()
