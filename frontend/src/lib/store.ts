/** 全局状态与轮询。 */

import { reactive } from 'vue'
import { apiCall } from './api'

export interface GameItem {
  id: string
  name: string
  source: string
  install_dir: string
  exes: string[]
  enabled: boolean
  /** 标记为免费加速（雷神加速它不消耗时长，不当作在玩） */
  free_accel?: boolean
  /** 从 exe 提取的图标地址，后台异步生成，可能为空 */
  icon?: string
}

export interface EventItem {
  time: number
  type: string
  message: string
}

export interface LeigodStatus {
  configured: boolean
  token_valid: boolean | null
  paused: boolean | null
  username: string
  expire_text: string
  remain_text: string
  remain_seconds: number
  last_error: string
}

/** 雷神客户端本地状态（从客户端日志读出来的「当前在加速什么」） */
export interface AccelStatus {
  client_running: boolean
  log_found: boolean
  accelerating: boolean
  game_name: string
  game_id: string
  line_name: string
  exes: string[]
  auto_added: string
  /** 客户端标记本次加速不消耗时长（isFreeTime） */
  free_time?: boolean
  /** 命中免时长加速名单（或 isFreeTime），不当作在玩游戏 */
  free_blacklisted?: boolean
}

export interface MonitorStatus {
  state: 'idle' | 'playing' | 'grace'
  running_games: string[]
  grace_remaining: number
  interval: number
  grace_seconds: number
  leigod: LeigodStatus
  accel?: AccelStatus
}

/** 令牌有效期与续期状态（token 不含到期时间，按签发时间倒推 7 天） */
export interface TokenStatus {
  configured: boolean
  issued_at: number
  age_days: number
  remain_days: number
  remain_hours: number
  expiring: boolean
  expired: boolean
  renew_enabled: boolean
  cycle_days: number
  max_days: number
  limit_reached: boolean
  renewing: boolean
  /** 自动续期弹过窗但还没登录，需要手动处理 */
  needs_manual: boolean
  lifetime_days: number
}

export interface AppStatus {
  app: { name: string; version: string }
  monitor: MonitorStatus
  games_count: number
  enabled_count: number
  token_configured: boolean
  token?: TokenStatus
  /** 关机/睡眠前的抢暂停钩子是否挂上 */
  shutdown_guard?: boolean
  events: EventItem[]
}

export interface AppSettings {
  games: GameItem[]
  interval: number
  grace_seconds: number
  auto_recover: boolean
  auto_refresh_client: boolean
  pause_via_client: boolean
  autostart: boolean
  /** 自启方式：task=计划任务（最高权限），run=注册表（普通权限），空=未开启 */
  autostart_mode?: 'task' | 'run' | ''
  /** 雷神启动时自动运行本工具（后台看门狗） */
  watch_leigod?: boolean
  /** 看门狗自启方式，含义同 autostart_mode */
  watch_leigod_mode?: 'task' | 'run' | ''
  /** 看门狗进程当前是否在跑 */
  watcher_running?: boolean
  /** 当前进程是否具备管理员权限 */
  elevated?: boolean
  /** 开源仓库地址（后端给出，避免前端硬编码） */
  project_url?: string
  /** 令牌到期前自动续期 */
  token_renew_enabled?: boolean
  /** 免时长加速名单：默认开启，命中的平台/游戏不算在玩、不会自动开启时长 */
  free_blacklist_enabled?: boolean
  free_blacklist?: string[]
  free_blacklist_defaults?: string[]
  token_configured: boolean
  token_masked: string
}

export interface ScanCandidate {
  name: string
  source: string
  install_dir: string
  exes: string[]
  /** 从 exe 提取的图标地址，后台异步生成，可能为空 */
  icon?: string
}

export interface ScanStatus {
  running: boolean
  phase: string
  found: number
  results: ScanCandidate[]
}

export const store = reactive({
  connected: false,
  status: null as AppStatus | null,
  settings: null as AppSettings | null,
  scan: {
    running: false,
    phase: '尚未扫描',
    found: 0,
    results: [] as ScanCandidate[],
  } as ScanStatus,
})

export async function refreshStatus() {
  try {
    const raw = (await apiCall<AppStatus>('get_status')) as AppStatus & Record<string, unknown>
    // 兼容旧版扁平结构：monitor 字段缺失时，把根对象当作 monitor
    const normalized: AppStatus = {
      ...raw,
      monitor: (raw?.monitor ?? raw) as MonitorStatus,
      events: (raw?.events ?? []) as EventItem[],
    }
    store.status = normalized
    store.connected = true
  } catch {
    store.connected = false
  }
}

export async function refreshConfig() {
  try {
    store.settings = (await apiCall<AppSettings>('get_config')) as AppSettings
  } catch {
    /* ignore */
  }
}

export async function refreshScan() {
  try {
    const s = (await apiCall<ScanStatus>('get_scan_status')) as ScanStatus
    store.scan = s
  } catch {
    /* ignore */
  }
}

let started = false

export function startPolling() {
  if (started) return
  started = true
  refreshStatus()
  setInterval(refreshStatus, 2000)
  refreshConfig()
  setInterval(refreshConfig, 5000)
}

export function normalizePath(path: string): string {
  return (path || '').toLowerCase().replace(/\\/g, '/')
}
