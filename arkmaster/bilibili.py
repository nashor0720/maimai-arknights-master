"""B 站公开投稿抓取与「摆完挂机」攻略筛选引擎。

采用无需登录 Cookie、无需 WBI 签名的公开 ``x/v2/medialist/resource/list`` 接口，
单次请求即可获得 UP 主最新视频的标题、BV 号、高清封面、UP 主头像、时长、分 P、
发布时间、简介与互动数据。所有网络访问严格走 ``arkmaster.net``（HTTPS 白名单、
有界流式读取、重试与代理兼容）。
"""

from __future__ import annotations

import hashlib
import io
import logging
import math
import os
import re
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from PIL import Image

from . import net
from .assets import _decode_image_bounded

_LOG = logging.getLogger(__name__)
CN_TZ = timezone(timedelta(hours=8))

MEDIALIST_API = "https://api.bilibili.com/x/v2/medialist/resource/list"

DEFAULT_INCLUDE_KEYWORDS: Tuple[str, ...] = ("摆完挂机",)
DEFAULT_EXCLUDE_KEYWORDS: Tuple[str, ...] = (
    "终末地",
    "直播回放",
    "录播",
    "原神",
    "星穹铁道",
    "绝区零",
    "鸣潮",
)

_SPACE_URL_RE = re.compile(
    r"(?:space\.bilibili\.com/|m\.bilibili\.com/space/)(\d{1,13})(?!\d)",
    re.I,
)
_UID_PREFIX_RE = re.compile(r"(?:^|\b)(?:uid|mid)\s*[:=：]?\s*(\d{1,13})(?!\d)", re.I)
_LEADING_DIGITS_RE = re.compile(r"^(\d{1,13})(?:\s+.*)?$")
_BVID_RE = re.compile(r"^BV[0-9A-Za-z]{10}$")
_CACHE_IMG_RE = re.compile(r"^[0-9a-f]{40}\.img$")
_URL_STRIP_RE = re.compile(r"https?://\S+", re.I)
_INTRO_NOISE_HINTS = tuple(
    s.casefold()
    for s in (
        "商务合作",
        "合作联系",
        "恰饭",
        "粉丝群",
        "交流群",
        "水友群",
        "一键三连",
        "求三连",
        "点赞投币",
        "求关注",
        "直播间",
        "微博",
        "动态抽奖",
        "爱发电",
        "充电鸣谢",
        "bgm",
    )
)

_RISK_CODES = frozenset({-352, -412, -509, -799})
_MAX_MEM_UPS = 64


class BiliError(RuntimeError):
    """B 站接口抓取或风控异常。"""

    def __init__(self, message: str, *, code: int = 0, retry_after: float = 0.0) -> None:
        self.code = code
        self.retry_after = retry_after
        super().__init__(message)


