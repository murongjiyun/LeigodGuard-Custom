<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import {
  ExternalLinkIcon,
  KeyRoundIcon,
  LogInIcon,
  MousePointerClickIcon,
  RefreshCwIcon,
  RotateCcwIcon,
  SaveIcon,
  ScanSearchIcon,
  SlidersHorizontalIcon,
  ShieldCheckIcon,
  Trash2Icon,
  TriangleAlertIcon,
} from '@lucide/vue'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { Field, FieldGroup, FieldLabel } from '@/components/ui/field'
import { Input } from '@/components/ui/input'
import { Separator } from '@/components/ui/separator'
import { Switch } from '@/components/ui/switch'
import { apiCall } from '@/lib/api'
import { confirmAction } from '@/lib/confirm'
import { notice } from '@/lib/notice'
import { refreshConfig, refreshStatus, store } from '@/lib/store'

const form = reactive({
  interval: 5,
  grace_seconds: 120,
  auto_recover: true,
  auto_refresh_client: true,
  pause_via_client: true,
})

const tokenInput = reactive({ value: '' })

watch(
  () => store.settings,
  (settings) => {
    if (settings) {
      form.interval = settings.interval
      form.grace_seconds = settings.grace_seconds
      form.auto_recover = settings.auto_recover
      form.auto_refresh_client = settings.auto_refresh_client ?? true
      form.pause_via_client = settings.pause_via_client ?? true
    }
  },
  { immediate: true },
)

const leigod = computed(() => store.status?.monitor?.leigod ?? null)
const shutdownGuard = computed(() => !!store.status?.shutdown_guard)
const tokenStatus = computed(() => store.status?.token ?? null)

// 到期续期：开关直接落配置，值以后端为准
const renewEnabled = computed({
  get: () => !!store.settings?.token_renew_enabled,
  set: (value: boolean) => {
    void toggleTokenRenew(value)
  },
})

const renewPending = ref(false)

async function toggleTokenRenew(enabled: boolean) {
  try {
    await apiCall('set_token_renew', enabled)
    await refreshConfig()
  } catch (e) {
    notice.error('设置失败', String(e))
    refreshConfig()
  }
}

// 剩余时间文案：天级＞小时级＞即将过期
const tokenRemainText = computed(() => {
  const t = tokenStatus.value
  if (!t || !t.configured || !t.issued_at) return ''
  if (t.expired) return '已过期'
  if (t.remain_days >= 1) return `剩余 ${Math.ceil(t.remain_days)} 天`
  if (t.remain_hours > 0) return `剩余 ${t.remain_hours} 小时`
  return '即将过期'
})

async function renewTokenNow() {
  if (renewPending.value) return
  renewPending.value = true
  try {
    await apiCall('renew_token', false)
    notice.info('正在尝试续期', '能静默完成就无需操作；需要验证码时会自动弹出登录窗口')
  } catch (e) {
    notice.error('无法续期', String(e))
  } finally {
    renewPending.value = false
  }
}

const autostart = computed({
  get: () => !!store.settings?.autostart,
  set: (value: boolean) => {
    void toggleAutostart(value)
  },
})

// 字段缺失时（旧后端）按「有权限」处理，避免误提示
const elevated = computed(() => store.settings?.elevated !== false)

const restartPending = ref(false)

async function restartElevated() {
  if (restartPending.value) return
  restartPending.value = true
  try {
    const r = await apiCall<{ ok: boolean; msg: string }>('restart_elevated')
    if (r.ok) {
      notice.info('正在重启', r.msg || '稍等窗口重新打开')
    } else {
      notice.error('提权失败', r.msg || '可以关闭程序后手动右键「以管理员身份运行」')
    }
  } catch (e) {
    notice.error('提权失败', String(e))
  } finally {
    restartPending.value = false
  }
}

async function toggleAutostart(enabled: boolean) {
  try {
    const r = await apiCall<{ ok: boolean; autostart: boolean }>('set_autostart', enabled)
    notice.success(
      r.autostart ? '已开启开机自动启动' : '已关闭开机自动启动',
      r.autostart ? '下次开机后会自动运行，继续守护加速时长' : '下次开机需要手动打开本程序',
    )
    refreshConfig()
  } catch (e) {
    notice.error('设置开机自启失败', String(e))
    refreshConfig()
  }
}

// 「雷神启动时自动运行本工具」：后台有个极轻的看门狗盯着 leigod.exe，
// 雷神一出现就把主程序拉起来并收进任务栏，平时不用一直开着本程序。
const watchLeigod = computed({
  get: () => !!store.settings?.watch_leigod,
  set: (value: boolean) => {
    void toggleWatchLeigod(value)
  },
})

