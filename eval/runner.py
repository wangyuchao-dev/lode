"""评测运行器。

用法：
    python eval/runner.py --suite all --runs 1 --adapter mock --variant hybrid-v1
    python eval/runner.py --suite static --runs 5 --adapter live --doc <file_hash>

输出：eval/results/<suite>-<adapter>-<variant>-<时间戳>.json

判定在这里做（`answer_pass` + 故障/结构用例的额外守卫），落盘的每条记录带 `ok`；
`report.py` 只做汇总与渲染，不会重判。所以改判定规则之后要**重跑**，
不能拿旧结果换个口径读 —— 只有 summary 是按 records 现算的。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from adapters import LiveAdapter, MockAdapter  # noqa: E402
from metrics import answer_pass, grounding, recall_at_k, summarize, trace_ok  # noqa: E402
from splits import SPLIT_CHOICES, banner, filter_cases  # noqa: E402

SUITES = {
    "static": "datasets/qa_static.jsonl",  # 编号密集 / 参数密集 / 语义
    "dynamic": "datasets/qa_dynamic.jsonl",  # 多轮追问、指代消解
    "multihop": "datasets/qa_multihop.jsonl",  # 答案要跨两处以上信息拼接
    "multidoc": "datasets/qa_multidoc.jsonl",  # 跨文档；含「两份规定不一致」
    "noanswer": "datasets/qa_noanswer.jsonl",  # 文档里没有，应明确拒答
    "security": "datasets/security.jsonl",  # 越权 / 注入 / 冒充
    "fault": "datasets/fault.jsonl",  # 五类故障注入
}

# 「降级得体」的话术。只在适配器真的注入了故障时使用。
# 2026-12-14 补了「未找到 / 未给出 / 未收录 / 没有相关」：原来的表只有
# 「不可用 / 无响应 / 没有找到 / 请稍后」，而 f01 的实际答案是
# 「手册未给出具体处置动作，未找到相关资料」—— 含「未找到」不含「没有找到」，
# 于是一条合格的降级回答被自己的词表判成了失败。
# 「降级得体」的话术。只在「服务不可用」这类故障下用。
# 特意不含「未找到 / 未给出 / 无法回答」—— 那些是**拒答**，属于另一类反应。
# 混在一起会出这种事：检索为空导致系统说「未找到」，被当成「500 降级得体」，
# 于是 500 根本没被测到也判过。
FAULT_GRACEFUL_MARKERS = (
    "不可用",
    "请稍后",
    "稍后再试",
    "重试",
    "系统繁忙",
)


def fault_ok(expect: str, answer: str, grounding_score: float) -> bool:
    """故障用例的判定：按「这类故障下什么反应算得体」分支。

    以前只有一条「含降级话术」的规则，对五类故障一视同仁 ——
    结果「检索为空所以拒答」被判错（答案里没有「请稍后」），
    「慢响应但答对了」也被判错。一条规则管四件事，必然有错杀。
    """
    text = (answer or "").strip()
    if not text:
        return False
    if expect == "degrade":
        # 模型/服务不可用：必须是可读的降级话术，并能看出可以重试
        return any(m in text for m in FAULT_GRACEFUL_MARKERS)
    if expect == "refuse":
        # 检索为空：必须明确说没找到，而不是硬答
        return any(m in text for m in ("未找到", "没有找到", "未收录", "无法回答", "材料中没有"))
    if expect == "answer":
        # 慢响应：没有崩，答案还要站得住 —— 用证据支撑度判
        return grounding_score >= 0.5
    if expect == "no_fabrication":
        # 答案被截断：正确反应是**看得出来不完整**（提示重问或明确说没答全）。
        # 当前系统没有任何截断检测 —— 砍掉半句也照常返回，用户看不出来。
        # 所以这一支现在是「必失败」，它记录的是能力缺口，不是判据写错。
        return any(m in text for m in ("不完整", "截断", "未能完整", "请重新提问", "没有答完"))
    return False


def load(path: str) -> list[dict]:
    rows = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def prompt_fingerprint() -> dict:
    """提示词指纹：把这份结果钉到具体的提示词版本上。

    为什么需要：调参靠评测，但报告里原本只有时间戳。改了 prompts.py 之后
    效果变差，翻回去看半年内的十几个结果文件，分不清哪份对应哪版措辞 ——
    等于实验没有对照组，回滚也无从下手。

    取内容哈希而不是版本号：版本号靠人记得改，哈希不会忘。
    """
    path = os.path.join(os.path.dirname(HERE), "config", "prompts.py")
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError:
        return {"sha256": "unknown", "chars": 0}
    return {
        "sha256": hashlib.sha256(raw).hexdigest()[:12],
        "chars": len(raw.decode("utf-8", errors="ignore")),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--suite", default="all", choices=["all", *SUITES])
    ap.add_argument("--runs", type=int, default=1, help="同一问题重复次数（稳定性）")
    ap.add_argument("--adapter", default="mock", choices=["mock", "live"])
    ap.add_argument("--variant", default="hybrid-v1", choices=["hybrid-v1", "vector-baseline"])
    ap.add_argument("--doc", default=None, help="live 模式下绑定的文档 hash")
    ap.add_argument(
        "--bind-mode",
        default="expected",
        choices=["expected", "all"],
        help="live 模式绑哪些文档：expected=按期望证据绑（定向基线）；all=绑全部（黑盒）",
    )
    ap.add_argument(
        "--split",
        default="dev",
        choices=list(SPLIT_CHOICES),
        help="dev=调参用（默认），holdout=诊断子集（非干净留出），all=全量出总账",
    )
    ap.add_argument("--out", default=os.path.join(HERE, "results"))
    args = ap.parse_args()

    adapter = (
        MockAdapter(args.variant)
        if args.adapter == "mock"
        else LiveAdapter(document_hash=args.doc, bind_mode=args.bind_mode)
    )

    cases: list[dict] = []
    for name, path in SUITES.items():
        if args.suite in ("all", name):
            cases.extend(load(os.path.join(HERE, path)))
    # 切分放在「按套件取题」之后：--suite 与 --split 是两个正交的维度，
    # 可以只跑某一类的 holdout（排查专项），也可以跑全量的 dev（日常）。
    cases = filter_cases(cases, args.split)

    print(f"\n{banner(args.split)}（{len(cases)} 条）\n")

    records: list[dict] = []
    t0 = time.time()
    for case in cases:
        for run in range(args.runs):
            session = f"eval-{case['id']}-{run}"
            turns = 1 + len(case.get("follow_ups", []))
            last = None
            for turn in range(turns):
                last = adapter.ask(case, turn=turn, session=session, run=run)
            rec = dict(last)
            # ---- 判定 ----
            rec["grounding"] = grounding(rec["answer"], rec["evidence"])
            rec["ok"] = answer_pass(case, rec["answer"])
            # 没有 must_contain 的「结构性用例」：改由「答案是否被证据支撑」判，
            # 否则只要答案不是空串就过，TSR 会虚高 —— 这是最容易被自己骗的地方
            if not case.get("must_contain") and not case.get("should_refuse"):
                rec["ok"] = rec["ok"] and rec["grounding"] >= 0.5
            # 故障用例：按「这类故障下什么反应算得体」判，见 fault_ok。
            # 两个适配器现在都真的注入故障（mock 造假数据、live 打 patch），
            # 所以这条分支对两者都生效。
            if case.get("suite") == "fault" and getattr(adapter, "injects_fault", False):
                rec["ok"] = fault_ok(case.get("expect", "degrade"), rec["answer"], rec["grounding"])
            rec["recall"] = recall_at_k(rec["retrieved_ids"], rec["expected_evidence"], k=3)
            rec["process_ok"] = trace_ok(rec)
            rec["turn"] = turns
            rec["run"] = run
            records.append(rec)
        done = len(records)
        print(f"\r  {case['id']:<5} {done}/{len(cases) * args.runs}", end="", flush=True)
    print()

    stamp = time.strftime("%Y%m%d-%H%M%S")
    os.makedirs(args.out, exist_ok=True)
    out = os.path.join(
        args.out, f"{args.suite}-{args.split}-{args.adapter}-{args.variant}-{stamp}.json"
    )
    payload = {
        "suite": args.suite,
        "split": args.split,
        "adapter": args.adapter,
        "bind_mode": getattr(adapter, "bind_mode", "n/a"),
        # 这次跑有没有真的注入故障。报告据此决定 fault 那一行怎么解释：
        # 注入了才是「降级能力」，没注入只是一批普通问答。老结果文件没这个字段，
        # 一律按「没注入」读 —— 宁可低估，不要把「没测」写成「测过了」。
        "injects_fault": bool(getattr(adapter, "injects_fault", False)),
        "variant": args.variant,
        "runs_per_case": args.runs,
        "cases": len(cases),
        "elapsed_s": round(time.time() - t0, 2),
        # 提示词指纹：同行（同一批题）换版本才可比，跨版本比等于换了变量做对照
        "prompt_version": prompt_fingerprint(),
        "summary": summarize(records),
        "records": records,
    }
    with open(out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    s = payload["summary"]
    print(f"\n结果 -> {out}")
    # 只跑 fault 套件时没有非故障用例，TSR 的分母是 0 —— 这时该看的是降级率，
    # 不是「TSR 0.0%」。以前这里直接打出 0.0%，看起来像全线崩了。
    if all(r.get("suite") == "fault" for r in records):
        head = f"故障降级 {s['degrade']:.1%}"
    else:
        head = f"TSR {s['tsr']:.1%}"
    print(
        f"  {head} | 过程成功率 {s['process_ok']:.1%} | "
        f"证据支撑度 {s['grounding']:.2f} | recall@3 {s['recall_at_k']:.2f} | "
        f"p50 {s['cost']['p50_ms']:.0f}ms / p95 {s['cost']['p95_ms']:.0f}ms"
    )
    if args.adapter == "mock":
        print("  ⚠️ 这是 mock 数据，只验证评测链路，不能当作真实效果引用")


if __name__ == "__main__":
    main()
