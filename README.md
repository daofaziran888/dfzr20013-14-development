# 婚庆策划执行平台

策划师、新人、供应商三方协作完成婚礼方案的提案设计、预算审核、流程编排和现场执行调度，确保每个环节按时落地。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/views/GateDeskView.vue       门岗签领放行操作台（路由 /gate-desk）
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/routers/gate.py      门岗签领放行专项接口（/api/gate，先于通用路由注册）
│   ├── app/gate/domain.py       代班签领/身份权限/登车幂等/座位/道闸裁决引擎
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   ├── app/store.py          内存数据仓库与示例数据
│   └── scripts/verify_gate_scenario.py  题眼场景端到端复验（进程内 + HTTP）
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 婚礼方案 | `proposal` | 方案书 | 婚礼主题、场地类型、宾客规模 |
| 场地面审 | `venue` | 场地记录 | 场地名称、可用档期、容纳人数 |
| 供应商报价 | `vendor_quote` | 报价单 | 供应商名称、服务品类、单价明细 |
| 流程彩排 | `runway` | 彩排记录 | 彩排日期、参与人员、环节时长 |
| 费用管控 | `cost_control` | 支出记录 | 费用项目、预算额度、实际支出 |
| 宾客名册 | `guest_list` | 宾客信息 | 宾客姓名、关系分类、席位安排 |
| 仪式流程 | `ceremony_flow` | 流程环节 | 环节名称、预定时间、负责人选 |
| 餐饮桌次 | `catering` | 宴席方案 | 菜单套餐、桌数安排、忌口清单 |
| 布置工程 | `decoration` | 布置方案 | 设计效果、材料清单、搭建日期 |
| 礼服试穿 | `dress_fitting` | 试穿记录 | 礼服款式、尺码修改、试穿日期 |
| 妆发造型 | `makeup` | 造型方案 | 化妆师、发型设计、试妆日期 |
| 摄影录像 | `photo_video` | 拍摄计划 | 摄影师、拍摄清单、取景地点 |
| 演出节目 | `entertainment` | 节目单 | 节目类型、表演时长、演员名单 |
| 婚车调度 | `transport` | 车辆安排 | 车辆型号、司机安排、接送路线 |
| 应急预案 | `emergency` | 应急方案 | 风险场景、备选方案、联系人 |
| 排期统筹 | `rehearsal_schedule` | 时间节点 | 任务名称、开始时间、截止时间 |
| 合同管理 | `contract` | 服务合同 | 签约方、服务内容、合同金额 |
| 善后收尾 | `post_wedding` | 收尾记录 | 归还事项、结算金额、完成日期 |

## 门岗代班签领与出闸放行（专项工作流）

针对“酒店门岗只有接送名单、婚车中途换人没有单独出闸凭据”的问题，在通用 18 模块之外
新增独立专项子系统：`backend/app/gate/domain.py`（领域引擎 + JSON 状态持久化，
默认 `backend/runtime/gate_desk.json`，可用 `GATE_DB` 覆盖）与
`backend/app/routers/gate.py`（`/api/gate` HTTP 接口），前端入口为左侧导航
“门岗签领放行”（`/gate-desk`，`GateDeskView.vue`，含身份切换、岗亭双车裁决、
凭单台账、流程操作台与“一键演练完整验收场景”）。

### 角色与身份

请求头 `X-Actor-Id` 标识身份：`recv-01` 宾客名册接待员、`gate-01` 道闸员、
`jia` 司机甲（原派、App 离线、车停 B-01）、`yi` 司机乙（代班、已到岗）、
`bing` 未分配司机丙、`ding` 另一车次 HC-02 司机丁、`anon` 匿名。

### 规则落点

