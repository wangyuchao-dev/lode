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
import glob
import hashlib
import json
import os
import re
import sys
import time
import uuid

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


def _file_fingerprint(relpath: str) -> dict:
    """记录判分/运行器源码指纹，避免“结果文件在、判分版本却说不清”。"""
    path = os.path.join(HERE, relpath)
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError:
        return {"sha256": "unknown", "bytes": 0}
    return {"sha256": hashlib.sha256(raw).hexdigest()[:16], "bytes": len(raw)}


def dataset_fingerprint() -> dict:
    """题库指纹 + 各文件条数；数据哪怕未提交，也能从结果反查当时用的是哪版题。"""
    h = hashlib.sha256()
    counts: dict[str, int] = {}
    files = sorted(glob.glob(os.path.join(HERE, "datasets", "*.jsonl")))
    for path in files:
        name = os.path.basename(path)
        try:
            with open(path, "rb") as f:
                raw = f.read()
        except OSError:
            continue
        h.update(name.encode("utf-8"))
        h.update(b"\0")
        h.update(raw)
        h.update(b"\0")
        counts[name] = sum(1 for line in raw.splitlines() if line.strip())
    return {
        "sha256": h.hexdigest()[:16],
        "files": len(counts),
        "counts": counts,
    }


def _git_fingerprint() -> dict:
    """只读记录当前仓库状态；不在 git 目录中运行（如临时测试）时降级为 unknown。"""
    root = os.path.dirname(HERE)
    try:
        import subprocess

        def run(*cmd: str) -> str:
            return subprocess.check_output(
                ["git", "-C", root, *cmd],
                text=True,
                stderr=subprocess.DEVNULL,
            ).strip()

        return {"head": run("rev-parse", "HEAD"), "dirty": bool(run("status", "--porcelain"))}
    except Exception:
        return {"head": "unknown", "dirty": None}


def new_batch_id() -> str:
    """每次评测运行的唯一批次号：文件/会话/内存库都以它为锚点。"""
    return f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"


def make_session_prefix(batch_id: str, variant: str, bind_mode: str) -> str:
    """同一批次里区分配置；会话名还会再带题号与重复编号。"""
    return f"eval-{batch_id}-{variant}-{bind_mode}"


def memory_key(session: str) -> str:
    """与 agent.memory.SESSION_KEY + agent.persistence 的键保持一致。"""
    return f"session：{session}"


def check_first_turn_clean(persistence, session: str) -> None:
    """首轮前必须没有任何历史/事实/摘要，否则就是跨批次污染。"""
    key = memory_key(session)
    db = persistence.db()
    history = db.get_messages(key)
    facts = db.get_facts(key)
    summary = db.get_summary(key)
    if history or facts or summary:
        raise RuntimeError(
            f"评测隔离失败：会话 {session} 首轮前已有历史 {len(history)} 条、"
            f"事实 {len(facts)} 个、摘要 {bool(summary)}；拒绝在污染会话上继续"
        )


