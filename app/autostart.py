"""开机自启动。

为什么不用原来的「注册表 Run 项」：
  雷神客户端和 SDK 都以管理员权限运行，普通权限下 Windows 的 UIPI 会拦掉
  一切跨权限窗口操作，「点暂停时长同步界面」就做不了。
  而 Run 项是 CreateProcess 直接拉起，不会触发提升，开机后只能是普通权限。

所以优先用「任务计划程序」：`schtasks /SC ONLOGON /RL HIGHEST`。任务由系统
调度、以最高权限启动，**不会弹 UAC**，开机即是管理员。

计划任务建不了（账户不是管理员、被安全软件拦截等）时回退到 Run 项，
程序启动后自己会再请求一次提权（用户系统若设成「不提示直接提升」则无感）。
"""

from __future__ import annotations

import os
import subprocess
import sys
import time

import runtime

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "LeigodGuard"
TASK_NAME = "LeigodGuard"
# 看门狗：雷神一启动就把主程序拉起来。它与主程序是两套自启，互不影响。
WATCH_VALUE = "LeigodGuardWatcher"
WATCH_TASK = "LeigodWatch"
ROOT = runtime.ROOT

_CREATE_NO_WINDOW = 0x08000000


def _pythonw() -> str:
    """优先用同目录下的 pythonw.exe（不弹黑框）；打包后就是本 exe。"""
    return runtime.gui_exe()


def command() -> str:
    """要执行的命令行。开机自启默认带 --minimized，静默收进任务栏不弹主窗口。"""
    return runtime.subprocess_quote(runtime.main_cmd(["--minimized"]))


def _is_admin() -> bool:
    if os.name != "nt":
        return False
    try:
        import ctypes

        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:  # noqa: BLE001
        return False


def _run(args: list[str], timeout: float = 15.0) -> bool:
    try:
        r = subprocess.run(
            args,
            capture_output=True,
            timeout=timeout,
            creationflags=_CREATE_NO_WINDOW,
        )
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------- 计划任务
# 前端每 5 秒拉一次设置，schtasks 起子进程不便宜，缓存 10 秒
_task_cache = {"at": 0.0, "ok": False}


def task_exists(force: bool = False) -> bool:
    if os.name != "nt":
        return False
    if not force and time.time() - _task_cache["at"] < 10:
        return bool(_task_cache["ok"])
    ok = _run(["schtasks", "/Query", "/TN", TASK_NAME])
    _task_cache.update({"at": time.time(), "ok": ok})
    return ok


def _create_task(cmd: str) -> bool:
    ok = _run(
        [
            "schtasks",
            "/Create",
            "/TN",
            TASK_NAME,
            "/TR",
            cmd,
            "/SC",
            "ONLOGON",
            "/RL",
            "HIGHEST",
            "/F",
        ]
    )
    _task_cache.update({"at": time.time() if ok else 0.0, "ok": ok})
    return ok


def _delete_task() -> None:
    if os.name != "nt":
        return
    _run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"])
    _task_cache.update({"at": time.time(), "ok": False})


# ---------------------------------------------------------------- 注册表 Run
def run_value_exists() -> bool:
    if os.name != "nt":
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            winreg.QueryValueEx(key, VALUE_NAME)
        return True
    except (ImportError, OSError):
        return False


def _write_run(cmd: str) -> bool:
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE
        ) as key:
            winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ, cmd)
        return True
    except (ImportError, OSError):
        return False


def _delete_run() -> None:
    if os.name != "nt":
        return
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE
        ) as key:
            try:
                winreg.DeleteValue(key, VALUE_NAME)
            except FileNotFoundError:
                pass
    except (ImportError, OSError):
        pass


# ---------------------------------------------------------------- 对外
def mode() -> str:
    """当前自启方式："task"（最高权限）/ "run"（普通权限）/ ""（未开启）。"""
    if task_exists():
        return "task"
    if run_value_exists():
        return "run"
    return ""


def is_enabled() -> bool:
    return bool(mode())


def set_enabled(enabled: bool) -> bool:
    if os.name != "nt":
        return False
    if not enabled:
        _delete_task()
        _delete_run()
        return not is_enabled()

    cmd = command()
    # 首选计划任务：以最高权限启动，界面同步才能用
    if _is_admin() and _create_task(cmd):
        _delete_run()  # 清掉旧版 Run 项，否则会开机启动两份
        return True
    # 建不了任务就退回 Run 项；程序启动后会自己再请求提权
    return _write_run(cmd)


def migrate() -> bool:
    """把旧的「Run 项 + --no-elevate」升级成计划任务。

    只在已经开着自启（Run 项存在）且当前有管理员权限时动手；
    返回是否真的做了升级，便于调用方记一条事件。
    """
    if os.name != "nt" or not _is_admin():
        return False
    if task_exists():
        # 任务已在，顺手清掉可能残留的旧 Run 项，避免开机启动两份
        if run_value_exists():
            _delete_run()
        return False
    if not run_value_exists():
        return False
    return set_enabled(True)


# ------------------------------------------------------------ 看门狗（雷神启动即运行）
def watch_command() -> str:
    return runtime.subprocess_quote(runtime.watcher_cmd())


_watch_cache = {"at": 0.0, "ok": False}


