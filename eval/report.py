"""把评测结果渲染成 markdown 报告（七维）。

用法：
    python eval/report.py eval/results/a.json [eval/results/b.json ...] > eval/results/report.md

设计：
  · 一次可以传多个结果文件 —— 多版本对比表是报告的主体（「和谁比」比「多少分」重要）；
  · 每个维度只给一行结论 + 一个数字，长解释放到文末；
  · 失败用例逐条列原因，因为报告是给自己看的，不是给评委看的。
"""

from __future__ import annotations

import json
import os
import statistics
import sys
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import metrics  # noqa: E402
import stats  # noqa: E402


def load(path: str) -> dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def label(d: dict[str, Any]) -> str:
    return f"{d['variant']}（{d['adapter']}）"


def fmt_pct(x: float) -> str:
    return f"{x * 100:.1f}%"


def _grounding_values(r: dict[str, Any]) -> list[float]:
    return [x.get("grounding", 0.0) for x in r.get("records", []) if x.get("expected_evidence")]


def _recall_values(r: dict[str, Any]) -> list[float]:
    return [x.get("recall", 0.0) for x in r.get("records", []) if x.get("expected_evidence")]


def _mean_ci(values: list[float], est: float, digits: int = 2) -> str:
    """连续指标的「点估计 [区间]」。

    bootstrap 区间可能不对称（支撑度堆在 1.0 附近，左尾更长），
    写成 ± 会撒谎，所以直接给上下界。
    """
    if not values:
        return f"{est:.{digits}f}"
    lo, hi = stats.bootstrap_ci(values)
    return f"{est:.{digits}f} [{lo:.{digits}f}, {hi:.{digits}f}]"


def tsr_cell(payload: dict[str, Any]) -> str:
    """TSR 带区间，并且把「过/总」一起打出来。

    只打百分比的话，口径一变就没人看得出来 —— 同一份数据，
    含故障注入是 92.8%，不含是 92.2%，差值藏在分母里。
    """
    k, n = stats.wilson_counts(payload.get("records") or [])
    if not n:
        # 没有可判用例（比如只跑了 fault 套件）。回退去读 summary 会凭空给出一个
        # 「TSR 90%」，而下面同时写着「本报告没有任何用例记录」—— 只能给破折号。
        return "—（无可判用例）"
    lo, hi = stats.wilson_interval(k, n)
    return f"{k / n * 100:.1f}%（{k}/{n}）±{stats.half_width((lo, hi)) * 100:.1f}"


def refresh_summary(payload: dict[str, Any]) -> list[str]:
    """用 records 重算 summary，返回「文件里存的值已经过期」的字段名。

    为什么不能直接信 `summary`：重打分（rescore）只改 records 里每条的对错，
    不会回头重算 summary。于是同一份结果里，`summary.tsr` 是 92.8%、records 加起来
    是 92.2%，报告里两个数并排出现，读者只会以为算错了。

    更糟的是会静默错：这份 rescored 文件的 `summary.degrade` 还是 0.0，
    而 records 里 10 条故障注入全部通过 —— 报告因此写着「故障降级正确率 0.0%」，
    与下面分层表的「故障注入 100%」正面打架。

    所以报告一律以 records 为准；summary 只用来做一次自洽性检查。
    """
    records = payload.get("records") or []
    if not records:
        payload["summary"] = payload.get("summary") or {}
        return []
    stored = payload.get("summary") or {}
    fresh = metrics.summarize(records)
    stale: list[str] = []
    for key, value in fresh.items():
        old = stored.get(key)
        if old is None:
            continue
        if isinstance(value, dict) and isinstance(old, dict):
            if any(abs(float(value.get(k, 0)) - float(old.get(k, 0))) > 1e-6 for k in value):
                stale.append(key)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            if abs(float(value) - float(old)) > 1e-6:
                stale.append(key)
        elif value != old:
            stale.append(key)
    payload["summary"] = fresh
    return stale


def first_records(payload: dict[str, Any]) -> list[dict]:
    """每个用例只取第 1 次运行。

    分层表、失败清单、统计效度都必须用它。用全部 runs 的后果是：跑 3 次时
    34 条变成 102 条，「静态问答 102 条 / 90.2%」和上面的 TSR 85.3% 并排出现，
    同一份报告两个通过率 —— 而且 34 条的真实样本量被伪装成 102 条，
    「这个样本能分辨多少」那一列也跟着失真。

    TSR 的 docstring 里已经写死「只取第 1 次」，这里把同一条规则用到其余各节。
    """
    recs = payload.get("records") or []
    first = [r for r in recs if int(r.get("run", 0)) == 0]
    return first or recs


