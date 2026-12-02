/** 门岗签领放行模块的接口封装：所有请求携带当前身份 X-Actor-Id。 */

export type GateActorId =
  | 'recv-01'
  | 'gate-01'
  | 'jia'
  | 'yi'
  | 'bing'
  | 'ding'
  | 'anon'

export const GATE_ACTORS: { id: GateActorId; label: string; role: string }[] = [
  { id: 'recv-01', label: '周接待（宾客名册接待员）', role: 'receptionist' },
  { id: 'gate-01', label: '老门岗（道闸员）', role: 'gate' },
  { id: 'jia', label: '司机甲（原派 · App 离线）', role: 'driver' },
  { id: 'yi', label: '司机乙（代班 · 已到岗）', role: 'driver' },
  { id: 'bing', label: '司机丙（未分配）', role: 'driver' },
  { id: 'ding', label: '司机丁（HC-02 授权）', role: 'driver' },
  { id: 'anon', label: '匿名访问', role: 'anonymous' },
]

export type GateDetail = { code?: string; message?: string } & Record<string, unknown>

export class GateApiError extends Error {
  status: number
  detail: GateDetail
  constructor(status: number, detail: GateDetail) {
    super(detail.message ?? `接口返回 ${status}`)
    this.status = status
    this.detail = detail
  }
}

async function gateRequest<T>(
  method: string,
  path: string,
  actor: GateActorId | string,
  body?: unknown,
): Promise<T> {
  const response = await fetch(path.startsWith('http') ? path : `/api/gate${path}`, {
    method,
    headers: {
      'Content-Type': 'application/json',
      'X-Actor-Id': actor,
    },
    body: body === undefined ? undefined : JSON.stringify(body),
  })
  const data = (await response.json().catch(() => ({}))) as T & { detail?: GateDetail }
  if (!response.ok) {
    const detail = (data as { detail?: GateDetail }).detail ?? {
      code: 'HTTP_ERROR',
      message: `接口返回 ${response.status}`,
    }
    throw new GateApiError(response.status, detail)
  }
  return data
}

export const gateApi = {
  reset: (actor: GateActorId = 'recv-01') =>
    gateRequest<{ ok: boolean; message: string }>('POST', '/admin/reset', actor),
  desk: (actor: GateActorId) => gateRequest<GateDeskData>('GET', '/desk', actor),
  publicRoutes: (actor: GateActorId = 'anon') =>
    gateRequest<{ items: PublicRoute[] }>('GET', '/routes/public', actor),
  voucher: (no: string, actor: GateActorId) =>
    gateRequest<VoucherView>('GET', `/vouchers/${encodeURIComponent(no)}`, actor),
  recall: (driverId: string, actor: GateActorId, reason = '') =>
    gateRequest<{ ok: boolean; message: string }>('POST', `/drivers/${driverId}/recall`, actor, { reason }),
  handover: (body: Record<string, unknown>, actor: GateActorId) =>
    gateRequest<GateActionResult>('POST', '/handovers', actor, body),
  faceCheck: (body: Record<string, unknown>, actor: GateActorId) =>
    gateRequest<GateActionResult>('POST', '/face-checks', actor, body),
  claim: (body: Record<string, unknown>, actor: GateActorId) =>
    gateRequest<GateActionResult>('POST', '/claims', actor, body),
  release: (body: Record<string, unknown>, actor: GateActorId) =>
    gateRequest<GateActionResult & { release?: ReleaseRecord; barrier?: BarrierDecision }>(
      'POST', '/releases', actor, body,
    ),
  revoke: (releaseNo: string, actor: GateActorId, reason = '') =>
    gateRequest<GateActionResult>('POST', `/releases/${releaseNo}/revoke`, actor, { reason }),
  addPending: (body: Record<string, unknown>, actor: GateActorId) =>
    gateRequest<GateActionResult>('POST', '/pending-members', actor, body),
  board: (body: Record<string, unknown>, actor: GateActorId) =>
    gateRequest<BoardingResult>('POST', '/boardings', actor, body),
  backfill: (body: Record<string, unknown>, actor: GateActorId) =>
    gateRequest<BoardingResult>('POST', '/receipts/backfill', actor, body),
  boothVerdict: (segmentId: string, guestId: string) =>
    gateRequest<BoothVerdict>('GET', `/barrier/booth?segment_id=${segmentId}&guest_id=${guestId}`, 'gate-01'),
  barrier: (vehicleId: string, guestId: string) =>
    gateRequest<BarrierDecision>(
      'GET',
      `/barrier?vehicle_id=${vehicleId}&guest_id=${guestId}&trip_no=HC-01&segment_id=SEG-02`,
      'gate-01',
    ),
  exit: (body: Record<string, unknown>, actor: GateActorId = 'gate-01') =>
    gateRequest<GateActionResult>('POST', '/exits', actor, body),
  events: () => gateRequest<{ items: GateEvent[] }>('GET', '/events', 'recv-01'),
}

