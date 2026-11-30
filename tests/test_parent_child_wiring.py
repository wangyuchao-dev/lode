"""父子分块的接线测试：建库分流、父块展开、去重。

这一组验证「文档够大才走父子分块」这条边界，以及展开后不会重复占预算。
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from langchain_core.documents import Document

from config.setting import QaConfig
from indexing.upload_split import PdfIngestor
from querying.pipeline import RagPipeline
from querying.retrank import RetrievedEvidence


def D(text, page=1, **meta):
    m = {"page": page}
    m.update(meta)
    return Document(page_content=text, metadata=m)


class TestSplitRouting(unittest.TestCase):
    """文档够大走父子分块，小文档走普通切分"""

    def test_small_doc_uses_plain_split(self):
        cfg = QaConfig()
        cfg.parent_child_min_chars = 10**9  # 抬高阈值，强制走普通切分
        chunks, _ = PdfIngestor(cfg).ingest_with_stats("samples/01-企业知识库文档管理规范.pdf")
        self.assertTrue(chunks)
        self.assertFalse(any(c.metadata.get("parent_id") for c in chunks))

    def test_large_doc_uses_parent_child(self):
        cfg = QaConfig()
        cfg.parent_child_min_chars = 1000
        path = "samples/07-星辰科技管理制度汇编.pdf"
        if not os.path.exists(path):
            self.skipTest("缺大样例（scripts/make_large_doc.py 生成）")
        chunks, stats = PdfIngestor(cfg).ingest_with_stats(path)
        self.assertGreater(stats["kept_chars"], 1000)
        self.assertTrue(all(c.metadata.get("parent_id") for c in chunks))
        self.assertTrue(all(c.metadata.get("parent_text") for c in chunks))

    def test_parent_is_larger_than_child(self):
        """父块必须比子块大，否则展开没有意义"""
        cfg = QaConfig()
        cfg.parent_child_min_chars = 1000
        path = "samples/07-星辰科技管理制度汇编.pdf"
        if not os.path.exists(path):
            self.skipTest("缺大样例")
        chunks, _ = PdfIngestor(cfg).ingest_with_stats(path)
        sample = chunks[5]
        self.assertGreater(len(sample.metadata["parent_text"]), len(sample.page_content))

    def test_switch_off(self):
        cfg = QaConfig()
        cfg.parent_child_enabled = False
        cfg.parent_child_min_chars = 1
        chunks, _ = PdfIngestor(cfg).ingest_with_stats("samples/01-企业知识库文档管理规范.pdf")
        self.assertFalse(any(c.metadata.get("parent_id") for c in chunks))


class TestParentExpansion(unittest.TestCase):
    """精排组装证据时，用父块正文替换子块"""

    def test_evidence_uses_parent_text(self):
        # 直接测 to_evidence 的替换行为，绕开精排模型调用
        from querying.retrank import RerankPipeline

        rp = RerankPipeline(QaConfig())
        doc = D(
            "子块内容", page=3, parent_id="p1", parent_text="父块完整正文", parent_title="第四章"
        )
        ev, ctx = rp.to_evidence([(doc, 0.9)])
        self.assertEqual(ev[0].content, "父块完整正文")
        self.assertEqual(ev[0].parent_id, "p1")
        self.assertEqual(ev[0].parent_title, "第四章")
        self.assertIn("父块完整正文", ctx)

    def test_evidence_without_parent_keeps_original(self):
        from querying.retrank import RerankPipeline

        rp = RerankPipeline(QaConfig())
        doc = D("普通切分的块", page=2)
        ev, _ = rp.to_evidence([(doc, 0.8)])
        self.assertEqual(ev[0].content, "普通切分的块")
        self.assertIsNone(ev[0].parent_id)


class TestDedupe(unittest.TestCase):
    """同一父块只留一份"""

    def test_dedupe_by_parent(self):
        evs = [
            RetrievedEvidence(content="A", source="s", page=1, score=0.9, parent_id="p1"),
            RetrievedEvidence(content="A", source="s", page=1, score=0.8, parent_id="p1"),
            RetrievedEvidence(content="B", source="s", page=2, score=0.7, parent_id="p2"),
        ]
        out = RagPipeline._dedupe_by_parent(evs)
        self.assertEqual(len(out), 2)
        self.assertEqual([e.parent_id for e in out], ["p1", "p2"])
        self.assertEqual(out[0].score, 0.9, "保留分数最高的那条")

    def test_no_parent_id_untouched(self):
        evs = [
            RetrievedEvidence(content="A", source="s", page=1, score=0.9),
            RetrievedEvidence(content="B", source="s", page=2, score=0.8),
        ]
        self.assertEqual(len(RagPipeline._dedupe_by_parent(evs)), 2)


class TestBudgetDrivenSelection(unittest.TestCase):
    """条数由预算决定，top_k 只做上限保护"""

    def _pipe(self, budget=2600):
        cfg = QaConfig()
        cfg.context_budget = budget
        pipe = RagPipeline.__new__(RagPipeline)
        pipe._config = cfg
        return pipe

    def _ev(self, chars, score=0.9, parent_id=None):
        return RetrievedEvidence(
            content="测" * chars, source="s.pdf", page=1, score=score, parent_id=parent_id
        )

    def test_budget_stops_before_max_items(self):
        """父块很大时，预算先满，不会硬塞到 max_items"""
        pipe = self._pipe(budget=2000)
        evs = [self._ev(900, 0.9), self._ev(900, 0.8), self._ev(900, 0.7)]
        kept, _, stats = pipe._fit_budget(evs, max_items=3)
        self.assertLess(len(kept), 3, "两个 900 字父块就该撑满 2000 预算")
        self.assertLessEqual(stats["used_tokens"], 2000)

    def test_max_items_caps_small_chunks(self):
        """小块文档：预算很宽裕，但条数不能无限涨"""
        pipe = self._pipe(budget=100000)
        evs = [self._ev(50, 0.9 - i * 0.01) for i in range(10)]
        kept, _, _ = pipe._fit_budget(evs, max_items=3)
        self.assertEqual(len(kept), 3)

    def test_always_keeps_at_least_one(self):
        """预算再小也要留一条 —— 全丢等于告诉用户「没有」"""
        pipe = self._pipe(budget=10)
        kept, _, _ = pipe._fit_budget([self._ev(900)], max_items=3)
        self.assertEqual(len(kept), 1)


class TestEvidenceRender(unittest.TestCase):
    def test_includes_parent_title(self):
        from querying.pipeline import _render_evidence

        ev = RetrievedEvidence(
            content="正文", source="a.pdf", page=2, score=0.9, parent_title="第四章 费用报销"
        )
        line = _render_evidence(ev, 1).split("\n")[0]
        self.assertIn("第四章 费用报销", line)
        self.assertIn("第3页", line)

    def test_without_title_unchanged(self):
        from querying.pipeline import _render_evidence

        ev = RetrievedEvidence(content="正文", source="a.pdf", page=0, score=0.9)
        line = _render_evidence(ev, 1).split("\n")[0]
        self.assertEqual(line, "[证据1 | 来源：a.pdf | 第1页]")


if __name__ == "__main__":
    unittest.main()
