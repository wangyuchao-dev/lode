"""统计口径的单测：区间、配对差、McNemar。

为什么这些也要测：
    统计代码写错了不会报错，只会安静地给出一个窄了的区间 ——
    然后所有「差异显著」的结论都建立在一行错误的公式上。
    这类错误比业务逻辑的 bug 危险，因为没人会去手算 125 条题的标准差来核对。
"""

import math
import os
import statistics
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "eval"))

import metrics  # noqa: E402
import stats  # noqa: E402


class TestWilson(unittest.TestCase):
    def test_known_value(self):
        """8/10 的 Wilson 区间应约为 [0.49, 0.94]，与教科书一致。"""
        lo, hi = stats.wilson_interval(8, 10)
        self.assertAlmostEqual(lo, 0.490, places=3)
        self.assertAlmostEqual(hi, 0.943, places=3)

    def test_zero_success_is_not_certain(self):
        """0/10 不能给出 [0, 0] —— 那等于宣称「我确知是 0%」。

        Wald 在这里正好会塌成一个点，这是不用 Wald 的唯一理由。
        """
        lo, hi = stats.wilson_interval(0, 10)
        self.assertEqual(lo, 0.0)
        self.assertGreater(hi, 0.2)
        self.assertLess(hi, 0.35)

    def test_all_success_is_not_certain(self):
        """12/12 同理：下界要明显低于 1，不能报成 100% 铁板钉钉。"""
        lo, hi = stats.wilson_interval(12, 12)
        self.assertEqual(hi, 1.0)
        self.assertLess(lo, 0.8)

    def test_empty_sample(self):
        self.assertEqual(stats.wilson_interval(0, 0), (0.0, 1.0))


class TestPairedDelta(unittest.TestCase):
    def test_hand_computed(self):
        """10 条题：修好 3、弄坏 1、其余不动。手算 mean=0.2、SE=0.2、半宽≈0.45。"""
        prev = {f"c{i}": True for i in range(10)}
        for i in (0, 1, 2):
            prev[f"c{i}"] = False  # 上版错，这版对 → 修好
        curr = dict.fromkeys(prev, True)
        curr["c9"] = False  # 上版对，这版错 → 弄坏

        d = stats.paired_delta(prev, curr)
        self.assertEqual(d["n"], 10)
        self.assertEqual(d["fixed"], 3)
        self.assertEqual(d["broke"], 1)
        self.assertAlmostEqual(d["gain"], 0.2, places=6)
        self.assertAlmostEqual(d["se"], 0.2, places=6)
        # t(0.975, df=9) = 2.262 → 半宽 = 0.4524
        self.assertAlmostEqual(d["half"], 0.4524, places=3)
        self.assertLess(d["lo"], 0.0)  # 区间跨 0 → 不能声称显著
        self.assertGreater(d["hi"], 0.0)

    def test_no_change_has_zero_variance(self):
        prev = {"a": True, "b": False}
        d = stats.paired_delta(prev, dict(prev))
        self.assertEqual(d["gain"], 0.0)
        self.assertTrue(d["zero_var"])

    def test_all_fixed_is_degenerate(self):
        """全修好时样本内没有变异，不能把区间当成 [100%, 100%] 的可信结论。"""
        prev = {"a": False, "b": False, "c": False}
        curr = {"a": True, "b": True, "c": True}
        d = stats.paired_delta(prev, curr)
        self.assertEqual(d["fixed"], 3)
        self.assertAlmostEqual(d["gain"], 1.0)
        self.assertTrue(d["zero_var"])

    def test_disjoint_case_sets(self):
        """没有共同用例时返回 None，而不是拿 0 冒充「没变化」。"""
        d = stats.paired_delta({"a": True}, {"b": True})
        self.assertEqual(d["n"], 0)
        self.assertIsNone(d["gain"])

    def test_single_case(self):
        """1 条题算不出标准差 —— 必须明说算不出。"""
        d = stats.paired_delta({"a": False}, {"a": True})
        self.assertEqual(d["n"], 1)
        self.assertIsNone(d["se"])


class TestMcNemar(unittest.TestCase):
    def test_all_fixed_is_significant(self):
        """修好 14 条、弄坏 0 条：p = 2 × 0.5^14 ≈ 0.0001。"""
        prev = {f"c{i}": False for i in range(14)}
        curr = {f"c{i}": True for i in range(14)}
        mc = stats.mcnemar_exact(prev, curr)
        self.assertEqual(mc["b"], 14)
        self.assertEqual(mc["c"], 0)
        self.assertAlmostEqual(mc["p"], 2 * 0.5**14, places=6)

    def test_balanced_is_not_significant(self):
        """修好 8、弄坏 6：净赚 2 条听起来不错，但 p 很大，是噪声。"""
        prev, curr = {}, {}
        for i in range(8):
            prev[f"f{i}"], curr[f"f{i}"] = False, True
        for i in range(6):
            prev[f"b{i}"], curr[f"b{i}"] = True, False
        mc = stats.mcnemar_exact(prev, curr)
        self.assertEqual((mc["b"], mc["c"]), (8, 6))
        self.assertGreater(mc["p"], 0.5)

    def test_no_discordant_pairs(self):
        prev = {"a": True, "b": False}
        mc = stats.mcnemar_exact(prev, dict(prev))
        self.assertEqual(mc["p"], 1.0)


