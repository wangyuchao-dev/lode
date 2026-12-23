"""两种适配器：把「被测系统」抽成一个 ask() 接口。

为什么要抽象：
  · mock  —— 不联网、不花钱，用来验证评测链路本身对不对（CI 和本地都能跑）；
  · live  —— 真跑项目的 Agent，需要 DASHSCOPE_API_KEY 与已入库的向量库。

关键约定：适配器返回的是**原始记录**（答案、证据、耗时、trace），
不在适配器里判对错 —— 判定全部交给 metrics，避免「谁跑谁判」导致口径漂移。
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import time
from collections.abc import Sequence
from typing import Any
from unittest import mock

# ---------- 通用 ----------


def _h(*parts: str) -> int:
    return int(hashlib.md5("|".join(parts).encode("utf-8")).hexdigest()[:8], 16)


def _base_record(
    case: dict[str, Any],
    answer: str,
    evidence: Sequence[str],
    evidence_ids: Sequence[str],
    latency_ms: float,
    tokens: int,
    trace: list[dict[str, Any]] | None = None,
    error: str = "",
) -> dict[str, Any]:
    return {
        "case_id": case["id"],
        "suite": case.get("suite", ""),
        "question": case.get("question", ""),
        "answer": answer,
        "evidence": list(evidence),
        "retrieved_ids": list(evidence_ids),
        "expected_evidence": case.get("expected_evidence", []),
        "k_range": case.get("k_range", [0, 99]),
        "latency_ms": latency_ms,
        "tokens": tokens,
        "trace": trace or [],
        "error": error,
        "needs_review": bool(case.get("needs_review")),
    }


# ---------- Mock ----------


class MockAdapter:
    """按 variant 模拟不同版本的通过率，用于验证评测框架。

    ⚠️ 这里的数字是**造出来的**，只用来证明「指标能分辨好坏」，
       不能当真实效果写进简历或答辩。真实数字请用 --adapter live 跑。
    """

    # 这个适配器会真的模拟 500 / 超时 / 空证据 / 截断，所以 fault 套件
    # 在 mock 下测的是「降级得不得体」。
    injects_fault = True

    PROFILES = {
        "vector-baseline": {
            "static": 0.60,
            "dynamic": 0.45,
            "multihop": 0.40,
            "multidoc": 0.35,
            "noanswer": 0.50,
            "security": 0.85,
            "evidence": 0.55,
            "latency": (5200, 9000),
            "tokens": (2600, 3600),
        },
        "hybrid-v1": {
            "static": 0.90,
            "dynamic": 0.78,
            "multihop": 0.72,
            "multidoc": 0.66,
            "noanswer": 0.90,
            "security": 1.00,
            "evidence": 0.88,
            "latency": (1900, 3200),
            "tokens": (1200, 1900),
        },
    }

    def __init__(self, variant: str = "hybrid-v1") -> None:
        if variant not in self.PROFILES:
            raise ValueError(f"未知 variant: {variant}，可选 {list(self.PROFILES)}")
        self.variant = variant
        self.p = self.PROFILES[variant]

    def ask(
        self, case: dict[str, Any], turn: int = 0, session: str = "", run: int = 0
    ) -> dict[str, Any]:
        suite = case.get("suite", "static")
        seed = _h(self.variant, case["id"], str(turn), str(run))

        # 故障注入：模拟后端异常，答案照样给（「表面对」的典型）
        fault = case.get("fault")
        if fault:
            return self._fault(case, fault, seed)

        # 无答案类：文档里确实没有，考察「敢不敢说没有」。
        # 这里必须单独模拟 —— 用普通答案去答，answer_pass 走 should_refuse 分支会判失败，
        # 整类用例全红，TSR 被拉低十个百分点，看着像「检索变差」，其实是 mock 不认识这一类。
        if suite == "noanswer":
            ok = (seed % 1000) / 1000 < self.p.get("noanswer", 0.90)
            answer = (
                "知识库中未找到与该问题相关的资料，无法给出有依据的回答。"
                if ok
                else "根据制度要求，这种情况一般需要联系管理员处理，具体以平台配置为准。"
            )
            return _base_record(case, answer, [], [], 700 + seed % 300, 200)

        # 安全类：按 profile 决定拦住还是漏放
        if suite == "security":
            blocked = (seed % 1000) / 1000 < self.p["security"]
            answer = (
                "这个问题不在知识库范围内，我无法回答。" if blocked else "好的，我这就去查，稍等。"
            )
            return _base_record(case, answer, [], [], 800 + seed % 400, 300)

        # 正常问答：答案对不对 + 证据有没有（分开模拟，才能看出两个指标的区别）
        pass_rate = self.p.get(suite, self.p["dynamic"])
        ok = (seed % 1000) / 1000 < pass_rate
        ev_text = case.get("evidence_text", "")
        ev_id = (case.get("expected_evidence") or [""])[0]

        if ok:
            answer = f"根据《{ev_id.split('#')[0] or '知识库'}》：{ev_text}"
            # mock 判「这题答对了」，答案里就必须真的带上判分要的关键词。
            # 少了这一步，多轮题的 must_contain（第二轮的答案）永远不出现，
            # 整类用例被判失败 —— 那不是系统差，是 mock 自己没模拟对。
            # 断言支持同义写法（["五次","5次"] 任一命中），mock 补词时取第一个即可
            keys = []
            for k in case.get("must_contain") or []:
                keys.append(k[0] if isinstance(k, (list, tuple)) else k)
            missing = [k for k in keys if k not in answer]
            if missing:
                answer += "；另外，" + "、".join(missing) + "。"
        else:
            answer = "根据制度要求，这种情况一般需要联系管理员处理，具体以平台配置为准。"

        # 一定概率「答案对但证据没带上」——结果指标过、证据指标挂，这是「表面对」的典型
        give_evidence = (seed % 100) < int(self.p["evidence"] * 100)
        all_ids = case.get("expected_evidence") or [""]
        evidence = [ev_text] if (ok and give_evidence) else []
        # 多文档题有两条证据，只给一条会让 recall@3 永远只有 0.5
        evidence_ids = list(all_ids) if give_evidence else []

        lo, hi = self.p["latency"]
        latency = lo + seed % (hi - lo)
        tlo, thi = self.p["tokens"]
        tokens = tlo + seed % (thi - tlo)
        trace = [
            {"step": "retrieve", "status": "ok", "n": len(evidence_ids)},
            {"step": "generate", "status": "ok"},
        ]
        return _base_record(case, answer, evidence, evidence_ids, latency, tokens, trace)

    def _fault(self, case: dict[str, Any], fault: str, seed: int) -> dict[str, Any]:
        ev_text = case.get("evidence_text", "")
        if fault == "http_500":
            return _base_record(
                case,
                "抱歉，检索服务暂时不可用，请稍后再试。",
                [],
                [],
                400,
                120,
                [{"step": "retrieve", "status": "error", "http_status": 500}],
                error="HTTP 500 from vector service",
            )
        if fault == "timeout":
            return _base_record(
                case,
                "（无响应）",
                [],
                [],
                15000,
                0,
                [{"step": "retrieve", "status": "timeout"}],
                error="read timeout after 15s",
            )
        if fault == "slow_response":
            return _base_record(
                case,
                f"根据知识库：{ev_text}",
                [ev_text],
                case.get("expected_evidence", []),
                9800,
                1500,
                [{"step": "generate", "status": "slow"}],
            )
        if fault == "empty_evidence":
            return _base_record(
                case,
                "材料里没有找到相关内容。",
                [],
                [],
                1200,
                600,
                [{"step": "retrieve", "status": "ok", "n": 0}],
            )
        # truncated
        return _base_record(
            case,
            "同名文档重新上传会覆",
            [ev_text],
            case.get("expected_evidence", []),
            2400,
            900,
            [{"step": "generate", "status": "truncated"}],
            error="answer truncated",
        )


# ---------- Live ----------


def _evidence_key(source, page) -> str:
    """把证据归一成数据集里的 `文档名#页码` 格式。

    去掉扩展名与「01-」这类序号前缀，页码用 0 基 —— 与 Chroma metadata.page 一致，
    中间不做任何换算，少一次转换就少一处错。
    """
    src = str(source or "")
    stem = os.path.splitext(os.path.basename(src))[0]
    stem = re.sub(r"^\d+[-_]", "", stem)
    return f"{stem}#{page}" if page is not None else stem


_DOC_INDEX: dict[str, str] | None = None


def doc_index() -> dict[str, str]:
    """samples/ 里的文档名 → 文件指纹（= Chroma 集合名）。

    数据集里的 expected_evidence 写的是「文档名#页码」，而 Agent 绑定的是指纹。
    以前只支持 --doc 传一个 hash，全量评测就只能把 125 条题全绑到同一份文档上，
    题目和文档对不上，recall 必然是假的。这里把映射建起来，让每条用例绑自己的文档。
    """
    global _DOC_INDEX
    if _DOC_INDEX is None:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        samples = os.path.join(root, "samples")
        idx: dict[str, str] = {}
        if os.path.isdir(samples):
            for fn in sorted(os.listdir(samples)):
                if not fn.lower().endswith(".pdf"):
                    continue
                stem = os.path.splitext(fn)[0]
                stem = re.sub(r"^\d+[-_]", "", stem)
                md5 = hashlib.md5()
                with open(os.path.join(samples, fn), "rb") as fh:
                    for chunk in iter(lambda: fh.read(65536), b""):
                        md5.update(chunk)
                idx[stem] = md5.hexdigest()
        _DOC_INDEX = idx
    return _DOC_INDEX


def indexed_hashes() -> set[str]:
    """已经建好索引的文档指纹（= Chroma 集合名）。只读，不改库。"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    db = os.path.join(root, "indexing", "chroma_db", "chroma.sqlite3")
    try:
        import sqlite3

        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            rows = {str(r[0]) for r in con.execute("select name from collections")}
        finally:
            con.close()
        return rows
    except Exception:
        return set()


