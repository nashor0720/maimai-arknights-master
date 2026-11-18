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


def fetch(
    url: str,
    params: Optional[Dict[str, Any]] = None,
    data: Optional[Any] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: int = 40,
    retries: int = 3,
    backoff: float = 1.2,
) -> bytes:
    """GET/POST 原始字节。``data`` 非空时用 POST（JSON body）。"""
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

    last: Optional[Exception] = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, data=body, headers=hdrs, method="POST" if body else "GET")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return _decode(resp)
        except urllib.error.HTTPError as exc:
            payload = b""
            try:
                payload = exc.read()[:2000]
            except Exception:
                pass
            if exc.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                last = HttpError(url, exc.code, payload)
                time.sleep(backoff * (attempt + 1))
                continue
            raise HttpError(url, exc.code, payload) from None
        except Exception as exc:  # 网络抖动
            last = exc
            if attempt < retries - 1:
                time.sleep(backoff * (attempt + 1))
                continue
    raise last if last else RuntimeError("unknown http failure")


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
