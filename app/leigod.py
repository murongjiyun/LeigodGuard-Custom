"""雷神加速器双通道 API 客户端：
1. 优先通道（免密自动续期）：从雷神客户端本地 http-*.log 提取 account_token + hardware_id，
   使用 RC4 + raw deflate/zlib 协议直连 api1.leigod.com/client/pause/*；
2. 兜底通道（传统网页接口）：webapi.leigod.com/api/user/*。
"""

from __future__ import annotations

import base64
import json
import os
import re
import threading
import time
import zlib
from pathlib import Path
from urllib.parse import parse_qsl, urlparse

import psutil
import requests

BASE_URL = "https://webapi.leigod.com"
CLIENT_API_HOST = "https://api1.leigod.com"
CLIENT_STATUS_PATH = "/client/pause/status"
CLIENT_PAUSE_PATH = "/client/pause"
CLIENT_RECOVER_PATH = "/client/recover"
_RC4_KEY = b"abc"
_HTTP_LOG_QUERY_RE = re.compile(r'"(https://api1\.leigod\.com/client/pause/status\?[^"]+)"')

_HEADERS = {
    "accept": "application/json, text/plain, */*",
    "accept-language": "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7",
    "cache-control": "no-cache",
    "content-type": "application/json",
    "pragma": "no-cache",
    "origin": "https://www.leigod.com",
    "referer": "https://www.leigod.com/",
    "referrer-policy": "strict-origin-when-cross-origin",
    "user-agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
}


def _rc4(data: bytes, key: bytes = _RC4_KEY) -> bytes:
    s = list(range(256))
    j = 0
    for i in range(256):
        j = (j + s[i] + key[i % len(key)]) % 256
        s[i], s[j] = s[j], s[i]
    i = j = 0
    out = bytearray()
    for ch in data:
        i = (i + 1) % 256
        j = (j + s[i]) % 256
        s[i], s[j] = s[j], s[i]
        out.append(ch ^ s[(s[i] + s[j]) % 256])
    return bytes(out)


def _client_encrypt(obj: dict) -> str:
    compressor = zlib.compressobj(9, zlib.DEFLATED, -15)
    raw = compressor.compress(json.dumps(obj, separators=(",", ":")).encode("utf-8")) + compressor.flush()
    return base64.b64encode(_rc4(raw)).decode("ascii")


def _client_decrypt(text: str) -> dict:
    text = (text or "").strip()
    if not text:
        return {}
    if text.startswith("{"):
        return json.loads(text)
    raw = _rc4(base64.b64decode(text))
    data = b""
    for wbits in (15, -15):
        try:
            data = zlib.decompressobj(wbits).decompress(raw)
            if data:
                break
        except zlib.error:
            continue
    if not data:
        raise ValueError("客户端接口响应解密失败")
    return json.loads(data.decode("utf-8", "replace"))


def _find_leigod_log_dir() -> Path | None:
    """定位雷神客户端 resources/llogs 目录（进程反查优先，常见目录兜底）。"""
    candidates: list[str] = []
    try:
        for proc in psutil.process_iter(["name", "exe"]):
            name = (proc.info.get("name") or "").lower()
            exe = proc.info.get("exe") or ""
            if name == "leigod.exe" and exe:
                candidates.append(os.path.dirname(exe))
                break
    except Exception:  # noqa: BLE001
        pass
    candidates.extend([
        r"C:\Program Files (x86)\LeiGod_Acc",
        r"C:\Program Files\LeiGod_Acc",
        r"C:\Program Files (x86)\LeiGod_Acc\LeiGod_Acc",
        r"C:\Program Files\LeiGod_Acc\LeiGod_Acc",
    ])
    for base in candidates:
        for rel in (("resources", "llogs"), ("llogs",)):
            p = Path(base).joinpath(*rel)
            if p.is_dir():
                return p
    return None


class LeigodError(Exception):
    def __init__(self, code, msg):
        super().__init__(msg or f"雷神接口错误(code={code})")
        self.code = code
        self.msg = msg or f"雷神接口错误(code={code})"


def looks_auth_error(msg: str) -> bool:
    """粗略判断错误信息是否为令牌/登录失效类。"""
    if not msg:
        return False
    low = msg.lower()
    return any(k in low for k in ("token", "auth", "login", "登录", "令牌", "账号", "失效", "过期"))


