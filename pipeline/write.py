#!/usr/bin/env python3
"""階段 ②：LLM 代理選題與撰寫。

1. 讀取 data/hot.json 候選清單
2. 防重複：以「原始來源網址」嚴格比對所有已發布文章（site 內容、published/、SQLite），
   以及暫存中（staging/）與被退回（rejected/）的文章；標題相似度只作為輔助
3. 選題：LLM 從排名前面的候選中挑一篇（mock 模式直接取最高分）
4. 抓原文（Google 新聞轉址會先還原成原始網址），還原後再做一次網址防重複
5. 延伸研究：從原始來源池 feeds.json 找相關報導，能抓到的就讀取內文
6. 圖片：產生本地 SVG 封面（不轉載媒體圖片）
7. 依 Siami 生文規範撰寫繁體中文 Markdown，輸出到 staging/<slug>/：
   - 第三人稱客觀視角（不用 我／我們／筆者）
   - 開頭附「> 編按：本文綜合整理自 …」來源說明
   - 正文至少 800 個中文字、至少 3 個 H2、至少 2 條 --- 分隔線
   - 結尾固定三段：## 為什麼這件事重要、## 數據解讀與質疑、## 觀點總結
   - 統一使用 category: news，不區分新聞分類
"""
from __future__ import annotations

import argparse
import html
import json
import re
import shutil
import sqlite3
import sys
import urllib.parse
from html.parser import HTMLParser
from pathlib import Path

import yaml

from common import (DATA, PUBLISHED, REJECTED, ROOT, STAGING, target_content_dirs, canonical_url, http_get, http_post,
                     iso_now, load_config, load_env, log, normalize_title, now_taipei, read_json,
                     short_hash, slugify_ascii, split_publisher, strip_html, title_similarity, write_json)
from llm import LLMError, choose_provider, extract_json
from qa import plagiarism_check

MOCK_NOTICE = "MOCK 模擬稿：本文由離線 mock 模式以固定模板產生，未經語言模型撰寫或查證，僅用於測試流程。"
CLOSING = ["為什麼這件事重要", "數據解讀與質疑", "觀點總結"]

CJK = re.compile(r"[\u3400-\u9fff]")


# ---------------------------------------------------------------- 防重複

