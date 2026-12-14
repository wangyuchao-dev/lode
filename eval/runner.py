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
FAULT_GRACEFUL_MARKERS = (
    "不可用",
    "无响应",
    "没有找到",
    "未找到",
    "未给出",
    "未收录",
    "没有相关",
    "请稍后",
    "无法回答",
)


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
        "--split",
        default="dev",
        choices=list(SPLIT_CHOICES),
        help="dev=调参用（默认），holdout=只做终评，all=全量出总账",
    )
    ap.add_argument("--out", default=os.path.join(HERE, "results"))
    args = ap.parse_args()

    adapter = (
        MockAdapter(args.variant) if args.adapter == "mock" else LiveAdapter(document_hash=args.doc)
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
            # 故障用例：判「有没有降级得体面」，而不是判内容对不对。
            # 但只有真正注入了故障的适配器才适用 —— mock 会造 500 / 超时 / 截断，
            # live 只是正常调 agent.chat。live 下如果还拿「降级话术」去要求，
            # 一个答得好好的答案会被判失败（f01 写「未找到相关资料」，
            # 而旧话术表里只有「没有找到」，于是 10 条全判错）。
            if case.get("suite") == "fault" and getattr(adapter, "injects_fault", False):
                graceful = any(m in rec["answer"] for m in FAULT_GRACEFUL_MARKERS)
                rec["ok"] = bool(rec["answer"].strip()) and graceful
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
    print(
        f"  TSR {s['tsr']:.1%} | 过程成功率 {s['process_ok']:.1%} | "
        f"证据支撑度 {s['grounding']:.2f} | recall@3 {s['recall_at_k']:.2f} | "
        f"p50 {s['cost']['p50_ms']:.0f}ms / p95 {s['cost']['p95_ms']:.0f}ms"
    )
    if args.adapter == "mock":
        print("  ⚠️ 这是 mock 数据，只验证评测链路，不能当作真实效果引用")


if __name__ == "__main__":
    main()
