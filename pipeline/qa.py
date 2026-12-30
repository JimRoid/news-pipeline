#!/usr/bin/env python3
"""發布階段的 QA 與同步工具（不使用 LLM 產生文字；逐句翻譯檢查會用本機 embedding 模型）。

用法：
  qa.py check <staging/slug>        檢查 YAML frontmatter、寫作規範與排版
  qa.py sync <site markdown> [sha]  寫入 Supabase（有設定時）或本地 SQLite
  qa.py scan                        殘留草稿補發掃描：列出 staging/ 內可補發的草稿
  qa.py list-staging                列出 staging 中待發布的文章資料夾

check 的退出碼（對應 Siami 設計）：
  0 = 通過
  3 = YAML frontmatter 錯誤
  4 = 缺少必填欄位／結構或寫作規範不符
  8 = 抄襲／照抄原文
sync 失敗時退出碼為 7。
"""
from __future__ import annotations

import importlib.util
import json
import re
import shutil
import sqlite3
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import ROOT, STAGING, PUBLISHED, blog_tools_dir, canonical_url, load_config, load_env, target_content_dirs  # noqa: E402
from translation import translation_warnings  # noqa: E402

CJK = re.compile(r"[\u3400-\u9fff]")
FENCE = chr(96) * 3

EXIT_OK = 0
EXIT_YAML = 3
EXIT_STRUCTURE = 4
EXIT_PLAGIARISM = 8
EXIT_SYNC = 7


def split_md(text: str):
    if not text.startswith("---\n"):
        return None, text, "檔案開頭沒有 YAML frontmatter（---）"
    m = re.search(r"\n---[ \t]*\n", text[3:])
    if not m:
        return None, text, "frontmatter 沒有結束的 ---"
    raw = text[4 : 3 + m.start()]
    body = text[3 + m.end():]
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as e:
        return None, body, f"YAML 解析失敗：{str(e).splitlines()[0]}"
    if not isinstance(data, dict):
        return None, body, "frontmatter 不是 YAML 對應結構"
    return data, body, None


def strip_quotes(text: str) -> str:
    t = re.sub(r"\]\([^)]*\)", "]", text)
    t = re.sub(r"https?://\S+", "", t)
    for pat in (r"「[^「」]*」", r"『[^『』]*』", r"“[^“”]*”", r"‘[^‘’]*’", r'"[^"\n]*"'):
        prev = None
        while prev != t:
            prev = t
            t = re.sub(pat, "", t)
    return t


def first_person_hits(text: str, cfg: dict) -> list[str]:
    t = strip_quotes(text)
    for w in cfg.get("first_person_allow", []):
        t = t.replace(w, "")
    hits = []
    for term in cfg.get("first_person_terms", ["我們", "筆者", "我"]):
        for m in re.finditer(re.escape(term), t):
            s = max(0, m.start() - 8)
            hits.append(t[s : m.end() + 8].replace("\n", " "))
    return hits


def is_hr(line: str) -> bool:
    return bool(re.fullmatch(r"\s*(-{3,}|\*{3,}|_{3,})\s*", line))


# ---- 開頭編按檢查（keep in sync between blog and news-pipeline） ----
def starts_with_editor_note(body: str, mock: bool = False) -> bool:
    """忽略正文前的空白行；mock 文章可先放一行固定的 MOCK 模擬稿提示。"""
    lines = body.splitlines()
    i = 0
    while i < len(lines) and not lines[i].strip():
        i += 1
    if mock and i < len(lines) and (lines[i].startswith("> MOCK 模擬稿") or lines[i].startswith("> **MOCK 模擬稿")):
        i += 1
        while i < len(lines) and (not lines[i].strip() or lines[i].strip() == ">"):
            i += 1
    return i < len(lines) and lines[i].startswith("> 編按")


def content_before_sources(body: str) -> str:
    """只取「資料來源」段落之前的正文。"""
    m = re.search(r"(?m)^##\s*(資料來源|參考資料)\s*$", body)
    return body[: m.start()] if m else body


# ---- Plagiarism rules (keep in sync with the blog's tools/news/qa.py) ----
SOURCES_HEADING = re.compile(r"(?m)^##\s*(資料來源|參考資料)\s*$")
QUOTE_PAIRS = {"「": "」", "『": "』", "“": "”"}
BREAK = "\x00"  # Stops a copied run where a quote or a source link was removed
TOKEN = re.compile(r"[\u3400-\u9fff]|[a-z]+|\d+(?:[.,]\d+)*|\x00")
IGNORED_CHARS = re.compile(r"[’‘'`*_~\u00ad\u200b-\u200f\u2060\ufeff]")


