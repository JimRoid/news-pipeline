#!/usr/bin/env python3
"""階段 ①：三層跨源抓取。

只從英文來源抓料：社群熱度（Hacker News、Lobsters）與主流媒體 RSS；search 層保留為空。
經過去重、領域判定與加權評分後，輸出：
  data/feeds.json  原始來源池（每一路的狀態與原始項目）
  data/hot.json    去重、評分後的統一候選清單
任何一路來源失敗都只會記錄在 feeds.json，不會中斷整個流程。
本階段不呼叫 LLM。
"""
from __future__ import annotations

import json
import math
import re
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from common import (DATA, canonical_url, http_get, iso_now, load_config, log, normalize_title,
                    now_taipei, parse_date, short_hash, split_publisher, strip_html, title_similarity)


def local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def child_text(el, names) -> str:
    for c in el:
        if local(c.tag) in names and (c.text or "").strip():
            return c.text.strip()
    return ""


def child_link(el) -> str:
    fallback = ""
    for c in el:
        if local(c.tag) == "link":
            href = c.get("href")
            rel = c.get("rel", "alternate")
            if href and rel == "alternate":
                return href.strip()
            if (c.text or "").strip():
                return c.text.strip()
            if href and not fallback:
                fallback = href.strip()
    return fallback


def parse_feed(raw: bytes) -> list[dict]:
    root = ET.fromstring(raw)
    items = []
    for el in root.iter():
        if local(el.tag) not in ("item", "entry"):
            continue
        title = strip_html(child_text(el, ("title",)))
        link = child_link(el)
        date = child_text(el, ("pubDate", "published", "updated", "date"))
        desc = child_text(el, ("description", "summary", "encoded", "content"))
        cats = [strip_html(c.text or "") for c in el if local(c.tag) == "category" and (c.text or "").strip()]
        cats += [c.get("term") for c in el if local(c.tag) == "category" and c.get("term")]
        publisher = ""
        for c in el:
            if local(c.tag) == "source" and (c.text or "").strip():
                publisher = c.text.strip()
        if not title or not link:
            continue
        items.append({
            "title": title,
            "url": link,
            "published": date,
            "summary": strip_html(desc)[:500],
            "categories": cats[:10],
            "publisher": publisher,
        })
    return items


def fetch_source(job: dict, cfg: dict) -> dict:
    f = cfg["fetch"]
    started = time.time()
    result = {"id": job["id"], "name": job["name"], "layer": job["layer"], "url": job["url"],
              "ok": False, "error": None, "count": 0, "items": []}
    attempts = f.get("retries", 2) + 1
    last_err = None
    raw = None
    for n in range(attempts):
        try:
            raw, _ = http_get(job["url"], timeout=f["timeout_seconds"], user_agent=f["user_agent"])
            last_err = None
            break
        except Exception as e:
            last_err = e
            if n < attempts - 1:
                time.sleep(2 + 3 * n)
    try:
        if last_err is not None:
            raise last_err
        items = []
        if job["type"] == "hn_algolia":
            data = json.loads(raw.decode("utf-8"))
            for h in data.get("hits", []):
                if not h.get("title"):
                    continue
                hn_url = f"https://news.ycombinator.com/item?id={h.get('objectID')}"
                items.append({
                    "title": h["title"],
                    "url": h.get("url") or hn_url,
                    "discussion_url": hn_url,
                    "published": h.get("created_at"),
                    "summary": "",
                    "categories": [],
                    "publisher": "Hacker News",
                    "points": h.get("points") or 0,
                    "comments": h.get("num_comments") or 0,
                })
            if job.get("recent_days"):
                cutoff = time.time() - job["recent_days"] * 86400
                items = [i for i in items if (parse_date(i["published"]) or datetime.now(timezone.utc)).timestamp() >= cutoff]
        elif job["url"] == "https://news.ycombinator.com/rss":
            items = parse_feed(raw)
            discussions = {}
            for el in ET.fromstring(raw).iter():
                if local(el.tag) == "item":
                    discussion = child_text(el, ("comments",))
                    if discussion:
                        discussions[(strip_html(child_text(el, ("title",))), child_link(el))] = discussion
            for it in items:
                discussion = discussions.get((it["title"], it["url"]))
                if discussion:
                    it["discussion_url"] = discussion
                it["publisher"] = "Hacker News"
                # 官方 RSS 的 description 只有 Comments 連結，不是文章摘要
                if it["summary"] == "Comments":
                    it["summary"] = ""
        else:
            items = parse_feed(raw)
        items = items[: f["max_items_per_feed"]]
        for it in items:
            it["source_id"] = job["id"]
            it["source_name"] = job["name"]
            it["layer"] = job["layer"]
            it["reputation"] = job.get("reputation")
            if job.get("query"):
                it["query"] = job["query"]
            d = parse_date(it.get("published"))
            it["published_iso"] = d.astimezone().isoformat(timespec="seconds") if d else None
        result.update(ok=True, count=len(items), items=items)
    except Exception as e:  # 單一來源失敗不影響其他來源
        result["error"] = f"{type(e).__name__}: {e}"[:300]
    result["elapsed_ms"] = int((time.time() - started) * 1000)
    return result


