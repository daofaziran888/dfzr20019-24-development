"""日报更正发布接口。

围绕已发布统计快照（日报）提供更正申请、发布与查询能力，异常检测侧可通过
差额回执查询本次结案被哪次日报采信，以及未采信时的「仍可更正清单」。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.schemas import ActionResult
from app.services import service_for

router = APIRouter(prefix="/api/stats", tags=["日报更正"])


class CorrectionApply(BaseModel):
    anomaly_ids: list[int] = Field(min_length=1)
    code: str | None = Field(default=None, max_length=64)
    resume: bool = False
    operator: str | None = Field(default=None, max_length=64)
    remark: str | None = Field(default=None, max_length=500)


class CorrectionPublish(BaseModel):
    code: str = Field(min_length=1, max_length=64)


def _stats_service():
    service = service_for("stats")
    if service is None:  # pragma: no cover - 注册表始终包含 stats
        raise HTTPException(status_code=404, detail="统计模块未注册")
    return service


@router.post("/corrections", response_model=ActionResult)
def apply_correction(payload: CorrectionApply) -> ActionResult:
    """按差额申请日报更正：返回待发布更正号，并列出所采用的复核结果。"""
    service = _stats_service()
    entry, message = service.apply_correction(
        payload.anomaly_ids,
        code=payload.code,
        resume=payload.resume,
        operator=payload.operator,
        remark=payload.remark,
    )
    return ActionResult(ok=entry is not None, message=message, entry=entry)


@router.post("/corrections/publish", response_model=ActionResult)
def publish_correction(payload: CorrectionPublish) -> ActionResult:
    """发布更正：更新日报异常批数并生成差额回执；重复发布按重放处理。"""
    service = _stats_service()
    entry, message = service.publish_correction(payload.code)
    return ActionResult(ok=entry is not None, message=message, entry=entry)


@router.get("/corrections")
def list_corrections(
    stat_id: int | None = None, status: str | None = None
) -> list[dict[str, Any]]:
    """列出日报更正号及其采用的复核结果，可按原日报或发布状态过滤。"""
    return _stats_service().list_corrections(stat_id=stat_id, status=status)


@router.get("/corrections/{code}")
def get_correction(code: str) -> dict[str, Any]:
    """凭更正号查回原日报、差额与所采用的复核结果。"""
    correction = _stats_service().get_correction(code)
    if correction is None:
        raise HTTPException(status_code=404, detail=f"日报更正号 {code} 不存在")
    return correction


@router.get("/{stat_id}/correction-candidates")
def correction_candidates(stat_id: int) -> dict[str, Any]:
    """该日报当前仍可更正（已结未采信）的异常清单。"""
    result = _stats_service().correction_candidates(stat_id)
    if not result["ok"]:
        raise HTTPException(status_code=404, detail=result["message"])
    return result


@router.get("/anomalies/{anomaly_id}/adoption")
def anomaly_adoption(anomaly_id: int) -> dict[str, Any]:
    """异常检测差额回执：本次结案被哪次日报更正采信，未采信则仍可更正。"""
    service = service_for("anomaly_detect")
    view = service.adoption_view(anomaly_id) if service else None
    if view is None:
        raise HTTPException(
            status_code=404, detail=f"异常事件 {anomaly_id} 不存在或已归档"
        )
    return view


@router.get("/anomalies/correction-backlog")
def correction_backlog(period: str | None = None) -> dict[str, Any]:
    """接班人视图：已办结但未被任何日报采信、仍可更正的异常清单。"""
    service = service_for("anomaly_detect")
    items = service.correction_backlog(period=period) if service else []
    return {"count": len(items), "items": items}
