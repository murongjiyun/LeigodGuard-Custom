"""雷神守护 · 程序入口：pywebview 桌面窗口 + 本地 HTTP 服务 + JS API 桥。"""

from __future__ import annotations

import functools
import http.server
import json
import os
import re
import socketserver
import sys
import threading
import time
import webview

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BASE_DIR)
sys.path.insert(0, BASE_DIR)

# 打包成 exe 后上面这两行会算错（__file__ 在 _internal 解包目录里），
# 所以以 runtime 为准：ROOT 是可写的安装目录，RESOURCE_DIR 是只读资源目录。
import runtime  # noqa: E402

ROOT = runtime.ROOT
RESOURCE_DIR = runtime.RESOURCE_DIR


def _ensure_streams():
    """pythonw 启动时没有可用控制台，pywebview 写日志会抛异常导致窗口秒退。

    注意：venv 的 pythonw.exe 是个转发器，会再拉起一个子进程，子进程里
    sys.stdout 往往不是 None 而是**无效句柄**（写入即报错），所以不能用
    `is None` 判断，pythonw 模式下必须无条件重定向到 data/app.log。
    """
    # 打包成 exe 后 sys.stdout / stderr 一律是 None，任何 print 都会抛
    # AttributeError: 'NoneType' object has no attribute 'write'，
    # 所以 frozen 模式下必须无条件重定向，不能再看 exe 名字。
    frozen = bool(getattr(sys, "frozen", False))
    if (
        os.name == "nt"
        and not frozen
        and os.path.basename(sys.executable).lower() != "pythonw.exe"
    ):
        return  # 控制台模式，保留原始输出
    try:
        log_dir = os.path.join(ROOT, "data")
        os.makedirs(log_dir, exist_ok=True)
        stream = open(os.path.join(log_dir, "app.log"), "a", encoding="utf-8", buffering=1)
    except OSError:
        stream = open(os.devnull, "w", encoding="utf-8")
    sys.stdout = stream
    sys.stderr = stream


_ensure_streams()


import autostart  # noqa: E402
import client_ui  # noqa: E402
import icons as icons_mod  # noqa: E402
import leigod as leigod_mod  # noqa: E402
import leigod_local  # noqa: E402
import secure_store  # noqa: E402
import sdk_control  # noqa: E402
import shutdown_hook  # noqa: E402
from config import Config, DEFAULTS  # noqa: E402
from monitor import Monitor  # noqa: E402
from scanner import GameScanner, is_non_game_entry  # noqa: E402

APP_NAME = "雷神守护"
APP_VERSION = "1.0.3"
# 开源仓库地址：设置页里展示，点击用系统默认浏览器打开
PROJECT_URL = "https://github.com/2751493424/leigod-guard"

# ---- 令牌续期 ----
# 雷神 account_token 是登录时签发的 64 位随机串，本身不含到期时间，
# 服务端给的有效期约 7 天（登录接口已加极验验证码，没法无人值守重新登录）。
# 所以这里只按「签发时间」倒推：剩最后 1 天时尝试自动续一次。
TOKEN_LIFETIME_DAYS = 7
TOKEN_RENEW_BEFORE_DAYS = 1
# 自动续期累计上限：从首次人工登录起 90 天，之后必须再手动登录一次，
# 免得同一个 token 被无限续下去、被劫持的窗口太长。
TOKEN_MAX_RENEW_DAYS = 90
# 静默续期给隐藏窗口的最大等待时间
SILENT_PROBE_SECONDS = 25.0
# 两次自动续期尝试的最小间隔，失败后不至于十分钟一次地弹窗
RENEW_RETRY_SECONDS = 6 * 3600
# 内嵌浏览器用持久化数据目录：登录态能留下来，静默续期才有机会成功
WEBVIEW_STORAGE = os.path.join(ROOT, "data", "webview")
WINDOW_TITLE = f"{APP_NAME} · 自动暂停雷神加速时长"
ICON_PATH = os.path.join(RESOURCE_DIR, "assets", "icon.ico")
# 扫描结果里最多给多少条排队提取图标（其余留空，等用户添加后自然会补上）
_SCAN_ICON_LIMIT = 60


def _set_app_user_model_id():
    """给进程一个独立 AppUserModelID。

    否则任务栏会把本程序归到 pythonw.exe 名下，显示的也是 Python 的图标；
    设置之后窗口图标才能稳定生效。
    """
    if os.name != "nt":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("LeigodGuard.Desktop.App")
    except Exception:  # noqa: BLE001
        pass


def _window_icon() -> str | None:
    """启动时交给 pywebview 的窗口图标。

    早先的做法是另开线程 FindWindow + SendMessage(WM_SETICON) 硬改图标，但这个
    SendMessage 会打断窗口线程里正在进行的 WebView2 COM 调用，触发
    0x8001010d（RPC_E_CANTCALLOUT_ININPUTSYNCCALL）直接把进程带走。
    pywebview 的 winforms 后端本身就支持 icon 参数，用它更稳。
    """
    return ICON_PATH if os.path.isfile(ICON_PATH) else None


def _exe_version_field(path: str, field: str) -> str:
    """读取 exe 版本信息里的字符串字段（ProductName / FileDescription 等）。"""
    import ctypes
    from ctypes import wintypes

    try:
        ver = ctypes.windll.version
        ver.VerQueryValueW.argtypes = [
            ctypes.c_void_p,
            wintypes.LPCWSTR,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wintypes.UINT),
        ]
        ver.VerQueryValueW.restype = wintypes.BOOL
        size = ver.GetFileVersionInfoSizeW(path, None)
        if not size:
            return ""
        buf = ctypes.create_string_buffer(size)
        if not ver.GetFileVersionInfoW(path, 0, size, buf):
            return ""
        ptr = ctypes.c_void_p()
        length = wintypes.UINT()
        if not ver.VerQueryValueW(buf, "\\VarFileInfo\\Translation", ctypes.byref(ptr), ctypes.byref(length)):
            return ""
        if not length.value or not ptr.value:
            return ""
        lang = ctypes.cast(ptr, ctypes.POINTER(wintypes.WORD))
        sub = f"\\StringFileInfo\\{lang[0]:04x}{lang[1]:04x}\\{field}"
        if not ver.VerQueryValueW(buf, sub, ctypes.byref(ptr), ctypes.byref(length)):
            return ""
        if not length.value or not ptr.value:
            return ""
        return ctypes.wstring_at(ptr.value, length.value).rstrip("\x00").strip()
    except Exception:  # noqa: BLE001
        return ""


_GENERIC_EXE_NAMES = {
    "bootstrappackagedgame", "unrealengine", "unity", "unity game", "game",
    "launcher", "application", "player", "gaming app", "default", "setup",
}


def _exe_display_name(path: str) -> str:
    """手动添加时用产品名（更友好），取不到或太笼统再回退文件名。"""
    for field in ("ProductName", "FileDescription", "InternalName"):
        value = _exe_version_field(path, field)
        if value and len(value) <= 60 and value.strip().lower() not in _GENERIC_EXE_NAMES:
            return value
    return os.path.splitext(os.path.basename(path))[0]


