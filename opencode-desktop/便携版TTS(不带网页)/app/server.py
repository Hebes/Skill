"""便携版 TTS 服务（精简版，不带网页）：标准库 HTTP 服务 + edge-tts（微软神经语音）。

接口：
    POST /v1/say             插件投递台词，服务端合成后用本地播放器（MCI）播放
    POST /v1/audio/speech    直接返回 MP3 音频（原接口兼容）
    GET  /v1/voices          音色列表
    GET  /health             健康检查
"""

from __future__ import annotations

import asyncio
import ctypes
from collections import deque
import hashlib
import json
import math
import os
import re
import socket
import sys
import tempfile
import threading
import time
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
CONFIG_PATH = ROOT / "config.json"

# pythonw 下没有控制台，sys.stdout/sys.stderr 为 None，print 和 flush 会报错
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

DEFAULT_CONFIG = {
    "host": "127.0.0.1",
    "port": 8766,
    "proxy": "",
    "max_text_length": 3000,
    "cache_dir": "常用音频",
    "cache_max_chars": 100,
}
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

# 23 个音色（id, 显示名）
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
SPEAKABLE_RE = re.compile(r"[^\W_]")  # 至少含一个字母/数字/汉字，纯标点无法合成

_SAY_ID_LOCK = threading.Lock()
_SAY_LAST_ID = 0

# 同一段台词（group|part|text）短时间内重复投递时去重，防止插件超时重试导致重复播放
_SAY_DEDUPE_LOCK = threading.Lock()
_SAY_DEDUPE: dict[str, float] = {}
_SAY_DEDUPE_TTL = 120.0


def say_dedupe_claim(key: str) -> bool:
    """首次投递返回 True 并登记；TTL 内的重复投递返回 False。"""
    now = time.time()
    with _SAY_DEDUPE_LOCK:
        for k in [k for k, ts in _SAY_DEDUPE.items() if now - ts > _SAY_DEDUPE_TTL]:
            _SAY_DEDUPE.pop(k, None)
        if key in _SAY_DEDUPE:
            return False
        _SAY_DEDUPE[key] = now
        return True


def say_dedupe_release(key: str) -> None:
    """合成失败时释放去重占位，允许后续重试。"""
    with _SAY_DEDUPE_LOCK:
        _SAY_DEDUPE.pop(key, None)


def next_say_id() -> int:
    """毫秒时间戳 ID；同一毫秒内的多条投递也保证递增不重复。"""
    global _SAY_LAST_ID
    with _SAY_ID_LOCK:
        _SAY_LAST_ID = max(int(time.time() * 1000), _SAY_LAST_ID + 1)
        return _SAY_LAST_ID

