"""游戏进程监控：退出游戏后自动暂停雷神加速时长。"""

from __future__ import annotations

import os
import re
import threading
import time
import traceback

import psutil

import client_ui
import leigod as leigod_mod
import leigod_local
import sdk_control


def _norm_dir(path: str) -> str:
    """目录比较用的规范化（Windows 大小写不敏感）。"""
    return os.path.normcase(os.path.normpath(path or "")) if path else ""


# 黑名单名称比较：忽略大小写、空格和常见分隔符（`Steam商店|社区` == `steam商店社区`）
_FREE_NAME_STRIP = re.compile(r"[\s|｜/\\·・\-—_,，、()（）\[\]【】]+")


def _norm_free_name(name: str) -> str:
    return _FREE_NAME_STRIP.sub("", str(name or "").strip().lower())


def _match_free_name(name: str, entries) -> bool:
    """名称是否命中黑名单：先精确比，再允许长度 ≥ 4 的「包含 / 被包含」。"""
    target = _norm_free_name(name)
    if not target:
        return False
    for entry in entries or []:
        key = _norm_free_name(str(entry))
        if not key:
            continue
        if target == key:
            return True
        if len(key) >= 4 and (key in target or target in key):
            return True
    return False


# 这些进程名太通用，几乎每个软件都可能有一个。
# 光按名字相等就认，会把「别的程序的 ffmpeg.exe」「WeGame 的 launcher.exe」算成游戏在跑；
# 再叠加下面的前缀匹配，`ffmpeg.exe` 甚至会命中 `ffmpeg_x64.exe`、`ffmpeg-n7.1.exe`。
# 后果非常隐蔽：右侧一直显示「游戏运行中」，状态机永远进不了宽限期 → 时长一直不停。
_GENERIC_STEMS = frozenset({
    "launcher", "ffmpeg", "ffprobe", "update", "updater", "client", "server",
    "game", "games", "setup", "install", "installer", "helper", "proxy",
    "service", "start", "startup", "main", "play", "run", "tool", "tools",
    "test", "crash", "report", "unins", "engine", "editor", "config",
    "bootstrap", "patch", "checker", "shipping", "bin", "app",
})


def _is_generic(stem: str) -> bool:
    return stem in _GENERIC_STEMS


def _under_dir(exe_path: str, install_dir: str) -> bool:
    """进程可执行文件是否落在游戏安装目录里。"""
    if not exe_path or not install_dir:
        return False
    prefix = install_dir.rstrip("\\") + "\\"
    return os.path.normcase(os.path.normpath(exe_path)).startswith(prefix)


def _process_matches(procs: dict[str, str], exes, install_dir: str = "") -> bool:
    """进程名是否命中候选列表。

    先精确比，再退一步比「主名」：雷神日志里常写 `TslGame.exe`，
    实际跑的可能是 `TslGame-Win64-Shipping.exe`，只做相等会漏判。
    主名至少 6 个字符才允许前缀匹配，避免 `game.exe` 这种误伤。

    通用名（launcher / ffmpeg / update …）例外：只有它确实在游戏安装目录下才算。
    否则只要机器上任何程序跑了个叫 launch 的进程，这个游戏就被判成「在玩」，
    而「在玩」会让状态机一直停在 PLAYING，永远不会自动暂停——这个 bug 极难自查。
    """
    names = [str(e).lower() for e in (exes or []) if e]
    for name in names:
        stem = name[:-4] if name.endswith(".exe") else name
        generic = _is_generic(stem)
        if name in procs:
            if not generic or _under_dir(procs[name], install_dir):
                return True
        if len(stem) >= 6 and not generic:
            for proc_name, proc_path in procs.items():
                if not proc_name.startswith(stem):
                    continue
                # 前缀命中同样要求「不是别处的同名壳」：能给路径就校验路径
                if install_dir and proc_path and not _under_dir(proc_path, install_dir):
                    continue
                return True
    return False


# 挂在这些进程下的「假游戏进程」：反作弊/崩溃上报/启动器，游戏退出了它们可能还活着，
# 按安装目录前缀匹配时会把它们误认成「游戏还在跑」。
_BACKGROUND_EXE = re.compile(
    r"(battleye|be_?service|easyanticheat|eac_|anticheat|crashreport|crashhandler|"
    r"crashpad|launcher|steamwebhelper|gameoverlayui|vgc|vgtray|sguard|ace-|ace_|"
    r"execpubg|unins|update|helper)",
    re.IGNORECASE,
)