def watch_task_exists(force: bool = False) -> bool:
    if os.name != "nt":
        return False
    if not force and time.time() - _watch_cache["at"] < 10:
        return bool(_watch_cache["ok"])
    ok = _run(["schtasks", "/Query", "/TN", WATCH_TASK])
    _watch_cache.update({"at": time.time(), "ok": ok})
    return ok


def _watch_run_exists() -> bool:
    if os.name != "nt":
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            winreg.QueryValueEx(key, WATCH_VALUE)
        return True
    except (ImportError, OSError):
        return False


def _write_watch_run() -> bool:
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE
        ) as key:
            winreg.SetValueEx(key, WATCH_VALUE, 0, winreg.REG_SZ, watch_command())
        return True
    except (ImportError, OSError):
        return False


def _delete_watch_run() -> None:
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE
        ) as key:
            try:
                winreg.DeleteValue(key, WATCH_VALUE)
            except FileNotFoundError:
                pass
    except (ImportError, OSError):
        pass


def watch_mode() -> str:
    """看门狗目前的自启方式："task" / "run" / ""。"""
    if watch_task_exists():
        return "task"
    if _watch_run_exists():
        return "run"
    return ""


_watch_pid_cache: dict = {"at": 0.0, "pid": None}


def watch_process_running() -> int | None:
    """看门狗进程在不在跑，返回 pid。

    界面要显示"当前是否生效"，所以这里实时查；结果缓存 5 秒，
    因为前端会定时拉设置，没必要每次都枚举一遍进程。
    """
    if os.name != "nt":
        return None
    if time.time() - _watch_pid_cache["at"] < 5:
        return _watch_pid_cache["pid"]
    pid = _find_watcher_pid()
    _watch_pid_cache.update({"at": time.time(), "pid": pid})
    return pid


_WATCHER_MUTEX = "Local\\LeiGodGuardWatcher"


def _mutex_exists(name: str) -> bool:
    try:
        import ctypes

        SYNCHRONIZE = 0x00100000
        h = ctypes.windll.kernel32.OpenMutexW(SYNCHRONIZE, False, name)
        if h:
            ctypes.windll.kernel32.CloseHandle(h)
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _find_watcher_pid() -> int | None:
    if os.name != "nt":
        return None
    # 看门狗自己持有同名互斥体：比读命令行可靠（跨权限读 cmdline 会 AccessDenied）
    if _mutex_exists(_WATCHER_MUTEX):
        return -1
    try:
        import psutil

        it = psutil.process_iter(["pid", "name", "cmdline"])
        while True:
            try:
                p = next(it)
            except StopIteration:
                return None
            except Exception:  # noqa: BLE001
                continue
            try:
                cl = p.info.get("cmdline") or []
            except Exception:  # noqa: BLE001
                continue
            if runtime.is_watcher_cmdline(cl):
                return int(p.info["pid"])
    except Exception:  # noqa: BLE001
        return None


def _kill_watcher() -> None:
    if os.name != "nt":
        return
    try:
        import psutil

        for p in psutil.process_iter(["pid", "cmdline"]):
            try:
                cl = p.info.get("cmdline") or []
            except Exception:  # noqa: BLE001
                continue
            if runtime.is_watcher_cmdline(cl):
                try:
                    p.terminate()
                except Exception:  # noqa: BLE001
                    pass
    except Exception:  # noqa: BLE001
        pass


def start_watcher_now() -> bool:
    """设置刚打开时立即生效，不用等下次登录。"""
    if os.name != "nt":
        return False
    if _mutex_exists(_WATCHER_MUTEX):
        return True  # 已经在跑了，别起第二个
    if watch_task_exists(force=True) and _run(["schtasks", "/Run", "/TN", WATCH_TASK]):
        _watch_pid_cache.update({"at": 0.0, "pid": None})
        return True
    try:
        # DETACHED_PROCESS：别让它跟着主程序退出（用户关掉界面后还要继续盯雷神）
        subprocess.Popen(
            runtime.watcher_cmd(),
            cwd=ROOT,
            close_fds=True,
            creationflags=0x00000008 | 0x00000200,
        )
        _watch_pid_cache.update({"at": 0.0, "pid": None})
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"[watch] 启动看门狗失败：{exc}")
        return False


def set_watch_enabled(enabled: bool) -> bool:
    """开关「雷神启动时自动运行本工具」。

    计划任务（最高权限）优先：看门狗拉起的主程序继承管理员，界面同步才可用。
    建不了任务就退回 Run 项，主程序启动后会自己请求提权。
    """
    if os.name != "nt":
        return False
    if not enabled:
        _run(["schtasks", "/End", "/TN", WATCH_TASK])
        _run(["schtasks", "/Delete", "/TN", WATCH_TASK, "/F"])
        _delete_watch_run()
        _kill_watcher()
        _watch_cache.update({"at": time.time(), "ok": False})
        _watch_pid_cache.update({"at": 0.0, "pid": None})
        return True

    ok = False
    if _is_admin() and _run(
        [
            "schtasks",
            "/Create",
            "/TN",
            WATCH_TASK,
            "/TR",
            watch_command(),
            "/SC",
            "ONLOGON",
            "/RL",
            "HIGHEST",
            "/F",
        ]
    ):
        _delete_watch_run()  # 别登录时启动两份
        ok = True
    if not ok:
        ok = _write_watch_run()
    _watch_cache.update({"at": time.time() if ok else 0.0, "ok": ok})
    _watch_pid_cache.update({"at": 0.0, "pid": None})
    if ok:
        start_watcher_now()
    return ok
