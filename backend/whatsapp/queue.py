"""Serverless WhatsApp queue tables + helpers.

When WHATSAPP_CONNECTOR_URL is not configured (Vercel mode), outbound
messages are enqueued in Postgres. The Node serverless function
(api/sync.js) drains the queue through a real WhatsApp Web session and
writes connector state (connected/QR/last sync) back to these tables.
"""
import uuid
from datetime import datetime, timezone

from sqlalchemy import Column, String, Text, DateTime, Integer, LargeBinary, Boolean
from sqlalchemy.orm import Session

from database.db import Base


def utcnow():
    return datetime.now(timezone.utc)


class WaactOutboundQueue(Base):
    __tablename__ = "waact_outbound_queue"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    phone = Column(String, nullable=False, index=True)
    chat_id = Column(String, nullable=True)
    message = Column(Text, nullable=False)
    status = Column(String, default="pending", index=True)  # pending | sent | failed
    attempts = Column(Integer, default=0)
    error = Column(Text, nullable=True)
    created_at = Column(DateTime, default=utcnow, index=True)
    sent_at = Column(DateTime, nullable=True)


class WaactConnectorState(Base):
    __tablename__ = "waact_connector_state"

    id = Column(Integer, primary_key=True, default=1)  # single row
    connected = Column(Boolean, default=False)
    qr = Column(Text, nullable=True)          # data URL of the current QR (if scanning needed)
    last_ready_at = Column(DateTime, nullable=True)
    last_sync_at = Column(DateTime, nullable=True)
    last_error = Column(Text, nullable=True)
    session_blob = Column(LargeBinary, nullable=True)  # zipped .wwebjs_auth session
    session_updated_at = Column(DateTime, nullable=True)


class WaactLock(Base):
    __tablename__ = "waact_locks"

    name = Column(String, primary_key=True)   # e.g. "wa_sync"
    locked_by = Column(String, nullable=True)
    locked_at = Column(DateTime, default=utcnow)


def get_state(db: Session) -> WaactConnectorState:
    state = db.query(WaactConnectorState).filter(WaactConnectorState.id == 1).first()
    if not state:
        state = WaactConnectorState(id=1)
        db.add(state)
        db.commit()
        db.refresh(state)
    return state


def enqueue_outbound(db: Session, phone: str, message: str, chat_id: str = None) -> str:
    row = WaactOutboundQueue(phone=phone, chat_id=chat_id, message=message)
    db.add(row)
    db.commit()
    return row.id


def pending_outbound(db: Session, limit: int = 25) -> list[WaactOutboundQueue]:
    return (
        db.query(WaactOutboundQueue)
        .filter(WaactOutboundQueue.status == "pending")
        .order_by(WaactOutboundQueue.created_at.asc())
        .limit(limit)
        .all()
    )


def mark_outbound_sent(db: Session, row_id: str, ok: bool, error: str = None):
    row = db.query(WaactOutboundQueue).filter(WaactOutboundQueue.id == row_id).first()
    if not row:
        return
    if ok:
        row.status = "sent"
        row.sent_at = utcnow()
    else:
        row.attempts = (row.attempts or 0) + 1
        row.error = (error or "")[:500]
        row.status = "failed" if row.attempts >= 3 else "pending"
    db.commit()


def acquire_lock(db: Session, name: str, locked_by: str, ttl_seconds: int = 240) -> bool:
    """Distributed lock with TTL — prevents two sync cycles running at once."""
    now = utcnow()
    existing = db.query(WaactLock).filter(WaactLock.name == name).first()
    if existing:
        age = (now - (existing.locked_at or now)).total_seconds()
        if age < ttl_seconds:
            return False
        existing.locked_by = locked_by
        existing.locked_at = now
        db.commit()
        return True
    db.add(WaactLock(name=name, locked_by=locked_by, locked_at=now))
    db.commit()
    return True


def release_lock(db: Session, name: str, locked_by: str):
    lock = db.query(WaactLock).filter(WaactLock.name == name).first()
    if lock and lock.locked_by == locked_by:
        db.delete(lock)
        db.commit()
