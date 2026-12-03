"""多轮改写：实体抽取与兜底补全的单元测试。

这两件事是确定性的，不需要模型、不联网——也正是把它们抽成纯函数的原因：
多轮那 64% 的短板，改完之后必须能靠测试守住，而不是靠"再跑一次 eval 看看"。
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from contextlib import contextmanager

import querying.query_rewrite as qr
from agent.orchestrator import Agent
from querying.query_rewrite import QueryRewriter, extract_entities, preserve_entities


class TestExtractEntities(unittest.TestCase):
    def test_finds_code_clause_and_doc(self):
        text = "上一轮问的是 E1017，在《智云平台故障排查手册》第 3.2 条，处理时限 5 个工作日"
        found = extract_entities(text)
        self.assertIn("E1017", found)
        self.assertIn("《智云平台故障排查手册》", found)
        self.assertTrue(any("5 个工作日" in x for x in found))

    def test_dedup_and_cap(self):
        text = "E1017 E1017 第1条 第2条 第3条 第4条 第5条 第6条"
        found = extract_entities(text)
        self.assertEqual(len(found), len(set(found)))
        self.assertLessEqual(len(found), 5)

    def test_empty_text(self):
        self.assertEqual(extract_entities(""), [])


class TestPreserveEntities(unittest.TestCase):
    def test_appends_missing(self):
        out = preserve_entities("它怎么申请", ["E1017"])
        self.assertIn("E1017", out)
        self.assertTrue(out.startswith("它怎么申请"))

    def test_keeps_existing(self):
        q = "E1017 怎么处理"
        self.assertEqual(preserve_entities(q, ["E1017"]), q)

    def test_case_and_space_insensitive(self):
        # 大小写、空格不同也算"已有"，不该重复追加
        q = "e1017 怎么处理"
        self.assertEqual(preserve_entities(q, ["E1017"]), q)

    def test_no_entities_noop(self):
        self.assertEqual(preserve_entities("它怎么申请", []), "它怎么申请")


@contextmanager
def _fake_timed(*args, **kwargs):
    yield {}


class _FakeChain:
    """记录模型实际收到的 payload，返回一个"忘了实体"的改写结果"""

    def __init__(self):
        self.payload = None

    def invoke(self, payload):
        self.payload = payload
        return "它怎么申请"


class TestNeedRewrite(unittest.TestCase):
    """多轮 64% 的根因是"省略式追问没触发改写"，这组用例就是守这条规则。"""

    def setUp(self):
        self.agent = Agent.__new__(Agent)  # 不构造模型，只测规则

    def test_ellipsis_without_history(self):
        # 首轮没有上文，短问题也是完整问题，不该改写
        self.assertFalse(self.agent._need_rewrite("侧方停车呢？", has_history=False))

    def test_ellipsis_with_history(self):
        self.assertTrue(self.agent._need_rewrite("侧方停车呢？", has_history=True))
        self.assertTrue(self.agent._need_rewrite("跨年度的费用呢？", has_history=True))
        self.assertTrue(self.agent._need_rewrite("那三万和三十万分别由谁审批？", has_history=True))

    def test_short_followup_without_marker(self):
        # 「一线城市每晚最多多少？」没有"呢"也不以"那"开头，但只有 12 字，仍应改写
        self.assertTrue(self.agent._need_rewrite("一线城市每晚最多多少？", has_history=True))

    def test_long_complete_followup(self):
        q = "请问公司在员工出差期间的住宿费用报销标准具体是怎么规定的？"
        self.assertFalse(self.agent._need_rewrite(q, has_history=True))

    def test_pronoun_always_rewrites(self):
        self.assertTrue(self.agent._need_rewrite("它需要多久？", has_history=False))


class TestRewriteHint(unittest.TestCase):
    def setUp(self):
        # timed 会写调用账本，单测里替换成空实现，避免碰数据库
        self._orig_timed = qr.timed
        qr.timed = _fake_timed

        self.rewriter = QueryRewriter.__new__(QueryRewriter)  # 跳过 __init__，不构造真模型
        self.rewriter._llm = type("L", (), {"model_name": "fake"})()
        self.rewriter._chain = _FakeChain()

    def tearDown(self):
        qr.timed = self._orig_timed

    def test_hint_goes_into_prompt(self):
        self.rewriter.rewrite(
            "那它需要多久", [], entity_hint="上一轮问题：E1017 是什么", entities=["E1017"]
        )
        self.assertIn("E1017", self.rewriter._chain.payload["hint"])
        self.assertIn("上一轮上下文", self.rewriter._chain.payload["hint"])

    def test_missing_entity_is_restored(self):
        out = self.rewriter.rewrite("那它需要多久", [], entity_hint="E1017", entities=["E1017"])
        self.assertIn("E1017", out)

    def test_without_hint_behaves_as_before(self):
        out = self.rewriter.rewrite("那它需要多久", [])
        self.assertEqual(out, "它怎么申请")
        self.assertEqual(self.rewriter._chain.payload["hint"], "")


class TestAlternativeKeywords(unittest.TestCase):
    """断言支持同义写法：中文数字与阿拉伯数字混写时不该假失败。"""

    def test_numeric_alternatives(self):
        from eval.metrics import answer_pass

        case = {"must_contain": [["五次", "5次"], ["三十", "30"]]}
        self.assertTrue(answer_pass(case, "连续输错5次密码，锁定30分钟。"))
        self.assertTrue(answer_pass(case, "连续五次输错，锁定三十分钟。"))
        self.assertFalse(answer_pass(case, "连续输错，未锁定。"))


if __name__ == "__main__":
    unittest.main()
