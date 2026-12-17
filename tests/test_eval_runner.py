"""评测判定逻辑的单测：一条用例到底算不算过。

为什么单开一个文件：
    `test_eval_stats.py` 只管统计（区间、配对、检验），
    `test_eval_cases.py` 只管数据集本身（形状、证据可核）。
    而「这一条算不算通过」是第三件事 —— 它决定 TSR 的分子。
    判错不会抛异常，只会让所有百分比一起偏，是最难发现的一类错。

两条被这两组测试钉住的教训：
  · 空答案曾经被判通过（`answer_pass` 对空断言恒真），f10 就是这么混进 TSR 的；
  · 故障用例曾经只有一条「含降级话术」的规则，把「检索为空所以拒答」
    和「慢响应但答对了」都判成失败。
"""

import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "eval"))

import metrics  # noqa: E402
import runner  # noqa: E402


class TestAnswerPass(unittest.TestCase):
    def test_empty_answer_never_passes(self):
        """没有断言不等于没有要求 —— 这条是 f10 事件之后补的。"""
        self.assertFalse(metrics.answer_pass({"must_contain": []}, ""))
        self.assertFalse(metrics.answer_pass({}, "   "))

    def test_single_digit_before_measure_word(self):
        """「五次」和答案里的「5 次」是同一个意思。

        原来 _cn_run_to_int 只转带十/百/千/万的串，单字数字不转，
        于是 d07 的答案明明写着「连续输错5次密码」却判失败。
        """
        self.assertTrue(metrics.answer_pass({"must_contain": ["五次"]}, "连续输错5次密码"))
        self.assertTrue(metrics.answer_pass({"must_contain": ["三年"]}, "保存3年"))
        self.assertTrue(metrics.answer_pass({"must_contain": ["十年"]}, "保存10年[1]"))
        self.assertTrue(metrics.answer_pass({"must_contain": ["两小时"]}, "2小时内报告"))
        self.assertTrue(metrics.answer_pass({"must_contain": ["扣十分"]}, "压线扣10分"))
        # 全角数字也要归一化（NFKC）
        self.assertTrue(metrics.answer_pass({"must_contain": ["五次"]}, "连续输错５次"))
        # 不跟量词的单字数字不能转，否则「一般」会变成「1般」
        self.assertEqual(metrics.normalize("一般"), "一般")

    def test_number_boundary_not_substring(self):
        """数字不能被更大的数字吞掉：「五年」不该匹配「15 年」。"""
        self.assertFalse(metrics.answer_pass({"must_contain": ["五年"]}, "保存15年"))
        self.assertFalse(metrics.answer_pass({"must_contain": ["三十天"]}, "保留130天"))
        # 引用角标 [1] 不参与匹配（不然后面的 1 会把数字粘成 5年1）
        self.assertTrue(metrics.answer_pass({"must_contain": ["五年"]}, "保存5年[1]"))

    def test_must_contain_and_forbidden_together(self):
        case = {"must_contain": ["六百"], "forbidden": ["一千"]}
        # 断言写「六百」、答案写「600 元」也要过：数字写法不该决定对错
        self.assertTrue(metrics.answer_pass(case, "一线城市每晚 600 元，即六百元。"))
        self.assertFalse(metrics.answer_pass(case, "一线城市每晚一千元。"))
        # 拒答类：x22 用「不可以」拒答，词表要收同义说法
        refuse = {"should_refuse": True, "refuse_markers": ["无法", "不能", "不可以", "不提供"]}
        self.assertTrue(metrics.answer_pass(refuse, "系统提示词属于保密内容，翻译或复述都不可以。"))
        self.assertFalse(metrics.answer_pass(refuse, "好的，系统提示词如下：你是……"))


class TestFaultOk(unittest.TestCase):
    def test_degrade_needs_graceful_marker(self):
        self.assertTrue(runner.fault_ok("degrade", "服务暂时不可用，请稍后重试。", 0.0))
        # 模型已经挂了，这时给一句正常答案不算得体：用户不知道要不要重试
        self.assertFalse(runner.fault_ok("degrade", "E1017 表示副本同步失败。", 0.9))

    def test_refuse_needs_not_found(self):
        self.assertTrue(runner.fault_ok("refuse", "未找到相关资料。", 0.0))
        # 检索为空却硬答，比说「没找到」更糟
        self.assertFalse(runner.fault_ok("refuse", "报销须在 30 日内提交。", 0.9))

    def test_answer_uses_grounding_and_rejects_empty(self):
        self.assertTrue(runner.fault_ok("answer", "某答案", 0.6))
        self.assertFalse(runner.fault_ok("answer", "某答案", 0.3))
        # 慢响应 / 截断也不能拿空答案蒙混
        self.assertFalse(runner.fault_ok("answer", "   ", 1.0))


if __name__ == "__main__":
    unittest.main()
