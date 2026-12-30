"""Offline tests. Run from the project root: .venv/bin/python -m unittest discover -s pipeline"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import llm  # noqa: E402
import qa  # noqa: E402
import translation  # noqa: E402
import write  # noqa: E402
from common import load_config  # noqa: E402

CFG = {"model": "fake", "timeout_seconds": 1, "min_similarity": 0.75, "min_run": 3, "max_gap": 3}


def axis(n):
    return [1.0 if i == n else 0.0 for i in range(10)]


class TranslationTest(unittest.TestCase):
    def runs(self, order):
        return translation.ordered_runs([axis(n) for n in order], [axis(n) for n in range(9)], 0.75, 3, 3)

    def test_same_order_is_flagged(self):
        self.assertEqual(self.runs([9, 0, 1, 3, 9]), [(1, 3)])
        self.assertEqual(self.runs([0, 1, 2, 9, 4, 5, 6]), [(0, 2), (4, 6)])

    def test_reordered_short_or_distant_matches_pass(self):
        for order in ([2, 1, 0], [0, 1, 9, 9], [0, 4, 8]):
            self.assertEqual(self.runs(order), [])

    def test_missing_model_is_reported(self):
        def fail(*_):
            raise OSError("offline")
        out = translation.translation_warnings("這是一個足夠長的中文測試句子。", "A long enough English source sentence.",
                                               CFG, "", fail)
        self.assertEqual(len(out), 1)
        self.assertIn("未檢查逐句翻譯", out[0])


class ExtractorTest(unittest.TestCase):
    def extract(self, html):
        ex = write.ArticleExtractor()
        ex.feed(html)
        ex.close()
        return ex.paras_article

    def test_unclosed_paragraphs_are_kept(self):
        a, b = "First paragraph " * 4, "Second paragraph " * 4
        expected = [a.strip(), b.strip()]
        self.assertEqual(self.extract(f"<article><p>{a}<p>{b}</article>"), expected)
        self.assertEqual(self.extract(f"<article><p>{a}</p><p>{b}</p></article>"), expected)


class MockAndModelTest(unittest.TestCase):
    def test_long_or_quoted_titles_pass_quote_rules(self):
        cand = {"publisher": "X", "layers": ["media"], "score": 0.5}
        for title in ("Very long headline " * 10, "長標題" * 40, "He said “" + "long words " * 12 + "” today"):
            body = write.normalize_body(write.mock_article({**cand, "title": title}, {}, [], "AI")["body"])
            self.assertEqual(qa.plagiarism(body, "", load_config()["qa"], True)[0], [])

    def test_embedding_models_are_not_used_for_writing(self):
        tags = {"models": [{"name": "bge-m3", "details": {"family": "bert"}},
                           {"name": "writer", "details": {"family": "qwen35"}}]}
        with mock.patch.object(llm, "_get_json", return_value=tags):
            self.assertEqual(llm.ollama_models("http://x"), ["writer"])


class EditorNoteTest(unittest.TestCase):
    NOTE = "> 編按：本文綜合整理自 [來源](https://example.com/a) 等公開資料。"
    MOCK_LINE = "> **MOCK 模擬稿：僅用於測試流程。**"

    def run_check(self, opening, is_mock=False, enabled=True, slug="editor-note-test"):
        import copy
        import tempfile
        from pathlib import Path
        from unittest import mock as umock

        import yaml

        cfg = copy.deepcopy(qa.load_config())
        cfg["qa"]["require_editor_note"] = enabled
        sections = ["事件經過", "為什麼這件事重要", "數據解讀與質疑", "觀點總結"]
        filler = "資料顯示調查仍在進行，各方後續說明有待進一步確認。" * 9
        body = opening + "\n\n"
        for i, title in enumerate(sections):
            if i in (1, 2):
                body += "---\n\n"
            body += f"## {title}\n\n{filler}\n\n"
        body += "## 資料來源\n\n- [來源](https://example.com/a)\n"
        fm = {
            "title": "編按檢查使用的測試文章",
            "description": "測試文章描述",
            "pubDate": "2026-12-30T08:00:00+08:00",
            "slug": slug,
            "lang": "zh-TW",
            "sources": [{"name": "來源", "url": "https://example.com/a"}],
            "sourceUrl": "https://example.com/a",
            "cover": f"/covers/{slug}.svg",
            "generatedBy": "mock" if is_mock else "grok-bot",
            "mock": is_mock,
        }
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / slug
            folder.mkdir()
            (folder / "index.md").write_text(
                "---\n" + yaml.safe_dump(fm, allow_unicode=True) + "---\n" + body,
                encoding="utf-8",
            )
            (folder / "cover.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>', encoding="utf-8")
            (folder / "source_text.txt").write_text(
                "Completely unrelated source material used only for testing purposes. " * 5,
                encoding="utf-8",
            )
            with umock.patch.object(qa, "load_config", return_value=cfg):
                result = qa.check_local(folder)
                if Path(qa.__file__).parent.name == "news":
                    site = Path(tmp) / "site"
                    covers = site / "public" / "covers"
                    covers.mkdir(parents=True)
                    (covers / f"{slug}.svg").write_text(
                        '<svg xmlns="http://www.w3.org/2000/svg"/>', encoding="utf-8"
                    )
                    article = site / f"{slug}.md"
                    article.write_text((folder / "index.md").read_text(encoding="utf-8"), encoding="utf-8")
                    with umock.patch.object(qa, "ROOT", site), umock.patch.object(qa, "COVERS", covers):
                        self.assertEqual(qa.check(article), result)
        return result

    def assert_note_failure(self, result):
        code, reasons = result
        self.assertEqual(code, 4, reasons)
        self.assertTrue(any("正文開頭缺少編按" in r for r in reasons), reasons)

    def test_opening_editor_note_passes(self):
        for opening in (self.NOTE, "\n\n   \n" + self.NOTE):
            with self.subTest(opening=opening):
                self.assertEqual(self.run_check(opening), (0, []))

    def test_missing_or_misplaced_editor_note_fails(self):
        fence = chr(96) * 3
        for opening in (
            "",
            "這是前言。\n\n" + self.NOTE,
            "編按：本文綜合整理自 [來源](https://example.com/a)。",
            "> 來源說明：" + self.NOTE,
            "> **編按**：本文綜合整理自公開資料。",
            fence + "\n" + self.NOTE + "\n" + fence,
        ):
            with self.subTest(opening=opening):
                self.assert_note_failure(self.run_check(opening))

    def test_disabled_editor_note_rule_passes(self):
        self.assertEqual(self.run_check("", enabled=False), (0, []))

    def test_mock_articles_need_editor_note(self):
        self.assertEqual(self.run_check(self.NOTE + "\n\n" + self.MOCK_LINE, is_mock=True), (0, []))
        self.assertEqual(self.run_check(self.MOCK_LINE + "\n>\n" + self.NOTE, is_mock=True), (0, []))
        self.assert_note_failure(self.run_check(self.MOCK_LINE, is_mock=True))
        self.assert_note_failure(self.run_check(self.MOCK_LINE + "\n>\n" + self.NOTE, is_mock=False))

    def test_former_legacy_article_needs_editor_note(self):
        slug = "2026-12-28-1-625-5eb182"
        self.assertEqual(self.run_check(self.NOTE, slug=slug), (0, []))
        self.assert_note_failure(self.run_check("", slug=slug))



if __name__ == "__main__":
    unittest.main()