def check_prior_turns_only(persistence, session: str, questions: list[str], turn: int) -> None:
    """第 turn 轮前，只允许出现本题此前轮次的问答，不能有别的会话内容。"""
    rows = persistence.db().get_messages(memory_key(session))
    if not rows:
        return
    roles = [r for r, _ in rows]
    if (
        len(rows) % 2
        or roles[0::2] != ["human"] * (len(rows) // 2)
        or roles[1::2] != ["ai"] * (len(rows) // 2)
    ):
        raise RuntimeError(f"评测隔离失败：会话 {session} 的消息结构异常：{roles}")
    humans = [c for r, c in rows if r == "human"]
    # 某轮生成失败时 Agent 不写记忆，所以允许更短；但不允许出现本题以外的内容。
    if len(humans) > turn or humans != questions[: len(humans)]:
        raise RuntimeError(f"评测隔离失败：会话 {session} 在第 {turn} 轮前含本题之外的记忆")


def _validate_batch_id(batch_id: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", batch_id):
        raise SystemExit("--batch-id 只能包含字母、数字、点、下划线和连字符")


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
    ap.add_argument(
        "--out",
        default=os.path.join(HERE, "results"),
        help="结果 JSON 输出目录；返回的 records 可被 report.py 直接重算",
    )
    ap.add_argument(
        "--batch-id",
        default=None,
        help="评测批次号；默认自动生成（时间戳+随机后缀），用于隔离会话与记忆库",
    )
    ap.add_argument(
        "--memory-db",
        default=None,
        help="live 评测使用的独立 SQLite 记忆库；默认新建 runtime/eval_memory/eval-<batch>.sqlite",
    )
    ap.add_argument(
        "--judge-version",
        default=os.getenv("LODE_JUDGE_VERSION", "current"),
        help="判分规则版本标签；实际判分源码指纹也会写入结果",
    )
    args = ap.parse_args()

    batch_id = args.batch_id or new_batch_id()
    _validate_batch_id(batch_id)
    session_prefix = make_session_prefix(batch_id, args.variant, args.bind_mode)

    # live 评测必须每次使用独立 SQLite 记忆库：固定 session 名 + 共享库会把
    # 上一次（甚至上一个配置）的问答/事实/摘要带进本次首轮。mock 不写记忆，
    # 不需要这个分支。
    memory_persistence = None
    memory_db = None
    memory_isolation = None
    if args.adapter == "live":
        root = os.path.dirname(HERE)
        if root not in sys.path:
            sys.path.insert(0, root)
        from agent import persistence as memory_persistence  # noqa: PLC0415

        memory_db = args.memory_db or os.path.join(
            root, "runtime", "eval_memory", f"eval-{batch_id}.sqlite"
        )
        memory_db = os.path.abspath(memory_db)
        memory_persistence.set_db_path(memory_db)
        memory_isolation = {
            "mode": "per-run-sqlite",
            "batch_id": batch_id,
            "session_prefix": session_prefix,
            "memory_db": memory_db,
            "first_turn_checks": 0,
            "prefix_checks": 0,
            "failures": 0,
        }
        print(f"评测记忆库：{memory_db}")

    adapter = (
        MockAdapter(args.variant)
        if args.adapter == "mock"
        else LiveAdapter(
            document_hash=args.doc,
            bind_mode=args.bind_mode,
            variant=args.variant,
        )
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
        questions = [case["question"], *case.get("follow_ups", [])]
        for run in range(args.runs):
            session = f"{session_prefix}-{case['id']}-{run}"
            turns = 1 + len(case.get("follow_ups", []))
            last = None
            turn_records: list[dict[str, object]] = []
            for turn in range(turns):
                if memory_persistence is not None:
                    # 首轮前要求空；后续轮只允许本题此前轮次。隔离一旦失效，
                    # 这批结果就不可用于比较，立即停止而不是带着污染跑完。
                    if turn == 0:
                        check_first_turn_clean(memory_persistence, session)
                        memory_isolation["first_turn_checks"] += 1
                    else:
                        check_prior_turns_only(memory_persistence, session, questions, turn)
                        memory_isolation["prefix_checks"] += 1
                last = adapter.ask(case, turn=turn, session=session, run=run)
                # 多轮题的 artifacts 必须同时保留各轮问答；E4 盲标要展示完整对话，
                # 同时明确只判最后一轮。只存首问会和末轮答案错位（旧 E4 的问题）。
                turn_records.append(
                    {
                        "turn": turn,
                        "question": questions[turn],
                        "answer": last.get("answer", ""),
                    }
                )
            rec = dict(last)
            rec["turns"] = turn_records
            rec["question"] = questions[-1]
            rec["eval_batch_id"] = batch_id
            rec["eval_session"] = session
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
        "dataset_fingerprint": dataset_fingerprint(),
        # 评测隔离与运行清单：结果可追溯到批次、独立记忆库、判分源码与配置。
        "eval_batch_id": batch_id,
        "eval_session_prefix": session_prefix,
        "judge_version": args.judge_version,
        "judge_fingerprint": _file_fingerprint("metrics.py"),
        "runner_fingerprint": _file_fingerprint("runner.py"),
        "git": _git_fingerprint(),
        "memory_isolation": memory_isolation,
        "adapter_config": (
            adapter.config_snapshot() if hasattr(adapter, "config_snapshot") else None
        ),
        "command": [sys.executable, *sys.argv],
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
