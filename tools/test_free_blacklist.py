"""免费加速黑名单测试：加速「Steam商店|社区」这类不消耗时长的项目时，
不能当成在玩游戏（否则会自动恢复时长），也不能自动收录进游戏列表。"""

import sys
import threading
import time

sys.path.insert(0, "app")

import leigod_local
from config import DEFAULTS
from monitor import Monitor, _match_free_name

OK = 0
FAIL = 0


def check(name, cond, extra=""):
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  OK   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {extra}")


class FakeCfg:
    def __init__(self, games=None, enabled=True, blacklist=None):
        self.games = games or []
        self.enabled = enabled
        self.blacklist = list(DEFAULTS["free_blacklist"]) if blacklist is None else blacklist
        self.events = []
        self.added = []

    def get(self, key, default=None):
        if key == "grace_seconds":
            return 5
        if key == "blind_keep_minutes":
            return 30
        if key == "auto_recover":
            return False
        if key == "watch_leigod":
            return False
        if key == "games":
            return self.games
        if key == "free_blacklist_enabled":
            return self.enabled
        if key == "free_blacklist":
            return self.blacklist
        return default

    def add_event(self, kind, msg=""):
        self.events.append((kind, msg))

    def kinds(self):
        return [k for k, _ in self.events]

    def find_by_accel(self, accel_name="", accel_id=""):
        return None

    def link_accel(self, game_id, accel_id="", accel_name=""):
        return None

    def add_game(self, game):
        self.added.append(game)
        entry = {
            "id": f"g{len(self.games) + 1}",
            "name": game.get("name"),
            "install_dir": game.get("install_dir") or "",
            "exes": list(game.get("exes") or []),
            "enabled": True,
        }
        self.games.append(entry)
        return entry


def accel(name, exes=None, game_id="109", free_time=False):
    return {
        "accelerating": True,
        "game_name": name,
        "game_processes": exes or [],
        "game_id": game_id,
        "free_time": free_time,
    }


def not_accel():
    return {"accelerating": False, "game_name": "", "game_processes": [], "game_id": "", "free_time": False}


def make(state="idle", paused=True, procs=None, local=None, games=None, enabled=True, blacklist=None):
    m = Monitor.__new__(Monitor)
    m._lock = threading.RLock()
    m.cfg = FakeCfg(games if games is not None else [], enabled=enabled, blacklist=blacklist)
    m.state = state
    m.grace_deadline = None
    m.running_games = []
    m._grace_ignored = []
    m._paused_accel_game = ""
    m._catchup_pending = False
    m._catchup_reason = ""
    m._last_auto_try = time.time()
    m.leigod_status = {"paused": paused, "last_error": ""}
    m.accel_status = {}
    m._blind_reported = ""
    m._blind_key = ""
    m._blind_since = 0.0
    m._blind_timed_out = False
    m._free_key = ""
    m._auto_handled = set()
    m._auto_misses = {}
    m.calls = {"pause": 0, "recover": 0}

    m._ensure_watcher = lambda: None
    m._refresh_info_if_due = lambda: None
    m._maybe_sync_ui = lambda: None
    m._poll_local = lambda: local if local is not None else not_accel()
    m._snapshot_processes = lambda: procs or {}
    m._ensure_accelerated_game = lambda *a, **k: None
    m._try_pause = lambda force=False: m.calls.__setitem__("pause", m.calls["pause"] + 1)
    m._maybe_recover = lambda: m.calls.__setitem__("recover", m.calls["recover"] + 1)

    def match_games(snapshot):
        running = []
        for game in m.cfg.games:
            if not game.get("enabled", True):
                continue
            if any(str(e).lower() in snapshot for e in (game.get("exes") or [])):
                running.append(game)
        return running

    m._match_games = match_games
    return m


def t1_steam_community_ignored():
    print("[1] 加速 Steam商店|社区（已暂停）-> 不恢复、不暂停、不当作在玩")
    m = make(state="idle", paused=True, procs={}, local=accel("Steam商店|社区", game_id="109"))
    m.tick()
    check("状态仍是 idle", m.state == "idle", m.state)
    check("没有自动恢复时长", m.calls["recover"] == 0, m.calls)
    check("没有调暂停", m.calls["pause"] == 0, m.calls)
    check("running_games 为空", m.running_games == [], m.running_games)
    check("标记为黑名单命中", m.accel_status.get("free_blacklisted") is True, m.accel_status)
    check("记了 free_ignored", "free_ignored" in m.cfg.kinds(), m.cfg.kinds())
    # 连续两轮不重复记事件
    m.tick()
    check("事件只记一次", m.cfg.kinds().count("free_ignored") == 1, m.cfg.kinds())


def t2_is_free_time_flag():
    print("[2] 客户端标了 isFreeTime（不在黑名单里的新免费项）-> 同样忽略")
    m = make(state="idle", paused=True, procs={}, local=accel("某新免费平台", game_id="999", free_time=True))
    m.tick()
    check("状态仍是 idle", m.state == "idle", m.state)
    check("没有自动恢复", m.calls["recover"] == 0, m.calls)
    check("标记 free_time", m.accel_status.get("free_time") is True, m.accel_status)
    check("记了 free_ignored", "free_ignored" in m.cfg.kinds(), m.cfg.kinds())