def strip_markup(text: str) -> str:
    """Drop link targets, HTML tags and bare URLs, but keep the visible text."""
    text = re.sub(r"\]\([^)]*\)", "]", text)
    text = re.sub(r"</?[A-Za-z][^>]*>", "", text)
    return re.sub(r"https?://[^\s\u3000-\u9fff\uff00-\uffef]+", " ", text)


def text_length(text: str) -> int:
    return len(re.sub(r"\s+", "", text))


def quote_end(text: str, start: int) -> int | None:
    """Index of the closing mark, len(text) when unclosed, or None when not a quote."""
    if text[start] == '"':
        if start and text[start - 1].isdigit():  # Inch mark such as 14"
            return None
        end = text.find('"', start + 1)
        return end if end >= 0 else None
    stack = [QUOTE_PAIRS[text[start]]]
    for i in range(start + 1, len(text)):
        if text[i] == stack[-1]:
            stack.pop()
            if not stack:
                return i
        elif text[i] in QUOTE_PAIRS:
            stack.append(QUOTE_PAIRS[text[i]])
    return len(text)


def split_quotes(body: str, min_chars: int) -> tuple[str, list[str]]:
    """Split the body into (text outside quotes, quotes).

    Quotes shorter than min_chars are usually terms, so they stay in the text.
    """
    rest: list[str] = []
    quotes: list[str] = []

    def add_quote(text: str) -> None:
        if text_length(text) >= min_chars:
            quotes.append(text.strip())
            rest.append(BREAK)
        else:
            rest.append(text)

    for para in re.split(r"\n[ \t]*\n", strip_markup(body)):
        prose, block = [], []
        for line in para.splitlines():
            m = re.match(r"\s*>[\s>]*(.*)", line)
            if m and not re.match(r"\**(編按：本文綜合整理自|MOCK 模擬稿)", m.group(1)):
                block.append(m.group(1))
            else:
                prose.append(m.group(1) if m else line)
        text = "\n".join(prose)
        i = 0
        while i < len(text):
            end = quote_end(text, i) if text[i] in QUOTE_PAIRS or text[i] == '"' else None
            if end is None:
                rest.append(text[i])
                i += 1
            else:
                add_quote(text[i + 1 : end])
                i = end + 1
        if block:
            add_quote("\n".join(block))
        rest.append("\n")
    return "".join(rest), quotes


def tokenize(text: str) -> list[str]:
    """One token per Chinese character, English word or number; punctuation is ignored."""
    text = unicodedata.normalize("NFKC", text).lower()
    return TOKEN.findall(IGNORED_CHARS.sub("", text))


def shared_runs(body: list[str], source: list[str]) -> list[list[str]]:
    """Longest runs of consecutive tokens that appear in both texts."""
    haystack = " " + " ".join(t for t in source if t != BREAK) + " "
    runs = []
    i = j = 0
    while i < len(body):
        j = max(j, i)
        start_j = j
        while j < len(body) and " " + " ".join(body[i : j + 1]) + " " in haystack:
            j += 1
        if j > start_j:
            runs.append(body[i:j])
        i += 1
    return runs


def snippet(tokens: list[str], limit: int = 40) -> str:
    text = re.sub(r"(?<=[\u3400-\u9fff]) | (?=[\u3400-\u9fff])", "", " ".join(tokens))
    return text[:limit] + ("…" if len(text) > limit else "")


def copied_passages(body: str, source_text: str, cfg: dict) -> tuple[list[str], list[str]]:
    """Return (failures, warnings) for text outside quotes that matches the source."""
    failures, warnings = [], []
    for run in shared_runs(tokenize(body), tokenize(strip_markup(source_text))):
        cjk = sum(1 for t in run if CJK.match(t))
        words = streak = 0
        for t in run:
            if CJK.match(t):
                streak = 0
            elif t.isalpha():
                streak += 1
                words = max(words, streak)
        if cjk * 2 >= len(run) and len(run) >= cfg["copied_cjk_warn_chars"]:
            if len(run) >= cfg["copied_cjk_chars"]:
                failures.append(f"內文與原文連續 {len(run)} 字相同（疑似照抄）：{snippet(run)}")
            else:
                warnings.append(f"警告：內文與原文連續 {len(run)} 字相同，建議改寫：{snippet(run)}")
        elif words >= cfg["copied_english_words"]:
            failures.append(f"內文與原文連續 {words} 個英文單字相同（疑似照抄）：{snippet(run, 80)}")
    return failures, warnings


