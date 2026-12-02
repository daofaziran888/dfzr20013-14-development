<template>
  <section class="page gate-page" data-testid="gate-desk">
    <header class="page-head">
      <div>
        <h2>门岗签领放行</h2>
        <p class="page-desc">
          司机代班签领 · 门岗凭《接乘任务凭单》认领本站实际交乘车辆 ·
          接乘权限按车次与该站实际签领人控制 · 道闸只认有效放行
        </p>
      </div>
      <div class="page-actions gate-head-actions">
        <label class="actor-pick">
          <span>当前身份（X-Actor-Id）</span>
          <select v-model="actor" data-testid="actor-select" @change="loadAll">
            <option v-for="item in GATE_ACTORS" :key="item.id" :value="item.id">{{ item.label }}</option>
          </select>
        </label>
        <button class="btn" type="button" data-testid="refresh-desk" @click="loadAll">刷新工作台</button>
        <button class="btn primary" type="button" data-testid="reset-scenario" @click="resetScenario">
          重置标准场景
        </button>
      </div>
    </header>

    <div class="verdict-banner" :class="bannerClass" data-testid="verdict-banner">
      <template v-if="vbDecision">
        <strong>{{ bannerTitle }}</strong>
        <span>{{ bannerText }}</span>
      </template>
      <span v-else>正在读取岗亭裁决…</span>
    </div>

    <div class="stat-row">
      <article class="stat-card">
        <span class="stat-label">未结清司机安排冲突</span>
        <strong class="stat-value" :class="{ 'text-danger': conflictCount > 0 }">{{ conflictCount }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">有效放行单</span>
        <strong class="stat-value">{{ validReleaseCount }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">B-01 可出闸车辆</span>
        <strong class="stat-value text-ok">{{ allowCount }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">B-01 道闸拦截车辆</span>
        <strong class="stat-value text-danger">{{ denyCount }}</strong>
      </article>
    </div>

    <div class="gate-grid">
      <article class="panel">
        <div class="panel-head">
          <h3>同一岗亭双车裁决 · 沈知夏（G-001 / HC-01 / SEG-02）</h3>
          <button class="btn ghost small" type="button" @click="refreshVerdict">重新裁决</button>
        </div>
        <div class="car-cards">
          <div
            v-for="car in boothVehicles"
            :key="car.vehicle_id"
            class="car-card"
            :class="car.can_exit ? 'is-allow' : 'is-deny'"
            :data-testid="`car-${car.vehicle_id}`"
            :data-can-exit="String(car.can_exit)"
          >
            <div class="car-title-row">
              <strong class="car-plate">{{ car.plate }}</strong>
              <span class="badge" :class="car.can_exit ? 'badge-ok' : 'badge-deny'">
                {{ car.can_exit ? '真正可出闸' : '道闸禁止' }}
              </span>
            </div>
            <div class="car-meta">
              {{ car.vehicle_id }}｜司机：{{ car.driver_name ?? '该站无有效签领人' }}｜裁决码 {{ car.code }}
            </div>
            <p class="car-message">{{ car.message }}</p>
            <div class="car-actions">
              <button
                class="btn primary"
                type="button"
                :data-testid="`exit-${car.vehicle_id}`"
                :disabled="busy"
                @click="exitCar(car)"
              >
                {{ car.can_exit ? '登记道闸抬杆出闸' : '尝试出闸（应被拦截）' }}
              </button>
            </div>
          </div>
        </div>
        <div class="panel-actions">
          <button class="btn" type="button" data-testid="simulate-old-receipt" :disabled="busy" @click="simulateOldReceipt">
            收到甲补传的旧回执
          </button>
          <button class="btn primary" type="button" data-testid="run-drill" :disabled="drilling" @click="runFullDrill">
            {{ drilling ? '演练中…' : '一键演练完整验收场景' }}
          </button>
        </div>
        <p v-if="actionMessage" class="action-msg" :class="actionOk ? 'msg-ok' : 'msg-err'" data-testid="action-message">
          {{ actionMessage }}
        </p>
      </article>

      <article class="panel">
        <h3>公开线路（未分配 / 未授权身份仅可见这些）</h3>
        <div class="table-scroll">
          <table class="data-table compact">
            <thead>
              <tr><th>车次</th><th>线路</th><th>站点（时刻）</th></tr>
            </thead>
            <tbody>
              <tr v-for="route in routes" :key="route.trip_no" :data-testid="`route-${route.trip_no}`">
                <td>{{ route.trip_no }}</td>
                <td>{{ route.route_name }}</td>
                <td>
                  <span v-for="stop in route.public_stops" :key="stop.segment_id" class="stop-chip">
                    {{ stop.seq }}. {{ stop.name }}（{{ stop.planned_time }}）
                  </span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <p class="hint">公开线路不含宾客姓名、联络方式与签领记录；以「司机丙 / 司机丁 / 匿名」身份切换后，凭单详情与登车操作均会被后端拒绝。</p>
      </article>
    </div>

    <article class="panel">
      <h3>接乘任务凭单 · 代班签领 · 前台放行</h3>
      <div class="table-scroll">
        <table class="data-table" data-testid="voucher-table">
          <thead>
            <tr>
              <th>凭单号</th><th>车次/接乘段</th><th>宾客</th><th>联络（按权限）</th>
              <th>凭单状态</th><th>实际签领车辆/司机</th><th>放行单</th><th>确认登车</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="voucher in desk?.vouchers ?? []" :key="voucher.voucher_no" :data-testid="`voucher-row-${voucher.voucher_no}`">
              <td class="mono">{{ voucher.voucher_no }}</td>
              <td>{{ voucher.trip_no }} / {{ voucher.segment_id }}</td>
              <td>
                {{ voucher.guest.name ?? '🔒 无权查看' }}
                <span class="muted">（{{ voucher.guest.relation }}）</span>
              </td>
              <td class="mono">
                {{ voucher.guest.contact ?? voucher.guest.contact_masked ?? '—' }}
                <span v-if="voucher.access !== 'full'" class="lock-tag">已裁剪</span>
              </td>
              <td><span class="status-tag">{{ voucher.status }}</span></td>
              <td>
                <template v-if="voucher.claim">
                  {{ plateOf(voucher.claim.vehicle_id) }} / {{ actorName(voucher.claim.driver_id) }}
                  <span class="muted">（{{ voucher.claim.status }}）</span>
                </template>
                <span v-else>—</span>
              </td>
              <td>
                <template v-if="voucher.release">
                  <span class="mono">{{ voucher.release.release_no }}</span>
                  <span class="badge" :class="voucher.release.status === 'valid' ? 'badge-ok' : 'badge-deny'">
                    {{ voucher.release.status === 'valid' ? '有效' : '已撤销' }}
                  </span>
                </template>
                <span v-else>—</span>
              </td>
              <td>{{ boardingSummary(voucher) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </article>

    <article class="panel">
      <div class="panel-head">
        <h3>标准流程操作台（固定以接待员/道闸/对应司机身份调用后端）</h3>
      </div>
      <div class="action-buttons">
        <button
          v-for="step in manualSteps"
          :key="step.key"
          class="btn"
          type="button"
          :data-testid="`step-${step.key}`"
          :disabled="busy"
          @click="runManualStep(step.key)"
        >
          {{ step.label }}
        </button>
      </div>
      <pre class="drill-log" data-testid="drill-log">{{ drillLogText || '操作回执将显示在这里；也可点击「一键演练完整验收场景」自动执行题眼全链路。' }}</pre>
    </article>

    <article class="panel">
      <h3>审计事件流（签领 / 放行 / 补报裁决 / 道闸拦截与抬杆）</h3>
      <div class="table-scroll">
        <table class="data-table compact" data-testid="event-table">
          <thead><tr><th>时间</th><th>事件</th><th>操作人</th><th>说明</th></tr></thead>
          <tbody>
            <tr v-for="event in events" :key="event.id" :data-testid="`event-${event.id}`">
              <td class="mono nowrap">{{ formatTime(event.at) }}</td>
              <td><span class="event-type" :class="eventTypeClass(event.type)">{{ event.type }}</span></td>
              <td>{{ event.actor }}</td>
              <td>{{ event.message }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </article>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import {
  GATE_ACTORS,
  GateApiError,
  gateApi,
  type BarrierDecision,
  type GateActorId,
  type GateDeskData,
  type GateEvent,
  type PublicRoute,
  type VoucherView,
} from '@/api/gate'

const VCH1 = 'VCH-20261202-001'
const OLD_RECEIPT = {
  receipt_no: 'OLD-RCP-JIA-20261202-001',
  guest_id: 'G-001',
  trip_no: 'HC-01',
  segment_id: 'SEG-02',
  vehicle_id: 'V-A',
  driver_id: 'jia',
  source: 'old_receipt',
  reported_at: '2026-12-02T09:12:00+08:00',
  idempotency_key: 'old-rcp-jia-001-ui',
  note: '甲离线期间生成的旧登车回执，恢复连通后补传',
}

const actor = ref<GateActorId>('recv-01')
const desk = ref<GateDeskData | null>(null)
const routes = ref<PublicRoute[]>([])
const booth = ref<{ guests: { guest_id: string; guest_name: string; vehicles: BarrierDecision[] }[] } | null>(null)
const events = ref<GateEvent[]>([])
const busy = ref(false)
const drilling = ref(false)
const actionMessage = ref('')
const actionOk = ref(true)
const drillLines = ref<string[]>([])

const manualSteps = [
  { key: 'recall', label: '1. 招回甲当面交接' },
  { key: 'handover', label: '2. 甲→乙交接未完成段' },
  { key: 'face', label: '3. 当面核实宾客未登车' },
  { key: 'claim', label: '4. 凭单签领至乙车' },
  { key: 'release', label: '5. 签发一次放行' },
  { key: 'receipt', label: '6. 接收甲旧回执补传' },
  { key: 'exitVA', label: '7. 尝试甲车出闸（拦截）' },
  { key: 'exitVB', label: '8. 乙车凭放行出闸' },
]

const boothVehicles = computed<BarrierDecision[]>(() => {
  const guest = booth.value?.guests.find((g) => g.guest_id === 'G-001') ?? booth.value?.guests[0]
  return guest?.vehicles ?? []
})
const vbDecision = computed(() => boothVehicles.value.find((v) => v.vehicle_id === 'V-B') ?? null)
const vaDecision = computed(() => boothVehicles.value.find((v) => v.vehicle_id === 'V-A') ?? null)
const allowCount = computed(() => boothVehicles.value.filter((v) => v.can_exit).length)
const denyCount = computed(() => boothVehicles.value.filter((v) => !v.can_exit).length)
const conflictCount = computed(() => desk.value?.conflicts.length ?? 0)
const validReleaseCount = computed(
  () => desk.value?.vouchers.filter((v) => v.release?.status === 'valid').length ?? 0,
)
const bannerClass = computed(() => {
  if (vbDecision.value?.can_exit && !vaDecision.value?.can_exit) return 'banner-resolved'
  if (conflictCount.value > 0) return 'banner-conflict'
  return 'banner-neutral'
})
const bannerTitle = computed(() => {
  if (vbDecision.value?.can_exit && !vaDecision.value?.can_exit) return '裁决：乙车真正可出闸，甲车被道闸拦截'
  if (conflictCount.value > 0) return '警告：存在两份冲突的司机安排，需当面交接裁定'
  return '岗亭裁决已刷新'
})
const bannerText = computed(() => {
  const vb = vbDecision.value
  const va = vaDecision.value
  if (vb?.can_exit && va && !va.can_exit) {
    return `沪B·YB002（司机乙）持 ${vb.release_no} 可抬杆；沪A·JA001（司机甲）无本车有效放行（${va.code}）；` +
      '甲补传的旧回执不得推翻现场核实与已签放行，另一方向不能再办理沈知夏。'
  }
  return '请按流程完成招回交接、当面核实、签领与一次放行后查看裁决。'
})
const drillLogText = computed(() => drillLines.value.join('\n'))

function plateOf(vehicleId: string): string {
  return desk.value?.vehicles.find((v) => v.id === vehicleId)?.plate ?? vehicleId
}
function actorName(driverId: string): string {
  return desk.value?.roles?.actors.find((a) => a.id === driverId)?.name ?? driverId
}
function formatTime(at: string): string {
  return at.replace('T', ' ').slice(0, 19)
}
function eventTypeClass(type: string): string {
  if (type.includes('denied') || type.includes('rejected') || type.includes('conflict')) return 'etype-bad'
  if (type.includes('raised') || type.includes('confirmed') || type.includes('handover') || type.includes('claim') || type.includes('release')) {
    return 'etype-ok'
  }
  return 'etype-muted'
}
function boardingSummary(voucher: VoucherView): string {
  const confirmed = (voucher.boardings ?? []).filter((b) => b.status === 'confirmed')
  if (!confirmed.length) return '—'
  return confirmed.map((b) => `${plateOf(b.vehicle_id)}·${b.source === 'onsite' ? '现场' : b.source}`).join('；')
}

function setMessage(message: string, ok: boolean): void {
  actionMessage.value = message
  actionOk.value = ok
}

async function loadAll(): Promise<void> {
  busy.value = true
  try {
    const [deskResult, routesResult, verdictResult, eventsResult] = await Promise.allSettled([
      gateApi.desk(actor.value),
      gateApi.publicRoutes(actor.value),
      gateApi.boothVerdict('SEG-02', 'G-001'),
      gateApi.events(),
    ])
    if (deskResult.status === 'fulfilled') desk.value = deskResult.value
    if (routesResult.status === 'fulfilled') routes.value = routesResult.value.items
    if (verdictResult.status === 'fulfilled') booth.value = verdictResult.value
    if (eventsResult.status === 'fulfilled') events.value = eventsResult.value.items
    if (deskResult.status === 'rejected') setMessage(errorText(deskResult.reason), false)
  } finally {
    busy.value = false
  }
}

async function refreshVerdict(): Promise<void> {
  try {
    booth.value = await gateApi.boothVerdict('SEG-02', 'G-001')
    setMessage('岗亭双车裁决已重新计算', true)
  } catch (error) {
    setMessage(errorText(error), false)
  }
}

function errorText(error: unknown): string {
  if (error instanceof GateApiError) return `[${error.status} ${error.detail.code ?? 'ERROR'}] ${error.message}`
  return error instanceof Error ? error.message : '请求失败'
}

async function resetScenario(): Promise<void> {
  busy.value = true
  try {
    await gateApi.reset('recv-01')
    drillLines.value = []
    setMessage('场景已重置为：两辆车同候 B-01，甲离线、乙到岗、两份安排冲突', true)
    await loadAll()
  } catch (error) {
    setMessage(errorText(error), false)
  } finally {
    busy.value = false
  }
}

async function exitCar(car: BarrierDecision): Promise<void> {
  busy.value = true
  try {
    const body = car.vehicle_id === 'V-B'
      ? { voucher_no: VCH1 }
      : { vehicle_id: car.vehicle_id, guest_id: 'G-001', trip_no: 'HC-01', segment_id: 'SEG-02' }
    const result = await gateApi.exit(body, 'gate-01')
    setMessage(`道闸动作成功：${result.message}`, true)
  } catch (error) {
    if (error instanceof GateApiError && error.status === 409) {
      setMessage(`道闸拒绝抬杆（符合规则）：${error.message}`, false)
    } else {
      setMessage(errorText(error), false)
    }
  } finally {
    busy.value = false
    await loadAll()
  }
}

async function simulateOldReceipt(): Promise<void> {
  busy.value = true
  try {
    const result = await gateApi.backfill(OLD_RECEIPT, 'jia')
    const codes = (result.reason_codes ?? []).join(', ')
    setMessage(
      result.decision === 'rejected'
        ? `旧回执已接收但裁决拒收：${codes}`
        : '旧回执被入账（不应发生）',
      result.decision === 'confirmed',
    )
    drillLines.value.push(`[旧回执] decision=${result.decision} codes=${codes || '无'}`)
  } catch (error) {
    setMessage(errorText(error), false)
  } finally {
    busy.value = false
    await loadAll()
  }
}

async function runManualStep(key: string): Promise<void> {
  busy.value = true
  try {
    switch (key) {
      case 'recall':
        await gateApi.recall('jia', 'recv-01', '岗亭冲突，招回甲当面交接')
        setMessage('已招回司机甲到岗亭', true)
        break
      case 'handover':
        await gateApi.handover({
          trip_no: 'HC-01', segment_id: 'SEG-02', from_driver_id: 'jia',
          to_driver_id: 'yi', to_vehicle_id: 'V-B', face_to_face: true,
          note: '甲当面交接，未完成酒店站接乘移交乙',
        }, 'recv-01')
        setMessage('当面交接完成：SEG-02 由甲/V-A 移交乙/V-B；已完成的 SEG-01 保留原人车', true)
        break
      case 'face':
        await gateApi.faceCheck({ voucher_no: VCH1, observed_aboard: false, note: '当面核对宾客未上车' }, 'recv-01')
        setMessage('已记录当面核实：沈知夏未登车', true)
        break
      case 'claim':
        await gateApi.claim({ voucher_no: VCH1, vehicle_id: 'V-B', driver_id: 'yi' }, 'recv-01')
        setMessage('门岗签领认领：沈知夏实际交到 乙 / 沪B·YB002', true)
        break
      case 'release':
        await gateApi.release({ voucher_no: VCH1 }, 'recv-01')
        setMessage('已签发唯一放行 PASS-20261202-002（乙车）', true)
        break
      case 'receipt':
        await simulateOldReceipt()
        return
      case 'exitVA':
        await exitCar({ vehicle_id: 'V-A', plate: '沪A·JA001', guest_id: 'G-001', guest_name: '沈知夏', can_exit: false, code: 'MANUAL', message: '' } as BarrierDecision)
        return
      case 'exitVB':
        await exitCar({ vehicle_id: 'V-B', plate: '沪B·YB002', guest_id: 'G-001', guest_name: '沈知夏', can_exit: true, code: 'MANUAL', message: '' } as BarrierDecision)
        return
    }
  } catch (error) {
    setMessage(errorText(error), false)
  } finally {
    busy.value = false
    await loadAll()
  }
}

/** 浏览器内一键验收：按题眼顺序调用后端，并把每条预期/结果写入演练日志。 */
async function runFullDrill(): Promise<void> {
  drilling.value = true
  drillLines.value = []
  const log = (line: string): void => {
    drillLines.value.push(line)
  }
  const step = async (label: string, fn: () => Promise<unknown>, expectCode?: string): Promise<boolean> => {
    try {
      await fn()
      log(`  ✅ ${label} → 成功${expectCode ? `（预期拒绝码 ${expectCode} 未出现）` : ''}`)
      return !expectCode
    } catch (error) {
      if (error instanceof GateApiError) {
        const code = error.detail.code ?? ''
        const matched = expectCode ? code === expectCode : false
        log(`  ${matched ? '✅' : '❌'} ${label} → HTTP ${error.status} ${code}：${error.message}`)
        return matched
      }
      log(`  ❌ ${label} → ${errorText(error)}`)
      return false
    }
  }

  try {
    await gateApi.reset('recv-01')
    log('① 场景已重置：两辆车同候 B-01，甲离线车在岗亭，乙到岗，两份安排冲突')

    await step('未分配司机丙读取凭单被拒', () => gateApi.voucher(VCH1, 'bing'), 'CONTACT_FORBIDDEN')
    const conflictDesk = await gateApi.desk('recv-01')
    log(`② 冲突识别：${conflictDesk.conflicts.length} 组（${conflictDesk.conflicts.map((c) => c.code).join(',') || '无'}）`)

    await step('未招回甲直接交接被拒', () => gateApi.handover({
      trip_no: 'HC-01', segment_id: 'SEG-02', from_driver_id: 'jia',
      to_driver_id: 'yi', to_vehicle_id: 'V-B', face_to_face: true,
    }, 'recv-01'), 'FACE_TO_FACE_REQUIRED')

    await step('招回甲', () => gateApi.recall('jia', 'recv-01'))
    await step('当面交接（仅未完成 SEG-02）', () => gateApi.handover({
      trip_no: 'HC-01', segment_id: 'SEG-02', from_driver_id: 'jia',
      to_driver_id: 'yi', to_vehicle_id: 'V-B', face_to_face: true,
    }, 'recv-01'))
    await step('已完成 SEG-01 换班被拒', () => gateApi.handover({
      trip_no: 'HC-01', segment_id: 'SEG-01', from_driver_id: 'jia',
      to_driver_id: 'yi', to_vehicle_id: 'V-B',
    }, 'recv-01'), 'SEGMENT_COMPLETED')

    await step('当面核实未登车', () => gateApi.faceCheck({ voucher_no: VCH1, observed_aboard: false }, 'recv-01'))
    await step('签领 G1 → 乙车/乙', () => gateApi.claim({ voucher_no: VCH1, vehicle_id: 'V-B', driver_id: 'yi' }, 'recv-01'))
    await step('同一凭单改认甲车被拒', () => gateApi.claim({ voucher_no: VCH1, vehicle_id: 'V-A', driver_id: 'jia' }, 'recv-01'), 'CLAIM_EXISTS')
    await step('签发一次放行 → PASS-20261202-002', () => gateApi.release({ voucher_no: VCH1 }, 'recv-01'))
    await step('重复放行被拒', () => gateApi.release({ voucher_no: VCH1 }, 'recv-01'), 'RELEASE_EXISTS')
    await step('丙越权撤销放行被拒', () => gateApi.revoke('PASS-20261202-002', 'bing'), 'FORBIDDEN_RELEASE_MUTATION')
    await step('G1 加入甲车待接名单被拒', () => gateApi.addPending({
      vehicle_id: 'V-A', guest_id: 'G-001', trip_no: 'HC-01', segment_id: 'SEG-02',
    }, 'recv-01'), 'GUEST_ALREADY_HANDED')
    await step('乙登记 G1 登乙车（幂等键）', () => gateApi.board({
      guest_id: 'G-001', trip_no: 'HC-01', segment_id: 'SEG-02', vehicle_id: 'V-B',
      driver_id: 'yi', seat_no: '2A', idempotency_key: 'ui-onsite-G1', source: 'onsite',
    }, 'yi'))

    const receipt = await gateApi.backfill({ ...OLD_RECEIPT, idempotency_key: 'old-rcp-jia-ui-drill' }, 'jia')
    log(`③ 甲旧回执补传裁决：decision=${receipt.decision} codes=${(receipt.reason_codes ?? []).join('|')}`)

    const verdict = await gateApi.boothVerdict('SEG-02', 'G-001')
    const va = verdict.guests[0]?.vehicles.find((v) => v.vehicle_id === 'V-A')
    const vb = verdict.guests[0]?.vehicles.find((v) => v.vehicle_id === 'V-B')
    log(`④ 裁决：${va?.plate} can_exit=${va?.can_exit}(${va?.code})；${vb?.plate} can_exit=${vb?.can_exit}(${vb?.code} ${vb?.release_no ?? ''})`)

    await step('甲车尝试出闸被道闸拦截', () => gateApi.exit({
      vehicle_id: 'V-A', guest_id: 'G-001', trip_no: 'HC-01', segment_id: 'SEG-02',
    }, 'gate-01'), 'BARRIER_DENIED')
    await step('乙车凭 PASS-002 抬杆出闸', () => gateApi.exit({ voucher_no: VCH1 }, 'gate-01'))

    const resolved = Boolean(vb?.can_exit && vb.release_no === 'PASS-20261202-002' && va && !va.can_exit)
    log(resolved
      ? '✅ 最终结论：乙车 沪B·YB002（司机乙）真正可出闸；甲车 沪A·JA001（司机甲）被拦截；另一方向不能办理沈知夏。'
      : '❌ 最终裁决与预期不符，请检查后端规则。')
    setMessage(resolved ? '完整场景演练通过：结论为乙车可出闸、甲车拦截、另一方向不可办理' : '演练完成但裁决不符预期', resolved)
  } catch (error) {
    log(`❌ 演练中断：${errorText(error)}`)
    setMessage(errorText(error), false)
  } finally {
    drilling.value = false
    await loadAll()
  }
}

onMounted(loadAll)
</script>

<style scoped>
.gate-head-actions {
  align-items: flex-end;
  gap: 10px;
  flex-wrap: wrap;
}
.actor-pick {
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 12px;
  color: var(--muted);
}
.actor-pick select {
  min-height: 40px;
  border: 1px solid #9eafa4;
  border-radius: 6px;
  padding: 6px 10px;
  font: inherit;
  background: #fff;
  min-width: 260px;
}
.verdict-banner {
  display: flex;
  flex-direction: column;
  gap: 4px;
  border-radius: 10px;
  padding: 14px 18px;
  margin: 14px 0;
  border: 1px solid var(--border);
  background: #fff;
  font-size: 13px;
  line-height: 1.6;
}
.verdict-banner strong { font-size: 16px; }
.banner-resolved { background: #eef7ec; border-color: #9cc48f; color: #1d4023; }
.banner-conflict { background: #fdf3e7; border-color: #e0b37a; color: #6b4313; }
.banner-neutral { background: #fff; }
.text-ok { color: #1f7a3d; }
.text-danger { color: #b42318; }
.gate-grid {
  display: grid;
  grid-template-columns: minmax(0, 1.25fr) minmax(0, 1fr);
  gap: 14px;
  margin: 14px 0;
}
.panel {
  background: #fff;
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 16px;
  margin: 14px 0;
}
.gate-grid .panel { margin: 0; }
.panel h3 { margin: 0 0 12px; font-size: 16px; }
.panel-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  margin-bottom: 12px;
}
.panel-head h3 { margin: 0; }
.btn.small { min-height: 32px; padding: 4px 10px; font-size: 12px; }
.car-cards { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
.car-card {
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 12px;
  display: flex;
  flex-direction: column;
  gap: 8px;
  background: #fbfdfb;
}
.car-card.is-allow { border-color: #7fbf7a; background: #f2f9f0; }
.car-card.is-deny { border-color: #e0a09a; background: #fdf4f3; }
.car-title-row { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
.car-plate { font-size: 18px; letter-spacing: 0.02em; }
.badge {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 12px;
  white-space: nowrap;
}
.badge-ok { background: #d8f0d2; color: #1d6b32; }
.badge-deny { background: #f6d9d6; color: #9b1c12; }
.car-meta { font-size: 12px; color: var(--muted); }
.car-message { margin: 0; font-size: 13px; line-height: 1.6; }
.car-actions { margin-top: auto; }
.panel-actions { display: flex; gap: 10px; flex-wrap: wrap; margin-top: 12px; }
.action-msg { margin: 10px 0 0; font-size: 13px; line-height: 1.6; }
.msg-ok { color: #1d6b32; }
.msg-err { color: #b42318; }
.hint { font-size: 12px; color: var(--muted); line-height: 1.7; margin: 10px 0 0; }
.stop-chip {
  display: inline-block;
  margin: 2px 6px 2px 0;
  padding: 2px 8px;
  border-radius: 6px;
  background: #eef2ec;
  font-size: 12px;
}
.compact th, .compact td { padding: 8px 10px; font-size: 12px; }
.mono { font-family: 'IBM Plex Mono', ui-monospace, monospace; font-size: 12px; white-space: nowrap; }
.nowrap { white-space: nowrap; }
.muted { color: var(--muted); font-size: 12px; }
.lock-tag { margin-left: 6px; padding: 0 6px; border-radius: 4px; background: #eee; color: var(--muted); font-size: 11px; }
.status-tag { padding: 2px 8px; border-radius: 6px; background: #e6ede7; color: #344e40; font-size: 12px; white-space: nowrap; }
.action-buttons { display: flex; flex-wrap: wrap; gap: 10px; }
.drill-log {
  margin: 12px 0 0;
  padding: 12px 14px;
  background: #1e293b;
  color: #d7f0d8;
  border-radius: 8px;
  font-family: 'IBM Plex Mono', ui-monospace, monospace;
  font-size: 12px;
  line-height: 1.7;
  max-height: 320px;
  overflow-y: auto;
  white-space: pre-wrap;
  word-break: break-all;
}
.event-type { padding: 1px 8px; border-radius: 6px; font-size: 12px; white-space: nowrap; }
.etype-ok { background: #d8f0d2; color: #1d6b32; }
.etype-bad { background: #f6d9d6; color: #9b1c12; }
.etype-muted { background: #eef2ec; color: #50665e; }
@media (max-width: 1100px) {
  .gate-grid { grid-template-columns: 1fr; }
}
@media (max-width: 720px) {
  .car-cards { grid-template-columns: 1fr; }
  .actor-pick select { min-width: 0; width: 100%; }
}
</style>