def t3_blacklist_disabled_falls_back():
    print("[3] 关闭黑名单后 -> 恢复旧行为（当成在玩）")
    m = make(state="idle", paused=False, procs={}, local=accel("Steam商店|社区"), enabled=False)
    m.tick()
    check("回到 playing", m.state == "playing", m.state)
    check("没有 free_ignored", "free_ignored" not in m.cfg.kinds(), m.cfg.kinds())


def t4_real_game_not_blocked():
    print("[4] 正常游戏（绝地求生）不受黑名单影响")
    m = make(state="idle", paused=False, procs={}, local=accel("绝地求生", game_id="106"))
    m.tick()
    check("仍是 playing", m.state == "playing", m.state)
    check("没有 free_ignored", "free_ignored" not in m.cfg.kinds(), m.cfg.kinds())


def t5_name_matching():
    print("[5] 黑名单名称匹配：忽略大小写、空格与分隔符")
    entries = DEFAULTS["free_blacklist"]
    check("默认名单只有 Steam商店|社区", entries == ["Steam商店|社区"], entries)
    check("Steam商店|社区 命中", _match_free_name("Steam商店|社区", entries))
    check("steam 商店 / 社区 命中", _match_free_name("steam 商店 / 社区", entries))
    check("Steam社区 不命中", not _match_free_name("Steam社区", entries))
    check("Steam远程同乐 不命中", not _match_free_name("Steam远程同乐", entries))
    check("EPIC平台 不命中", not _match_free_name("EPIC平台", entries))
    check("Epic游戏商城 不命中", not _match_free_name("Epic游戏商城", entries))
    check("Epic Games 不命中", not _match_free_name("Epic Games", entries))
    check("绝地求生 不命中", not _match_free_name("绝地求生", entries))
    check("CS2 不命中", not _match_free_name("CS2", entries))
    check("空名不命中", not _match_free_name("", entries))


def t6_no_auto_add_for_blacklisted():
    print("[6] 免费加速项不自动收录进游戏列表")
    m = make(state="idle", paused=True, procs={}, local=accel("Steam商店|社区"))
    m._ensure_accelerated_game = Monitor._ensure_accelerated_game.__get__(m, Monitor)
    local = accel("Steam商店|社区")
    local["game_processes"] = ["steam.exe"]
    local["launch_path"] = "C:\\Program Files (x86)\\Steam\\steam.exe"
    m._ensure_accelerated_game(local, "Steam商店|社区")
    check("没有新增游戏", len(m.cfg.games) == 0, m.cfg.games)
    check("没有调用 add_game", not m.cfg.added, m.cfg.added)


def t7_match_games_skips_blacklisted_entry():
    print("[7] 列表里误收录的黑名单条目不算在玩")
    games = [
        {"id": "g-steam", "name": "Steam商店|社区", "exes": ["steam.exe"], "enabled": True},
        {"id": "g-pubg", "name": "PUBG: BATTLEGROUNDS", "exes": ["tslgame.exe"], "enabled": True},
    ]
    m = make(games=games)
    m._match_games = Monitor._match_games.__get__(m, Monitor)
    running = m._match_games({"steam.exe": "c:\\steam\\steam.exe", "tslgame.exe": "c:\\pubg\\tslgame.exe"})
    names = [g["name"] for g in running]
    check("Steam社区被跳过", "Steam商店|社区" not in names, names)
    check("PUBG 仍被识别", "PUBG: BATTLEGROUNDS" in names, names)


def t8_local_log_free_time_parsed():
    print("[8] 客户端日志 isFreeTime 解析")
    w = leigod_local.LeigodLocalWatcher()
    w._parse_line(
        '[26096][2026-12-25 11:24:38.004] [info]  ipc handle start-acc with '
        '[{"game_id":109,"game_name":"Steam商店|社区","show_name":"华南-全球-3065 (专线)",'
        '"isFreeTime":true}]'
    )
    snap = w.snapshot()
    check("解析出 free_time=True", snap.get("free_time") is True, snap)
    check("解析出游戏名", snap.get("game_name") == "Steam商店|社区", snap.get("game_name"))
    w._parse_line(
        '[26096][2026-12-25 11:24:40.189] [debug] notify [accelerating-status-change] '
        '{"id":"109","status":"running","option":{"game_id":109,"game_name":"Steam商店|社区",'
        '"isFreeTime":true}}'
    )
    check("running 状态仍为 free_time", w.snapshot().get("free_time") is True)
    w._parse_line("[26096][2026-12-25 11:25:35.836] [info]  ipc handle stop-acc")
    check("停止加速后 free_time 复位", w.snapshot().get("free_time") is False)
    w._parse_line(
        '[26096][2026-12-25 11:26:42.045] [info]  ipc handle start-acc with '
        '[{"game_id":437,"game_name":"EPIC平台","isFreeTime":false}]'
    )
    check("isFreeTime=false 不置位", w.snapshot().get("free_time") is False)