def plagiarism(body: str, source_text: str, cfg: dict, mock: bool = False) -> tuple[list[str], list[str]]:
    """Check quotes and copied text; return (failures, warnings)."""
    m = SOURCES_HEADING.search(body)
    if m:  # Titles linked in the source list are citations, not copied text
        listing = re.sub(r"\[[^\]]*\]\([^)]*\)", BREAK, body[m.start():])
        body = body[: m.start()] + "\n\n" + listing
    rest, quotes = split_quotes(body, cfg["min_quote_chars"])

    failures = []
    for q in quotes:
        if text_length(q) > cfg["max_quote_chars"]:
            failures.append(f"單段引述 {text_length(q)} 字，超過 {cfg['max_quote_chars']} 字（或引號沒有成對）：{q[:30]}…")
    total = sum(text_length(q) for q in quotes)
    length = text_length(strip_markup(content_before_sources(body)))
    # Mock templates repeat the candidate title in quotes, so the total does not apply
    if not mock and total > length * cfg["max_quote_ratio"]:
        failures.append(f"引述共 {total} 字，占正文 {total / max(1, length):.0%}，超過 {cfg['max_quote_ratio']:.0%}")

    copied, warnings = copied_passages(rest, source_text, cfg)
    return failures + copied, warnings


def load_blog_qa():
    """優先載入目標部落格的 QA；沒有時沿用本檔的檢查。"""
    tools = blog_tools_dir()
    if tools is None:
        return None
    path = tools / "qa.py"
    if not path.exists():
        return None
    module = sys.modules.get("_blog_news_qa")
    if module is not None and Path(module.__file__).resolve() == path.resolve():
        return module
    spec = importlib.util.spec_from_file_location("_blog_news_qa", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"無法載入部落格 QA：{path}")
    module = importlib.util.module_from_spec(spec)
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True  # 不在部落格 repo 留下 __pycache__
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    sys.modules["_blog_news_qa"] = module
    return module


def check(folder: Path) -> tuple[int, list[str]]:
    """回傳 (退出碼, 原因清單)。優先使用目標部落格的 QA。"""
    folder = Path(folder)
    shared = load_blog_qa()
    code, reasons = shared.check(folder) if shared is not None else check_local(folder)
    if code == EXIT_OK:
        reasons = reasons + check_translation(folder)
    return code, reasons


def check_translation(folder: Path) -> list[str]:
    """Warn when a draft follows its source sentence by sentence, even across languages."""
    cfg = load_config().get("translation_check") or {}
    src = folder / "source_text.txt"
    if not cfg.get("enabled") or not src.is_file():
        return []
    fm, body, _ = split_md((folder / "index.md").read_text(encoding="utf-8"))
    if (fm or {}).get("mock") is True:
        return []
    base_url = load_env().get("OLLAMA_BASE_URL") or "http://127.0.0.1:11434"
    return translation_warnings(body, src.read_text(encoding="utf-8", errors="replace"), cfg, base_url)


def plagiarism_check(body: str, source_text: str, cfg: dict) -> tuple[list[str], list[str]]:
    """Same plagiarism rules as check(), for use while drafting."""
    return getattr(load_blog_qa(), "plagiarism", plagiarism)(body, source_text, cfg)


