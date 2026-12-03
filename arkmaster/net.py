"""极简 HTTP 客户端（仅依赖标准库），带 UA/Referer、gzip、重试与内存缓存。

PRTS 的 Tengine 会对缺少浏览器头或缺少 Referer 的请求返回 403，
因此所有请求都统一带上完整的浏览器请求头。
"""

from __future__ import annotations

import gzip
import io
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
import os
from pathlib import Path
from typing import Any, Dict, Optional

try:
    import httpx as _httpx
except ImportError:  # pragma: no cover - 无 httpx 时自动回落标准库 urllib
    _httpx = None  # type: ignore[assignment]

_HTTP_CLIENT: Any = None
_HTTP_POOL_CLOSED: bool = False
_HTTP_LOCK = threading.Lock()


def _get_http_client() -> Any:
    """线程安全的 HTTP Keep-Alive 连接池（优先使用 httpx，复用 TCP+TLS 握手）。

    一旦调用了 ``close_http_pool()``，置位 ``_HTTP_POOL_CLOSED`` 并返回 ``None``
    （交由一次性 ``urllib`` 兜底），避免卸载/热重载瞬间在途线程重建无人回收的连接池；
    插件再次 ``on_load()`` 时调用 ``reopen_http_pool()`` 即可恢复复用。
    """
    global _HTTP_CLIENT
    if _httpx is None or _HTTP_POOL_CLOSED:
        return None
    cli = _HTTP_CLIENT
    if cli is not None:
        return cli
    with _HTTP_LOCK:
        if _HTTP_POOL_CLOSED:
            return None
        if _HTTP_CLIENT is None:
            _HTTP_CLIENT = _httpx.Client(
                limits=_httpx.Limits(
                    max_connections=32,
                    max_keepalive_connections=20,
                    keepalive_expiry=60.0,
                ),
                follow_redirects=True,
                trust_env=True,
            )
        return _HTTP_CLIENT


def close_http_pool() -> None:
    """释放全局 HTTP 连接池并禁止后续在途线程自动重建（供插件卸载或热重载前调用）。"""
    global _HTTP_CLIENT, _HTTP_POOL_CLOSED
    with _HTTP_LOCK:
        _HTTP_POOL_CLOSED = True
        cli = _HTTP_CLIENT
        _HTTP_CLIENT = None
    if cli is not None:
        try:
            cli.close()
        except Exception:
            pass


def reopen_http_pool() -> None:
    """重新允许按需创建 HTTP Keep-Alive 连接池（供插件重新加载 ``on_load`` 时调用）。"""
    global _HTTP_POOL_CLOSED
    with _HTTP_LOCK:
        _HTTP_POOL_CLOSED = False

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
)

BASE_HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Accept-Encoding": "gzip, deflate",
    "Connection": "keep-alive",
    "Cache-Control": "no-cache",
}

REFERERS = {
    "prts.wiki": "https://prts.wiki/",
    "media.prts.wiki": "https://prts.wiki/",
    "torappu.prts.wiki": "https://prts.wiki/",
    "yituliu.cn": "https://ark.yituliu.cn/",
    "penguin-stats.cn": "https://penguin-stats.cn/",
}


class HttpError(RuntimeError):
    def __init__(self, url: str, status: int, body: bytes = b"") -> None:
        self.url = url
        self.status = status
        self.body = body
        super().__init__(f"HTTP {status} for {url}")


def _referer_for(url: str) -> str:
    host = urllib.parse.urlparse(url).netloc
    for key, ref in REFERERS.items():
        if host.endswith(key):
            return ref
    return "https://prts.wiki/"


def _decode(resp) -> bytes:
    raw = resp.read()
    enc = (resp.headers.get("Content-Encoding") or "").lower()
    if enc == "gzip":
        try:
            raw = gzip.decompress(raw)
        except OSError:
            pass
    elif enc == "deflate":
        try:
            raw = zlib.decompress(raw)
        except zlib.error:
            try:
                raw = zlib.decompress(raw, -zlib.MAX_WBITS)
            except zlib.error:
                pass
    return raw