class LeigodClient:
    def __init__(self, token: str = ""):
        self._token = token or ""
        self._lock = threading.Lock()
        self.session = requests.Session()
        self.session.headers.update(_HEADERS)
        self._client_session = requests.Session()
        self._client_params: dict[str, str] | None = None
        self._client_params_ts = 0.0
        self._cached_username = ""

    def set_token(self, token: str):
        with self._lock:
            self._token = token or ""

    @property
    def token(self) -> str:
        with self._lock:
            return self._token

    def _load_client_params(self, force: bool = False) -> dict[str, str] | None:
        """从雷神客户端 http-*.log 提取最新 account_token + hardware_id。"""
        now = time.time()
        with self._lock:
            if not force and self._client_params and now - self._client_params_ts < 120:
                return dict(self._client_params)
        log_dir = _find_leigod_log_dir()
        if not log_dir:
            return None
        try:
            newest = sorted(log_dir.glob("http-*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            return None
        for path in newest[:2]:
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            matches = _HTTP_LOG_QUERY_RE.findall(text)
            if not matches:
                continue
            query = urlparse(matches[-1]).query
            params = dict(parse_qsl(query, keep_blank_values=True))
            if params.get("account_token") and params.get("hardware_id"):
                with self._lock:
                    self._client_params = params
                    self._client_params_ts = now
                return dict(params)
        return None

    def has_credentials(self) -> bool:
        """只要本地客户端日志有凭证或已配置网页令牌，即可工作。"""
        with self._lock:
            has_web = bool(self._token)
        if has_web:
            return True
        return self._load_client_params() is not None

    def _post_client(self, path: str, body: dict | None = None, timeout: float = 8.0) -> dict:
        """调用 api1.leigod.com 客户端加密接口；若 token 失效则强制刷新日志重试一次。"""
        last_exc: Exception | None = None
        for attempt in range(2):
            params = self._load_client_params(force=(attempt > 0))
            if not params:
                raise LeigodError(-2, "未在雷神日志中找到客户端令牌")
            try:
                resp = self._client_session.post(
                    CLIENT_API_HOST + path,
                    params=params,
                    data=_client_encrypt(body or {}),
                    headers={"Content-Type": "text/plain", "User-Agent": "leigod/11.3.3.2"},
                    timeout=timeout,
                )
                payload = _client_decrypt(resp.text)
            except Exception as exc:  # noqa: BLE001
                last_exc = LeigodError(-1, f"客户端接口调用失败：{exc}")
                continue
            code = payload.get("code")
            msg = str(payload.get("msg") or "")
            if code in (0, 200) or (attempt == 1) or not looks_auth_error(msg):
                return payload
            last_exc = LeigodError(code, msg)
        raise last_exc or LeigodError(-1, "客户端接口调用失败")

    def _post(self, path: str, payload: dict | None = None, timeout: float = 10.0) -> dict:
        body = dict(payload or {})
        with self._lock:
            body.setdefault("account_token", self._token)
        body.setdefault("lang", "zh_CN")
        try:
            resp = self.session.post(BASE_URL + path, json=body, timeout=timeout)
        except requests.RequestException as exc:
            raise LeigodError(-1, f"网络请求失败：{exc}") from exc
        if resp.status_code == 403:
            raise LeigodError(403, "雷神服务器拒绝访问(403)")
        try:
            data = resp.json()
        except ValueError as exc:
            raise LeigodError(resp.status_code, f"响应解析失败(HTTP {resp.status_code})") from exc
        return data

    # ---- 接口 ----
    def user_info(self, timeout: float = 10.0) -> dict:
        # 1. 优先走客户端日志 RC4 通道（免密、永不过期、直接读服务端 pause_status）
        client_err: Exception | None = None
        try:
            payload = self._post_client(CLIENT_STATUS_PATH, timeout=timeout)
            if payload.get("code") in (0, 200):
                data = payload.get("data") or {}
                pause_status = int(data.get("pause_status") or 0)
                remain_sec = int(data.get("expired_time_stamp") or 0)
                remain_text = str(data.get("expired_time") or "")
                return {
                    "username": self._cached_username or "雷神客户端(免密同步)",
                    "pause_status_id": 1 if pause_status == 1 else 0,
                    "expiry_time_samp": remain_sec,
                    "expiry_time": remain_text,
                    "billing_type": data.get("billing_type"),
                    "now_time": data.get("now_time"),
                    "_source": "client_log_rc4",
                }
            client_err = LeigodError(payload.get("code"), payload.get("msg"))
        except Exception as exc:  # noqa: BLE001
            client_err = exc

        # 2. 兜底走原 webapi 通道
        if self.token:
            data = self._post("/api/user/info", timeout=timeout)
            if data.get("code") != 0:
                raise LeigodError(data.get("code"), data.get("msg"))
            info = data.get("data") or {}
            for k in ("username", "nickname", "uname", "mobile", "phone"):
                if info.get(k):
                    self._cached_username = str(info[k])
                    break
            return info

        if isinstance(client_err, LeigodError):
            raise client_err
        raise LeigodError(-1, str(client_err) if client_err else "未配置令牌")

    def pause(self, timeout: float = 10.0) -> dict:
        """返回完整响应 {code, msg}，由调用方判定成功与否。"""
        try:
            payload = self._post_client(CLIENT_PAUSE_PATH, timeout=timeout)
            code = payload.get("code")
            msg = str(payload.get("msg") or "")
            if code in (0, 200, 400803, 400804, 400805):
                return {"code": 0, "msg": msg or "已暂停计时"}
            if not self.token:
                return {"code": code, "msg": msg}
        except Exception:  # noqa: BLE001
            if not self.token:
                raise
        return self._post("/api/user/pause", timeout=timeout)

    def recover(self, timeout: float = 10.0) -> dict:
        try:
            payload = self._post_client(CLIENT_RECOVER_PATH, timeout=timeout)
            code = payload.get("code")
            msg = str(payload.get("msg") or "")
            if code in (0, 200, 400804):
                return {"code": 0, "msg": msg or "已恢复计时"}
            if not self.token:
                return {"code": code, "msg": msg}
        except Exception:  # noqa: BLE001
            if not self.token:
                raise
        return self._post("/api/user/recover", timeout=timeout)


def call_pause(client: LeigodClient, timeout: float = 10.0) -> tuple[bool, str]:
    """执行暂停；若报“已暂停”之类错误则复核状态后视为成功。

    timeout 用于关机场景：系统只给几秒钟，宁可失败也不能拖住关机。
    """
    raw = client.pause(timeout=timeout)
    code, msg = raw.get("code"), raw.get("msg") or ""
    if code == 0:
        return True, msg
    try:
        info = client.user_info(timeout=timeout)
    except LeigodError:
        raise LeigodError(code, msg or "暂停失败")
    if info.get("pause_status_id") == 1:
        return True, msg or "当前已处于暂停状态"
    raise LeigodError(code, msg or "暂停失败")


def call_recover(client: LeigodClient) -> tuple[bool, str]:
    raw = client.recover()
    code, msg = raw.get("code"), raw.get("msg") or ""
    if code == 0:
        return True, msg
    try:
        info = client.user_info()
    except LeigodError:
        raise LeigodError(code, msg or "恢复失败")
    if info.get("pause_status_id") != 1:
        return True, msg or "当前未处于暂停状态"
    raise LeigodError(code, msg or "恢复失败")


def format_info(info: dict) -> dict:
    """从 user_info 提取展示字段（字段名不确定，做防御式提取）。"""
    info = info or {}
    username = ""
    for key in ("username", "nickname", "uname", "account", "mobile", "phone"):
        if info.get(key):
            username = str(info[key])
            break
    expire_text = ""
    for key in ("expire_time", "expire", "end_time", "surplus_time", "remain_time", "validity_time"):
        value = info.get(key)
        if value in (None, "", 0):
            continue
        try:
            num = float(value)
            if num > 1e12:
                num /= 1000.0
            if num > 1e9:
                expire_text = time.strftime("%Y-%m-%d %H:%M", time.localtime(num))
            else:
                expire_text = str(value)
        except (TypeError, ValueError):
            expire_text = str(value)
        break
    # 剩余可加速时长：优先 expiry_time_samp（秒），退回 user_pause_time（秒）
    remain_seconds = 0
    for key in ("expiry_time_samp", "user_pause_time", "pause_time"):
        value = info.get(key)
        try:
            num = int(float(value))
        except (TypeError, ValueError):
            continue
        if num > 0:
            remain_seconds = num
            break
    remain_text = ""
    text_value = info.get("expiry_time")
    if isinstance(text_value, str) and text_value.strip():
        remain_text = text_value.strip()
    elif remain_seconds:
        remain_text = format_duration(remain_seconds)

    raw = {
        k: v
        for k, v in list(info.items())[:30]
        if isinstance(v, (str, int, float, bool)) and k != "account_token"
    }
    return {
        "username": username,
        "expire_text": expire_text,
        "paused": info.get("pause_status_id") == 1,
        "remain_seconds": remain_seconds,
        "remain_text": remain_text,
        "raw": raw,
    }


def format_duration(seconds: int) -> str:
    """把秒数格式化成「9天20小时」「3小时56分」这类中文描述。"""
    seconds = max(0, int(seconds))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days}天{hours}小时" if hours else f"{days}天"
    if hours:
        return f"{hours}小时{minutes}分" if minutes else f"{hours}小时"
    return f"{minutes}分" if minutes else f"{seconds}秒"