def build_jobs(cfg: dict) -> list[dict]:
    jobs = []
    since = int(time.time() - 3 * 86400)
    for layer in ("social", "media", "search"):
        for s in cfg["sources"].get(layer, []):
            if s["type"] == "google_news":
                for q in cfg["topic"].get("search_queries", []):
                    jobs.append({"id": f"{s['id']}:{q}", "name": f"{s['name']}「{q}」", "layer": layer,
                                 "type": s["type"], "url": s["url_template"].replace("{query}", urllib.parse.quote(q)),
                                 "query": q})
            else:
                jobs.append({**s, "layer": layer, "url": s["url"].replace("{since}", str(since))})
    return jobs


def keyword_hits(text: str, words: list[str]) -> list[str]:
    hits = []
    low = text.lower()
    for w in words:
        wl = w.lower()
        if re.fullmatch(r"[a-z0-9 .\-]+", wl):
            if re.search(r"(?<![a-z0-9])" + re.escape(wl) + r"(?![a-z0-9])", low):
                hits.append(w)
        elif wl in low:
            hits.append(w)
    return hits


def classify(item: dict, cfg: dict) -> tuple[float, str, list[str]]:
    """領域判定：以關鍵詞規則判斷是否屬於設定的主題（預設科技與 AI）。
    回傳 (相關度 0~1, 領域標籤, 命中的關鍵詞)。"""
    kw = cfg["topic"]["keywords"]
    # 以標題為主、摘要為輔；RSS 分類常含媒體自訂的頻道名稱，不列入判定
    title = item.get("title", "")
    summary = item.get("summary", "")
    strong = keyword_hits(title, kw["strong"])
    weak = keyword_hits(title, kw["weak"])
    s_strong = keyword_hits(summary, kw["strong"])
    s_weak = keyword_hits(summary, kw["weak"])
    score = min(1.0, 0.6 * len(strong) + 0.25 * len(weak) + 0.3 * len(s_strong) + 0.1 * len(s_weak))
    strong = strong or s_strong
    weak = weak or s_weak
    if strong:
        domain = "ai"
    elif weak:
        domain = "tech"
    else:
        domain = "other"
    return round(score, 3), domain, (strong + weak)[:8]


def host_matches(host: str, domains: list[str]) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def item_host(it: dict) -> str:
    """項目的實際來源網域。Google 新聞轉址無法直接看出媒體，改用 <source> 發布者名稱輔助判斷。"""
    return host_of(it.get("url", ""))


def reputation_of(it: dict, cfg: dict) -> str:
    """判斷來源信譽等級：official / primary / blog / media / social / aggregator / blacklisted。"""
    rep = cfg.get("reputation", {})
    host = item_host(it)
    pub = (it.get("publisher") or "") + " " + (split_publisher(it.get("title", ""))[1] or "")
    if host_matches(host, rep.get("blacklist_domains", [])):
        return "blacklisted"
    if any(k and k in pub for k in rep.get("blacklist_publisher_keywords", [])):
        return "blacklisted"
    if host_matches(host, rep.get("official_domains", [])):
        return "official"
    if host_matches(host, rep.get("primary_domains", [])):
        return "primary"
    if host_matches(host, rep.get("blog_domains", [])):
        return "blog"
    if it.get("reputation"):
        return it["reputation"]
    return "unknown"


def host_of(url: str) -> str:
    from urllib.parse import urlsplit
    h = urlsplit(url).netloc.lower()
    h = h[4:] if h.startswith("www.") else h
    return "x.com" if h in ("twitter.com", "mobile.twitter.com") else h


def publisher_of(m: dict) -> str:
    """社群來源的項目，發布者改用原文網域，而不是 Hacker News。"""
    pub = m.get("publisher") or split_publisher(m["title"])[1] or m["source_name"]
    if m.get("layer") == "social":
        h = host_of(m["url"])
        if h and "ycombinator.com" not in h:
            return h
    return pub


