"""Follow-up reminder engine.

Runs daily (Vercel Cron or APScheduler locally): for every pending
follow_up_task whose due date has arrived, send a WhatsApp reminder to the
customer and log the action so it is not repeated the same day.
"""
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from config import config


class FollowUpEngine:
    @staticmethod
    def _already_reminded_today(db: Session, task_id: str) -> bool:
        from database.models import AutomationLog

        today = datetime.now(timezone.utc).date()
        logs = (
            db.query(AutomationLog)
            .filter(
                AutomationLog.action == "followup_reminder",
                AutomationLog.entity_id == task_id,
            )
            .all()
        )
        for log in logs:
            created = log.created_at
            if created and created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            if created and created.date() == today:
                return True
        return False

    @staticmethod
    async def process_due_followups(db: Session, limit: int = 50) -> dict:
        from database.models import FollowUpTask, Customer, AutomationLog
        from whatsapp.connector import whatsapp_connector

        now = datetime.now(timezone.utc)
        tasks = (
            db.query(FollowUpTask)
            .filter(FollowUpTask.status == "pending", FollowUpTask.due_at != None)  # noqa: E711
            .order_by(FollowUpTask.due_at.asc())
            .limit(limit)
            .all()
        )

        sent = skipped = 0
        for task in tasks:
            due = task.due_at
            if due and due.tzinfo is None:
                due = due.replace(tzinfo=timezone.utc)
            if not due or due > now:
                continue
            if FollowUpEngine._already_reminded_today(db, task.id):
                skipped += 1
                continue

            customer = db.query(Customer).filter(Customer.id == task.customer_id).first()
            if not customer or not customer.phone:
                skipped += 1
                continue

            message = (task.description or "").strip()
            if not message:
                name = (customer.name or "").strip()
                prefix = f"أهلاً {name} " if name else ""
                message = f"{prefix}كنتابلك بخصوص: {task.title}. محتاجين نتابع معاك موضوع مهم، لو سمحت رد علينا. 🙏"

            ok = await whatsapp_connector.send_message(phone=customer.phone, message=message)

            db.add(AutomationLog(
                action="followup_reminder",
                entity_type="follow_up_task",
                entity_id=task.id,
                details={"customer_id": customer.id, "phone": customer.phone, "sent": ok},
                created_at=datetime.now(timezone.utc),
            ))
            if ok:
                sent += 1
                # Keep the task pending for the agent to close manually,
                # but stamp it so dashboards can show it was auto-reminded.
                task.updated_at = datetime.now(timezone.utc)
            db.commit()

        return {"due": len(tasks), "sent": sent, "skipped": skipped}


followup_engine = FollowUpEngine()
