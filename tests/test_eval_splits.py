"""切分的自检：不重不漏、每类都有留出、名单不指向已删除的题。

为什么要测：holdout 的价值全在「这部分题没参与调参」。如果名单里有一条
指向了不存在的 id，或者某类一条都没留出，这个隔离就名存实亡 ——
而它失效的时候，评测还是能跑、分数还是很好看，只是那句
「测试集我没碰过」变成了假话。
"""

import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "eval"))

import splits  # noqa: E402

DATASETS = os.path.join(ROOT, "eval", "datasets")


def load_all() -> list[dict]:
    cases: list[dict] = []
    for name in sorted(os.listdir(DATASETS)):
        if not name.endswith(".jsonl"):
            continue
        with open(os.path.join(DATASETS, name), encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    cases.append(json.loads(line))
    return cases


class TestSplitPartition(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = load_all()

    def test_holdout_size(self):
        self.assertEqual(len(splits.HOLDOUT_IDS), 33)

    def test_all_holdout_ids_exist(self):
        """名单不能指向已删除的题 —— 否则 holdout 会悄悄变小。"""
        ids = {c["id"] for c in self.cases}
        missing = splits.HOLDOUT_IDS - ids
        self.assertEqual(missing, set(), f"名单里有不存在的用例：{sorted(missing)}")

    def test_partition_is_complete(self):
        """dev 与 holdout 必须正好划分全集，不重不漏。"""
        dev = splits.filter_cases(self.cases, "dev")
        hold = splits.filter_cases(self.cases, "holdout")
        self.assertEqual(len(dev) + len(hold), len(self.cases))
        self.assertEqual({c["id"] for c in dev} & {c["id"] for c in hold}, set())

    def test_every_suite_has_holdout(self):
        """每一类至少留 3 条。

        全局随机切的常见后果是「多文档」这种小类被抽空，
        那一类就等于从来没验过。
        """
        cov = splits.coverage(self.cases)
        for suite, (_dev, hold) in cov.items():
            self.assertGreaterEqual(hold, 3, f"{suite} 只留了 {hold} 条")

    def test_dev_is_larger(self):
        dev = splits.filter_cases(self.cases, "dev")
        hold = splits.filter_cases(self.cases, "holdout")
        self.assertGreater(len(dev), 2 * len(hold))


class TestFilter(unittest.TestCase):
    def setUp(self):
        self.cases = [
            {"id": "s01", "suite": "static"},
            {"id": "s02", "suite": "static"},
            {"id": "f10", "suite": "fault"},
        ]

    def test_all_returns_everything(self):
        self.assertEqual(len(splits.filter_cases(self.cases, "all")), 3)

    def test_unknown_case_defaults_to_dev(self):
        """新增的题落在 dev —— 先拿调参，定稿后再人工决定是否挪进 holdout。"""
        cases = self.cases + [{"id": "z99", "suite": "static"}]
        ids = {c["id"] for c in splits.filter_cases(cases, "holdout")}
        self.assertNotIn("z99", ids)

    def test_coverage_counts(self):
        cov = splits.coverage(self.cases)
        self.assertEqual(cov["static"], (1, 1))
        self.assertEqual(cov["fault"], (0, 1))


if __name__ == "__main__":
    unittest.main()
