"""逐句翻譯／逐句改寫的偵測：用跨語言 embedding 模型比對文章與原文，只產生警告。

單句意思相近很正常；連續多句都相近、而且順序和原文一致，才標出來交給人看。
embedding 模型只把句子轉成向量，不會產生文字。
"""
from __future__ import annotations

import json
import re
import urllib.request

LINE_NOISE = re.compile(r"(?m)^(#+ .*|\s*(-{3,}|\*{3,}|_{3,})\s*|>.*(編按：|MOCK).*)$")
CJK_END = r"(?<=[。！？；])"
LATIN_END = r"(?<=[.!?])[\"”’」]?\s+"


def strip_markup(text: str) -> str:
    text = re.sub(r"\]\([^)]*\)", "]", text)
    text = re.sub(r"</?[A-Za-z][^>]*>", "", text)
    return re.sub(r"https?://[^\s\u3000-\u9fff\uff00-\uffef]+", " ", text)


def article_sentences(body: str) -> list[str]:
    body = re.split(r"(?m)^##\s*(?:資料來源|參考資料)\s*$", body)[0]
    text = re.sub(r"[\[\]*`]", "", strip_markup(LINE_NOISE.sub("", body)))
    parts = (s.strip(" -\n") for s in re.split(CJK_END + r"|\n+", text))
    return [s for s in parts if len(s) >= 12]


def source_sentences(text: str) -> list[str]:
    parts = (s.strip() for line in strip_markup(text).splitlines()
             for s in re.split(LATIN_END + "|" + CJK_END, line))
    # A Chinese sentence carries the same meaning in far fewer characters
    return [s for s in parts if len(s) >= (12 if re.search(r"[\u3400-\u9fff]", s) else 25)]


def embed(sentences: list[str], base_url: str, model: str, timeout: int) -> list[list[float]]:
    """Return one normalized vector per sentence, using Ollama."""
    out: list[list[float]] = []
    for i in range(0, len(sentences), 64):
        req = urllib.request.Request(
            base_url.rstrip("/") + "/api/embed",
            data=json.dumps({"model": model, "input": sentences[i : i + 64]}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            out += json.loads(resp.read().decode("utf-8"))["embeddings"]
    if len(out) != len(sentences):
        raise ValueError("embedding 數量與句數不符")
    return out


def ordered_runs(article: list[list[float]], source: list[list[float]], min_similarity: float,
                 max_gap: int, min_run: int) -> list[tuple[int, int]]:
    """Find (first, last) article sentences that follow the source sentence by sentence."""
    length: dict[int, int] = {}  # source index -> length of the run ending there
    best = []  # longest run ending at each article sentence
    for a in article:
        current = {}
        for j, s in enumerate(source):
            if sum(x * y for x, y in zip(a, s)) >= min_similarity:
                current[j] = 1 + max((length.get(k, 0) for k in range(j - max_gap, j + 1)), default=0)
        length = current
        best.append(max(current.values(), default=0))
    runs: list[tuple[int, int]] = []
    for end in range(len(best) - 1, -1, -1):
        if best[end] >= min_run and (not runs or end < runs[-1][0]):
            runs.append((end - best[end] + 1, end))
    return runs[::-1]


def translation_warnings(body: str, source_text: str, cfg: dict, base_url: str, embed_fn=embed) -> list[str]:
    article, source = article_sentences(body), source_sentences(source_text)
    if not article or not source:
        return ["警告：沒有可比對的句子，未檢查逐句翻譯"]
    try:
        vectors = embed_fn(article + source, base_url, cfg["model"], cfg["timeout_seconds"])
    except Exception as e:
        return [f"警告：無法使用 {cfg['model']}（{type(e).__name__}），未檢查逐句翻譯，請人工確認"]
    runs = ordered_runs(vectors[: len(article)], vectors[len(article):],
                        cfg["min_similarity"], cfg["max_gap"], cfg["min_run"])
    return [f"警告：連續 {last - first + 1} 句的意思與順序都和原文相同，疑似逐句翻譯或改寫，請人工確認："
            f"「{article[first][:24]}…」到「{article[last][:24]}…」" for first, last in runs]
