"""便携版 TTS 服务：标准库 HTTP 服务 + edge-tts（微软神经语音）。

对外接口保持与原网页 tts.js 兼容：
    POST /v1/audio/speech
    JSON: { input, voice, speed, style, pitch }
    返回: audio/mpeg
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import mimetypes
import os
import queue
import re
import socket
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import aiohttp
import edge_tts
from edge_tts.exceptions import (
    ConnectionClosedBeforeAudio,
    IncompleteAudio,
    NoAudioReceived,
    UnexpectedResponse,
    UnknownResponse,
    WebSocketError,
)

ROOT = Path(__file__).resolve().parent.parent
APP_DIR = ROOT / "app"
STATIC_DIR = APP_DIR / "static"
CONFIG_PATH = ROOT / "config.json"

DEFAULT_CONFIG = {
    "host": "127.0.0.1",
    "port": 8765,
    "proxy": "",
    "max_text_length": 3000,
    "open_browser": True,
    "cache_dir": "常用音频",
    "cache_max_chars": 100,
    "preload_ahead": 2,  # 播放时提前并行合成后面几段（0=关闭，建议 2~4，受 MAX_CONCURRENT_SYNTH=4 限制）
}
PORT_FILE = ROOT / "port.txt"
CACHE_MAX_CHARS = 100
# 启动时预热的常用短句（使用插件默认音色 SAY_VOICE、语速 1.0）
WARM_TEXTS = ["哼。", "笨蛋。", "铲屎官。", "喵。", "喵呜。", "才不是呢。", "知道了。", "好的。"]
MAX_BODY_BYTES = 1024 * 1024
MAX_CONCURRENT_SYNTH = 4
SYNTH_SEM = threading.BoundedSemaphore(MAX_CONCURRENT_SYNTH)
RETRYABLE = (
    aiohttp.ClientError,
    asyncio.TimeoutError,
    TimeoutError,
    OSError,
    ConnectionClosedBeforeAudio,
    IncompleteAudio,
    NoAudioReceived,
    UnexpectedResponse,
    UnknownResponse,
    WebSocketError,
)

# 与原网页 tts.js 相同的 23 个音色（id, 显示名）
VOICES = [
    ("zh-TW-HsiaoChenNeural", "曉臻（臺灣·女聲）"),
    ("zh-TW-YunJheNeural", "雲哲（臺灣·男聲）"),
    ("zh-CN-XiaoxiaoNeural", "曉曉（女聲·溫柔）"),
    ("zh-CN-YunxiNeural", "雲希（男聲·清朗）"),
    ("zh-CN-YunyangNeural", "雲揚（男聲·陽光）"),
    ("zh-CN-XiaoyiNeural", "曉伊（女聲·甜美）"),
    ("zh-CN-YunjianNeural", "雲健（男聲·穩重）"),
    ("zh-CN-XiaochenNeural", "曉辰（女聲·知性）"),
    ("zh-CN-XiaohanNeural", "曉涵（女聲·優雅）"),
    ("zh-CN-XiaomengNeural", "曉夢（女聲·夢幻）"),
    ("zh-CN-XiaomoNeural", "曉墨（女聲·文藝）"),
    ("zh-CN-XiaoqiuNeural", "曉秋（女聲·成熟）"),
    ("zh-CN-XiaoruiNeural", "曉睿（女聲·智慧）"),
    ("zh-CN-XiaoshuangNeural", "曉雙（女聲·活潑）"),
    ("zh-CN-XiaoxuanNeural", "曉萱（女聲·清新）"),
    ("zh-CN-XiaoyanNeural", "曉顏（女聲·柔美）"),
    ("zh-CN-XiaoyouNeural", "曉悠（女聲·悠揚）"),
    ("zh-CN-XiaozhenNeural", "曉甄（女聲·端莊）"),
    ("zh-CN-YunfengNeural", "雲楓（男聲·磁性）"),
    ("zh-CN-YunhaoNeural", "雲皓（男聲·豪邁）"),
    ("zh-CN-YunxiaNeural", "雲夏（男聲·熱情）"),
    ("zh-CN-YunyeNeural", "雲野（男聲·野性）"),
    ("zh-CN-YunzeNeural", "雲澤（男聲·深沉）"),
]
VOICE_IDS = {vid for vid, _ in VOICES}
DEFAULT_VOICE = "zh-CN-YunxiNeural"
SAY_VOICE = "zh-CN-XiaoyiNeural"
SAY_QUEUE_LIMIT = 8


class SayHub:
    """网页朗读投递通道：只转发文本，不保存任何音频，也不落盘。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subs: dict[int, queue.Queue] = {}
        self._next = 1

    def subscribe(self) -> tuple[int, queue.Queue]:
        q: queue.Queue = queue.Queue(maxsize=SAY_QUEUE_LIMIT)
        with self._lock:
            sid = self._next
            self._next += 1
            self._subs[sid] = q
        return sid, q

    def unsubscribe(self, sid: int) -> None:
        with self._lock:
            self._subs.pop(sid, None)

    def publish(self, item: dict) -> int:
        with self._lock:
            queues = list(self._subs.values())
        delivered = 0
        for q in queues:
            try:
                q.put_nowait(item)
                delivered += 1
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(item)
                    delivered += 1
                except (queue.Empty, queue.Full):
                    pass
        return delivered

    def count(self) -> int:
        with self._lock:
            return len(self._subs)