def _native_pick_exe(initial_dir: str = "") -> list[str]:
    """Windows 原生多选文件对话框。

    直接用 comdlg32.GetOpenFileNameW 并在独立 STA 线程执行，完全不依赖
    pywebview 的对话框 API（各版本常量名不一致，且跨线程调用 WinForms 控件会报错）。
    """
    import ctypes
    from ctypes import wintypes

    class OPENFILENAMEW(ctypes.Structure):
        _fields_ = [
            ("lStructSize", wintypes.DWORD),
            ("hwndOwner", wintypes.HWND),
            ("hInstance", wintypes.HINSTANCE),
            ("lpstrFilter", wintypes.LPCWSTR),
            ("lpstrCustomFilter", wintypes.LPWSTR),
            ("nMaxCustFilter", wintypes.DWORD),
            ("nFilterIndex", wintypes.DWORD),
            ("lpstrFile", wintypes.LPWSTR),
            ("nMaxFile", wintypes.DWORD),
            ("lpstrFileTitle", wintypes.LPWSTR),
            ("nMaxFileTitle", wintypes.DWORD),
            ("lpstrInitialDir", wintypes.LPCWSTR),
            ("lpstrTitle", wintypes.LPCWSTR),
            ("Flags", wintypes.DWORD),
            ("nFileOffset", wintypes.WORD),
            ("nFileExtension", wintypes.WORD),
            ("lpstrDefExt", wintypes.LPCWSTR),
            ("lCustData", wintypes.LPARAM),
            ("lpfnHook", wintypes.LPVOID),
            ("lpTemplateName", wintypes.LPCWSTR),
            ("pvReserved", wintypes.LPVOID),
            ("dwReserved", wintypes.DWORD),
            ("FlagsEx", wintypes.DWORD),
        ]

    picked: list[str] = []
    errors: list[BaseException] = []

    def worker():
        ole32 = ctypes.windll.ole32
        try:
            ole32.CoInitializeEx(None, 2)  # STA，通用对话框需要
        except Exception:  # noqa: BLE001
            pass
        try:
            buf = ctypes.create_unicode_buffer(65536)
            file_filter = "游戏主程序 (*.exe)\x00*.exe\x00所有文件 (*.*)\x00*.*\x00\x00"
            ofn = OPENFILENAMEW()
            ofn.lStructSize = ctypes.sizeof(OPENFILENAMEW)
            ofn.lpstrFilter = file_filter
            ofn.nFilterIndex = 1
            ofn.lpstrFile = ctypes.cast(buf, wintypes.LPWSTR)
            ofn.nMaxFile = 65536
            ofn.lpstrInitialDir = initial_dir or None
            ofn.lpstrTitle = "选择游戏主程序（可按住 Ctrl 多选）"
            # FILEMUSTEXIST | PATHMUSTEXIST | ALLOWMULTISELECT | EXPLORER | HIDEREADONLY | NOCHANGEDIR
            ofn.Flags = 0x00081800 | 0x00000200 | 0x00000004 | 0x00000008
            comdlg32 = ctypes.windll.comdlg32
            comdlg32.GetOpenFileNameW.argtypes = [ctypes.POINTER(OPENFILENAMEW)]
            comdlg32.GetOpenFileNameW.restype = wintypes.BOOL
            if not comdlg32.GetOpenFileNameW(ctypes.byref(ofn)):
                return  # 用户取消
            raw = buf[:].rstrip("\x00")
            if not raw:
                return
            if "\x00" in raw:
                chunks = raw.split("\x00")
                base = chunks[0]
                for name in chunks[1:]:
                    if name:
                        picked.append(os.path.join(base, name))
            else:
                picked.append(raw)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            try:
                ole32.CoUninitialize()
            except Exception:  # noqa: BLE001
                pass

    # 不能是 daemon：窗口关闭后线程仍需正常收尾
    thread = threading.Thread(target=worker, name="exe-picker")
    thread.start()
    thread.join()
    if errors and not picked:
        raise errors[0]
    return picked


def _dialog_open_type():
    """兼容不同 pywebview 版本的文件对话框类型常量。

    pywebview ≥ 5 用 `webview.FileDialog.OPEN` 枚举；老版本是 `webview.FILE_DIALOG_OPEN`
    或 `webview.OPEN_DIALOG`（后者在新版只是会告警的函数）。
    """
    dialog = getattr(webview, "FileDialog", None)
    if dialog is not None and hasattr(dialog, "OPEN"):
        return dialog.OPEN
    legacy = getattr(webview, "FILE_DIALOG_OPEN", None)
    if isinstance(legacy, int):
        return legacy
    legacy = getattr(webview, "OPEN_DIALOG", None)
    if isinstance(legacy, int):
        return legacy
    return 10  # 打开文件对话框的固定值
LOGIN_POLL_JS = (
    "(() => { try { const raw = localStorage.getItem('account_token'); "
    "if (!raw) return null; const obj = JSON.parse(raw); "
    "return (obj && obj.account_token) ? obj.account_token : null; } catch (e) { return null; } })()"
)