def _normalize_https(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    if raw.startswith("//"):
        raw = "https:" + raw
    elif raw.startswith("http://"):
        raw = "https://" + raw[len("http://"):]
    if not raw.startswith("https://"):
        return ""
    return raw


_MAX_SAFE_COUNT = 1_000_000_000_000_000_000  # 1e18
_MAX_SAFE_DURATION = 1_000_000_000_000  # 1e12 秒
_CQ_TAG_RE = re.compile(r"\[\s*CQ\s*:", re.I)
_HTML_BRACKET_L_RE = re.compile(r"&#(?:91|x0*5b);", re.I)
_HTML_BRACKET_R_RE = re.compile(r"&#(?:93|x0*5d);", re.I)
_CTRL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_CAPTION_WS_RE = re.compile(r"[\r\n\t]+")


def _sanitize_caption_text(val: Any, *, max_len: int = 120) -> str:
    """清洗外站（B 站标题/作者/标签）文本：中和 OneBot CQ 码与实体转义、去控制符与换行并限长。"""
    s = str(val or "")
    s = _CTRL_CHARS_RE.sub("", s)
    s = _CAPTION_WS_RE.sub(" ", s)
    s = _HTML_BRACKET_L_RE.sub("［", s)
    s = _HTML_BRACKET_R_RE.sub("］", s)
    s = _CQ_TAG_RE.sub("［CQ:", s)
    s = re.sub(r"\s{2,}", " ", s).strip()
    if max_len > 1 and len(s) > max_len:
        s = s[: max_len - 1].rstrip() + "…"
    return s


def _safe_nonneg_int(val: Any, cap: int) -> int:
    if val is None or isinstance(val, bool):
        return 0
    if isinstance(val, int):
        return max(0, min(cap, val))
    try:
        num = float(val)
    except (TypeError, ValueError, OverflowError):
        return 0
    if not math.isfinite(num) or num <= 0:
        return 0
    if num >= float(cap):
        return cap
    return int(num)


def format_duration(seconds: int) -> str:
    sec = _safe_nonneg_int(seconds, _MAX_SAFE_DURATION)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def format_count(n: int) -> str:
    val = _safe_nonneg_int(n, _MAX_SAFE_COUNT)
    if val >= 100_000_000:
        return f"{val / 100_000_000:.1f}亿"
    if val >= 10_000:
        return f"{val / 10_000:.1f}万"
    return str(val)


def format_pubtime(ts: int, *, with_year: bool = False) -> str:
    try:
        ival = int(ts or 0)
    except (TypeError, ValueError, OverflowError):
        return "时间未知"
    if ival <= 0 or ival > 4_102_444_800:  # 2100-01-01 上限，防止毫秒时间戳在 Windows 抛 OSError
        return "时间未知"
    try:
        dt = datetime.fromtimestamp(ival, CN_TZ)
        return dt.strftime("%Y-%m-%d %H:%M" if with_year else "%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return "时间未知"


def parse_up_entry(raw: Any) -> Optional[int]:
    """解析单条 UP 主配置项为整数 UID。

    支持：
    - 纯数字 UID：``31009079``
    - 带备注：``31009079 # 萧然Q`` 或 ``31009079 萧然Q``
    - 带前缀：``UID:31009079`` / ``mid=31009079``
    - 个人空间链接：``https://space.bilibili.com/31009079/video``
    """
    text = str(raw or "").strip()
    if not text:
        return None
    # 仅截断 # 后备注（保留 https://）
    head = text.split("#", 1)[0].strip()
    if not head:
        return None
    m = _SPACE_URL_RE.search(head) or _UID_PREFIX_RE.search(head) or _LEADING_DIGITS_RE.match(head)
    if not m:
        return None
    try:
        mid = int(m.group(1))
    except (TypeError, ValueError):
        return None
    if mid <= 0 or mid > 9_999_999_999_999:
        return None
    return mid


def parse_up_list(entries: Sequence[Any]) -> List[int]:
    """解析并去重 UP 主 UID 列表，保持原顺序。"""
    out: List[int] = []
    seen = set()
    for item in entries or ():
        mid = parse_up_entry(item)
        if mid is not None and mid not in seen:
            seen.add(mid)
            out.append(mid)
    return out


@dataclass
class BiliVideo:
    """B 站投稿视频元数据。"""

    bvid: str
    aid: int = 0
    mid: int = 0
    author: str = ""
    author_face: str = ""
    title: str = ""
    intro: str = ""
    cover: str = ""
    duration: int = 0
    pubtime: int = 0
    pages: int = 1
    page_titles: List[str] = field(default_factory=list)
    play: int = 0
    like: int = 0
    coin: int = 0
    fav: int = 0
    view_text: str = ""

    @property
    def url(self) -> str:
        return f"https://www.bilibili.com/video/{self.bvid}" if _BVID_RE.match(self.bvid or "") else ""

    @property
    def duration_text(self) -> str:
        return format_duration(self.duration)

    @property
    def pubtime_text(self) -> str:
        return format_pubtime(self.pubtime)

    @property
    def play_text(self) -> str:
        if self.view_text:
            return self.view_text
        return format_count(self.play) if self.play > 0 else ""


def parse_medialist_videos(payload: Dict[str, Any], *, fallback_mid: int = 0) -> List[BiliVideo]:
    """解析 ``x/v2/medialist/resource/list`` 响应为 :class:`BiliVideo` 列表。"""
    if not isinstance(payload, dict):
        return []
    data = payload.get("data")
    if not isinstance(data, dict):
        return []
    raw_list = data.get("media_list")
    if not isinstance(raw_list, list):
        return []
    out: List[BiliVideo] = []
    for row in raw_list:
        if not isinstance(row, dict):
            continue
        bvid = str(row.get("bv_id") or row.get("bvid") or "").strip()
        title = str(row.get("title") or "").strip()
        if not _BVID_RE.match(bvid) or not title:
            continue
        upper = row.get("upper") if isinstance(row.get("upper"), dict) else {}
        cnt = row.get("cnt_info") if isinstance(row.get("cnt_info"), dict) else {}
        raw_pages = row.get("pages") if isinstance(row.get("pages"), list) else []
        page_titles: List[str] = []
        for pg in raw_pages[:12]:
            if isinstance(pg, dict):
                pt = str(pg.get("title") or "").strip()
                if pt:
                    page_titles.append(pt)
        try:
            page_num = max(1, int(row.get("page") or len(raw_pages) or 1))
        except (TypeError, ValueError):
            page_num = max(1, len(raw_pages))

        def _int(val: Any) -> int:
            try:
                return int(val or 0)
            except (TypeError, ValueError):
                return 0

        raw_pub = _int(row.get("pubtime"))
        pubtime = raw_pub if 0 < raw_pub <= 4_102_444_800 else 0

        out.append(
            BiliVideo(
                bvid=bvid,
                aid=_int(row.get("id")),
                mid=_int(upper.get("mid")) or int(fallback_mid or 0),
                author=str(upper.get("name") or "").strip(),
                author_face=_normalize_https(str(upper.get("face") or "")),
                title=title,
                intro=str(row.get("intro") or "").strip(),
                cover=_normalize_https(str(row.get("cover") or "")),
                duration=max(0, _int(row.get("duration"))),
                pubtime=pubtime,
                pages=page_num,
                page_titles=page_titles,
                play=max(0, _int(cnt.get("play"))),
                like=max(0, _int(cnt.get("thumb_up"))),
                coin=max(0, _int(cnt.get("coin"))),
                fav=max(0, _int(cnt.get("collect"))),
                view_text=str(cnt.get("view_text_1") or "").strip(),
            )
        )
    out.sort(key=lambda v: v.pubtime, reverse=True)
    return out


def match_guide_video(
    video: BiliVideo,
    *,
    include_keywords: Sequence[str] = DEFAULT_INCLUDE_KEYWORDS,
    exclude_keywords: Sequence[str] = DEFAULT_EXCLUDE_KEYWORDS,
    min_pubtime: Optional[float] = None,
    max_pubtime: Optional[float] = None,
) -> bool:
    """判断单条视频是否命中包含词、避开排除词并落在目标发布时间窗内。"""
    title_low = (video.title or "").strip().casefold()
    if not title_low:
        return False
    inc = [str(k).strip().casefold() for k in (include_keywords or ()) if str(k).strip()]
    if not inc:
        return False
    if not any(kw in title_low for kw in inc):
        return False
    exc = [str(k).strip().casefold() for k in (exclude_keywords or ()) if str(k).strip()]
    if any(bad in title_low for bad in exc):
        return False
    if min_pubtime is not None and video.pubtime < float(min_pubtime):
        return False
    if max_pubtime is not None and video.pubtime > float(max_pubtime):
        return False
    return True


def extract_intro_highlights(intro: str, max_lines: int = 4) -> List[str]:
    """从视频简介抽取最多 ``max_lines`` 行高价值攻略/配队摘录，过滤空行与引流噪声。"""
    if not intro or max_lines <= 0:
        return []
    lines: List[str] = []
    seen = set()
    for raw in str(intro).splitlines():
        line = _URL_STRIP_RE.sub("", raw).strip(" \t\r\u3000")
        if not line or len(line) < 3:
            continue
        low = line.casefold()
        if any(noise in low for noise in _INTRO_NOISE_HINTS):
            continue
        # 跳过纯符号分隔线
        if all(ch in "-=_=*~·•—─━│|#/\\" for ch in line):
            continue
        norm = line.casefold()
        if norm in seen:
            continue
        seen.add(norm)
        lines.append(line)
        if len(lines) >= max_lines:
            break
    return lines


def format_guide_caption(
    video: BiliVideo,
    *,
    event_label: str = "",
    extra_videos: Sequence[BiliVideo] = (),
) -> str:
    """生成紧随卡片图发送的简洁固定文案（含可点击 B 站直达链接，已清洗外站 CQ 注入）。"""
    bvid_clean = _sanitize_caption_text(video.bvid, max_len=32)
    title = _sanitize_caption_text(video.title, max_len=120) or bvid_clean
    author = _sanitize_caption_text(video.author, max_len=48)
    label_clean = _sanitize_caption_text(event_label, max_len=80)
    meta_parts: List[str] = []
    if author:
        meta_parts.append(f"UP：{author}")
    dur_val = _safe_nonneg_int(video.duration, _MAX_SAFE_DURATION)
    pages_val = _safe_nonneg_int(video.pages, 9999)
    if dur_val > 0:
        dur = format_duration(dur_val) + (f" · 共{pages_val}P" if pages_val > 1 else "")
        meta_parts.append(f"时长：{dur}")
    if label_clean:
        meta_parts.append(f"关联：{label_clean}")
    lines = [f"【摆完挂机攻略】{title}"]
    if meta_parts:
        lines.append("｜".join(meta_parts))
    url_clean = _sanitize_caption_text(video.url, max_len=200)
    if url_clean:
        lines.append(url_clean)
    extras = [v for v in (extra_videos or ()) if v.bvid and v.bvid != video.bvid][:3]
    if extras:
        lines.append("")
        lines.append("其他近期攻略：")
        for ev in extras:
            ev_author = _sanitize_caption_text(ev.author, max_len=40)
            ev_title = _sanitize_caption_text(ev.title, max_len=90)
            ev_bvid = _sanitize_caption_text(ev.bvid, max_len=32)
            who = f"[{ev_author}] " if ev_author else ""
            lines.append(f"· {who}{ev_title} ({ev_bvid})")
    return "\n".join(lines)


class BilibiliClient:
    """免登录 B 站 UP 主投稿抓取与封面/头像本地缓存客户端。"""

    def __init__(self, cache_dir: Optional[str] = None, *, mem_ttl: float = 60.0) -> None:
        self.cache_dir = os.fspath(cache_dir) if cache_dir else None
        if self.cache_dir:
            os.makedirs(self.cache_dir, exist_ok=True)
        self.mem_ttl = max(10.0, float(mem_ttl))
        self._lock = threading.Lock()
        self._pace_lock = threading.Lock()
        self._mem_cache: Dict[int, Tuple[float, List[BiliVideo]]] = {}
        self._last_req_ts: float = 0.0
        self._backoff_until: float = 0.0
        self._fail_streak: int = 0

    def _pace(self, min_gap: float = 0.85) -> None:
        """多 UP 串行抓取时的礼貌节拍，避免突发并发触发 B 站风控。"""
        with self._pace_lock:
            now = time.monotonic()
            wait = min_gap - (now - self._last_req_ts)
            if wait > 0:
                time.sleep(wait)
            self._last_req_ts = time.monotonic()

    def _record_risk(self, code: int) -> float:
        with self._lock:
            self._fail_streak = min(6, self._fail_streak + 1)
            delay = min(1800.0, 60.0 * (2 ** (self._fail_streak - 1)))
            self._backoff_until = time.monotonic() + delay
            return delay

    def _record_ok(self) -> None:
        with self._lock:
            self._fail_streak = 0
            self._backoff_until = 0.0

    def backoff_remaining(self) -> float:
        with self._lock:
            return max(0.0, self._backoff_until - time.monotonic())

    def user_videos(
        self,
        mid: int,
        *,
        count: int = 15,
        refresh: bool = False,
    ) -> List[BiliVideo]:
        """拉取指定 UP 主的最新投稿列表（按发布时间降序）。"""
        uid = int(mid)
        if uid <= 0:
            return []
        ps = max(1, min(20, int(count)))
        now_mono = time.monotonic()
        if not refresh:
            with self._lock:
                hit = self._mem_cache.get(uid)
                if hit is not None and now_mono - hit[0] < self.mem_ttl:
                    return list(hit[1][:ps])

        rem = self.backoff_remaining()
        if rem > 0:
            # 退避期间优先回退短缓存，避免无谓触发更长封禁
            with self._lock:
                stale = self._mem_cache.get(uid)
            if stale is not None and not refresh:
                return list(stale[1][:ps])
            raise BiliError(f"B站接口风控退避中（剩余 {int(rem)} 秒）", code=-412, retry_after=rem)

        # 统一按 API 单页上限 20 条拉取并缓存，避免先查 count=3 截断后续 count=15 的查询
        qs = urllib.parse.urlencode({
            "type": 1,
            "biz_id": uid,
            "ps": 20,
            "mobi_app": "web",
        })
        url = f"{MEDIALIST_API}?{qs}"
        self._pace()
        try:
            payload = net.fetch_json(
                url,
                timeout=12.0,
                retries=1,
                deadline=time.monotonic() + 15.0,
                headers={"Referer": f"https://space.bilibili.com/{uid}/video"},
            )
        except net.HttpError as exc:
            if exc.status in (412, 429):
                delay = self._record_risk(exc.status)
                raise BiliError(
                    f"B站返回 HTTP {exc.status}，已自动退避 {int(delay)} 秒",
                    code=exc.status,
                    retry_after=delay,
                ) from exc
            raise BiliError(f"B站请求失败（HTTP {exc.status}）", code=exc.status) from exc
        except Exception as exc:
            raise BiliError(f"B站请求异常：{exc}") from exc

        if not isinstance(payload, dict):
            raise BiliError("B站接口返回格式异常")
        try:
            code = int(payload.get("code") or 0)
        except (TypeError, ValueError) as exc:
            raise BiliError("B站接口返回非数字状态码") from exc
        if code != 0:
            msg = str(payload.get("message") or payload.get("msg") or f"code={code}")
            if code in _RISK_CODES:
                delay = self._record_risk(code)
                raise BiliError(
                    f"B站接口触发风控（{code}：{msg}），已退避 {int(delay)} 秒",
                    code=code,
                    retry_after=delay,
                )
            raise BiliError(f"B站接口报错（{code}：{msg}）", code=code)

        self._record_ok()
        videos = parse_medialist_videos(payload, fallback_mid=uid)
        with self._lock:
            self._mem_cache[uid] = (time.monotonic(), videos)
            if len(self._mem_cache) > _MAX_MEM_UPS:
                oldest = sorted(self._mem_cache.items(), key=lambda kv: kv[1][0])[: len(self._mem_cache) - _MAX_MEM_UPS]
                for k, _ in oldest:
                    self._mem_cache.pop(k, None)
        return list(videos[:ps])

    def _img_cache_path(self, url: str) -> Optional[str]:
        if not self.cache_dir or not url:
            return None
        digest = hashlib.sha1(url.encode("utf-8"), usedforsecurity=False).hexdigest()
        return os.path.join(self.cache_dir, digest[:2], digest + ".img")

    def fetch_image(self, url: str, *, timeout: float = 8.0, max_bytes: int = 8 * 1024 * 1024) -> Optional[Image.Image]:
        """下载并安全解码 B 站封面图或 UP 主头像（带磁盘缓存，失败静默返回 None）。"""
        safe_url = _normalize_https(url)
        if not safe_url:
            return None
        path = self._img_cache_path(safe_url)
        if path and os.path.exists(path):
            try:
                img = _decode_image_bounded(path, "RGBA")
                try:
                    os.utime(path, None)
                except OSError:
                    pass
                return img
            except (OSError, ValueError, SyntaxError) as exc:
                if not isinstance(exc, PermissionError):
                    try:
                        os.remove(path)
                    except OSError:
                        pass
            except Exception:
                pass
        try:
            raw = net.fetch(
                safe_url,
                timeout=timeout,
                retries=1,
                deadline=time.monotonic() + max(2.0, float(timeout)),
                headers={"Referer": "https://www.bilibili.com/"},
                max_bytes=max_bytes,
                max_decompressed_bytes=max_bytes,
            )
            img = _decode_image_bounded(io.BytesIO(raw), "RGBA")
        except Exception as exc:
            _LOG.debug("B站图片拉取/解码失败（%s）：%s", safe_url, exc)
            return None
        if path:
            tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(tmp, "wb") as fh:
                    fh.write(raw)
                net.atomic_replace(tmp, path)
            except OSError:
                pass
            finally:
                try:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                except OSError:
                    pass
        return img

    def prune_cache(self, max_age_days: int = 30, max_mb: int = 50) -> Dict[str, int]:
        """清理过期的 B 站封面与头像缓存，禁止跟随符号链接越界删除，并按容量上限 LRU 淘汰。"""
        if not self.cache_dir or not os.path.isdir(self.cache_dir) or os.path.islink(self.cache_dir):
            return {"removed_files": 0, "freed_bytes": 0}
        real_root = os.path.normcase(os.path.realpath(self.cache_dir))
        now = time.time()
        cutoff = now - max(1, int(max_age_days)) * 86400
        tmp_cutoff = now - 3600
        max_bytes = max(8, int(max_mb)) * 1024 * 1024
        removed = 0
        freed = 0
        survivors: List[Tuple[float, int, str]] = []

        def _within_root(p: str) -> bool:
            try:
                rp = os.path.normcase(os.path.realpath(p))
                return os.path.commonpath([real_root, rp]) == real_root
            except ValueError:
                return False

        def _scan_dir(dpath: str, depth: int = 0) -> None:
            nonlocal removed, freed
            if depth > 2 or not _within_root(dpath):
                return
            try:
                entries = list(os.scandir(dpath))
            except OSError:
                return
            for entry in entries:
                try:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if depth == 0 and len(entry.name) == 2 and all(c in "0123456789abcdef" for c in entry.name):
                            _scan_dir(entry.path, depth + 1)
                        continue
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    name = entry.name
                    is_tmp = ".tmp." in name
                    is_cache = bool(_CACHE_IMG_RE.match(name))
                    if not is_tmp and not is_cache:
                        continue
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if is_tmp:
                    if st.st_mtime < tmp_cutoff:
                        try:
                            os.remove(entry.path)
                            removed += 1
                            freed += st.st_size
                        except OSError:
                            pass
                    continue
                if st.st_mtime < cutoff:
                    try:
                        os.remove(entry.path)
                        removed += 1
                        freed += st.st_size
                    except OSError:
                        pass
                    continue
                survivors.append((st.st_mtime, st.st_size, entry.path))

        _scan_dir(self.cache_dir, 0)
        total_bytes = sum(row[1] for row in survivors)
        if total_bytes > max_bytes:
            target = int(max_bytes * 0.85)
            survivors.sort(key=lambda row: row[0])
            for _mt, size, fpath in survivors:
                if total_bytes <= target:
                    break
                if os.path.islink(fpath) or not _within_root(fpath):
                    continue
                try:
                    os.remove(fpath)
                    removed += 1
                    freed += size
                    total_bytes -= size
                except OSError:
                    pass
        return {"removed_files": removed, "freed_bytes": freed}