SAY_HUB = SayHub()
_SAY_ID_LOCK = threading.Lock()
_SAY_LAST_ID = 0


def next_say_id() -> int:
    """毫秒时间戳 ID；同一毫秒内的多条投递也保证递增不重复。"""
    global _SAY_LAST_ID
    with _SAY_ID_LOCK:
        _SAY_LAST_ID = max(int(time.time() * 1000), _SAY_LAST_ID + 1)
        return _SAY_LAST_ID

# ---- 语音唤醒插件联动：朗读状态回报（新增，不影响原有逻辑） ----
SAY_STATE = {
    "speaking": False,
    "last_id": None,
    "last_delivered_id": None,
    "delivered_total": 0,
    "last_done_id": None,
    "last_done_at": 0,
    "last_event": "idle",
}
SAY_STATE_LOCK = threading.Lock()


def say_state_update(payload: dict) -> None:
    try:
        item_id = int(payload.get("id"))
    except (TypeError, ValueError):
        return
    phase = str(payload.get("state") or "").strip().lower()
    now_ms = int(time.time() * 1000)
    with SAY_STATE_LOCK:
        if phase == "playing":
            SAY_STATE["speaking"] = True
            SAY_STATE["last_id"] = item_id
            SAY_STATE["last_event"] = "playing"
        elif phase == "paused":
            SAY_STATE["speaking"] = False
            SAY_STATE["last_event"] = "paused"
        elif phase in ("done", "stopped", "error"):
            if SAY_STATE["last_id"] == item_id or SAY_STATE["last_id"] is None:
                SAY_STATE["speaking"] = False
            SAY_STATE["last_done_id"] = item_id
            SAY_STATE["last_done_at"] = now_ms
            SAY_STATE["last_event"] = phase


def say_state_snapshot() -> dict:
    with SAY_STATE_LOCK:
        snap = dict(SAY_STATE)
    snap["speaking"] = bool(snap["speaking"]) and SAY_HUB.count() > 0
    return snap


_config_cache: tuple[float, dict] | None = None
_config_lock = threading.Lock()