class Api:
    """暴露给前端 window.pywebview.api 的方法集合。"""

    def __init__(
        self,
        cfg: Config,
        client: leigod_mod.LeigodClient,
        monitor: Monitor,
        scanner: GameScanner,
        icon_store: "icons_mod.IconStore | None" = None,
    ):
        self.cfg = cfg
        self.client = client
        self.monitor = monitor
        self.scanner = scanner
        self.icons = icon_store or icons_mod.IconStore(os.path.join(ROOT, "data"))
        self.window: webview.Window | None = None
        self._login_window = None
        self._login_opening = False
        self._login_lock = threading.Lock()
        # 令牌续期：_renewing 防止并发触发，_last_renew_attempt 做失败后的冷却
        self._renewing = False
        self._last_renew_attempt = 0.0
        self._limit_notified_day = ""
        self._probe_token = ""
        # 自动续期已经弹过一次窗但没等到登录：本轮不再自动弹，避免反复打扰
        self._renew_quiet = False
        self._seed_token_times()

    def _seed_token_times(self):
        """老版本升级上来没有签发时间：以当前时间起算，避免刚启动就误判过期。"""
        if not self.cfg.get("account_token"):
            return
        now_ms = int(time.time() * 1000)
        changed = False
        if not int(self.cfg.get("token_issued_at") or 0):
            self.cfg.data["token_issued_at"] = now_ms
            changed = True
        if not int(self.cfg.get("token_cycle_started_at") or 0):
            self.cfg.data["token_cycle_started_at"] = now_ms
            changed = True
        if changed:
            self.cfg.save()
            # 说明一下：历史令牌查不到签发时间，只能从这次启动开始倒推
            self.cfg.add_event(
                "token",
                "已开始计算令牌剩余有效期（旧版本未记录签发时间，从本次启动算起）",
            )

    def attach_window(self, window: webview.Window):
        self.window = window

    # ---------- 状态 ----------
    def get_status(self) -> dict:
        snap = self.monitor.snapshot()
        games = self.cfg.get("games") or []
        return {
            "app": {"name": APP_NAME, "version": APP_VERSION},
            "monitor": snap,
            "games_count": len(games),
            "enabled_count": sum(1 for g in games if g.get("enabled", True)),
            "token_configured": bool(self.client.has_credentials()),
            # 令牌剩余天数 / 续期状态：设置页显示，仪表盘也能用
            "token": self.token_status(),
            "events": self.cfg.recent_events(40),
            # 关机/睡眠保护是否真的挂上了（挂不上就只剩状态机这一层保险）
            "shutdown_guard": shutdown_hook.is_ready(),
        }

    def get_config(self) -> dict:
        games = self.cfg.get("games") or []
        # 附上图标地址（没生成过就返回空串，后台线程会补；前端留首字母占位）
        view = []
        for game in games:
            item = dict(game)
            try:
                item["icon"] = self.icons.url_for(game)
            except Exception:  # noqa: BLE001
                item["icon"] = ""
            view.append(item)
        token = self.cfg.get("account_token") or ""
        return {
            "games": view,
            "interval": int(self.cfg.get("interval")),
            "grace_seconds": int(self.cfg.get("grace_seconds")),
            "auto_recover": bool(self.cfg.get("auto_recover")),
            "auto_refresh_client": bool(self.cfg.get("auto_refresh_client")),
            "pause_via_client": bool(self.cfg.get("pause_via_client")),
            "token_configured": bool(token),
            # 只露后 4 位，避免整屏截图/投屏时泄露令牌
            "token_masked": ("••••••" + token[-4:]) if len(token) >= 8 else ("••••" if token else ""),
            "token_encrypted": secure_store.available(),
            "autostart": autostart.is_enabled(),
            "autostart_mode": autostart.mode(),
            "watch_leigod": bool(autostart.watch_mode()),
            "watch_leigod_mode": autostart.watch_mode(),
            "watcher_running": autostart.watch_process_running() is not None,
            "elevated": client_ui.is_admin(),
            # 设置页展示的开源仓库地址，前端不再硬编码
            "project_url": PROJECT_URL,
            # 令牌到期前自动续期
            "token_renew_enabled": bool(self.cfg.get("token_renew_enabled")),
            # 免时长加速名单（不消耗时长的平台/功能，不算在玩游戏）
            "free_blacklist_enabled": bool(self.cfg.get("free_blacklist_enabled")),
            "free_blacklist": list(self.cfg.get("free_blacklist") or []),
            "free_blacklist_defaults": list(DEFAULTS.get("free_blacklist") or []),
        }

    def set_autostart(self, enabled: bool) -> dict:
        ok = autostart.set_enabled(bool(enabled))
        if not ok:
            raise ValueError("写入开机自启项失败，可能被安全软件拦住了")
        self.cfg.add_event(
            "autostart",
            "已开启开机自动启动" if enabled else "已关闭开机自动启动",
        )
        return {
            "ok": True,
            "autostart": autostart.is_enabled(),
            "autostart_mode": autostart.mode(),
            "elevated": client_ui.is_admin(),
        }

    def set_watch_leigod(self, enabled: bool) -> dict:
        """开关「雷神启动时自动运行本工具（最小化）」。

        打开后会注册一个登录即运行的轻量看门狗（计划任务，最高权限），
        它只盯 leigod.exe：雷神一出现就把主程序拉起来，并直接收到任务栏。
        """
        ok = autostart.set_watch_enabled(bool(enabled))
        if not ok:
            raise ValueError("注册看门狗失败，可能被安全软件拦住了")
        # 必须同步落盘：monitor 的互保逻辑读的就是这个字段，
        # 只删任务不改配置的话，关掉开关后 60 秒内又会被补回来。
        try:
            self.cfg.set("watch_leigod", bool(enabled))
        except Exception:  # noqa: BLE001
            pass
        self.cfg.add_event(
            "autostart",
            "已开启「雷神启动时自动运行本工具」"
            if enabled
            else "已关闭「雷神启动时自动运行本工具」",
        )
        return {
            "ok": True,
            "watch_leigod": bool(autostart.watch_mode()),
            "watch_leigod_mode": autostart.watch_mode(),
            "watcher_running": autostart.watch_process_running() is not None,
        }

    def restart_elevated(self) -> dict:
        """以管理员权限重启自己（当前实例是开机自启的普通权限时用）。

        先放掉单实例锁，再拉起管理员实例，随后本进程退出，避免新实例被锁挡住。
        """
        if client_ui.is_admin():
            return {"ok": True, "already": True, "msg": "当前已经是管理员权限"}
        _release_single_instance()
        if not _relaunch_elevated():
            return {"ok": False, "msg": "提权失败或被系统取消"}
        self.cfg.add_event("elevate", "正在以管理员权限重启，以便同步雷神界面")
        threading.Timer(0.8, lambda: os._exit(0)).start()
        return {"ok": True, "msg": "正在以管理员权限重启，稍等窗口重新打开"}

    def save_settings(self, settings: dict) -> dict:
        settings = settings or {}
        interval = _clamp(int(settings.get("interval") or 5), 2, 60)
        grace = _clamp(int(settings.get("grace_seconds") or 120), 0, 3600)
        auto_recover = bool(settings.get("auto_recover"))
        refresh = settings.get("auto_refresh_client")
        refresh = True if refresh is None else bool(refresh)
        via_client = settings.get("pause_via_client")
        via_client = True if via_client is None else bool(via_client)
        self.cfg.set("interval", interval)
        self.cfg.set("grace_seconds", grace)
        self.cfg.set("auto_recover", auto_recover)
        self.cfg.set("auto_refresh_client", refresh)
        self.cfg.set("pause_via_client", via_client)
        return {
            "ok": True,
            "interval": interval,
            "grace_seconds": grace,
            "auto_recover": auto_recover,
            "auto_refresh_client": refresh,
            "pause_via_client": via_client,
        }

    def reset_app(self, scope: str = "settings") -> dict:
        """重置本程序的数据。

        settings = 参数恢复默认（不动游戏、不动令牌）
        games    = 再清空监控游戏列表
        all      = 连账号令牌、运行记录、开机自启一起清掉，回到首次运行状态
        """
        scope = scope if scope in ("settings", "games", "all") else "settings"
        info = self.cfg.reset(scope)
        removed = int(info.get("games_removed") or 0)
        clear_account = scope == "all"

        # 运行时状态跟着一起清，否则界面还会显示重置前的「正在加速 / 正在运行」
        self.monitor.reset_runtime(clear_account=clear_account)

        if clear_account:
            self.client.set_token("")
            try:
                autostart.set_enabled(False)
            except Exception:  # noqa: BLE001
                pass
            try:
                # 看门狗也要撤掉，否则重置完雷神一开还是会自动拉起程序
                autostart.set_watch_enabled(False)
            except Exception:  # noqa: BLE001
                pass

        if scope == "settings":
            message = "已恢复默认参数（轮询 5 秒、宽限期 120 秒、自动恢复开启）"
        elif scope == "games":
            message = f"已清空游戏列表（移除 {removed} 个）" if removed else "游戏列表本来就是空的"
        else:
            message = f"已完全重置：清空 {removed} 个游戏、删除账号令牌、参数恢复默认、清空运行记录"
        self.cfg.add_event("reset", message)

        return {
            "ok": True,
            "scope": scope,
            "games_removed": removed,
            "autostart": autostart.is_enabled(),
            "watch_leigod": bool(autostart.watch_mode()),
        }

    # ---------- 雷神控制 ----------
    def pause_now(self) -> dict:
        if not self.client.has_credentials():
            raise ValueError("未找到雷神客户端日志令牌，请先运行雷神或在设置中登录")
        ok, msg = leigod_mod.call_pause(self.client)
        self.monitor.note_paused(True, "")
        if ok:
            # 手动暂停也做一次「剩余时长有没有继续减少」的复核，日志里能看到结论
            self.monitor.arm_pause_verify()
            # 客户端界面不会自己变，顺手让它结束加速会话（有游戏在跑时会跳过）
            self.monitor.schedule_session_sync()
        self.cfg.add_event("pause_manual", "手动暂停了加速时长" + (f"（{msg}）" if msg else ""))
        return {"ok": ok, "msg": msg}

    def recover_now(self) -> dict:
        if not self.client.has_credentials():
            raise ValueError("未找到雷神客户端日志令牌，请先运行雷神或在设置中登录")
        ok, msg = leigod_mod.call_recover(self.client)
        self.monitor.note_paused(False, "")
        self.cfg.add_event("recover_manual", "手动恢复了加速时长" + (f"（{msg}）" if msg else ""))
        return {"ok": ok, "msg": msg}

    def sync_client(self) -> dict:
        """让雷神客户端界面跟上「已暂停」：先按示教位置点，不行再重启。

        暂停时长本身由官方接口负责（最准），这里只解决界面不同步。
        自动暂停路径同样会调用这条同步逻辑。
        """
        ok, msg = client_ui.refresh_client(
            allow_click=bool(self.cfg.get("pause_via_client"))
        )
        if not ok:
            ok2, msg2 = sdk_control.stop_acceleration()
            if ok2:
                ok, msg = True, f"已结束加速会话，但界面未刷新（{msg}）"
            else:
                msg = f"{msg}；SDK：{msg2}"
        if ok:
            self.cfg.add_event("session_stopped", f"已刷新雷神客户端界面：{msg}")
        else:
            self.cfg.add_event(
                "session_stop_fail",
                f"时长已暂停，只是雷神界面没同步过来：{msg}（可再点一次「同步雷神界面」）",
            )
        return {"ok": ok, "msg": msg}

    def probe_pause_button(self) -> dict:
        """自检：能不能识别出客户端上的「停止加速」按钮（只探测，不点击）。"""
        return client_ui.probe_pause_button()

    def dump_uia(self) -> dict:
        """导出客户端控件树到 data/uia_dump.json，用于排查按钮叫什么。"""
        return client_ui.dump_uia()

    def learn_pause_point(self, timeout: float = 25.0) -> dict:
        """示教：让用户点一次「暂停时长」和一次弹窗「确定」，记下两处位置。"""
        r = client_ui.learn_pause_point(float(timeout))
        if r.get("ok"):
            self.cfg.add_event(
                "pause_point_learned", "已记住雷神「暂停时长」和弹窗「确定」的位置，以后自动点这两处"
            )
        return r

    def clear_pause_point(self) -> dict:
        return client_ui.clear_learned_point()

    def sync_client_available(self) -> dict:
        return {
            "available": client_ui.is_admin() and client_ui.client_running(),
            "admin": client_ui.is_admin(),
            "client_running": client_ui.client_running(),
            "pause_via_client": bool(self.cfg.get("pause_via_client")),
            "learned_point": client_ui.has_learned_point(),
        }

    # ---------- 账号令牌 ----------
    def test_token(self) -> dict:
        info = self.client.user_info()
        formatted = leigod_mod.format_info(info)
        with self.monitor._lock:
            self.monitor.leigod_status.update({
                "token_valid": True,
                "paused": formatted["paused"],
                "username": formatted["username"],
                "expire_text": formatted["expire_text"],
                "last_error": "",
            })
        return {"ok": True, "info": formatted}

    def set_token(self, token: str) -> dict:
        token = (token or "").strip()
        if not token:
            raise ValueError("令牌不能为空")
        self.client.set_token(token)
        info = self.client.user_info()  # 校验
        now_ms = int(time.time() * 1000)
        self.cfg.data["account_token"] = token
        # 手动粘贴＝新的一次人工登录：签发时间与 90 天计数都从头算
        self.cfg.data["token_issued_at"] = now_ms
        self.cfg.data["token_cycle_started_at"] = now_ms
        self.cfg.save()
        formatted = leigod_mod.format_info(info)
        with self.monitor._lock:
            self.monitor.leigod_status.update({
                "configured": True,
                "token_valid": True,
                "paused": formatted["paused"],
                "username": formatted["username"],
                "expire_text": formatted["expire_text"],
                "last_error": "",
            })
        self.cfg.add_event("token", "账号令牌已更新")
        return {"ok": True, "username": formatted["username"]}

    def open_login(self, reason: str = "manual") -> dict:
        """打开内嵌浏览器登录雷神官网，自动抓取 account_token。

        reason=renew 时是到期前的续期流程：标题会提示原因，且拿到的令牌
        不会重置 90 天累计。
        """
        with self._login_lock:
            if self._login_window is not None and self._login_window in (webview.windows or []):
                return {"ok": True, "msg": "登录窗口已打开"}
            if self._login_opening:
                return {"ok": True, "msg": "登录窗口正在打开"}
            self._login_opening = True
        # 稍等片刻再建窗口：WebView2 在 COM 输入同步调用中创建会抛 0x8001010d
        threading.Thread(target=self._open_login_window, args=(reason,), daemon=True).start()
        return {"ok": True, "msg": "正在打开登录窗口"}

    def _open_login_window(self, reason: str = "manual"):
        time.sleep(0.5)
        title = (
            "令牌即将到期 - 登录一次即可自动续期"
            if reason == "renew"
            else "登录雷神账号 - 登录成功后会自动关闭"
        )
        try:
            login_window = webview.create_window(
                title,
                "https://www.leigod.com/",
                width=1120,
                height=780,
                background_color="#0b0d12",
            )
            with self._login_lock:
                self._login_window = login_window
                self._login_opening = False
        except Exception:  # noqa: BLE001
            with self._login_lock:
                self._login_opening = False
            return
        self._poll_login_token(login_window, reason)

    def close_login(self) -> dict:
        """关闭登录窗口（用户放弃登录时用）。"""
        with self._login_lock:
            window = self._login_window
            self._login_window = None
        if window is None:
            return {"ok": True, "msg": "没有打开的登录窗口"}
        try:
            window.destroy()
        except Exception:  # noqa: BLE001
            pass
        return {"ok": True, "msg": "已关闭登录窗口"}

    def open_url(self, url: str = "") -> dict:
        """用系统默认浏览器打开链接（内嵌窗口里点外链会被 WebView2 拦掉，所以交给后端）。"""
        target = (url or "").strip() or PROJECT_URL
        # 只放行本项目仓库，避免接口被别处调用时当成任意链接跳板
        if not target.startswith(PROJECT_URL):
            raise ValueError("只支持打开本项目的开源仓库地址")
        try:
            os.startfile(target)  # type: ignore[attr-defined]  # noqa: S606 - Windows 默认浏览器
        except AttributeError:  # 非 Windows 兜底
            import webbrowser

            webbrowser.open(target)
        return {"ok": True, "url": target}

    # ---------- 令牌续期 ----------
    def token_status(self) -> dict:
        """令牌剩余时间：token 本身不含到期时间，只能按签发时间倒推 7 天。"""
        now_ms = int(time.time() * 1000)
        issued = int(self.cfg.get("token_issued_at") or 0)
        cycle = int(self.cfg.get("token_cycle_started_at") or 0)
        configured = bool(self.cfg.get("account_token"))
        age_days = (now_ms - issued) / 86400000.0 if issued else 0.0
        remain_days = max(0.0, TOKEN_LIFETIME_DAYS - age_days) if issued else 0.0
        cycle_days = (now_ms - cycle) / 86400000.0 if cycle else 0.0
        limit_reached = bool(cycle and cycle_days >= TOKEN_MAX_RENEW_DAYS)
        return {
            "configured": configured,
            "issued_at": issued,
            "age_days": round(age_days, 2),
            "remain_days": round(remain_days, 2),
            "remain_hours": int(remain_days * 24),
            "expiring": bool(configured and issued and remain_days <= TOKEN_RENEW_BEFORE_DAYS),
            "expired": bool(configured and issued and remain_days <= 0),
            "renew_enabled": bool(self.cfg.get("token_renew_enabled")),
            "cycle_days": round(cycle_days, 1),
            "max_days": TOKEN_MAX_RENEW_DAYS,
            "limit_reached": limit_reached,
            "renewing": self._renewing,
            "needs_manual": bool(self._renew_quiet),
            "lifetime_days": TOKEN_LIFETIME_DAYS,
        }

    def set_token_renew(self, enabled: bool) -> dict:
        self.cfg.set("token_renew_enabled", bool(enabled))
        return {"ok": True, "enabled": bool(enabled)}

    def set_game_free_accel(self, game_id: str, enabled: bool) -> dict:
        """在「我的游戏」里把某个游戏标记为免费加速（不消耗时长）。"""
        game = self.cfg.set_game_free_accel(str(game_id), bool(enabled))
        if not game:
            raise ValueError("游戏不存在")
        name = game.get("name") or ""
        self.cfg.add_event(
            "blacklist",
            f"已将「{name}」{'加入' if enabled else '移出'}免时长加速名单",
        )
        return {"ok": True, "game": game, "free_accel": bool(enabled)}

    def set_free_blacklist(self, names=None, enabled=None) -> dict:
        """保存免时长加速名单：names 传列表则整体替换，enabled 传布尔则切总开关。"""
        changed = False
        if enabled is not None:
            flag = bool(enabled)
            if bool(self.cfg.get("free_blacklist_enabled")) != flag:
                self.cfg.set("free_blacklist_enabled", flag)
                changed = True
                self.cfg.add_event(
                    "blacklist",
                    "已开启免时长加速名单" if flag else "已关闭免时长加速名单",
                )
        if names is not None:
            if not isinstance(names, (list, tuple)):
                raise ValueError("黑名单必须是名称列表")
            cleaned: list[str] = []
            seen: set[str] = set()
            for item in names:
                name = str(item or "").strip()
                if not name:
                    continue
                key = name.lower()
                if key in seen:
                    continue
                seen.add(key)
                cleaned.append(name[:60])
                if len(cleaned) >= 200:
                    break
            if cleaned != list(self.cfg.get("free_blacklist") or []):
                self.cfg.set("free_blacklist", cleaned)
                changed = True
                self.cfg.add_event("blacklist", f"免时长加速名单已更新（共 {len(cleaned)} 项）")
        return {
            "ok": True,
            "changed": changed,
            "free_blacklist_enabled": bool(self.cfg.get("free_blacklist_enabled")),
            "free_blacklist": list(self.cfg.get("free_blacklist") or []),
        }

    def renew_token(self, auto: bool = False) -> dict:
        """续期一次：先静默试，拿不到再弹登录窗。"""
        st = self.token_status()
        if not st["configured"]:
            raise ValueError("还没有配置账号令牌，请先登录一次")
        if st["limit_reached"]:
            raise ValueError(f"自动续期已累计 {TOKEN_MAX_RENEW_DAYS} 天，请手动登录一次")
        if self._renewing:
            return {"ok": True, "msg": "正在续期中"}
        if auto and self._renew_quiet:
            # 自动流程本轮已弹过窗，等用户自己点「续期令牌」
            return {"ok": True, "msg": "已提示过，等待手动登录"}
        if auto and (time.time() - self._last_renew_attempt) < RENEW_RETRY_SECONDS:
            return {"ok": True, "msg": "刚试过，稍后再试"}
        if not auto:
            self._renew_quiet = False  # 用户主动点了：重新允许自动弹窗
        self._last_renew_attempt = time.time()
        self._renewing = True
        threading.Thread(target=self._renew_worker, args=(auto,), daemon=True).start()
        return {"ok": True, "msg": "正在尝试续期"}

    def _renew_worker(self, auto: bool):
        try:
            if auto:
                # 后台自动流程绝不在子线程创建隐藏/可见 WebView2 窗口：
                # 在 pythonnet + WinForms 下跨线程 create_window/evaluate_js 会触发
                # 0x8001010d 死锁导致主窗口无响应。只记录一次提示事件，等用户手动点登录。
                self._renew_quiet = True
                self.cfg.add_event(
                    "token",
                    "令牌即将到期：为避免后台弹窗卡死，已改为仅记录提示，请在设置页手动登录续期",
                )
                return
            self.open_login(reason="renew")
        except Exception as exc:  # noqa: BLE001
            self.cfg.add_event("token", f"自动续期失败：{type(exc).__name__}: {exc}")
        finally:
            self._renewing = False

    def _silent_probe(self) -> str:
        """隐藏窗口打开官网，尝试拿到与当前不同的可用令牌。

        登录接口有验证码，这条路能不能成完全取决于浏览器登录态还在不在：
        成则用户无感，败则由调用方退回弹窗。返回空串表示失败。
        """
        try:
            probe = webview.create_window(
                "令牌续期检查",
                "https://www.leigod.com/",
                width=900,
                height=700,
                hidden=True,
                background_color="#ffffff",
            )
        except Exception:  # noqa: BLE001
            return ""
        if probe is None:
            return ""
        try:
            old = self.cfg.get("account_token") or ""
            # 第一轮：正常加载，看前端会不会自己换出新令牌
            if self._probe_until(probe, old, seconds=12.0):
                return self._probe_token
            # 第二轮：把本地旧令牌清掉再重载，给「凭登录态重新签发」一次机会。
            # 失败也无副作用：登录窗口本来就要重新登录。
            try:
                probe.evaluate_js(
                    "try{localStorage.removeItem('account_token')}catch(e){};location.reload()"
                )
            except Exception:  # noqa: BLE001
                return ""
            if self._probe_until(probe, old, seconds=13.0):
                return self._probe_token
            return ""
        finally:
            try:
                probe.destroy()
            except Exception:  # noqa: BLE001
                pass

    def _probe_until(self, probe, old: str, seconds: float) -> bool:
        """在给定时间内轮询隐藏窗口；拿到可用新令牌就记下来并返回 True。"""
        self._probe_token = ""
        deadline = time.time() + seconds
        while time.time() < deadline:
            if probe not in (webview.windows or []):
                return False
            try:
                token = probe.evaluate_js(LOGIN_POLL_JS)
            except Exception:  # noqa: BLE001
                token = None
            if isinstance(token, str) and len(token) > 16 and token != old:
                # 只认「换了新值且接口能调通」的令牌，避免读到旧缓存
                try:
                    leigod_mod.LeigodClient(token).user_info(timeout=8)
                except Exception:  # noqa: BLE001
                    time.sleep(2)
                    continue
                self._probe_token = token
                return True
            time.sleep(2)
        return False

    def _store_renewed(self, token: str):
        self.client.set_token(token)
        self.cfg.data["account_token"] = token
        # 签发时间更新，有效期重新计 7 天；90 天累计不动
        self.cfg.data["token_issued_at"] = int(time.time() * 1000)
        self.cfg.save()
        with self.monitor._lock:
            self.monitor.leigod_status.update({
                "configured": True,
                "token_valid": True,
                "paused": self.monitor.leigod_status.get("paused"),
                "last_error": "",
            })
        self.cfg.add_event("token", f"已自动续期账号令牌（静默完成，有效期重新计 {TOKEN_LIFETIME_DAYS} 天）")
        self._notify_frontend("leigod-token-updated")

    def token_watch_loop(self):
        """后台看护：剩最后 1 天自动续；到 3 个月上限时提醒一次。"""
        time.sleep(45)  # 让启动阶段先忙完
        while True:
            try:
                self._token_watch_tick()
            except Exception:  # noqa: BLE001
                pass
            time.sleep(600)

    def _token_watch_tick(self):
        st = self.token_status()
        if not st["configured"]:
            return
        if st["limit_reached"]:
            day = time.strftime("%Y-%m-%d")
            if self._limit_notified_day != day:
                self._limit_notified_day = day
                self.cfg.add_event(
                    "token",
                    f"自动续期已累计 {TOKEN_MAX_RENEW_DAYS} 天，请手动登录一次以重新起算（避免同一个令牌长期有效被劫持）",
                )
            return
        if not (st["expiring"] and st["renew_enabled"]):
            return
        if time.time() - self._last_renew_attempt >= RENEW_RETRY_SECONDS:
            self.renew_token(auto=True)

    def _poll_login_token(self, login_window, reason: str = "manual"):
        for _ in range(900):  # 最多等 30 分钟
            if login_window not in (webview.windows or []):
                with self._login_lock:
                    self._login_window = None
                return
            token = None
            try:
                token = login_window.evaluate_js(LOGIN_POLL_JS)
            except Exception:  # noqa: BLE001
                token = None
            if token and isinstance(token, str) and len(token) > 16:
                old = self.cfg.get("account_token")
                if old != token:
                    now_ms = int(time.time() * 1000)
                    self.client.set_token(token)
                    # 顺便记签发时间：有效期按这个倒推，续期判断全靠它
                    self.cfg.data["account_token"] = token
                    self.cfg.data["token_issued_at"] = now_ms
                    if reason != "renew":
                        # 人工登录会重置 90 天计数，自动续期不会
                        self.cfg.data["token_cycle_started_at"] = now_ms
                    self.cfg.save()
                    detail = "已自动续期账号令牌" if reason == "renew" else "通过登录窗口获取到新的账号令牌"
                    self.cfg.add_event("token", detail)
                else:
                    self.cfg.add_event("token", "登录窗口检测到令牌（未变化）")
                with self.monitor._lock:
                    self.monitor.leigod_status.update({
                        "configured": True,
                        "token_valid": True,
                        "last_error": "",
                    })
                self._notify_frontend("leigod-token-updated")
                try:
                    login_window.destroy()
                except Exception:  # noqa: BLE001
                    pass
                with self._login_lock:
                    self._login_window = None
                return
            time.sleep(2)
        with self._login_lock:
            self._login_window = None

    def _notify_frontend(self, event_name: str):
        if self.window is None:
            return
        try:
            self.window.evaluate_js(
                f"window.dispatchEvent(new CustomEvent('{event_name}'))"
            )
        except Exception:  # noqa: BLE001
            pass

    # ---------- 游戏管理 ----------
    def add_games(self, games) -> dict:
        added, skipped = 0, 0
        for game in games or []:
            if not isinstance(game, dict):
                continue
            # 兜底：明显是工具软件（IDE/浏览器/运行时）的条目不写入监控列表
            if is_non_game_entry(game.get("exes"), game.get("install_dir")):
                skipped += 1
                continue
            result = self.cfg.add_game(game)
            if result is None:
                skipped += 1
            else:
                added += 1
        if added:
            self.cfg.add_event("game_add", f"添加了 {added} 个监控游戏")
        return {"ok": True, "added": added, "skipped": skipped}

    def remove_game(self, game_id: str) -> dict:
        changed = self.cfg.remove_game(game_id)
        if changed:
            self.cfg.add_event("game_remove", "移除了一个监控游戏")
        return {"ok": changed}

    def set_game_enabled(self, game_id: str, enabled: bool) -> dict:
        changed = self.cfg.set_game_enabled(game_id, bool(enabled))
        return {"ok": changed}

    def refresh_icons(self) -> dict:
        """清空图标缓存重新提取（游戏更新换了 exe、或图标显示不对时用）。"""
        games = self.cfg.get("games") or []
        self.icons.rebuild(games)
        self.cfg.add_event("icons", "重新识别了游戏图标")
        return {"ok": True, "count": len(games)}

    def pick_exe(self) -> dict:
        """打开文件选择框手动添加游戏 exe。"""
        if self.window is None:
            raise ValueError("窗口尚未就绪")
        paths: list[str] = []
        try:
            paths = _native_pick_exe(self.cfg.get("last_exe_dir") or "")
        except Exception as exc:  # noqa: BLE001
            # 原生对话框失败时退回 pywebview 自带对话框
            try:
                dialog_paths = self.window.create_file_dialog(
                    _dialog_open_type(),
                    allow_multiple=True,
                    file_types=("Executable (*.exe)",),
                )
                paths = list(dialog_paths or [])
            except Exception as exc2:  # noqa: BLE001
                return {"ok": False, "added": [], "error": f"打开文件选择框失败：{exc2 or exc}"}
        if not paths:
            return {"ok": False, "added": []}
        if isinstance(paths, str):
            paths = [paths]
        names = []
        for path in paths:
            path = os.path.abspath(path)
            display = _exe_display_name(path)
            self.cfg.add_game({
                "name": display,
                "source": "手动添加",
                "install_dir": os.path.dirname(path),
                "exes": [os.path.basename(path).lower()],
            })
            names.append(display)
        if names:
            self.cfg.set("last_exe_dir", os.path.dirname(os.path.abspath(paths[0])))
            self.cfg.add_event("game_add", f"手动添加游戏：{('、'.join(names))}")
        return {"ok": True, "added": names}

    # ---------- 扫描 ----------
    def start_scan(self) -> dict:
        started = self.scanner.start()
        if started:
            self.cfg.add_event("scan", "开始扫描磁盘游戏")
        return {"ok": True, "started": started}

    def get_scan_status(self) -> dict:
        status = self.scanner.status()
        results = status.get("results") or []
        if not results:
            return status
        # 扫描结果也带图标：和「我的游戏」共用同一套缓存（键就是安装目录 + exe 列表），
        # 先加过的游戏这里能直接命中，不会重复提取。
        # 磁盘扫描的假阳性可能上百条，只给前若干条排队，免得图标线程被垃圾条目堵住。
        view = []
        for index, candidate in enumerate(results):
            item = dict(candidate)
            if index < _SCAN_ICON_LIMIT:
                try:
                    item["icon"] = self.icons.url_for(candidate)
                except Exception:  # noqa: BLE001
                    item["icon"] = ""
            else:
                item["icon"] = ""
            view.append(item)
        status["results"] = view
        return status


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):  # 静默访问日志
        pass

    def do_GET(self):
        path = self.path.split("?")[0]
        # 游戏图标：文件名是「exe 路径+大小+修改时间」的哈希，内容不会变，可以长期缓存
        if path.startswith("/icons/"):
            name = path[len("/icons/"):]
            if _ICON_DIR and re.fullmatch(r"[0-9a-f]{16}\.png", name):
                full = os.path.join(_ICON_DIR, name)
                try:
                    with open(full, "rb") as f:
                        data = f.read()
                except OSError:
                    self.send_error(404)
                    return
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "public, max-age=31536000, immutable")
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return
            self.send_error(404)
            return
        if path.startswith("/api/"):
            self.send_error(404)
            return
        return super().do_GET()

    # 前端通过本地 HTTP 调用后端方法（不用 pywebview 的 JS 桥：
    # 桥接在 pythonnet 下会与后端线程争 GIL，导致窗口卡死被系统强杀）
    def do_POST(self):
        if not self.path.startswith("/api/"):
            self.send_error(404)
            return
        name = self.path[5:].split("?")[0].strip("/")
        api = _API
        payload: dict
        status = 200
        if api is None or name.startswith("_") or not callable(getattr(api, name, None)):
            payload = {"ok": False, "error": f"后端方法不存在：{name}"}
        else:
            try:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                body = json.loads(raw.decode("utf-8") or "{}")
                args = body.get("args") if isinstance(body, dict) else None
                if args is None:
                    args = []
                elif not isinstance(args, list):
                    args = [args]
                payload = {"ok": True, "data": getattr(api, name)(*args)}
            except Exception as exc:  # noqa: BLE001
                payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        data = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass


