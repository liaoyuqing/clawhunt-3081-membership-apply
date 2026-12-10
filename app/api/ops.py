"""Operational endpoints: orphan-attachment cleanup job and the event-outbox reader.

对接点 4（附件清理调度）：平台定时任务每小时 POST /admin/membership/attachments/cleanup
对接点 5（事件投递）：投递器轮询 GET /admin/membership/events 并把事件推进招商线索池；服务只保证
                        恰一次落库（与申请同事务 + dedupe_key 唯一约束）。
Admin endpoints need ADMIN_TOKEN in the environment (unset => 503, never open).
"""
from __future__ import annotations

from fastapi import APIRouter, Depends

from ..db import session_scope
from ..services.events import EVENT_SUBMITTED, outbox_batch
from .deps import Services, get_services, require_admin

router = APIRouter(prefix="/admin/membership", tags=["admin"], dependencies=[Depends(require_admin)])


@router.post("/attachments/cleanup")
def cleanup_attachments(svc: Services = Depends(get_services)):
    with session_scope() as db:
        stats = svc.attachments.run_orphan_cleanup(db)
    return {"status": "ok", **stats}


@router.get("/events")
def list_events(limit: int = 50, svc: Services = Depends(get_services)):
    with session_scope() as db:
        rows = outbox_batch(db, EVENT_SUBMITTED, limit=max(1, min(limit, 200)))
        return {"items": [{"id": str(r.id), "event_name": r.event_name, "aggregate_id": str(r.aggregate_id),
                           "dedupe_key": r.dedupe_key, "status": r.status,
                           "created_at": r.created_at.isoformat()} for r in rows]}
