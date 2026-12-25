"""读取雷神加速器本地客户端状态：是否在加速、正在加速哪个游戏。

为什么读日志而不是调接口：
- 雷神 webapi 的 `user_info` 只有账号/时长/暂停状态，**没有**「正在加速哪个游戏」；
- 客户端（Electron）把加速状态写进 `resources/llogs/main-YYYY-M-D.log`，
  里面有 `start-acc` / `accelerating-status-change` / `launch-local-game` / `stop-acc`
  这些事件，字段包含 game_id、game_name、game_process、launch_path。
- 本地 SDK 虽然有 7197/7198/10908 端口，但 10908 是 WebSocket++ 私有协议，
  解析成本高且随版本变化，日志方案更稳。

日志形如：
    [28572][2026-12-01 13:46:08.501] [info]  ipc handle start-acc with [{"game_id":106,...}]
    [28572][2026-12-01 13:46:11.804] [debug] notify [accelerating-status-change] {"id":"106","status":"running",...}
"""

from __future__ import annotations

import json
import os
import re
import threading
import time

import psutil

# 增量读取上限：首次只回看最后 512KB，足够还原最新状态，又不会卡启动
INITIAL_TAIL_BYTES = 512 * 1024
# 单次 poll 最多读取的字节数，避免日志暴涨时阻塞
MAX_READ_BYTES = 2 * 1024 * 1024

_TS = re.compile(r"^\[\d+\]\[[\d\-: .]+\]")
_START_ACC = "ipc handle start-acc"
_STOP_ACC = "ipc handle stop-acc"
_STATUS_CHANGE = "accelerating-status-change"
_LAUNCH_GAME = "ipc handle launch-local-game"
# 客户端开始加速时会发一条 sdk-signal，带各平台的启动地址（Steam/Epic/WeGame）。
# 这条线索很值钱：客户端「自己识别到游戏」时只写 start-acc（游戏名 + game_id），
# **不带 game_process**；没有进程名就没法判断游戏退没退。有了启动地址就能反查
# 安装目录，用「目录里的进程」代替进程名做验证——这是「游戏退了不暂停」的根治点。
_SDK_SIGNAL = "sdk-signal"
_SDK_LAUNCH_KEYS = ("steam", "epic", "wegame", "tencent", "xbox", "ea", "ubisoft", "battle")

_ENGINE_DIRS = {
    "bin", "bin32", "bin64", "win64", "win32", "binaries", "x64", "x86",
    "shipping", "retail", "game",
}


def find_install_dir() -> str:
    """从正在运行的 leigod.exe 反查安装目录。"""
    try:
        for proc in psutil.process_iter(["name", "exe"]):
            name = (proc.info.get("name") or "").lower()
            exe = proc.info.get("exe") or ""
            if name == "leigod.exe" and exe:
                return os.path.dirname(exe)
    except Exception:  # noqa: BLE001
        pass
    for guess in (
        r"C:\Program Files (x86)\LeiGod_Acc",
        r"C:\Program Files\LeiGod_Acc",
        r"C:\Program Files\LeiGod_Acc\LeiGod_Acc",
        r"C:\Program Files (x86)\LeiGod_Acc\LeiGod_Acc",
    ):
        if os.path.isdir(guess):
            return guess
    return ""


def _log_dir(install_dir: str) -> str:
    if not install_dir:
        return ""
    for rel in (("resources", "llogs"), ("llogs",)):
        path = os.path.join(install_dir, *rel)
        if os.path.isdir(path):
            return path
    return ""


def _today_log_path(log_dir: str) -> str:
    """雷神日志按 `main-2026-12-1.log` 命名（月/日不补零）。"""
    lt = time.localtime()
    name = f"main-{lt.tm_year}-{lt.tm_mon}-{lt.tm_mday}.log"
    return os.path.join(log_dir, name)


def _json_after(line: str, marker: str):
    """取出 marker 之后的第一个 JSON 片段（对象或数组）。"""
    idx = line.find(marker)
    if idx < 0:
        return None
    tail = line[idx + len(marker):]
    start = min((i for i in (tail.find("{"), tail.find("[")) if i >= 0), default=-1)
    if start < 0:
        return None
    try:
        value, _ = json.JSONDecoder().raw_decode(tail[start:])
        return value
    except ValueError:
        return None


def _first_dict(value):
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                return item
        return None
    return value if isinstance(value, dict) else None