def _coerce_config(raw: dict) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    host = raw.get("host")
    if isinstance(host, str) and host.strip():
        cfg["host"] = host.strip()
    try:
        port = int(raw.get("port", DEFAULT_CONFIG["port"]))
        if 1 <= port <= 65535:
            cfg["port"] = port
    except (TypeError, ValueError):
        pass
    proxy = raw.get("proxy")
    if isinstance(proxy, str):
        cfg["proxy"] = proxy.strip()
    try:
        max_len = int(raw.get("max_text_length", DEFAULT_CONFIG["max_text_length"]))
        if 1 <= max_len <= 20000:
            cfg["max_text_length"] = max_len
    except (TypeError, ValueError):
        pass
    ob = raw.get("open_browser", True)
    if isinstance(ob, str):
        cfg["open_browser"] = ob.strip().lower() not in ("false", "0", "no", "off", "")
    else:
        cfg["open_browser"] = bool(ob)
    cache_dir = raw.get("cache_dir")
    if isinstance(cache_dir, str):
        cfg["cache_dir"] = cache_dir.strip()
    try:
        cached = int(raw.get("cache_max_chars", DEFAULT_CONFIG["cache_max_chars"]))
        if 0 <= cached <= 3000:
            cfg["cache_max_chars"] = cached
    except (TypeError, ValueError):
        pass
    try:
        ahead = int(raw.get("preload_ahead", DEFAULT_CONFIG["preload_ahead"]))
        if 0 <= ahead <= 10:
            cfg["preload_ahead"] = ahead
    except (TypeError, ValueError):
        pass
    return cfg


def load_config() -> dict:
    """读取 config.json，文件改过后自动重新读取。"""
    global _config_cache
    try:
        mtime = CONFIG_PATH.stat().st_mtime
    except OSError:
        return dict(DEFAULT_CONFIG)
    with _config_lock:
        if _config_cache and _config_cache[0] == mtime:
            return _config_cache[1]
        cfg = dict(DEFAULT_CONFIG)
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                cfg = _coerce_config(data)
            else:
                print("[警告] config.json 顶层必须是 JSON 对象，使用默认配置")
        except Exception as exc:  # noqa: BLE001
            print(f"[警告] config.json 读取失败，使用默认配置: {exc}")
        _config_cache = (mtime, cfg)
        return cfg


def normalize_proxy(raw: object) -> str | None:
    """把配置/环境变量里的代理整理成 aiohttp 可用的 http(s) URL。"""
    text = str(raw or "").strip()
    if not text:
        return None
    if text.lower() in ("direct", "none", "off"):
        return None
    if "://" not in text:
        text = "http://" + text
    try:
        parsed = urlparse(text)
        _ = parsed.port  # 端口非法时抛 ValueError
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return None
    return text


def mask_proxy(proxy: str | None) -> str:
    if not proxy:
        return "无"
    try:
        p = urlparse(proxy)
        if p.username or p.password:
            host = p.hostname or ""
            if p.port:
                host += f":{p.port}"
            return p._replace(netloc=f"***@{host}").geturl()
    except ValueError:
        pass
    return proxy


def system_proxy() -> str | None:
    """读取 Windows 系统代理（Clash 等开启系统代理时生效）。"""
    if os.name != "nt":
        return None
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ) as key:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            if not enabled:
                return None
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
    except OSError:
        return None
    server = str(server or "").strip()
    if not server:
        return None
    if "=" in server:
        parts = dict(p.split("=", 1) for p in server.split(";") if "=" in p)
        server = parts.get("https") or parts.get("http") or next(iter(parts.values()), "")
    server = server.strip()
    if not server:
        return None
    # 系统代理的 ProxyOverride 里若包含微软域名则跳过不走代理
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ) as key:
            override, _ = winreg.QueryValueEx(key, "ProxyOverride")
        for item in str(override or "").split(";"):
            item = item.strip().lower()
            if item and item != "<local>":
                item = item.lstrip("*.")
                if item and "speech.platform.bing.com".endswith(item):
                    return None
    except OSError:
        pass
    return normalize_proxy(server)


