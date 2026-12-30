"""共用工具：路徑、設定、.env 讀取、HTTP、文字正規化。只用 Python 標準函式庫（YAML 除外）。"""
from __future__ import annotations

import hashlib
import html
import json
import os
import re
import sys
import unicodedata
import urllib.error
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TAIPEI = timezone(timedelta(hours=8))

DATA = ROOT / "data"
STAGING = ROOT / "staging"
REJECTED = ROOT / "rejected"
PUBLISHED = ROOT / "published"


def now_taipei() -> datetime:
    return datetime.now(TAIPEI)


def iso_now() -> str:
    return now_taipei().isoformat(timespec="seconds")


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def load_env() -> dict:
    """讀取專案根目錄的 .env（若存在）。已存在的環境變數優先。不會印出任何值。"""
    env = {}
    path = ROOT / ".env"
    if path.exists():
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[len("export "):]
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            env[k] = v
    for k, v in os.environ.items():
        if k in env or k.startswith(("LLM_", "OPENAI_", "OLLAMA_", "SUPABASE_", "DEPLOY_", "PUBLISH_", "TARGET_")):
            env[k] = v
    return env


def blog_tools_dir() -> Path | None:
    """TARGET_SITE_DIR 底下的 tools/news/；未設定目標網站時回傳 None。"""
    target = (load_env().get("TARGET_SITE_DIR") or "").strip()
    if not target:
        return None
    base = Path(target).expanduser()
    if not base.is_absolute():
        base = ROOT / base
    return base / "tools" / "news"


def read_blog_config(path: Path, key: str) -> dict:
    """讀取部落格的共用設定。檔案存在但格式錯誤時直接報錯，避免默默使用舊設定。"""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        raise ValueError(f"無法讀取部落格設定 {path}：{e}") from e
    if not isinstance(data, dict) or not isinstance(data.get(key), dict):
        raise ValueError(f"部落格設定 {path} 必須包含 {key} 物件")
    return data[key]


def load_config() -> dict:
    """優先使用目標部落格的來源清單與 QA 規則，個別缺少時退回本專案的設定。"""
    with open(ROOT / "config" / "pipeline.json", encoding="utf-8") as f:
        cfg = json.load(f)
    tools = blog_tools_dir()
    if tools is not None:
        for filename, key in (("sources.json", "sources"), ("qa.json", "qa")):
            path = tools / filename
            if path.exists():
                cfg[key] = read_blog_config(path, key)
    return cfg


def read_json(path: Path, default=None):
    if not path.exists():
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.write("\n")
    tmp.replace(path)


def http_get(url: str, timeout: int = 20, user_agent: str = "news-pipeline", headers: dict | None = None) -> tuple[bytes, str]:
    h = {"User-Agent": user_agent, "Accept": "*/*", "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        enc = (resp.headers.get("Content-Encoding") or "").lower()
        if enc == "gzip" or raw[:2] == b"\x1f\x8b":
            import gzip
            raw = gzip.decompress(raw)
        elif enc == "deflate":
            import zlib
            raw = zlib.decompress(raw)
        elif enc == "br":
            try:
                import brotli  # 選用
                raw = brotli.decompress(raw)
            except Exception:
                pass
        if raw.startswith(b"\xef\xbb\xbf"):
            raw = raw[3:]
        return raw, resp.geturl()


def http_post(url: str, data: bytes, headers: dict, timeout: int = 30) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


_TAG_RE = re.compile(r"<[^>]+>")


def strip_html(s: str) -> str:
    if not s:
        return ""
    s = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", s)
    s = _TAG_RE.sub(" ", s)
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


_PUBLISHER_SUFFIX = re.compile(r"\s+[-|｜–—]\s+[^-|｜–—]{1,40}$")


def split_publisher(title: str) -> tuple[str, str | None]:
    """Google 新聞標題常是「標題 - 媒體名」，拆出媒體名。"""
    m = _PUBLISHER_SUFFIX.search(title or "")
    if m:
        return title[: m.start()].strip(), m.group(0).strip(" -|｜–—").strip()
    return (title or "").strip(), None


def normalize_title(title: str) -> str:
    t, _ = split_publisher(html.unescape(title or ""))
    t = unicodedata.normalize("NFKC", t).lower()
    t = re.sub(r"[^\w\u3400-\u9fff]+", "", t)
    return t


def _bigrams(s: str) -> set:
    if len(s) < 2:
        return {s} if s else set()
    return {s[i : i + 2] for i in range(len(s) - 1)}


def title_similarity(a: str, b: str) -> float:
    """字元 bigram Dice 係數，中英文標題都適用。輸入應為 normalize_title 後的字串。"""
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    A, B = _bigrams(a), _bigrams(b)
    if not A or not B:
        return 0.0
    dice = 2 * len(A & B) / (len(A) + len(B))
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    if len(short) >= 8 and short in long_:
        dice = max(dice, 0.8 * len(short) / len(long_) + 0.2)
    return dice


_TRACKING = re.compile(r"^(utm_|fbclid|gclid|mc_|ref$|ref_src$|oc$)")


def canonical_url(url: str) -> str:
    if not url:
        return ""
    try:
        from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

        p = urlsplit(url.strip())
        host = p.netloc.lower()
        if host.startswith("www."):
            host = host[4:]
        if host in ("twitter.com", "mobile.twitter.com", "mobile.x.com"):
            host = "x.com"
        q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if not _TRACKING.match(k)]
        path = p.path.rstrip("/") or "/"
        return urlunsplit((p.scheme.lower() or "https", host, path, urlencode(q), ""))
    except Exception:
        return url.strip()


def short_hash(s: str, n: int = 8) -> str:
    return hashlib.sha1(s.encode("utf-8")).hexdigest()[:n]


def parse_date(s: str | None) -> datetime | None:
    if not s:
        return None
    s = s.strip()
    try:
        from email.utils import parsedate_to_datetime

        d = parsedate_to_datetime(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d
    except Exception:
        pass
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d
    except Exception:
        return None


def slugify_ascii(text: str, max_words: int = 6) -> str:
    t = unicodedata.normalize("NFKD", text or "")
    words = re.findall(r"[A-Za-z][A-Za-z0-9]*|\d+[A-Za-z]*", t)
    stop = {"the", "a", "an", "of", "to", "in", "on", "for", "and", "or", "is", "with", "at", "by", "from", "as", "it", "its", "new"}
    picked = [w.lower() for w in words if w.lower() not in stop][:max_words]
    return "-".join(picked)


def target_content_dirs(cfg: dict) -> list[Path]:
    """所有存放「已發布文章」的內容目錄。

    永遠包含設定檔 paths.site_content_dir（預設 site/src/content/posts）。
    若 .env 設定了 TARGET_SITE_DIR（例如個人部落格 blog-jim-to-do），
    也會一併檢查 TARGET_SITE_DIR/TARGET_POSTS_REL（預設 src/content/news），
    讓防重複與殘留草稿掃描能看到已經發布到目標網站的文章。
    """
    dirs = [ROOT / cfg["paths"]["site_content_dir"]]
    env = load_env()
    target = (env.get("TARGET_SITE_DIR") or "").strip()
    if target:
        base = Path(target).expanduser()
        if not base.is_absolute():
            base = ROOT / base
        posts_rel = (env.get("TARGET_POSTS_REL") or "src/content/news").strip().strip("/")
        d = base / posts_rel
        if d.resolve() not in {x.resolve() for x in dirs if x.exists()} and d not in dirs:
            dirs.append(d)
    return dirs