_API = None  # type: ignore[var-annotated]  # 由 main() 注入，供 HTTP 路由调用
_ICON_DIR = os.path.join(ROOT, "data", "icons")


def _start_http_server() -> int:
    dist_dir = os.path.join(RESOURCE_DIR, "frontend", "dist")
    if not os.path.isdir(dist_dir) or not os.path.isfile(os.path.join(dist_dir, "index.html")):
        dist_dir = None

    if dist_dir is None:
        # 前端未构建：给出占位提示页
        import tempfile
        dist_dir = tempfile.mkdtemp(prefix="leigod-guard-fallback-")
        with open(os.path.join(dist_dir, "index.html"), "w", encoding="utf-8") as f:
            f.write(
                "<html><head><meta charset='utf-8'><title>雷神守护</title></head>"
                "<body style='font-family:sans-serif;background:#0b0d12;color:#e6e6e6;"
                "display:flex;align-items:center;justify-content:center;height:100vh'>"
                "<div><h2>前端尚未构建</h2><p>请先在 frontend 目录执行 <code>npm run build</code>，"
                "然后重新启动程序。</p></div></body></html>"
            )

    handler = functools.partial(_QuietHandler, directory=dist_dir)
    socketserver.TCPServer.allow_reuse_address = True
    httpd = socketserver.ThreadingTCPServer(("127.0.0.1", 0), handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True, name="http-server")
    thread.start()
    return port