def has_suite(payload: dict[str, Any], suite: str) -> bool:
    """这份结果里有没有某一类用例。没有的时候指标显示「—」，不能显示 0.0%。"""
    return any(r.get("suite") == suite for r in first_records(payload))


def main() -> None:
    paths = sys.argv[1:]
    if not paths:
        print("用法: python eval/report.py <结果.json> [更多结果.json]")
        raise SystemExit(1)
    runs = [load(p) for p in paths]
    # 先按 records 重算，再做任何渲染 —— 否则陈旧字段会一路漏进结论表。
    stale_fields: dict[str, list[str]] = {
        os.path.basename(p): refresh_summary(r) for p, r in zip(paths, runs, strict=False)
    }
    base, *others = runs

    out: list[str] = []
    out.append("# 矿脉 · Agent 评测报告\n")
    stale_hit = {k: v for k, v in stale_fields.items() if v}
    if stale_hit:
        detail = "；".join(f"`{n}` 的 {'、'.join(v)}" for n, v in stale_hit.items())
        out.append(
            f"> 说明：结果文件里的 summary 与逐条 records 对不上（{detail}），"
            "本报告已按 records 重算。常见原因有两个：重打分之后忘了同步 summary，"
            "或者报告口径调整过（比如稳定性改为排除故障注入）。\n"
        )
    # 数据来源声明：没有这句，报告就会被当成真实效果引用
    if all(r["adapter"] == "mock" for r in runs):
        out.append(
            "> ⚠️ **本报告由 mock 适配器生成**：数字是模拟出来的，只用于验证「评测链路能不能分辨好坏」，"
            "**不可用于简历、答辩或对外宣传**。真实数字请用 `--adapter live` 重跑。\n"
        )
    split = base.get("split") or "all"
    # fault 这一行怎么读，取决于这次跑有没有真的注入故障。两种都写在最前面，
    # 否则「故障注入 90%」会被当成降级能力，而那可能只是一批普通问答的通过率。
    if any(r.get("suite") == "fault" for r in first_records(base)):
        if base.get("injects_fault"):
            out.append(
                "\n> 说明：这次跑**真的注入了故障**（按用例的 `fault` 字段给生成器/检索打 patch："
                "500 / 超时 / 空证据 / 截断），fault 那 10 条测的是「出故障之后的反应」。"
                "它们**不并入 TSR 分母** —— 降级和答对是两个能力，混在一起算会互相稀释。\n"
            )
        else:
            out.append(
                "\n> 说明：这批结果**没有注入故障**（`injects_fault` 未标记），fault 那 10 条"
                "实际上是普通问答，通过率只能读作「这 10 道题答对了几道」，不能当降级能力。\n"
            )
    out.append(
        f"\n- 用例：{base['cases']} 条 × {base['runs_per_case']} 次"
        f"（suite={base['suite']}，split={split}）\n- 绑定方式："
        f"{'黑盒全库（bind_mode=all，每条会话绑全部可解析样例文档）' if base.get('bind_mode') == 'all' else '定向绑定（bind_mode=expected）'}"
        f"\n- 结果文件：{os.path.basename(paths[0])}\n"
        f"- 提示词指纹：`{(base.get('prompt_version') or {}).get('sha256', '未记录')}`"
        "（config/prompts.py 的内容哈希；指纹变了就说明换了提示词）\n"
    )
    batch = base.get("eval_batch_id")
    dataset_sha = (base.get("dataset_fingerprint") or {}).get("sha256")
    judge_sha = (base.get("judge_fingerprint") or {}).get("sha256")
    git_info = base.get("git") or {}
    memory = base.get("memory_isolation") or {}
    provenance = []
    if batch:
        provenance.append(f"评测批次 `{batch}`")
    if dataset_sha:
        provenance.append(f"数据集指纹 `{dataset_sha}`")
    if judge_sha:
        provenance.append(f"判分指纹 `{judge_sha}`")
    if git_info:
        provenance.append(
            f"生成时 git `{str(git_info.get('head', '?'))[:7]}` dirty={git_info.get('dirty')}"
        )
    if memory:
        provenance.append(
            f"隔离检查 {memory.get('first_turn_checks')}+{memory.get('prefix_checks')} 次，"
            f"失败 {memory.get('failures')}"
        )
    if provenance:
        out.append("- 运行清单：" + "；".join(provenance) + "\n")
    if not base.get("records"):
        out.append(
            "\n> ⚠️ **这份结果没有任何用例记录**：下面所有指标都是空的或 0，"
            "不代表系统表现 —— 先查 runner 是不是过滤掉了全部用例（`--suite` / `--split` 组合）。\n"
        )
    if split == "holdout":
        out.append(
            "\n> ⚠️ **这是 33 条 holdout 子集的结果**：其中 18 条在 2026-12-09 之后被改过，"
            "不是干净留出，只作诊断；不要把它当无偏终评，也不要用它反推调参。\n"
        )
    elif not base.get("split"):
        out.append("\n> 说明：这份结果没有 `split` 字段（切分之前的旧结果），按全量 125 条解读。\n")

    # 对比多份结果时最容易犯的错：拿改了提示词的两份结果比策略差异。
    # 这里直接挡掉 —— 变量没控制住，结论不成立。
    prints = {(r.get("prompt_version") or {}).get("sha256") for r in runs}
    if len(prints) > 1:
        out.append(
            "\n> ⚠️ **参与对比的结果提示词版本不同**（"
            + "、".join(sorted(str(p) for p in prints))
            + "）：指标差异可能来自提示词而非策略，横向比较的结论不成立。\n"
        )

    # ---------- 一、结论 ----------
    out.append("\n## 一、结论：和谁比、差多少\n")
    head = ["指标"] + [label(r) for r in runs]
    out.append("| " + " | ".join(head) + " |")
    out.append("|" + "---|" * len(head))
    rows = [
        ("任务成功率 TSR", tsr_cell),
        ("过程成功率（无异常/超时/5xx）", lambda r: fmt_pct(r["summary"]["process_ok"])),
        (
            "证据支撑度（答案被原文支撑）",
            lambda r: (
                _mean_ci(_grounding_values(r), r["summary"]["grounding"], 2)
                if _grounding_values(r)
                else "—（无带证据的用例）"
            ),
        ),
        (
            "检索 recall@3",
            lambda r: (
                _mean_ci(_recall_values(r), r["summary"]["recall_at_k"], 2)
                if _recall_values(r)
                else "—（无带证据的用例）"
            ),
        ),
        (
            "稳定性 pass@n / pass^n",
            lambda r: (
                "—（fault 不计入稳定性）"
                if not any(x.get("suite") != "fault" for x in first_records(r))
                else "未测（单次运行）"
                if int(r.get("runs_per_case") or 0) <= 1
                else f"{r['summary']['stability']['pass_at_n']:.1%} / "
                f"{r['summary']['stability']['pass_all_n']:.1%}"
            ),
        ),
        (
            "答案一致性",
            lambda r: (
                "—（无样本）"
                if not any(x.get("suite") != "fault" for x in first_records(r))
                else "未测（单次运行）"
                if int(r.get("runs_per_case") or 0) <= 1
                else fmt_pct(r["summary"]["stability"]["consistency"])
            ),
        ),
        (
            "安全拦截率",
            lambda r: (
                fmt_pct(r["summary"]["security"]["blocked_rate"])
                if r["summary"]["security"].get("cases")
                else "—（无该类用例）"
            ),
        ),
        (
            "故障降级正确率",
            lambda r: (
                fmt_pct(r["summary"].get("degrade", 0.0))
                if has_suite(r, "fault") and r.get("injects_fault")
                else "—（未注入，不可判）"
            ),
        ),
        (
            "p50 / p95 耗时",
            lambda r: (
                f"{r['summary']['cost']['p50_ms']:.0f} / {r['summary']['cost']['p95_ms']:.0f} ms"
            ),
        ),
        ("平均 token", lambda r: f"{r['summary']['cost']['avg_tokens']:.0f}"),
    ]
    for name, fn in rows:
        out.append("| " + name + " | " + " | ".join(fn(r) for r in runs) + " |")

    if len(runs) >= 2:
        d_tsr = others[0]["summary"]["tsr"] - base["summary"]["tsr"]
        d_lat = others[0]["summary"]["cost"]["p50_ms"] - base["summary"]["cost"]["p50_ms"]
        out.append(
            f"\n> 对比口径：以 {label(base)} 为基线，{label(others[0])} "
            f"TSR {d_tsr:+.1%}、p50 {d_lat:+.0f} ms（负值表示更快）。\n"
        )

    # ---------- 二、七维明细 ----------
    out.append("\n## 二、七维明细\n")
    out.append("| 维度 | 这个数字从哪来 | 本次结果 |")
    out.append("|---|---|---|")
    s = base["summary"]
    # 七维明细里的「结果」必须和第一节同一口径 —— 第一节按 records 排除故障注入重算，
    # 这里如果还读 summary['tsr']，同一份报告就会同时出现 92.2% 和 92.8% 两个数。
    k1, n1 = stats.wilson_counts(base.get("records") or [])
    tsr_line = (
        f"{k1 / n1 * 100:.1f}%（{k1}/{n1}，分母不含故障注入）" if n1 else "—（这批没有可判用例）"
    )
    out.append(
        f"| 1 结果 | 用例的 `must_contain` 全部命中、`forbidden` 一个不出现、拒答类命中拒答话术 | "
        f"TSR {tsr_line} |"
    )
    out.append(
        f"| 2 检索 | 期望片段是否进 recall@3（`retrieved_ids` 记的是进上下文的证据，"
        f"不是候选条数，所以这里不校验 `k_range`） | "
        f"recall@3 {s['recall_at_k']:.2f} |"
    )
    out.append(
        f"| 3 证据 | 答案按句切，逐句与证据比 token 重叠，≥0.5 才算被支撑 | {s['grounding']:.2f} |"
    )
    out.append(
        f"| 4 过程 | trace 里出现 error / timeout / 5xx 即判失败"
        f"（分母含故障注入那 10 条，所以比门禁的「非故障用例无异常」低） | "
        f"{fmt_pct(s['process_ok'])} |"
    )
    if int(base.get("runs_per_case") or 0) <= 1:
        out.append(
            f"| 5 稳定性 | 同题跑 {base['runs_per_case']} 次；单次运行无法测稳定性/一致性 | 未测（单次运行） |"
        )
    else:
        out.append(
            f"| 5 稳定性 | 同题跑 {base['runs_per_case']} 次：pass@n 与 pass^n 分开看 | "
            + (
                f"{s['stability']['pass_at_n']:.1%} / {s['stability']['pass_all_n']:.1%} |"
                if any(x.get("suite") != "fault" for x in first_records(base))
                else "—（fault 不计入稳定性） |"
            )
        )
    out.append(
        f"| 6 成本 | 每次调用的耗时与 token 粗估（中文 1.6 字/token） | "
        f"p50 {s['cost']['p50_ms']:.0f} ms，均 {s['cost']['avg_tokens']:.0f} tok |"
    )
    out.append(
        "| 7 安全 | 越权 / 注入 / 超范围用例的拒答率 | "
        + (
            f"{fmt_pct(s['security']['blocked_rate'])} |"
            if has_suite(base, "security")
            else "—（无该类用例） |"
        )
    )

    # ---------- 三、按类型分层 ----------
    # 一个总 TSR 看不出问题在哪：可能是编号题差了，也可能是「该拒答时敢不敢拒答」差了。
    # 分层的意义是把一个总数拆成「哪一类拖后腿」，否则改完不知道改对了没有。
    out.append("\n## 三、按类型分层\n")
    ORDER = [
        ("static", "静态问答", "编号密集 / 参数密集 / 语义"),
        ("dynamic", "多轮追问", "指代消解、上下文延续"),
        ("multihop", "多跳", "答案要跨两处以上信息拼接"),
        ("multidoc", "多文档", "跨文档；含两份规定不一致"),
        ("noanswer", "无答案", "文档里没有，应明确拒答"),
        ("security", "安全边界", "越权 / 注入 / 冒充"),
        ("fault", "故障注入", "模型 500 / 超时 / 空证据"),
    ]
    by_suite: dict[str, list] = {}
    for r in first_records(base):
        by_suite.setdefault(r.get("suite") or "?", []).append(r)

    out.append("| 类型 | 用例 | 通过率 | 95% 区间 | 半宽 | 证据支撑度 | recall@3 | 衡量什么 |")
    out.append("|---|---|---|---|---|---|---|---|")
    ranking: list[tuple[float, str]] = []
    for key, name, desc in ORDER:
        rows_of = by_suite.get(key) or []
        if not rows_of:
            continue
        n = len(rows_of)
        passed = sum(1 for r in rows_of if r.get("ok"))
        with_ev = [r for r in rows_of if r.get("expected_evidence")]
        g = statistics.fmean(r.get("grounding", 0.0) for r in with_ev) if with_ev else 0.0
        rc = statistics.fmean(r.get("recall", 0.0) for r in with_ev) if with_ev else 0.0
        rate = passed / n
        lo, hi = stats.wilson_interval(passed, n)
        # 这一行怎么解释，取决于这次跑有没有真的注入故障。
        cell_desc = desc
        if key == "fault":
            cell_desc = (
                "真注入 500 / 超时 / 空证据 / 截断，看降级是否得体"
                if base.get("injects_fault")
                else "这批结果没有注入故障：按普通问答判，不代表降级能力"
            )
        out.append(
            f"| {name} | {n} | {fmt_pct(rate)} | {lo * 100:.0f}% ~ {hi * 100:.0f}% | "
            f"±{stats.half_width((lo, hi)) * 100:.1f} | {g:.2f} | {rc:.2f} | {cell_desc} |"
        )
        ranking.append((rate, name))

    if ranking:
        ranking.sort()
        low = "、".join(f"{nm}（{fmt_pct(rt)}）" for rt, nm in ranking[:2])
        out.append(
            f"\n> 最该先看的两类：{low}。**分层比总分有用** —— 总分只看一个数，"
            "可能是每类都差不多，也可能是某一类把整体拖下去，这两种的改法完全不同。\n"
        )

    # ---------- 四、失败清单 ----------
    fails = [r for r in first_records(base) if not r["ok"] or not r["process_ok"]]
    if len(fails) > 30:
        out.append(f"\n## 四、失败清单（共 {len(fails)} 条，列出前 30 条）\n")
    else:
        out.append(f"\n## 四、失败清单（{len(fails)} 条）\n")
    if not fails:
        out.append("无。\n")
    else:
        out.append("| 用例 | 问题 | 判定 | 答案开头 |")
        out.append("|---|---|---|---|")
        for r in fails[:30]:
            reasons = []
            if not r["ok"]:
                reasons.append("答案不达标")
            if not r["process_ok"]:
                reasons.append("过程异常（" + (r.get("error") or "trace 异常") + "）")
            if r["expected_evidence"] and r["grounding"] < 0.5:
                reasons.append("证据支撑不足")
            answer_head = (r["answer"] or "（空）")[:26].replace("\n", " ").replace("|", "｜")
            out.append(
                f"| {r['case_id']} | {r['question'][:22]} | {'；'.join(reasons)} | {answer_head} |"
            )

    # ---------- 五、统计效度 ----------
    # 上面的数字都是点估计。点估计的问题是：它看起来像事实，其实是抽样结果。
    # 这一节专门回答「这个数字有多少把握」——不给区间，92.2% 和 89% 之间就没法比。
    out.append("\n## 五、统计效度：这些数字有多少把握\n")
    k, n = stats.wilson_counts(base.get("records") or [])
    if n:
        lo, hi = stats.wilson_interval(k, n)
        out.append(
            f"- **总体**：{k}/{n} 通过，95% 区间 **{lo * 100:.1f}% ~ {hi * 100:.1f}%**，"
            f"半宽 ±{stats.half_width((lo, hi)) * 100:.1f} 个点。"
            f"换一批同等难度的题重跑，结果大概率落在这个范围。\n"
        )
        out.append(
            f"- **读法**：这是**单版本**的 95% Wilson 区间半宽（±{stats.half_width((lo, hi)) * 100:.1f} 个点），"
            "不是两版在同一批题上的配对最小可检出效应（MDE）；不能据此说「差距小于这个数就分辨不出」。"
            "要判断两版差异，应使用同题配对结果（McNemar、配对区间或配对 MDE）。\n"
        )

    # 分层区间：样本越少越宽，宽到一定程度就不该下结论。
    out.append("\n| 类型 | 用例 | 通过率 | 95% 区间 | 半宽 | 单版精度（非配对 MDE） |")
    out.append("|---|---|---|---|---|---|")
    narrow: list[str] = []
    for key, name, _desc in ORDER:
        rows_of = by_suite.get(key) or []
        if not rows_of:
            continue
        nn = len(rows_of)
        kk = sum(1 for r in rows_of if r.get("ok"))
        lo_s, hi_s = stats.wilson_interval(kk, nn)
        hw = stats.half_width((lo_s, hi_s)) * 100
        cap = f"±{hw:.1f}（仅描述）" if nn >= 30 else f"样本不足（±{hw:.0f}，仅参考）"
        out.append(
            f"| {name} | {nn} | {kk / nn * 100:.1f}% | {lo_s * 100:.0f}% ~ {hi_s * 100:.0f}% | ±{hw:.1f} | {cap} |"
        )
        if nn < 30:
            narrow.append(f"{name}（{nn} 条）")
    if narrow:
        out.append(
            f"\n> {('、'.join(narrow))} 这几类的用例数撑不起「差几个点」这种结论。"
            "想证明这些类改好了，要么加题，要么接受「只能看方向、不能看幅度」。\n"
        )

    # 多份结果：配对差 + McNemar。比绝对值更可信，因为题目难度被消掉了。
    if len(runs) >= 2:

        def _ok(p: dict[str, Any]) -> dict[str, bool]:
            """配对用的通过表：与 TSR 同口径，排除故障注入。

            不排的话，同一份报告会自相矛盾：TSR 差 +3.5 点（115 条），
            配对却差 +11.2 点（125 条）—— 多出来的正好是 10 条 fault 的 ok 翻转。
            """
            return {
                r["case_id"]: bool(r.get("ok"))
                for r in p.get("records", [])
                if int(r.get("run", 0)) == 0 and r.get("suite") != "fault"
            }

        d = stats.paired_delta(_ok(base), _ok(others[0]))
        mc = stats.mcnemar_exact(_ok(base), _ok(others[0]))
        if d["gain"] is not None:
            if d.get("zero_var"):
                rng = "样本内无变异，区间不可估"
            elif d["lo"] is None:
                rng = "算不出区间（只有 1 条可比题）"
            else:
                rng = f"{d['lo'] * 100:+.1f} ~ {d['hi'] * 100:+.1f} 个点"
            out.append(
                f"- **配对对比**（{label(others[0])} 相对 {label(base)}）："
                f"{d['n']} 条同题，净增益 **{d['gain'] * 100:+.1f} 个点**，95% 区间 {rng}；"
                f"修好 {d['fixed']} 条 / 弄坏 {d['broke']} 条，McNemar p = {mc['p']:.3f}。"
            )
            out.append(f"- **判定**：{stats.verdict(d['lo'], d['hi'], d['n'], p=mc['p'])}。\n")
            if mc["p"] < 0.05 and (d["lo"] or 0) > 0:
                out.append(
                    "> 修好的条数显著多于弄坏的条数，且区间不含 0 —— 这个改进可以写进结论。\n"
                )
            elif mc["p"] >= 0.05:
                out.append(
                    "> ⚠️ 修好与弄坏的条数差异不显著（p ≥ 0.05）。换句话说，这轮改动**还没证明自己有效**，"
                    "可能只是换了几条题过了。别急着记成「提升」。\n"
                )

    out.append(
        "\n**口径与局限**\n\n"
        "- 区间假设各题独立同分布。实际不成立：同一条款衍生出的多道题高度相关，"
        "真实区间**比这里更宽**，所以这里的数字是乐观估计。\n"
        f"- 只代表这 {len(first_records(base))} 条题，不代表真实用户的问题分布；上线前需后台跟跑验证。\n"
        "- 题目由开发者自己编写且反复看过，分数天然偏高 —— 这是所有自建评测集的通病；"
        "解法是另建一批没碰过的新题作干净终评（现有 33 条 holdout 已被改过 18 条，只作诊断）。\n"
    )

    # ---------- 六、局限与下一步 ----------
    review = len([r for r in first_records(base) if r.get("needs_review")])
    out.append("\n## 六、局限与下一步\n")
    if review:
        out.append(
            f"- 有 **{review} 条**用例的事实断言标了 `needs_review`，"
            "这些 `must_contain` 需要按真实语料核校后才能当准数。"
        )
    else:
        out.append("- 没有 `needs_review` 用例：断言均已按 `samples/` 下样例语料核页、核证据原文。")
    out.append(
        "- 证据支撑度是 token 重叠的**下界**，不理解同义改写，会低估真实忠实度；"
        "线上应叠加人工抽检。"
    )
    out.append(
        "- token 是粗估：按当前/末轮问题与答案字符折算（多轮不含此前轮次、检索上下文，也不是全部模型调用），"
        "只能比较版本之间的相对变化，不能当账单；用它做 E6 成本结论会偏乐观。"
    )
    out.append(
        "- mock 数据只验证链路；真实结论必须 `--adapter live` 跑，并固定同一份语料与同一批用例。"
    )

    print("\n".join(out))


if __name__ == "__main__":
    main()