| 任务要求 | 实现位置与约束 |
| --- | --- |
| 门岗凭接乘任务凭单认领本站实际交到哪辆车 | `POST /api/gate/claims`：签领必须匹配该车次/该站**当前有效安排**（车次 + 实际签领人），凭单与车辆/司机绑定 |
| 接乘权限按车次和该站实际签领人控制 | `_can_read_voucher` / `create_claim`：接待员/门岗全量；司机仅能读/签本人当前有效段或本人实际签领/完成段；未授权返回 403 `CONTACT_FORBIDDEN` / `NOT_ACTIVE_SIGNER` |
| 未授权车辆只能看公共线路 | `GET /api/gate/routes/public` 仅返回线路/站点/时刻，绝无宾客姓名联络；`GET /api/gate/desk` 对越权身份裁剪 `contact` |
| 不能改动前台已签出的放行 | `POST /api/gate/releases/{no}/revoke` 仅接待员/门岗；司机/未授权身份 403 `FORBIDDEN_RELEASE_MUTATION` |
| 当面核实未登车 + 道闸禁止无放行车载人 | `POST /api/gate/face-checks` 留痕；`GET /api/gate/barrier`、`/barrier/booth` 输出裁决；`POST /api/gate/exits` 无有效放行时 409 `BARRIER_DENIED` 并写拦截事件 |
| 招回甲当面交接、两份安排冲突 | `POST /api/gate/drivers/{id}/recall`、`POST /api/gate/handovers`；未招回即交接 409 `FACE_TO_FACE_REQUIRED`；冲突在 `/desk.conflicts` 显式上报 |
| 已完成接送保留实际人车，换班只交未完成段 | 交接只处理 `待接乘` 段；已完成段 409 `SEGMENT_COMPLETED`；种子 SEG-01 的 CLM-001/PASS-…-001/BRD-001 永久保留甲与 V-A |
| 同宾客同段只记一次登车、离线补报不多占座位 | 登车/回执按 `(车次,段,宾客)` 唯一确认；`idempotency_key` 重放不新增；车辆座位容量校验 `SEAT_CAPACITY_EXCEEDED`；被拒收记录不计占用 |
| 名册已交乘宾客不能进另一辆车待接名单 | `POST /api/gate/pending-members`：已存在签领/有效放行/确认登车且绑定异车时 409 `GUEST_ALREADY_HANDED`；同车重复提交幂等 |
| 甲补传旧回执不得推翻现场结论 | `POST /api/gate/receipts/backfill` 照常接收，但裁决为 `rejected`，原因码含 `DUPLICATE_BOARDING/VEHICLE_MISMATCH/RELEASE_VEHICLE_MISMATCH/STALE_OLD_RECEIPT`，不增座位、不改放行 |
| 一次放行 | `POST /api/gate/releases` 要求先有签领与当面核实；同一凭单第二次签发 409 `RELEASE_EXISTS` |

### 题眼验收场景与结论

种子数据即任务最后一段：HC-01 / SEG-02（馨园酒店东门岗亭 B-01），
沈知夏（G-001，凭单 VCH-20261202-001）；甲车 V-A 沪A·JA001 + 司机甲（离线），
乙车 V-B 沪B·YB002 + 司机乙（到岗等候），两份安排冲突。

复验脚本 `/workspace/backend/scripts/verify_gate_scenario.py` 完整执行
“权限探针 → 冲突识别 → 招回/当面交接（仅移交未完成段）→ 当面核实未登车 →
签领至乙车 → 只发一次放行 PASS-20261202-002 → 甲补传旧回执被拒收 →
双车道闸裁决 → 甲车出闸拦截 / 乙车抬杆 → 另一方向七通道全部拒绝”，
共 100+ 断言：

```bash
cd backend
.venv/bin/python scripts/verify_gate_scenario.py                      # 进程内直跑领域
.venv/bin/python scripts/verify_gate_scenario.py --http http://127.0.0.1:8000  # 对运行中的服务跑同一套
```

最近一次运行结果：进程内 100/100、HTTP 96/96 全部通过，报告见
`backend/runtime/gate_scenario_report.md`。最终裁决：

- **真正可出闸：乙车 沪B·YB002（司机乙，该站实际签领人），持 PASS-20261202-002，`RELEASE_VALID`；**
- **甲车 沪A·JA001（司机甲，离线旧安排）不可出闸，裁决 `RELEASE_OTHER_VEHICLE`，道闸拦截；**
- **另一方向（甲车侧）不能再办理沈知夏**：改认签领、重复放行、加入甲车待接名单、
  现场/离线登车、旧回执补传、道闸出闸、读取宾客联络七条通道全部被拒。

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。
