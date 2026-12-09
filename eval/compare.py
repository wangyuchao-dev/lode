"""两个版本的对比：修复了多少、弄坏了多少、这些差值算不算数。

为什么单独算这个：
    TSR 涨 3 个点可能是运气（随机采样过了几条）。按 case_id 对齐后能回答更关键的问题：
      · 上一版错的，这一版改对了吗？（错误修复率）
      · 上一版对的，这一版弄坏了吗？（回归）
    前者说明改动有效，后者说明改动有代价。两个都要看。

    但「修好 8 条、弄坏 6 条」本身还不能下结论 —— 净赚 2 条在配对检验下
    很可能就是噪声。所以这里同时给出差值区间和 McNemar p 值，
    见 stats.py 的口径说明。

口径：
    只统计非 fault 用例，与 `metrics.summarize` 的 TSR 一致。
    原因不是「故障注入不算数」，而是它的 `ok` 语义跨版本不稳定：早期结果一律记 False
    （当时没有降级判定），重打分后才补 True。把它算进来，同一套代码会因为
    「有没有重打分」差出 8 个点，那不是策略改进。故障类单独看降级正确率。

用法：
    python eval/compare.py 旧结果.json 新结果.json
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any

try:
    import stats
except ImportError:  # 从仓库根目录被 import（pytest 的常见路径）
    from eval import stats  # type: ignore[no-redef]


def load(path: str) -> dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def first_run(payload: dict[str, Any], exclude_fault: bool = True) -> dict[str, Any]:
    """每个用例只取第 1 次运行 —— 与 TSR 的口径保持一致。

    重复多次取「至少过一次」会虚高；稳定性问题由 pass^n 单独承担。
    `exclude_fault` 默认开启：fault 的 ok 语义跨版本不稳定，理由见模块开头的「口径」。
    """
    out: dict[str, Any] = {}
    for r in payload.get("records", []):
        if int(r.get("run", 0)) != 0:
            continue
        if exclude_fault and r.get("suite") == "fault":
            continue
        out.setdefault(r["case_id"], r)
    return out


def ok_map(recs: dict[str, Any]) -> dict[str, bool]:
    return {cid: bool(r.get("ok")) for cid, r in recs.items()}


def compare(prev: dict[str, Any], curr: dict[str, Any]) -> dict[str, Any]:
    a, b = first_run(prev), first_run(curr)
    common = sorted(set(a) & set(b))

    prev_fail = [c for c in common if not a[c]["ok"]]
    prev_pass = [c for c in common if a[c]["ok"]]
    fixed = [c for c in prev_fail if b[c]["ok"]]
    still = [c for c in prev_fail if not b[c]["ok"]]
    broke = [c for c in prev_pass if not b[c]["ok"]]

    a_ok, b_ok = ok_map(a), ok_map(b)
    delta = stats.paired_delta(a_ok, b_ok)
    mc = stats.mcnemar_exact(a_ok, b_ok)

    # 分层增益：总增益可能被某一类拉高，另一类反而退步 —— 只看总分就会漏掉。
    by_suite: dict[str, dict[str, Any]] = {}
    for c in common:
        s = a[c].get("suite") or "?"
        by_suite.setdefault(s, {"prev": {}, "curr": {}})
        by_suite[s]["prev"][c] = bool(a[c]["ok"])
        by_suite[s]["curr"][c] = bool(b[c]["ok"])
    per_suite = {}
    for s, v in sorted(by_suite.items()):
        row = stats.paired_delta(v["prev"], v["curr"])
        row["p"] = stats.mcnemar_exact(v["prev"], v["curr"])["p"]
        per_suite[s] = row

    return {
        "cases": len(common),
        "prev_tsr": len(prev_pass) / len(common) if common else 0.0,
        "curr_tsr": sum(1 for c in common if b[c]["ok"]) / len(common) if common else 0.0,
        "prev_failed": len(prev_fail),
        "fixed": fixed,
        "still_failed": still,
        "regressions": broke,
        # 分母为 0 时返回 None，避免用 0.0 假装"一个都没修好"
        "repair_rate": (len(fixed) / len(prev_fail)) if prev_fail else None,
        "regression_rate": (len(broke) / len(prev_pass)) if prev_pass else None,
        "delta": delta,
        "mcnemar": mc,
        "per_suite": per_suite,
        # 「只有一边有」的用例说明两次跑的不是同一套题，差值直接失去意义。
        # 与 common 同口径（排除 fault）：否则 fault 那 10 条会一直挂在「题集不一致」里，
        # 变成噪音，把真正的差异盖住。fault 被删由 gate 的用例数检查兜底。
        "only_in_prev": sorted(set(first_run(prev)) - set(first_run(curr))),
        "only_in_curr": sorted(set(first_run(curr)) - set(first_run(prev))),
    }


def to_markdown(c: dict[str, Any], prev_name: str = "prev", curr_name: str = "curr") -> str:
    def pct(x: float | None) -> str:
        return "—" if x is None else f"{x * 100:.1f}%"

    d = c["delta"]
    if d["gain"] is None:
        gain_txt = "—（没有可比用例）"
    elif d.get("zero_var"):
        # 所有题变化方向一致：样本内没有变异，区间会塌成一个点。
        # 这时候写「+0.0 ~ +0.0」等于宣称精确，其实是这批题提供不了误差信息。
        gain_txt = f"{d['gain'] * 100:+.1f} 点（样本内无变异，区间不可估）"
    elif d["lo"] is None:
        gain_txt = f"{d['gain'] * 100:+.1f} 点（样本不足，算不出区间）"
    else:
        gain_txt = (
            f"{d['gain'] * 100:+.1f} 点（95% 区间 {d['lo'] * 100:+.1f} ~ {d['hi'] * 100:+.1f}）"
        )
    lines = [
        f"### {curr_name} 相对 {prev_name}",
        "",
        f"- 可比用例：{c['cases']} 条（不含故障注入，与 TSR 同口径；只出现在一侧的用例见文末）",
        f"- TSR：{pct(c['prev_tsr'])} → {pct(c['curr_tsr'])}，差 {gain_txt}",
        f"- **错误修复率**：{pct(c['repair_rate'])}"
        f"（上版失败 {c['prev_failed']} 条，修好 {len(c['fixed'])} 条）",
        f"- **回归率**：{pct(c['regression_rate'])}（上版通过但这次挂了 {len(c['regressions'])} 条）",
        f"- 配对检验（McNemar 精确）：修好 {c['mcnemar']['b']} / 弄坏 {c['mcnemar']['c']}，"
        f"p = {c['mcnemar']['p']:.3f}",
        f"- 结论：{stats.verdict(d['lo'], d['hi'], d['n'], p=c['mcnemar']['p'])}",
        "",
    ]
    if len(c["per_suite"]) > 1:
        lines.append("| 类型 | 用例 | 增益 | 95% 区间 | 结论 |")
        lines.append("|---|---|---|---|---|")
        for s, v in c["per_suite"].items():
            if v.get("zero_var"):
                rng, gv = "—", "—" if v["gain"] is None else f"{v['gain'] * 100:+.1f}"
                lines.append(f"| {s} | {v['n']} | {gv} | {rng} | 样本内无变异，区间不可估 |")
                continue
            lo, hi = v["lo"], v["hi"]
            rng = "—" if lo is None else f"{lo * 100:+.1f} ~ {hi * 100:+.1f}"
            gv = "—" if v["gain"] is None else f"{v['gain'] * 100:+.1f}"
            tag = stats.verdict(lo, hi, v["n"], p=v.get("p"))
            lines.append(f"| {s} | {v['n']} | {gv} | {rng} | {tag} |")
        lines.append("")
    if c["fixed"]:
        lines.append(f"修好的：{', '.join(c['fixed'])}")
    if c["still_failed"]:
        lines.append(f"还没修好：{', '.join(c['still_failed'])}")
    if c["regressions"]:
        lines.append(f"⚠️ 弄坏了：{', '.join(c['regressions'])}")
    if c["only_in_prev"] or c["only_in_curr"]:
        lines.append(
            f"用例集不一致：仅旧版 {c['only_in_prev'] or '无'} / 仅新版 {c['only_in_curr'] or '无'}"
        )
    return "\n".join(lines)


def main() -> None:
    if len(sys.argv) < 3:
        print("用法: python eval/compare.py 旧结果.json 新结果.json")
        raise SystemExit(1)
    prev, curr = load(sys.argv[1]), load(sys.argv[2])
    c = compare(prev, curr)
    print(to_markdown(c, os.path.basename(sys.argv[1]), os.path.basename(sys.argv[2])))


if __name__ == "__main__":
    main()
