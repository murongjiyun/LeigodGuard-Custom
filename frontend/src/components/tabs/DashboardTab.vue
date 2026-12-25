<script setup lang="ts">
import { computed } from 'vue'
import {
  Gamepad2Icon,
  HourglassIcon,
  PauseIcon,
  PlayIcon,
  RadioIcon,
  RefreshCwIcon,
  ShieldCheckIcon,
} from '@lucide/vue'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardAction, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { Progress } from '@/components/ui/progress'
import { ScrollArea } from '@/components/ui/scroll-area'
import { Separator } from '@/components/ui/separator'
import { Spinner } from '@/components/ui/spinner'
import GameIcon from '@/components/GameIcon.vue'
import { apiCall } from '@/lib/api'
import { notice } from '@/lib/notice'
import { refreshStatus, store, type EventItem } from '@/lib/store'
import { cn } from '@/lib/utils'

const monitor = computed(() => store.status?.monitor ?? null)
const leigod = computed(() => monitor.value?.leigod ?? null)
const accel = computed(() => monitor.value?.accel ?? null)

/** 运行中的游戏（带上 exe 提取出来的图标） */
const runningGames = computed(() => {
  const names = monitor.value?.running_games ?? []
  const all = store.settings?.games ?? []
  return names.map((name) => ({
    name,
    icon: all.find((g) => g.name === name)?.icon ?? '',
  }))
})

/** 时长状态：只留一个词 */
const timeBadge = computed(() => {
  if (!leigod.value?.configured) return { label: '未绑定', variant: 'outline' as const }
  if (leigod.value.paused === true) return { label: '已暂停', variant: 'secondary' as const }
  if (leigod.value.paused === false) return { label: '消耗中', variant: 'destructive' as const }
  return { label: '未知', variant: 'outline' as const }
})

/** 监控状态：待机 / 运行中 / 宽限 n s */
const monitorText = computed(() => {
  const m = monitor.value
  if (!m) return '待机'
  if (m.state === 'playing') return '游戏运行中'
  if (m.state === 'grace') return `宽限期 ${m.grace_remaining}s`
  return '待机'
})

const stateColor = computed(() => {
  const s = monitor.value?.state
  if (s === 'playing') return 'text-primary'
  if (s === 'grace') return 'text-destructive'
  return 'text-muted-foreground'
})

const gracePercent = computed(() => {
  const m = monitor.value
  if (!m || m.state !== 'grace' || !m.grace_seconds) return 0
  return Math.max(0, Math.min(100, (m.grace_remaining / m.grace_seconds) * 100))
})

/** 雷神客户端在干什么 */
const accelText = computed(() => {
  const a = accel.value
  if (!a || !a.client_running) return '雷神客户端未运行'
  if (a.accelerating && a.game_name) {
    if (a.free_blacklisted || a.free_time) return `免时长加速 · ${a.game_name}`
    return leigod.value?.paused ? `已暂停 · ${a.game_name}` : `加速中 · ${a.game_name}`
  }
  if (!a.log_found) return '客户端状态未知'
  return '客户端空闲'
})

/** 剩余时长偏少（不足 1 小时）时高亮提醒 */
const remainLow = computed(() => {
  const sec = leigod.value?.remain_seconds ?? 0
  return sec > 0 && sec < 3600
})

const typeMeta: Record<string, { label: string; variant: 'default' | 'secondary' | 'destructive' | 'outline' }> = {
  game_start: { label: '游戏启动', variant: 'default' },
  game_exit: { label: '游戏退出', variant: 'secondary' },
  pause_ok: { label: '自动暂停', variant: 'default' },
  pause_manual: { label: '手动暂停', variant: 'default' },
  recover_ok: { label: '自动恢复', variant: 'default' },
  recover_manual: { label: '手动恢复', variant: 'default' },
  pause_error: { label: '暂停失败', variant: 'destructive' },
  pause_click_fail: { label: '点击未成', variant: 'outline' },
  pause_verified: { label: '暂停核验', variant: 'outline' },
  pause_verify_failed: { label: '暂停失效', variant: 'destructive' },
  session_stopped: { label: '界面同步', variant: 'outline' },
  session_stop_fail: { label: '同步失败', variant: 'outline' },
  recover_error: { label: '恢复失败', variant: 'destructive' },
  token: { label: '账号令牌', variant: 'outline' },
  game_add: { label: '添加游戏', variant: 'outline' },
  game_remove: { label: '移除游戏', variant: 'outline' },
  auto_add: { label: '自动识别', variant: 'default' },
  auto_add_fail: { label: '识别失败', variant: 'destructive' },
  orphan_accel: { label: '残留加速', variant: 'secondary' },
  grace_ignored: { label: '宽限期内', variant: 'outline' },
  grace_cancelled: { label: '宽限期取消', variant: 'default' },
  accel_stale: { label: '加速空转', variant: 'secondary' },
  accel_blind: { label: '状态提示', variant: 'outline' },
  accel_linked: { label: '游戏对应', variant: 'outline' },
  free_ignored: { label: '免时长加速', variant: 'secondary' },
  blind_timeout: { label: '线索超时', variant: 'secondary' },
  pause_shutdown: { label: '关机暂停', variant: 'default' },
  startup_pause: { label: '开机补暂停', variant: 'default' },
  autostart: { label: '开机自启', variant: 'outline' },
  reset: { label: '重置', variant: 'outline' },
  scan: { label: '扫描', variant: 'outline' },
}