async function toggleWatchLeigod(enabled: boolean) {
  try {
    const r = await apiCall<{ ok: boolean; watch_leigod: boolean }>('set_watch_leigod', enabled)
    notice.success(
      r.watch_leigod ? '已开启：雷神一启动就自动运行本工具' : '已关闭：雷神启动时不再自动运行',
      r.watch_leigod
        ? '看门狗已在后台待命，它只盯着雷神进程，几乎不占资源'
        : '之后需要自己打开本程序',
    )
    refreshConfig()
  } catch (e) {
    notice.error('设置失败', String(e))
    refreshConfig()
  }
}

async function openLogin() {
  try {
    const r = await apiCall<{ ok: boolean; msg: string }>('open_login')
    notice.info('已打开雷神登录窗口', r.msg || '请在弹出的窗口中完成登录（含验证码），登录成功后会自动抓取令牌')
  } catch (e) {
    notice.error('无法打开登录窗口', String(e))
  }
}

async function saveToken() {
  const token = tokenInput.value.trim()
  if (!token) {
    notice.error('请先粘贴账号令牌', '从雷神官网登录后在浏览器本地存储里取出 account_token 再粘贴过来')
    return
  }
  try {
    const r = await apiCall<{ ok: boolean; username: string }>('set_token', token)
    notice.success('令牌已保存', r.username ? `当前账号：${r.username}` : '令牌已加密保存到本机')
    tokenInput.value = ''
  } catch (e) {
    notice.error('令牌校验失败', String(e))
  }
}

async function testToken() {
  try {
    const r = await apiCall<{ ok: boolean; info: { username: string; paused: boolean } }>('test_token')
    const paused = r.info?.paused ? '已暂停' : '加速中'
    notice.success('令牌有效', r.info?.username ? `${r.info.username} · 当前${paused}` : '')
  } catch (e) {
    notice.error('令牌无效或已过期', String(e))
  }
}