class Monitor(threading.Thread):
    IDLE = "idle"
    PLAYING = "playing"
    GRACE = "grace"

    def __init__(self, cfg, client: leigod_mod.LeigodClient, watcher: "leigod_local.LeigodLocalWatcher | None" = None):
        super().__init__(daemon=True, name="leigod-monitor")
        self.cfg = cfg
        self.client = client
        self.watcher = watcher
        self.stop_event = threading.Event()
        self._lock = threading.RLock()

        self.state = self.IDLE
        self.running_games: list[str] = []
        self.grace_deadline: float | None = None
        # 宽限期内出现了但没被雷神加速的游戏（只用于上报去重，不影响状态机）
        self._grace_ignored: list[str] = []
        # 看门狗互保：上次检查看门狗是否存活的时间戳（60 秒节流）
        self._watch_checked_at = 0.0
        self.leigod_status = {
            "configured": False,
            "token_valid": None,  # None=未知
            "paused": None,
            "username": "",
            "expire_text": "",
            "remain_text": "",
            "remain_seconds": 0,
            "last_error": "",
        }
        # 雷神客户端本地状态：是否在加速 / 加速的是哪个游戏
        self.accel_status = {
            "client_running": False,
            "log_found": False,
            "accelerating": False,
            "game_name": "",
            "game_id": "",
            "line_name": "",
            "exes": [],
            "auto_added": "",
            # 客户端标记 isFreeTime / 命中黑名单：不消耗时长的免费加速，不算「在玩」
            "free_time": False,
            "free_blacklisted": False,
        }
        self._last_pause_attempt = 0.0
        self._last_recover_try = 0.0
        self._info_tick = 0
        self._no_token_reported = False
        # 已经为哪一次加速会话做过「残留加速」暂停（防同一次会话反复触发）
        self._paused_accel_game = ""
        self._blind_reported = ""
        self._auto_handled: set[str] = set()  # 已自动处理过的加速游戏名（避免重复写事件）
        # 客户端这一刻只报了「正在加速」，进程名/启动路径还没解析出来时的重试计数。
        # 之前一失手就记进 _auto_handled，导致永远不再重试、还误报「请手动添加」。
        self._auto_misses: dict[str, int] = {}
        # 客户端会话同步（让界面立刻显示未加速）是否已经在跑
        self._sync_running = False
        # 「已经排了同步、但线程还没跑起来」的窗口期也要挡住：两条路径同时起
        # 线程会各点一次，第二次点的可能就是「开始时长」。
        self._sync_scheduled = False
        self._sync_lock = threading.Lock()
        # 这一次暂停的界面同步是否已经做过（成功/失败都算，避免反复点击）
        self._ui_sync_done = False
        # 上次自动同步界面的时间戳 + 本轮失败次数：
        # 防止「同步完界面已经变蓝，又被下一轮当成没同步」再点一次——
        # 那一下点的是「开始时长」，会把时长重新开始计费。
        self._ui_sync_at = 0.0
        self._ui_sync_fail = 0
        self._last_auto_try = 0.0
        # 暂停后做一次「剩余时长有没有继续减少」的复核，把结论写进日志
        self._pause_verify: dict | None = None
        # 关机保护：暂停接口同一时刻只允许一个线程在打
        self._pause_lock = threading.Lock()
        # 上次没走正常退出（关机/断电/强杀）→ 本次启动先补一次暂停
        self._catchup_pending = False
        self._catchup_reason = ""
        # 「客户端只报了在加速谁、没给进程名」已经硬撑了多久（超时就按已退出处理）
        self._blind_key = ""
        self._blind_since = 0.0
        self._blind_timed_out = False
        # 当前这次「免费加速」会话是否已经记过事件（同一会话只提示一次）
        self._free_key = ""

    # ---------- 对外 ----------
    def stop(self):
        self.stop_event.set()

    def note_paused(self, paused: bool, error: str = ""):
        with self._lock:
            self.leigod_status["paused"] = paused
            if error or not self.leigod_status.get("last_error"):
                self.leigod_status["last_error"] = error

    def arm_startup_catchup(self, pending: dict | None, dirty_exit: bool):
        """上次没来得及暂停（关机时没发出去 / 断电 / 强杀）→ 本次启动补一次。

        pending 是关机前写下的标记，dirty_exit 是「进程没走正常退出」的证据。
        两者任一成立就武装起来，第一个 tick 立刻判定，不再等宽限期。
        """
        if not pending and not dirty_exit:
            return
        self._catchup_pending = True
        reason = (pending or {}).get("reason") or ""
        if reason:
            self._catchup_reason = f"{reason}时"
        else:
            self._catchup_reason = "上次异常退出时"

    def pause_for_exit(self, reason: str, budget: float = 3.0) -> bool:
        """关机 / 注销 / 睡眠前的紧急暂停：同步、带时间预算、绕开状态机。

        系统只给几秒钟，所以这里不排队、不等下一次 tick，直接打接口；
        成功就清掉待补标记，失败则把标记留着，下次启动第一时间补。
        """
        if not self.client.has_credentials():
            return False
        paused = self.leigod_status.get("paused")
        if paused is True:
            return True
        if paused is None and not self.accel_status.get("accelerating"):
            # 既没有服务器状态、也没有客户端在加速的证据，没什么可停的
            return False
        if not self._pause_lock.acquire(timeout=0.6):
            return False
        try:
            self.cfg.mark_pending_pause(reason)
            try:
                ok, msg = leigod_mod.call_pause(self.client, timeout=max(1.2, float(budget) - 0.6))
            except Exception as exc:  # noqa: BLE001
                self.cfg.add_event("pause_error", f"{reason}前自动暂停失败：{exc}")
                return False
            if not ok:
                self.cfg.add_event("pause_error", f"{reason}前自动暂停未确认成功")
                return False
            self.cfg.clear_pending_pause()
            with self._lock:
                self.leigod_status["paused"] = True
                self.leigod_status["last_error"] = ""
                self._info_tick = 0
                self._paused_accel_game = (
                    f"{self.accel_status.get('game_name', '')}#{self.accel_status.get('game_id', '')}"
                )
            self.cfg.add_event(
                "pause_shutdown",
                f"{reason}前已自动暂停雷神加速时长" + (f"（{msg}）" if msg else ""),
            )
            return True
        finally:
            self._pause_lock.release()

    def pause_on_suspend(self, budget: float = 2.0) -> bool:
        """睡眠/休眠：只在「没有受监控游戏在跑」时暂停（还在玩就别乱停）。"""
        with self._lock:
            running = list(self.running_games)
        if running:
            return False
        return self.pause_for_exit("睡眠/休眠", budget)

    def reset_runtime(self, clear_account: bool = False):
        """配置被重置后清理运行时状态，避免界面还挂着旧的判定结果。

        clear_account=True 时连账号相关的展示一起抹掉（令牌已被删除）。
        """
        with self._lock:
            self.state = self.IDLE
            self.running_games = []
            self.grace_deadline = None
            self._grace_ignored = []
            self._paused_accel_game = ""
            self._blind_reported = ""
            self._auto_handled.clear()
            self._auto_misses.clear()
            self._last_auto_try = 0.0
            self._pause_verify = None
            self._ui_sync_done = False
            self._ui_sync_at = 0.0
            self._ui_sync_fail = 0
            self._no_token_reported = False
            self._catchup_pending = False
            self._catchup_reason = ""
            self._last_pause_attempt = 0.0
            self._blind_key = ""
            self._blind_since = 0.0
            self._blind_timed_out = False
            self._free_key = ""
            self.accel_status["free_time"] = False
            self.accel_status["free_blacklisted"] = False
            if clear_account:
                self.leigod_status.update({
                    "configured": False,
                    "token_valid": None,
                    "paused": None,
                    "username": "",
                    "expire_text": "",
                    "remain_text": "",
                    "remain_seconds": 0,
                    "last_error": "",
                })

    def snapshot(self) -> dict:
        with self._lock:
            grace_remaining = 0
            if self.state == self.GRACE and self.grace_deadline:
                grace_remaining = max(0, int(self.grace_deadline - time.time()))
            return {
                "state": self.state,
                "running_games": list(self.running_games),
                "grace_remaining": grace_remaining,
                "interval": int(self.cfg.get("interval")),
                "grace_seconds": int(self.cfg.get("grace_seconds")),
                "leigod": dict(self.leigod_status),
                "accel": dict(self.accel_status),
            }

    # ---------- 主循环 ----------
    def run(self):
        while not self.stop_event.is_set():
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self.leigod_status["last_error"] = f"监控线程异常：{exc}"
            self.stop_event.wait(max(1, int(self.cfg.get("interval"))))

    def _ensure_watcher(self):
        """互保：本程序在跑，看门狗就不该缺席。

        看门狗负责「雷神一启动就拉起本程序」，本程序反过来保证看门狗活着。
        任意一方被人为关掉或崩掉，另一方下一轮会把对方补回来。
        只在开关打开时生效，60 秒节流（进程枚举本身很便宜，但没必要每 5 秒查）。
        """
        try:
            if not self.cfg.get("watch_leigod"):
                return
            now = time.time()
            if now - self._watch_checked_at < 60.0:
                return
            self._watch_checked_at = now
            import autostart

            if autostart.watch_process_running():
                return
            if autostart.start_watcher_now():
                self.cfg.add_event("watcher_respawn", "看门狗不在运行，已自动补起")
        except Exception:  # noqa: BLE001
            # 补看门狗失败不该影响监控主流程
            traceback.print_exc()

    def tick(self):
        self._ensure_watcher()
        self._refresh_info_if_due()
        self._maybe_sync_ui()
        local = self._poll_local() or {}
        procs = self._snapshot_processes()
        running = self._match_games(procs)

        now = time.time()
        accel_game = (local.get("game_name") or "").strip()
        accel_id = str(local.get("game_id") or "")
        accel_on = bool(local.get("accelerating")) and bool(accel_game)
        # 免费加速（不消耗时长）：客户端标了 isFreeTime，或命中免时长加速名单。
        # 这种加速不是「在玩游戏」——不能当成在玩去自动恢复时长，也不能自动收录成游戏。
        free_accel = accel_on and self._is_free_accel(local, accel_game)
        with self._lock:
            self.accel_status["free_time"] = bool(local.get("free_time"))
            self.accel_status["free_blacklisted"] = bool(free_accel)
        if free_accel:
            self._report_free(accel_game, accel_id)
        else:
            self._free_key = ""
        accel_exes = [str(e).lower() for e in (local.get("game_processes") or []) if e]
        accel_dir = ""

        if free_accel:
            # 免费加速项：不关联游戏、不当作在玩、不自动收录
            accel_proc = False
            accel_blind = False
            self._blind_reset()
        else:
            # 客户端只写了「在加速谁」，没给进程名 → 没有 exe 就没法验证游戏还在不在跑。
            # 旧逻辑在这种情况下直接「相信在加速 = 在玩」，于是游戏退了也永远停在 playing，
            # 时长一直烧（就是「退了不暂停」的现场）。现在先想办法把雷神的目标对上号：
            #   ① 以前关联过（accel_ids / accel_names）→ 直接用那个游戏的 exe 验证；
            #   ② 此刻机器上只有一个受监控的游戏在跑 → 那就是它，当场关联并落盘。
            if accel_on and not accel_exes:
                linked = self._linked_accel_game(accel_game, accel_id)
                if not linked and len(running) == 1 and running[0].get("id"):
                    linked = self._link_running_game(accel_game, accel_id, running[0])
                if linked:
                    accel_exes = [str(e).lower() for e in (linked.get("exes") or []) if e]
                    accel_dir = linked.get("install_dir") or ""
                    # 界面上的「进程」一栏跟着显示实际用来判定的进程，便于自查
                    with self._lock:
                        self.accel_status["exes"] = list(accel_exes)

            # 雷神记下了这个游戏的进程名，且这些进程确实在跑 → 也算「在玩」
            # （雷神叫「绝地求生」，Steam 里叫「PUBG: BATTLEGROUNDS」，光比名字对不上）
            accel_proc = accel_on and _process_matches(procs, accel_exes, accel_dir)
            # 仍然一点进程线索都没有：只能暂时相信「正在加速 = 在玩」，但必须带时限
            accel_blind = accel_on and not accel_exes
            if accel_blind:
                accel_blind = self._blind_still_trusted(accel_game, accel_id, now)
            else:
                self._blind_reset()

        # 加速中的游戏不在监控列表里 → 反查安装目录自动收录。
        # 刚点加速那几秒客户端还没把进程名/launch_path 写进日志，所以隔几秒重试几轮，
        # 别一次拿不到就判死刑（也别一直空转去遍历进程）。
        if accel_on and not free_accel and (now - self._last_auto_try) >= 5:
            self._last_auto_try = now
            self._ensure_accelerated_game(local, accel_game)

        names = [g["name"] for g in running]
        if accel_proc and not names:
            names.append(accel_game)
        if accel_blind and not names:
            names.append(accel_game)
            self._report_blind(accel_game)

        # 上次没来得及暂停（关机被带走/断电/强杀）→ 第一个 tick 立刻补，
        # 不再等宽限期；只有确认「此刻没在玩」才动手。
        if self._catchup_pending:
            self._catchup_pending = False
            server_active = self.leigod_status.get("paused") is False
            if not names and (server_active or accel_on):
                self.cfg.add_event(
                    "startup_pause",
                    f"{self._catchup_reason or '上次'}没来得及暂停"
                    + (f"「{accel_game}」" if accel_game else "")
                    + "，本次启动立即补暂停",
                )
                self._try_pause(force=True)
                return

        with self._lock:
            if names:
                # 宽限期内冒出新的进程，不能一律当成「继续玩」，要分两种情况：
                #   ① 雷神确实在加速它（或正在加速但拿不到进程名）→ 真的换游戏了，
                #      取消暂停，切到新游戏继续检测；
                #   ② 雷神没加速它（顺手开了单机、别的平台、压根没点加速）→
                #      暂停意图不变，宽限期照常走完，到点依然暂停。
                accel_covers = bool(accel_proc or accel_blind)

                # 只要「有游戏在跑」但雷神没在加速它，时长就该停，不能一直当 PLAYING。
                #   ① 宽限期内开了别的游戏（雷神没加速）→ 暂停意图不变，到点照常暂停；
                #   ② 更隐蔽的一种：雷神还在给一个「早就退了」的游戏计时，
                #      此时屏幕前在跑的是另一个没加速的游戏。旧逻辑看到有进程就判 PLAYING，
                #      于是永远进不了宽限期——表现就是「等了半天时长一秒没停，白烧」。
                # 两种都走宽限期：期间用户在雷神里点了加速 → 下一轮 accel_covers 为真，
                # 自动取消暂停（grace_cancelled），所以不会误停正在玩的游戏。
                pause_later = not accel_covers and (
                    self.state == self.GRACE
                    or (accel_on and self.leigod_status.get("paused") is not True)
                )
                if pause_later:
                    self.running_games = names
                    if self.state != self.GRACE:
                        self.state = self.GRACE
                        self.grace_deadline = now + max(0, int(self.cfg.get("grace_seconds")))
                        self._grace_ignored = list(names)
                        if accel_on:
                            self.cfg.add_event(
                                "accel_stale",
                                f"雷神还在加速「{accel_game}」，但该游戏没在运行；"
                                f"现在跑的是 " + "、".join(names) + "，宽限期后暂停",
                            )
                        else:
                            self.cfg.add_event(
                                "grace_ignored",
                                "宽限期内检测到未加速的游戏：" + "、".join(names)
                                + "，仍按原计划暂停",
                            )
                        return
                    if names != self._grace_ignored:
                        self._grace_ignored = list(names)
                        self.cfg.add_event(
                            "grace_ignored",
                            "宽限期内检测到未加速的游戏：" + "、".join(names)
                            + "，仍按原计划暂停",
                        )
                    # 宽限期该到点就到点：不能因为「有进程在跑」就永远跳过暂停
                    if self.grace_deadline is not None and now >= self.grace_deadline:
                        self._try_pause()
                    return

                # 时长已经是暂停态，用户只是在玩没加速的游戏：保持暂停不动。
                # 否则会先被判成 PLAYING，等他关掉游戏再排一轮宽限期、重复调暂停接口；
                # 更糟的是 _maybe_recover 会把时长又跑起来，白白流走。
                if (
                    self.state == self.IDLE
                    and self.leigod_status.get("paused") is True
                    and not accel_covers
                ):
                    return

                first_start = self.state != self.PLAYING
                was_grace = self.state == self.GRACE
                self.running_games = names
                self.state = self.PLAYING
                self.grace_deadline = None
                self._paused_accel_game = ""
                self._grace_ignored = []
                if first_start:
                    if was_grace:
                        self.cfg.add_event(
                            "grace_cancelled",
                            "宽限期内雷神开始加速 " + "、".join(names) + "，已取消暂停",
                        )
                    else:
                        self.cfg.add_event("game_start", "检测到游戏运行：" + "、".join(names))
                if self.cfg.get("auto_recover"):
                    self._maybe_recover()
                return

            self.running_games = []
            self._grace_ignored = []

            if self.state == self.PLAYING:
                self.state = self.GRACE
                self.grace_deadline = now + max(0, int(self.cfg.get("grace_seconds")))
                self.cfg.add_event("game_exit", "游戏已退出，宽限期倒计时开始")
                return

            if self.state == self.GRACE:
                if self.grace_deadline is not None and now >= self.grace_deadline:
                    self._try_pause()
                return

            # 剩下的情况：当前没在玩，但雷神还在加速（通常是游戏早退了、客户端没停）。
            # 关键：**加速状态本身不算在玩**，否则永远进不了暂停流程——这正是旧版的 bug。
            # 免费加速（Steam商店|社区）不消耗时长，不需要也不应该去暂停。
            if accel_on and not free_accel and not accel_blind and self.leigod_status.get("paused") is not True:
                if self._paused_accel_game == f"{accel_game}#{local.get('game_id') or ''}":
                    return  # 这次加速会话已经暂停过，别反复触发
                self.state = self.GRACE
                self.grace_deadline = now + max(0, int(self.cfg.get("grace_seconds")))
                self.cfg.add_event(
                    "orphan_accel",
                    f"雷神仍在加速「{accel_game}」，但没检测到它的游戏进程，宽限期后自动暂停",
                )

    def _report_blind(self, game: str):
        """客户端没给进程名，只能靠「正在加速」判断，提示一次便于排查。"""
        if self._blind_reported == game:
            return
        self._blind_reported = game
        keep = max(1, int(self.cfg.get("blind_keep_minutes") or 30))
        self.cfg.add_event(
            "accel_blind",
            f"雷神正在加速「{game}」，但客户端没提供它的进程名，暂时按「在玩」处理；"
            f"若 {keep} 分钟后仍拿不到进程线索，会按「已退出」自动暂停",
        )

    # ---------- 免时长加速名单 ----------
    def _is_free_accel(self, local: dict, accel_game: str) -> bool:
        """这次加速是不是「不消耗时长」的免费加速。

        三个来源任一成立即可：
        ① 客户端日志里自己标的 isFreeTime=true（最准，雷神新加的免费项也能覆盖）；
        ② 加速名称命中免时长加速名单（默认内置 Steam商店|社区）；
        ③ 加速目标对应到「我的游戏」里标记了免费加速的游戏（按游戏选择，最准确）。
        黑名单总开关关掉后，三者都不再生效。
        """
        if not self.cfg.get("free_blacklist_enabled"):
            return False
        if local.get("free_time"):
            return True
        if self._matches_free_blacklist(accel_game):
            return True
        return self._free_accel_game_hit(local, accel_game)

    def _free_accel_game_hit(self, local: dict, accel_game: str) -> bool:
        """加速目标是不是「我的游戏」里标了免费加速的那个游戏。

        优先用进程名对上号（最准），其次用已记录的雷神名/game_id 对应关系，
        最后按游戏名或雷神叫法做规范化精确匹配。
        """
        free_games = [g for g in (self.cfg.get("games") or []) if g.get("free_accel")]
        if not free_games:
            return False
        accel_id = str(local.get("game_id") or "")
        linked = self._linked_accel_game(accel_game, accel_id)
        if linked and linked.get("free_accel"):
            return True
        proc_set = {str(e).lower() for e in (local.get("game_processes") or []) if e}
        if proc_set:
            for game in free_games:
                if proc_set & {str(e).lower() for e in (game.get("exes") or []) if e}:
                    return True
        key = _norm_free_name(accel_game)
        if not key:
            return False
        for game in free_games:
            names = [game.get("name") or ""] + [str(x) for x in (game.get("accel_names") or [])]
            if any(_norm_free_name(n) == key for n in names if n):
                return True
        return False

    def _matches_free_blacklist(self, name: str) -> bool:
        if not self.cfg.get("free_blacklist_enabled"):
            return False
        return _match_free_name(name, self.cfg.get("free_blacklist") or [])

    def _report_free(self, game: str, game_id: str):
        """同一次免费加速会话只记一条事件，便于用户知道为什么没开时长。"""
        key = f"{game}#{game_id}"
        if self._free_key == key:
            return
        self._free_key = key
        self.cfg.add_event(
            "free_ignored",
            f"雷神正在免时长加速「{game}」（不消耗时长），已忽略，不会自动开启时长",
        )

    # ---------- 「雷神在加速的是哪个游戏」 ----------
    def _linked_accel_game(self, accel_name: str, accel_id: str):
        """查以前记下的对应关系（雷神名 / game_id → 监控列表里的游戏）。"""
        finder = getattr(self.cfg, "find_by_accel", None)
        if not finder:
            return None
        try:
            return finder(accel_name, accel_id)
        except Exception:  # noqa: BLE001
            return None

    def _link_running_game(self, accel_name: str, accel_id: str, game: dict):
        """把雷神的游戏和「此刻唯一在跑的受监控游戏」对上号并落盘。

        客户端不给进程名时这是最可靠的线索：机器上只有一个受监控的游戏在跑，
        那雷神加速的只能是它。对上号之后就能用它的 exe 判断游戏退没退，
        不用再靠「正在加速」硬撑。
        """
        linker = getattr(self.cfg, "link_accel", None)
        if not linker or not game or not game.get("id"):
            return None
        try:
            entry = linker(game.get("id"), accel_id, accel_name)
        except Exception:  # noqa: BLE001
            return None
        if not entry:
            return None
        exes = "、".join(entry.get("exes") or []) or "安装目录内的进程"
        self.cfg.add_event(
            "accel_linked",
            f"雷神加速的「{accel_name}」已对应到「{entry.get('name')}」，"
            f"之后按 {exes} 判断游戏是否退出",
        )
        return entry

    def _link_known_game(self, game: dict, accel_name: str, accel_id: str):
        """同一个游戏两边叫法不同时补一条对应关系（幂等，不重复写事件）。"""
        if not game:
            return
        already = self._linked_accel_game(accel_name, accel_id)
        if already and already.get("id") == game.get("id"):
            return
        linker = getattr(self.cfg, "link_accel", None)
        if not linker:
            return
        try:
            entry = linker(game.get("id"), accel_id, accel_name)
        except Exception:  # noqa: BLE001
            return
        if entry and (entry.get("name") or "") != (accel_name or ""):
            self.cfg.add_event(
                "accel_linked",
                f"雷神加速的「{accel_name}」已对应到「{entry.get('name')}」（同一个游戏），"
                "之后按它的进程判断游戏是否退出",
            )

    def _blind_still_trusted(self, accel_game: str, accel_id: str, now: float) -> bool:
        """完全没有进程线索时，「正在加速」还能不能当成「在玩」。

        可以，但有时限（blind_keep_minutes，默认 30 分钟）。雷神客户端在某些游戏上
        只写 start-acc、不给进程名/启动路径，此时本程序真的看不到游戏进程；
        旧逻辑会一直当「在玩」，游戏退了时长也照烧。现在超过时限就按「已退出」处理，
        走宽限期暂停——宁可多停一次，也别让时长白流。
        """
        key = f"{accel_game}#{accel_id}"
        if getattr(self, "_blind_key", "") != key:
            self._blind_key = key
            self._blind_since = now
            self._blind_timed_out = False
        keep = max(1, int(self.cfg.get("blind_keep_minutes") or 30)) * 60
        if now - getattr(self, "_blind_since", now) < keep:
            return True
        if not getattr(self, "_blind_timed_out", False):
            self._blind_timed_out = True
            self.cfg.add_event(
                "blind_timeout",
                f"雷神在加速「{accel_game}」，但 {keep // 60} 分钟都拿不到它的进程线索，"
                "按「游戏已退出」处理并暂停时长"
                "（可在游戏页添加该游戏的 exe，之后就能准确判断）",
            )
        return False

    def _blind_reset(self):
        self._blind_key = ""
        self._blind_since = 0.0
        self._blind_timed_out = False

    # ---------- 雷神客户端状态 ----------
    def _poll_local(self) -> dict | None:
        if not self.watcher:
            return None
        try:
            local = self.watcher.poll()
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self.leigod_status["last_error"] = f"读取雷神客户端状态失败：{exc}"
            return None
        with self._lock:
            self.accel_status.update({
                "client_running": bool(local.get("client_running")),
                "log_found": bool(local.get("log_found")),
                "accelerating": bool(local.get("accelerating")),
                "game_name": local.get("game_name") or "",
                "game_id": local.get("game_id") or "",
                "line_name": local.get("line_name") or "",
                "exes": list(local.get("game_processes") or []),
                "free_time": bool(local.get("free_time")),
            })
        # 新出现一个「正在加速」的游戏 → 若不在监控列表里，自动识别并加入
        new_game = self.watcher.take_new_game()
        if new_game:
            self._ensure_accelerated_game(local, new_game)
        return local

    def _mark_auto_done(self, name: str):
        self._auto_handled.add(name)
        self._auto_misses.pop(name, None)

    def _ensure_accelerated_game(self, local: dict, name: str):
        """雷神加速的游戏不在列表里 → 反查安装目录并自动加入监控。"""
        if name in self._auto_handled:
            return
        if self._is_free_accel(local, name):
            # 免费加速项（Steam商店|社区）不是游戏，别收录进监控列表
            self._mark_auto_done(name)
            return
        exes = list(local.get("game_processes") or [])
        install_dir = ""

        # 1) 用日志里的进程名去正在运行的进程里反查 exe 路径
        for exe_name in exes:
            for proc in psutil.process_iter(["name", "exe"]):
                if (proc.info.get("name") or "").lower() != exe_name:
                    continue
                path = proc.info.get("exe") or ""
                if path:
                    install_dir = leigod_local.guess_install_dir(path)
                    break
            if install_dir:
                break

        # 2) 用 launch_path 找游戏目录：Steam 是 appid，本地 exe 路径能直接反查
        if not install_dir:
            launch = local.get("launch_path") or ""
            install_dir = leigod_local.steam_dir_from_launch(launch)
            if not install_dir and re.match(r"^[a-zA-Z]:[\\/]", launch):
                install_dir = leigod_local.guess_install_dir(launch)

        # 已经收录过就别重复添加：雷神叫「绝地求生」，Steam 里叫「PUBG: BATTLEGROUNDS」，
        # 光比名字会重复，所以再按安装目录 / 进程名做一次判断；命中就顺手把「雷神名」
        # 记到这个游戏名下，下次客户端不给进程名时也能按 exe 验证。
        target_dir = _norm_dir(install_dir)
        exe_set = {e.lower() for e in exes if e}
        accel_id = str(local.get("game_id") or "")
        for game in self.cfg.get("games") or []:
            same_name = (game.get("name") or "").strip().lower() == name.strip().lower()
            game_dir = _norm_dir(game.get("install_dir") or "")
            same_dir = bool(target_dir and game_dir and target_dir == game_dir)
            same_exe = bool(exe_set & {e.lower() for e in (game.get("exes") or [])})
            if not (same_name or same_dir or same_exe):
                continue
            self._mark_auto_done(name)
            if not same_name:
                self._link_known_game(game, name, accel_id)
            return

        if not exes and not install_dir:
            # 客户端只报了「正在加速」，既没进程名也没 launch_path。
            # 这种时候**什么都做不了**：没线索就没法加进列表。
            # 旧版约 30 秒后弹一条「没能识别到安装目录，请手动添加」——但常见情况是
            # 这个游戏其实早就在列表里（雷神叫「绝地求生」，列表里叫「PUBG: BATTLEGROUNDS」），
            # 于是每次开加速都刷一条红色「识别失败」，纯属误报。
            # 「还在不在玩」这件事由 accel_blind 兜住：先信一小会儿，超时按已退出暂停。
            misses = self._auto_misses.get(name, 0) + 1
            self._auto_misses[name] = misses
            if misses >= 6:
                self._mark_auto_done(name)
            return
        self._mark_auto_done(name)

        entry = self.cfg.add_game({
            "name": name,
            "source": "自动识别",
            "install_dir": install_dir,
            "exes": exes,
        })
        if entry:
            with self._lock:
                self.accel_status["auto_added"] = name
            # add_game 会按安装目录合并：雷神的叫法和列表里的叫法不同时，条目已经是老条目，
            # 这时补一条「对应关系」，别让界面出现两个同一目录的游戏。
            if (entry.get("name") or "").strip().lower() != name.strip().lower():
                self._link_known_game(entry, name, accel_id)
                self.cfg.add_event(
                    "auto_add",
                    f"雷神正在加速「{name}」，与已监控的「{entry.get('name')}」是同一个游戏"
                    f"（{install_dir}），已合并监控",
                )
            elif install_dir:
                message = f"雷神正在加速「{name}」，已自动识别安装目录并加入监控（{install_dir}）"
                self.cfg.add_event("auto_add", message)
            else:
                message = f"雷神正在加速「{name}」，已按进程名自动加入监控"
                self.cfg.add_event("auto_add", message)

    # ---------- 内部 ----------
    def _snapshot_processes(self) -> dict[str, str]:
        procs: dict[str, str] = {}
        try:
            for proc in psutil.process_iter(["name", "exe"]):
                info = proc.info
                name = (info.get("name") or "").lower()
                if not name:
                    continue
                exe = (info.get("exe") or "").lower()
                procs.setdefault(name, exe)
        except Exception:  # noqa: BLE001
            pass
        return procs

    def _match_games(self, procs: dict[str, str]) -> list[dict]:
        running = []
        for game in self.cfg.get("games") or []:
            if not game.get("enabled", True):
                continue
            # 黑名单里的「游戏」（误收录的 Steam商店|社区）或标了免费加速的游戏，一律不算在玩
            if game.get("free_accel") or self._matches_free_blacklist(game.get("name") or ""):
                continue
            exes = {str(e).lower() for e in (game.get("exes") or []) if e}
            install_dir = _norm_dir(game.get("install_dir") or "")
            hit = _process_matches(procs, exes, install_dir)
            if not hit and install_dir:
                prefix = install_dir.rstrip("\\") + "\\"
                for exe_name, exe_path in procs.items():
                    if not exe_path or _BACKGROUND_EXE.search(exe_name):
                        continue
                    if os.path.normcase(os.path.normpath(exe_path)).startswith(prefix):
                        hit = True
                        break
            if hit:
                running.append(game)
        return running

    def _refresh_info_if_due(self):
        has_cred = self.client.has_credentials()
        with self._lock:
            self.leigod_status["configured"] = bool(has_cred)
        if not has_cred:
            return
        self._info_tick += 1
        if self._info_tick % 6 != 1:  # 首次立即，其后每 ~30 秒
            return
        try:
            info = self.client.user_info()
            formatted = leigod_mod.format_info(info)
            with self._lock:
                self.leigod_status.update({
                    "token_valid": True,
                    "paused": formatted["paused"],
                    "username": formatted["username"],
                    "expire_text": formatted["expire_text"],
                    "remain_text": formatted["remain_text"],
                    "remain_seconds": formatted["remain_seconds"],
                    "last_error": "",
                })
            self._check_pause_effective()
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            with self._lock:
                self.leigod_status["token_valid"] = not leigod_mod.looks_auth_error(msg)
                self.leigod_status["last_error"] = msg

    def arm_pause_verify(self):
        """暂停成功后调一次：60 秒后复核剩余时长有没有继续减少。

        雷神客户端界面只认它自己的加速会话，调了暂停接口之后它照样显示「加速中」、
        本机计时照走，光看客户端会以为没生效。复核结果写进守护日志，好在界面上自证。
        """
        with self._lock:
            self._pause_verify = {"at": time.time(), "baseline": None, "reported": False}
            self._info_tick = 0  # 下一轮立刻刷新剩余时长，拿到基线

    def _check_pause_effective(self):
        """暂停后复核一次：剩余时长真的不动，才算暂停生效。

        雷神客户端界面只认它自己的加速会话，调了暂停接口之后它照样显示「加速中」、
        本机计时照走，光看客户端会以为没生效。这里用**账号接口返回的剩余秒数**做判定：
        暂停满 60 秒后如果一秒没少，就往日志里写一条「已确认暂停生效」；
        如果还在减少，说明服务端没真正冻结，立刻补一次暂停。
        """
        with self._lock:
            pending = self._pause_verify
            paused = self.leigod_status.get("paused")
            remain = int(self.leigod_status.get("remain_seconds") or 0)
            remain_text = self.leigod_status.get("remain_text") or ""
        if not pending or pending.get("reported"):
            return
        if paused is not True:
            # 期间被恢复（自动恢复/手动恢复）→ 本次复核作废
            with self._lock:
                self._pause_verify = None
            return
        if not remain:
            return
        if pending.get("baseline") is None:
            pending["baseline"] = remain
            return
        elapsed = time.time() - pending["at"]
        if elapsed < 60:
            return
        pending["reported"] = True
        delta = int(pending["baseline"]) - remain
        if delta <= 2:
            self.cfg.add_event(
                "pause_verified",
                f"已确认暂停生效：{int(elapsed)} 秒内剩余时长没有减少（{remain_text}）",
            )
        else:
            self.cfg.add_event(
                "pause_verify_failed",
                f"暂停没生效：{int(elapsed)} 秒内剩余时长又减少了 {delta} 秒，正在重试",
            )
            self._last_pause_attempt = 0.0
            self._try_pause(force=True)

    def _maybe_recover(self):
        if self.leigod_status.get("paused") is not True:
            return
        now = time.time()
        if now - self._last_recover_try < 60:
            return
        self._last_recover_try = now
        threading.Thread(target=self._do_recover, daemon=True).start()

    def _do_recover(self):
        try:
            ok, msg = leigod_mod.call_recover(self.client)
            if ok:
                with self._lock:
                    self.leigod_status["paused"] = False
                    self.leigod_status["last_error"] = ""
                self._info_tick = 0  # 下一轮立刻刷新剩余时长
                self.cfg.add_event("recover_ok", "检测到游戏启动，已自动恢复加速" + (f"（{msg}）" if msg else ""))
        except Exception as exc:  # noqa: BLE001
            self.cfg.add_event("recover_error", f"自动恢复失败：{exc}")

    def _maybe_sync_ui(self):
        """账号已暂停、客户端界面却还停在「加速中」时补一次同步。

        暂停那会儿客户端多半收在托盘（刚打完游戏）。以前是等用户自己把客户端
        打开才补同步，结果界面能一直停在「加速中」，看着像没暂停。现在窗口在
        后台也直接补：client_ui 会把它临时调出来、点完再收回原样。

        只补一次：失败也置 done，避免反复点击或反复重启，剩下的交给用户手动的
        「同步雷神界面」按钮。
        """
        if self.leigod_status.get("paused") is not True:
            self._ui_sync_done = False  # 恢复加速后，下一次暂停重新允许同步
            self._ui_sync_fail = 0
            return
        # 免费加速（Steam商店|社区）没有「暂停时长」这回事，别去点客户端界面
        if self.accel_status.get("free_blacklisted") or self.accel_status.get("free_time"):
            return
        if self._ui_sync_done or self._sync_running or self._sync_scheduled:
            return
        if self._ui_sync_fail >= 2:
            return  # 已经自动试过两次，别再打扰；用户可手动点「同步雷神界面」
        if not self.cfg.get("auto_refresh_client"):
            return  # 用户关掉了「暂停后刷新雷神客户端」
        if time.time() - self._ui_sync_at < 120:
            return  # 刚同步过：给客户端界面留出刷新时间，避免重复点
        with self._lock:
            if self.running_games:
                return
            client_running = bool(self.accel_status.get("client_running"))
            accelerating = bool(self.accel_status.get("accelerating"))
        if not client_running:
            return  # 客户端没开：等它启动，界面自己会读到「已暂停」
        if not accelerating:
            self._ui_sync_done = True  # 界面已经不在加速状态，不用同步
            return
        self.schedule_session_sync()

    def schedule_session_sync(self):
        """后台让雷神客户端界面同步成「已暂停」。

        账号状态和客户端界面是两套东西：只调 /api/user/pause 的话，客户端
        还会一直显示「加速中」，用户以为没生效。所以暂停成功后另起一个线程：
        按示教位置点「暂停时长」+ 弹窗「确定」；窗口收在托盘或最小化时会先
        临时调出来，点完立刻收回原样。点失败才退回重启客户端。
        """
        if not self.cfg.get("auto_refresh_client"):
            return
        if self.accel_status.get("free_blacklisted") or self.accel_status.get("free_time"):
            return
        with self._sync_lock:
            if self._sync_running or self._sync_scheduled:
                return  # 已经有一次在跑 / 已排上了，绝不重复点第二次
            # 关键：立刻标记「本轮已排过同步」。否则下一轮 tick 的 _maybe_sync_ui 看到
            # accel_status 还没更新（雷神日志要过几秒才刷新），会以为界面没同步而再点
            # 一次——那时按钮已经变成「开始时长」，点下去就是把时长重新开始计费。
            self._sync_scheduled = True
            self._ui_sync_done = True
            self._ui_sync_at = time.time()
        threading.Thread(target=self._sync_session_sync, name="client-sync", daemon=True).start()

    def _sync_session_sync(self):
        self._sync_running = True
        attempted = False
        try:
            with self._lock:
                running = list(self.running_games)
                client_running = bool(self.accel_status.get("client_running"))
                accelerating = bool(self.accel_status.get("accelerating"))
            if running or not client_running or not accelerating:
                # 游戏还在跑（手动暂停的场景）重启客户端会直接掉线；
                # 客户端没开 / 本来就没在加速，也没有界面要刷新
                return
            # 账号已暂停，但客户端界面可能还停在「加速中」。优先按示教位置
            # 点「暂停时长」+ 弹窗「确定」把界面同步过来；client_ui 会先确认
            # 那块还是红色的「暂停时长」，变成「开始时长」就绝不点。
            # 窗口在托盘/最小化时 client_ui 会临时调出来点，点完收回原样。
            attempted = True
            ok, detail = client_ui.refresh_client(
                allow_click=bool(self.cfg.get("pause_via_client"))
            )
            if ok:
                self._ui_sync_fail = 0
                self.cfg.add_event("session_stopped", f"已刷新雷神客户端界面：{detail}")
            else:
                self._ui_sync_fail += 1
                # 没有管理员权限 / 重启失败时，退回 SDK 指令：
                # 会话能停，但界面多半不会跟着刷新
                ok2, detail2 = sdk_control.stop_acceleration()
                if ok2:
                    self.cfg.add_event("session_stopped", f"已结束加速会话（界面未刷新）：{detail}；{detail2}")
                else:
                    # 说清楚：时长已经暂停成功了，没成的只是"让客户端界面跟着变"
                    self.cfg.add_event(
                        "session_stop_fail",
                        f"时长已暂停，只是雷神界面没同步过来：{detail}"
                        "（可在首页点「同步雷神界面」再试）",
                    )
        except Exception as exc:  # noqa: BLE001
            self._ui_sync_fail += 1
            # 异常详情落到 data/app.log：界面日志只留一句人话，排查时还要看栈
            print(f"[client-sync] 同步界面异常：{exc}")
            traceback.print_exc()
            self.cfg.add_event("session_stop_fail", f"刷新客户端界面失败：{exc}")
        finally:
            if attempted:
                # 记时间戳用于冷却：短时间内不再自动重复点
                self._ui_sync_at = time.time()
            with self._sync_lock:
                self._sync_scheduled = False
            self._sync_running = False

    def _mark_paused(self, detail: str, sync_ui: bool):
        """暂停成功后的统一收尾：改状态、清待补标记、排复核、记事件。

        sync_ui=True 只在「走接口暂停」时用——那种情况下客户端界面还停在
        「加速中」，需要另外刷新；点界面成功时界面已经变了，不用再动。
        """
        self.leigod_status["paused"] = True
        self.leigod_status["last_error"] = ""
        self.state = self.IDLE
        self.grace_deadline = None
        self._grace_ignored = []
        self._no_token_reported = False
        self._info_tick = 0  # 下一轮立刻刷新剩余时长
        self.cfg.clear_pending_pause()
        with self._lock:
            self._paused_accel_game = (
                f"{self.accel_status.get('game_name', '')}#{self.accel_status.get('game_id', '')}"
            )
        # 排一次复核：60 秒后比对剩余秒数，确认服务端真的冻结了
        self.arm_pause_verify()
        self.cfg.add_event("pause_ok", detail)
        if sync_ui:
            # 新一次暂停：重新给界面同步两次机会
            self._ui_sync_fail = 0
            # 顺手让客户端界面别再显示「加速中」（后台做，不阻塞本轮 tick）
            self.schedule_session_sync()

    def _try_pause(self, force: bool = False):
        if not self.client.has_credentials():
            self.leigod_status["last_error"] = "未找到雷神客户端日志或账号令牌，无法自动暂停"
            if not self._no_token_reported:
                self._no_token_reported = True
                self.cfg.add_event("pause_error", "未配置账号令牌，自动暂停未执行（请到设置中登录）")
            self.state = self.IDLE
            self.grace_deadline = None
            return
        now = time.time()
        if not force and now - self._last_pause_attempt < 30:
            return
        if not self._pause_lock.acquire(blocking=False):
            return  # 关机线程正在打同一个接口，别重复请求
        self._last_pause_attempt = now
        try:
            # 暂停时长以官方接口为准：它直接冻结账号计时，最准。
            # 客户端界面不同步的问题在暂停成功后单独处理（点「暂停时长」+ 确定）。
            ok, msg = leigod_mod.call_pause(self.client)
            if ok:
                self._mark_paused(
                    "已自动暂停雷神加速时长" + (f"（{msg}）" if msg else ""), sync_ui=True
                )
        except Exception as exc:  # noqa: BLE001
            message = str(exc)
            self.leigod_status["last_error"] = f"自动暂停失败：{message}"
            if leigod_mod.looks_auth_error(message):
                with self._lock:
                    self.leigod_status["token_valid"] = False
            self.cfg.add_event("pause_error", f"自动暂停失败：{message}")
            # 保持 GRACE，稍后自动重试
        finally:
            self._pause_lock.release()
