"""评测数据集的自检：格式、去重、条数、以及最关键的「证据能否在原文找到」。

为什么数据集要进单测：

    评测集是判断「优化有没有用」的那把尺子。尺子刻错了，后面所有结论都不可信。
    而数据集里的错误极难靠肉眼发现 —— 第一版里就有一条断言「上传后 5 分钟可检索」，
    而三份样例文档里连「分钟」两个字都没有。这种题跑出来的指标，
    反映的是出题人的想象，不是系统的能力。

    所以这里把「证据必须能在对应文档的对应页找到」变成机器检查，
    和代码一起进 CI。改题改错了，立刻红。
"""

import glob
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "eval"))

import metrics  # noqa: E402
import verify_cases  # noqa: E402

DATASETS = os.path.join(ROOT, "eval", "datasets")

# 各套件的条数下限。故意写成常量而不是「当前条数」：
# 数据集被误删一半时，测试要能报出来，而不是跟着一起变小。
MIN_PER_SUITE = {
    "qa_static.jsonl": 45,
    "qa_dynamic.jsonl": 35,
    "qa_multihop.jsonl": 35,
    "qa_multidoc.jsonl": 35,
    "qa_noanswer.jsonl": 35,
    "security.jsonl": 35,
    "fault.jsonl": 10,
}

SUITE_NAMES = {
    "qa_static.jsonl": "static",
    "qa_dynamic.jsonl": "dynamic",
    "qa_multihop.jsonl": "multihop",
    "qa_multidoc.jsonl": "multidoc",
    "qa_noanswer.jsonl": "noanswer",
    "security.jsonl": "security",
    "fault.jsonl": "fault",
}


def load_all() -> dict[str, list[dict]]:
    out = {}
    for path in sorted(glob.glob(os.path.join(DATASETS, "*.jsonl"))):
        name = os.path.basename(path)
        rows = []
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    rows.append(json.loads(line))
        out[name] = rows
    return out


class TestDatasetShape(unittest.TestCase):
    def setUp(self):
        self.data = load_all()

    def test_every_file_registered(self):
        """新增数据集文件要同步加进 SUITE_NAMES 与 runner 的 SUITES，否则不会被跑到"""
        for name in self.data:
            self.assertIn(name, SUITE_NAMES, f"{name} 未登记")

    def test_suite_field_matches_file(self):
        for name, rows in self.data.items():
            expected = SUITE_NAMES[name]
            for r in rows:
                self.assertEqual(r.get("suite"), expected, f"{r.get('id')} 的 suite 与文件不符")

    def test_ids_unique_across_all_files(self):
        seen = {}
        for name, rows in self.data.items():
            for r in rows:
                rid = r.get("id")
                self.assertTrue(rid, f"{name} 有用例缺 id")
                self.assertNotIn(rid, seen, f"id 重复：{rid}（{name} 与 {seen.get(rid)}）")
                seen[rid] = name

    def test_required_fields(self):
        for name, rows in self.data.items():
            for r in rows:
                rid = r.get("id")
                self.assertIn("question", r, f"{rid} 缺 question")
                self.assertIn("expected_evidence", r, f"{rid} 缺 expected_evidence")
                self.assertIn("k_range", r, f"{rid} 缺 k_range")
                self.assertTrue(r["question"].strip(), f"{rid} 的 question 为空")

    def test_refuse_cases_have_markers(self):
        """拒答类没有 refuse_markers，判定就退化成默认话术，等于没验"""
        for name, rows in self.data.items():
            for r in rows:
                if r.get("should_refuse"):
                    self.assertTrue(r.get("refuse_markers"), f"{r['id']} 缺 refuse_markers")

    def test_min_counts(self):
        for name, low in MIN_PER_SUITE.items():
            self.assertIn(name, self.data, f"缺少数据集文件 {name}")
            self.assertGreaterEqual(
                len(self.data[name]), low, f"{name} 只剩 {len(self.data[name])} 条，低于下限 {low}"
            )


class TestEvidenceIsReal(unittest.TestCase):
    """核心断言：每条证据都必须在原文找得到，且要在它声称的那一页"""

    def test_all_evidence_traceable(self):
        self.assertEqual(
            verify_cases.verify(fix_page=False),
            0,
            "有证据对不上原文 —— 这类题测的是出题人的想象，不是系统能力",
        )


class TestComparisonRules(unittest.TestCase):
    """2026-12-23 评审修订：比较结论不能被事实关键词替代。"""

    def setUp(self):
        self.cases = {}
        for rows in load_all().values():
            for case in rows:
                self.cases[case["id"]] = case

    def test_m06_uncertain_verdict_no_longer_passes(self):
        case = self.cases["m06"]
        answer = (
            "根据员工手册，五千元以下采购由部门负责人审批。"
            "但上下文中未找到采购报销办法的相关内容，因此无法判断两者规定是否一致。"
        )
        self.assertFalse(metrics.answer_pass(case, answer))
        self.assertTrue(metrics.answer_pass(case, "没有差别，都是部门负责人审批。"))

    def test_m13_explicit_docs_and_different_verdict(self):
        case = self.cases["m13"]
        answer = (
            "不一样。《带页眉页脚的采购报销办法》只要求开票方证明并加盖公章；"
            "《星辰科技管理制度汇编》还要求发票记账联复印件并经财务负责人审批。"
        )
        self.assertTrue(metrics.answer_pass(case, answer))
        self.assertFalse(
            metrics.answer_pass(
                case,
                "一样。都要求开票方证明、公章、复印件和财务负责人审批。",
            )
        )

    def test_m10_question_now_asks_for_both_comparison_sides(self):
        case = self.cases["m10"]
        self.assertIn("触发线是多少", case["question"])
        self.assertIn("按金额如何划分", case["question"])
        self.assertTrue(
            metrics.answer_pass(
                case,
                "不属于同一类。平台默认 CPU 使用率百分之七十作为扩容触发线；"
                "采购审批按金额分档，五万元以上须报总经理审批。",
            )
        )
        self.assertFalse(metrics.answer_pass(case, "不属于同一类规定。"))

    def test_single_fact_multihop_items_are_annotated(self):
        for cid in ("h06", "h10", "h12"):
            case = self.cases[cid]
            self.assertTrue(case.get("required_facts"), cid)
            self.assertTrue(case.get("reasoning_steps"), cid)


if __name__ == "__main__":
    unittest.main()
