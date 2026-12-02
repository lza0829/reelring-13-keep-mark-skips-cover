from __future__ import annotations
from fastapi import APIRouter
from pydantic import BaseModel
from app.db import db
from app.services.ring import set_archived

router = APIRouter(tags=["留档"])


class ArchiveIn(BaseModel):
    archived: bool = True


@router.post("/片段/{segment_id}/留档")
def archive(segment_id: int, body: ArchiveIn | None = None):
    with db() as conn:
        seg = set_archived(conn, segment_id, True if body is None else body.archived)
        return {**seg, "archived": bool(seg["archived"])}