def _urlopen_fetch(
    url: str, body: Optional[bytes], hdrs: Dict[str, str], timeout: int
) -> bytes:
    req = urllib.request.Request(url, data=body, headers=hdrs, method="POST" if body else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return _decode(resp)


def fetch(
    url: str,
    params: Optional[Dict[str, Any]] = None,
    data: Optional[Any] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: int = 18,
    retries: int = 2,
    backoff: float = 1.0,
    deadline: Optional[float] = None,
) -> bytes:
    """GET/POST 原始字节。``data`` 非空时用 POST（JSON body）。``deadline`` 为单调时钟总截止时间。"""
    if params:
        sep = "&" if urllib.parse.urlparse(url).query else "?"
        url = url + sep + urllib.parse.urlencode(params, safe=":/%")

    hdrs = dict(BASE_HEADERS)
    hdrs["Referer"] = _referer_for(url)
    if headers:
        hdrs.update(headers)

    body = None
    if data is not None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json"

    retries = max(1, int(retries))
    last: Optional[Exception] = None
    for attempt in range(retries):
        eff_timeout = float(timeout)
        if deadline is not None:
            rem = deadline - time.monotonic()
            if rem <= 0.5:
                break
            eff_timeout = max(1.0, min(eff_timeout, rem))
        try:
            client = _get_http_client()
            if client is not None and not getattr(client, "is_closed", False):
                try:
                    resp = client.request(
                        "POST" if body else "GET",
                        url,
                        content=body,
                        headers=hdrs,
                        timeout=eff_timeout,
                    )
                except RuntimeError as rerr:
                    # 卸载/热重载并发关闭连接池时，用单次 urllib 兜底当前请求，
                    # 优先检查连接池关闭状态标志，避免把普通网络错误误判为池已关闭。
                    if (
                        _HTTP_POOL_CLOSED
                        or getattr(client, "is_closed", False)
                        or "client has been closed" in str(rerr).lower()
                    ):
                        return _urlopen_fetch(url, body, hdrs, max(1, int(eff_timeout)))
                    raise
                if resp.status_code >= 400:
                    payload = resp.content[:2000]
                    if resp.status_code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                        last = HttpError(url, resp.status_code, payload)
                        sleep_s = backoff * (attempt + 1)
                        if deadline is not None and deadline - time.monotonic() <= sleep_s + 0.5:
                            break
                        time.sleep(sleep_s)
                        continue
                    raise HttpError(url, resp.status_code, payload)
                return resp.content
            return _urlopen_fetch(url, body, hdrs, max(1, int(eff_timeout)))
        except HttpError:
            raise
        except urllib.error.HTTPError as exc:
            payload = b""
            try:
                payload = exc.read()[:2000]
            except Exception:
                pass
            if exc.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                last = HttpError(url, exc.code, payload)
                sleep_s = backoff * (attempt + 1)
                if deadline is not None and deadline - time.monotonic() <= sleep_s + 0.5:
                    break
                time.sleep(sleep_s)
                continue
            raise HttpError(url, exc.code, payload) from None
        except Exception as exc:  # 网络抖动
            last = exc
            if attempt < retries - 1:
                sleep_s = backoff * (attempt + 1)
                if deadline is not None and deadline - time.monotonic() <= sleep_s + 0.5:
                    break
                time.sleep(sleep_s)
                continue
    if last is not None:
        raise last from None
    raise RuntimeError("http request deadline exceeded")


def fetch_json(url: str, **kwargs: Any) -> Any:
    raw = fetch(url, **kwargs)
    text = raw.decode("utf-8", errors="replace")
    return json.loads(text)


def open_image(raw: bytes):
    from PIL import Image

    return Image.open(io.BytesIO(raw))


def atomic_write_text(path: str | os.PathLike, text: str) -> None:
    """写临时文件后原子替换，避免并发/崩溃留下半截缓存 JSON。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + f".tmp.{os.getpid()}.{time.time_ns()}")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, p)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


class TTLCache:
    """线程安全的内存 TTL 缓存。

    通用工具，目前各数据层（prts/drops/yituliu/calendar）用各自的方案，
    这里留作备用；接入前请确认不会与那些层的磁盘缓存重复缓存同一份数据。
    """

    def __init__(self, ttl: float = 600.0, max_items: int = 4096) -> None:
        self.ttl = ttl
        self.max_items = max_items
        self._data: Dict[Any, tuple] = {}
        self._lock = threading.Lock()

    def get(self, key: Any) -> Any:
        with self._lock:
            item = self._data.get(key)
            if not item:
                return None
            ts, value = item
            if time.time() - ts > self.ttl:
                self._data.pop(key, None)
                return None
            return value

    def set(self, key: Any, value: Any) -> None:
        with self._lock:
            if len(self._data) > self.max_items:
                self._data.clear()
            self._data[key] = (time.time(), value)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