def check_local(folder: Path) -> tuple[int, list[str]]:
    """回傳 (退出碼, 原因清單)。"""
    cfg = load_config()["qa"]
    md = folder / "index.md"
    if not md.exists():
        return EXIT_YAML, ["找不到 index.md"]
    text = md.read_text(encoding="utf-8")
    fm, body, err = split_md(text)
    if err:
        return EXIT_YAML, [err]

    reasons: list[str] = []

    required = [f for f in cfg["required_fields"] if f != "category"]
    for f in required:
        if f not in fm or fm[f] in (None, "", []):
            reasons.append(f"frontmatter 缺少必填欄位：{f}")

    if fm.get("category") not in (None, "news", "ainews", "futurology"):
        reasons.append(f"category 應為 news（可省略），實際為 {fm.get('category')}")

    title = str(fm.get("title", ""))
    if title and not (cfg["min_title_chars"] <= len(title) <= cfg["max_title_chars"]):
        reasons.append(f"標題長度 {len(title)} 不在 {cfg['min_title_chars']}～{cfg['max_title_chars']} 字之間")
    desc = str(fm.get("description", ""))
    if len(desc) > cfg["max_description_chars"]:
        reasons.append(f"description 超過 {cfg['max_description_chars']} 字")

    slug = str(fm.get("slug", ""))
    if slug and not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug):
        reasons.append(f"slug 不是英文小寫網址格式：{slug}")
    if slug and slug != folder.name:
        reasons.append(f"slug（{slug}）與資料夾名稱（{folder.name}）不一致")

    if "pubDate" in fm:
        try:
            d = fm["pubDate"] if isinstance(fm["pubDate"], datetime) else datetime.fromisoformat(str(fm["pubDate"]))
            if d.tzinfo is None:
                reasons.append("pubDate 沒有時區")
        except Exception:
            reasons.append(f"pubDate 格式錯誤：{fm['pubDate']}")

    if fm.get("lang") not in (None, "zh-TW"):
        reasons.append(f"lang 應為 zh-TW，實際為 {fm.get('lang')}")

    sources = fm.get("sources")
    if sources is not None:
        if not isinstance(sources, list) or not sources:
            reasons.append("sources 必須是非空清單")
        else:
            for s in sources:
                if not isinstance(s, dict) or not str(s.get("url", "")).startswith(("http://", "https://")):
                    reasons.append("sources 內有項目缺少有效網址")
                    break

    mock = fm.get("mock")
    gen = str(fm.get("generatedBy", ""))
    if mock is not None and not isinstance(mock, bool):
        reasons.append("mock 欄位必須是 true 或 false")
    if mock is True and "MOCK" not in body:
        reasons.append("標記為 mock 的文章，內文必須明確寫出 MOCK")
    if mock is True and not gen.startswith("mock"):
        reasons.append("mock 為 true，但 generatedBy 不是 mock")
    if mock is False and (gen.startswith("mock") or "MOCK 模擬稿" in body):
        reasons.append("mock 標記不一致")

    # ---- 排版 ----
    lines = body.splitlines()
    if any(re.match(r"^#\s", l) for l in lines):
        reasons.append("內文不應有一級標題（#），頁面標題由 frontmatter 產生")
    if sum(1 for l in lines if l.strip().startswith(FENCE)) % 2:
        reasons.append("程式碼區塊沒有正確關閉")
    if re.search(r"<script|<iframe", body, re.I):
        reasons.append("內文含有 script 或 iframe")
    if re.search(r"\{\{|\}\}|\bTODO\b|\[插入", body):
        reasons.append("內文含有未完成的模板或 TODO 字樣")
    imgs = re.findall(r"!\[[^\]]*\]\(([^)]+)\)", body) + re.findall(r"<img[^>]+src=[\"']([^\"']+)", body)
    for img in imgs:
        if img.startswith(("http://", "https://", "//")):
            reasons.append(f"內文引用外部圖片，不可轉載來源圖片：{img}")
    if "資料來源" not in body:
        reasons.append("內文缺少「資料來源」段落")
    links = re.findall(r"\]\((https?://[^)]+)\)", body)
    if not links:
        reasons.append("內文沒有任何來源連結")

    main = content_before_sources(body)
    h2 = [l[3:].strip() for l in main.splitlines() if l.startswith("## ")]
    hrs = sum(1 for l in main.splitlines() if is_hr(l))

    # ---- Siami 寫作規範 ----
    if cfg.get("require_editor_note", True) and not starts_with_editor_note(body, mock is True):
        reasons.append("正文開頭缺少編按：frontmatter 之後的第一個非空白行必須以「> 編按」開頭（mock 文章可在編按前保留一行 MOCK 模擬稿提示）")
    if len(h2) < cfg.get("min_h2", 3):
        reasons.append(f"內文只有 {len(h2)} 個二級標題（## ），少於 {cfg.get('min_h2', 3)} 個")
    if hrs < cfg.get("min_hr", 2):
        reasons.append(f"內文只有 {hrs} 條分隔線（---），少於 {cfg.get('min_hr', 2)} 條")
    closing = cfg.get("closing_sections", ["為什麼這件事重要", "數據解讀與質疑", "觀點總結"])
    positions = []
    for c in closing:
        if c in h2:
            positions.append(h2.index(c))
        else:
            reasons.append(f"缺少結尾固定段落「## {c}」")
    if len(positions) == len(closing):
        if positions != sorted(positions):
            reasons.append("結尾三段的順序應為：" + "、".join(closing))
        elif positions[-1] != len(h2) - 1 or positions != list(range(positions[0], positions[0] + len(closing))):
            reasons.append("結尾三段必須位於正文最後，且彼此相連")
    fp = first_person_hits(main, cfg)
    if fp:
        reasons.append("未使用第三人稱客觀視角，出現第一人稱：" + "；".join(f"…{h}…" for h in fp[:3]))
    cjk = len(CJK.findall(re.sub(r"\]\([^)]*\)", "]", main)))
    if cjk < cfg.get("min_cjk_chars", 800):
        reasons.append(f"正文只有 {cjk} 個中文字，少於 {cfg.get('min_cjk_chars', 800)} 字")

    plain = re.sub(r"[#>*\-\[\]!]", "", body).replace(chr(96), "")
    n = len(re.sub(r"\s+", "", plain))
    if n > cfg["max_body_chars"]:
        reasons.append(f"內文 {n} 字，超過 {cfg['max_body_chars']} 字")
    prose = re.sub(r"https?://\S+", "", body)
    pn = len(re.sub(r"\s+", "", prose))
    if len(CJK.findall(prose)) < 0.15 * max(1, pn):
        reasons.append("內文中文字比例過低，可能不是繁體中文文章")

    # ---- 封面 ----
    cover = str(fm.get("cover", ""))
    if cover:
        if not cover.startswith("/covers/"):
            reasons.append("cover 必須是 /covers/ 底下的本地檔案")
        elif not (folder / "cover.svg").exists() and not (folder / Path(cover).name).exists():
            reasons.append("找不到封面檔 cover.svg")

    # ---- 避免照抄原文 ----
    source_text = ""
    src_file = folder / "source_text.txt"
    if src_file.is_file():
        source_text = src_file.read_text(encoding="utf-8", errors="replace")
    n = text_length(source_text)
    if n < cfg["min_source_chars"] and mock is not True:
        reasons.append(f"source_text.txt 不存在或只有 {n} 字（至少 {cfg['min_source_chars']} 字），無法比對是否照抄")
    plag, warnings = plagiarism(body, source_text, cfg, mock is True)

    if plag:
        return EXIT_PLAGIARISM, plag + reasons + warnings
    if reasons:
        return EXIT_STRUCTURE, reasons + warnings
    return EXIT_OK, warnings


