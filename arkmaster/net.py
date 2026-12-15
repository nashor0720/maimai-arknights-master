"""极简 HTTP 客户端（仅依赖标准库），带 UA/Referer、gzip、重试与内存缓存。

PRTS 的 Tengine 会对缺少浏览器头或缺少 Referer 的请求返回 403，
因此所有请求都统一带上完整的浏览器请求头。
"""

from __future__ import annotations

import io
import json
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
import os
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

try:
    import httpx as _httpx
except ImportError:  # pragma: no cover - 无 httpx 时自动回落标准库 urllib
    _httpx = None  # type: ignore[assignment]

_HTTP_CLIENT: Any = None
_HTTP_POOL_CLOSED: bool = False
_HTTPX_INIT_FAILED: bool = False
_HTTP_LOCK = threading.Lock()
_LOG = logging.getLogger(__name__)


_ALLOWED_HOST_SUFFIXES = (
    "prts.wiki",
    "penguin-stats.cn",
    "yituliu.cn",
    "bilibili.com",
    "hdslb.com",
)
_DEFAULT_MAX_BYTES = 16 * 1024 * 1024
_DEFAULT_MAX_DECOMPRESSED_BYTES = 32 * 1024 * 1024
_CHUNK_SIZE = 65536
_MAX_REDIRECTS = 5


def _get_http_client() -> Any:
    """线程安全的 HTTP Keep-Alive 连接池（优先使用 httpx，复用 TCP+TLS 握手）。

    一旦调用了 ``close_http_pool()``，置位 ``_HTTP_POOL_CLOSED`` 并返回 ``None``
    （交由一次性 ``urllib`` 兜底），避免卸载/热重载瞬间在途线程重建无人回收的连接池；
    插件再次 ``on_load()`` 时调用 ``reopen_http_pool()`` 即可恢复复用。
    """
    global _HTTP_CLIENT, _HTTPX_INIT_FAILED
    if _httpx is None or _HTTP_POOL_CLOSED or _HTTPX_INIT_FAILED:
        return None
    cli = _HTTP_CLIENT
    if cli is not None:
        return cli
    with _HTTP_LOCK:
        if _HTTP_POOL_CLOSED or _HTTPX_INIT_FAILED:
            return None
        if _HTTP_CLIENT is None:
            try:
                _HTTP_CLIENT = _httpx.Client(
                    limits=_httpx.Limits(
                        max_connections=32,
                        max_keepalive_connections=20,
                        keepalive_expiry=60.0,
                    ),
                    follow_redirects=False,
                    trust_env=True,
                )
            except Exception as exc:
                _HTTPX_INIT_FAILED = True
                _LOG.warning(
                    "httpx 连接池初始化失败（常见原因：环境变量 NO_PROXY 含 [::1] 等不兼容项），"
                    "已自动降级使用标准库 urllib：%s",
                    exc,
                )
                return None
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
    global _HTTP_POOL_CLOSED, _HTTPX_INIT_FAILED
    with _HTTP_LOCK:
        _HTTP_POOL_CLOSED = False
        _HTTPX_INIT_FAILED = False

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
    "bilibili.com": "https://www.bilibili.com/",
    "hdslb.com": "https://www.bilibili.com/",
}


class HttpError(RuntimeError):
    def __init__(self, url: str, status: int, body: bytes = b"") -> None:
        self.url = url
        self.status = status
        self.body = body
        super().__init__(f"HTTP {status} for {url}")


def _validate_url(url: str) -> str:
    """强制校验 HTTPS 协议、端口、凭据与上游域名白名单，阻断 file://、内网地址及跨站开放重定向。"""
    raw = str(url or "").strip()
    parsed = urllib.parse.urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if scheme != "https" or not host:
        raise HttpError(raw, 403, b"disallowed url scheme")
    if parsed.username is not None or parsed.password is not None:
        raise HttpError(raw, 403, b"disallowed url userinfo")
    try:
        port = parsed.port
    except ValueError:
        raise HttpError(raw, 403, b"disallowed url port") from None
    if port not in (None, 443):
        raise HttpError(raw, 403, b"disallowed url port")
    if not any(host == sfx or host.endswith("." + sfx) for sfx in _ALLOWED_HOST_SUFFIXES):
        raise HttpError(raw, 403, b"disallowed host")
    return raw


def _referer_for(url: str) -> str:
    host = (urllib.parse.urlparse(url).hostname or "").strip().lower().rstrip(".")
    for key, ref in REFERERS.items():
        if host == key or host.endswith("." + key):
            return ref
    return "https://prts.wiki/"


