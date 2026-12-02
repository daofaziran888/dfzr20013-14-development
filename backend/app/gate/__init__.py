"""酒店门岗 · 司机代班签领与出闸放行领域。

业务背景见任务说明：门岗凭《接乘任务凭单》认领“这一站实际交到哪辆车上的宾客”，
接乘权限按车次 + 该站实际签领人控制；同一宾客同一接乘段只允许一次登车；
换班只移交尚未完成的接乘；已交乘宾客不得进入另一辆车的待接名单；
迟到的离线旧回执不得推翻当面核实与前台已签出的放行。
"""
from __future__ import annotations

from app.gate.domain import GateDesk, GateError, seed_state

__all__ = ["GateDesk", "GateError", "seed_state"]
