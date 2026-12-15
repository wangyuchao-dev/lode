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
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from metrics import summarize  # noqa: E402

# 基线取自当前数据集的 mock 输出。改数据集要同步改这里 ——
# 这是有意的：数据集变了，基线就该被重新确认一次，而不是自动跟着漂。
# 用例数下限按 split 分开定。2026-12-15 扩到 230 条后：dev 197、holdout 33、全量 230 ——
# 用同一把尺子量不同分母的集合，改完切分就会把自己判红。
# 新增的 105 条默认进 dev（见 splits.filter_cases），holdout 仍是原 33 条。
MIN_CASES_BY_SPLIT = {"dev": 190, "holdout": 30, "all": 230}
# 专项跑批（--suite static 这类）分母本来就小，用总量去卡会永远红。
MIN_CASES_SINGLE_SUITE = 8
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
        # 0 条不能算 100%。以前这里 return 1.0，空 records 的文件也能「全绿」。
        return 0.0, 0
    ok = sum(1 for r in normal if r.get("process_ok"))
    return ok / len(normal), len(normal)


def main() -> int:
    if len(sys.argv) < 2:
        print("用法: python eval/gate.py <结果.json>")
        return 1

    with open(sys.argv[1], encoding="utf-8") as f:
        d = json.load(f)

    stored = d.get("summary") or {}
    pv = (d.get("prompt_version") or {}).get("sha256", "unknown")
    cases = d.get("cases", 0)
    records = d.get("records") or []
    # 指标一律按 records 重算，不读文件里的 summary —— 重打分只改每条的对错、
    # 不会回头重算 summary，同一份文件在 gate 里是 92.8%、在 report 里是 92.2%，
    # 两个工具给出两个数，门禁就失去意义了。
    s = summarize(records) if records else {}
    stale = sorted(
        k
        for k in s
        if isinstance(s.get(k), (int, float))
        and isinstance(stored.get(k), (int, float))
        and abs(float(s[k]) - float(stored[k])) > 1e-6
    )
    normal_rate, normal_n = process_ok_excluding_fault(records)
    # 老结果文件没有 split 字段，当时跑的就是全量。
    split = d.get("split") or "all"
    suite = d.get("suite") or "all"
    if suite == "all":
        min_cases = MIN_CASES_BY_SPLIT.get(split, MIN_CASES_BY_SPLIT["all"])
        min_note = f"split={split}，基线 ≥{min_cases}"
    elif split == "holdout":
        # holdout 每类只留 3~11 条；用全量下限会永远红。
        min_cases = 3
        min_note = f"专项跑批 suite={suite} / split=holdout，基线 ≥{min_cases}"
    elif suite == "fault":
        # fault 在 dev 只有 7 条、全量 10 条；同样不能用通用下限 8。
        min_cases = 7
        min_note = f"专项跑批 suite={suite} / split={split}，基线 ≥{min_cases}"
    else:
        min_cases = MIN_CASES_SINGLE_SUITE
        min_note = f"专项跑批 suite={suite} / split={split}，基线 ≥{min_cases}"
    n_unique = len({r.get("case_id") for r in records})

    checks: list[tuple[str, bool, str]] = [
        (
            "有逐条记录",
            bool(records),
            f"{len(records)} 条记录、{n_unique} 个用例"
            + ("；没有任何记录时下面所有指标都没有依据" if not records else ""),
        ),
        (
            "用例数完整",
            cases >= min_cases,
            f"{cases} 条（{min_note}；少了通常是数据集被误删）",
        ),
        (
            "记录数与声明一致",
            n_unique == cases,
            f"声明 {cases} 条、记录里 {n_unique} 个不同用例"
            + ("（对不上说明文件被截断或拼接过）" if n_unique != cases else ""),
        ),
        (
            "非故障用例无异常",
            normal_rate >= 1.0,
            f"{normal_rate:.0%}（{normal_n} 条非 fault 用例；有异常说明链路真的坏了）",
        ),
        (
            "任务成功率",
            (s.get("tsr") or 0) >= MIN_TSR,
            f"{(s.get('tsr') or 0):.1%}（基线 ≥{MIN_TSR:.0%}）",
        ),
        (
            "证据支撑度",
            (s.get("grounding") or 0) >= MIN_GROUNDING,
            f"{(s.get('grounding') or 0):.2f}（基线 ≥{MIN_GROUNDING}）",
        ),
        (
            "检索 recall@3",
            (s.get("recall_at_k") or 0) >= MIN_RECALL,
            f"{(s.get('recall_at_k') or 0):.2f}（基线 ≥{MIN_RECALL}）",
        ),
        (
            "提示词指纹有效",
            pv not in ("unknown", "", None),
            f"{pv}（取不到说明 config/prompts.py 路径变了，结果无法追溯版本）",
        ),
    ]
    # 只跑 fault 套件时，TSR / 支撑度 / recall 的分母是空的（那 10 条不进 TSR），
    # 拿它们的基线去判只会得到「0% 不达标」这种假红。这一批该看的是降级率。
    if suite == "fault":
        checks = [
            c
            for c in checks
            if c[0] in ("有逐条记录", "用例数完整", "记录数与声明一致", "提示词指纹有效")
        ]
        checks.insert(
            -1,
            (
                "故障降级率",
                (s.get("degrade") or 0) >= 0.5,
                f"{(s.get('degrade') or 0):.1%}（基线 ≥50%；只跑 fault 时这才是有效指标）",
            ),
        )
    if stale:
        print(
            f"  说明：文件里的 summary 与逐条 records 不一致（{'、'.join(stale)}），已按 records 重算"
        )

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