def dedupe(items: list[dict], threshold: float) -> list[list[dict]]:
    clusters: list[dict] = []
    by_url: dict[str, dict] = {}
    for it in items:
        cu = canonical_url(it["url"])
        nt = it["_norm_title"]
        target = by_url.get(cu)
        if target is None and nt:
            best, best_sim = None, 0.0
            for c in clusters:
                for t in c["titles"]:
                    s = title_similarity(nt, t)
                    if s > best_sim:
                        best, best_sim = c, s
            if best_sim >= threshold:
                target = best
        if target is None:
            target = {"items": [], "titles": set(), "urls": set()}
            clusters.append(target)
        target["items"].append(it)
        target["titles"].add(nt)
        target["urls"].add(cu)
        by_url.setdefault(cu, target)
    return [c["items"] for c in clusters]


def score_cluster(members: list[dict], cfg: dict) -> dict:
    sc = cfg["scoring"]
    w = sc["weights"]
    now = datetime.now(timezone.utc)

    # 代表項目：優先選非 Google 新聞轉址的原始網址，其次中文標題，其次較新
    rep_rank = {"official": 0, "primary": 0, "blog": 1, "media": 2, "social": 3, "unknown": 3, "aggregator": 4}

    def rep_key(it):
        is_gnews = "news.google.com" in it["url"]
        has_cjk = bool(re.search(r"[\u3400-\u9fff]", it["title"]))
        d = parse_date(it.get("published"))
        # 一手媒體與官方部落格優先當代表來源
        return (rep_rank.get(it.get("_reputation", "unknown"), 3), is_gnews, not has_cjk, -(d.timestamp() if d else 0))

    rep = sorted(members, key=rep_key)[0]
    layers = sorted({m["layer"] for m in members})
    source_ids = sorted({m["source_id"] for m in members})

    relevance = max(m["_relevance"] for m in members)
    domains = [m["_domain"] for m in members]
    domain = "ai" if "ai" in domains else ("tech" if "tech" in domains else "other")

    pops = []
    for m in members:
        if m["layer"] == "social":
            pts = m.get("points") or 0
            cm = m.get("comments") or 0
            pops.append(min(1.0, 0.7 * math.log1p(pts) / math.log1p(500) + 0.3 * math.log1p(cm) / math.log1p(300)))
    popularity = max(pops) if pops else sc["media_popularity_prior"]

    dates = [parse_date(m.get("published")) for m in members]
    dates = [d for d in dates if d]
    if dates:
        age_h = max(0.0, (now - max(dates)).total_seconds() / 3600)
        recency = 0.5 ** (age_h / sc["half_life_hours"])
    else:
        age_h, recency = None, 0.3

    cross = min(1.0, 0.5 * (len(layers) - 1) + 0.25 * (len(source_ids) - 1))
    layer_w = max(sc["layer_weight"].get(l, 0.5) for l in layers)
    rep_weights = cfg.get("reputation", {}).get("weights", {})
    reps = [m.get("_reputation", "unknown") for m in members]
    reputation = max(rep_weights.get(r, 0.7) for r in reps)
    best_rep = max(reps, key=lambda r: rep_weights.get(r, 0.7))

    total = (w["relevance"] * relevance + w["popularity"] * popularity + w["recency"] * recency
             + w["cross_source"] * cross + w["layer"] * layer_w + w.get("reputation", 0) * reputation)

    title, pub_from_title = split_publisher(rep["title"])
    publisher = publisher_of(rep)
    if publisher == rep.get("source_name") and pub_from_title:
        publisher = pub_from_title
    urls = []
    for m in sorted(members, key=rep_key):
        if m["url"] not in [u["url"] for u in urls]:
            urls.append({"url": m["url"], "source": m["source_name"], "layer": m["layer"],
                         "publisher": publisher_of(m)})
        discussion_url = rep.get("discussion_url") or next((x["discussion_url"] for x in members if x.get("discussion_url")), None)
        if discussion_url and discussion_url not in [u["url"] for u in urls]:
            urls.append({"url": discussion_url, "source": "Hacker News", "layer": "social", "publisher": "Hacker News 討論串"})
    cid = short_hash(canonical_url(rep["url"]) + "|" + rep["_norm_title"], 10)
    return {
        "id": cid,
        "title": title,
        "url": rep["url"],
        "publisher": publisher,
        "published": max(dates).astimezone().isoformat(timespec="seconds") if dates else None,
        "age_hours": round(age_h, 1) if age_h is not None else None,
        "domain": domain,
        "category": "news",
        "reputation": best_rep,
        "layers": layers,
        "sources": source_ids,
        "mentions": len(members),
        "social": {"points": max([m.get("points") or 0 for m in members] or [0]),
                   "comments": max([m.get("comments") or 0 for m in members] or [0])} if "social" in layers else None,
        "keywords": sorted({k for m in members for k in m["_keywords"]})[:8],
        "summary": next((m["summary"] for m in members if m.get("summary")), "")[:300],
        "score": round(total, 4),
        "score_breakdown": {"relevance": relevance, "popularity": round(popularity, 3), "recency": round(recency, 3),
                            "cross_source": round(cross, 3), "layer": layer_w,
                            "reputation": round(reputation, 3)},
        "urls": urls,
        "member_titles": sorted({m["title"] for m in members}),
    }


