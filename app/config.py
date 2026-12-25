"""配置与事件存储（JSON / JSONL）。"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid

import secure_store

# 数据目录必须是「exe 旁边」而不是解包临时目录，否则打包后配置、日志、
# 令牌全写进 _internal 里，程序一关就丢。统一由 runtime 判断运行形态。
import runtime

ROOT = runtime.ROOT
DATA_DIR = os.path.join(ROOT, "data")
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
EVENTS_PATH = os.path.join(DATA_DIR, "events.jsonl")
# 关机前写下的「待补暂停」标记：接口没调通时，下次启动第一时间补上
PENDING_PAUSE_PATH = os.path.join(DATA_DIR, "pending_pause.json")
# 运行中标记：正常退出会删掉，残留说明上次是关机/断电/强杀
SESSION_PATH = os.path.join(DATA_DIR, "session.json")

# 令牌密文在文件里的字段名；明文 account_token 只在内存里出现
TOKEN_ENC_KEY = "account_token_enc"

DEFAULTS = {
    "account_token": "",
    "games": [],
    "interval": 5,  # 进程轮询间隔（秒）
    "grace_seconds": 120,  # 游戏退出后的宽限时间（秒）
    "auto_recover": True,  # 游戏启动时若已暂停则自动恢复
    "auto_refresh_client": True,  # 暂停后自动让雷神客户端界面显示「已暂停」
    "pause_via_client": True,  # 优先点客户端界面上的「停止加速」，不行才调接口
    # 看门狗开关必须在这里登记：_load() 只认 DEFAULTS 里存在的 key，
    # 漏了会导致开关状态每次重启都丢失（界面显示关闭，但计划任务还在）。
    "watch_leigod": False,  # 雷神一启动就自动运行本工具
    # 令牌续期：account_token 约 7 天过期，到期前自动尝试续一次。
    # 时间戳一律用毫秒，0 表示「还没记录」，首次运行会以当前时间补齐。
    "token_renew_enabled": True,  # 到期前自动续期
    "token_issued_at": 0,  # 当前令牌的签发时间
    "token_cycle_started_at": 0,  # 本轮自动续期的起点（首次人工登录时间）
    # 雷神只报了「在加速谁」、没给进程名时，最多还能「当成在玩」多久（分钟）。
    # 超过这个时长仍拿不到任何进程线索，就按「游戏已退出」处理，走宽限期暂停——
    # 否则遇到客户端不给进程名的游戏，游戏退了时长也会一直烧下去。
    "blind_keep_minutes": 30,
    # 免时长加速名单：雷神有一批「不消耗时长也能一直加速」的项目，客户端日志里
    # 会带 isFreeTime=true。加速这些内容时本程序不该当成「在玩游戏」——
    # 否则会自动恢复时长，反而把时长跑起来。
    # 实测只有「Steam商店|社区」属于官方免费加速项（不含游戏加速）；EPIC 平台、
    # Epic 游戏商城、Steam 远程同乐等仍会消耗时长，不能放进默认名单。
    # 默认开启；列表里的名称按「包含 / 被包含」宽松匹配，忽略大小写与分隔符。
    "free_blacklist_enabled": True,
    "free_blacklist_ver": 2,  # 默认名单版本：<2 时自动摘掉旧版多加的条目
    "free_blacklist": [
        "Steam商店|社区",
    ],
}

# 1.0.2 首次内置的默认名单里多加了这些项，实测它们仍会消耗时长。
# 升级时从已有配置里摘掉（用户自己额外添加的其它条目保留）。
_LEGACY_FREE_DEFAULTS = (
    "Steam社区",
    "Steam商店",
    "Steam平台",
    "Steam官网",
    "Steam(免费加速)",
    "Steam跨区入库",
    "Steam远程同乐",
    "EPIC平台",
    "Epic游戏商城",
    "Epic Games",
)
_FREE_STRIP = re.compile(r"[\s|｜/\\·・\-—_,，、()（）\[\]【】]+")


def _norm_free(name: str) -> str:
    return _FREE_STRIP.sub("", str(name or "").strip().lower())


_LEGACY_FREE_KEYS = {_norm_free(x) for x in _LEGACY_FREE_DEFAULTS}


class Config:
    def __init__(self):
        os.makedirs(DATA_DIR, exist_ok=True)
        self._lock = threading.RLock()
        self.data = json.loads(json.dumps(DEFAULTS))  # deep copy
        self._legacy_plain = False
        self._unreadable_token = False
        self._load()

    # ---- 基础 ----
    def _load(self):
        if not os.path.exists(CONFIG_PATH):
            return
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return

        for key in DEFAULTS:
            if key in raw and key != "account_token":
                self.data[key] = raw[key]
        if not isinstance(self.data.get("games"), list):
            self.data["games"] = []

        plain = raw.get("account_token")
        encrypted = raw.get(TOKEN_ENC_KEY)
        if isinstance(plain, str) and plain.strip():
            # 旧版本留下的明文令牌：先接着用，随即在 save() 里加密重写
            self.data["account_token"] = plain.strip()
            self._legacy_plain = True
        elif isinstance(encrypted, str) and encrypted:
            token = secure_store.unprotect(encrypted)
            if token:
                self.data["account_token"] = token
            else:
                # 换了 Windows 账户/机器，密文解不开：清掉，让用户重新登录
                self.data["account_token"] = ""
                self._unreadable_token = True
                self.save()
                return
            self._legacy_plain = False

        # 旧版默认名单迁移：摘掉 1.0.2 多加的 Steam社区 / EPIC平台 等条目。
        # 必须放在令牌解密之后再做 save，否则会把已保存的令牌密文抹掉。
        migrated = False
        if raw.get("free_blacklist_ver", 1) < DEFAULTS["free_blacklist_ver"]:
            items = self.data.get("free_blacklist")
            if isinstance(items, list):
                self.data["free_blacklist"] = [x for x in items if _norm_free(x) not in _LEGACY_FREE_KEYS]
            self.data["free_blacklist_ver"] = DEFAULTS["free_blacklist_ver"]
            migrated = True

        if getattr(self, "_legacy_plain", False) or migrated:
            self.save()  # 迁移成密文 / 写回清理后的黑名单，同时删除明文

    def save(self):
        """写盘：令牌一律以 DPAPI 密文形式保存，绝不明文落盘。"""
        with self._lock:
            payload = {k: v for k, v in self.data.items() if k != "account_token"}
            payload.pop(TOKEN_ENC_KEY, None)
            token = self.data.get("account_token") or ""
            if token:
                sealed = secure_store.protect(token)
                if sealed:
                    payload[TOKEN_ENC_KEY] = sealed
                else:
                    # DPAPI 不可用（极少见）：退回明文，保证功能可用
                    payload["account_token"] = token
            try:
                os.makedirs(DATA_DIR, exist_ok=True)
                with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                    json.dump(payload, f, ensure_ascii=False, indent=2)
            except OSError:
                pass

    def get(self, key: str, default=None):
        with self._lock:
            value = self.data.get(key, DEFAULTS.get(key, default))
            return value

    def set(self, key: str, value):
        with self._lock:
            self.data[key] = value
            self.save()

    # ---- 关机保护用的临时标记 ----
    def mark_pending_pause(self, reason: str):
        """关机前落一个「待补暂停」标记。

        真正的暂停请求能不能在关机那几秒里发出去是不确定的（断网、DNS 慢、
        进程被强杀），所以先记一笔；下次启动看到它且雷神还在加速就立刻补。
        """
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            with open(PENDING_PAUSE_PATH, "w", encoding="utf-8") as f:
                json.dump({"time": int(time.time() * 1000), "reason": reason}, f, ensure_ascii=False)
        except OSError:
            pass

    def read_pending_pause(self) -> dict | None:
        try:
            with open(PENDING_PAUSE_PATH, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def clear_pending_pause(self):
        try:
            os.remove(PENDING_PAUSE_PATH)
        except OSError:
            pass

    def begin_session(self):
        """进程启动时落标记，正常退出时删掉。"""
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            with open(SESSION_PATH, "w", encoding="utf-8") as f:
                json.dump({"pid": os.getpid(), "started_at": int(time.time())}, f)
        except OSError:
            pass

    def end_session(self):
        try:
            os.remove(SESSION_PATH)
        except OSError:
            pass

    def take_dirty_exit(self) -> bool:
        """上次是否「没走正常退出」（关机被带走 / 断电 / 任务管理器强杀）。

        返回 True 并清掉标记：本次启动要补一次暂停判定。
        """
        if not os.path.exists(SESSION_PATH):
            return False
        try:
            os.remove(SESSION_PATH)
        except OSError:
            pass
        return True

    # ---- 游戏管理 ----
    def add_game(self, game: dict) -> dict | None:
        """添加游戏；若 install_dir 已存在则合并 exe 列表。返回游戏条目。"""
        install_dir = os.path.normpath(game.get("install_dir") or "") if game.get("install_dir") else ""
        exes = sorted({(e or "").strip().lower() for e in (game.get("exes") or []) if (e or "").strip()})
        name = (game.get("name") or "").strip() or (exes[0] if exes else "未命名游戏")
        if not exes and not install_dir:
            return None
        with self._lock:
            if install_dir:
                for existing in self.data["games"]:
                    if os.path.normpath(existing.get("install_dir") or "") == install_dir:
                        existing["exes"] = sorted(
                            set(existing.get("exes") or []) | set(exes)
                        )
                        self.save()
                        return existing
            entry = {
                "id": uuid.uuid4().hex[:12],
                "name": name,
                "source": game.get("source") or "手动添加",
                "install_dir": install_dir,
                "exes": exes,
                "enabled": True,
            }
            self.data["games"].append(entry)
            self.save()
            return entry

    def remove_game(self, game_id: str) -> bool:
        with self._lock:
            before = len(self.data["games"])
            self.data["games"] = [g for g in self.data["games"] if g.get("id") != game_id]
            changed = len(self.data["games"]) != before
            if changed:
                self.save()
            return changed

    def set_game_enabled(self, game_id: str, enabled: bool) -> bool:
        with self._lock:
            for game in self.data["games"]:
                if game.get("id") == game_id:
                    game["enabled"] = bool(enabled)
                    self.save()
                    return True
            return False

    def set_game_free_accel(self, game_id: str, enabled: bool) -> dict | None:
        """把某个监控游戏标成「免费加速」（不消耗时长），按游戏选择而不是按名字匹配。"""
        with self._lock:
            for game in self.data["games"]:
                if game.get("id") == game_id:
                    game["free_accel"] = bool(enabled)
                    self.save()
                    return game
            return None

    # ---- 雷神侧「加速目标」与监控游戏的对应关系 ----
    # 雷神客户端有时只写 start-acc（游戏名 + game_id），不写进程名；同一个游戏在两边
    # 名字还常常不一样（雷神叫「绝地求生」，Steam 里叫「PUBG: BATTLEGROUNDS」）。
    # 记住这层对应关系后，下次它又不给进程名时，也能拿列表里那个游戏的 exe 去验证
    # 「游戏还在不在跑」——不然永远停在「在玩」，游戏退了也不会暂停。
    def find_by_accel(self, accel_name: str = "", accel_id: str = "") -> dict | None:
        name = (accel_name or "").strip().lower()
        aid = str(accel_id or "").strip()
        with self._lock:
            if aid:
                for game in self.data["games"]:
                    if aid in {str(x) for x in (game.get("accel_ids") or [])}:
                        return game
            if name:
                for game in self.data["games"]:
                    names = {str(x).strip().lower() for x in (game.get("accel_names") or [])}
                    if name in names:
                        return game
        return None

    def link_accel(self, game_id: str, accel_id: str = "", accel_name: str = "") -> dict | None:
        """把雷神里的加速目标记到某个监控游戏名下（幂等）。"""
        aid = str(accel_id or "").strip()
        name = (accel_name or "").strip()
        if not aid and not name:
            return None
        with self._lock:
            for game in self.data["games"]:
                if game.get("id") != game_id:
                    continue
                ids = [str(x) for x in (game.get("accel_ids") or [])]
                names = [str(x) for x in (game.get("accel_names") or [])]
                changed = False
                if aid and aid not in ids:
                    ids.append(aid)
                    changed = True
                if name and name.lower() not in {n.lower() for n in names}:
                    names.append(name)
                    changed = True
                if changed:
                    game["accel_ids"] = ids
                    game["accel_names"] = names
                    self.save()
                return game
        return None

    # ---- 重置 ----
    # 三个层级：settings=只把参数恢复默认；games=再清空游戏；all=连账号与记录一起清掉
    RESET_SCOPES = ("settings", "games", "all")

    def reset(self, scope: str = "settings") -> dict:
        """按层级重置配置。返回受影响的数量，供前端提示文案使用。"""
        scope = scope if scope in self.RESET_SCOPES else "settings"
        removed = 0
        with self._lock:
            if scope in ("settings", "all"):
                for key in ("interval", "grace_seconds", "auto_recover"):
                    self.data[key] = DEFAULTS[key]
                # 黑名单也属于参数：恢复默认时回到内置列表并重新启用
                self.data["free_blacklist_enabled"] = DEFAULTS["free_blacklist_enabled"]
                self.data["free_blacklist"] = list(DEFAULTS["free_blacklist"])
            if scope in ("games", "all"):
                removed = len(self.data.get("games") or [])
                self.data["games"] = []
            if scope == "all":
                self.data["account_token"] = ""
                # 看门狗开关也要回到默认：main 里已经把计划任务删掉了，
                # 配置若还留着 True，monitor 的互保逻辑会马上把看门狗补回来。
                self.data["watch_leigod"] = False
                # 令牌续期的时间基准一起清掉，下次登录重新起算 90 天
                self.data["token_issued_at"] = 0
                self.data["token_cycle_started_at"] = 0
                # 上次选过的目录、磁盘游戏缓存之类也一并清掉，回到首次运行的样子
                self.data.pop("last_exe_dir", None)
            self.save()
        if scope == "all":
            self.clear_pending_pause()
            self.clear_events()
        return {"scope": scope, "games_removed": removed}

    # ---- 事件日志 ----
    def clear_events(self):
        try:
            with open(EVENTS_PATH, "w", encoding="utf-8"):
                pass
        except OSError:
            pass

    def add_event(self, etype: str, message: str):
        event = {"time": int(time.time() * 1000), "type": etype, "message": message}
        try:
            with open(EVENTS_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(event, ensure_ascii=False) + "\n")
            self._trim_events_if_large()
        except OSError:
            pass

    def _trim_events_if_large(self):
        try:
            if not os.path.exists(EVENTS_PATH) or os.path.getsize(EVENTS_PATH) < 256 * 1024:
                return
            with open(EVENTS_PATH, encoding="utf-8") as f:
                lines = f.readlines()
            with open(EVENTS_PATH, "w", encoding="utf-8") as f:
                f.writelines(lines[-300:])
        except OSError:
            pass

    def recent_events(self, limit: int = 40) -> list[dict]:
        try:
            with open(EVENTS_PATH, encoding="utf-8") as f:
                lines = f.readlines()
        except OSError:
            return []
        events = []
        for line in lines[-limit:]:
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
        events.reverse()  # 最新在前
        return events