class TestBootstrap(unittest.TestCase):
    def test_reproducible_with_seed(self):
        vals = [0.1, 0.5, 0.9, 1.0, 0.7, 0.3]
        self.assertEqual(stats.bootstrap_ci(vals), stats.bootstrap_ci(vals))

    def test_constant_values_collapse(self):
        lo, hi = stats.bootstrap_ci([0.5] * 10)
        self.assertAlmostEqual(lo, 0.5)
        self.assertAlmostEqual(hi, 0.5)

    def test_brackets_the_mean(self):
        vals = [i / 100 for i in range(100)]
        lo, hi = stats.bootstrap_ci(vals)
        m = statistics.fmean(vals)
        self.assertLess(lo, m)
        self.assertGreater(hi, m)


class TestVerdict(unittest.TestCase):
    def test_three_branches(self):
        self.assertIn("超出噪声", stats.verdict(0.02, 0.1, 100))
        self.assertIn("变差", stats.verdict(-0.1, -0.02, 100))
        self.assertIn("噪声内", stats.verdict(-0.02, 0.05, 100))

    def test_small_sample_warning(self):
        self.assertIn("仅作参考", stats.verdict(0.02, 0.3, 14))

    def test_missing_interval(self):
        self.assertIn("样本不足", stats.verdict(None, None, 1))


class TestWilsonCounts(unittest.TestCase):
    def test_only_first_run(self):
        """重复运行不能重复计数，否则分母虚高、区间变窄。"""
        records = [
            {"case_id": "a", "run": 0, "ok": True, "suite": "static"},
            {"case_id": "a", "run": 1, "ok": False, "suite": "static"},
            {"case_id": "b", "run": 0, "ok": False, "suite": "static"},
        ]
        k, n = stats.wilson_counts(records)
        self.assertEqual((k, n), (1, 2))

    def test_excludes_fault_by_default(self):
        """默认排除故障注入，与 metrics.summarize 的 TSR 同口径。"""
        records = [
            {"case_id": "a", "run": 0, "ok": True, "suite": "static"},
            {"case_id": "f", "run": 0, "ok": True, "suite": "fault"},
        ]
        self.assertEqual(stats.wilson_counts(records), (1, 1))

    def test_can_include_all_suites(self):
        records = [
            {"case_id": "a", "run": 0, "ok": True, "suite": "static"},
            {"case_id": "f", "run": 0, "ok": True, "suite": "fault"},
        ]
        self.assertEqual(stats.wilson_counts(records, exclude_suites=()), (2, 2))


class TestMetricsStability(unittest.TestCase):
    """稳定性与 TSR 必须同口径：都排除故障注入。

    不同口径的后果是报告自相矛盾 —— 只跑 1 次时 pass@n 会等于含 fault 的
    92.8%，而同一页的 TSR 是 92.2%，读者只会以为哪个算错了。
    """

    def test_excludes_fault_by_default(self):
        records = [
            {"case_id": "a", "run": 0, "ok": True, "suite": "static", "answer": "x"},
            {"case_id": "b", "run": 0, "ok": False, "suite": "static", "answer": "y"},
            {"case_id": "f1", "run": 0, "ok": False, "suite": "fault", "answer": "z"},
        ]
        self.assertAlmostEqual(metrics.stability(records)["pass_at_n"], 0.5)

    def test_pass_all_requires_every_run(self):
        """pass@n 看「做没做到」，pass^n 看「稳不稳定」，两者不能混。"""
        records = [
            {"case_id": "a", "run": 0, "ok": True, "suite": "static", "answer": "x"},
            {"case_id": "a", "run": 1, "ok": False, "suite": "static", "answer": "x"},
        ]
        s = metrics.stability(records)
        self.assertEqual(s["pass_at_n"], 1.0)
        self.assertEqual(s["pass_all_n"], 0.0)


class TestTTable(unittest.TestCase):
    def test_known_critical_values(self):
        self.assertAlmostEqual(stats.t_critical(1), 12.706, places=3)
        self.assertAlmostEqual(stats.t_critical(10), 2.228, places=3)
        self.assertEqual(stats.t_critical(100), 1.96)
        self.assertTrue(math.isnan(stats.t_critical(0)))


if __name__ == "__main__":
    unittest.main()