def main() -> int:
    cfg = load_config()
    jobs = build_jobs(cfg)
    log(f"[fetch] 開始抓取 {len(jobs)} 個來源…")
    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(lambda j: fetch_source(j, cfg), jobs))

    all_items = []
    for r in results:
        status = f"OK {r['count']} 筆" if r["ok"] else f"失敗：{r['error']}"
        log(f"  - [{r['layer']}] {r['name']}: {status}")
        all_items.extend(r["items"])

    feeds = {
        "generated_at": iso_now(),
        "topic": cfg["topic"]["name"],
        "sources": [{k: v for k, v in r.items() if k != "items"} for r in results],
        "layers": {layer: {"sources": sum(1 for r in results if r["layer"] == layer),
                           "ok": sum(1 for r in results if r["layer"] == layer and r["ok"]),
                           "items": sum(r["count"] for r in results if r["layer"] == layer)}
                   for layer in ("social", "media", "search")},
        "total_items": len(all_items),
        "items": all_items,
    }
    DATA.mkdir(parents=True, exist_ok=True)
    (DATA / "feeds.json").write_text(json.dumps(feeds, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    ok_layers = {r["layer"] for r in results if r["ok"]}
    if not all_items:
        log("[fetch] 所有來源都沒有取得資料")
        (DATA / "hot.json").write_text(json.dumps({"generated_at": iso_now(), "candidates": []}, ensure_ascii=False, indent=2), encoding="utf-8")
        return 1

    max_age = cfg["fetch"]["max_age_hours"]
    now = datetime.now(timezone.utc)
    fresh = []
    blacklisted = 0
    for it in all_items:
        d = parse_date(it.get("published"))
        if d and (now - d).total_seconds() / 3600 > max_age:
            continue
        it["_reputation"] = reputation_of(it, cfg)
        if it["_reputation"] == "blacklisted":
            blacklisted += 1
            continue
        it["_norm_title"] = normalize_title(it["title"])
        it["_relevance"], it["_domain"], it["_keywords"] = classify(it, cfg)
        fresh.append(it)

    clusters = dedupe(fresh, cfg["scoring"]["dedupe_title_similarity"])
    scored = [score_cluster(c, cfg) for c in clusters]
    relevant = [c for c in scored if c["score_breakdown"]["relevance"] >= cfg["scoring"]["min_relevance"]]
    relevant.sort(key=lambda c: c["score"], reverse=True)
    limit = cfg["scoring"]["hot_limit"]
    hot = relevant[:limit]
    for i, c in enumerate(hot, 1):
        c["rank"] = i

    out = {
        "generated_at": iso_now(),
        "topic": cfg["topic"]["name"],
        "stats": {
            "raw_items": len(all_items),
            "fresh_items": len(fresh),
            "blacklisted_dropped": blacklisted,
            "clusters_after_dedupe": len(clusters),
            "duplicates_merged": len(fresh) - len(clusters),
            "topic_relevant": len(relevant),
            "candidates": len(hot),
            "ok_layers": sorted(ok_layers),
            "failed_sources": [r["id"] for r in results if not r["ok"]],
        },
        "scoring": cfg["scoring"],
        "candidates": hot,
    }
    (DATA / "hot.json").write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    s = out["stats"]
    log(f"[fetch] 剔除黑名單來源 {s['blacklisted_dropped']} 筆；News 候選依分數排序")
    log(f"[fetch] 原始 {s['raw_items']} 筆 → 去重後 {s['clusters_after_dedupe']} 組 → 符合主題 {s['topic_relevant']} 組 → 候選 {s['candidates']} 筆")
    log(f"[fetch] 已寫入 {DATA / 'feeds.json'} 與 {DATA / 'hot.json'}")
    for c in hot[:5]:
        log(f"    #{c['rank']} [{c['score']:.3f}] ({'/'.join(c['layers'])}; {c['category']}; {c['reputation']}) {c['title']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