def parse_frontmatter(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8")
    except Exception:
        return {}
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 3)
    if end < 0:
        return {}
    try:
        data = yaml.safe_load(text[3:end]) or {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _urls_from_fm(fm: dict) -> set[str]:
    urls = set()
    if fm.get("sourceUrl"):
        urls.add(canonical_url(str(fm["sourceUrl"])))
    for s in fm.get("sources") or []:
        if isinstance(s, dict) and s.get("url"):
            urls.add(canonical_url(str(s["url"])))
    for u in fm.get("sourceUrls") or []:
        urls.add(canonical_url(str(u)))
    urls.discard("")
    return urls


def known_articles(cfg: dict) -> list[dict]:
    """蒐集所有已寫過的文章（已發布、暫存、退回），供防重複比對。"""
    known = []
    paths = cfg["paths"]
    locations = [
        *[("published", d, "*.md") for d in target_content_dirs(cfg)],
        ("published", PUBLISHED, "*/index.md"),
        ("staging", STAGING, "*/index.md"),
        ("rejected", REJECTED, "*/index.md"),
    ]
    for state, base, pattern in locations:
        if not base.exists():
            continue
        for p in base.glob(pattern):
            fm = parse_frontmatter(p)
            known.append({"state": state, "path": str(p.relative_to(ROOT)) if p.is_relative_to(ROOT) else str(p), "title": str(fm.get("title", p.stem)),
                          "sourceTitle": str(fm.get("sourceTitle", "")), "urls": _urls_from_fm(fm),
                          "candidateId": fm.get("candidateId")})
    db = ROOT / paths["sqlite"]
    if db.exists():
        try:
            con = sqlite3.connect(db)
            for slug, title, source_url, source_urls in con.execute(
                    "SELECT slug, title, source_url, source_urls FROM articles"):
                urls = {canonical_url(source_url or "")}
                try:
                    urls |= {canonical_url(u) for u in json.loads(source_urls or "[]")}
                except Exception:
                    pass
                urls.discard("")
                known.append({"state": "published", "path": f"sqlite:{slug}", "title": title or "",
                              "sourceTitle": "", "urls": urls, "candidateId": None})
            con.close()
        except Exception as e:
            log(f"[write] 讀取 SQLite 失敗（略過）：{e}")
    return known


def candidate_urls(cand: dict, extra: list[str] | None = None) -> set[str]:
    urls = {canonical_url(cand["url"])} | {canonical_url(u["url"]) for u in cand.get("urls", [])}
    for u in extra or []:
        if u:
            urls.add(canonical_url(u))
    # Hacker News 討論串網址不算原始來源
    return {u for u in urls if u and "news.ycombinator.com/item" not in u}


def duplicate_of(cand: dict, known: list[dict], threshold: float, extra_urls: list[str] | None = None) -> dict | None:
    """先比對原始來源網址（嚴格），再比對候選 ID 與標題相似度（輔助）。"""
    urls = candidate_urls(cand, extra_urls)
    for k in known:
        hit = urls & k["urls"]
        if hit:
            return {**k, "reason": "原始來源網址相同：" + sorted(hit)[0]}
    titles = {normalize_title(t) for t in [cand["title"]] + cand.get("member_titles", [])}
    for k in known:
        if cand["id"] == k.get("candidateId"):
            return {**k, "reason": "候選 ID 相同"}
        kt = {normalize_title(k["title"]), normalize_title(k.get("sourceTitle", ""))} - {""}
        for t in titles:
            for t2 in kt:
                sim = title_similarity(t, t2)
                if sim >= threshold:
                    return {**k, "reason": f"標題相似 {sim:.2f}"}
    return None


# ---------------------------------------------------------------- 原文與研究

class ArticleExtractor(HTMLParser):
    """簡單的正文擷取：優先取 <article> 內的段落，否則取全部 <p>。"""
    BLOCK_SKIP = {"script", "style", "noscript", "nav", "header", "footer", "aside", "form", "svg", "figure"}
    CLOSES_P = {"p", "div", "section", "article", "aside", "header", "footer", "nav", "form", "figure", "table",
                "ul", "ol", "dl", "blockquote", "pre", "hr", "h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip = 0
        self.article_depth = 0
        self.in_p = False
        self.buf: list[str] = []
        self.paras_article: list[str] = []
        self.paras_all: list[str] = []
        self.title = ""
        self.in_title = False
        self.meta_desc = ""

    def flush_paragraph(self):
        if self.in_p:
            text = re.sub(r"\s+", " ", "".join(self.buf)).strip()
            if len(text) >= 30:
                self.paras_all.append(text)
                if self.article_depth:
                    self.paras_article.append(text)
            self.in_p = False

    def close(self):
        super().close()
        self.flush_paragraph()

    def handle_starttag(self, tag, attrs):
        if tag in self.CLOSES_P:  # HTML allows <p> without a closing tag
            self.flush_paragraph()
        if tag in self.BLOCK_SKIP:
            self.skip += 1
        if tag == "article":
            self.article_depth += 1
        if tag == "p" and not self.skip:
            self.in_p = True
            self.buf = []
        if tag == "title":
            self.in_title = True
        if tag == "meta":
            a = dict(attrs)
            if (a.get("name") == "description" or a.get("property") == "og:description") and not self.meta_desc:
                self.meta_desc = a.get("content") or ""

    def handle_endtag(self, tag):
        if tag in self.BLOCK_SKIP and self.skip:
            self.skip -= 1
        if tag == "p" or (tag in self.CLOSES_P and not self.skip):
            self.flush_paragraph()
        if tag == "article" and self.article_depth:
            self.article_depth -= 1
        if tag == "title":
            self.in_title = False

    def handle_data(self, data):
        if self.in_p and not self.skip:
            self.buf.append(data)
        if self.in_title:
            self.title += data


def decode_google_news(url: str, cfg: dict) -> str | None:
    """把 news.google.com/rss/articles/... 還原成原始媒體網址。失敗回傳 None。"""
    f = cfg["fetch"]
    try:
        raw, _ = http_get(url, timeout=f["timeout_seconds"], user_agent=f["user_agent"])
        page = raw.decode("utf-8", "replace")
        sg = re.search(r'data-n-a-sg="([^"]+)"', page)
        ts = re.search(r'data-n-a-ts="([^"]+)"', page)
        gid = re.search(r'data-n-a-id="([^"]+)"', page)
        if not (sg and ts and gid):
            return None
        inner = ["garturlreq", [["X", "X", ["X", "X"], None, None, 1, 1, "US:en", None, 1, None, None, None, None, None, 0, 1],
                               "X", "X", 1, [1, 1, 1], 1, 1, None, 0, 0, None, 0], gid.group(1), int(ts.group(1)), sg.group(1)]
        payload = [["Fbv4je", json.dumps(inner), None, "generic"]]
        body = ("f.req=" + urllib.parse.quote(json.dumps([payload]))).encode()
        status, resp = http_post("https://news.google.com/_/DotsSplashUi/data/batchexecute", body,
                                 {"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
                                  "User-Agent": f["user_agent"]}, timeout=f["timeout_seconds"])
        if status != 200:
            return None
        text = resp.decode("utf-8", "replace")
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("[["):
                for row in json.loads(line):
                    if len(row) > 2 and row[0] == "wrb.fr" and row[2]:
                        res = json.loads(row[2])
                        if len(res) > 1 and isinstance(res[1], str) and res[1].startswith("http"):
                            return res[1]
        return None
    except Exception:
        return None


def fetch_article(url: str, cfg: dict, max_chars: int) -> dict:
    f = cfg["fetch"]
    info = {"url": url, "resolved_url": url, "ok": False, "title": "", "description": "", "text": "", "error": None}
    try:
        if "news.google.com" in url:
            real = decode_google_news(url, cfg)
            if real:
                info["resolved_url"] = real
            else:
                info["error"] = "無法還原 Google 新聞轉址"
                return info
        raw, final = http_get(info["resolved_url"], timeout=f["timeout_seconds"], user_agent=f["user_agent"])
        info["resolved_url"] = final or info["resolved_url"]
        page = raw.decode("utf-8", "replace")
        ex = ArticleExtractor()
        ex.feed(page)
        ex.close()
        paras = ex.paras_article if len(ex.paras_article) >= 2 else ex.paras_all
        text = "\n".join(paras)
        info.update(ok=len(text) >= 200, title=strip_html(ex.title)[:200], description=strip_html(ex.meta_desc)[:400],
                    text=text[:max_chars])
        if not info["ok"]:
            info["error"] = "頁面可讀取，但擷取不到足夠的正文"
    except Exception as e:
        info["error"] = f"{type(e).__name__}: {e}"[:200]
    return info


def fetch_original(cand: dict, cfg: dict) -> dict:
    urls = [u["url"] for u in cand.get("urls", [])] or [cand["url"]]
    urls = [u for u in urls if "news.ycombinator.com" not in u] or urls
    # 一手／官方來源優先
    order = {u["url"]: i for i, u in enumerate(cand.get("urls", []))}
    urls.sort(key=lambda u: ("news.google.com" in u, order.get(u, 99)))
    first = None
    for u in urls[:3]:
        info = fetch_article(u, cfg, cfg["write"]["max_source_chars"])
        first = first or info
        if info["ok"]:
            return info
    return first


def research(cand: dict, cfg: dict) -> list[dict]:
    feeds = read_json(DATA / "feeds.json", {}) or {}
    titles = [normalize_title(t) for t in [cand["title"]] + cand.get("member_titles", [])]
    own_urls = {canonical_url(u["url"]) for u in cand.get("urls", [])} | {canonical_url(cand["url"])}
    scored = []
    seen = set()
    for it in feeds.get("items", []):
        cu = canonical_url(it["url"])
        if cu in own_urls or cu in seen:
            continue
        if it.get("_reputation") == "blacklisted":
            continue
        nt = normalize_title(it["title"])
        sim = max(title_similarity(nt, t) for t in titles)
        shared = len(set(_strong_kw(cand["title"], cfg)) & set(_strong_kw(it["title"], cfg)))
        score = sim + 0.1 * shared
        if sim >= 0.4 or (shared >= 2 and sim >= 0.2):
            seen.add(cu)
            scored.append((score, it))
    scored.sort(key=lambda x: x[0], reverse=True)
    related = []
    for score, it in scored[: cfg["write"]["research_related"]]:
        title, pub = split_publisher(it["title"])
        related.append({"title": title, "url": it["url"], "publisher": it.get("publisher") or pub or it["source_name"],
                        "source_name": it["source_name"], "summary": it.get("summary", "")[:300],
                        "similarity": round(score, 3)})
    return related


def _strong_kw(title: str, cfg: dict) -> list[str]:
    from fetch import keyword_hits
    return [k.lower() for k in keyword_hits(title, cfg["topic"]["keywords"]["strong"])]


# ---------------------------------------------------------------- 圖片

def licensed_image_lookup(cand: dict, cfg: dict) -> dict | None:
    """授權圖片來源的擴充點。目前不啟用：一律回傳 None，改用本地產生的封面。
    請勿在這裡下載並轉載新聞媒體的版權圖片。"""
    return None


def _wrap(text: str, width: int) -> list[str]:
    lines, cur, cur_w = [], "", 0.0
    tokens = re.findall(r"[\u3400-\u9fff\uff00-\uffef]|[^\u3400-\u9fff\uff00-\uffef\s]+\s*", text)
    for tok in tokens:
        w = sum(1.0 if ord(ch) > 0x2E80 else 0.55 for ch in tok.strip())
        if cur and cur_w + w > width:
            lines.append(cur.strip())
            cur, cur_w = "", 0.0
        cur += tok
        cur_w += w
    if cur.strip():
        lines.append(cur.strip())
    return lines


def make_cover(title: str, slug: str, date_str: str, mock: bool, category: str, site_name: str) -> str:
    """本地產生的封面（深色底＋珊瑚橘重點色），不使用來源媒體的圖片。"""
    lines = _wrap(title, 15)[:4]
    if len(_wrap(title, 15)) > 4:
        lines[-1] = lines[-1][:14] + "…"
    size = 64 if len(lines) <= 3 else 56
    start_y = 340 - (len(lines) - 1) * (size + 14) / 2
    tspans = "\n".join(
        f'    <text x="80" y="{start_y + i * (size + 18):.0f}" font-size="{size}" font-weight="700" fill="#f5f1ec">{html.escape(l)}</text>'
        for i, l in enumerate(lines))
    badge = ""
    if mock:
        badge = ('<g><rect x="80" y="520" width="250" height="44" rx="22" fill="#ff7357"/>'
                 '<text x="205" y="550" font-size="24" font-weight="700" fill="#1a1210" text-anchor="middle">MOCK 模擬稿</text></g>')
    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="630" viewBox="0 0 1200 630" role="img" aria-label="{html.escape(title)}">
  <defs>
    <linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" stop-color="#141414"/>
      <stop offset="1" stop-color="#2a1a16"/>
    </linearGradient>
    <linearGradient id="accent" x1="0" y1="0" x2="1" y2="0">
      <stop offset="0" stop-color="#ff7357"/>
      <stop offset="1" stop-color="#ff8c42"/>
    </linearGradient>
    <pattern id="grid" width="40" height="40" patternUnits="userSpaceOnUse">
      <path d="M 40 0 L 0 0 0 40" fill="none" stroke="#ffffff" stroke-opacity="0.05" stroke-width="1"/>
    </pattern>
  </defs>
  <rect width="1200" height="630" fill="url(#bg)"/>
  <rect width="1200" height="630" fill="url(#grid)"/>
  <circle cx="1040" cy="120" r="180" fill="#ff7357" fill-opacity="0.14"/>
  <circle cx="1120" cy="560" r="120" fill="#ff8c42" fill-opacity="0.12"/>
  <rect x="80" y="140" width="120" height="8" rx="4" fill="url(#accent)"/>
  <g font-family="'Noto Sans TC','PingFang TC','Heiti TC','Microsoft JhengHei',sans-serif">
    <text x="80" y="110" font-size="28" fill="#ff8c42" letter-spacing="4">{html.escape(site_name)}</text>
{tspans}
    {badge}
    <text x="1120" y="560" font-size="26" fill="#b8ada6" text-anchor="end">{html.escape(date_str)}</text>
  </g>
</svg>
'''


# ---------------------------------------------------------------- 選題與撰寫

SELECT_SYSTEM = """你是繁體中文科技新聞網站的選題編輯。請從候選清單中挑出一篇最值得撰寫的新聞。
標準：與主題相關、具新聞價值與影響性、資訊來源可靠（一手媒體或官方部落格優先）、不是純業配或活動宣傳。
只輸出 JSON：{"id": "候選 id", "reason": "一句話理由"}"""

WRITE_SYSTEM = """你是嚴謹的繁體中文（台灣）科技新聞編輯，為個人閱讀站撰寫新聞整理。請根據提供的資料寫一篇原創的整理與分析。

寫作規則（務必全部遵守）：
1. 使用台灣繁體中文。全程第三人稱客觀敘述，絕對不要出現「我」「我們」「咱們」「筆者」「本人」。
2. 用自己的話改寫，不要逐句翻譯或照抄原文，不要大段引用。
3. 只根據提供的資料寫，不要捏造數字、引言或事實。
4. body 是 Markdown，格式固定如下（標題文字要一字不差）：

## 事件整理
（三段，每段約 150 字，說明發生什麼事、關鍵數字與相關單位）

## 背景與脈絡
（三段，每段約 150 字，說明前因後果、相關背景與延伸資訊）

---

## 為什麼這件事重要
（兩段，每段約 120 字）

---

## 數據解讀與質疑
（兩段，每段約 120 字，解讀資料中的數字，並指出資料的限制或值得質疑之處）

## 觀點總結
（兩段，每段約 100 字）

5. 全文至少 1000 個中文字。不要放一級標題（#），不要放圖片，不要寫「編按」或「資料來源」，這些由系統加入。

只輸出 JSON：{"title": "文章標題（15 到 40 字）", "description": "一句話摘要（不超過 100 字）", "tags": ["2 到 5 個標籤"], "category": "news", "body": "Markdown 內文"}"""


def llm_select(provider, pool: list[dict], topic: str) -> tuple[dict, str]:
    listing = [{"id": c["id"], "rank": c["rank"], "title": c["title"], "publisher": c["publisher"],
                "reputation": c.get("reputation"),
                "layers": c["layers"], "mentions": c["mentions"], "score": c["score"], "summary": c.get("summary", "")[:160]}
               for c in pool]
    user = f"主題：{topic}\n候選清單：\n" + json.dumps(listing, ensure_ascii=False, indent=1)
    try:
        out = extract_json(provider.complete(SELECT_SYSTEM, user))
        for c in pool:
            if c["id"] == str(out.get("id", "")).strip():
                return c, str(out.get("reason", ""))[:200]
        log("[write] 模型選的 id 不在候選清單中，改用最高分候選")
    except Exception as e:
        log(f"[write] 模型選題失敗（{e}），改用最高分候選")
    return pool[0], "模型選題失敗，改取最高分候選"


def build_material(cand: dict, original: dict, related: list[dict]) -> str:
    parts = [f"候選新聞標題：{cand['title']}", f"主要來源：{cand['publisher']}（{original.get('resolved_url') or cand['url']}）"]
    if cand.get("summary"):
        parts.append(f"RSS 摘要：{cand['summary']}")
    if original.get("ok"):
        parts.append("原文內容（僅供理解，請改寫）：\n" + original["text"])
    elif original.get("description"):
        parts.append("原文描述：" + original["description"])
    if related:
        parts.append("相關報導：")
        for r in related:
            chunk = f"- {r['title']}（{r['publisher']}）"
            if r.get("text"):
                chunk += "\n  " + r["text"][:1500].replace("\n", "\n  ")
            elif r.get("summary"):
                chunk += "\n  摘要：" + r["summary"]
            parts.append(chunk)
    return "\n\n".join(parts)


# ---------------------------------------------------------------- 結構整理與檢查

def cjk_count(text: str) -> int:
    return len(CJK.findall(text or ""))


def strip_quotes(text: str) -> str:
    """移除引號內的內容與連結網址，供第一人稱檢查使用。"""
    t = re.sub(r"\]\([^)]*\)", "]", text)
    t = re.sub(r"https?://\S+", "", t)
    for pat in (r"「[^「」]*」", r"『[^『』]*』", r"“[^“”]*”", r"‘[^‘’]*’", r'"[^"\n]*"'):
        prev = None
        while prev != t:
            prev = t
            t = re.sub(pat, "", t)
    return t


def first_person_hits(text: str, cfg_qa: dict) -> list[str]:
    t = strip_quotes(text)
    for w in cfg_qa.get("first_person_allow", []):
        t = t.replace(w, "")
    hits = []
    for term in cfg_qa.get("first_person_terms", ["我們", "筆者", "我"]):
        n = t.count(term)
        if n:
            hits.append(f"{term}×{n}")
    return hits


def h2_titles(body: str) -> list[str]:
    return [l[3:].strip() for l in body.splitlines() if l.startswith("## ")]


def hr_count(body: str) -> int:
    return sum(1 for l in body.splitlines() if re.fullmatch(r"\s*(-{3,}|\*{3,}|_{3,})\s*", l))


def split_sections(body: str) -> tuple[list[str], list[tuple[str, list[str]]]]:
    """把 Markdown 拆成 (前言行, [(h2 標題, 內容行)…])。分隔線保留在各段內容中。"""
    pre: list[str] = []
    sections: list[tuple[str, list[str]]] = []
    for line in body.splitlines():
        if line.startswith("## "):
            sections.append((line[3:].strip(), []))
        elif sections:
            sections[-1][1].append(line)
        else:
            pre.append(line)
    return pre, sections


def _clean_lines(lines: list[str]) -> list[str]:
    out = [l for l in lines if not re.fullmatch(r"\s*(-{3,}|\*{3,}|_{3,})\s*", l)]
    while out and not out[0].strip():
        out.pop(0)
    while out and not out[-1].strip():
        out.pop()
    return out


def normalize_body(body: str) -> str:
    """整理模型輸出的結構：一級標題改二級、移除模型自寫的編按與資料來源、
    確保結尾三段依序存在，並在結尾三段前各放一條 --- 分隔線。內容文字不做更動。"""
    body = body.replace("\r\n", "\n").strip()
    body = re.sub(r"(?m)^#\s+", "## ", body)
    body = re.sub(r"(?m)^#{3,}\s+", "## ", body)
    pre, sections = split_sections(body)
    pre = [l for l in pre if "編按" not in l and "MOCK 模擬稿" not in l]
    cleaned = []
    for title, lines in sections:
        t = re.sub(r"^[一二三四五六七八九十\d]+[、.．:：]\s*", "", title).strip()
        if t.startswith("資料來源") or t.startswith("參考資料") or t.startswith("延伸閱讀"):
            continue
        for c in CLOSING:
            if c in t:
                t = c
                break
        cleaned.append((t, _clean_lines(lines)))
    # 合併重複的結尾段落
    merged: list[tuple[str, list[str]]] = []
    for t, lines in cleaned:
        if t in CLOSING and any(t == m[0] for m in merged):
            for m in merged:
                if m[0] == t:
                    m[1].extend([""] + lines)
            continue
        merged.append((t, lines))
    main = [s for s in merged if s[0] not in CLOSING]
    closing = {s[0]: s[1] for s in merged if s[0] in CLOSING}
    # 主體段落不足兩個時，把最長的一段拆成兩段（只調整標題，不改文字）
    if len(main) < 2 and main:
        t, lines = main[0]
        paras_idx = [i for i, l in enumerate(lines) if not l.strip()]
        if paras_idx:
            mid = paras_idx[len(paras_idx) // 2]
            main = [(t, _clean_lines(lines[:mid])), ("背景與脈絡" if t != "背景與脈絡" else "延伸觀察", _clean_lines(lines[mid:]))]
    out: list[str] = []
    pre = _clean_lines(pre)
    if pre:
        out += pre + [""]
    for t, lines in main:
        out += [f"## {t}", ""] + lines + [""]
    for c in CLOSING:
        if c in closing:
            out += ["---", "", f"## {c}", ""] + closing[c] + [""]
    return "\n".join(out).strip() + "\n"


def body_problems(body: str, cfg_qa: dict, source_text: str) -> list[str]:
    probs = []
    n = cjk_count(re.sub(r"\]\([^)]*\)", "]", body))
    if n < cfg_qa.get("min_cjk_chars", 800) + 50:
        probs.append(f"正文只有約 {n} 個中文字，不足 800 字，請擴寫每一段，補充資料中的細節")
    hs = h2_titles(body)
    if len(hs) < cfg_qa.get("min_h2", 3):
        probs.append("H2 標題少於 3 個")
    if hr_count(body) < cfg_qa.get("min_hr", 2):
        probs.append("--- 分隔線少於 2 條")
    missing = [c for c in CLOSING if c not in hs]
    if missing:
        probs.append("缺少結尾段落：" + "、".join(missing))
    fp = first_person_hits(body, cfg_qa)
    if fp:
        probs.append("出現第一人稱：" + "、".join(fp) + "，請改成第三人稱客觀敘述")
    failures, warnings = plagiarism_check(body, source_text, cfg_qa)
    for w in warnings[:3]:
        log(f"[write] {w}")
    probs += [f"{f}，請用自己的話改寫" for f in failures[:5]]
    return probs


def editor_note(sources: list[dict], mock: bool) -> str:
    parts = []
    for s in sources[:6]:
        name = s["name"] or "原始來源"
        parts.append(f"[{name}]({s['url']})")
    joined = "、".join(parts) if parts else "公開報導"
    note = f"> 編按：本文綜合整理自 {joined} 等公開資料，並加入整理與分析。內容請以原始來源為準。"
    if mock:
        note = f"> **{MOCK_NOTICE}**\n>\n" + note
    return note


def mock_article(cand: dict, original: dict, related: list[dict], topic: str) -> dict:
    """mock 模式：用固定模板產生符合 Siami 結構規範的文章，不呼叫模型，也不引用原文句子。"""
    srcs = "、".join(sorted({u["publisher"] for u in cand.get("urls", []) if u.get("publisher")})) or cand["publisher"]
    layers = {"social": "社群熱度", "media": "主流媒體", "search": "中文搜尋"}
    layer_txt = "、".join(layers.get(l, l) for l in cand["layers"])
    kws = "、".join(cand.get("keywords", [])[:5]) or topic
    title = cand["title"]
    # Long or nested quotes would fail the quote rules in QA
    topic_title = re.sub(r"[「」『』“”\"]", "", title)
    if len(topic_title) > 50:
        topic_title = topic_title[:49].rstrip() + "…"
    filler_a = (f"本篇關注的主題是「{topic_title}」。這則消息由{srcs}發布或報導，並在本次抓取中從{layer_txt}來源被收錄為候選新聞。"
                "由於目前使用 mock 模式，這裡不會整理原文細節，也不會對事件內容做出事實判斷，讀者可點選文中與文末的來源連結閱讀原始報導。")
    filler_b = ("流程測試用的文字會重複說明系統的處理方式：抓取階段先彙整三層來源，經過去重、領域判定與加權評分後產生候選清單；"
                "撰寫階段再從候選清單挑選題目、比對既有文章的原始網址以避免重複，最後交由純腳本進行排版檢查與發布。")
    body = [
        "## 事件整理", "", filler_a, "", filler_b, "",
        "## 背景與脈絡", "",
        f"這則候選新聞的綜合分數為 {cand['score']:.3f}，相關關鍵詞包含{kws}。候選分數由相關度、社群熱度、時效、跨來源程度與來源信譽加權計算。",
        "", filler_b, "",
    ]
    if related:
        body.append("同一輪抓取中，下列報導與這個主題相關，可作為延伸閱讀：")
        body.append("")
        for r in related:
            body.append(f"- [{r['title']}]({r['url']})（{r['publisher']}）")
        body.append("")
    body += [
        "---", "", "## 為什麼這件事重要", "",
        "在正式接入語言模型之前，這一段只用來確認版面結構與發布流程是否正常。文章是否值得閱讀，仍應以原始來源提供的事實為準。", "", filler_b, "",
        "---", "", "## 數據解讀與質疑", "",
        f"目前可列出的數據只有流程本身的指標，例如綜合分數 {cand['score']:.3f}、被 {cand.get('mentions', 1)} 筆來源提及。這些數字反映的是抓取與評分結果，並不代表新聞事件本身的規模。",
        "", "mock 模式沒有閱讀原文，因此無法檢驗原始報導中的數據是否完整，也無法判斷是否存在需要質疑的推論。", "",
        "## 觀點總結", "",
        "這是一篇用於驗證流程的模擬稿，目的在確認選題、撰寫、檢查、發布與網站建置能夠順利串接。正式內容請改用本機 Ollama 或 OpenAI 相容 API 產生。", "", filler_a, "",
    ]
    return {
        "title": ("［MOCK］" + title)[:80],
        "description": f"MOCK 模擬稿：關於「{title}」的流程測試文章。"[:200],
        "tags": (["MOCK"] + cand.get("keywords", [])[:3])[:5],
        "category": "news",
        "body": "\n".join(body),
    }


def yaml_dump(data: dict) -> str:
    return yaml.safe_dump(data, allow_unicode=True, sort_keys=False, default_flow_style=False, width=1000)


def main() -> int:
    ap = argparse.ArgumentParser(description="階段 ②：選題與撰寫")
    ap.add_argument("--llm", choices=["manual", "auto", "openai", "ollama", "mock"], help="覆寫 LLM_PROVIDER")
    ap.add_argument("--count", type=int, default=1, help="這次要寫幾篇（預設 1）")
    args = ap.parse_args()

    cfg = load_config()
    env = load_env()
    qa_cfg = cfg["qa"]
    hot = read_json(DATA / "hot.json")
    if not hot or not hot.get("candidates"):
        log("[write] 找不到候選清單 data/hot.json，請先執行 ./pipeline.sh fetch")
        return 1
    try:
        provider = choose_provider(env, args.llm, cfg["write"]["llm_timeout_seconds"])
    except LLMError as e:
        log(f"[write] {e}")
        return 1

    written = []
    for n in range(args.count):
        known = known_articles(cfg)
        pool, skipped = [], []
        for c in hot["candidates"]:
            dup = duplicate_of(c, known, cfg["write"]["duplicate_title_similarity"])
            if dup:
                skipped.append({"id": c["id"], "title": c["title"], "duplicate_of": dup["path"],
                                "state": dup["state"], "reason": dup["reason"]})
            else:
                pool.append(c)
        url_dups = sum(1 for s in skipped if s["reason"].startswith("原始來源網址"))
        log(f"[write] 候選 {len(hot['candidates'])} 筆，排除重複 {len(skipped)} 筆（其中原始來源網址相同 {url_dups} 筆），可選 {len(pool)} 筆")
        if not pool:
            log("[write] 沒有尚未寫過的候選")
            break
        pool.sort(key=lambda c: c.get("score", 0), reverse=True)
        pool = pool[: cfg["write"]["top_candidates"]]

        if provider.is_mock:
            cand, reason = pool[0], "mock 模式：直接取分數最高且未重複的候選"
        else:
            cand, reason = llm_select(provider, pool, cfg["topic"]["name"])
        log(f"[write] 選題：#{cand['rank']} [news] {cand['title']}（{reason}）")

        order = [cand] + [c for c in pool if c["id"] != cand["id"]][:2]
        original = None
        for trial in order:
            info = fetch_original(trial, cfg)
            if original is None or info["ok"]:
                original = info
            if info["ok"]:
                if trial["id"] != cand["id"]:
                    log(f"[write] 原選題抓不到原文，改寫：#{trial['rank']} {trial['title']}")
                    reason += f"；原選題抓不到原文，改寫第 {trial['rank']} 名"
                    cand = trial
                break
        log(f"[write] 原文：{'已取得 ' + str(len(original['text'])) + ' 字' if original['ok'] else '未取得（' + str(original['error']) + '）'} → {original['resolved_url']}")

        # 還原 Google 新聞轉址後，再用原始網址做一次嚴格防重複
        dup = duplicate_of(cand, known, cfg["write"]["duplicate_title_similarity"], [original.get("resolved_url")])
        if dup and dup["reason"].startswith("原始來源網址"):
            log(f"[write] 還原後的原始網址已寫過（{dup['path']}），略過這篇")
            hot["candidates"] = [c for c in hot["candidates"] if c["id"] != cand["id"]]
            continue

        related = research(cand, cfg)
        for r in related:
            info = fetch_article(r["url"], cfg, 2500)
            r["resolved_url"] = info["resolved_url"]
            if info["ok"]:
                r["text"] = info["text"]
        log(f"[write] 延伸研究：找到 {len(related)} 篇相關報導，其中 {sum(1 for r in related if r.get('text'))} 篇取得內文")

        source_all = (original.get("text") or "") + "\n" + "\n".join(r.get("text", "") for r in related)
        source_chars = len(re.sub(r"\s+", "", source_all))
        if not provider.is_mock and source_chars < qa_cfg["min_source_chars"]:
            log(f"[write] 原文只有 {source_chars} 字，無法比對是否照抄，略過這篇：{cand['title']}")
            hot["candidates"] = [c for c in hot["candidates"] if c["id"] != cand["id"]]
            continue
        attempts_log = []
        if provider.is_mock:
            art = mock_article(cand, original, related, cfg["topic"]["name"])
            art["body"] = normalize_body(str(art["body"]))
        else:
            material = build_material(cand, original, related)
            art = None
            best = None
            max_attempts = cfg["write"].get("max_attempts", 3)
            feedback = ""
            for attempt in range(max_attempts):
                try:
                    out = extract_json(provider.complete(WRITE_SYSTEM, material + feedback))
                except Exception as e:
                    log(f"[write] 模型撰寫失敗（第 {attempt + 1} 次）：{e}")
                    attempts_log.append({"attempt": attempt + 1, "error": str(e)[:200]})
                    continue
                if not (out.get("title") and out.get("body")):
                    log("[write] 模型輸出缺少 title 或 body，重試")
                    attempts_log.append({"attempt": attempt + 1, "error": "缺少 title 或 body"})
                    continue
                out["body"] = normalize_body(str(out["body"]))
                probs = body_problems(out["body"], qa_cfg, source_all)
                attempts_log.append({"attempt": attempt + 1, "problems": probs, "cjk": cjk_count(out["body"])})
                log(f"[write] 第 {attempt + 1} 次產出：約 {cjk_count(out['body'])} 個中文字，"
                    + ("符合寫作規範" if not probs else "待修正：" + "；".join(probs)))
                if best is None or len(probs) < len(best[1]):
                    best = (out, probs)
                if not probs:
                    art = out
                    break
                feedback = ("\n\n上一次的輸出沒有符合規則，問題如下：\n" + "\n".join("- " + p for p in probs)
                            + "\n請重新寫一篇完整的文章，修正以上所有問題，並維持指定的 JSON 格式與段落標題。每一段都要寫得更長、更具體。")
            if art is None and best is not None:
                art = best[0]
                log("[write] 重試後仍未完全符合規範，仍輸出到 staging，交由發布階段 QA 決定是否退回")
            if art is None:
                log("[write] 模型無法產出文章，本次不產生暫存檔（不會改用 mock 假裝成功）")
                return 1

        now = now_taipei()
        title = str(art["title"]).strip()
        ascii_part = slugify_ascii(cand["title"])
        slug = f"{now:%Y-%m-%d}-{ascii_part + '-' if ascii_part else ''}{cand['id'][:6]}"
        slug = re.sub(r"[^a-z0-9-]", "", slug.lower())
        outdir = STAGING / slug
        if outdir.exists():
            shutil.rmtree(outdir)
        outdir.mkdir(parents=True)

        category = "news"
        licensed = licensed_image_lookup(cand, cfg)
        cover_name = f"{slug}.svg"
        site_name = cfg.get("site", {}).get("name", "News")
        (outdir / "cover.svg").write_text(
            make_cover(title.replace("［MOCK］", ""), slug, f"{now:%Y-%m-%d}", provider.is_mock, category, site_name),
            encoding="utf-8")

        sources = []
        seen = set()

        def add_source(name, url, kind):
            key = canonical_url(url)
            if url and key not in seen:
                seen.add(key)
                sources.append({"name": name, "url": url, "kind": kind})

        main_url = original.get("resolved_url") or cand["url"]
        add_source(cand["publisher"], main_url, "original")
        for u in cand.get("urls", []):
            if "news.google.com" not in u["url"] and "news.ycombinator.com/item" not in u["url"]:
                add_source(u["publisher"], u["url"], "original")
        for u in cand.get("urls", []):
            if "news.ycombinator.com/item" in u["url"]:
                add_source("Hacker News 討論串", u["url"], "discussion")
        for r in related:
            ru = r.get("resolved_url") or r["url"]
            if "news.google.com" in ru:
                continue
            add_source(r["publisher"], ru, "related")

        tags = [str(t).strip() for t in (art.get("tags") or []) if str(t).strip()][:5]
        social = cand.get("social") or {}
        fm = {
            "title": title,
            "description": str(art.get("description") or "").strip(),
            "pubDate": now.isoformat(timespec="seconds"),
            "slug": slug,
            "lang": "zh-TW",
            "category": category,
            "topic": cfg["topic"]["name"],
            "tags": tags,
            "sources": sources,
            "sourceUrl": main_url,
            "sourceUrls": sorted({u["url"] for u in cand.get("urls", [])} | {main_url}),
            "sourceTitle": cand["title"],
            "sourceName": cand["publisher"],
            "candidateId": cand["id"],
            "score": cand.get("score"),
            "heat": {"points": social.get("points", 0), "comments": social.get("comments", 0),
                     "mentions": cand.get("mentions", 1)},
            "cover": f"/covers/{cover_name}",
            "coverAlt": f"{title}（本站產生的標題封面）",
            "coverCredit": (licensed or {}).get("credit", "本站依標題產生的封面圖，未使用來源媒體圖片"),
            "generatedBy": provider.label(),
            "mock": bool(provider.is_mock),
        }
        body = str(art["body"]).strip()
        note_sources = [s for s in sources if s["kind"] != "discussion"] or sources
        body = editor_note(note_sources, provider.is_mock) + "\n\n" + body
        src_lines = ["", "## 資料來源", ""]
        for s in sources:
            label = {"original": "原始報導", "related": "相關報導", "discussion": "社群討論"}.get(s["kind"], "來源")
            src_lines.append(f"- {label}：[{s['name']}]({s['url']})")
        md = "---\n" + yaml_dump(fm) + "---\n\n" + body + "\n" + "\n".join(src_lines) + "\n"
        (outdir / "index.md").write_text(md, encoding="utf-8")

        write_json(outdir / "research.json", {
            "written_at": iso_now(),
            "provider": provider.label(),
            "mock": provider.is_mock,
            "category": category,
            "selection": {"candidate": cand["id"], "rank": cand["rank"], "reason": reason},
            "duplicates_skipped": skipped,
            "attempts": attempts_log,
            "original": {k: v for k, v in original.items() if k != "text"} | {"text_chars": len(original.get("text", ""))},
            "related": [{k: v for k, v in r.items() if k != "text"} | {"text_chars": len(r.get("text", ""))} for r in related],
            "image": {"type": "licensed" if licensed else "generated-svg", "hook": "licensed_image_lookup"},
        })
        (outdir / "source_text.txt").write_text(source_all, encoding="utf-8")
        log(f"[write] 已輸出 {outdir / 'index.md'}（category={category}, generatedBy={provider.label()}, mock={provider.is_mock}）")
        written.append(str(outdir / "index.md"))

    if not written:
        return 2
    print("\n".join(written))
    return 0


if __name__ == "__main__":
    sys.exit(main())
