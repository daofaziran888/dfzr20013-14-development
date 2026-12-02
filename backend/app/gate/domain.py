"""门岗代班签领领域引擎：状态、权限与全部业务规则都集中在这里。

路由层（app/routers/gate.py）只做 HTTP 适配，不写业务判断；
验证脚本既可以走 HTTP，也可以直接实例化 ``GateDesk`` 跑同一套场景。

持久化：一个 JSON 状态文件 + 进程内可重入锁 + 原子替换，足够本地演示与
场景复验；默认路径 ``backend/runtime/gate_desk.json``，可用环境变量
``GATE_DB`` 或构造参数 ``path`` 覆盖。
"""
from __future__ import annotations

import json
import os
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

STATE_VERSION = 1
BACKEND_DIR = Path(__file__).resolve().parents[2]
DEFAULT_DB = BACKEND_DIR / "runtime" / "gate_desk.json"

# 婚礼现场按东八区记时，保证种子时间戳（+08:00）与运行时审计时间一致。
LOCAL_TZ = timezone(timedelta(hours=8))

# 角色
ROLE_RECEPTIONIST = "receptionist"  # 宾客名册接待员（凭单办理放行）
ROLE_GATE = "gate"                   # 门岗/道闸操作员
ROLE_DRIVER = "driver"
ROLE_ANONYMOUS = "anonymous"
STAFF_ROLES = {ROLE_RECEPTIONIST, ROLE_GATE}

# 安排状态
ARR_ACTIVE = "active"        # 当前有效安排
ARR_STANDBY = "standby"      # 代班司机已到岗等候，尚未完成当面交接
ARR_SUPERSEDED = "superseded"
ARR_COMPLETED = "completed"  # 该段接送已完成，实际人车永久留痕

SEG_PENDING = "待接乘"
SEG_COMPLETED = "已完成"


