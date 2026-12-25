<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  BanIcon,
  Gamepad2Icon,
  LayoutGridIcon,
  ListIcon,
  RefreshCwIcon,
  RotateCcwIcon,
  Trash2Icon,
  XIcon,
} from '@lucide/vue'
import GameIcon from '@/components/GameIcon.vue'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import {
  Empty,
  EmptyContent,
  EmptyDescription,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
} from '@/components/ui/empty'
import { Switch } from '@/components/ui/switch'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { Tabs, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from '@/components/ui/tooltip'
import { apiCall } from '@/lib/api'
import { notice } from '@/lib/notice'
import { refreshConfig, store } from '@/lib/store'
import { cn } from '@/lib/utils'

type ViewMode = 'list' | 'grid'

const VIEW_KEY = 'leigod.games.view'
const view = ref<ViewMode>(localStorage.getItem(VIEW_KEY) === 'grid' ? 'grid' : 'list')

watch(view, (value) => localStorage.setItem(VIEW_KEY, value))

const picking = ref(false)
const refreshing = ref(false)

const games = computed(() => store.settings?.games ?? [])

async function pickExe() {
  if (picking.value) return
  picking.value = true
  try {
    const r = await apiCall<{ ok: boolean; added: string[]; error?: string }>('pick_exe')
    if (r.error) {
      notice.error('没有添加成功', r.error)
    } else if (r.ok && r.added?.length) {
      notice.success('已添加游戏', r.added.join('、'))
    }
  } catch (e) {
    notice.error('添加失败', String(e))
  } finally {
    picking.value = false
  }
}

async function removeGame(id: string) {
  try {
    await apiCall('remove_game', id)
    notice.success('已从监控列表移除')
  } catch (e) {
    notice.error('移除失败', String(e))
  }
}

async function toggleEnabled(id: string, enabled: boolean) {
  try {
    await apiCall('set_game_enabled', id, enabled)
  } catch (e) {
    notice.error('操作失败', String(e))
  }
}

// ---- 免时长加速名单：在「我的游戏」里按游戏勾选 ----
const freeEnabled = computed({
  get: () => store.settings?.free_blacklist_enabled !== false,
  set: (value: boolean) => {
    void saveFree({ enabled: value })
  },
})
const freeNames = computed(() => store.settings?.free_blacklist ?? [])
const freeDefaults = computed(() => store.settings?.free_blacklist_defaults ?? [])

async function saveFree(patch: { names?: string[]; enabled?: boolean }) {
  try {
    await apiCall('set_free_blacklist', patch.names ?? null, patch.enabled ?? null)
    await refreshConfig()
  } catch (e) {
    notice.error('保存失败', String(e))
    refreshConfig()
  }
}

async function toggleFreeAccel(id: string, enabled: boolean) {
  try {
    await apiCall('set_game_free_accel', id, enabled)
    await refreshConfig()
  } catch (e) {
    notice.error('操作失败', String(e))
  }
}

async function removeFreeName(name: string) {
  await saveFree({ names: freeNames.value.filter((item) => item !== name) })
}

async function restoreFreeDefaults() {
  await saveFree({ names: [...freeDefaults.value] })
}

async function refreshIcons() {
  if (refreshing.value) return
  refreshing.value = true
  try {
    const r = await apiCall<{ count: number }>('refresh_icons')
    await refreshConfig()
    notice.success(
      '正在重新识别图标',
      `已清空图标缓存，${r.count || games.value.length} 个游戏会在几秒内陆续显示`,
    )
    // 后台逐个提取需要点时间，隔一会儿再取两次配置，让图标陆续出现
    setTimeout(() => void refreshConfig(), 1500)
    setTimeout(() => void refreshConfig(), 3500)
  } catch (e) {
    notice.error('刷新图标失败', String(e))
  } finally {
    refreshing.value = false
  }
}
</script>

<template>
  <div class="flex flex-col gap-4">
    <div class="flex flex-wrap items-center justify-between gap-3">
      <div>
        <h2 class="text-lg font-semibold tracking-tight">我的游戏</h2>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <Tabs v-model="view" class="shrink-0">
          <TabsList>
            <TabsTrigger value="list" title="列表模式">
              <ListIcon data-icon="inline-start" />
              列表
            </TabsTrigger>
            <TabsTrigger value="grid" title="图标模式">
              <LayoutGridIcon data-icon="inline-start" />
              图标
            </TabsTrigger>
          </TabsList>
        </Tabs>
        <Button :disabled="picking" @click="pickExe">
          <Gamepad2Icon data-icon="inline-start" />
          {{ picking ? '请在弹出的窗口中选择…' : '手动添加游戏 (选择 exe)' }}
        </Button>
      </div>
    </div>

    <Card class="card-sheen">
      <CardHeader>
        <div class="flex flex-wrap items-start justify-between gap-3">
          <div class="min-w-0">
            <CardTitle>监控列表</CardTitle>
          </div>
          <Button
            variant="ghost"
            size="sm"
            :disabled="refreshing || !games.length"
            @click="refreshIcons"
          >
            <RefreshCwIcon data-icon="inline-start" :class="cn(refreshing && 'animate-spin')" />
            重新识别图标
          </Button>
        </div>
      </CardHeader>
      <CardContent>
        <Empty v-if="!games.length">
          <EmptyHeader>
            <EmptyMedia variant="icon">
              <Gamepad2Icon />
            </EmptyMedia>
            <EmptyTitle>还没有添加游戏</EmptyTitle>
            <EmptyDescription>
              去「扫描添加」页自动扫描磁盘游戏，或点击上方按钮手动选择游戏 exe 文件
            </EmptyDescription>
          </EmptyHeader>
          <EmptyContent>
            <Button variant="outline" :disabled="picking" @click="pickExe">
              <Gamepad2Icon data-icon="inline-start" />
              {{ picking ? '请在弹出的窗口中选择…' : '手动添加' }}
            </Button>
          </EmptyContent>
        </Empty>

        <!-- 图标模式：大窗口卡片 -->
        <div
          v-else-if="view === 'grid'"
          class="grid grid-cols-2 gap-3 sm:grid-cols-3 xl:grid-cols-4"
        >
          <div
            v-for="game in games"
            :key="game.id"
            :class="
              cn(
                'group bg-card/40 relative flex flex-col items-center gap-3 rounded-2xl border p-4 text-center transition-colors',
                game.enabled
                  ? 'hover:border-primary/40 hover:bg-accent/30'
                  : 'opacity-55 grayscale hover:opacity-80',
              )
            "
          >
            <Badge
              v-if="game.free_accel"
              variant="secondary"
              class="bg-destructive/15 text-destructive absolute top-2 left-2 text-[10px]"
            >
              免时长
            </Badge>
            <GameIcon
              :game="game"
              size-class="size-20"
              rounded-class="rounded-2xl"
              fallback-text-class="text-3xl"
            />

            <div class="w-full min-w-0">
              <p class="truncate text-sm leading-tight font-medium" :title="game.name">
                {{ game.name }}
              </p>
              <p
                class="text-muted-foreground mt-1 truncate font-mono text-[11px]"
                :title="game.exes.join(' / ')"
              >
                {{ game.exes[0] }}
              </p>
            </div>

            <div class="mt-auto flex w-full items-center justify-between gap-2">
              <Badge
                :variant="game.source === '手动添加' ? 'outline' : 'secondary'"
                class="max-w-[60%] truncate text-[10px]"
              >
                {{ game.source }}
              </Badge>
              <Switch
                :model-value="game.enabled"
                @update:model-value="(v: boolean) => toggleEnabled(game.id, v)"
              />
            </div>

            <Button
              variant="ghost"
              size="icon-sm"
              class="text-destructive hover:text-destructive absolute top-1.5 right-1.5 opacity-0 transition-opacity group-hover:opacity-100 focus-visible:opacity-100"
              title="从监控列表移除"
              @click="removeGame(game.id)"
            >
              <Trash2Icon />
            </Button>
          </div>
        </div>

        <!-- 列表模式 -->
        <Table v-else>
          <TableHeader>
            <TableRow>
              <TableHead>游戏</TableHead>
              <TableHead class="w-[92px]">来源</TableHead>
              <TableHead class="w-[80px]">启用</TableHead>
              <TableHead class="w-[96px]">免时长</TableHead>
              <TableHead class="w-[60px] text-right">操作</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            <TableRow v-for="game in games" :key="game.id">
              <TableCell class="font-medium">
                <div class="flex items-center gap-3">
                  <GameIcon :game="game" size-class="size-9" />
                  <div class="min-w-0">
                    <p class="truncate">
                      {{ game.name }}
                    </p>
                    <TooltipProvider>
                      <Tooltip>
                        <TooltipTrigger as-child>
                          <p class="text-muted-foreground cursor-default truncate text-xs">
                            {{ game.exes.join(' / ') }}
                          </p>
                        </TooltipTrigger>
                        <TooltipContent side="top">
                          <p class="max-w-80 text-xs">
                            匹配进程：{{ game.exes.join('、') }}
                          </p>
                          <p class="text-muted-foreground mt-1 max-w-80 font-mono text-[11px] break-all">
                            {{ game.install_dir || '未记录安装目录' }}
                          </p>
                        </TooltipContent>
                      </Tooltip>
                    </TooltipProvider>
                  </div>
                </div>
              </TableCell>
              <TableCell>
                <Badge :variant="game.source === '手动添加' ? 'outline' : 'secondary'">
                  {{ game.source }}
                </Badge>
              </TableCell>
              <TableCell>
                <Switch
                  :model-value="game.enabled"
                  @update:model-value="(v: boolean) => toggleEnabled(game.id, v)"
                />
              </TableCell>
              <TableCell>
                <Switch
                  :model-value="!!game.free_accel"
                  @update:model-value="(v: boolean) => toggleFreeAccel(game.id, v)"
                />
              </TableCell>
              <TableCell class="text-right">
                <Button
                  variant="ghost"
                  size="icon-sm"
                  class="text-destructive hover:text-destructive"
                  @click="removeGame(game.id)"
                >
                  <Trash2Icon data-icon="inline-end" />
                </Button>
              </TableCell>
            </TableRow>
          </TableBody>
        </Table>
      </CardContent>
    </Card>

    <!-- 免时长加速名单：按游戏勾选 -->
    <Card class="card-sheen">
      <CardHeader>
        <div class="flex flex-wrap items-start justify-between gap-3">
          <CardTitle class="flex items-center gap-2.5">
            <span class="bg-destructive/15 text-destructive flex size-7 items-center justify-center rounded-lg">
              <BanIcon class="size-4" />
            </span>
            免时长加速名单
          </CardTitle>
          <Switch v-model="freeEnabled" />
        </div>
      </CardHeader>
      <CardContent class="flex flex-col gap-4">
        <div v-if="games.length" class="flex flex-wrap gap-2">
          <Button
            v-for="game in games"
            :key="game.id"
            :variant="game.free_accel ? 'default' : 'outline'"
            size="sm"
            class="max-w-64"
            @click="toggleFreeAccel(game.id, !game.free_accel)"
          >
            <GameIcon :game="game" size-class="size-5" rounded-class="rounded-md" fallback-text-class="text-[10px]" />
            <span class="truncate">{{ game.name }}</span>
          </Button>
        </div>
        <p v-else class="text-muted-foreground text-sm">还没有游戏</p>

        <div v-if="freeNames.length || freeDefaults.length" class="flex flex-wrap items-center gap-2">
          <Badge v-for="item in freeNames" :key="item" variant="secondary" class="gap-1 pr-1">
            {{ item }}
            <Button
              variant="ghost"
              size="icon-xs"
              class="text-muted-foreground -mr-0.5 rounded-full"
              :aria-label="`移除 ${item}`"
              @click="removeFreeName(item)"
            >
              <XIcon class="size-3" />
            </Button>
          </Badge>
          <Button
            variant="ghost"
            size="sm"
            :disabled="!freeDefaults.length"
            @click="restoreFreeDefaults"
          >
            <RotateCcwIcon data-icon="inline-start" />
            恢复默认
          </Button>
        </div>
      </CardContent>
    </Card>
  </div>
</template>