def resolve_proxy() -> tuple[str | None, str]:
    """代理优先级：config.json 的 proxy → 环境变量 → Windows 系统代理。"""
    cfg = load_config()
    raw = str(cfg.get("proxy") or "").strip()
    if raw.lower() in ("direct", "none", "off"):
        return None, "已禁用（直连）"
    if raw:
        proxy = normalize_proxy(raw)
        if proxy:
            return proxy, "config.json"
        return None, "config.json（代理地址无效，已按直连处理）"
    for key in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy"):
        val = os.environ.get(key)
        if val:
            proxy = normalize_proxy(val)
            if proxy:
                return proxy, f"环境变量 {key}"
    sys_proxy = system_proxy()
    if sys_proxy:
        return sys_proxy, "Windows 系统代理"
    return None, "直连"


def rate_from_speed(speed: object) -> str:
    try:
        value = float(speed)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        value = 1.0
    if not math.isfinite(value):
        value = 1.0
    value = max(0.5, min(2.0, value))
    return f"{int(round((value - 1.0) * 100)):+d}%"


_PITCH_RE = re.compile(r"^([+-]?\d+)(?:hz)?$", re.IGNORECASE)


def pitch_to_edge(pitch: object) -> str:
    """原接口 pitch:"0" 这种数字 → edge-tts 需要的 "+0Hz"。"""
    if pitch is None or pitch == "":
        return "+0Hz"
    match = _PITCH_RE.match(str(pitch).strip())
    if not match:
        return "+0Hz"
    try:
        value = int(match.group(1))
    except ValueError:
        return "+0Hz"
    value = max(-100, min(100, value))
    return f"{value:+d}Hz"


async def synthesize(text: str, voice: str, rate: str, pitch: str, proxy: str | None) -> bytes:
    async def _run() -> bytes:
        comm = edge_tts.Communicate(
            text,
            voice=voice,
            rate=rate,
            pitch=pitch,
            proxy=proxy,
            receive_timeout=60,
            max_retries=1,
        )
        buf = bytearray()
        async for chunk in comm.stream():
            if chunk["type"] == "audio":
                buf.extend(chunk["data"])
        return bytes(buf)

    data = await asyncio.wait_for(_run(), timeout=180)
    if not data:
        raise NoAudioReceived("微软服务没有返回音频")
    return data


def cache_dir_of(cfg: dict) -> Path | None:
    raw = str(cfg.get("cache_dir") or "").strip()
    if not raw or int(cfg.get("cache_max_chars", CACHE_MAX_CHARS)) <= 0:
        return None
    path = Path(raw)
    return path if path.is_absolute() else ROOT / path


def cache_path(text: str, voice: str, rate: str, pitch: str) -> Path | None:
    """常用短句 MP3 缓存路径；超过上限的台词不缓存（返回 None）。"""
    cfg = load_config()
    if len(text) > int(cfg.get("cache_max_chars", CACHE_MAX_CHARS)):
        return None
    folder = cache_dir_of(cfg)
    if folder is None:
        return None
    digest = hashlib.sha1(f"{voice}|{rate}|{pitch}|{text}".encode("utf-8")).hexdigest()[:8]
    safe = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", text)
    safe = re.sub(r"\s+", "_", safe).strip("._")[:24] or "tts"
    tag = rate.replace("%", "pct")
    return folder / f"{voice}__{tag}__{pitch}__{digest}__{safe}.mp3"


def save_cache(path: Path | None, audio: bytes) -> None:
    if path is None or not audio:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(audio)
        tmp.replace(path)
    except OSError as exc:
        print(f"[缓存写入失败] {path.name}: {exc}")


def warm_cache() -> None:
    """后台预热常用短句 MP3（已存在的跳过，失败不影响服务）。"""
    cfg = load_config()
    folder = cache_dir_of(cfg)
    if folder is None:
        return
    proxy, _ = resolve_proxy()
    rate, pitch = rate_from_speed(1.0), pitch_to_edge("0")
    made = 0
    for raw in WARM_TEXTS:
        text = raw.strip()
        path = cache_path(text, SAY_VOICE, rate, pitch)
        if path is None or path.is_file():
            continue
        try:
            audio = asyncio.run(synthesize(text, SAY_VOICE, rate, pitch, proxy))
        except Exception as exc:  # noqa: BLE001
            print(f"[预热跳过] {text} -> {exc.__class__.__name__}")
            continue
        save_cache(path, audio)
        if path.is_file():
            made += 1
    print(f"[预热完成] 新增 {made} 条常用音频 -> {folder}")


