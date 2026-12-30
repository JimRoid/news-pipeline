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


if __name__ == "__main__":
    unittest.main()