_single_instance_handle = None
_SHOW_EVENT_NAME = "Local\\LeiGodGuard_ShowWindow"


def _signal_existing_instance() -> bool:
    """通知已在后台静默运行的实例把主窗口显示出来。"""
    try:
        import ctypes

        EVENT_MODIFY_STATE = 0x0002
        kernel32 = ctypes.windll.kernel32
        ev = kernel32.OpenEventW(EVENT_MODIFY_STATE, False, _SHOW_EVENT_NAME)
        if not ev:
            return False
        try:
            return bool(kernel32.SetEvent(ev))
        finally:
            kernel32.CloseHandle(ev)
    except Exception:  # noqa: BLE001
        return False


def _start_show_event_listener(window) -> None:
    """监听唤醒事件：用户再次打开 exe 时把隐藏的后台主窗口拉起来。"""
    if os.name != "nt":
        return

    def _listen():
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            ev = kernel32.CreateEventW(None, False, False, _SHOW_EVENT_NAME)
            if not ev:
                return
            INFINITE = 0xFFFFFFFF
            try:
                while True:
                    rc = kernel32.WaitForSingleObject(ev, INFINITE)
                    if rc != 0:
                        time.sleep(0.5)
                        continue
                    try:
                        window.show()
                        window.restore()
                    except Exception:  # noqa: BLE001
                        pass
            finally:
                kernel32.CloseHandle(ev)
        except Exception:  # noqa: BLE001
            pass

    threading.Thread(target=_listen, daemon=True, name="show-window-listener").start()