def _decompress_bounded(raw: bytes, enc: str, max_out: int, url: str = "") -> bytes:
    """增量解压 gzip/deflate 并硬限输出字节数，防止压缩炸弹撑爆进程内存。"""
    wbits_candidates = (16 + zlib.MAX_WBITS,) if enc in ("gzip", "x-gzip") else (zlib.MAX_WBITS, -zlib.MAX_WBITS)
    last_exc: Optional[Exception] = None
    for wbits in wbits_candidates:
        try:
            decomp = zlib.decompressobj(wbits)
            out_parts = []
            total = 0
            pos = 0
            n = len(raw)
            while pos < n:
                chunk = raw[pos : pos + _CHUNK_SIZE]
                pos += _CHUNK_SIZE
                rem = max_out - total
                piece = decomp.decompress(chunk, rem + 1)
                total += len(piece)
                if total > max_out or decomp.unconsumed_tail:
                    raise HttpError(url, 413, b"decompressed response too large")
                if piece:
                    out_parts.append(piece)
            tail = decomp.flush(max(1, max_out - total + 1))
            total += len(tail)
            if total > max_out:
                raise HttpError(url, 413, b"decompressed response too large")
            if tail:
                out_parts.append(tail)
            if not decomp.eof and enc in ("gzip", "x-gzip", "deflate"):
                raise EOFError(f"truncated {enc} stream")
            return b"".join(out_parts)
        except HttpError:
            raise
        except (OSError, EOFError, zlib.error) as exc:
            last_exc = exc
            continue
    if enc in ("gzip", "x-gzip"):
        if raw.startswith(b"\x1f\x8b"):
            raise RuntimeError(f"gzip 响应流截断或损坏: {last_exc}") from last_exc
        return raw
    raise RuntimeError(f"deflate 响应流损坏: {last_exc}") from last_exc


def _read_resp_bounded(
    resp,
    *,
    max_bytes: int = _DEFAULT_MAX_BYTES,
    deadline: Optional[float] = None,
    url: str = "",
) -> bytes:
    cl_hdr = resp.headers.get("Content-Length") if hasattr(resp, "headers") else None
    if cl_hdr:
        try:
            if int(cl_hdr) > max_bytes:
                raise HttpError(url, 413, b"response content-length too large")
        except ValueError:
            pass
    chunks = []
    total = 0
    while True:
        if deadline is not None and time.monotonic() >= deadline:
            raise HttpError(url, 408, b"http request deadline exceeded")
        try:
            chunk = resp.read(_CHUNK_SIZE)
        except TypeError:
            # 兼容单测最小桩对象（无参 read()）
            chunk = resp.read()
            if len(chunk) > max_bytes:
                raise HttpError(url, 413, b"response body too large") from None
            return chunk
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HttpError(url, 413, b"response body too large")
        chunks.append(chunk)
    return b"".join(chunks)


