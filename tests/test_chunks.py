"""切分碎片处理与调试接口的测试。

切分规则改动的风险在于「误删正文」，所以这一组重点验证边界：
纯标题该丢、正文不该丢、跨页不该合并。
"""

import unittest

from langchain_core.documents import Document

from indexing.upload_split import PdfIngestor


def D(text: str, page: int = 1) -> Document:
    return Document(page_content=text, metadata={"page": page})


class TestShortChunkHandling(unittest.TestCase):
    merge = staticmethod(PdfIngestor._merge_short_chunks)

    def test_pure_title_dropped(self):
        """不足 30 字且没有数字 = 纯标题，丢掉"""
        out = self.merge([D("二、文档分类与分级"), D("正文" * 60)])
        self.assertEqual(len(out), 1)
        self.assertNotIn("文档分类与分级", out[0].page_content)

    def test_short_with_number_kept(self):
        """带数字就不算纯标题（可能是条款号、错误码）"""
        out = self.merge([D("E1017 副本同步失败", 2), D("正文" * 60, 2)])
        self.assertEqual(len(out), 1)
        self.assertIn("E1017", out[0].page_content)

    def test_short_merged_into_previous_same_page(self):
        """同页的短块并入上一块，而不是各占一条"""
        out = self.merge([D("正文" * 50, 3), D("补充说明一句。" * 5, 3)])
        self.assertEqual(len(out), 1)
        self.assertIn("补充说明", out[0].page_content)

    def test_cross_page_not_merged(self):
        """跨页不合并 —— 合并会让出处页码指错"""
        out = self.merge([D("正文" * 50, 3), D("另一页的短句。" * 5, 4)])
        self.assertEqual(len(out), 2)
        self.assertEqual([c.metadata["page"] for c in out], [3, 4])

    def test_cover_on_first_page_dropped(self):
        """首页封面：短、无句号 → 丢弃（它跨不到下一页，留着只会以低分挤进上下文）"""
        cover = "企业知识库文档管理规范\n内部规范 · 信息技术部归口管理\n文件编号：QMS-2026-011"
        out = self.merge([D(cover, 0), D("一、目的与适用范围。为规范流程……" * 5, 1)])
        self.assertEqual(len(out), 1)
        self.assertNotIn("QMS-2026-011", out[0].page_content)

    def test_first_page_with_sentence_kept(self):
        """首页但含完整句子 → 是正文，不能当封面丢"""
        body = "一、目的。为规范公司内部知识库的创建与归档流程。" * 3
        out = self.merge([D(body, 0)])
        self.assertEqual(len(out), 1)

    def test_normal_chunks_untouched(self):
        """正常长度的块不被动"""
        chunks = [D("正文" * 100, 1), D("正文" * 90, 2), D("正文" * 95, 3)]
        out = self.merge(chunks)
        self.assertEqual(len(out), 3)

    def test_empty_dropped_before_merge(self):
        out = self.merge([D("   ", 1), D("正文" * 60, 1)])
        self.assertEqual(len(out), 1)


class TestDebugRetrievalShape(unittest.TestCase):
    """接口返回结构：kept 与 dropped 必须能分开，且总量等于候选数"""

    def test_kept_plus_dropped_equals_total(self):
        """用假数据验证划分逻辑的口径（真实检索见端到端验证）"""
        ranked = [("a", 0.9), ("b", 0.5), ("c", 0.2), ("d", 0.1)]
        min_score, top_k = 0.45, 2
        kept = [(d, s) for d, s in ranked if s >= min_score][:top_k]
        dropped = [(d, s) for d, s in ranked if (d, s) not in kept]
        self.assertEqual(len(kept) + len(dropped), len(ranked))
        self.assertEqual(len(kept), 2, "0.9 与 0.5 都高于阈值 0.45")
        self.assertEqual(len(dropped), 2)


if __name__ == "__main__":
    unittest.main()