def _acquire_single_instance() -> bool:
    """通过 Windows 命名互斥体保证只运行一个实例。"""
    global _single_instance_handle
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        _single_instance_handle = kernel32.CreateMutexW(None, False, "Global\\LeiGodGuard_SingleInstance")
        if not _single_instance_handle:
            return True
        ERROR_ALREADY_EXISTS = 183
        if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
            if "--minimized" in sys.argv:
                # 看门狗在后台拉起时撞上已在运行的实例：静默退出，
                # 不要弹窗——用户可能正打着游戏，什么都没做
                return False
            # 已有后台静默实例在跑：优先唤醒它的主窗口，而不是弹窗报错
            if _signal_existing_instance():
                return False
            try:
                ctypes.windll.user32.MessageBoxW(
                    None, "雷神守护已经在运行中，请勿重复启动。", "雷神守护", 0x40
                )
            except Exception:  # noqa: BLE001
                pass
            return False
        return True
    except Exception:  # noqa: BLE001
        return True


def _release_single_instance() -> None:
    """主动放掉单实例锁，交给即将启动的管理员实例。"""
    global _single_instance_handle
    if not _single_instance_handle:
        return
    try:
        import ctypes

        ctypes.windll.kernel32.CloseHandle(_single_instance_handle)
    except Exception:  # noqa: BLE001
        pass
    _single_instance_handle = None


