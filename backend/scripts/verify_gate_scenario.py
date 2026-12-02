#!/usr/bin/env python3
"""门岗代班签领 / 出闸放行 —— 任务场景端到端复验脚本。

对应任务最后一段验收场景：

    让两辆车在同一岗亭等候，让接待员当面核对宾客未上车后发一次放行，
    又收到甲补传的旧回执。检查哪辆车真正可出闸、另一方向能否办理这个人。

脚本把整条业务规则链都跑一遍并逐条断言：
  A. 公开线路对未分配/未授权身份可见，但宾客联络与登车标记被拒；
  B. 两份司机安排冲突 → 招回甲当面交接 → 只移交未完成段，已完成段保留甲/车A；
  C. 当面核实“未登车” → 门岗凭单签领认领至乙车 → 接待员只发一次放行；
  D. 已交乘宾客不能再进甲车待接名单；重复放行/越权改动被拒；
  E. 同宾客同段只记一次登车，幂等重放不重复占座；
  F. 甲补传旧回执被裁决拒收（陈旧/重复/车辆不符/座位不增）；
  G. 道闸裁决：乙车可出闸、甲车拦截；另一方向所有办理通道均被拒绝。

两种执行方式：
  python scripts/verify_gate_scenario.py                 # 进程内直跑领域（无需起服务）
  python scripts/verify_gate_scenario.py --http URL    # 额外对运行中的 FastAPI 跑同一套

退出码 0 表示全部断言通过；报告写入 backend/runtime/gate_scenario_report.md。
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from app.gate.domain import GateDesk, GateError  # noqa: E402

# ---- 场景固定常量（与 app/gate/domain.py 种子数据一致） ----
TRIP = "HC-01"
SEG2 = "SEG-02"          # 馨园酒店东门岗亭站（当前未完成段）
SEG1 = "SEG-01"          # 女方家·新娘房站（已完成，历史留痕）
G1 = "G-001"             # 沈知夏（本场核心宾客）
G3 = "G-003"             # 顾屿（同段第二位宾客）
VCH1 = "VCH-20261202-001"
VCH2 = "VCH-20261202-002"
VCH3 = "VCH-20261202-003"
VA = "V-A"               # 甲的车（沪A·JA001，停在 B-01）
VB = "V-B"               # 乙的车（沪B·YB002，同在 B-01）
JIA, YI, BING, DING, RECV, GATE = "jia", "yi", "bing", "ding", "recv-01", "gate-01"
PASS_HISTORY = "PASS-20261202-001"
PASS_NEW = "PASS-20261202-002"
OLD_RECEIPT_NO = "OLD-RCP-JIA-20261202-001"


class CheckReport:
    def __init__(self, suite: str) -> None:
        self.suite = suite
        self.lines: list[str] = []
        self.passed = 0
        self.failed = 0
        self.denials: list[tuple[str, int, str | None]] = []

    def check(self, name: str, condition: bool, detail: str = "") -> bool:
        if condition:
            self.passed += 1
            self.lines.append(f"  ✅ PASS  {name}" + (f" —— {detail}" if detail else ""))
        else:
            self.failed += 1
            self.lines.append(f"  ❌ FAIL  {name}" + (f" —— {detail}" if detail else ""))
        return condition

    def denied(self, name: str, resp: tuple[int, dict[str, Any]],
               status: int = 403, code: str | None = None) -> dict[str, Any]:
        st, data = resp
        detail = data.get("detail", {}) if isinstance(data, dict) else {}
        if not isinstance(detail, dict):
            detail = {"message": str(detail)}
        ok = st == status and (code is None or detail.get("code") == code)
        self.check(
            name, ok,
            f"HTTP {st} code={detail.get('code')} msg={detail.get('message')}",
        )
        self.denials.append((name, st, detail.get("code")))
        return detail

    def ok(self, name: str, resp: tuple[int, dict[str, Any]]) -> dict[str, Any]:
        st, data = resp
        self.check(name, st == 200 and isinstance(data, dict), f"HTTP {st}")
        return data if st == 200 else {}


# ---------------- 客户端：HTTP / 进程内领域 同一套语义 ----------------

class HttpClient:
    def __init__(self, base_url: str) -> None:
        self.base = base_url.rstrip("/")

    def _call(self, method: str, path: str, actor: str | None = None,
              body: dict[str, Any] | None = None, query: dict[str, Any] | None = None
              ) -> tuple[int, dict[str, Any]]:
        url = self.base + path
        if query:
            url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if actor:
            req.add_header("X-Actor-Id", actor)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read().decode("utf-8"))
            except (json.JSONDecodeError, OSError):
                payload = {"detail": {"code": "HTTP_ERROR", "message": str(exc)}}
            return exc.code, payload
        except OSError as exc:
            raise RuntimeError(f"无法连接后端 {self.base}：{exc}") from exc

    def reset(self) -> tuple[int, dict[str, Any]]:
        return self._call("POST", "/api/gate/admin/reset")

    def public_routes(self, actor: str | None = None):
        return self._call("GET", "/api/gate/routes/public", actor)

    def desk(self, actor: str):
        return self._call("GET", "/api/gate/desk", actor)

    def voucher(self, no: str, actor: str | None = None):
        return self._call("GET", f"/api/gate/vouchers/{no}", actor)

    def recall(self, driver: str, actor: str, reason: str = ""):
        return self._call("POST", f"/api/gate/drivers/{driver}/recall", actor, {"reason": reason})

    def handover(self, body: dict[str, Any], actor: str):
        return self._call("POST", "/api/gate/handovers", actor, body)

    def face_check(self, body: dict[str, Any], actor: str):
        return self._call("POST", "/api/gate/face-checks", actor, body)

    def claim(self, body: dict[str, Any], actor: str):
        return self._call("POST", "/api/gate/claims", actor, body)

    def release(self, body: dict[str, Any], actor: str):
        return self._call("POST", "/api/gate/releases", actor, body)

    def revoke(self, no: str, body: dict[str, Any], actor: str):
        return self._call("POST", f"/api/gate/releases/{no}/revoke", actor, body)

    def add_pending(self, body: dict[str, Any], actor: str):
        return self._call("POST", "/api/gate/pending-members", actor, body)

    def pending(self, vehicle: str, actor: str, **query: Any):
        return self._call("GET", f"/api/gate/vehicles/{vehicle}/pending", actor, query=query)

    def board(self, body: dict[str, Any], actor: str):
        return self._call("POST", "/api/gate/boardings", actor, body)

    def backfill(self, body: dict[str, Any], actor: str):
        return self._call("POST", "/api/gate/receipts/backfill", actor, body)

    def booth(self, **query: Any):
        return self._call("GET", "/api/gate/barrier/booth", query=query)

    def barrier(self, **query: Any):
        return self._call("GET", "/api/gate/barrier", query=query)

    def exit(self, body: dict[str, Any], actor: str):
        return self._call("POST", "/api/gate/exits", actor, body)

    def events(self):
        return self._call("GET", "/api/gate/events")


class DirectClient:
    """直接调用领域引擎，把 GateError 归一化成与 HTTP 相同的 (status, payload)。"""

    def __init__(self, path: Path | str | None = None) -> None:
        if path is None:
            path = Path(tempfile.mkdtemp(prefix="gate-verify-")) / "gate_desk.json"
        self.engine = GateDesk(path)

    def _wrap(self, fn, *args, **kwargs) -> tuple[int, dict[str, Any]]:
        try:
            return 200, fn(*args, **kwargs)
        except GateError as exc:
            return exc.status, {"detail": {"code": exc.code, "message": exc.message, **exc.details}}

    def reset(self):
        return self._wrap(self.engine.reset)

    def public_routes(self, actor: str | None = None):
        return 200, {"items": self.engine.public_routes()}

    def desk(self, actor: str):
        return self._wrap(self.engine.desk_snapshot, actor)

    def voucher(self, no: str, actor: str | None = None):
        return self._wrap(self.engine.voucher_detail, no, actor)

    def recall(self, driver: str, actor: str, reason: str = ""):
        return self._wrap(self.engine.recall_driver, actor, driver, reason)

    def handover(self, body: dict[str, Any], actor: str):
        return self._wrap(self.engine.handover, actor, body)

    def face_check(self, body: dict[str, Any], actor: str):
        return self._wrap(self.engine.record_face_check, actor, body)

    def claim(self, body: dict[str, Any], actor: str):
        return self._wrap(self.engine.create_claim, actor, body)

    def release(self, body: dict[str, Any], actor: str):
        return self._wrap(self.engine.issue_release, actor, body)

    def revoke(self, no: str, body: dict[str, Any], actor: str):
        return self._wrap(self.engine.revoke_release, actor, no, str(body.get("reason") or ""))

    def add_pending(self, body: dict[str, Any], actor: str):
        return self._wrap(self.engine.add_pending_member, actor, body)

    def pending(self, vehicle: str, actor: str, **query: Any):
        return self._wrap(self.engine.list_pending, vehicle, actor,
                          query.get("trip_no"), query.get("segment_id"))

    def board(self, body: dict[str, Any], actor: str):
        return self._wrap(self.engine.record_boarding, actor, body)

    def backfill(self, body: dict[str, Any], actor: str):
        return self._wrap(self.engine.submit_backfill, actor, body)

    def booth(self, **query: Any):
        return self._wrap(self.engine.booth_verdict, query.get("segment_id"),
                          query.get("booth_id"), query.get("guest_id"))

    def barrier(self, **query: Any):
        return self._wrap(self.engine.barrier_for_guest, query["vehicle_id"], query["guest_id"],
                          query.get("trip_no"), query.get("segment_id"))

    def exit(self, body: dict[str, Any], actor: str):
        return self._wrap(self.engine.record_exit, actor, body)

    def events(self):
        return 200, {"items": self.engine.list_events()}


# ---------------- 标准场景叙事（HTTP / 直跑共用） ----------------

def run_narrative(client: Any, report: CheckReport) -> dict[str, Any]:
    r = report
    verdict: dict[str, Any] = {"va": None, "vb": None}

    # ---- A. 公开线路与权限边界 ----
    routes = r.ok("A1 匿名可读取公开线路", client.public_routes())
    routes_text = json.dumps(routes, ensure_ascii=False)
    r.check("A1b 公开线路不含宾客姓名/联络内容",
            "13800006021" not in routes_text and G1 not in routes_text and "沈知夏" not in routes_text)
    pub = r.ok("A2 未分配司机丙可读取公开线路", client.public_routes(BING))
    r.check("A2b 公开线路含 HC-01 与岗亭站",
            any(t["trip_no"] == TRIP and any(s["segment_id"] == SEG2 for s in t["public_stops"])
                for t in pub.get("items", [])))

    r.denied("A3 未分配司机丙读取凭单宾客联络 → 403", client.voucher(VCH1, BING),
             status=403, code="CONTACT_FORBIDDEN")
    r.denied("A4 未分配司机丙标记宾客上车 → 403",
             client.board({"guest_id": G1, "trip_no": TRIP, "segment_id": SEG2,
                           "vehicle_id": VA, "source": "onsite"}, BING),
             status=403, code="BOARD_FORBIDDEN")
    r.denied("A5 丙读取甲已完成段凭单 → 403（无接乘关系）", client.voucher(VCH2, BING),
             status=403, code="CONTACT_FORBIDDEN")
    r.denied("A6 另一车次司机丁读取 HC-01 凭单 → 403", client.voucher(VCH1, DING),
             status=403, code="CONTACT_FORBIDDEN")
    r.denied("A7 未授权车辆司机丁替 HC-01 签领 → 403",
             client.claim({"voucher_no": VCH1, "vehicle_id": "V-C", "driver_id": DING}, DING),
             status=403, code="NOT_ACTIVE_SIGNER")

    desk_ding = r.ok("A8 丁的工作台快照可加载", client.desk(DING))
    vch1_snap = next((v for v in desk_ding.get("vouchers", []) if v["voucher_no"] == VCH1), {})
    r.check("A8b 快照对未授权身份裁剪联络内容", vch1_snap.get("guest", {}).get("contact") is None)

    # ---- B. 冲突识别、招回与当面交接 ----
    desk0 = r.ok("B0 接待员工作台初始快照", client.desk(RECV))
    conflict = next((c for c in desk0.get("conflicts", []) if c["segment_id"] == SEG2), None)
    r.check("B1 系统识别 SEG-02 两份司机安排冲突", conflict is not None,
            "ARR-02 甲/V-A(active) vs ARR-03 乙/V-B(standby)" if conflict else "未发现冲突")

    r.denied("B2 未招回甲即办理当面交接 → 409",
             client.handover({"trip_no": TRIP, "segment_id": SEG2, "from_driver_id": JIA,
                              "to_driver_id": YI, "to_vehicle_id": VB, "face_to_face": True}, RECV),
             status=409, code="FACE_TO_FACE_REQUIRED")

    rec = r.ok("B3 接待员招回司机甲", client.recall(JIA, RECV, "岗亭冲突，招回当面交接"))
    r.check("B3b 甲已标记到岗", rec.get("driver", {}).get("on_site") is True)

    ho = r.ok("B4 甲↔乙当面交接（仅未完成的 SEG-02）",
              client.handover({"trip_no": TRIP, "segment_id": SEG2, "from_driver_id": JIA,
                               "to_driver_id": YI, "to_vehicle_id": VB, "face_to_face": True,
                               "note": "甲离线但车在岗亭；当面核实后把酒店站未完成接乘交乙"}, RECV))
    transferred = ho.get("transferred", [])
    r.check("B4b 移交段恰为 SEG-02", [t["segment_id"] for t in transferred] == [SEG2])
    r.check("B4c 移交方向为 甲/V-A → 乙/V-B",
            transferred and transferred[0]["from_vehicle"] == VA
            and transferred[0]["to_vehicle"] == VB and transferred[0]["to_driver"] == YI)

    desk1 = r.ok("B5 交接后工作台快照", client.desk(RECV))
    seg2 = next(s for t in desk1["trips"] if t["trip_no"] == TRIP
                for s in t["segments"] if s["segment_id"] == SEG2)
    arr_status = {a["id"]: a["status"] for a in seg2["arrangements"]}
    r.check("B5b 旧安排 ARR-02(甲/V-A) 已被取代", arr_status.get("ARR-02") == "superseded", str(arr_status))
    r.check("B5c 代班安排 ARR-03(乙/V-B) 生效", arr_status.get("ARR-03") == "active", str(arr_status))

    seg1 = next(s for t in desk1["trips"] if t["trip_no"] == TRIP
                for s in t["segments"] if s["segment_id"] == SEG1)
    arr1 = next(a for a in seg1["arrangements"] if a["id"] == "ARR-01")
    r.check("B6 已完成段 ARR-01 保留实际车辆/司机（甲/V-A，completed）",
            arr1["status"] == "completed" and arr1["driver_id"] == JIA and arr1["vehicle_id"] == VA)

    r.denied("B7 尝试把已完成的 SEG-01 换班 → 409",
             client.handover({"trip_no": TRIP, "segment_id": SEG1, "from_driver_id": JIA,
                              "to_driver_id": YI, "to_vehicle_id": VB}, RECV),
             status=409, code="SEGMENT_COMPLETED")

    hist = r.ok("B8 历史凭单 VCH-002 详情（接待员）", client.voucher(VCH2, RECV))
    r.check("B8b 历史签领仍是 甲/V-A",
            hist.get("claim", {}).get("driver_id") == JIA and hist.get("claim", {}).get("vehicle_id") == VA)
    r.check("B8c 历史放行仍是 PASS-...-001 / 甲/V-A",
            hist.get("release", {}).get("release_no") == PASS_HISTORY
            and hist.get("release", {}).get("vehicle_id") == VA)
    hist_jia = r.ok("B9 甲仍可读自己完成段的凭单", client.voucher(VCH2, JIA))
    r.check("B9b 甲读到历史宾客联络", hist_jia.get("guest", {}).get("contact") == "13800006022")

    pend_va_before = r.ok("B10 交接后甲车待接名单（SEG-02）", client.pending(VA, RECV, trip_no=TRIP, segment_id=SEG2))
    r.check("B10b 原 G1/G3 名单项已随移交转出",
            all(m["guest_id"] not in (G1, G3) or m["status"] != "pending" for m in pend_va_before["members"]))
    pend_vb = r.ok("B11 乙车待接名单已承接 G1/G3", client.pending(VB, RECV, trip_no=TRIP, segment_id=SEG2))
    r.check("B11b 乙车名单含沈知夏", any(m["guest_id"] == G1 for m in pend_vb["members"]))

    # ---- C. 当面核实 → 签领 → 一次放行 ----
    fc = r.ok("C1 接待员当面核实：沈知夏未登车",
              client.face_check({"voucher_no": VCH1, "observed_aboard": False,
                                 "note": "当面核对宾客未上甲/乙任一车"}, RECV))
    r.check("C1b 核实记录 aboard=False", fc.get("face_check", {}).get("aboard") is False)

    clm = r.ok("C2 门岗凭单签领认领 G1 → 乙车/乙",
               client.claim({"voucher_no": VCH1, "vehicle_id": VB, "driver_id": YI,
                             "note": "凭接乘任务凭单认领：本站实际交到乙车的宾客"}, RECV))
    r.check("C2b 认领绑定 VB/yi",
            clm.get("claim", {}).get("vehicle_id") == VB and clm["claim"]["driver_id"] == YI)
    r.check("C2c 凭单状态转为已签领", clm.get("voucher", {}).get("status") == "已签领")

    r.denied("C3 同一凭单再认领给甲车 → 409 CLAIM_EXISTS",
             client.claim({"voucher_no": VCH1, "vehicle_id": VA, "driver_id": JIA}, RECV),
             status=409, code="CLAIM_EXISTS")
    r.denied("C4 G3 凭单若按旧安排认领到甲/V-A → 409 ARRANGEMENT_MISMATCH",
             client.claim({"voucher_no": VCH3, "vehicle_id": VA, "driver_id": JIA}, RECV),
             status=409, code="ARRANGEMENT_MISMATCH")
    clm3 = r.ok("C5 G3 凭单正确签领 → 乙车/乙",
                client.claim({"voucher_no": VCH3, "vehicle_id": VB, "driver_id": YI}, RECV))
    r.check("C5b G3 认领成功", clm3.get("claim", {}).get("vehicle_id") == VB)

    rel = r.ok("C6 接待员凭凭单签发唯一一次放行", client.release({"voucher_no": VCH1,
               "note": "当面核实未登车后凭代班签领办理出闸"}, RECV))
    release = rel.get("release", {})
    verdict["release_no"] = release.get("release_no")
    r.check("C6b 放行单号 PASS-20261202-002 且签发车为乙车",
            release.get("release_no") == PASS_NEW and release.get("vehicle_id") == VB
            and release.get("driver_id") == YI, str(release))

    r.denied("C7 同一凭单第二次放行 → 409 RELEASE_EXISTS（只发一次）",
             client.release({"voucher_no": VCH1}, RECV), status=409, code="RELEASE_EXISTS")
    r.denied("C8 未分配司机丙办理放行 → 403", client.release({"voucher_no": VCH1}, BING),
             status=403, code="STAFF_REQUIRED")
    r.denied("C9 丁尝试撤销前台放行 → 403",
             client.revoke(PASS_NEW, {"reason": "越权"}, DING), status=403,
             code="FORBIDDEN_RELEASE_MUTATION")
    r.denied("C10 丙尝试撤销前台放行 → 403",
             client.revoke(PASS_NEW, {"reason": "越权"}, BING), status=403,
             code="FORBIDDEN_RELEASE_MUTATION")
    r.denied("C11 甲（旧安排司机）尝试撤销新放行 → 403",
             client.revoke(PASS_NEW, {"reason": "我才是原司机"}, JIA), status=403,
             code="FORBIDDEN_RELEASE_MUTATION")
    rel_after = r.ok("C12 放行仍有效（接待员视角裁决）", client.barrier(
        vehicle_id=VB, guest_id=G1, trip_no=TRIP, segment_id=SEG2))
    r.check("C12b 乙车放行凭据未被改动", rel_after.get("can_exit") is True
            and rel_after.get("release_no") == PASS_NEW)

    r.denied("C13 丙再读 VCH1 联络 → 403", client.voucher(VCH1, BING),
             status=403, code="CONTACT_FORBIDDEN")
    yi_v = r.ok("C14 实际签领人乙可读凭单与联络", client.voucher(VCH1, YI))
    r.check("C14b 乙读到沈知夏联络", yi_v.get("guest", {}).get("contact") == "13800006021")
    r.denied("C15 交接后甲读 VCH1 → 403（权限按该站实际签领人）",
             client.voucher(VCH1, JIA), status=403, code="CONTACT_FORBIDDEN")

    # ---- D. 名册交乘唯一性：另一辆车待接名单 ----
    r.denied("D1 已交乘的 G1 加入甲车待接名单 → 409 GUEST_ALREADY_HANDED",
             client.add_pending({"vehicle_id": VA, "guest_id": G1, "trip_no": TRIP,
                                 "segment_id": SEG2}, RECV),
             status=409, code="GUEST_ALREADY_HANDED")
    pm_vb = r.ok("D2 G1 加入乙车名单幂等（交接时已迁入）",
                 client.add_pending({"vehicle_id": VB, "guest_id": G1, "trip_no": TRIP,
                                     "segment_id": SEG2}, RECV))
    r.check("D2b 幂等返回不重复建项", pm_vb.get("replayed") is True)
    pend_va2 = r.ok("D3 甲车当前有效待接名单不含 G1",
                    client.pending(VA, RECV, trip_no=TRIP, segment_id=SEG2))
    r.check("D3b 甲车名单无沈知夏", all(m["guest_id"] != G1 for m in pend_va2.get("members", [])))
    pend_vb2 = r.ok("D4 乙车名单含已签领的 G1/G3",
                    client.pending(VB, RECV, trip_no=TRIP, segment_id=SEG2))
    g1_pm = next((m for m in pend_vb2["members"] if m["guest_id"] == G1), None)
    r.check("D4b G1 在乙车名单且状态 claimed", g1_pm is not None and g1_pm["status"] == "claimed")

    # ---- E. 登车一次性与座位 ----
    b1 = r.ok("E1 乙（实际签领人）登记 G1 登乙车",
              client.board({"guest_id": G1, "trip_no": TRIP, "segment_id": SEG2,
                            "vehicle_id": VB, "driver_id": YI, "seat_no": "2A",
                            "idempotency_key": "onsite-G1-SEG2-VB", "source": "onsite"}, YI))
    r.check("E1b 登车确认", b1.get("decision") == "confirmed" and b1.get("boarding", {}).get("id"))
    brd_g1 = b1.get("boarding", {})
    b1_replay = r.ok("E2 同一登车幂等重放",
                     client.board({"guest_id": G1, "trip_no": TRIP, "segment_id": SEG2,
                                   "vehicle_id": VB, "seat_no": "2A",
                                   "idempotency_key": "onsite-G1-SEG2-VB", "source": "onsite"}, YI))
    r.check("E2b 重放返回同一记录且不新增", b1_replay.get("replayed") is True
            and b1_replay.get("boarding", {}).get("id") == brd_g1.get("id"))
    b3 = r.ok("E3 G3 登记登乙车（同车第二位）",
              client.board({"guest_id": G3, "trip_no": TRIP, "segment_id": SEG2,
                            "vehicle_id": VB, "driver_id": YI, "seat_no": "2B",
                            "idempotency_key": "onsite-G3-SEG2-VB", "source": "onsite"}, YI))
    r.check("E3b G3 登车确认", b3.get("decision") == "confirmed")
    r.denied("E4 甲以现场方式标记 G1 登甲车 → 403（已非该站签领人）",
             client.board({"guest_id": G1, "trip_no": TRIP, "segment_id": SEG2,
                           "vehicle_id": VA, "driver_id": JIA, "source": "onsite"}, JIA),
             status=403, code="BOARD_FORBIDDEN")

    # ---- F. 甲补传旧回执（题眼） ----
    old_body = {
        "receipt_no": OLD_RECEIPT_NO, "guest_id": G1, "trip_no": TRIP, "segment_id": SEG2,
        "vehicle_id": VA, "driver_id": JIA, "source": "old_receipt",
        "reported_at": "2026-12-02T09:12:00+08:00",
        "idempotency_key": "old-rcp-jia-001",
        "note": "甲离线期间生成的旧登车回执，恢复连通后补传",
    }
    bf = r.ok("F1 系统接收到甲补传的旧回执（投递成功）", client.backfill(old_body, JIA))
    codes = set(bf.get("reason_codes", []))
    r.check("F2 旧回执裁决为 rejected", bf.get("decision") == "rejected", bf.get("message", ""))
    r.check("F3 拒收原因含 重复登车/车辆不符/放行车辆不符/陈旧回执",
            {"DUPLICATE_BOARDING", "VEHICLE_MISMATCH", "RELEASE_VEHICLE_MISMATCH",
             "STALE_OLD_RECEIPT"}.issubset(codes), str(sorted(codes)))
    old_brd_id = bf.get("boarding", {}).get("id")

    desk_f = r.ok("F4 回执到达后的工作台状态", client.desk(RECV))
    # 登车记录挂在凭单视图下，用它核对唯一性与座位归属
    vch1_after = next(v for v in desk_f["vouchers"] if v["voucher_no"] == VCH1)
    g1_boardings = [b for b in vch1_after.get("boardings", [])
                    if b["guest_id"] == G1 and b["segment_id"] == SEG2]
    confirmed_g1 = [b for b in g1_boardings if b["status"] == "confirmed"]
    r.check("F5 同宾客同段确认登车仍只有 1 条且在乙车",
            len(confirmed_g1) == 1 and confirmed_g1[0]["vehicle_id"] == VB
            and confirmed_g1[0]["id"] == brd_g1.get("id"),
            f"confirmed={[(b['id'], b['vehicle_id']) for b in confirmed_g1]}")
    va_seg_boardings = [b for b in g1_boardings if b["vehicle_id"] == VA and b["status"] == "confirmed"]
    r.check("F6 甲车未因旧回执多占座位（G1 在 V-A 确认登车数=0）", len(va_seg_boardings) == 0)

    bf_replay = r.ok("F7 同一旧回执幂等重传", client.backfill(old_body, JIA))
    r.check("F8 重传原样返回拒收记录、不产生新裁决",
            bf_replay.get("replayed") is True
            and bf_replay.get("boarding", {}).get("id") == old_brd_id)
    retry_body = dict(old_body, idempotency_key="old-rcp-jia-001-retry",
                     receipt_no="OLD-RCP-JIA-20261202-001-R2")
    bf2 = r.ok("F9 甲换键再次补传 → 仍被拒收", client.backfill(retry_body, JIA))
    desk_retry = r.ok("F9b 再次补传后工作台状态可查", client.desk(RECV))
    confirmed_after_retry = len([
        b for v in desk_retry.get("vouchers", []) if v["voucher_no"] == VCH1
        for b in v.get("boardings", []) if b["status"] == "confirmed"
    ])
    r.check("F10 第二次补传仍 rejected 且未新增确认登车（仍只有乙车那 1 条）",
            bf2.get("decision") == "rejected" and confirmed_after_retry == 1,
            f"confirmed={confirmed_after_retry}")

    # ---- G. 道闸裁决与出闸 ----
    booth = r.ok("G1 岗亭双车裁决汇总（G1）", client.booth(segment_id=SEG2, guest_id=G1))
    guest_report = next((g for g in booth.get("guests", []) if g["guest_id"] == G1), {})
    for veh in guest_report.get("vehicles", []):
        if veh["vehicle_id"] == VA:
            verdict["va"] = veh
        elif veh["vehicle_id"] == VB:
            verdict["vb"] = veh
    r.check("G2 甲车 V-A 裁决不可出闸",
            verdict["va"] is not None and verdict["va"].get("can_exit") is False
            and verdict["va"].get("code") == "RELEASE_OTHER_VEHICLE"
            and verdict["va"].get("bound_release_no") == PASS_NEW,
            str(verdict["va"]))
    r.check("G3 乙车 V-B 裁决可出闸",
            verdict["vb"] is not None and verdict["vb"].get("can_exit") is True
            and verdict["vb"].get("code") == "RELEASE_VALID"
            and verdict["vb"].get("release_no") == PASS_NEW,
            str(verdict["vb"]))

    bar_va = r.ok("G4 单车裁决接口复核 V-A", client.barrier(
        vehicle_id=VA, guest_id=G1, trip_no=TRIP, segment_id=SEG2))
    r.check("G4b V-A can_exit=false", bar_va.get("can_exit") is False)
    bar_vb = r.ok("G5 单车裁决接口复核 V-B", client.barrier(
        vehicle_id=VB, guest_id=G1, trip_no=TRIP, segment_id=SEG2))
    r.check("G5b V-B can_exit=true", bar_vb.get("can_exit") is True)

    exit_va = client.exit({"vehicle_id": VA, "guest_id": G1, "trip_no": TRIP, "segment_id": SEG2}, GATE)
    r.denied("G6 道闸对甲车载 G1 的出闸请求 → 409 BARRIER_DENIED（禁止未签放行车载人离场）",
             exit_va, status=409, code="BARRIER_DENIED")
    exit_vb = r.ok("G7 道闸对乙车凭 PASS-002 抬杆放行",
                   client.exit({"voucher_no": VCH1}, GATE))
    r.check("G7b 乙车出闸登记成功且关联放行单",
            exit_vb.get("exit", {}).get("release_no") == PASS_NEW)
    vch1_final = r.ok("G8 凭单最终状态=已出闸", client.voucher(VCH1, RECV))
    r.check("G8b VCH1 状态已出闸，实际人车=乙/乙车",
            vch1_final.get("status") == "已出闸"
            and vch1_final.get("release", {}).get("vehicle_id") == VB)

    events = r.ok("G9 审计事件流可查", client.events())
    etypes = [e.get("type") for e in events.get("items", [])]
    r.check("G9b 事件流包含道闸拦截与抬杆记录",
            "barrier_denied" in etypes and "barrier_raised" in etypes
            and "boarding_rejected" in etypes and "driver_handover" in etypes)

    # ---- H. 最终结论：另一方向是否还能办理这个人 ----
    d1_code = next((code for name, _st, code in r.denials if name.startswith("D1")), None)
    r.check("H1 另一方向（甲车侧）办理 G1 的全部通道均被拒绝",
            d1_code == "GUEST_ALREADY_HANDED" and verdict["va"] and not verdict["va"]["can_exit"],
            "签领(C3)/重复放行(C7)/待接名单(D1)/旧回执(F2)/现场登车(E4)/出闸(G6)/读联络(C15) 全部拒绝")
    r.check("H2 唯一可出闸车辆=乙车 沪B·YB002（实际签领人司机乙）",
            verdict["vb"] and verdict["vb"]["can_exit"]
            and verdict["vb"].get("driver_name") == "司机乙"
            and verdict["vb"].get("plate") == "沪B·YB002")
    return verdict


def run_edge_checks(report: CheckReport) -> None:
    """进程内补充规则边界：座位容量、重复登车、完成段不可换班。"""
    r = report
    desk = GateDesk(Path(tempfile.mkdtemp(prefix="gate-edge-")) / "edge.json")
    desk.recall_driver("recv-01", JIA, "edge")
    desk.handover("recv-01", {"trip_no": TRIP, "segment_id": SEG2, "from_driver_id": JIA,
                               "to_driver_id": YI, "to_vehicle_id": VB, "face_to_face": True})
    desk.record_face_check("recv-01", {"voucher_no": VCH1, "observed_aboard": False})
    desk.create_claim("recv-01", {"voucher_no": VCH1, "vehicle_id": VB, "driver_id": YI})
    desk.issue_release("recv-01", {"voucher_no": VCH1})

    for i in range(1, 6):
        desk.state["guests"][f"G-T{i}"] = {
            "guest_id": f"G-T{i}", "name": f"占位客{i}", "relation": "测试",
            "contact": f"1390000000{i}", "roster_status": "待接乘",
        }
    results = []
    for i in range(1, 5):  # V-B 核定客座 4
        out = desk.record_boarding(YI, {"guest_id": f"G-T{i}", "trip_no": TRIP,
                                        "segment_id": SEG2, "vehicle_id": VB,
                                        "driver_id": YI, "idempotency_key": f"edge-t{i}"})
        results.append(out["decision"])
    overflow = desk.record_boarding(YI, {"guest_id": "G-T5", "trip_no": TRIP,
                                          "segment_id": SEG2, "vehicle_id": VB,
                                          "driver_id": YI, "idempotency_key": "edge-t5"})
    r.check("E-EDGE1 乙车 4 个座位可正常确认 4 人", results == ["confirmed"] * 4, str(results))
    r.check("E-EDGE2 第 5 人离线/现场登车触发 SEAT_CAPACITY_EXCEEDED",
            overflow["decision"] == "rejected" and "SEAT_CAPACITY_EXCEEDED" in overflow["reason_codes"],
            str(overflow.get("reason_codes")))
    dup = desk.record_boarding(YI, {"guest_id": "G-T1", "trip_no": TRIP, "segment_id": SEG2,
                                   "vehicle_id": VB, "driver_id": YI,
                                   "idempotency_key": "edge-t1-again"})
    r.check("E-EDGE3 同宾客同段换键再记登车 → DUPLICATE_BOARDING",
            dup["decision"] == "rejected" and "DUPLICATE_BOARDING" in dup["reason_codes"])
    try:
        desk.handover("recv-01", {"trip_no": TRIP, "segment_id": SEG1, "from_driver_id": JIA,
                                   "to_driver_id": YI, "to_vehicle_id": VB})
        r.check("B-EDGE1 已完成段换班被拒", False, "未抛出 GateError")
    except GateError as exc:
        r.check("B-EDGE1 已完成段换班被拒 SEGMENT_COMPLETED", exc.code == "SEGMENT_COMPLETED", exc.code)


def write_report(report: CheckReport, mode_label: str, verdict: dict[str, Any] | None) -> Path:
    runtime_dir = BACKEND_DIR / "runtime"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    path = runtime_dir / "gate_scenario_report.md"
    va = (verdict or {}).get("va") or {}
    vb = (verdict or {}).get("vb") or {}
    lines = [
        "# 门岗代班签领场景复验报告",
        "",
        f"- 执行方式：{mode_label}",
        f"- 断言通过：{report.passed}，失败：{report.failed}",
        "",
        "## 场景结论（题眼）",
        "",
        f"1. **真正可出闸的车：{vb.get('plate', '沪B·YB002')}（{vb.get('driver_name') or '司机乙'}）**——"
        f"持有效放行 `{vb.get('release_no', PASS_NEW)}`，道闸裁决 `{vb.get('code', 'RELEASE_VALID')}`。",
        f"2. **另一辆同岗亭车：{va.get('plate', '沪A·JA001')}（{va.get('driver_name') or '司机甲'}，离线旧安排）不可出闸**——"
        f"裁决 `{va.get('code', 'RELEASE_OTHER_VEHICLE')}`；甲补传的旧回执因陈旧/重复/车辆不符被拒收，"
        "未增加座位、未改写放行。",
        "3. **另一方向（甲车侧）不能再办理沈知夏**：签领认领、重复放行、加入待接名单、"
        "登车标记、旧回执补报、道闸出闸、读取联络，七条通道全部被规则拒绝。",
        "",
        "## 逐条断言",
        "",
        *report.lines,
        "",
    ]
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def main() -> int:
    parser = argparse.ArgumentParser(description="门岗签领放行场景复验")
    parser.add_argument("--http", metavar="BASE_URL",
                        help="对运行中的 FastAPI 地址再跑一遍同一叙事，如 http://127.0.0.1:8000")
    parser.add_argument("--no-direct", action="store_true",
                        help="跳过进程内领域直跑（仅在 --http 时有效）")
    args = parser.parse_args()

    overall_failed = 0
    verdict = None

    if not args.no_direct:
        direct_report = CheckReport("direct")
        print("\n" + "=" * 78)
        print("【1/2】进程内领域直跑标准场景（无需启动服务）")
        print("=" * 78)
        verdict = run_narrative(DirectClient(), direct_report)
        run_edge_checks(direct_report)
        print("\n".join(direct_report.lines))
        print(f"\n[direct] 通过 {direct_report.passed} / 失败 {direct_report.failed}")
        report_path = write_report(direct_report, "进程内领域直跑", verdict)
        print(f"报告已写入：{report_path}")
        overall_failed += direct_report.failed

    if args.http:
        http_report = CheckReport("http")
        print("\n" + "=" * 78)
        print(f"【2/2】HTTP 端到端场景：{args.http}")
        print("=" * 78)
        client = HttpClient(args.http)
        st, data = client.reset()
        print(f"重置场景：HTTP {st} {data.get('message', '')}")
        verdict_http = run_narrative(client, http_report)
        print("\n".join(http_report.lines))
        print(f"\n[http] 通过 {http_report.passed} / 失败 {http_report.failed}")
        http_path = write_report(http_report, f"HTTP 端到端（{args.http}）", verdict_http)
        print(f"报告已写入：{http_path}")
        overall_failed += http_report.failed
        verdict = verdict_http or verdict

    print("\n" + "=" * 78)
    print("最终裁决")
    print("=" * 78)
    if verdict:
        va, vb = verdict.get("va") or {}, verdict.get("vb") or {}
        print(f"  可出闸 → {vb.get('plate')}（{vb.get('driver_name')}）放行单 {vb.get('release_no')}")
        print(f"  禁出闸 → {va.get('plate')}（司机甲）裁决 {va.get('code')}")
        print("  另一方向办理该宾客 → 全部通道拒绝（不能办理）")
    print(f"\n总计失败断言：{overall_failed}")
    return 1 if overall_failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