class GateError(Exception):
    """业务规则拒绝；status 对应 HTTP 状态码，code 供脚本与前端分支处理。"""

    def __init__(
        self,
        code: str,
        message: str,
        status: int = 400,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = details or {}


def now_iso() -> str:
    return datetime.now(LOCAL_TZ).isoformat(timespec="seconds")


def mask_phone(phone: str | None) -> str | None:
    if not phone:
        return None
    if len(phone) < 7:
        return phone
    return f"{phone[:3]}****{phone[-4:]}"


def seed_state() -> dict[str, Any]:
    """构造任务要求的标准冲突场景：两辆车同候一个岗亭，甲离线、乙到岗。"""
    return {
        "version": STATE_VERSION,
        "actors": {
            "recv-01": {
                "id": "recv-01", "name": "周接待", "role": ROLE_RECEPTIONIST,
                "title": "宾客名册接待员",
            },
            "gate-01": {
                "id": "gate-01", "name": "老门岗", "role": ROLE_GATE,
                "title": "东门岗亭道闸员",
            },
            "jia": {
                "id": "jia", "name": "司机甲", "role": ROLE_DRIVER,
                "driver_no": "D-JIA", "app_online": False, "on_site": False,
                "note": "原派司机，司机端 App 离线；其婚车仍停在东门岗亭",
            },
            "yi": {
                "id": "yi", "name": "司机乙", "role": ROLE_DRIVER,
                "driver_no": "D-YI", "app_online": True, "on_site": True,
                "note": "代班司机，已到岗等候",
            },
            "bing": {
                "id": "bing", "name": "司机丙", "role": ROLE_DRIVER,
                "driver_no": "D-BING", "app_online": True, "on_site": False,
                "assigned": False, "note": "未分配司机",
            },
            "ding": {
                "id": "ding", "name": "司机丁", "role": ROLE_DRIVER,
                "driver_no": "D-DING", "app_online": True, "on_site": True,
                "note": "另一车次 HC-02 的授权司机",
            },
            "anon": {
                "id": "anon", "name": "匿名访问", "role": ROLE_ANONYMOUS,
                "note": "未携带身份",
            },
        },
        "booths": {
            "B-01": {"id": "B-01", "name": "馨园酒店东门岗亭", "barrier_no": "BAR-EAST-01"},
            "B-02": {"id": "B-02", "name": "馨园酒店西门岗亭", "barrier_no": "BAR-WEST-02"},
        },
        "vehicles": {
            "V-A": {
                "id": "V-A", "plate": "沪A·JA001", "model": "奔驰 S450 婚车",
                "seat_capacity": 4, "booth_id": "B-01", "at_booth": True,
                "note": "司机甲原派车，一直停在东门岗亭",
            },
            "V-B": {
                "id": "V-B", "plate": "沪B·YB002", "model": "宝马 740 婚车",
                "seat_capacity": 4, "booth_id": "B-01", "at_booth": True,
                "note": "司机乙代班车，与甲车同在东门岗亭等候",
            },
            "V-C": {
                "id": "V-C", "plate": "沪C·DC003", "model": "别克 GL8 商务车",
                "seat_capacity": 7, "booth_id": "B-02", "at_booth": False,
                "note": "HC-02 车次车辆，不在本场岗亭",
            },
        },
        "trips": [
            {
                "trip_no": "HC-01",
                "title": "婚车车次 HC-01 · 馨园婚礼接亲",
                "route_name": "馨园接亲线（女方家 → 馨园酒店 → 婚礼堂）",
                "status": "执行中",
                "public_stops": [
                    {"seq": 1, "segment_id": "SEG-01", "name": "女方家·新娘房站", "planned_time": "08:00"},
                    {"seq": 2, "segment_id": "SEG-02", "name": "馨园酒店东门岗亭站", "planned_time": "09:30"},
                ],
            },
            {
                "trip_no": "HC-02",
                "title": "婚车车次 HC-02 · 贵宾备用线",
                "route_name": "西门岗亭 → 婚庆中心",
                "status": "调度中",
                "public_stops": [
                    {"seq": 1, "segment_id": "SEG-03", "name": "馨园酒店西门岗亭站", "planned_time": "10:00"},
                ],
            },
        ],
        "segments": [
            {"segment_id": "SEG-01", "trip_no": "HC-01", "name": "女方家·新娘房站",
             "status": SEG_COMPLETED, "booth_id": None, "planned_time": "08:00"},
            {"segment_id": "SEG-02", "trip_no": "HC-01", "name": "馨园酒店东门岗亭站",
             "status": SEG_PENDING, "booth_id": "B-01", "planned_time": "09:30"},
            {"segment_id": "SEG-03", "trip_no": "HC-02", "name": "馨园酒店西门岗亭站",
             "status": SEG_PENDING, "booth_id": "B-02", "planned_time": "10:00"},
        ],
        "arrangements": [
            {
                "id": "ARR-01", "trip_no": "HC-01", "segment_id": "SEG-01",
                "vehicle_id": "V-A", "driver_id": "jia", "version": 1,
                "status": ARR_COMPLETED, "source": "原派",
                "created_at": "2026-12-02T07:20:00+08:00",
                "note": "首站已完成接亲，实际车辆/司机永久保留",
            },
            {
                "id": "ARR-02", "trip_no": "HC-01", "segment_id": "SEG-02",
                "vehicle_id": "V-A", "driver_id": "jia", "version": 1,
                "status": ARR_ACTIVE, "source": "原派",
                "created_at": "2026-12-02T07:20:00+08:00",
                "note": "酒店岗亭站原派安排；甲 App 离线，无法电子签领",
            },
            {
                "id": "ARR-03", "trip_no": "HC-01", "segment_id": "SEG-02",
                "vehicle_id": "V-B", "driver_id": "yi", "version": 2,
                "status": ARR_STANDBY, "source": "代班到岗",
                "created_at": "2026-12-02T09:05:00+08:00",
                "note": "乙已到岗等候；与 ARR-02 形成两份冲突的司机安排，待当面交接裁定",
            },
            {
                "id": "ARR-04", "trip_no": "HC-02", "segment_id": "SEG-03",
                "vehicle_id": "V-C", "driver_id": "ding", "version": 1,
                "status": ARR_ACTIVE, "source": "原派",
                "created_at": "2026-12-02T08:40:00+08:00",
                "note": "丁与 V-C 属于另一车次，对 HC-01 无接乘权限",
            },
        ],
        "guests": {
            "G-001": {
                "guest_id": "G-001", "name": "沈知夏", "relation": "新娘方主宾",
                "contact": "13800006021", "roster_status": "待接乘",
                "note": "本场核心宾客，在东门岗亭上车",
            },
            "G-002": {
                "guest_id": "G-002", "name": "苏小满", "relation": "伴娘",
                "contact": "13800006022", "roster_status": "已交乘",
                "note": "首站已由司机甲、沪A·JA001 接走",
            },
            "G-003": {
                "guest_id": "G-003", "name": "顾屿", "relation": "伴郎",
                "contact": "13800006023", "roster_status": "待接乘",
                "note": "与沈知夏同段同车组",
            },
            "G-004": {
                "guest_id": "G-004", "name": "白芃", "relation": "男方宾客",
                "contact": "13800006024", "roster_status": "待接乘",
                "note": "西门方向宾客，属于 HC-02 备用线",
            },
        },
        "vouchers": [
            {
                "voucher_no": "VCH-20261202-001", "trip_no": "HC-01",
                "segment_id": "SEG-02", "guest_id": "G-001",
                "status": "待签领", "issued_at": "2026-12-02T08:30:00+08:00",
                "issued_by": "recv-01", "source": "宾客名册生成接乘任务凭单",
            },
            {
                "voucher_no": "VCH-20261202-002", "trip_no": "HC-01",
                "segment_id": "SEG-01", "guest_id": "G-002",
                "status": "已出闸", "issued_at": "2026-12-02T07:40:00+08:00",
                "issued_by": "recv-01", "source": "宾客名册生成接乘任务凭单",
            },
            {
                "voucher_no": "VCH-20261202-003", "trip_no": "HC-01",
                "segment_id": "SEG-02", "guest_id": "G-003",
                "status": "待签领", "issued_at": "2026-12-02T08:30:00+08:00",
                "issued_by": "recv-01", "source": "宾客名册生成接乘任务凭单",
            },
            {
                "voucher_no": "VCH-20261202-004", "trip_no": "HC-02",
                "segment_id": "SEG-03", "guest_id": "G-004",
                "status": "待签领", "issued_at": "2026-12-02T08:50:00+08:00",
                "issued_by": "recv-01", "source": "宾客名册生成接乘任务凭单",
            },
        ],
        "face_checks": [
            {
                "id": "FC-001", "voucher_no": "VCH-20261202-002",
                "trip_no": "HC-01", "segment_id": "SEG-01", "guest_id": "G-002",
                "aboard": True, "observer": "recv-01",
                "at": "2026-12-02T08:04:00+08:00",
                "note": "首站当面核对，苏小满已登上沪A·JA001",
            },
        ],
        "recalls": [],
        "handovers": [],
        "claims": [
            {
                "id": "CLM-001", "voucher_no": "VCH-20261202-002",
                "trip_no": "HC-01", "segment_id": "SEG-01", "guest_id": "G-002",
                "vehicle_id": "V-A", "driver_id": "jia", "kind": "normal",
                "status": "effective", "claimed_by": "recv-01",
                "face_check_id": "FC-001", "at": "2026-12-02T08:05:00+08:00",
                "note": "首站门岗凭单认领：实际交到司机甲、沪A·JA001",
            },
        ],
        "releases": [
            {
                "release_no": "PASS-20261202-001", "voucher_no": "VCH-20261202-002",
                "trip_no": "HC-01", "segment_id": "SEG-01", "guest_id": "G-002",
                "vehicle_id": "V-A", "driver_id": "jia", "status": "valid",
                "issued_by": "recv-01", "issued_at": "2026-12-02T08:06:00+08:00",
                "face_check_id": "FC-001", "note": "首站前台已签出放行（历史凭据，换班不得改写）",
            },
        ],
        "boardings": [
            {
                "id": "BRD-001", "segment_key": "HC-01|SEG-01|G-002",
                "guest_id": "G-002", "trip_no": "HC-01", "segment_id": "SEG-01",
                "vehicle_id": "V-A", "driver_id": "jia", "seat_no": "2A",
                "source": "onsite", "receipt_no": None,
                "reported_at": "2026-12-02T08:07:00+08:00",
                "recorded_at": "2026-12-02T08:07:00+08:00",
                "idempotency_key": "onsite-G002-SEG01",
                "status": "confirmed", "reasons": [], "reason_codes": [],
                "actor_id": "jia",
            },
        ],
        "receipts": [],
        "pending_members": [
            {"id": "PM-001", "vehicle_id": "V-A", "trip_no": "HC-01",
             "segment_id": "SEG-02", "guest_id": "G-001", "status": "pending",
             "source": "接送名单原派", "at": "2026-12-02T08:30:00+08:00"},
            {"id": "PM-002", "vehicle_id": "V-A", "trip_no": "HC-01",
             "segment_id": "SEG-02", "guest_id": "G-003", "status": "pending",
             "source": "接送名单原派", "at": "2026-12-02T08:30:00+08:00"},
        ],
        "exit_records": [
            {"id": "EXIT-001", "vehicle_id": "V-A", "guest_id": "G-002",
             "voucher_no": "VCH-20261202-002", "release_no": "PASS-20261202-001",
             "operator": "gate-01", "at": "2026-12-02T08:12:00+08:00",
             "result": "raised"},
        ],
        "barrier_events": [
            {"id": "BE-001", "type": "barrier_raised", "vehicle_id": "V-A",
             "guest_id": "G-002", "release_no": "PASS-20261202-001",
             "actor": "gate-01", "at": "2026-12-02T08:12:00+08:00",
             "message": "首站凭有效放行抬杆，沪A·JA001 出闸"},
        ],
        "events": [
            {"id": "EVT-001", "type": "seed_history", "actor": "system",
             "at": "2026-12-02T08:12:00+08:00",
             "message": "SEG-01 已完成：G-002 由司机甲/沪A·JA001 接乘并凭 PASS-20261202-001 出闸"},
            {"id": "EVT-002", "type": "arrangement_conflict", "actor": "system",
             "at": "2026-12-02T09:05:00+08:00",
             "message": "SEG-02 出现两份司机安排：ARR-02 甲/V-A（离线）与 ARR-03 乙/V-B（到岗等候）"},
        ],
        "idempotency": {"onsite-G002-SEG01": "BRD-001"},
        "counters": {
            "face": 1, "recall": 0, "handover": 0, "claim": 1, "release": 1,
            "boarding": 1, "receipt": 0, "pending": 2, "exit": 1,
            "barrier": 1, "event": 2, "arrangement": 4,
        },
    }


class GateDesk:
    """门岗签领放行状态机；所有写操作在同一把锁内完成并落盘。"""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else Path(os.environ.get("GATE_DB", DEFAULT_DB))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.state = self._load()

    # ---------- 持久化 ----------
    def _load(self) -> dict[str, Any]:
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                data = None
            if isinstance(data, dict) and data.get("version") == STATE_VERSION:
                return data
        state = seed_state()
        self._write(state)
        return state

    def _write(self, state: dict[str, Any] | None = None) -> None:
        state = state or self.state
        tmp = self.path.with_name(f".{self.path.name}.tmp-{os.getpid()}")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    @contextmanager
    def _tx(self):
        # 业务规则可能在记录“拦截/拒收”审计事件之后抛出 GateError；
        # 因此无论成功或拒绝都把本次状态（含审计痕迹）落盘。
        with self._lock:
            try:
                yield self.state
            finally:
                self._write()

    def reset(self) -> dict[str, Any]:
        with self._lock:
            self.state = seed_state()
            self._write()
            return {"ok": True, "message": "门岗场景已重置为标准冲突初始状态", "state": self._public_seed_summary()}

    def _public_seed_summary(self) -> dict[str, Any]:
        return {
            "trips": len(self.state["trips"]),
            "vehicles": list(self.state["vehicles"].values()),
            "vouchers": [v["voucher_no"] for v in self.state["vouchers"]],
        }

    # ---------- 基础查找 ----------
    def _actor(self, actor_id: str | None) -> dict[str, Any]:
        actor = self.state["actors"].get(actor_id or "")
        if actor is None:
            return dict(self.state["actors"]["anon"])
        return actor

    def _next_id(self, counter: str, prefix: str, width: int = 3) -> str:
        counters = self.state["counters"]
        counters[counter] = int(counters.get(counter, 0)) + 1
        return f"{prefix}-{counters[counter]:0{width}d}"

    def _event(self, etype: str, actor: str, message: str, **extra: Any) -> dict[str, Any]:
        event = {
            "id": self._next_id("event", "EVT", 4),
            "type": etype, "actor": actor, "at": now_iso(), "message": message,
            **extra,
        }
        self.state["events"].append(event)
        return event

    def _trip(self, trip_no: str) -> dict[str, Any]:
        trip = next((t for t in self.state["trips"] if t["trip_no"] == trip_no), None)
        if trip is None:
            raise GateError("TRIP_NOT_FOUND", f"车次不存在：{trip_no}", 404)
        return trip

    def _segment(self, trip_no: str, segment_id: str) -> dict[str, Any]:
        seg = next(
            (s for s in self.state["segments"]
             if s["segment_id"] == segment_id and s["trip_no"] == trip_no),
            None,
        )
        if seg is None:
            raise GateError("SEGMENT_NOT_FOUND", f"接乘段不存在：{trip_no}/{segment_id}", 404)
        return seg

    def _voucher(self, voucher_no: str) -> dict[str, Any]:
        voucher = next(
            (v for v in self.state["vouchers"] if v["voucher_no"] == voucher_no), None
        )
        if voucher is None:
            raise GateError("VOUCHER_NOT_FOUND", f"接乘任务凭单不存在：{voucher_no}", 404)
        return voucher

    def _guest(self, guest_id: str) -> dict[str, Any]:
        guest = self.state["guests"].get(guest_id)
        if guest is None:
            raise GateError("GUEST_NOT_FOUND", f"宾客不存在：{guest_id}", 404)
        return guest

    def _vehicle(self, vehicle_id: str) -> dict[str, Any]:
        vehicle = self.state["vehicles"].get(vehicle_id)
        if vehicle is None:
            raise GateError("VEHICLE_NOT_FOUND", f"车辆不存在：{vehicle_id}", 404)
        return vehicle

    def _driver(self, driver_id: str) -> dict[str, Any]:
        driver = self.state["actors"].get(driver_id)
        if driver is None or driver.get("role") != ROLE_DRIVER:
            raise GateError("DRIVER_NOT_FOUND", f"司机不存在：{driver_id}", 404)
        return driver

    def _active_arrangement(self, trip_no: str, segment_id: str) -> dict[str, Any] | None:
        rows = [
            a for a in self.state["arrangements"]
            if a["trip_no"] == trip_no and a["segment_id"] == segment_id
            and a["status"] == ARR_ACTIVE
        ]
        return rows[0] if rows else None

    def _effective_claim(self, voucher_no: str) -> dict[str, Any] | None:
        return next(
            (c for c in self.state["claims"]
             if c["voucher_no"] == voucher_no and c["status"] == "effective"),
            None,
        )

    def _valid_release(self, voucher_no: str) -> dict[str, Any] | None:
        return next(
            (r for r in self.state["releases"]
             if r["voucher_no"] == voucher_no and r["status"] == "valid"),
            None,
        )

    def _confirmed_boarding(self, segment_key: str) -> dict[str, Any] | None:
        return next(
            (b for b in self.state["boardings"]
             if b["segment_key"] == segment_key and b["status"] == "confirmed"),
            None,
        )

    def _segment_key(self, guest_id: str, trip_no: str, segment_id: str) -> str:
        return f"{trip_no}|{segment_id}|{guest_id}"

    def _require_staff(self, actor: dict[str, Any]) -> None:
        if actor["role"] not in STAFF_ROLES:
            raise GateError(
                "STAFF_REQUIRED",
                f"身份「{actor['name']}」无权办理门岗业务，仅接待员/门岗可操作",
                403,
            )

    def _can_read_voucher(self, actor: dict[str, Any], voucher: dict[str, Any]) -> bool:
        """接乘权限按车次 + 该站实际签领人控制。"""
        if actor["role"] in STAFF_ROLES:
            return True
        if actor["role"] != ROLE_DRIVER:
            return False
        driver_id = actor["id"]
        if any(
            c["voucher_no"] == voucher["voucher_no"] and c["status"] == "effective"
            and c["driver_id"] == driver_id
            for c in self.state["claims"]
        ):
            return True
        if any(
            r["voucher_no"] == voucher["voucher_no"] and r["driver_id"] == driver_id
            for r in self.state["releases"]
        ):
            return True
        if any(
            b.get("voucher_no") is None and b["guest_id"] == voucher["guest_id"]
            and b["trip_no"] == voucher["trip_no"] and b["segment_id"] == voucher["segment_id"]
            and b["driver_id"] == driver_id and b["status"] == "confirmed"
            for b in self.state["boardings"]
        ):
            return True
        arr = self._active_arrangement(voucher["trip_no"], voucher["segment_id"])
        return bool(arr and arr["driver_id"] == driver_id)

    # ---------- 读模型 ----------
    def public_routes(self) -> list[dict[str, Any]]:
        """未分配/未授权司机可见的公开线路：只有线路与站点时刻，绝无宾客联络。"""
        return [
            {
                "trip_no": t["trip_no"],
                "title": t["title"],
                "route_name": t["route_name"],
                "status": t["status"],
                "public_stops": t["public_stops"],
            }
            for t in self.state["trips"]
        ]

    def _voucher_view(self, voucher: dict[str, Any], actor: dict[str, Any]) -> dict[str, Any]:
        guest = self._guest(voucher["guest_id"])
        can_read = self._can_read_voucher(actor, voucher)
        claim = self._effective_claim(voucher["voucher_no"])
        release = self._valid_release(voucher["voucher_no"])
        boardings = [
            b for b in self.state["boardings"]
            if b["guest_id"] == voucher["guest_id"]
            and b["trip_no"] == voucher["trip_no"]
            and b["segment_id"] == voucher["segment_id"]
        ]
        face_checks = [
            f for f in self.state["face_checks"]
            if f["voucher_no"] == voucher["voucher_no"]
        ]
        view = {
            **voucher,
            "guest": {
                "guest_id": guest["guest_id"],
                "name": guest["name"] if can_read else None,
                "relation": guest["relation"],
                "contact": guest["contact"] if can_read else None,
                "contact_masked": mask_phone(guest["contact"]),
                "roster_status": guest["roster_status"],
            },
            "access": "full" if can_read else "contact_hidden",
            "claim": claim,
            "release": release,
            "face_checks": face_checks,
            "boardings": boardings,
        }
        if claim:
            view["claimed_vehicle"] = self.state["vehicles"].get(claim["vehicle_id"])
            view["claimed_driver"] = self.state["actors"].get(claim["driver_id"])
        if release:
            view["release_vehicle"] = self.state["vehicles"].get(release["vehicle_id"])
            view["release_driver"] = self.state["actors"].get(release["driver_id"])
        return view

    def voucher_detail(self, voucher_no: str, actor_id: str | None) -> dict[str, Any]:
        with self._lock:
            actor = self._actor(actor_id)
            voucher = self._voucher(voucher_no)
            if not self._can_read_voucher(actor, voucher):
                raise GateError(
                    "CONTACT_FORBIDDEN",
                    f"「{actor['name']}」不是车次 {voucher['trip_no']} 该站的实际签领人，"
                    "只能查看公开线路，不能读取宾客联络内容或办理接乘",
                    403,
                    {"trip_no": voucher["trip_no"], "segment_id": voucher["segment_id"]},
                )
            return self._voucher_view(voucher, actor)

    def trip_detail(self, trip_no: str, actor_id: str | None) -> dict[str, Any]:
        with self._lock:
            actor = self._actor(actor_id)
            trip = self._trip(trip_no)
            segments = []
            for seg in [s for s in self.state["segments"] if s["trip_no"] == trip_no]:
                arrangements = [
                    a for a in self.state["arrangements"] if a["segment_id"] == seg["segment_id"]
                ]
                vouchers = [v for v in self.state["vouchers"] if v["segment_id"] == seg["segment_id"]]
                segment_view: dict[str, Any] = {**seg, "arrangements": arrangements}
                if actor["role"] in STAFF_ROLES or any(
                    a["driver_id"] == actor["id"] for a in arrangements
                ):
                    segment_view["vouchers"] = [
                        self._voucher_view(v, actor) for v in vouchers
                    ]
                else:
                    segment_view["vouchers"] = []
                    segment_view["access"] = "public_only"
                segments.append(segment_view)
            return {**trip, "segments": segments, "viewer": self._actor_public(actor)}

    @staticmethod
    def _actor_public(actor: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in actor.items() if k != "note"}

    def desk_snapshot(self, actor_id: str | None) -> dict[str, Any]:
        with self._lock:
            actor = self._actor(actor_id)
            conflicts = self._conflicts()
            return {
                "viewer": self._actor_public(actor),
                "roles": {
                    "staff": sorted(STAFF_ROLES),
                    "actors": list(self.state["actors"].values()),
                },
                "booths": list(self.state["booths"].values()),
                "vehicles": list(self.state["vehicles"].values()),
                "trips": [self.trip_detail(t["trip_no"], actor_id) for t in self.state["trips"]],
                "vouchers": [self._voucher_view(v, actor) for v in self.state["vouchers"]],
                "pending_members": self.state["pending_members"],
                "handovers": self.state["handovers"],
                "recalls": self.state["recalls"],
                "conflicts": conflicts,
                "barrier_events": list(reversed(self.state["barrier_events"][-30:])),
                "events": list(reversed(self.state["events"][-50:])),
            }

    def _conflicts(self) -> list[dict[str, Any]]:
        conflicts = []
        for seg in self.state["segments"]:
            open_arr = [
                a for a in self.state["arrangements"]
                if a["trip_no"] == seg["trip_no"] and a["segment_id"] == seg["segment_id"]
                and a["status"] in (ARR_ACTIVE, ARR_STANDBY)
            ]
            if len(open_arr) > 1:
                conflicts.append({
                    "trip_no": seg["trip_no"], "segment_id": seg["segment_id"],
                    "segment_name": seg["name"],
                    "code": "DRIVER_ARRANGEMENT_CONFLICT",
                    "message": f"{seg['name']}存在 {len(open_arr)} 份未结清的司机安排",
                    "arrangements": open_arr,
                })
        return conflicts

    def list_events(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            return list(reversed(self.state["events"][-max(1, min(limit, 500)):]))

    # ---------- 招回与当面交接 ----------
    def recall_driver(self, actor_id: str | None, driver_id: str, reason: str = "") -> dict[str, Any]:
        with self._tx():
            actor = self._actor(actor_id)
            self._require_staff(actor)
            driver = self._driver(driver_id)
            driver["on_site"] = True
            record = {
                "id": self._next_id("recall", "RCL"),
                "driver_id": driver_id, "driver_name": driver["name"],
                "reason": reason or "岗亭招回司机当面交接",
                "requested_by": actor["id"], "at": now_iso(),
            }
            self.state["recalls"].append(record)
            self._event(
                "driver_recalled", actor["id"],
                f"已招回{driver['name']}（{driver_id}）到岗亭当面交接：{record['reason']}",
                recall_id=record["id"], driver_id=driver_id,
            )
            return {"ok": True, "message": f"{driver['name']}已被招回岗亭，可以当面交接", "recall": record, "driver": driver}

    def handover(self, actor_id: str | None, payload: dict[str, Any]) -> dict[str, Any]:
        with self._tx():
            actor = self._actor(actor_id)
            self._require_staff(actor)
            trip_no = str(payload.get("trip_no") or "").strip()
            from_id = str(payload.get("from_driver_id") or "").strip()
            to_id = str(payload.get("to_driver_id") or "").strip()
            to_vehicle = str(payload.get("to_vehicle_id") or "").strip()
            segment_id = str(payload.get("segment_id") or "").strip() or None
            face_to_face = bool(payload.get("face_to_face", True))
            note = str(payload.get("note") or "")
            if not trip_no or not from_id or not to_id or not to_vehicle:
                raise GateError("MISSING_FIELDS", "交接必须提供 trip_no/from_driver_id/to_driver_id/to_vehicle_id", 422)
            self._trip(trip_no)
            from_driver = self._driver(from_id)
            to_driver = self._driver(to_id)
            to_veh = self._vehicle(to_vehicle)
            if from_id == to_id:
                raise GateError("HANDOVER_SAME_DRIVER", "交出与接收司机不能是同一人", 422)
            if face_to_face:
                if not from_driver.get("on_site"):
                    raise GateError(
                        "FACE_TO_FACE_REQUIRED",
                        f"{from_driver['name']}尚未回到岗亭，不能完成当面交接；请先执行招回",
                        409,
                    )
                if not to_driver.get("on_site"):
                    raise GateError(
                        "RELIEF_NOT_ON_SITE",
                        f"代班司机{to_driver['name']}未到岗等候，不能接手",
                        409,
                    )

            trip_segments = [s for s in self.state["segments"] if s["trip_no"] == trip_no]
            if segment_id:
                target_segments = [self._segment(trip_no, segment_id)]
            else:
                target_segments = trip_segments

            transferred: list[dict[str, Any]] = []
            retained_completed: list[dict[str, Any]] = []
            for seg in target_segments:
                if seg["status"] == SEG_COMPLETED:
                    if segment_id:
                        raise GateError(
                            "SEGMENT_COMPLETED",
                            f"{seg['name']}的接送已完成，实际车辆与司机已锁定留痕，"
                            "换班只能移交尚未完成的接乘",
                            409,
                            {"segment_id": seg["segment_id"]},
                        )
                    retained_completed.append({
                        "segment_id": seg["segment_id"], "name": seg["name"],
                        "reason": "已完成接送，保留实际车辆和司机",
                    })
                    continue

                active = self._active_arrangement(trip_no, seg["segment_id"])
                if active is None:
                    raise GateError(
                        "NO_ACTIVE_ARRANGEMENT",
                        f"{seg['name']}没有有效原安排，无法交接", 409,
                    )
                if active["driver_id"] != from_id:
                    raise GateError(
                        "HANDOVER_FROM_MISMATCH",
                        f"当前有效安排 {active['id']} 的司机不是{from_driver['name']}，不能按该方向交接",
                        409,
                    )

                # 旧安排（该未完成段）被取代；历史完成段 ARR-01 等不受影响。
                active["status"] = ARR_SUPERSEDED
                active["superseded_at"] = now_iso()

                standby = next(
                    (a for a in self.state["arrangements"]
                     if a["trip_no"] == trip_no and a["segment_id"] == seg["segment_id"]
                     and a["status"] == ARR_STANDBY
                     and a["driver_id"] == to_id and a["vehicle_id"] == to_vehicle),
                    None,
                )
                if standby is not None:
                    standby["status"] = ARR_ACTIVE
                    standby["activated_at"] = now_iso()
                    standby["source"] = "代班当面签领交接"
                    new_arr = standby
                else:
                    versions = [
                        a["version"] for a in self.state["arrangements"]
                        if a["trip_no"] == trip_no and a["segment_id"] == seg["segment_id"]
                    ]
                    new_arr = {
                        "id": self._next_id("arrangement", "ARR", 2),
                        "trip_no": trip_no, "segment_id": seg["segment_id"],
                        "vehicle_id": to_vehicle, "driver_id": to_id,
                        "version": max(versions, default=0) + 1,
                        "status": ARR_ACTIVE, "source": "换班移交",
                        "created_at": now_iso(), "note": note,
                    }
                    self.state["arrangements"].append(new_arr)

                # 待接名单随未完成任务移交：旧车名单项转 transferred，新车建立 pending。
                for pm in self.state["pending_members"]:
                    if (pm["trip_no"] == trip_no and pm["segment_id"] == seg["segment_id"]
                            and pm["vehicle_id"] == active["vehicle_id"]
                            and pm["status"] == "pending"):
                        pm["status"] = "transferred"
                        pm["transferred_to_vehicle"] = to_vehicle
                        pm["transferred_at"] = now_iso()
                for pm in self.state["pending_members"]:
                    if (pm["trip_no"] == trip_no and pm["segment_id"] == seg["segment_id"]
                            and pm["vehicle_id"] == to_vehicle and pm["status"] == "pending"):
                        break
                else:
                    guest_ids = {
                        v["guest_id"] for v in self.state["vouchers"]
                        if v["trip_no"] == trip_no and v["segment_id"] == seg["segment_id"]
                    }
                    for guest_id in guest_ids:
                        self.state["pending_members"].append({
                            "id": self._next_id("pending", "PM"),
                            "vehicle_id": to_vehicle, "trip_no": trip_no,
                            "segment_id": seg["segment_id"], "guest_id": guest_id,
                            "status": "pending", "source": "换班移交",
                            "at": now_iso(),
                        })

                transferred.append({
                    "segment_id": seg["segment_id"], "name": seg["name"],
                    "from_vehicle": active["vehicle_id"], "from_driver": from_id,
                    "to_vehicle": to_vehicle, "to_driver": to_id,
                    "arrangement_id": new_arr["id"], "version": new_arr["version"],
                })

            handover = {
                "id": self._next_id("handover", "HO"),
                "trip_no": trip_no, "segment_id": segment_id,
                "from_driver_id": from_id, "to_driver_id": to_id,
                "to_vehicle_id": to_vehicle, "face_to_face": face_to_face,
                "note": note, "operator": actor["id"], "at": now_iso(),
                "transferred": transferred, "retained_completed": retained_completed,
            }
            self.state["handovers"].append(handover)
            self._event(
                "driver_handover", actor["id"],
                f"车次 {trip_no} 当面交接完成：{from_driver['name']} → {to_driver['name']}"
                f"（{self._vehicle(to_vehicle)['plate']}），移交未完成段 "
                f"{[t['segment_id'] for t in transferred]}；已完成段保留原人车",
                handover_id=handover["id"],
            )
            return {
                "ok": True,
                "message": f"当面交接完成：{len(transferred)} 个未完成接乘段移交至{to_driver['name']}/{to_veh['plate']}",
                "handover": handover,
                "transferred": transferred,
                "retained_completed": retained_completed,
                "conflicts": self._conflicts(),
            }

    # ---------- 当面核实 ----------
    def record_face_check(self, actor_id: str | None, payload: dict[str, Any]) -> dict[str, Any]:
        with self._tx():
            actor = self._actor(actor_id)
            self._require_staff(actor)
            voucher_no = str(payload.get("voucher_no") or "").strip()
            if voucher_no:
                voucher = self._voucher(voucher_no)
                trip_no, segment_id, guest_id = voucher["trip_no"], voucher["segment_id"], voucher["guest_id"]
            else:
                trip_no = str(payload.get("trip_no") or "").strip()
                segment_id = str(payload.get("segment_id") or "").strip()
                guest_id = str(payload.get("guest_id") or "").strip()
                self._segment(trip_no, segment_id)
                self._guest(guest_id)
            aboard = bool(payload.get("observed_aboard", payload.get("aboard", False)))
            note = str(payload.get("note") or "")
            record = {
                "id": self._next_id("face", "FC"),
                "voucher_no": voucher_no or None,
                "trip_no": trip_no, "segment_id": segment_id, "guest_id": guest_id,
                "aboard": aboard, "observer": actor["id"], "at": now_iso(), "note": note,
            }
            self.state["face_checks"].append(record)
            self._event(
                "face_check", actor["id"],
                f"接待员当面核实 {guest_id} @ {segment_id}：{'已登车' if aboard else '未登车'}"
                + (f"；{note}" if note else ""),
                face_check_id=record["id"],
            )
            return {"ok": True, "message": "当面核实结果已记录", "face_check": record}

    # ---------- 门岗凭单签领认领 ----------
    def create_claim(self, actor_id: str | None, payload: dict[str, Any]) -> dict[str, Any]:
        with self._tx():
            actor = self._actor(actor_id)
            voucher_no = str(payload.get("voucher_no") or "").strip()
            vehicle_id = str(payload.get("vehicle_id") or "").strip()
            driver_id = str(payload.get("driver_id") or "").strip()
            note = str(payload.get("note") or "")
            if not voucher_no or not vehicle_id:
                raise GateError("MISSING_FIELDS", "签领认领必须提供 voucher_no 与 vehicle_id", 422)
            voucher = self._voucher(voucher_no)
            vehicle = self._vehicle(vehicle_id)

            existing = self._effective_claim(voucher_no)
            if existing is not None:
                if existing["vehicle_id"] == vehicle_id and existing["driver_id"] == (
                    driver_id or existing["driver_id"]
                ):
                    return {
                        "ok": True, "replayed": True,
                        "message": "该凭单已完成同一车辆/司机的签领认领，结果幂等返回",
                        "claim": existing, "voucher": self._voucher_view(voucher, actor),
                    }
                old_veh = self.state["vehicles"].get(existing["vehicle_id"], {})
                old_drv = self.state["actors"].get(existing["driver_id"], {})
                raise GateError(
                    "CLAIM_EXISTS",
                    f"凭单 {voucher_no} 已签领至 {old_drv.get('name')}/{old_veh.get('plate')}，"
                    "同一宾客同一段接送不能再认领给另一辆车",
                    409,
                    {"existing_claim": existing},
                )

            # 权限与“车次 + 该站实际签领人”校验
            if actor["role"] == ROLE_DRIVER:
                if driver_id and driver_id != actor["id"]:
                    raise GateError("CLAIM_FORBIDDEN", "司机只能以本人身份签领", 403)
                driver_id = actor["id"]
                arr = self._active_arrangement(voucher["trip_no"], voucher["segment_id"])
                if not arr or arr["driver_id"] != actor["id"] or arr["vehicle_id"] != vehicle_id:
                    raise GateError(
                        "NOT_ACTIVE_SIGNER",
                        f"{actor['name']}不是车次 {voucher['trip_no']} 该站的实际签领人，"
                        "无权认领该凭单",
                        403,
                    )
            elif actor["role"] not in STAFF_ROLES:
                raise GateError("STAFF_REQUIRED", "门岗签领认领仅接待员/门岗可办理", 403)
            else:
                if not driver_id:
                    raise GateError("MISSING_FIELDS", "门岗认领必须指明该站实际签领司机 driver_id", 422)
                self._driver(driver_id)
                arr = self._active_arrangement(voucher["trip_no"], voucher["segment_id"])
                if arr is None:
                    raise GateError(
                        "NO_ACTIVE_ARRANGEMENT",
                        f"车次 {voucher['trip_no']} 该站没有有效司机安排，无法签领", 409,
                    )
                if arr["driver_id"] != driver_id or arr["vehicle_id"] != vehicle_id:
                    arr_driver = self.state["actors"].get(arr["driver_id"], {})
                    arr_vehicle = self.state["vehicles"].get(arr["vehicle_id"], {})
                    raise GateError(
                        "ARRANGEMENT_MISMATCH",
                        f"凭单 {voucher_no} 按车次/站点当前有效安排应认领给 "
                        f"{arr_driver.get('name')}/{arr_vehicle.get('plate')}，"
                        f"不能认领给 {self._driver(driver_id)['name']}/{vehicle['plate']}",
                        409,
                        {"active_arrangement": arr},
                    )

            latest_fc = next(
                (f for f in reversed(self.state["face_checks"]) if f["voucher_no"] == voucher_no),
                None,
            )
            claim = {
                "id": self._next_id("claim", "CLM"),
                "voucher_no": voucher_no,
                "trip_no": voucher["trip_no"], "segment_id": voucher["segment_id"],
                "guest_id": voucher["guest_id"],
                "vehicle_id": vehicle_id, "driver_id": driver_id,
                "kind": "shift_signoff", "status": "effective",
                "claimed_by": actor["id"], "face_check_id": latest_fc["id"] if latest_fc else None,
                "at": now_iso(), "note": note,
            }
            self.state["claims"].append(claim)
            voucher["status"] = "已签领"
            guest = self._guest(voucher["guest_id"])
            guest["roster_status"] = "已交乘"
            guest["handed_to_vehicle"] = vehicle_id
            guest["handed_to_driver"] = driver_id
            for pm in self.state["pending_members"]:
                if (pm["trip_no"] == voucher["trip_no"] and pm["segment_id"] == voucher["segment_id"]
                        and pm["guest_id"] == voucher["guest_id"]
                        and pm["vehicle_id"] == vehicle_id and pm["status"] == "pending"):
                    pm["status"] = "claimed"
                    pm["claimed_at"] = claim["at"]
            driver = self._driver(driver_id)
            self._event(
                "gate_claim", actor["id"],
                f"门岗凭 {voucher_no} 认领：{guest['name']} 实际交到 "
                f"{driver['name']}/{vehicle['plate']}",
                claim_id=claim["id"],
            )
            return {
                "ok": True,
                "message": f"签领认领成功：宾客已绑定 {driver['name']} / {vehicle['plate']}",
                "claim": claim,
                "voucher": self._voucher_view(voucher, actor),
            }

    # ---------- 接待员凭单放行 ----------
    def issue_release(self, actor_id: str | None, payload: dict[str, Any]) -> dict[str, Any]:
        with self._tx():
            actor = self._actor(actor_id)
            self._require_staff(actor)
            voucher_no = str(payload.get("voucher_no") or "").strip()
            note = str(payload.get("note") or "")
            if not voucher_no:
                raise GateError("MISSING_FIELDS", "放行必须提供 voucher_no", 422)
            voucher = self._voucher(voucher_no)

            existing = self._valid_release(voucher_no)
            if existing is not None:
                raise GateError(
                    "RELEASE_EXISTS",
                    f"凭单 {voucher_no} 已签发放行 {existing['release_no']}"
                    f"（{self.state['vehicles'].get(existing['vehicle_id'], {}).get('plate')}）；"
                    "同一位宾客同一段接送只能发一次放行",
                    409,
                    {"release": existing},
                )
            claim = self._effective_claim(voucher_no)
            if claim is None:
                raise GateError(
                    "CLAIM_REQUIRED",
                    "尚未完成司机代班签领认领，没有出闸凭据，不能办理放行", 409,
                )
            face_checks = [f for f in self.state["face_checks"] if f["voucher_no"] == voucher_no]
            if not face_checks:
                raise GateError(
                    "FACE_CHECK_REQUIRED",
                    "办理放行前必须由接待员当面核实宾客登车情况并记录", 409,
                )

            release = {
                "release_no": self._next_id("release", "PASS-20261202", 3),
                "voucher_no": voucher_no,
                "trip_no": voucher["trip_no"], "segment_id": voucher["segment_id"],
                "guest_id": voucher["guest_id"],
                "vehicle_id": claim["vehicle_id"], "driver_id": claim["driver_id"],
                "status": "valid", "issued_by": actor["id"], "issued_at": now_iso(),
                "face_check_id": face_checks[-1]["id"], "note": note,
            }
            # 单号前缀带日期，计数器 key 用 release 即可，展示号已含日期。
            self.state["releases"].append(release)
            voucher["status"] = "已放行"
            guest = self._guest(voucher["guest_id"])
            guest["roster_status"] = "已交乘"
            guest["release_no"] = release["release_no"]
            vehicle = self._vehicle(release["vehicle_id"])
            driver = self._driver(release["driver_id"])
            self._event(
                "release_issued", actor["id"],
                f"接待员凭 {voucher_no} 签发一次放行 {release['release_no']}："
                f"{guest['name']} → {driver['name']}/{vehicle['plate']}",
                release_no=release["release_no"],
            )
            decision = self.barrier_for_guest(
                release["vehicle_id"], release["guest_id"],
                trip_no=release["trip_no"], segment_id=release["segment_id"],
            )
            return {
                "ok": True,
                "message": f"放行已签发：{release['release_no']}，{vehicle['plate']} 可凭单出闸",
                "release": release,
                "barrier": decision,
            }

    def revoke_release(self, actor_id: str | None, release_no: str, reason: str = "") -> dict[str, Any]:
        with self._tx():
            actor = self._actor(actor_id)
            if actor["role"] not in STAFF_ROLES:
                raise GateError(
                    "FORBIDDEN_RELEASE_MUTATION",
                    f"「{actor['name']}」无权改动前台已签出的放行；只有接待员/门岗可撤销",
                    403,
                )
            release = next(
                (r for r in self.state["releases"] if r["release_no"] == release_no), None
            )
            if release is None:
                raise GateError("RELEASE_NOT_FOUND", f"放行单不存在：{release_no}", 404)
            if release["status"] == "revoked":
                return {"ok": True, "replayed": True, "message": "放行单已是撤销状态", "release": release}
            release["status"] = "revoked"
            release["revoked_by"] = actor["id"]
            release["revoked_at"] = now_iso()
            release["revoke_reason"] = reason
            voucher = self._voucher(release["voucher_no"])
            if self._valid_release(release["voucher_no"]) is None:
                voucher["status"] = "已签领" if self._effective_claim(release["voucher_no"]) else "待签领"
            self._event(
                "release_revoked", actor["id"],
                f"放行 {release_no} 被撤销：{reason or '未填写原因'}",
                release_no=release_no,
            )
            return {"ok": True, "message": f"放行 {release_no} 已撤销", "release": release}

    # ---------- 待接名单 ----------
    def add_pending_member(self, actor_id: str | None, payload: dict[str, Any]) -> dict[str, Any]:
        with self._tx():
            actor = self._actor(actor_id)
            self._require_staff(actor)
            vehicle_id = str(payload.get("vehicle_id") or "").strip()
            guest_id = str(payload.get("guest_id") or "").strip()
            trip_no = str(payload.get("trip_no") or "").strip()
            segment_id = str(payload.get("segment_id") or "").strip()
            if not all([vehicle_id, guest_id, trip_no, segment_id]):
                raise GateError("MISSING_FIELDS", "加入待接名单需要 vehicle_id/guest_id/trip_no/segment_id", 422)
            vehicle = self._vehicle(vehicle_id)
            guest = self._guest(guest_id)
            self._segment(trip_no, segment_id)
            key = self._segment_key(guest_id, trip_no, segment_id)

            # 同一辆车的重复提交（名单项可能已是 pending/claimed）幂等返回。
            existing = next(
                (pm for pm in self.state["pending_members"]
                 if pm["vehicle_id"] == vehicle_id and pm["guest_id"] == guest_id
                 and pm["trip_no"] == trip_no and pm["segment_id"] == segment_id
                 and pm["status"] in ("pending", "claimed")),
                None,
            )

            claim = next(
                (c for c in self.state["claims"]
                 if c["guest_id"] == guest_id
                 and c["trip_no"] == trip_no and c["segment_id"] == segment_id
                 and c["status"] == "effective"),
                None,
            )
            release = next(
                (r for r in self.state["releases"]
                 if r["guest_id"] == guest_id and r["trip_no"] == trip_no
                 and r["segment_id"] == segment_id and r["status"] == "valid"),
                None,
            )
            boarded = self._confirmed_boarding(key)
            bound = claim or release or boarded
            # 关键规则：已经交乘给“另一辆车”的宾客不能进入本车待接名单；
            # 交乘给本车时的重复提交按幂等处理。
            if bound is not None and bound.get("vehicle_id") != vehicle_id:
                bound_vehicle = bound.get("vehicle_id")
                bound_veh = self.state["vehicles"].get(bound_vehicle, {})
                raise GateError(
                    "GUEST_ALREADY_HANDED",
                    f"宾客 {guest['name']} 在该接乘段已经交乘"
                    f"（绑定 {bound_veh.get('plate', bound_vehicle)}），"
                    "不能再进入另一辆车的待接名单",
                    409,
                    {"bound_vehicle_id": bound_vehicle,
                     "bound_release": release["release_no"] if release else None},
                )

            if existing is not None:
                return {"ok": True, "replayed": True,
                        "message": "宾客已在该车待接名单中，重复提交幂等返回", "member": existing}

            member = {
                "id": self._next_id("pending", "PM"),
                "vehicle_id": vehicle_id, "trip_no": trip_no, "segment_id": segment_id,
                "guest_id": guest_id,
                "status": "claimed" if bound is not None else "pending",
                "source": str(payload.get("source") or "接待员补录"),
                "at": now_iso(),
            }
            self.state["pending_members"].append(member)
            self._event(
                "pending_added", actor["id"],
                f"将 {guest['name']} 加入 {vehicle['plate']} 待接名单（{trip_no}/{segment_id}）",
                member_id=member["id"],
            )
            return {"ok": True, "message": f"已加入 {vehicle['plate']} 待接名单", "member": member}

    def list_pending(self, vehicle_id: str, actor_id: str | None,
                     trip_no: str | None = None, segment_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            actor = self._actor(actor_id)
            vehicle = self._vehicle(vehicle_id)
            if actor["role"] not in STAFF_ROLES:
                linked = any(
                    a["vehicle_id"] == vehicle_id and a["driver_id"] == actor["id"]
                    and a["status"] in (ARR_ACTIVE, ARR_COMPLETED, ARR_SUPERSEDED)
                    for a in self.state["arrangements"]
                )
                if not linked:
                    raise GateError(
                        "PENDING_FORBIDDEN",
                        f"{actor['name']} 与车辆 {vehicle['plate']} 无接乘关系，不能读取该车待接名单",
                        403,
                    )
            members = [
                pm for pm in self.state["pending_members"]
                if pm["vehicle_id"] == vehicle_id
                and (not trip_no or pm["trip_no"] == trip_no)
                and (not segment_id or pm["segment_id"] == segment_id)
                and pm["status"] in ("pending", "claimed")
            ]
            items = []
            for pm in members:
                guest = self._guest(pm["guest_id"])
                voucher = next(
                    (v for v in self.state["vouchers"]
                     if v["guest_id"] == pm["guest_id"] and v["trip_no"] == pm["trip_no"]
                     and v["segment_id"] == pm["segment_id"]),
                    None,
                )
                can_read = actor["role"] in STAFF_ROLES or (
                    voucher is not None and self._can_read_voucher(actor, voucher)
                )
                items.append({
                    **pm,
                    "guest_name": guest["name"] if can_read else None,
                    "contact": guest["contact"] if can_read else None,
                    "contact_masked": mask_phone(guest["contact"]),
                    "voucher_no": voucher["voucher_no"] if voucher else None,
                })
            return {"vehicle": vehicle, "members": items}

    # ---------- 登车记录 / 离线补报 / 旧回执 ----------
    def record_boarding(self, actor_id: str | None, payload: dict[str, Any],
                       source_override: str | None = None) -> dict[str, Any]:
        with self._tx():
            actor = self._actor(actor_id)
            source = source_override or str(payload.get("source") or "onsite")
            if source not in ("onsite", "offline_backfill", "old_receipt"):
                raise GateError("BAD_SOURCE", f"未知登车来源：{source}", 422)

            guest_id = str(payload.get("guest_id") or "").strip()
            trip_no = str(payload.get("trip_no") or "").strip()
            segment_id = str(payload.get("segment_id") or "").strip()
            vehicle_id = str(payload.get("vehicle_id") or "").strip()
            if not all([guest_id, trip_no, segment_id, vehicle_id]):
                raise GateError("MISSING_FIELDS", "登车记录需要 guest_id/trip_no/segment_id/vehicle_id", 422)
            guest = self._guest(guest_id)
            self._segment(trip_no, segment_id)
            vehicle = self._vehicle(vehicle_id)

            idem_key = str(payload.get("idempotency_key") or "").strip() or None
            if idem_key and idem_key in self.state["idempotency"]:
                old_id = self.state["idempotency"][idem_key]
                old = next((b for b in self.state["boardings"] if b["id"] == old_id), None)
                if old is not None:
                    return {
                        "ok": old["status"] == "confirmed", "replayed": True,
                        "decision": old["status"], "reasons": old.get("reasons", []),
                        "message": "相同幂等键的登车/回执已处理，原样返回，不重复占座",
                        "boarding": old,
                    }

            # 现场登车的写权限：接待员/门岗，或该站当前实际签领司机；
            # 离线补报/旧回执允许司机端投递，但能否入账由下面的规则裁决。
            if source == "onsite":
                authorized = actor["role"] in STAFF_ROLES
                if actor["role"] == ROLE_DRIVER:
                    arr = self._active_arrangement(trip_no, segment_id)
                    voucher = next(
                        (v for v in self.state["vouchers"]
                         if v["guest_id"] == guest_id and v["trip_no"] == trip_no
                         and v["segment_id"] == segment_id),
                        None,
                    )
                    claim = self._effective_claim(voucher["voucher_no"]) if voucher else None
                    authorized = bool(
                        (arr and arr["driver_id"] == actor["id"] and arr["vehicle_id"] == vehicle_id)
                        or (claim and claim["driver_id"] == actor["id"] and claim["vehicle_id"] == vehicle_id)
                    )
                if not authorized:
                    raise GateError(
                        "BOARD_FORBIDDEN",
                        f"「{actor['name']}」不是 {trip_no}/{segment_id} 该车辆的实际签领人，"
                        "不能标记宾客已上车",
                        403,
                    )
                driver_id = str(payload.get("driver_id") or (actor["id"] if actor["role"] == ROLE_DRIVER else "")).strip()
            else:
                if actor["role"] not in STAFF_ROLES and actor["role"] != ROLE_DRIVER:
                    raise GateError("BOARD_FORBIDDEN", "只有司机或门岗可以投递登车回执", 403)
                driver_id = str(payload.get("driver_id") or (actor["id"] if actor["role"] == ROLE_DRIVER else "")).strip()
                if driver_id:
                    self._driver(driver_id)

            segment_key = self._segment_key(guest_id, trip_no, segment_id)
            reasons: list[str] = []
            codes: list[str] = []

            existing_confirmed = self._confirmed_boarding(segment_key)
            if existing_confirmed is not None:
                codes.append("DUPLICATE_BOARDING")
                reasons.append(
                    f"宾客 {guest['name']} 在该接乘段已有一次确认登车"
                    f"（{existing_confirmed['vehicle_id']}/"
                    f"{self.state['actors'].get(existing_confirmed['driver_id'], {}).get('name', existing_confirmed['driver_id'])}，"
                    f"来源 {existing_confirmed['source']}）；同一宾客同一段接送只能记一次登车"
                )

            voucher = next(
                (v for v in self.state["vouchers"]
                 if v["guest_id"] == guest_id and v["trip_no"] == trip_no
                 and v["segment_id"] == segment_id),
                None,
            )
            claim = self._effective_claim(voucher["voucher_no"]) if voucher else None
            release = self._valid_release(voucher["voucher_no"]) if voucher else None
            if claim is not None and claim["vehicle_id"] != vehicle_id:
                codes.append("VEHICLE_MISMATCH")
                reasons.append(
                    f"门岗签领认领的实际车辆是 {claim['vehicle_id']}"
                    f"（{self.state['vehicles'].get(claim['vehicle_id'], {}).get('plate')}），"
                    "回执车辆与签领车辆不一致"
                )
            if release is not None and release["vehicle_id"] != vehicle_id:
                codes.append("RELEASE_VEHICLE_MISMATCH")
                reasons.append(
                    f"有效放行 {release['release_no']} 签发给 "
                    f"{release['vehicle_id']}（{self.state['vehicles'].get(release['vehicle_id'], {}).get('plate')}），"
                    "本回执车辆没有对应出闸凭据"
                )
            if source == "old_receipt" and (claim is not None or release is not None or bool(
                [f for f in self.state["face_checks"] if f["guest_id"] == guest_id
                 and f["trip_no"] == trip_no and f["segment_id"] == segment_id]
            )):
                codes.append("STALE_OLD_RECEIPT")
                reasons.append(
                    "这是司机离线期间生成、恢复后补传的旧回执，形成于当面核实与签领放行之前，"
                    "不能覆盖现场核实结论和前台已签出的放行"
                )

            seat_no = str(payload.get("seat_no") or "").strip() or None
            occupied = [
                b for b in self.state["boardings"]
                if b["vehicle_id"] == vehicle_id and b["trip_no"] == trip_no
                and b["segment_id"] == segment_id and b["status"] == "confirmed"
            ]
            if len(occupied) >= int(vehicle["seat_capacity"]):
                codes.append("SEAT_CAPACITY_EXCEEDED")
                reasons.append(
                    f"{vehicle['plate']} 核定客座 {vehicle['seat_capacity']}，"
                    f"该站已确认登车 {len(occupied)} 人；离线补报不得多占座位"
                )
            if seat_no and any(b.get("seat_no") == seat_no for b in occupied):
                codes.append("SEAT_OCCUPIED")
                reasons.append(f"座位 {seat_no} 已被占用")

            decision = "confirmed" if not reasons else "rejected"
            boarding = {
                "id": self._next_id("boarding", "BRD"),
                "segment_key": segment_key,
                "guest_id": guest_id, "trip_no": trip_no, "segment_id": segment_id,
                "vehicle_id": vehicle_id, "driver_id": driver_id or None,
                "seat_no": seat_no, "source": source,
                "receipt_no": str(payload.get("receipt_no") or "").strip() or None,
                "reported_at": str(payload.get("reported_at") or "").strip() or now_iso(),
                "recorded_at": now_iso(),
                "idempotency_key": idem_key,
                "status": decision, "reason_codes": codes, "reasons": reasons,
                "actor_id": actor["id"],
            }
            self.state["boardings"].append(boarding)
            if idem_key:
                self.state["idempotency"][idem_key] = boarding["id"]

            if source in ("offline_backfill", "old_receipt"):
                receipt = {
                    "id": self._next_id("receipt", "RCP"),
                    "receipt_no": boarding["receipt_no"] or boarding["id"],
                    "boarding_id": boarding["id"],
                    "source": source, "driver_id": driver_id,
                    "vehicle_id": vehicle_id, "guest_id": guest_id,
                    "reported_at": boarding["reported_at"], "received_at": boarding["recorded_at"],
                    "decision": decision, "reason_codes": codes, "reasons": reasons,
                    "actor_id": actor["id"],
                }
                self.state["receipts"].append(receipt)

            if decision == "confirmed":
                self._event(
                    "boarding_confirmed", actor["id"],
                    f"登车确认：{guest['name']} → {vehicle['plate']}"
                    f"（{driver_id or actor['id']}，来源 {source}，座位 {seat_no or '未指定'}）",
                    boarding_id=boarding["id"],
                )
                return {
                    "ok": True, "decision": "confirmed", "reasons": [],
                    "message": f"登车已记录：{guest['name']} 占用 {vehicle['plate']} 一个座位",
                    "boarding": boarding,
                }
            self._event(
                "boarding_rejected", actor["id"],
                f"登车/回执被裁决拒收：{guest['name']} → {vehicle['plate']}，"
                f"原因 {'；'.join(codes) or '规则冲突'}",
                boarding_id=boarding["id"], reason_codes=codes,
            )
            return {
                "ok": False, "decision": "rejected", "reasons": reasons, "reason_codes": codes,
                "message": "补报回执未入账：" + "；".join(reasons),
                "boarding": boarding,
            }

    def submit_backfill(self, actor_id: str | None, payload: dict[str, Any]) -> dict[str, Any]:
        payload = {**payload, "source": "old_receipt"}
        return self.record_boarding(actor_id, payload, source_override="old_receipt")

    # ---------- 道闸裁决 ----------
    def barrier_for_guest(self, vehicle_id: str, guest_id: str,
                          trip_no: str | None = None, segment_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            vehicle = self._vehicle(vehicle_id)
            if not trip_no or not segment_id:
                voucher = next(
                    (v for v in self.state["vouchers"] if v["guest_id"] == guest_id), None
                )
                if voucher is None:
                    raise GateError("VOUCHER_NOT_FOUND", f"宾客 {guest_id} 没有接乘凭单，无法裁决", 404)
                trip_no = voucher["trip_no"]
                segment_id = voucher["segment_id"]
            self._segment(trip_no, segment_id)
            guest = self._guest(guest_id)
            key = self._segment_key(guest_id, trip_no, segment_id)

            own_release = next(
                (r for r in self.state["releases"]
                 if r["status"] == "valid" and r["guest_id"] == guest_id
                 and r["trip_no"] == trip_no and r["segment_id"] == segment_id
                 and r["vehicle_id"] == vehicle_id),
                None,
            )
            if own_release is not None:
                boarding = self._confirmed_boarding(key)
                return {
                    "vehicle_id": vehicle_id, "plate": vehicle["plate"],
                    "guest_id": guest_id, "guest_name": guest["name"],
                    "trip_no": trip_no, "segment_id": segment_id,
                    "can_exit": True, "code": "RELEASE_VALID",
                    "message": f"持有有效放行 {own_release['release_no']}，道闸可放行 {vehicle['plate']} 载 {guest['name']} 出闸",
                    "release_no": own_release["release_no"],
                    "driver_id": own_release["driver_id"],
                    "aboard": bool(boarding and boarding["vehicle_id"] == vehicle_id),
                }

            other_release = next(
                (r for r in self.state["releases"]
                 if r["status"] == "valid" and r["guest_id"] == guest_id
                 and r["trip_no"] == trip_no and r["segment_id"] == segment_id),
                None,
            )
            if other_release is not None:
                other_veh = self.state["vehicles"].get(other_release["vehicle_id"], {})
                return {
                    "vehicle_id": vehicle_id, "plate": vehicle["plate"],
                    "guest_id": guest_id, "guest_name": guest["name"],
                    "trip_no": trip_no, "segment_id": segment_id,
                    "can_exit": False, "code": "RELEASE_OTHER_VEHICLE",
                    "message": f"{guest['name']} 的放行 {other_release['release_no']} 签发给 "
                               f"{other_veh.get('plate', other_release['vehicle_id'])}；"
                               f"{vehicle['plate']} 没有这个人的出闸凭据，道闸禁止抬杆",
                    "release_no": None,
                    "bound_release_no": other_release["release_no"],
                    "bound_vehicle_id": other_release["vehicle_id"],
                    "bound_plate": other_veh.get("plate"),
                    "aboard": False,
                }

            claim = next(
                (c for c in self.state["claims"]
                 if c["guest_id"] == guest_id and c["trip_no"] == trip_no
                 and c["segment_id"] == segment_id and c["status"] == "effective"),
                None,
            )
            if claim is not None:
                if claim["vehicle_id"] == vehicle_id:
                    return {
                        "vehicle_id": vehicle_id, "plate": vehicle["plate"],
                        "guest_id": guest_id, "guest_name": guest["name"],
                        "trip_no": trip_no, "segment_id": segment_id,
                        "can_exit": False, "code": "RELEASE_MISSING",
                        "message": "已签领但尚未签发放行，不能出闸",
                        "release_no": None, "aboard": False,
                    }
                other_veh = self.state["vehicles"].get(claim["vehicle_id"], {})
                return {
                    "vehicle_id": vehicle_id, "plate": vehicle["plate"],
                    "guest_id": guest_id, "guest_name": guest["name"],
                    "trip_no": trip_no, "segment_id": segment_id,
                    "can_exit": False, "code": "CLAIM_OTHER_VEHICLE",
                    "message": f"该宾客已签领至 {other_veh.get('plate', claim['vehicle_id'])}，"
                               f"{vehicle['plate']} 无凭据，道闸禁止",
                    "release_no": None, "bound_vehicle_id": claim["vehicle_id"],
                    "bound_plate": other_veh.get("plate"), "aboard": False,
                }

            return {
                "vehicle_id": vehicle_id, "plate": vehicle["plate"],
                "guest_id": guest_id, "guest_name": guest["name"],
                "trip_no": trip_no, "segment_id": segment_id,
                "can_exit": False, "code": "NO_CREDENTIAL",
                "message": f"{vehicle['plate']} 对 {guest['name']} 没有签领/放行凭据，道闸禁止",
                "release_no": None, "aboard": False,
            }

    def booth_verdict(self, segment_id: str | None = None, booth_id: str | None = None,
                      guest_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            if segment_id:
                seg = next((s for s in self.state["segments"] if s["segment_id"] == segment_id), None)
                if seg is None:
                    raise GateError("SEGMENT_NOT_FOUND", f"接乘段不存在：{segment_id}", 404)
                booth_id = seg.get("booth_id")
                trip_no = seg["trip_no"]
            elif booth_id:
                segs = [s for s in self.state["segments"] if s.get("booth_id") == booth_id
                        and s["status"] != SEG_COMPLETED]
                if not segs:
                    raise GateError("BOOTH_EMPTY", f"岗亭 {booth_id} 当前没有待接乘段", 404)
                seg = segs[0]
                segment_id = seg["segment_id"]
                trip_no = seg["trip_no"]
            else:
                raise GateError("MISSING_FIELDS", "必须提供 segment_id 或 booth_id", 422)

            guests = [guest_id] if guest_id else [
                v["guest_id"] for v in self.state["vouchers"]
                if v["trip_no"] == trip_no and v["segment_id"] == segment_id
            ]
            at_booth_vehicles = [
                v for v in self.state["vehicles"].values() if v.get("booth_id") == booth_id
            ]
            guest_reports = []
            for gid in guests:
                vehicle_reports = []
                for veh in at_booth_vehicles:
                    decision = self.barrier_for_guest(
                        veh["id"], gid, trip_no=trip_no, segment_id=segment_id
                    )
                    arr = self._active_arrangement(trip_no, segment_id)
                    driver = None
                    if arr and arr["vehicle_id"] == veh["id"]:
                        driver = self.state["actors"].get(arr["driver_id"])
                    vehicle_reports.append({
                        **decision,
                        "driver_id": driver["id"] if driver else None,
                        "driver_name": driver["name"] if driver else None,
                        "at_booth": veh.get("at_booth", True),
                    })
                guest_reports.append({"guest_id": gid, "guest_name": self._guest(gid)["name"],
                                      "vehicles": vehicle_reports})
            booth = self.state["booths"].get(booth_id, {"id": booth_id, "name": booth_id})
            return {
                "booth": booth, "trip_no": trip_no, "segment_id": segment_id,
                "segment_name": seg["name"], "guests": guest_reports,
            }

    # ---------- 道闸出闸登记 ----------
    def record_exit(self, actor_id: str | None, payload: dict[str, Any]) -> dict[str, Any]:
        with self._tx():
            actor = self._actor(actor_id)
            if actor["role"] not in STAFF_ROLES:
                raise GateError("STAFF_REQUIRED", "只有门岗/接待员可以登记道闸放行", 403)
            vehicle_id = str(payload.get("vehicle_id") or "").strip()
            guest_id = str(payload.get("guest_id") or "").strip() or None
            voucher_no = str(payload.get("voucher_no") or "").strip() or None
            trip_no = str(payload.get("trip_no") or "").strip() or None
            segment_id = str(payload.get("segment_id") or "").strip() or None
            if voucher_no:
                voucher = self._voucher(voucher_no)
                guest_id = voucher["guest_id"]
                trip_no = voucher["trip_no"]
                segment_id = voucher["segment_id"]
                if not vehicle_id:
                    # 凭单出闸：车辆以已签发放行/签领认领的实际车辆为准。
                    credential = self._valid_release(voucher_no) or self._effective_claim(voucher_no)
                    if credential is not None:
                        vehicle_id = credential["vehicle_id"]
            if not vehicle_id or not guest_id:
                raise GateError("MISSING_FIELDS",
                                "出闸登记需要 vehicle_id 与 guest_id，或提供已签领/放行的 voucher_no", 422)
            self._vehicle(vehicle_id)

            decision = self.barrier_for_guest(
                vehicle_id, guest_id, trip_no=trip_no, segment_id=segment_id
            )
            if not decision["can_exit"]:
                event = {
                    "id": self._next_id("barrier", "BE"),
                    "type": "barrier_denied", "vehicle_id": vehicle_id,
                    "guest_id": guest_id, "release_no": None,
                    "actor": actor["id"], "at": now_iso(),
                    "code": decision["code"], "message": decision["message"],
                }
                self.state["barrier_events"].append(event)
                self._event(
                    "barrier_denied", actor["id"],
                    f"道闸拦截 {decision['plate']} 载 {decision['guest_name']}：{decision['message']}",
                    barrier_event_id=event["id"], code=decision["code"],
                )
                raise GateError(
                    "BARRIER_DENIED",
                    decision["message"], 409,
                    {"decision": decision, "barrier_event": event},
                )

            exit_record = {
                "id": self._next_id("exit", "EXIT"),
                "vehicle_id": vehicle_id, "guest_id": guest_id,
                "voucher_no": voucher_no, "release_no": decision["release_no"],
                "operator": actor["id"], "at": now_iso(), "result": "raised",
            }
            self.state["exit_records"].append(exit_record)
            barrier_event = {
                "id": self._next_id("barrier", "BE"),
                "type": "barrier_raised", "vehicle_id": vehicle_id,
                "guest_id": guest_id, "release_no": decision["release_no"],
                "actor": actor["id"], "at": exit_record["at"],
                "message": decision["message"],
            }
            self.state["barrier_events"].append(barrier_event)
            if voucher_no:
                voucher = self._voucher(voucher_no)
                voucher["status"] = "已出闸"
            self._event(
                "barrier_raised", actor["id"],
                f"道闸抬杆：{decision['plate']} 载 {decision['guest_name']} 凭 "
                f"{decision['release_no']} 出闸",
                exit_id=exit_record["id"], release_no=decision["release_no"],
            )
            return {
                "ok": True, "message": f"道闸已抬杆，{decision['plate']} 可以出闸",
                "exit": exit_record, "barrier_event": barrier_event, "decision": decision,
            }
