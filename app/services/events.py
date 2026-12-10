"""membership_application.submitted -> transactional outbox -> event queue.

The acceptance criterion is "after a successful submit the event queue contains *exactly one*
membership_application.submitted". Two guarantees deliver that:

1. atomicity: the event row is written in the same transaction as the application row, so a submit can
   never exist without its event and a rolled-back submit never leaves an event behind;
2. idempotency: domain_events.dedupe_key = "membership_application.submitted:<application_id>" carries
   a UNIQUE constraint, so a retry of the same submit (same dedupe_key -> duplicate path) or a
   redelivered handler cannot insert a second event.
"""
from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import DomainEvent, MembershipApplication

EVENT_SUBMITTED = "membership_application.submitted"


def emit_application_submitted(db: Session, app: MembershipApplication) -> DomainEvent:
    existing = db.execute(
        select(DomainEvent).where(DomainEvent.dedupe_key == f"{EVENT_SUBMITTED}:{app.id}")
    ).scalar_one_or_none()
    if existing is not None:  # idempotent re-emit (e.g. retried request that became a duplicate)
        return existing
    ev = DomainEvent(
        event_name=EVENT_SUBMITTED,
        aggregate_type="membership_application",
        aggregate_id=app.id,
        dedupe_key=f"{EVENT_SUBMITTED}:{app.id}",
        payload={
            "application_id": str(app.id),
            "application_no": app.application_no,
            "dedupe_key": app.dedupe_key,
            "org_id": str(app.org_id),
            "site_id": str(app.site_id),
            "company_name": app.company_name,
            "industry_direction": app.industry_direction,
            "intention_types": app.intention_types,
            "submitted_at": app.created_at.isoformat() if app.created_at else None,
            # the event carries no contact phone / name: the consumer resolves them by application_id
        },
        org_id=app.org_id,
        site_id=app.site_id,
        created_by="system:membership",
    )
    db.add(ev)
    db.flush()
    return ev


def outbox_batch(db: Session, event_name: str = EVENT_SUBMITTED, limit: int = 100, site_id: uuid.UUID | None = None) -> list[DomainEvent]:
    """对接点 5：投递器（另一个工单/消息队列服务）轮询未投递事件并推送；本服务只保证恰一次落库。"""
    stmt = select(DomainEvent).where(DomainEvent.event_name == event_name, DomainEvent.status == "pending")
    if site_id is not None:
        stmt = stmt.where(DomainEvent.site_id == site_id)
    return list(db.execute(stmt.order_by(DomainEvent.created_at).limit(limit)).scalars())


def count_submitted(db: Session, *, application_id: uuid.UUID) -> int:
    return int(db.execute(
        select(DomainEvent).where(DomainEvent.event_name == EVENT_SUBMITTED,
                                  DomainEvent.aggregate_id == application_id,
                                  DomainEvent.deleted_at.is_(None))
    ).scalars().all().__len__())