function metaOf(event: EventItem) {
  return typeMeta[event.type] ?? { label: event.type, variant: 'outline' as const }
}

function formatTime(ts: number): string {
  const d = new Date(ts)
  const now = new Date()
  const hm = d.toLocaleTimeString('zh-CN', { hour12: false })
  if (d.toDateString() === now.toDateString()) return hm
  return `${d.toLocaleDateString('zh-CN', { month: 'numeric', day: 'numeric' })} ${hm}`
}

async function doPause() {
  try {
    const r = await apiCall<{ ok: boolean; msg: string }>('pause_now')
    notice.success('已暂停加速时长', r.msg || '')
  } catch (e) {
    notice.error('暂停失败', String(e))
  }
}

async function doSyncClient() {
  try {
    const r = await apiCall<{ ok: boolean; msg: string }>('sync_client')
    if (r.ok) {
      notice.success('已同步客户端界面', r.msg || '已点掉客户端的加速状态')
    } else {
      notice.error('刷新失败', r.msg || '雷神客户端可能没在运行')
    }
    await refreshStatus()
  } catch (e) {
    notice.error('刷新失败', String(e))
  }
}

async function doRecover() {
  try {
    const r = await apiCall<{ ok: boolean; msg: string }>('recover_now')
    notice.success('已恢复加速时长', r.msg || '')
  } catch (e) {
    notice.error('恢复失败', String(e))
  }
}
</script>

