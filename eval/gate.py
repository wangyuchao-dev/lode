"""评测门禁：在 CI 里断言「评测链路本身」是好的。

为什么需要它，而不是「跑一遍不报错就行」：

    评测跑通 ≠ 评测有效。下面这些情况都会让流水线全绿，但实际什么都没验：
      · 适配器退化成「永远答对」，TSR 100% 而检索根本没跑
      · 数据集被误删一半，39 条变 20 条，指标看着还行
      · 判定函数写错，`answer_pass` 恒返回 True
      · 提示词指纹取不到（路径改了），结果是「无法追溯的版本」

    所以这里不只看「有没有结果」，还断言：用例数、过程成功率、指标区间、
    提示词指纹是否有效。区间用 mock 的确定性输出做基线 —— mock 由 hash 派生，
    同一份数据每次结果一致，任何漂移都说明代码或数据被动过。

用法：
    python eval/gate.py <结果.json>

退出码 0 = 通过；1 = 有检查项不达标（CI 直接失败）。
"""

from __future__ import annotations

import json
import sys

# 基线取自当前数据集的 mock 输出。改数据集要同步改这里 ——
# 这是有意的：数据集变了，基线就该被重新确认一次，而不是自动跟着漂。
# 用例数下限按 split 分开定。dev 是 92 条、holdout 33 条、全量 125 条 ——
# 用同一把尺子量不同分母的集合，改完切分就会把自己判红。
MIN_CASES_BY_SPLIT = {"dev": 90, "holdout": 30, "all": 125}
MIN_TSR = 0.75
MIN_GROUNDING = 0.50
MIN_RECALL = 0.70


def process_ok_excluding_fault(records: list[dict]) -> tuple[float, int]:
    """非故障用例的过程成功率。

    为什么要排除 fault 套件：它**故意**注入异常（接口超时、库不可用），
    期望的就是「没崩、降级得体」。把它算进 100% 门限，等于要求故障用例不出故障 ——
    这条门限第一次跑就把自己判红了，是门限写错，不是链路坏了。
    """
    normal = [r for r in records if r.get("suite") != "fault"]
    if not normal:
        return 1.0, 0
    ok = sum(1 for r in normal if r.get("process_ok"))
    return ok / len(normal), len(normal)


def main() -> int:
    if len(sys.argv) < 2:
        print("用法: python eval/gate.py <结果.json>")
        return 1

    with open(sys.argv[1], encoding="utf-8") as f:
        d = json.load(f)

    s = d.get("summary") or {}
    pv = (d.get("prompt_version") or {}).get("sha256", "unknown")
    cases = d.get("cases", 0)
    records = d.get("records") or []
    normal_rate, normal_n = process_ok_excluding_fault(records)
    # 老结果文件没有 split 字段，当时跑的就是全量。
    split = d.get("split") or "all"
    min_cases = MIN_CASES_BY_SPLIT.get(split, MIN_CASES_BY_SPLIT["all"])

    checks: list[tuple[str, bool, str]] = [
        (
            "用例数完整",
            cases >= min_cases,
            f"{cases} 条（split={split}，基线 ≥{min_cases}；少了通常是数据集被误删）",
        ),
        (
            "非故障用例无异常",
            normal_rate >= 1.0,
            f"{normal_rate:.0%}（{normal_n} 条非 fault 用例；有异常说明链路真的坏了）",
        ),
        (
            "任务成功率",
            (s.get("tsr") or 0) >= MIN_TSR,
            f"{s.get('tsr'):.1%}（基线 ≥{MIN_TSR:.0%}）",
        ),
        (
            "证据支撑度",
            (s.get("grounding") or 0) >= MIN_GROUNDING,
            f"{s.get('grounding'):.2f}（基线 ≥{MIN_GROUNDING}）",
        ),
        (
            "检索 recall@3",
            (s.get("recall_at_k") or 0) >= MIN_RECALL,
            f"{s.get('recall_at_k'):.2f}（基线 ≥{MIN_RECALL}）",
        ),
        (
            "提示词指纹有效",
            pv not in ("unknown", "", None),
            f"{pv}（取不到说明 config/prompts.py 路径变了，结果无法追溯版本）",
        ),
    ]

    print(f"评测门禁 · {d.get('suite')} / {split} / {d.get('adapter')} / {d.get('variant')}")
    bad = 0
    for name, ok, detail in checks:
        print(f"  {'✓' if ok else '✗'} {name}: {detail}")
        if not ok:
            bad += 1

    if bad:
        print(f"\n{bad} 项不达标 —— 评测链路或数据有问题，不是「效果变差」那么简单。")
        return 1
    print("\n全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