export type PublicRoute = {
  trip_no: string
  title: string
  route_name: string
  status: string
  public_stops: { seq: number; segment_id: string; name: string; planned_time: string }[]
}

export type Vehicle = {
  id: string
  plate: string
  model: string
  seat_capacity: number
  booth_id: string
  at_booth: boolean
  note?: string
}

export type GuestView = {
  guest_id: string
  name: string | null
  relation: string
  contact: string | null
  contact_masked: string | null
  roster_status: string
}

export type ClaimRecord = {
  id: string
  voucher_no: string
  vehicle_id: string
  driver_id: string
  status: string
  at: string
  note?: string
}

export type ReleaseRecord = {
  release_no: string
  voucher_no: string
  vehicle_id: string
  driver_id: string
  status: string
  issued_at: string
}

export type BoardingRecord = {
  id: string
  guest_id: string
  vehicle_id: string
  driver_id?: string | null
  source: string
  status: string
  reason_codes?: string[]
  reasons?: string[]
  seat_no?: string | null
  recorded_at: string
}

export type VoucherView = {
  voucher_no: string
  trip_no: string
  segment_id: string
  guest_id: string
  status: string
  guest: GuestView
  access: string
  claim?: ClaimRecord | null
  release?: ReleaseRecord | null
  boardings?: BoardingRecord[]
}

export type GateEvent = {
  id: string
  type: string
  actor: string
  at: string
  message: string
  code?: string
}

export type Conflict = {
  code: string
  segment_id: string
  segment_name: string
  message: string
  arrangements: { id: string; vehicle_id: string; driver_id: string; status: string; version: number }[]
}

export type GateDeskData = {
  viewer: { id: string; name: string; role: string }
  roles?: { staff: string[]; actors: { id: string; name: string; role: string }[] }
  vehicles: Vehicle[]
  vouchers: VoucherView[]
  conflicts: Conflict[]
  events: GateEvent[]
  barrier_events: GateEvent[]
  handovers: Record<string, unknown>[]
  recalls: Record<string, unknown>[]
}

export type BarrierDecision = {
  vehicle_id: string
  plate: string
  guest_id: string
  guest_name: string
  can_exit: boolean
  code: string
  message: string
  release_no?: string | null
  bound_release_no?: string
  bound_plate?: string
  driver_name?: string | null
  aboard?: boolean
}

export type BoothVerdict = {
  booth: { id: string; name: string; barrier_no: string }
  trip_no: string
  segment_id: string
  segment_name: string
  guests: { guest_id: string; guest_name: string; vehicles: BarrierDecision[] }[]
}

export type GateActionResult = {
  ok: boolean
  message: string
  [key: string]: unknown
}

export type BoardingResult = GateActionResult & {
  decision: 'confirmed' | 'rejected'
  reason_codes?: string[]
  reasons?: string[]
  boarding?: BoardingRecord
  replayed?: boolean
}