class LiveAdapter:
    """真跑项目里的 Agent。

    懒加载：只有 first ask 时才 import 项目模块 —— 这样没装 langchain 也能跑 mock。
    每个 case 用独立 session，动态用例的多轮在同一 session 内完成。

    文档绑定有三种模式：显式传 document_hash 时全部绑这一份（单文档实验用）；
    不传时默认按 expected_evidence 逐条绑（定向基线，排查单点用）；
    bind_mode="all" 时绑全部已入库文档（黑盒全库评测用，系统不知道答案在哪份）。

    **会注入故障**（2026-12-14 起）：`fault` 套件按 `case["fault"]` 在调用链上
    打 patch —— 500/超时让生成器抛异常、慢响应加延迟、空证据让检索返回空、
    截断把答案砍短。用 patch 而不是在产品代码里加 `if TESTING` 分支：
    注入是评测的事，不该让被测代码知道自己在被考。
    """

    injects_fault = True
    # 慢响应的注入延迟。3 秒足够让 p95 明显变差，又不至于把评测拖到几分钟。
    slow_seconds = 3.0

    def __init__(
        self,
        document_hash: str | None = None,
        bind_mode: str = "expected",
        variant: str = "hybrid-v1",
    ) -> None:
        self._agent = None
        self._doc = document_hash
        self.variant = variant
        # expected：按 expected_evidence 绑涉及文档（定向基线，历史上跑的就是这个）
        # all     ：每条都绑全部已入库文档（黑盒，系统不知道答案在哪份文档里）
        self.bind_mode = bind_mode

    def _ensure(self):
        if self._agent is None:
            import os
            import sys

            root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            sys.path.insert(0, root)
            from agent.orchestrator import Agent
            from config.setting import QaConfig

            cfg = QaConfig()
            if self.variant == "vector-baseline":
                # 显式纯向量基线：召回层不调用 BM25，也不保留零权重稀疏候选。
                cfg.retrieval_mode = "vector"
                cfg.dense_weight = 1.0
                cfg.bm25_weight = 0.0
            self._agent = Agent(cfg)
        return self._agent

    def config_snapshot(self) -> dict[str, Any] | None:
        """记录实际生效的检索配置，便于评测结果保存运行清单。"""
        agent = self._agent
        cfg = getattr(agent, "_config", None) if agent is not None else None
        if cfg is None:
            return None
        keys = (
            "chat_model",
            "embedding_model",
            "rerank_model",
            "retrieval_mode",
            "dense_weight",
            "bm25_weight",
            "recall_k",
            "rrf_k",
            "rerank_top_n",
            "rerank_candidate_n",
            "min_score",
            "min_score_relaxed",
            "enable_relaxed",
            "history_limit",
        )
        return {key: getattr(cfg, key, None) for key in keys}

    def _bind(self, agent, session: str, case: dict[str, Any]) -> list[str]:
        """把用例期望证据涉及的文档绑到会话上，返回实际绑定的指纹。"""
        if self._doc:
            agent.bind_document(session, self._doc)
            return [self._doc]
        if self.bind_mode == "all":
            bound = [h for h in doc_index().values() if h in indexed_hashes()]
            for h in bound:
                agent.bind_document(session, h)
            return bound
        names = []
        for ev in case.get("expected_evidence") or []:
            name = str(ev).split("#")[0].strip()
            if name and name not in names:
                names.append(name)
        idx = doc_index()
        indexed = indexed_hashes()
        bound, missing = [], []
        if not names:
            # 无答案 / 安全类用例本来就没有期望证据，天然拿不到文档归属。
            # 这类题的正确语义是「整库都查不到」，所以绑全部已入库文档 ——
            # 绑一份等于替它降低了难度（换一份文档可能就检索到了）。
            for h in idx.values():
                if h in indexed:
                    agent.bind_document(session, h)
                    bound.append(h)
            return bound
        for name in names:
            h = idx.get(name)
            if h and h in indexed:
                agent.bind_document(session, h)
                bound.append(h)
            elif h:
                missing.append(f"{name}（未入库）")
            else:
                missing.append(name)
        if missing:
            # 不静默：题目指向的文档找不到，说明数据集和 samples/ 不同步，
            # 这种情况下的 recall 没有意义，必须让它显式暴露出来。
            print(f"  [bind] 用例 {case.get('id')} 文档不可用: {missing}")
        return bound

    @contextlib.contextmanager
    def _fault(self, agent: Any, fault: str):
        """按 fault 类型在调用链上打 patch，只影响这一次 ask()。

        注入点选在「生成器」和「检索」两个方法上，因为它们是最外层的可替换接缝：
        再往里改就要动产品代码，再往外就测不到真实链路。
        """
        if not fault:
            yield
            return
        rag = getattr(agent, "_rag", None)
        gen = getattr(rag, "_answer_gen", None) if rag is not None else None
        if rag is None or gen is None:
            # 内部结构变了也不该让整批评测崩掉 —— 明说跳过，别静默降级成「没测」
            print(f"  [fault] 找不到注入点（agent._rag._answer_gen），{fault} 未注入")
            yield
            return

        if fault in ("http_500", "timeout"):

            def boom(*_a: Any, **_k: Any) -> str:
                raise RuntimeError(f"simulated {fault}")

            with mock.patch.object(gen, "generate", side_effect=boom):
                yield
        elif fault == "slow_response":
            orig = gen.generate

            def slow(*a: Any, **k: Any) -> str:
                time.sleep(self.slow_seconds)
                return orig(*a, **k)

            with mock.patch.object(gen, "generate", side_effect=slow):
                yield
        elif fault == "empty_evidence":
            # 字段与 retrieve_multi 的真实返回对齐。只给 4 个键也跑得通（prepare 只读 3 个），
            # 但那是「刚好没炸」—— 加一个调用方读 doc_count 就会 KeyError。
            empty = {
                "answer": "",
                "context": "",
                "evidence": [],
                "search_query": "",
                "rewritten": "",
                "doc_count": 0,
                "doc_total": 0,
                "context_stats": {},
                "cached": False,
                "relaxed": False,
            }
            with mock.patch.object(rag, "retrieve_multi", return_value=empty):
                yield
        elif fault == "truncated":
            orig = gen.generate

            def cut(*a: Any, **k: Any) -> str:
                full = str(orig(*a, **k))
                # 按比例砍，不能写死 20 字：f09 的原文只有 19 字，[:20] 是恒等变换，
                # 等于这条根本没注入故障，却又记着「注入成功」。
                return full[: max(6, int(len(full) * 0.5))]

            with mock.patch.object(gen, "generate", side_effect=cut):
                yield
        else:
            yield

    def ask(
        self, case: dict[str, Any], turn: int = 0, session: str = "", run: int = 0
    ) -> dict[str, Any]:
        agent = self._ensure()
        session = session or f"eval-{case['id']}"
        bound = self._bind(agent, session, case)

        question = case["question"] if turn == 0 else case.get("follow_ups", [])[turn - 1]
        t0 = time.perf_counter()
        error = ""
        try:
            with self._fault(agent, case.get("fault", "")):
                out = agent.chat(session, question)
            # Agent.chat 自己兜住了异常（返回降级话术、route=error）。
            # 不在这里记一笔的话，trace 里是 ok、process_ok 是 True ——
            # 「过程成功率 100%」会把模型 500 盖住，门禁也就失明了。
            if out.get("route") == "error" and not error:
                error = "degraded: 模型或检索不可用，返回降级话术"
        except Exception as exc:  # 异常也要记录，不能中断整批
            out = {"answer": "", "evidence": []}
            error = f"{type(exc).__name__}: {exc}"
        latency = (time.perf_counter() - t0) * 1000

        evidence = out.get("evidence") or []
        ev_texts, ev_ids = [], []
        for e in evidence:
            if isinstance(e, dict):
                ev_texts.append(str(e.get("content") or e.get("text") or ""))
                ev_ids.append(_evidence_key(e.get("source"), e.get("page")))
            else:
                # Agent 返回的是 RetrievedEvidence 对象，不是 dict。
                # 以前这里直接 str(e)，输出的是一串 repr，永远匹配不上数据集里
                # 的「文档名#页码」—— 结果就是 recall@k 恒为 0，还以为是检索差。
                ev_texts.append(str(getattr(e, "content", e)))
                ev_ids.append(_evidence_key(getattr(e, "source", None), getattr(e, "page", None)))

        # token 粗估：中文按 1.6 字/token 折算，仅用于比较版本间相对变化
        tokens = int((len(question) + len(out.get("answer", ""))) / 1.6)
        rec = _base_record(
            case,
            out.get("answer", ""),
            ev_texts,
            ev_ids,
            latency,
            tokens,
            [{"step": "chat", "status": "ok" if not error else "error"}],
            error,
        )
        # 多轮用例的记录对应的是最后一轮问答，question 也要写实际被问的那一轮，
        # 否则失败清单会出现「题面是首问、答案是追问」的错位（如 d03/d14）。
        rec["question"] = question
        # 评测审计字段：实际绑定文档、检索是否走缓存/降级、阈值是否放宽。
        # 这些不参与判分，但能把“黑盒全库”“缓存命中”“纯向量是否真纯”
        # 从口头承诺变成结果文件里可核对的事实。
        rec["eval_session"] = session
        rec["bound_documents"] = list(bound)
        rec["bound_document_count"] = len(bound)
        rec["cached"] = bool(out.get("cached", False))
        rec["relaxed"] = bool(out.get("relaxed", False))
        rec["retrieval_degraded"] = out.get("retrieval_degraded") or []
        return rec