def friendly_error(exc: Exception) -> tuple[int, str]:
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return 504, "连接微软朗读服务超时，请检查网络/代理后重试"
    if isinstance(exc, (aiohttp.ClientProxyConnectionError, aiohttp.ClientHttpProxyError)):
        return 502, "连接代理服务器失败，请检查代理是否开启或代理地址是否正确"
    if isinstance(exc, aiohttp.ClientConnectorError):
        return 502, "无法连接微软朗读服务，请检查网络或代理设置"
    if isinstance(exc, (aiohttp.WSServerHandshakeError, aiohttp.ClientResponseError)):
        return 502, "微软朗读服务拒绝连接，可能是网络/代理问题或请求被限流"
    if isinstance(exc, (NoAudioReceived, ConnectionClosedBeforeAudio, IncompleteAudio, WebSocketError)):
        return 502, "微软朗读服务连接中断或未返回音频，请检查网络/代理后重试"
    if isinstance(exc, (UnexpectedResponse, UnknownResponse)):
        return 502, "微软朗读服务返回了异常响应，请稍后重试"
    if isinstance(exc, aiohttp.ClientError):
        return 502, "请求微软朗读服务失败，请检查网络/代理后重试"
    if isinstance(exc, ValueError):
        return 400, f"参数不合法：{exc}"
    return 500, "合成失败，请稍后重试（详情见服务窗口日志）"


def _hostname_of(value: str) -> str:
    text = (value or "").strip().lower()
    if not text:
        return ""
    if text.startswith("["):
        end = text.find("]")
        return text[1:end] if end != -1 else text
    if text.count(":") == 1:
        return text.rsplit(":", 1)[0]
    return text