const projectUrl = computed(() => store.settings?.project_url || 'https://github.com/2751493424/leigod-guard')
// 只显示 owner/repo，比整串 URL 干净
const projectLabel = computed(() => projectUrl.value.replace(/^https?:\/\/github\.com\//, ''))

async function openProject() {
  try {
    await apiCall('open_url', projectUrl.value)
  } catch (e) {
    notice.error('打不开浏览器', String(e))
  }
}

async function saveSettings() {
  try {
    await apiCall('save_settings', {
      interval: form.interval,
      grace_seconds: form.grace_seconds,
      auto_recover: form.auto_recover,
      auto_refresh_client: form.auto_refresh_client,
      pause_via_client: form.pause_via_client,
    })
    notice.success('设置已保存', '守护进程会立即按新参数运行')
    refreshConfig()
  } catch (e) {
    notice.error('保存失败', String(e))
  }
}

const probePending = ref(false)
const learnPending = ref(false)
const learnedPoint = ref(false)
const dumpPending = ref(false)

async function dumpControls() {
  if (dumpPending.value) return
  dumpPending.value = true
  try {
    const r = await apiCall<{ ok: boolean; msg: string; count: number }>('dump_uia')
    if (r.ok) {
      notice.success('已导出控件树', `${r.msg}（共 ${r.count} 个控件）`)
    } else {
      notice.error('导出失败', r.msg || '客户端可能没在运行')
    }
  } catch (e) {
    notice.error('导出失败', String(e))
  } finally {
    dumpPending.value = false
  }
}

onMounted(async () => {
  try {
    const r = await apiCall<{ learned_point: boolean }>('sync_client_available')
    learnedPoint.value = !!r.learned_point
  } catch {
    // 后端没起来时忽略，不影响设置页
  }
})

async function learnPausePoint() {
  if (learnPending.value) return
  learnPending.value = true
  notice.info(
    '请在 25 秒内依次点击两次',
    '① 切到雷神，点上方的「暂停时长」（会真的暂停，正常）；② 弹出「温馨提示」后，再点一次里面的「确定」。不要点下面的「暂停加速」',
  )
  try {
    const r = await apiCall<{ ok: boolean; msg: string }>('learn_pause_point', 25)
    if (r.ok) {
      learnedPoint.value = true
      notice.success('已记住按钮位置', r.msg)
    } else {
      notice.error(
        '没记录到两次点击',
        r.msg || '要先点上方的「暂停时长」，再在弹窗出现后点一次「确定」',
      )
    }
  } catch (e) {
    notice.error('学习失败', String(e))
  } finally {
    learnPending.value = false
  }
}

async function clearPausePoint() {
  try {
    await apiCall('clear_pause_point')
    learnedPoint.value = false
    notice.success('已清除示教位置', '下次会自动重新识别界面按钮')
  } catch (e) {
    notice.error('清除失败', String(e))
  }
}

async function testPauseButton() {
  if (probePending.value) return
  probePending.value = true
  try {
    const r = await apiCall<{ ok: boolean; msg: string; buttons?: string[] }>('probe_pause_button')
    if (r.ok) {
      notice.success('已识别到暂停时长按钮', r.msg)
    } else {
      notice.error(
        '没识别到暂停时长按钮',
        r.msg || '点「学习暂停时长按钮」教它一次：切到雷神，亲手点上方的「暂停时长」（不是下面的「暂停加速」）',
      )
    }
  } catch (e) {
    notice.error('识别失败', String(e))
  } finally {
    probePending.value = false
  }
}

const gameCount = computed(() => store.settings?.games?.length ?? 0)

async function runReset(scope: 'settings' | 'games' | 'all') {
  try {
    const r = await apiCall<{ games_removed: number }>('reset_app', scope)
    tokenInput.value = ''
    refreshConfig()
    refreshStatus()
    const summaries: Record<typeof scope, { title: string; description: string }> = {
      settings: {
        title: '已恢复默认参数',
        description: '轮询 5 秒、退出宽限期 120 秒、自动恢复开启；游戏与令牌保持不变。',
      },
      games: {
        title: '游戏列表已清空',
        description: r.games_removed
          ? `共移除 ${r.games_removed} 个监控游戏，需要时可到「扫描添加」重新添加。`
          : '列表原本就是空的，没有需要移除的游戏。',
      },
      all: {
        title: '已完全重置',
        description: '游戏列表、账号令牌、运行记录均已清空，参数恢复默认，开机自启与「雷神启动时自动运行」均已关闭。重新使用需要再登录一次雷神账号。',
      },
    }
    notice.success(summaries[scope].title, summaries[scope].description)
  } catch (e) {
    notice.error('重置失败', String(e))
  }
}

async function resetSettings() {
  const ok = await confirmAction({
    title: '恢复默认参数？',
    description: '轮询间隔回到 5 秒、退出宽限期回到 120 秒、自动恢复开启。游戏列表与账号令牌不受影响。',
    confirmText: '恢复默认',
  })
  if (ok) await runReset('settings')
}

async function clearGames() {
  const ok = await confirmAction({
    title: '清空游戏列表？',
    description: gameCount.value
      ? `将移除全部 ${gameCount.value} 个监控游戏，移除后不再自动识别它们的进程，此操作无法撤销。`
      : '当前还没有添加任何游戏。',
    confirmText: '清空列表',
    danger: true,
  })
  if (ok) await runReset('games')
}

async function resetAll() {
  const ok = await confirmAction({
    title: '完全重置到初始状态？',
    description:
      '会清空游戏列表、删除已保存的账号令牌、参数恢复默认、清空运行记录，并关闭开机自启。\n此操作无法撤销，之后需要重新登录雷神账号。',
    confirmText: '全部重置',
    danger: true,
  })
  if (ok) await runReset('all')
}
</script>

<template>
  <div class="grid items-start gap-5 lg:grid-cols-2">
    <!-- 账号令牌 -->
    <Card class="card-sheen lg:col-start-1 lg:row-start-1">
      <CardHeader>
        <CardTitle class="flex items-center gap-2.5">
          <span class="bg-primary/15 text-primary flex size-7 items-center justify-center rounded-lg">
            <KeyRoundIcon class="size-4" />
          </span>
          雷神账号令牌
        </CardTitle>
      </CardHeader>
      <CardContent class="flex flex-col gap-4">
        <div class="flex flex-wrap items-center gap-2">
          <template v-if="leigod?.configured">
            <Badge variant="secondary">令牌：{{ store.settings?.token_masked }}</Badge>
            <Badge :variant="leigod.token_valid === false ? 'destructive' : 'default'">
              {{ leigod.token_valid === false ? '已失效' : leigod.token_valid === true ? '有效' : '未验证' }}
            </Badge>
            <Badge v-if="tokenRemainText" :variant="tokenStatus?.expiring ? 'destructive' : 'outline'">
              {{ tokenRemainText }}
            </Badge>
          </template>
          <Badge v-else variant="destructive">未配置</Badge>
        </div>

        <Alert v-if="tokenStatus?.limit_reached" variant="destructive">
          <AlertTitle>自动续期已累计 {{ tokenStatus.max_days }} 天</AlertTitle>
          <AlertDescription>
            <Button class="self-start" size="sm" @click="openLogin">重新登录一次</Button>
          </AlertDescription>
        </Alert>

        <Alert v-else-if="tokenStatus?.needs_manual">
          <AlertTitle>令牌快到期，需要登录一次</AlertTitle>
          <AlertDescription>
            <Button class="self-start" size="sm" :disabled="renewPending" @click="renewTokenNow">
              去续期
            </Button>
          </AlertDescription>
        </Alert>

        <Button size="lg" @click="openLogin">
          <LogInIcon data-icon="inline-start" />
          登录雷神官网
        </Button>

        <Separator />

        <FieldGroup>
          <Field>
            <FieldLabel for="token">手动粘贴令牌</FieldLabel>
            <div class="flex gap-2">
              <Input
                id="token"
                v-model="tokenInput.value"
                placeholder="粘贴 account_token（长字符串）"
                class="font-mono"
                autocomplete="off"
              />
              <Button variant="outline" class="shrink-0" @click="saveToken">
                <SaveIcon data-icon="inline-start" />
                保存
              </Button>
            </div>
          </Field>
        </FieldGroup>

        <div class="flex flex-wrap items-center gap-2">
          <Button variant="ghost" size="sm" :disabled="!leigod?.configured" @click="testToken">
            <ShieldCheckIcon data-icon="inline-start" />
            检测当前令牌
          </Button>
          <Button
            variant="outline"
            size="sm"
            :disabled="!leigod?.configured || renewPending || tokenStatus?.limit_reached"
            @click="renewTokenNow"
          >
            <RefreshCwIcon data-icon="inline-start" />
            {{ renewPending ? '续期中…' : '续期令牌' }}
          </Button>
        </div>
      </CardContent>
    </Card>

    <!-- 守护参数 -->
    <Card class="card-sheen lg:col-start-2 lg:row-start-1">
      <CardHeader>
        <CardTitle class="flex items-center gap-2.5">
          <span class="bg-muted text-muted-foreground flex size-7 items-center justify-center rounded-lg">
            <SlidersHorizontalIcon class="size-4" />
          </span>
          守护参数
        </CardTitle>
      </CardHeader>
      <CardContent class="flex flex-col gap-5">
        <FieldGroup>
          <Field>
            <FieldLabel for="grace">退出宽限期（秒）</FieldLabel>
            <Input
              id="grace"
              v-model.number="form.grace_seconds"
              type="number"
              :min="0"
              :max="3600"
            />
          </Field>

          <Field>
            <FieldLabel for="interval">进程轮询间隔（秒）</FieldLabel>
            <Input
              id="interval"
              v-model.number="form.interval"
              type="number"
              :min="2"
              :max="60"
            />
          </Field>

          <Field>
            <div class="flex items-center justify-between gap-4">
              <FieldLabel>游戏启动时自动恢复加速</FieldLabel>
              <Switch v-model="form.auto_recover" />
            </div>
          </Field>

          <Field>
            <div class="flex items-start justify-between gap-4">
              <div class="min-w-0">
                <FieldLabel>暂停后用点击同步雷神界面</FieldLabel>
                <div class="mt-3 flex flex-wrap items-center gap-2">
                  <Button variant="outline" size="sm" :disabled="probePending" @click="testPauseButton">
                    <ScanSearchIcon />
                    测试识别
                  </Button>
                  <Button variant="outline" size="sm" :disabled="learnPending" @click="learnPausePoint">
                    <MousePointerClickIcon />
                    {{ learnPending ? '等待两次点击…' : '学习暂停时长 + 确定' }}
                  </Button>
                  <Button variant="outline" size="sm" :disabled="dumpPending" @click="dumpControls">
                    {{ dumpPending ? '导出中…' : '导出控件树' }}
                  </Button>
                  <Button
                    v-if="learnedPoint"
                    variant="ghost"
                    size="sm"
                    class="text-muted-foreground"
                    @click="clearPausePoint"
                  >
                    清除
                  </Button>
                </div>
              </div>
              <Switch v-model="form.pause_via_client" />
            </div>
          </Field>

          <Field>
            <div class="flex items-center justify-between gap-4">
              <div class="min-w-0">
                <FieldLabel>界面还是不一致时重启客户端</FieldLabel>
              </div>
              <Switch v-model="form.auto_refresh_client" />
            </div>
          </Field>

          <Field>
            <div class="flex items-center justify-between gap-4">
              <div class="min-w-0">
                <FieldLabel>雷神启动时自动运行本工具</FieldLabel>
              </div>
              <Switch v-model="watchLeigod" />
            </div>
          </Field>

          <Field>
            <div class="flex items-center justify-between gap-4">
              <div class="min-w-0">
                <FieldLabel>开机自动启动</FieldLabel>
              </div>
              <Switch v-model="autostart" />
            </div>
          </Field>

          <Field>
            <div class="flex items-center justify-between gap-4">
              <div class="min-w-0">
                <FieldLabel>令牌到期前自动续期</FieldLabel>
              </div>
              <Switch v-model="renewEnabled" />
            </div>
          </Field>
        </FieldGroup>

        <Button class="self-start" @click="saveSettings">
          <SaveIcon data-icon="inline-start" />
          保存设置
        </Button>

        <Alert v-if="!elevated">
          <AlertTitle class="flex items-center gap-2">
            <TriangleAlertIcon class="size-4" />
            当前是普通权限，界面同步用不了
          </AlertTitle>
          <AlertDescription>
            <Button
              class="self-start"
              size="sm"
              :disabled="restartPending"
              @click="restartElevated"
            >
              <ShieldCheckIcon data-icon="inline-start" />
              {{ restartPending ? '正在重启…' : '以管理员重启程序' }}
            </Button>
          </AlertDescription>
        </Alert>

        <Separator />

        <div class="flex items-center justify-between gap-4">
          <span class="flex items-center gap-2 text-sm font-medium">
            <ShieldCheckIcon class="text-muted-foreground size-4" />
            关机保护
          </span>
          <Badge :variant="shutdownGuard ? 'secondary' : 'destructive'">
            {{ shutdownGuard ? '已生效' : '未生效' }}
          </Badge>
        </div>

        <Button
          variant="ghost"
          class="h-auto w-full justify-between gap-3 px-2 py-2"
          @click="openProject"
        >
          <span class="flex min-w-0 items-center gap-2">
            <svg
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              stroke-width="2"
              stroke-linecap="round"
              stroke-linejoin="round"
              class="text-muted-foreground size-4 shrink-0"
              aria-hidden="true"
            >
              <path
                d="M15 22v-4a4.8 4.8 0 0 0-1-3.5c3 0 6-2 6-5.5.08-1.25-.27-2.48-1-3.5.28-1.15.28-2.35 0-3.5 0 0-1 0-3 1.5-2.64-.5-5.36-.5-8 0C6 2 5 2 5 2c-.3 1.15-.3 2.35 0 3.5A5.403 5.403 0 0 0 4 9c0 3.5 3 5.5 6 5.5-.39.49-.68 1.05-.85 1.65-.17.6-.22 1.23-.15 1.85v4"
              />
              <path d="M9 18c-4.51 2-5-2-7-2" />
            </svg>
            <span class="truncate text-sm font-medium">{{ projectLabel }}</span>
          </span>
          <ExternalLinkIcon class="text-muted-foreground size-4 shrink-0" />
        </Button>
      </CardContent>
    </Card>

    <!-- 重置 -->
    <Card class="card-sheen lg:col-span-2">
      <CardHeader>
        <CardTitle class="flex items-center gap-2.5">
          <span class="bg-muted text-muted-foreground flex size-7 items-center justify-center rounded-lg">
            <RotateCcwIcon class="size-4" />
          </span>
          重置与清理
        </CardTitle>
      </CardHeader>
      <CardContent class="flex flex-col gap-4">
        <div class="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <div class="min-w-0">
            <p class="text-sm font-medium">恢复默认参数</p>
          </div>
          <Button variant="outline" class="shrink-0 self-start sm:self-auto" @click="resetSettings">
            <RotateCcwIcon data-icon="inline-start" />
            恢复默认
          </Button>
        </div>

        <Separator />

        <div class="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <div class="min-w-0">
            <p class="text-sm font-medium">
              清空游戏列表
              <span class="text-muted-foreground font-normal">（当前 {{ gameCount }} 个）</span>
            </p>
          </div>
          <Button
            variant="outline"
            class="shrink-0 self-start sm:self-auto"
            :disabled="!gameCount"
            @click="clearGames"
          >
            <Trash2Icon data-icon="inline-start" />
            清空列表
          </Button>
        </div>

        <Separator />

        <div class="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <div class="min-w-0">
            <p class="text-sm font-medium">完全重置</p>
          </div>
          <Button variant="destructive" class="shrink-0 self-start sm:self-auto" @click="resetAll">
            <TriangleAlertIcon data-icon="inline-start" />
            完全重置
          </Button>
        </div>
      </CardContent>
    </Card>

  </div>
</template>