class LocalPlayer:
    """本地播放器：用 Windows MCI 直接播放 mp3，同组排队顺序播放，换组打断旧台词，播完删除临时文件。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._queue: deque[tuple[bytes, int, int, str | None]] = deque()
        self._current_alias: str | None = None
        self._current_group: str | None = None
        self._interrupt = False
        self._seq = 0
        self.speaking = False
        threading.Thread(target=self._run, name="local-player", daemon=True).start()

    def submit(self, audio: bytes, item_id: int, group: str | None = None) -> None:
        """提交新台词：同组排队顺序播放，换组时清空队列并打断当前播放。"""
        with self._cond:
            if group is None or group != self._current_group:
                self._queue.clear()
                self._interrupt = True
            self._seq += 1
            self._queue.append((audio, item_id, self._seq, group))
            self._cond.notify()

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._queue:
                    self._cond.wait()
                audio, item_id, seq, group = self._queue.popleft()
                self._current_group = group
                self._interrupt = False
            self._play(audio, item_id, seq)

    def _play(self, audio: bytes, item_id: int, seq: int) -> None:
        path = Path(tempfile.gettempdir()) / f"opencode-tts-{item_id}-{seq}.mp3"
        alias = f"opencode_tts_{item_id}_{seq}"
        winmm = ctypes.windll.winmm
        interrupted = False
        try:
            path.write_bytes(audio)
            self.speaking = True
            with self._lock:
                self._current_alias = alias
            err = winmm.mciSendStringW(f'open "{path}" type mpegvideo alias {alias}', None, 0, None)
            if err != 0:
                raise OSError(f"mci open 失败: {err}")
            winmm.mciSendStringW(f"play {alias}", None, 0, None)
            # 轮询播放状态：换组提交新台词时立即打断，同组则等播完再接下一条
            buf = ctypes.create_unicode_buffer(32)
            while True:
                with self._lock:
                    if self._interrupt:
                        interrupted = True
                        break
                winmm.mciSendStringW(f"status {alias} mode", buf, 32, None)
                if buf.value != "playing":
                    break
                time.sleep(0.05)
            winmm.mciSendStringW(f"close {alias}", None, 0, None)
        except Exception as exc:  # noqa: BLE001
            print(f"[本地播放失败] {exc}")
        finally:
            with self._lock:
                if self._current_alias == alias:
                    self._current_alias = None
            self.speaking = False
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


LOCAL_PLAYER = LocalPlayer()


_config_cache: tuple[float, dict] | None = None
_config_lock = threading.Lock()


def _int_in_range(raw: object, lo: int, hi: int, default: int) -> int:
    """把配置值转成整数，非法或越界时返回默认值。"""
    try:
        value = int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return value if lo <= value <= hi else default


def _coerce_config(raw: dict) -> dict:
    """校验并补全 config.json 的每个字段，返回完整配置。"""
    cfg = dict(DEFAULT_CONFIG)
    host = raw.get("host")
    if isinstance(host, str) and host.strip():
        cfg["host"] = host.strip()
    cfg["port"] = _int_in_range(raw.get("port", DEFAULT_CONFIG["port"]), 1, 65535, DEFAULT_CONFIG["port"])
    proxy = raw.get("proxy")
    if isinstance(proxy, str):
        cfg["proxy"] = proxy.strip()
    cfg["max_text_length"] = _int_in_range(
        raw.get("max_text_length", DEFAULT_CONFIG["max_text_length"]),
        1,
        20000,
        DEFAULT_CONFIG["max_text_length"],
    )
    cache_dir = raw.get("cache_dir")
    if isinstance(cache_dir, str):
        cfg["cache_dir"] = cache_dir.strip()
    cfg["cache_max_chars"] = _int_in_range(
        raw.get("cache_max_chars", DEFAULT_CONFIG["cache_max_chars"]),
        0,
        3000,
        DEFAULT_CONFIG["cache_max_chars"],
    )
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
    """隐藏代理地址里的账号密码，用于日志和接口输出。"""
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


def clamp_speed(speed: object) -> float:
    """把语速转成 0.5~2.0 之间的有限浮点数，非法值按 1.0 处理。"""
    try:
        value = float(speed)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        value = 1.0
    if not math.isfinite(value):
        value = 1.0
    return max(0.5, min(2.0, value))


def rate_from_speed(speed: object) -> str:
    """把语速倍率转成 edge-tts 需要的 "+25%" / "-10%" 形式。"""
    value = clamp_speed(speed)
    return f"{int(round((value - 1.0) * 100)):+d}%"


_PITCH_RE = re.compile(r"^([+-]?\d+)(?:hz)?$", re.IGNORECASE)


def pitch_to_edge(pitch: object) -> str:
    """原接口 pitch:"0" 这种数字 → edge-tts 需要的 "+0Hz"。"""
    if pitch is None or pitch == "":
        return "+0Hz"
    match = _PITCH_RE.match(str(pitch).strip())
    if not match:
        return "+0Hz"
    value = max(-100, min(100, int(match.group(1))))
    return f"{value:+d}Hz"


async def synthesize(text: str, voice: str, rate: str, pitch: str, proxy: str | None) -> bytes:
    """调用 edge-tts 合成语音，收集全部音频分片返回 MP3 字节；180 秒超时。"""
    async def _run() -> bytes:
        """建立 edge-tts 连接并流式收集音频数据。"""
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
    """返回缓存目录的绝对路径；未配置或关闭缓存时返回 None。"""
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
    """把音频原子写入缓存文件（先写 .tmp 再替换）。"""
    if path is None or not audio:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(audio)
        tmp.replace(path)
    except OSError as exc:
        print(f"[缓存写入失败] {path.name}: {exc}")


def synth_say_audio(text: str, voice: str, speed: float) -> bytes | None:
    """合成一段台词音频（优先读常用音频缓存），失败返回 None。"""
    proxy, _ = resolve_proxy()
    rate, pitch = rate_from_speed(speed), pitch_to_edge("0")
    cpath = cache_path(text, voice, rate, pitch)
    if cpath is not None and cpath.is_file():
        try:
            cached = cpath.read_bytes()
        except OSError:
            cached = b""
        if cached:
            print(f"[缓存命中] {len(text)} 字 voice={voice} -> {cpath.name}")
            return cached
    if not SYNTH_SEM.acquire(timeout=30):
        print("[本地播放] 当前合成请求过多，跳过")
        return None
    try:
        audio: bytes | None = None
        for attempt in range(2):
            try:
                audio = asyncio.run(synthesize(text, voice, rate, pitch, proxy))
                break
            except Exception as exc:  # noqa: BLE001
                if attempt == 0 and isinstance(exc, RETRYABLE):
                    time.sleep(0.5)
                    continue
                print(f"[本地播放合成失败] {exc.__class__.__name__}: {exc}")
                return None
    finally:
        SYNTH_SEM.release()
    if audio is None:
        return None
    save_cache(cpath, audio)
    print(f"[本地播放合成成功] {len(text)} 字 voice={voice} -> {len(audio)} 字节")
    return audio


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
    """把合成异常映射成 HTTP 状态码和给用户看的中文提示。"""
    if isinstance(exc, TimeoutError):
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
    """从 Host 头里提取主机名，去掉端口和 IPv6 方括号。"""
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
    """HTTP 请求处理器：路由分发、本地来源校验、静态文件和 JSON 读写工具。"""
    server_version = "PortableTTS/1.0"
    protocol_version = "HTTP/1.1"  # 保持长连接，减少浏览器逐段合成时的建连开销
    timeout = 30

    # ---------- 基础响应工具 ----------
    def _send(self, status: int, body: bytes, content_type: str, extra: dict | None = None) -> None:
        """发送完整 HTTP 响应；HEAD 请求只发头不写正文，忽略对端断开。"""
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
        """以 JSON 格式返回响应。"""
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        """把访问日志输出到服务窗口的标准输出。"""
        sys.stdout.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))
        sys.stdout.flush()

    # ---------- 路由 ----------
    def do_GET(self) -> None:  # noqa: N802
        """分发 GET 请求：健康检查、音色列表。"""
        path = urlparse(self.path).path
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
            return self._json(
                200,
                {
                    "ok": True,
                    "max_text_length": int(cfg["max_text_length"]),
                },
            )
        return self._json(404, {"error": "Not Found"})

    def do_HEAD(self) -> None:  # noqa: N802
        """HEAD 请求复用 GET 路由，只返回响应头。"""
        self.do_GET()

    def do_POST(self) -> None:  # noqa: N802
        """分发 POST 请求：语音合成和插件投递。"""
        path = urlparse(self.path).path
        if path == "/v1/audio/speech":
            return self._handle_speech()
        if path == "/v1/say":
            return self._handle_say()
        self.close_connection = True  # 没读请求体，不能复用连接
        return self._json(404, {"error": "Not Found"})

    # ---------- 本地来源校验 ----------
    def _check_local_request(self) -> bool:
        """校验 Host 和 Origin 是否来自本机，非本机请求直接返回 403。"""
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
        """读取请求体，支持 Content-Length 和 chunked，超限抛 OverflowError。"""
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
        """校验 Content-Type 并解析 JSON 请求体；失败时已发送错误响应并返回 None。"""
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
        """处理 POST /v1/audio/speech：校验参数、查缓存、合成并返回 MP3。"""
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
        if not SPEAKABLE_RE.search(text):
            return self._json(400, {"error": "没有可朗读的文字"})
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

    # ---------- 插件投递（本地播放） ----------
    def _handle_say(self) -> None:
        """处理 POST /v1/say：校验台词并交给本地播放器朗读。"""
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
        if not SPEAKABLE_RE.search(text):
            return self._json(400, {"error": "没有可朗读的文字"})
        cfg = load_config()
        max_len = int(cfg["max_text_length"])
        if len(text) > max_len:
            return self._json(400, {"error": f"text 过长（{len(text)} 字），上限 {max_len} 字"})

        voice = payload.get("voice") or SAY_VOICE
        if not isinstance(voice, str) or voice not in VOICE_IDS:
            return self._json(400, {"error": f"不支持的音色：{voice}"})

        speed = clamp_speed(payload.get("speed", 1.0))

        item = {
            "id": next_say_id(),
            "text": text,
            "voice": voice,
            "speed": speed,
        }
        # 同一条回复被拆成多段时带上 group / part，本地播放器按组顺序播放
        group = payload.get("group")
        if isinstance(group, str) and group.strip():
            item["group"] = group.strip()[:80]
        raw_part = payload.get("part")
        if isinstance(raw_part, int) and not isinstance(raw_part, bool) and raw_part >= 0:
            item["part"] = raw_part
        # 插件超时重试时可能重复投递同一段，去重避免重复播放
        dedupe_key = f"{item.get('group', '')}|{item.get('part', '')}|{text}|{voice}|{speed}"
        if not say_dedupe_claim(dedupe_key):
            print(f"[重复投递] 已忽略 {len(text)} 字 voice={voice}")
            return self._json(202, {"ok": True, "delivered": 1, "local": True, "duplicate": True})
        # 插件投递的台词统一走服务端本地播放
        audio = synth_say_audio(text, voice, speed)
        if audio:
            LOCAL_PLAYER.submit(audio, item["id"], item.get("group"))
            print(f"[本地播放] {len(text)} 字 voice={voice}")
            self._json(202, {"ok": True, "delivered": 1, "local": True})
        else:
            say_dedupe_release(dedupe_key)
            print(f"[本地播放失败] {len(text)} 字合成失败")
            self._json(202, {"ok": True, "delivered": 0})

class Server(ThreadingHTTPServer):
    """多线程 HTTP 服务器，请求线程设为守护线程并允许端口复用。"""
    daemon_threads = True
    allow_reuse_address = True


def main() -> None:
    """服务入口：绑定 config.json 里的端口、预热缓存并启动服务。"""
    cfg = load_config()
    host = str(cfg["host"])
    port = int(cfg["port"])
    if ":" in host:
        Server.address_family = socket.AF_INET6
    try:
        httpd = Server((host, port), Handler)
    except OSError as exc:
        raise SystemExit(f"[错误] 无法监听 {host}:{port}：{exc}（端口可能被占用，可改 config.json 的 port）")

    display_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    url_host = f"[{display_host}]" if ":" in display_host else display_host
    url = f"http://{url_host}:{port}/"
    proxy, proxy_src = resolve_proxy()
    print("=" * 52)
    print("  便携版 TTS（精简版）已启动")
    print(f"  地址：{url}")
    print(f"  代理：{mask_proxy(proxy)}（来源：{proxy_src}，每次请求自动读取）")
    print("  按 Ctrl+C 或关闭本窗口即可停止服务")
    print("=" * 52)
    sys.stdout.flush()

    threading.Thread(target=warm_cache, name="tts-warm", daemon=True).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n正在停止服务……")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