def _relaunch_elevated() -> bool:
    """以管理员权限重新启动自己，返回是否已把新实例拉起来。"""
    import ctypes

    import runtime

    exe = runtime.gui_exe()
    # 启动参数要带过去：看门狗拉起时是 --minimized，提权后也得继续最小化。
    # 源码模式要先给脚本路径，exe 模式直接把自己的路径当命令。
    extra = [a for a in sys.argv[1:] if a.startswith("--")]
    args = runtime.main_params(extra)
    try:
        rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, args, runtime.ROOT, 1)
        return rc > 32  # >32 表示成功发起，否则是被拒绝/失败的错误码
    except Exception:  # noqa: BLE001
        return False


def main():
    global _API

    # 打包版只有这一个入口：看门狗靠 --watcher 复用同一个 exe。
    # 单独再打一个 watcher.exe 会让两份代码版本可能不一致，也会让
    # 「以管理员重启」和「开机自启」的路径分成两套。
    # 必须放在提权检查之前：看门狗自己会处理权限，不能被这里先提权成主程序。
    if "--watcher" in sys.argv:
        import watcher as watcher_mod

        return watcher_mod.main()

    # 雷神客户端和 SDK 都以管理员权限运行，普通权限下 UIPI 会拦掉所有
    # 窗口消息和模拟输入，界面同步（点掉「停止加速」）就做不到。
    # 所以先自请提权重启；用户拒绝的话继续跑，只是同步功能不可用。
    # 开机自启带 --no-elevate：注册表 Run 项拉不起 UAC 弹窗，不折腾。
    if "--no-elevate" not in sys.argv and not client_ui.is_admin():
        if _relaunch_elevated():
            return
        print("[elevate] 未获得管理员权限，客户端界面同步不可用", file=sys.stderr)

    if not _acquire_single_instance():
        return

    cfg = Config()
    # 旧版自启是「注册表 Run + --no-elevate」，开机会以普通权限运行，
    # 界面同步一直会失败。这里静默升级成计划任务（最高权限、不弹 UAC）。
    try:
        if autostart.migrate():
            cfg.add_event(
                "autostart",
                "开机自启已升级为最高权限启动，下次开机可直接同步雷神界面",
            )
    except Exception:  # noqa: BLE001
        pass
    if getattr(cfg, "_unreadable_token", False):
        cfg.add_event(
            "token",
            "本地令牌密文无法解密（可能更换了 Windows 账户或整机迁移），请重新登录一次",
        )
    client = leigod_mod.LeigodClient(cfg.get("account_token") or "")
    # 上次是不是「没走正常退出」（关机被带走 / 断电 / 强杀）：
    # pending 标记 + 残留的 session 文件，任一成立都说明可能漏了暂停
    pending_pause = cfg.read_pending_pause()
    dirty_exit = cfg.take_dirty_exit()
    cfg.begin_session()

    # 读取雷神客户端本地状态：当前是否在加速、加速的是哪个游戏
    watcher = leigod_local.LeigodLocalWatcher()
    monitor = Monitor(cfg, client, watcher)
    monitor.arm_startup_catchup(pending_pause, dirty_exit)
    monitor.start()
    scanner = GameScanner()
    api = Api(cfg, client, monitor, scanner)
    _API = api
    # 后台先把已有游戏的图标生成好，用户点开「我的游戏」时基本就绪
    try:
        api.icons.prewarm(cfg.get("games"))
    except Exception:  # noqa: BLE001
        pass

    # 令牌看护：account_token 约 7 天过期，到期前自动续一次（静默优先、失败弹窗）
    threading.Thread(target=api.token_watch_loop, daemon=True).start()

    # 关机/注销/睡眠前抢着暂停：系统会在杀进程前先发 WM_QUERYENDSESSION，
    # 我们借这几秒钟把暂停接口打出去（状态机来不及，进程一死就全完了）。
    shutdown_watch = shutdown_hook.ShutdownHook(
        on_exit_event=monitor.pause_for_exit,
        on_suspend=monitor.pause_on_suspend,
        logger=lambda msg: print(msg, flush=True),
    )
    shutdown_watch.start()

    port = _start_http_server()

    # 任务栏图标归属 + 窗口图标（必须在建窗口前设 AppUserModelID）
    _set_app_user_model_id()

    # 注意：这里不传 js_api。pywebview 的 JS 桥在 pythonnet 下会与后端线程
    # 争抢 GIL 导致窗口卡死（系统以「无响应」强杀），因此 API 统一走本地 HTTP。
    start_minimized = "--minimized" in sys.argv
    window = webview.create_window(
        WINDOW_TITLE,
        f"http://127.0.0.1:{port}/",
        width=1180,
        height=800,
        min_size=(980, 660),
        background_color="#0b0d12",
        hidden=start_minimized,
    )
    api.attach_window(window)
    _start_show_event_listener(window)

    def _after_start():
        # --minimized 下使用 hidden=True 启动（pywebview 会 Opacity=0 -> Show -> Hide），
        # 彻底做到零弹窗、零闪烁、无任务栏占位；再次双击 exe 时通过唤醒事件显示窗口。
        return

    # private_mode=False + 固定 storage_path：把内嵌浏览器的登录态留在本机，
    # 到期续期时才有机会免验证码拿到新令牌（之前是临时会话，每次都得重新登录）。
    try:
        os.makedirs(WEBVIEW_STORAGE, exist_ok=True)
    except OSError:
        pass
    webview.start(
        icon=_window_icon(),
        func=_after_start,
        private_mode=False,
        storage_path=WEBVIEW_STORAGE,
    )
    monitor.stop()
    shutdown_watch.stop()
    cfg.end_session()  # 正常退出：清掉 session 标记，下次启动才不会误判


if __name__ == "__main__":
    # 崩溃也留痕：pythonw 下看不到任何输出，只能靠日志文件排查
    import faulthandler
    import traceback

    try:
        faulthandler.enable(file=sys.stderr)
    except Exception:  # noqa: BLE001
        pass
    try:
        main()
    except Exception:  # noqa: BLE001
        print("\n===== 启动失败 ", time.strftime("%Y-%m-%d %H:%M:%S"), " =====", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        raise