<template>
  <div v-if="!store.status" class="text-muted-foreground flex flex-col items-center gap-3 py-24">
    <Spinner class="size-6" />
    <p class="text-sm">正在连接后端服务…</p>
  </div>

  <div v-else class="flex flex-col gap-4">
    <div class="grid gap-4 lg:grid-cols-5">
      <!-- 时长状态：左侧主卡 -->
      <Card class="card-sheen lg:col-span-3">
        <CardHeader>
          <CardTitle class="flex items-center gap-2.5 text-base">
            <span class="bg-primary/15 text-primary flex size-7 items-center justify-center rounded-lg">
              <ShieldCheckIcon class="size-4" />
            </span>
            加速时长
          </CardTitle>
          <CardAction class="flex gap-2">
            <Button size="sm" :disabled="!leigod?.configured" @click="doPause">
              <PauseIcon data-icon="inline-start" />
              暂停
            </Button>
            <Button size="sm" variant="outline" :disabled="!leigod?.configured" @click="doRecover">
              <PlayIcon data-icon="inline-start" />
              恢复
            </Button>
          </CardAction>
        </CardHeader>

        <CardContent class="flex flex-1 flex-col gap-5">
          <!-- 剩余时长 + 状态 -->
          <div
            class="from-primary/15 via-primary/5 flex items-center justify-between gap-4 rounded-xl bg-gradient-to-br to-transparent px-5 py-4 ring-1 ring-primary/15"
          >
            <div class="flex min-w-0 flex-col gap-1">
              <span class="text-muted-foreground flex items-center gap-1.5 text-sm">
                <HourglassIcon class="size-4" />
                剩余可用时长
              </span>
              <span
                class="text-4xl leading-none font-semibold tracking-tight tabular-nums"
                :class="remainLow ? 'text-destructive' : ''"
              >
                {{ leigod?.remain_text || '—' }}
              </span>
            </div>
            <Badge :variant="timeBadge.variant" class="shrink-0">
              {{ timeBadge.label }}
            </Badge>
          </div>

          <!-- 运行中的游戏（图标 + 名称） -->
          <div class="flex flex-col gap-3">
            <div class="flex flex-wrap gap-2.5">
              <div
                v-for="game in runningGames"
                :key="game.name"
                class="bg-muted/30 ring-foreground/10 hover:bg-muted/50 flex items-center gap-3 rounded-xl py-2 pr-4 pl-2 ring-1 transition-colors"
              >
                <GameIcon
                  :game="game"
                  size-class="size-10"
                  rounded-class="rounded-lg"
                  fallback-text-class="text-sm"
                />
                <span class="max-w-44 truncate text-sm font-medium">{{ game.name }}</span>
              </div>
              <div
                v-if="!runningGames.length"
                class="border-border text-muted-foreground flex flex-1 items-center justify-center gap-2 rounded-xl border border-dashed py-4 text-sm"
              >
                <Gamepad2Icon class="size-4" />
                暂无游戏运行
              </div>
            </div>
          </div>

          <Alert v-if="leigod?.last_error" variant="destructive">
            <AlertTitle>雷神接口异常</AlertTitle>
            <AlertDescription>{{ leigod.last_error }}</AlertDescription>
          </Alert>
          <Alert v-else-if="leigod && leigod.configured && leigod.token_valid === false" variant="destructive">
            <AlertTitle>账号令牌已失效</AlertTitle>
            <AlertDescription>令牌约 7 天过期，请到「设置」重新登录一次。</AlertDescription>
          </Alert>
          <Alert v-else-if="!store.status.token_configured">
            <AlertTitle>还没有绑定雷神账号</AlertTitle>
            <AlertDescription>到「设置」登录雷神官网，令牌会自动保存。</AlertDescription>
          </Alert>
        </CardContent>
      </Card>

      <!-- 监控状态：右侧卡 -->
      <Card class="card-sheen lg:col-span-2">
        <CardHeader>
          <CardTitle class="flex items-center gap-2.5 text-base">
            <span class="bg-muted text-muted-foreground flex size-7 items-center justify-center rounded-lg">
              <Gamepad2Icon class="size-4" />
            </span>
            游戏监控
          </CardTitle>
        </CardHeader>

        <CardContent class="flex flex-1 flex-col gap-4">
          <!-- 状态指示 -->
          <div class="flex flex-1 flex-col items-center justify-center gap-4 py-2">
            <div
              class="from-muted/80 to-muted/30 ring-foreground/10 flex size-16 items-center justify-center rounded-full bg-gradient-to-b ring-1"
            >
              <Gamepad2Icon :class="cn('size-7', stateColor)" />
            </div>
            <div class="flex items-center gap-2">
              <span class="relative flex size-2.5">
                <span
                  v-if="monitor?.state === 'playing'"
                  class="bg-primary absolute inline-flex size-full animate-ping rounded-full opacity-60"
                />
                <span
                  class="relative inline-flex size-2.5 rounded-full"
                  :class="monitor?.state === 'playing'
                    ? 'bg-primary'
                    : monitor?.state === 'grace'
                      ? 'bg-destructive'
                      : 'bg-muted-foreground/40'"
                />
              </span>
              <p class="text-lg font-semibold tracking-tight">{{ monitorText }}</p>
            </div>
            <Progress
              v-if="monitor?.state === 'grace'"
              :model-value="gracePercent"
              class="w-32"
            />
          </div>

          <Separator />

          <!-- 雷神客户端 -->
          <div class="flex items-center justify-between gap-3">
            <span class="flex min-w-0 items-center gap-2 text-sm">
              <RadioIcon class="text-muted-foreground size-4 shrink-0" />
              <span class="truncate">{{ accelText }}</span>
            </span>
            <Button
              v-if="accel?.client_running && leigod?.paused === true"
              variant="ghost"
              size="sm"
              class="shrink-0"
              @click="doSyncClient"
            >
              <RefreshCwIcon data-icon="inline-start" />
              同步
            </Button>
          </div>
        </CardContent>
      </Card>
    </div>

    <!-- 守护日志 -->
    <Card class="card-sheen">
      <CardHeader>
        <CardTitle class="text-base">守护日志</CardTitle>
      </CardHeader>
      <CardContent>
        <ScrollArea class="h-[264px] pr-3">
          <div v-if="!store.status.events?.length" class="text-muted-foreground py-12 text-center text-sm">
            暂无日志
          </div>
          <div v-else class="flex flex-col">
            <div
              v-for="(event, index) in store.status.events"
              :key="`${event.time}-${index}`"
              class="hover:bg-muted/40 flex items-center gap-3 rounded-lg px-2 py-1.5"
            >
              <Badge :variant="metaOf(event).variant" class="w-16 shrink-0 justify-center">
                {{ metaOf(event).label }}
              </Badge>
              <p class="text-foreground/90 min-w-0 flex-1 truncate text-sm">
                {{ event.message }}
              </p>
              <span class="text-muted-foreground shrink-0 font-mono text-xs tabular-nums">
                {{ formatTime(event.time) }}
              </span>
            </div>
          </div>
        </ScrollArea>
      </CardContent>
    </Card>
  </div>
</template>