def _launch_from_signal(payload: dict) -> str:
    """从 sdk-signal 里挑出「怎么启动这个游戏」的地址。

    形如 `{"Steam":"steam://rungameid/578080","Epic":"com.epicgames..."}`，
    还带一串 alias 别名（"绝地求生 吃鸡 PUBG ..."），别名不参与挑地址。
    """
    for key in _SDK_LAUNCH_KEYS:
        for k, v in payload.items():
            if str(k).strip().lower() == key and isinstance(v, str) and v.strip():
                return v.strip()
    for v in payload.values():
        if isinstance(v, str) and ("://" in v or v.strip().lower().endswith(".exe")):
            return v.strip()
    return ""


def guess_install_dir(exe_path: str) -> str:
    """从 exe 全路径猜测游戏安装目录（用于「自动加入我的游戏」）。"""
    if not exe_path:
        return ""
    path = os.path.normpath(exe_path)
    low = path.lower().replace("/", "\\")
    for anchor in ("\\steamapps\\common\\", "\\rail_apps\\", "\\epic games\\",
                   "\\wegameapps\\", "\\xboxgames\\"):
        idx = low.find(anchor)
        if idx < 0:
            continue
        head = path[: idx + len(anchor)]
        rest = path[len(head):]
        first = rest.split("\\")[0]
        if first:
            return os.path.join(head, first)
    directory = os.path.dirname(path)
    for _ in range(4):
        name = os.path.basename(directory).lower()
        parent = os.path.dirname(directory)
        if not parent or parent == directory:
            break
        if name in _ENGINE_DIRS or name.endswith("_data"):
            directory = parent
            continue
        break
    return directory


_STEAM_RUN = re.compile(r"steam://rungameid/(\d+)", re.IGNORECASE)


def steam_dir_from_launch(launch_path: str) -> str:
    """`steam://rungameid/578080` → Steam 库里该 appid 的安装目录。"""
    match = _STEAM_RUN.search(launch_path or "")
    if not match:
        return ""
    try:
        import scanner
    except Exception:  # noqa: BLE001
        return ""
    try:
        return scanner.steam_dir_for_appid(match.group(1))
    except Exception:  # noqa: BLE001
        return ""