# ---------------------------------------------------------------- 殘留草稿補發掃描

def scan() -> int:
    """掃描 staging/：
    - 已發布過的 slug（site 內容或 published/ 已存在）→ 移到 var/staging-backup/already-published/
    - 超過時間窗口（publish.stale_draft_window_hours，預設 48 小時）的舊草稿 → 移到 var/staging-backup/stale/
    - 其餘草稿先備份到 var/staging-backup/<時間>/，再列到 stdout 交給發布流程
    """
    cfg = load_config()
    pub = cfg.get("publish", {})
    window_h = float(pub.get("stale_draft_window_hours", 48))
    backup_root = ROOT / pub.get("backup_dir", "var/staging-backup")
    contents = target_content_dirs(cfg)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    now = time.time()
    if not STAGING.exists():
        return 0
    for d in sorted(STAGING.iterdir()):
        if not d.is_dir() or not (d / "index.md").exists():
            continue
        slug = d.name
        if any((c / f"{slug}.md").exists() for c in contents) or (PUBLISHED / slug / "index.md").exists():
            dest = backup_root / "already-published" / f"{stamp}-{slug}"
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(d), str(dest))
            print(f"[scan] 略過已發布的草稿 {slug}，移到 {dest.relative_to(ROOT)}", file=sys.stderr)
            continue
        age_h = (now - (d / "index.md").stat().st_mtime) / 3600
        if age_h > window_h:
            dest = backup_root / "stale" / f"{stamp}-{slug}"
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(d), str(dest))
            print(f"[scan] 草稿 {slug} 已放置 {age_h:.1f} 小時，超過 {window_h:g} 小時窗口，移到 {dest.relative_to(ROOT)}",
                  file=sys.stderr)
            continue
        dest = backup_root / stamp / slug
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(d, dest)
        print(f"[scan] 待發布草稿 {slug}（{age_h:.1f} 小時前產生），已備份到 {dest.relative_to(ROOT)}", file=sys.stderr)
        print(d)
    return 0


# ---------------------------------------------------------------- 同步
SCHEMA = """
CREATE TABLE IF NOT EXISTS articles (
  slug TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  description TEXT,
  pub_date TEXT,
  lang TEXT,
  tags TEXT,
  sources TEXT,
  source_url TEXT,
  source_urls TEXT,
  cover TEXT,
  generated_by TEXT,
  mock INTEGER DEFAULT 0,
  body TEXT,
  published_at TEXT,
  commit_sha TEXT
);
"""