def _decode(
    resp,
    *,
    max_bytes: int = _DEFAULT_MAX_BYTES,
    max_decompressed_bytes: int = _DEFAULT_MAX_DECOMPRESSED_BYTES,
    deadline: Optional[float] = None,
    url: str = "",
) -> bytes:
    raw = _read_resp_bounded(resp, max_bytes=max_bytes, deadline=deadline, url=url)
    enc_hdr = (resp.headers.get("Content-Encoding") if hasattr(resp, "headers") else "") or ""
    encs = [e.strip().lower() for e in enc_hdr.split(",") if e.strip()]
    for enc in reversed(encs):
        if enc in ("gzip", "x-gzip", "deflate"):
            raw = _decompress_bounded(raw, enc, max_decompressed_bytes, url=url)
    return raw


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """禁止 urllib 自动跟随重定向，交由上层逐跳校验 HTTPS 域名白名单。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_URLLIB_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _urlopen_fetch(
    url: str,
    body: Optional[bytes],
    hdrs: Dict[str, str],
    timeout: int,
    *,
    max_bytes: int = _DEFAULT_MAX_BYTES,
    max_decompressed_bytes: int = _DEFAULT_MAX_DECOMPRESSED_BYTES,
    deadline: Optional[float] = None,
) -> bytes:
    cur_url = _validate_url(url)
    cur_body = body
    cur_hdrs = dict(hdrs)
    for _hop in range(_MAX_REDIRECTS + 1):
        eff_timeout = float(timeout)
        if deadline is not None:
            rem = deadline - time.monotonic()
            if rem <= 0.2:
                raise HttpError(cur_url, 408, b"http request deadline exceeded")
            eff_timeout = max(1.0, min(eff_timeout, rem))
        req = urllib.request.Request(
            cur_url,
            data=cur_body,
            headers=cur_hdrs,
            method="POST" if cur_body else "GET",
        )
        try:
            with _URLLIB_OPENER.open(req, timeout=eff_timeout) as resp:
                return _decode(
                    resp,
                    max_bytes=max_bytes,
                    max_decompressed_bytes=max_decompressed_bytes,
                    deadline=deadline,
                    url=cur_url,
                )
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308):
                loc = exc.headers.get("Location") if exc.headers else None
                try:
                    exc.close()
                except Exception:
                    pass
                if not loc:
                    raise HttpError(cur_url, exc.code, b"missing redirect location") from None
                if _hop >= _MAX_REDIRECTS:
                    raise HttpError(cur_url, 310, b"too many redirects") from None
                cur_url = _validate_url(urllib.parse.urljoin(cur_url, loc))
                cur_hdrs["Referer"] = _referer_for(cur_url)
                if exc.code == 303 or (exc.code in (301, 302) and cur_body is not None):
                    cur_body = None
                    cur_hdrs.pop("Content-Type", None)
                continue
            raise
    raise HttpError(cur_url, 310, b"too many redirects")


def _httpx_fetch_once(
    client: Any,
    url: str,
    body: Optional[bytes],
    hdrs: Dict[str, str],
    eff_timeout: float,
    *,
    max_bytes: int,
    max_decompressed_bytes: int,
    deadline: Optional[float],
) -> Tuple[int, bytes]:
    """经 httpx 单次请求（支持手动逐跳重定向校验 + 流式字节上限与分块 deadline）。"""
    cur_url = _validate_url(url)
    cur_body = body
    cur_hdrs = dict(hdrs)
    use_stream = callable(getattr(client, "stream", None))
    for _hop in range(_MAX_REDIRECTS + 1):
        step_timeout = eff_timeout
        if deadline is not None:
            rem = deadline - time.monotonic()
            if rem <= 0.2:
                raise HttpError(cur_url, 408, b"http request deadline exceeded")
            step_timeout = max(1.0, min(step_timeout, rem))
        method = "POST" if cur_body else "GET"
        if use_stream:
            with client.stream(
                method,
                cur_url,
                content=cur_body,
                headers=cur_hdrs,
                timeout=step_timeout,
            ) as resp:
                status = int(resp.status_code)
                if status in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("Location") or resp.headers.get("location")
                    if not loc:
                        raise HttpError(cur_url, status, b"missing redirect location")
                    if _hop >= _MAX_REDIRECTS:
                        raise HttpError(cur_url, 310, b"too many redirects")
                    cur_url = _validate_url(urllib.parse.urljoin(cur_url, loc))
                    cur_hdrs["Referer"] = _referer_for(cur_url)
                    if status == 303 or (status in (301, 302) and cur_body is not None):
                        cur_body = None
                        cur_hdrs.pop("Content-Type", None)
                    continue
                if 300 <= status < 400:
                    raise HttpError(cur_url, status, b"unexpected redirect response")
                if status >= 400:
                    err_parts = []
                    got = 0
                    for chunk in resp.iter_bytes(chunk_size=2048):
                        err_parts.append(chunk[: max(0, 2000 - got)])
                        got += len(chunk)
                        if got >= 2000:
                            break
                    return status, b"".join(err_parts)[:2000]
                cl_hdr = resp.headers.get("Content-Length") or resp.headers.get("content-length")
                if cl_hdr:
                    try:
                        if int(cl_hdr) > max_bytes:
                            raise HttpError(cur_url, 413, b"response content-length too large")
                    except ValueError:
                        pass
                enc_hdr = (resp.headers.get("Content-Encoding") or resp.headers.get("content-encoding") or "").strip().lower()
                encs = [e.strip() for e in enc_hdr.split(",") if e.strip() and e.strip() != "identity"]
                if hasattr(resp, "iter_raw"):
                    if len(encs) <= 1 and (not encs or encs[0] in ("gzip", "x-gzip", "deflate")):
                        enc = encs[0] if encs else ""
                        raw_total = 0
                        out_total = 0
                        parts = []
                        decomp = (
                            zlib.decompressobj(16 + zlib.MAX_WBITS)
                            if enc in ("gzip", "x-gzip")
                            else (zlib.decompressobj(zlib.MAX_WBITS) if enc == "deflate" else None)
                        )
                        first_deflate_chunk = enc == "deflate"
                        for chunk in resp.iter_raw(chunk_size=_CHUNK_SIZE):
                            if deadline is not None and time.monotonic() >= deadline:
                                raise HttpError(cur_url, 408, b"http request deadline exceeded")
                            if not chunk:
                                continue
                            raw_total += len(chunk)
                            if raw_total > max_bytes:
                                raise HttpError(cur_url, 413, b"response body too large")
                            if decomp is None:
                                parts.append(chunk)
                            else:
                                rem_out = max_decompressed_bytes - out_total
                                try:
                                    piece = decomp.decompress(chunk, rem_out + 1)
                                except zlib.error:
                                    if first_deflate_chunk:
                                        decomp = zlib.decompressobj(-zlib.MAX_WBITS)
                                        piece = decomp.decompress(chunk, rem_out + 1)
                                    else:
                                        raise
                                first_deflate_chunk = False
                                out_total += len(piece)
                                if out_total > max_decompressed_bytes or decomp.unconsumed_tail:
                                    raise HttpError(cur_url, 413, b"decompressed response too large")
                                if piece:
                                    parts.append(piece)
                        if decomp is not None and raw_total > 0:
                            rem_out = max_decompressed_bytes - out_total
                            tail = decomp.flush(rem_out + 1)
                            out_total += len(tail)
                            if out_total > max_decompressed_bytes:
                                raise HttpError(cur_url, 413, b"decompressed response too large")
                            if tail:
                                parts.append(tail)
                            if not decomp.eof:
                                raise RuntimeError(f"truncated {enc} stream")
                        return status, b"".join(parts)
                    # 多层或非预期编码：先严格按线缆上限读 raw 字节，仅允许 <=2 层 gzip/deflate，拒绝未知编码
                    if len(encs) > 2 or any(e not in ("gzip", "x-gzip", "deflate") for e in encs):
                        raise HttpError(cur_url, 415, b"unsupported content-encoding")
                    raw_parts = []
                    raw_total = 0
                    for chunk in resp.iter_raw(chunk_size=_CHUNK_SIZE):
                        if deadline is not None and time.monotonic() >= deadline:
                            raise HttpError(cur_url, 408, b"http request deadline exceeded")
                        raw_total += len(chunk)
                        if raw_total > max_bytes:
                            raise HttpError(cur_url, 413, b"response body too large")
                        raw_parts.append(chunk)
                    raw_data = b"".join(raw_parts)
                    for e in reversed(encs):
                        raw_data = _decompress_bounded(raw_data, e, max_decompressed_bytes, url=cur_url)
                    return status, raw_data
                limit = max_decompressed_bytes if encs else max_bytes
                parts = []
                total = 0
                for chunk in resp.iter_bytes(chunk_size=_CHUNK_SIZE):
                    if deadline is not None and time.monotonic() >= deadline:
                        raise HttpError(cur_url, 408, b"http request deadline exceeded")
                    total += len(chunk)
                    if total > limit:
                        raise HttpError(cur_url, 413, b"response body too large")
                    parts.append(chunk)
                return status, b"".join(parts)
        else:
            # 兼容仅实现 .request() 的单测 mock 客户端
            resp = client.request(
                method,
                cur_url,
                content=cur_body,
                headers=cur_hdrs,
                timeout=step_timeout,
            )
            status = int(resp.status_code)
            if status in (301, 302, 303, 307, 308):
                loc = (getattr(resp, "headers", None) or {}).get("Location") or (
                    getattr(resp, "headers", None) or {}
                ).get("location")
                if not loc:
                    raise HttpError(cur_url, status, b"missing redirect location")
                if _hop >= _MAX_REDIRECTS:
                    raise HttpError(cur_url, 310, b"too many redirects")
                cur_url = _validate_url(urllib.parse.urljoin(cur_url, loc))
                cur_hdrs["Referer"] = _referer_for(cur_url)
                if status == 303 or (status in (301, 302) and cur_body is not None):
                    cur_body = None
                    cur_hdrs.pop("Content-Type", None)
                continue
            raw_content = resp.content
            if status >= 400:
                return status, raw_content[:2000]
            if len(raw_content) > max(max_bytes, max_decompressed_bytes):
                raise HttpError(cur_url, 413, b"response body too large")
            return status, raw_content
    raise HttpError(cur_url, 310, b"too many redirects")


def fetch(
    url: str,
    params: Optional[Dict[str, Any]] = None,
    data: Optional[Any] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: int = 18,
    retries: int = 2,
    backoff: float = 1.0,
    deadline: Optional[float] = None,
    max_bytes: int = _DEFAULT_MAX_BYTES,
    max_decompressed_bytes: int = _DEFAULT_MAX_DECOMPRESSED_BYTES,
) -> bytes:
    """GET/POST 原始字节。``data`` 非空时用 POST（JSON body）。

    参数说明：
    - ``retries``：总尝试次数（最小 1；``retries=1`` 表示仅尝试 1 次不重试，``retries=2`` 表示最多重试 1 次）。
    - ``deadline``：单调时钟（``time.monotonic()``）总截止时间。
    - ``max_bytes`` / ``max_decompressed_bytes``：线缆响应体与解压后字节上限，超限抛 ``HttpError(413)``。
    """
    url = _validate_url(url)
    url, _frag = urllib.parse.urldefrag(url)
    if params:
        sep = "&" if urllib.parse.urlparse(url).query else "?"
        url = url + sep + urllib.parse.urlencode(params, safe=":/")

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
                    status, content = _httpx_fetch_once(
                        client,
                        url,
                        body,
                        hdrs,
                        eff_timeout,
                        max_bytes=max_bytes,
                        max_decompressed_bytes=max_decompressed_bytes,
                        deadline=deadline,
                    )
                except HttpError:
                    raise
                except Exception as rerr:
                    # 卸载/热重载并发关闭连接池时，httpx 可能抛 RuntimeError / CloseError / RemoteProtocolError / OSError；
                    # 仅在连接池确实已关闭时回落单次 urllib 兜底，普通网络错误照常走外层重试。
                    err_name = type(rerr).__name__.lower()
                    if (
                        _HTTP_POOL_CLOSED
                        or getattr(client, "is_closed", False)
                        or "client has been closed" in str(rerr).lower()
                        or "closeerror" in err_name
                    ):
                        return _urlopen_fetch(
                            url,
                            body,
                            hdrs,
                            max(1, int(eff_timeout)),
                            max_bytes=max_bytes,
                            max_decompressed_bytes=max_decompressed_bytes,
                            deadline=deadline,
                        )
                    raise
                if 300 <= status < 400:
                    raise HttpError(url, status, content[:2000])
                if status >= 400:
                    payload = content[:2000]
                    if status in (429, 500, 502, 503, 504) and attempt < retries - 1:
                        last = HttpError(url, status, payload)
                        sleep_s = backoff * (attempt + 1)
                        if deadline is not None and deadline - time.monotonic() <= sleep_s + 0.5:
                            break
                        time.sleep(sleep_s)
                        continue
                    raise HttpError(url, status, payload)
                return content
            return _urlopen_fetch(
                url,
                body,
                hdrs,
                max(1, int(eff_timeout)),
                max_bytes=max_bytes,
                max_decompressed_bytes=max_decompressed_bytes,
                deadline=deadline,
            )
        except HttpError:
            raise
        except urllib.error.HTTPError as exc:
            payload = b""
            code = exc.code
            try:
                payload = exc.read(2000)
            except Exception:
                pass
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
            if code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                last = HttpError(url, code, payload)
                sleep_s = backoff * (attempt + 1)
                if deadline is not None and deadline - time.monotonic() <= sleep_s + 0.5:
                    break
                time.sleep(sleep_s)
                continue
            raise HttpError(url, code, payload) from None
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
    raise HttpError(url, 408, b"http request deadline exceeded")


def fetch_json(url: str, **kwargs: Any) -> Any:
    kwargs.setdefault("max_bytes", 12 * 1024 * 1024)
    kwargs.setdefault("max_decompressed_bytes", 24 * 1024 * 1024)
    raw = fetch(url, **kwargs)
    text = raw.decode("utf-8", errors="replace")
    return json.loads(text)


def open_image(raw: bytes):
    from PIL import Image

    return Image.open(io.BytesIO(raw))


def atomic_replace(src: str | os.PathLike, dst: str | os.PathLike) -> None:
    """带 Windows 短退避重试的原子替换（应对杀软/并发读瞬时 WinError 5/32 锁占用）。"""
    delays = (0.01, 0.03, 0.08, 0.15)
    for idx in range(len(delays) + 1):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            winerr = getattr(exc, "winerror", None)
            retryable = isinstance(exc, PermissionError) or winerr in (5, 32)
            if not retryable or idx >= len(delays):
                raise
            time.sleep(delays[idx])


def atomic_write_text(path: str | os.PathLike, text: str) -> None:
    """写临时文件后原子替换，避免并发/崩溃留下半截缓存 JSON。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    nonce = f"{os.getpid()}.{threading.get_ident()}.{time.time_ns()}.{os.urandom(3).hex()}"
    tmp = p.with_name(p.name + f".tmp.{nonce}")
    try:
        tmp.write_text(text, encoding="utf-8")
        atomic_replace(tmp, p)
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