class Handler(BaseHTTPRequestHandler):
    server_version = "PortableTTS/1.0"
    protocol_version = "HTTP/1.1"  # 保持长连接，减少浏览器逐段合成时的建连开销
    timeout = 30

    # ---------- 基础响应工具 ----------
    def _send(self, status: int, body: bytes, content_type: str, extra: dict | None = None) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if extra:
                for k, v in extra.items():
                    self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _json(self, status: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        sys.stdout.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))
        sys.stdout.flush()

    # ---------- 路由 ----------
    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/" or path == "/index.html":
            return self._serve_static("index.html")
        if path == "/tts.js":
            return self._serve_static("tts.js")
        if path == "/style.css":
            return self._serve_static("style.css")
        if path == "/v1/voices":
            return self._json(
                200,
                {
                    "default": DEFAULT_VOICE,
                    "voices": [{"id": vid, "name": name} for vid, name in VOICES],
                },
            )
        if path == "/health":
            cfg = load_config()
            say_snap = say_state_snapshot()
            return self._json(
                200,
                {
                    "ok": True,
                    "voice_default": DEFAULT_VOICE,
                    "max_text_length": int(cfg["max_text_length"]),
                    "preload_ahead": int(cfg["preload_ahead"]),
                    "style_supported": False,
                    "say_voice": SAY_VOICE,
                    "say_subscribers": SAY_HUB.count(),
                    "say_speaking": say_snap["speaking"],
                    "say_last_id": say_snap["last_id"],
                    "say_last_delivered_id": say_snap["last_delivered_id"],
                    "say_delivered_total": say_snap["delivered_total"],
                    "say_last_done_id": say_snap["last_done_id"],
                    "say_last_done_at": say_snap["last_done_at"],
                    "say_last_event": say_snap["last_event"],
                },
            )
        if path == "/v1/say/events":
            if self.command == "HEAD":
                return self._json(405, {"error": "只支持 GET"})
            return self._handle_say_events()
        return self._json(404, {"error": "Not Found"})

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/v1/audio/speech":
            return self._handle_speech()
        if path == "/v1/say":
            return self._handle_say()
        if path == "/v1/say/state":
            return self._handle_say_state()
        self.close_connection = True  # 没读请求体，不能复用连接
        return self._json(404, {"error": "Not Found"})

    # ---------- 静态文件 ----------
    def _serve_static(self, filename: str) -> None:
        target = (STATIC_DIR / filename).resolve()
        if not target.is_file() or target.parent != STATIC_DIR.resolve():
            return self._json(404, {"error": "Not Found"})
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        self._send(200, target.read_bytes(), ctype)

    # ---------- 本地来源校验 ----------
    def _check_local_request(self) -> bool:
        cfg = load_config()
        bound = str(cfg["host"]).strip().lower()
        allowed = {"127.0.0.1", "localhost", "::1"}
        if bound and bound not in ("0.0.0.0", "::", "localhost"):
            allowed.add(bound)
        host_header = self.headers.get("Host")
        if host_header and _hostname_of(host_header) not in allowed:
            self.close_connection = True  # 请求体未读，不复用连接
            self._json(403, {"error": "Forbidden: 非本机 Host"})
            return False
        origin = self.headers.get("Origin")
        if origin:
            try:
                origin_host = (urlparse(origin).hostname or "").lower()
            except ValueError:
                origin_host = ""
            if origin_host not in {"127.0.0.1", "localhost", "::1"}:
                self.close_connection = True
                self._json(403, {"error": "Forbidden: 非本机来源"})
                return False
        return True

    # ---------- 读取请求体 ----------
    def _read_body(self) -> bytes:
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            data = bytearray()
            while True:
                line = self.rfile.readline(65536)
                if not line:
                    raise ValueError("分块编码不完整")
                size_part = line.split(b";", 1)[0].strip()
                try:
                    size = int(size_part, 16)
                except ValueError as exc:
                    raise ValueError("分块编码格式错误") from exc
                if size < 0:
                    raise ValueError("分块编码格式错误")
                if size == 0:
                    while True:
                        trailer = self.rfile.readline(65536)
                        if not trailer or trailer in (b"\r\n", b"\n"):
                            break
                    break
                if len(data) + size > MAX_BODY_BYTES:
                    raise OverflowError
                chunk = self.rfile.read(size)
                if len(chunk) != size:
                    raise ValueError("请求体不完整")
                data.extend(chunk)
                self.rfile.read(2)
            return bytes(data)

        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ValueError("Content-Length 不合法") from None
        if length <= 0:
            return b""
        if length > MAX_BODY_BYTES:
            raise OverflowError
        body = self.rfile.read(length)
        if len(body) != length:
            raise ValueError("请求体不完整")
        return body

    # ---------- JSON 请求体 ----------
    def _json_body(self) -> dict | None:
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            self.close_connection = True  # 请求体未读，不复用连接
            self._json(415, {"error": "Content-Type 必须是 application/json"})
            return None
        try:
            raw = self._read_body()
        except OverflowError:
            self.close_connection = True
            self._json(413, {"error": "请求体过大"})
            return None
        except ValueError as exc:
            self.close_connection = True
            self._json(400, {"error": str(exc)})
            return None
        if not raw:
            self._json(400, {"error": "请求体为空"})
            return None
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001
            self._json(400, {"error": "请求体不是合法 JSON"})
            return None
        if not isinstance(payload, dict):
            self._json(400, {"error": "请求体必须是 JSON 对象"})
            return None
        return payload

    # ---------- 语音合成 ----------
    def _handle_speech(self) -> None:
        if not self._check_local_request():
            return
        payload = self._json_body()
        if payload is None:
            return

        raw_input = payload.get("input")
        if not isinstance(raw_input, str):
            return self._json(400, {"error": "input 必须是字符串"})
        text = raw_input.strip()
        if not text:
            return self._json(400, {"error": "input 不能为空"})
        cfg = load_config()
        max_len = int(cfg["max_text_length"])
        if len(text) > max_len:
            return self._json(400, {"error": f"单次文本过长（{len(text)} 字），上限 {max_len} 字，请分段发送"})

        voice = payload.get("voice") or DEFAULT_VOICE
        if not isinstance(voice, str) or voice not in VOICE_IDS:
            return self._json(400, {"error": f"不支持的音色：{voice}"})

        rate = rate_from_speed(payload.get("speed", 1.0))
        pitch = pitch_to_edge(payload.get("pitch", "0"))
        proxy, proxy_src = resolve_proxy()
        cpath = cache_path(text, voice, rate, pitch)
        if cpath is not None and cpath.is_file():
            try:
                cached = cpath.read_bytes()
            except OSError:
                cached = b""
            if cached:
                print(f"[缓存命中] {len(text)} 字 voice={voice} rate={rate} -> {cpath.name}")
                return self._send(
                    200,
                    cached,
                    "audio/mpeg",
                    extra={
                        "X-TTS-Voice": voice,
                        "X-TTS-Rate": rate,
                        "X-TTS-Style": "ignored-by-edge-tts",
                        "X-TTS-Cache": "hit",
                    },
                )

        if not SYNTH_SEM.acquire(timeout=30):
            return self._json(503, {"error": "当前合成请求过多，请稍后再试"})
        try:
            audio: bytes | None = None
            last_exc: Exception | None = None
            for attempt in range(2):
                try:
                    audio = asyncio.run(synthesize(text, voice, rate, pitch, proxy))
                    break
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
                    if attempt == 0 and isinstance(exc, RETRYABLE):
                        time.sleep(0.5)
                        continue
                    break
        finally:
            SYNTH_SEM.release()

        if audio is None:
            assert last_exc is not None
            status, msg = friendly_error(last_exc)
            print(
                f"[合成失败] voice={voice} rate={rate} proxy={mask_proxy(proxy)}({proxy_src}) "
                f"-> {last_exc.__class__.__name__}: {last_exc}"
            )
            return self._json(status, {"error": msg, "proxy": mask_proxy(proxy) if proxy else "无"})

        save_cache(cpath, audio)
        print(f"[合成成功] {len(text)} 字 voice={voice} rate={rate} -> {len(audio)} 字节 proxy={mask_proxy(proxy)}")
        self._send(
            200,
            audio,
            "audio/mpeg",
            extra={
                "X-TTS-Voice": voice,
                "X-TTS-Rate": rate,
                "X-TTS-Style": "ignored-by-edge-tts",
            },
        )

    # ---------- 插件投递（网页端朗读） ----------
    def _handle_say(self) -> None:
        if not self._check_local_request():
            return
        payload = self._json_body()
        if payload is None:
            return

        raw_text = payload.get("text")
        if not isinstance(raw_text, str):
            return self._json(400, {"error": "text 必须是字符串"})
        text = raw_text.strip()
        if not text:
            return self._json(400, {"error": "text 不能为空"})
        cfg = load_config()
        max_len = int(cfg["max_text_length"])
        if len(text) > max_len:
            return self._json(400, {"error": f"text 过长（{len(text)} 字），上限 {max_len} 字"})

        voice = payload.get("voice") or SAY_VOICE
        if not isinstance(voice, str) or voice not in VOICE_IDS:
            return self._json(400, {"error": f"不支持的音色：{voice}"})

        try:
            speed = float(payload.get("speed", 1.0))
        except (TypeError, ValueError):
            speed = 1.0
        if not math.isfinite(speed):
            speed = 1.0
        speed = max(0.5, min(2.0, speed))

        item = {
            "id": next_say_id(),
            "text": text,
            "voice": voice,
            "speed": speed,
        }
        # 同一条回复被拆成多段时带上 group / part，网页按组顺序播放
        group = payload.get("group")
        if isinstance(group, str) and group.strip():
            item["group"] = group.strip()[:80]
        raw_part = payload.get("part")
        if isinstance(raw_part, int) and not isinstance(raw_part, bool) and raw_part >= 0:
            item["part"] = raw_part
        delivered = SAY_HUB.publish(item)
        if delivered > 0:
            with SAY_STATE_LOCK:
                SAY_STATE["delivered_total"] += 1
                SAY_STATE["last_delivered_id"] = item["id"]
        if delivered == 0:
            print(f"[投递丢弃] 网页未连接，{len(text)} 字未朗读")
        else:
            print(f"[投递] {len(text)} 字 voice={voice} -> {delivered} 个网页")
        self._json(202, {"ok": True, "delivered": delivered})

    def _handle_say_state(self) -> None:
        if not self._check_local_request():
            return
        payload = self._json_body()
        if payload is None:
            return
        say_state_update(payload)
        self._json(200, {"ok": True})

    def _handle_say_events(self) -> None:
        if not self._check_local_request():
            return
        sid, q = SAY_HUB.subscribe()
        self.close_connection = True
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.wfile.write(b"retry: 1500\n\n: connected\n\n")
            self.wfile.flush()
            while True:
                try:
                    item = q.get(timeout=15)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                data = json.dumps(item, ensure_ascii=False)
                frame = f"id: {item['id']}\nevent: say\ndata: {data}\n\n".encode("utf-8")
                self.wfile.write(frame)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            SAY_HUB.unsubscribe(sid)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def pick_port(host: str, start: int) -> int:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    for port in range(start, start + 20):
        with socket.socket(family, socket.SOCK_STREAM) as s:
            try:
                s.bind((host, port))
                return port
            except OSError:
                continue
    raise SystemExit(f"[错误] 端口 {start}~{start + 19} 都被占用或地址不可用，请在 config.json 里换一个 port / host")