def sync(md_path: Path) -> int:
    cfg = load_config()
    env = load_env()
    try:
        text = md_path.read_text(encoding="utf-8")
        fm, body, err = split_md(text)
        if err:
            print(f"[sync] {err}")
            return EXIT_SYNC
        row = {
            "slug": fm["slug"],
            "title": fm["title"],
            "description": fm.get("description", ""),
            "pub_date": str(fm.get("pubDate", "")),
            "lang": fm.get("lang", "zh-TW"),
            "tags": fm.get("tags") or [],
            "sources": fm.get("sources") or [],
            "source_url": fm.get("sourceUrl", ""),
            "source_urls": fm.get("sourceUrls") or [],
            "cover": fm.get("cover", ""),
            "generated_by": fm.get("generatedBy", ""),
            "mock": bool(fm.get("mock")),
            "body": body.strip(),
            "published_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "commit_sha": sys.argv[3] if len(sys.argv) > 3 else "",
        }
    except Exception as e:
        print(f"[sync] 讀取文章失敗：{type(e).__name__}: {e}")
        return EXIT_SYNC
    url, key = env.get("SUPABASE_URL", "").strip(), env.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    if url and key:
        table = env.get("SUPABASE_TABLE") or "articles"
        req = urllib.request.Request(
            f"{url.rstrip('/')}/rest/v1/{table}?on_conflict=slug",
            data=json.dumps(row, ensure_ascii=False).encode("utf-8"),
            headers={"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json",
                     "Prefer": "resolution=merge-duplicates,return=minimal"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                print(f"[sync] 已寫入 Supabase {table}（HTTP {resp.status}）：{row['slug']}")
                return 0
        except urllib.error.HTTPError as e:
            print(f"[sync] Supabase 回應 {e.code}：{e.read().decode('utf-8', 'replace')[:200]}")
            return EXIT_SYNC
        except Exception as e:
            print(f"[sync] Supabase 連線失敗：{type(e).__name__}")
            return EXIT_SYNC

    try:
        db = ROOT / cfg["paths"]["sqlite"]
        db.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(db)
        con.executescript(SCHEMA)
        cols = {r[1] for r in con.execute("PRAGMA table_info(articles)")}
        if "category" not in cols:
            con.execute("ALTER TABLE articles ADD COLUMN category TEXT")
        con.execute(
            """INSERT INTO articles (slug, title, description, pub_date, lang, tags, sources, source_url, source_urls,
               cover, generated_by, mock, body, published_at, commit_sha, category)
               VALUES (:slug, :title, :description, :pub_date, :lang, :tags, :sources, :source_url, :source_urls,
               :cover, :generated_by, :mock, :body, :published_at, :commit_sha, :category)
               ON CONFLICT(slug) DO UPDATE SET title=excluded.title, description=excluded.description,
               pub_date=excluded.pub_date, tags=excluded.tags, sources=excluded.sources, body=excluded.body,
               published_at=excluded.published_at, commit_sha=excluded.commit_sha, mock=excluded.mock,
               generated_by=excluded.generated_by, category=excluded.category""",
            {**row, "category": fm.get("category"), "tags": json.dumps(row["tags"], ensure_ascii=False),
             "sources": json.dumps(row["sources"], ensure_ascii=False),
             "source_urls": json.dumps(row["source_urls"], ensure_ascii=False), "mock": int(row["mock"])},
        )
        con.commit()
        count = con.execute("SELECT COUNT(*) FROM articles").fetchone()[0]
        con.close()
    except Exception as e:
        print(f"[sync] 寫入本地 SQLite 失敗：{type(e).__name__}: {e}")
        return EXIT_SYNC
    print(f"[sync] 未設定 Supabase，已寫入本地 SQLite {db.relative_to(ROOT)}：{row['slug']}（共 {count} 筆）")
    return 0


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    cmd = sys.argv[1]
    if cmd == "check":
        code, reasons = check(Path(sys.argv[2]))
        for r in reasons:
            print(r)
        return code
    if cmd == "sync":
        return sync(Path(sys.argv[2]))
    if cmd == "scan":
        return scan()
    if cmd == "list-staging":
        if STAGING.exists():
            for p in sorted(STAGING.iterdir()):
                if p.is_dir() and (p / "index.md").exists():
                    print(p)
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
