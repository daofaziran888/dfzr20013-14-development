"""门岗签领放行 HTTP 接口：薄适配层，业务规则全部在 app.gate.domain。

身份通过请求头 ``X-Actor-Id`` 传递（recv-01 接待员 / gate-01 道闸员 /
jia 司机甲 / yi 司机乙 / bing 未分配司机丙 / ding 另一车次司机丁），
POST body 里也允许带 ``actor_id`` 兜底。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Header, HTTPException

from app.gate.domain import GateDesk, GateError

router = APIRouter(prefix="/api/gate", tags=["门岗签领放行"])

# 进程内单例；状态文件路径由 GATE_DB 环境变量或默认 runtime/gate_desk.json 决定。
gate_desk = GateDesk()


def _actor_id(header_actor: str | None, body: dict[str, Any] | None = None) -> str | None:
    body = body or {}
    return header_actor or (str(body["actor_id"]) if body.get("actor_id") else None)


def _call(fn, *args, **kwargs) -> Any:
    try:
        return fn(*args, **kwargs)
    except GateError as exc:
        raise HTTPException(
            status_code=exc.status,
            detail={"code": exc.code, "message": exc.message, **exc.details},
        ) from exc


@router.get("/routes/public")
def public_routes() -> dict[str, Any]:
    """公开线路：任何人（含未分配司机/匿名）都可读，不含宾客联络内容。"""
    return {"items": gate_desk.public_routes()}


@router.get("/desk")
def desk_snapshot(x_actor_id: str | None = Header(default=None)) -> dict[str, Any]:
    """岗亭工作台总览；按当前身份对宾客联络内容做字段级裁剪。"""
    return _call(gate_desk.desk_snapshot, x_actor_id)


@router.post("/admin/reset")
def admin_reset() -> dict[str, Any]:
    """把场景重置回标准冲突初始状态（供复验脚本/演示重复使用）。"""
    return _call(gate_desk.reset)


@router.get("/events")
def list_events(limit: int = 100) -> dict[str, Any]:
    return {"items": gate_desk.list_events(limit=limit)}


@router.get("/trips/{trip_no}")
def trip_detail(trip_no: str, x_actor_id: str | None = Header(default=None)) -> dict[str, Any]:
    return _call(gate_desk.trip_detail, trip_no, x_actor_id)


@router.get("/vouchers/{voucher_no}")
def voucher_detail(voucher_no: str, x_actor_id: str | None = Header(default=None)) -> dict[str, Any]:
    """凭单详情（含宾客联络）；仅接待员/门岗与该车次该站实际签领人可读。"""
    return _call(gate_desk.voucher_detail, voucher_no, x_actor_id)


@router.get("/vehicles/{vehicle_id}/pending")
def vehicle_pending(
    vehicle_id: str,
    trip_no: str | None = None,
    segment_id: str | None = None,
    x_actor_id: str | None = Header(default=None),
) -> dict[str, Any]:
    return _call(gate_desk.list_pending, vehicle_id, x_actor_id, trip_no, segment_id)


@router.get("/barrier")
def barrier_check(
    vehicle_id: str,
    guest_id: str,
    trip_no: str | None = None,
    segment_id: str | None = None,
) -> dict[str, Any]:
    """单车 + 单宾客的道闸裁决：有没有有效签领/放行凭据。"""
    return _call(
        gate_desk.barrier_for_guest, vehicle_id, guest_id, trip_no, segment_id
    )


@router.get("/barrier/booth")
def barrier_booth(
    segment_id: str | None = None,
    booth_id: str | None = None,
    guest_id: str | None = None,
) -> dict[str, Any]:
    """同一岗亭所有在候车辆对指定（或全部）宾客的出闸裁决汇总。"""
    return _call(gate_desk.booth_verdict, segment_id, booth_id, guest_id)


@router.post("/drivers/{driver_id}/recall")
def recall_driver(driver_id: str, body: dict[str, Any] | None = None,
                  x_actor_id: str | None = Header(default=None)) -> dict[str, Any]:
    payload = body or {}
    return _call(
        gate_desk.recall_driver, _actor_id(x_actor_id, payload), driver_id,
        str(payload.get("reason") or ""),
    )


@router.post("/handovers")
def create_handover(body: dict[str, Any], x_actor_id: str | None = Header(default=None)) -> dict[str, Any]:
    return _call(gate_desk.handover, _actor_id(x_actor_id, body), body)


@router.post("/face-checks")
def create_face_check(body: dict[str, Any], x_actor_id: str | None = Header(default=None)) -> dict[str, Any]:
    return _call(gate_desk.record_face_check, _actor_id(x_actor_id, body), body)


@router.post("/claims")
def create_claim(body: dict[str, Any], x_actor_id: str | None = Header(default=None)) -> dict[str, Any]:
    return _call(gate_desk.create_claim, _actor_id(x_actor_id, body), body)


@router.post("/releases")
def issue_release(body: dict[str, Any], x_actor_id: str | None = Header(default=None)) -> dict[str, Any]:
    return _call(gate_desk.issue_release, _actor_id(x_actor_id, body), body)


@router.post("/releases/{release_no}/revoke")
def revoke_release(release_no: str, body: dict[str, Any] | None = None,
                    x_actor_id: str | None = Header(default=None)) -> dict[str, Any]:
    payload = body or {}
    return _call(
        gate_desk.revoke_release, _actor_id(x_actor_id, payload), release_no,
        str(payload.get("reason") or ""),
    )


@router.post("/pending-members")
def add_pending_member(body: dict[str, Any], x_actor_id: str | None = Header(default=None)) -> dict[str, Any]:
    return _call(gate_desk.add_pending_member, _actor_id(x_actor_id, body), body)


@router.post("/boardings")
def record_boarding(body: dict[str, Any], x_actor_id: str | None = Header(default=None)) -> dict[str, Any]:
    return _call(gate_desk.record_boarding, _actor_id(x_actor_id, body), body)


@router.post("/receipts/backfill")
def backfill_receipt(body: dict[str, Any], x_actor_id: str | None = Header(default=None)) -> dict[str, Any]:
    """司机离线后补传的旧回执：接收成功，但登车是否入账由唯一性/座位/凭据规则裁决。"""
    return _call(gate_desk.submit_backfill, _actor_id(x_actor_id, body), body)


@router.post("/exits")
def record_exit(body: dict[str, Any], x_actor_id: str | None = Header(default=None)) -> dict[str, Any]:
    return _call(gate_desk.record_exit, _actor_id(x_actor_id, body), body)