def main() -> None:
    args = sys.argv[1:]
    cfg = load_config()
    host = str(cfg["host"])
    port = int(cfg["port"])
    open_browser = bool(cfg["open_browser"])
    if "--no-browser" in args:
        open_browser = False
    if "--port" in args:
        try:
            port = int(args[args.index("--port") + 1])
            if not 1 <= port <= 65535:
                raise ValueError
        except (IndexError, ValueError):
            raise SystemExit("[错误] --port 后面需要一个 1~65535 的端口号")

    port = pick_port(host, port)
    if ":" in host:
        Server.address_family = socket.AF_INET6
    try:
        httpd = Server((host, port), Handler)
    except OSError as exc:
        raise SystemExit(f"[错误] 无法监听 {host}:{port}：{exc}")

    display_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    url_host = f"[{display_host}]" if ":" in display_host else display_host
    url = f"http://{url_host}:{port}/"
    # 端口被占用时实际端口会变，写文件供插件读取
    try:
        PORT_FILE.write_text(str(port), encoding="utf-8")
    except OSError as exc:
        print(f"[警告] 写入端口文件失败: {exc}")
    proxy, proxy_src = resolve_proxy()
    print("=" * 52)
    print("  便携版 TTS 已启动")
    print(f"  地址：{url}")
    print(f"  代理：{mask_proxy(proxy)}（来源：{proxy_src}，每次请求自动读取）")
    print("  按 Ctrl+C 或关闭本窗口即可停止服务")
    print("=" * 52)
    sys.stdout.flush()

    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    threading.Thread(target=warm_cache, name="tts-warm", daemon=True).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n正在停止服务……")
    finally:
        httpd.server_close()
        try:
            if PORT_FILE.is_file() and PORT_FILE.read_text(encoding="utf-8").strip() == str(port):
                PORT_FILE.unlink()
        except OSError:
            pass


if __name__ == "__main__":
    main()