def t9_legacy_default_migrated():
    print("[9] 旧版默认名单自动清理（保留用户自定义项）")
    import config as cfgmod
    import json
    import os
    import tempfile
    tmp = tempfile.mkdtemp()
    old_dir, old_path = cfgmod.DATA_DIR, cfgmod.CONFIG_PATH
    cfgmod.DATA_DIR = tmp
    cfgmod.CONFIG_PATH = os.path.join(tmp, "config.json")
    try:
        raw = {
            "free_blacklist_enabled": True,
            "free_blacklist": [
                "Steam商店|社区", "Steam社区", "Steam平台", "Steam远程同乐",
                "EPIC平台", "Epic游戏商城", "Epic Games", "我的自定义项",
            ],
        }
        with open(cfgmod.CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(raw, f, ensure_ascii=False)
        c = cfgmod.Config()
        bl = c.get("free_blacklist")
        check("只保留 Steam商店|社区 与自定义项", bl == ["Steam商店|社区", "我的自定义项"], bl)
        with open(cfgmod.CONFIG_PATH, encoding="utf-8") as f:
            saved = json.load(f)
        check("名单版本写入配置", saved.get("free_blacklist_ver") == 2, saved.get("free_blacklist_ver"))
    finally:
        cfgmod.DATA_DIR, cfgmod.CONFIG_PATH = old_dir, old_path


def t10_game_free_accel_flag():
    print("[10] 按游戏选择免费加速（free_accel）")
    games = [
        {"id": "g1", "name": "PUBG: BATTLEGROUNDS", "exes": ["tslgame.exe"], "enabled": True, "free_accel": True},
        {"id": "g2", "name": "CS2", "exes": ["cs2.exe"], "enabled": True},
    ]
    m = make(state="idle", paused=True, procs={}, local=accel("雷神叫法", exes=["TslGame.exe"], game_id="106"), games=games)
    check("进程名命中免费游戏", m._is_free_accel(m._poll_local(), "雷神叫法"))
    m2 = make(state="idle", paused=True, procs={}, local=accel("PUBG: BATTLEGROUNDS", game_id="106"), games=games)
    check("游戏名命中免费游戏", m2._is_free_accel(m2._poll_local(), "PUBG: BATTLEGROUNDS"))
    m3 = make(state="idle", paused=True, procs={}, local=accel("CS2", exes=["cs2.exe"], game_id="730"), games=games)
    check("未标记游戏不命中", not m3._is_free_accel(m3._poll_local(), "CS2"))
    m4 = make(state="idle", paused=True, procs={}, local=accel("PUBG: BATTLEGROUNDS", game_id="106"), games=games, enabled=False)
    check("关闭总开关后不命中", not m4._is_free_accel(m4._poll_local(), "PUBG: BATTLEGROUNDS"))

    m5 = make(games=games)
    m5._match_games = Monitor._match_games.__get__(m5, Monitor)
    running = m5._match_games({"tslgame.exe": "c:////pubg////tslgame.exe", "cs2.exe": "c:////cs2////cs2.exe"})
    names = [g["name"] for g in running]
    check("free_accel 游戏不算在玩", "PUBG: BATTLEGROUNDS" not in names, names)
    check("CS2 仍被识别", "CS2" in names, names)

    import config as cfgmod
    import json
    import os
    import tempfile
    tmp = tempfile.mkdtemp()
    old_dir, old_path = cfgmod.DATA_DIR, cfgmod.CONFIG_PATH
    cfgmod.DATA_DIR = tmp
    cfgmod.CONFIG_PATH = os.path.join(tmp, "config.json")
    try:
        c = cfgmod.Config()
        entry = c.add_game({"name": "PUBG: BATTLEGROUNDS", "install_dir": "C:////PUBG", "exes": ["tslgame.exe"]})
        check("新游戏默认不免费", not entry.get("free_accel"))
        c.set_game_free_accel(entry["id"], True)
        with open(cfgmod.CONFIG_PATH, encoding="utf-8") as f:
            saved = json.load(f)
        check("free_accel 已落盘", saved["games"][0].get("free_accel") is True, saved["games"])
        c.set_game_free_accel(entry["id"], False)
        check("可取消免费标记", c.data["games"][0].get("free_accel") is False)
    finally:
        cfgmod.DATA_DIR, cfgmod.CONFIG_PATH = old_dir, old_path


def main():
    for fn in (t1_steam_community_ignored, t2_is_free_time_flag, t3_blacklist_disabled_falls_back,
               t4_real_game_not_blocked, t5_name_matching, t6_no_auto_add_for_blacklisted,
               t7_match_games_skips_blacklisted_entry, t8_local_log_free_time_parsed,
               t9_legacy_default_migrated, t10_game_free_accel_flag):
        fn()
    print()
    print(f"{'ALL PASS' if FAIL == 0 else f'{FAIL} FAILED'}  ({OK} ok / {FAIL} fail)")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
