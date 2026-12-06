from __future__ import annotations

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from backend.anneal import service as anneal_svc
from backend.identity.routes import _require_session

router = APIRouter(prefix="/anneal", tags=["anneal"])


class SegmentBody(BaseModel):
    segment_no: int = Field(ge=1, le=20)
    hold_minutes: int = Field(ge=1, le=600)
    setpoint_celsius: float
    cool_rate_c_per_min: float = Field(gt=0, le=5)
    # 仅作为该段的反馈快照参数；段控状态/段号不接受客户端直接改写
    fan_feedback_ok: int | None = Field(default=None, ge=0, le=1)


class FanFeedbackBody(BaseModel):
    fan_feedback_ok: int = Field(ge=0, le=1)


@router.get("/curves")
def curves(limit: int = 100, authorization: str | None = Header(default=None)) -> dict:
    _require_session(authorization)
    return {"items": anneal_svc.list_all_curves(limit)}


@router.get("/runs/{run_id}/curves")
def run_curves(run_id: int, authorization: str | None = Header(default=None)) -> dict:
    _require_session(authorization)
    return {"items": anneal_svc.list_curves_for_run(run_id)}


@router.get("/runs/{run_id}/state")
def run_state(run_id: int, authorization: str | None = Header(default=None)) -> dict:
    _require_session(authorization)
    state = anneal_svc.get_run_segment_state(run_id)
    if not state:
        raise HTTPException(status_code=404, detail="机次不存在")
    return state


@router.get("/runs/{run_id}/chronicle")
def run_chronicle(run_id: int, authorization: str | None = Header(default=None)) -> dict:
    _require_session(authorization)
    return {"items": anneal_svc.list_chronicle(run_id)}


@router.put("/runs/{run_id}/segments")
def put_segment(run_id: int, body: SegmentBody, authorization: str | None = Header(default=None)) -> dict:
    _require_session(authorization)
    return anneal_svc.upsert_segment(run_id, body.segment_no, body.model_dump())


@router.post("/runs/{run_id}/fan-feedback")
def post_fan_feedback(
    run_id: int, body: FanFeedbackBody, authorization: str | None = Header(default=None)
) -> dict:
    session = _require_session(authorization)
    result = anneal_svc.report_fan_feedback(
        run_id, body.fan_feedback_ok, actor=session.get("username", "operator")
    )
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("reason", "风机反馈写入失败"))
    return result


@router.post("/runs/{run_id}/segments/{segment_no}/activate")
def activate(run_id: int, segment_no: int, authorization: str | None = Header(default=None)) -> dict:
    session = _require_session(authorization)
    result = anneal_svc.activate_next_segment(
        run_id, segment_no, actor=session.get("username", "operator")
    )
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("reason") or result.get("cuts"))
    return result


@router.post("/segments/{segment_id}/kiln-log")
def kiln_log(segment_id: int, authorization: str | None = Header(default=None)) -> dict:
    _require_session(authorization)
    result = anneal_svc.commit_segment_to_kiln_log(segment_id)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("reason") or result.get("cuts"))
    return result


@router.get("/stats")
def stats(authorization: str | None = Header(default=None)) -> dict:
    _require_session(authorization)
    return anneal_svc.curve_dashboard()