class LeigodLocalWatcher:
    """增量跟踪雷神客户端日志，维护「当前加速状态」。"""

    def __init__(self):
        self._lock = threading.RLock()
        self.install_dir = ""
        self.log_dir = ""
        self._path = ""
        self._offset = 0
        self._pending = ""
        self._last_scan = 0.0
        self._game_procs: dict[str, list[str]] = {}
        self._launch_paths: dict[str, str] = {}
        self._sdk_launch: dict[str, str] = {}
        self._orphan_launch = ""
        self._notified_game = ""
        self.state = {
            "client_running": False,
            "log_found": False,
            "accelerating": False,
            "status": "",
            "game_id": "",
            "game_name": "",
            "line_name": "",
            # 客户端自己标的「本次加速不消耗时长」（isFreeTime），
            # 如 Steam商店|社区
            "free_time": False,
            "updated_at": 0.0,
        }

    # ---------- 对外 ----------
    def snapshot(self) -> dict:
        with self._lock:
            snap = dict(self.state)
        snap["game_processes"] = list(self._game_procs.get(snap["game_id"], []))
        snap["launch_path"] = (
            self._launch_paths.get(snap["game_id"], "")
            or self._sdk_launch.get(snap["game_id"], "")
        )
        return snap

    def take_new_game(self) -> str:
        """取出「刚刚新加速了一个游戏」的一次性通知，避免重复写事件。"""
        with self._lock:
            name = self._notified_game
            self._notified_game = ""
            return name

    def poll(self) -> dict:
        self._ensure_paths()
        with self._lock:
            self._read_new()
            return self.snapshot()

    # ---------- 内部 ----------
    def _ensure_paths(self):
        now = time.time()
        if self._path and now - self._last_scan < 30:
            return
        self._last_scan = now
        running = self._client_running()
        with self._lock:
            self.state["client_running"] = running
        if not running:
            self.install_dir = ""
            self.log_dir = ""
            self._path = ""
            with self._lock:
                self.state["log_found"] = False
                self.state["accelerating"] = False
            return
        if not self.install_dir or not os.path.isdir(self.install_dir):
            self.install_dir = find_install_dir()
        self.log_dir = _log_dir(self.install_dir)
        path = _today_log_path(self.log_dir) if self.log_dir else ""
        if path != self._path:
            self._path = path if path and os.path.isfile(path) else ""
            self._offset = 0
            self._pending = ""
            with self._lock:
                self.state["log_found"] = bool(self._path)

    def _client_running(self) -> bool:
        try:
            for proc in psutil.process_iter(["name"]):
                if (proc.info.get("name") or "").lower() == "leigod.exe":
                    return True
        except Exception:  # noqa: BLE001
            return False
        return False

    def _read_new(self):
        path = self._path
        if not path:
            return
        try:
            size = os.path.getsize(path)
        except OSError:
            self._path = ""
            return
        if size < self._offset:  # 日志被截断/轮转
            self._offset = 0
            self._pending = ""
        if self._offset == 0:
            # 首次：只回看尾部
            self._offset = max(0, size - INITIAL_TAIL_BYTES)
        if size == self._offset:
            return
        try:
            with open(path, "rb") as f:
                f.seek(self._offset)
                chunk = f.read(min(size - self._offset, MAX_READ_BYTES))
        except OSError:
            return
        self._offset += len(chunk)
        text = self._pending + chunk.decode("utf-8", errors="ignore")
        lines = text.split("\n")
        self._pending = lines.pop() if lines else ""
        for line in lines:
            try:
                self._parse_line(line)
            except Exception:  # noqa: BLE001
                continue

    def _parse_line(self, line: str):
        if not line:
            return
        # 先做廉价的关键字筛选，避免对每行都跑正则（日志里大量无关行）
        if (
            _STATUS_CHANGE not in line
            and _START_ACC not in line
            and _STOP_ACC not in line
            and _LAUNCH_GAME not in line
            and _SDK_SIGNAL not in line
        ):
            return
        if not _TS.match(line.strip()):
            return

        if _STATUS_CHANGE in line:
            payload = _first_dict(_json_after(line, _STATUS_CHANGE))
            if not payload:
                return
            status = str(payload.get("status") or "")
            option = payload.get("option") or {}
            game_id = str(payload.get("id") or option.get("game_id") or "")
            game_name = str(option.get("game_name") or "")
            with self._lock:
                if game_id:
                    self.state["game_id"] = game_id
                    self._apply_orphan_launch(game_id)
                if game_name:
                    self.state["game_name"] = game_name
                self.state["status"] = status
                self.state["line_name"] = str(option.get("show_name") or "")
                self.state["free_time"] = bool(option.get("isFreeTime"))
                self.state["updated_at"] = time.time()
                if status == "running":
                    self.state["accelerating"] = True
                    if game_name and game_name != self._notified_game:
                        self._notified_game = game_name
                elif status in ("normal", "stopped", "stop", "idle"):
                    self.state["accelerating"] = False
            return

        if _START_ACC in line:
            payload = _first_dict(_json_after(line, _START_ACC))
            if not payload:
                return
            with self._lock:
                new_id = str(payload.get("game_id") or self.state["game_id"])
                self.state["game_id"] = new_id
                self.state["game_name"] = str(payload.get("game_name") or self.state["game_name"])
                self.state["line_name"] = str(payload.get("show_name") or "")
                self.state["free_time"] = bool(payload.get("isFreeTime"))
                self.state["status"] = "starting"
                self.state["accelerating"] = True
                self.state["updated_at"] = time.time()
                self._apply_orphan_launch(new_id)
            return

        if _STOP_ACC in line:
            with self._lock:
                self.state["accelerating"] = False
                self.state["free_time"] = False
                self.state["status"] = "normal"
                self.state["updated_at"] = time.time()
            return

        if _LAUNCH_GAME in line:
            payload = _first_dict(_json_after(line, _LAUNCH_GAME))
            if not payload:
                return
            game_id = str(payload.get("game_id") or "")
            procs = [
                item.strip().lower()
                for item in str(payload.get("game_process") or "").split(",")
                if item.strip()
            ]
            with self._lock:
                if game_id and procs:
                    self._game_procs[game_id] = procs
                launch = str(payload.get("launch_path") or "")
                if game_id and launch:
                    self._launch_paths[game_id] = launch
            return

        if _SDK_SIGNAL in line:
            payload = _first_dict(_json_after(line, _SDK_SIGNAL))
            launch = _launch_from_signal(payload) if payload else ""
            if not launch:
                return
            with self._lock:
                game_id = self.state["game_id"]
                if game_id and self.state["accelerating"]:
                    self._sdk_launch[game_id] = launch
                else:
                    # sdk-signal 抢在 start-acc 前面到：先存着，等 game_id 出现再补上
                    self._orphan_launch = launch
            return

    def _apply_orphan_launch(self, game_id: str):
        """把「早到的启动地址」补给刚出现的 game_id（调用方已持锁）。"""
        if game_id and self._orphan_launch:
            self._sdk_launch.setdefault(game_id, self._orphan_launch)
            self._orphan_launch = ""
