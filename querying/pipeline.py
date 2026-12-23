"""在线问答流水线（检索 + 生成）。

拆成三步，方便普通问答与流式问答复用：
  rewrite_query()                     查询改写（消解指代）
  retrieve_multi()                    跨文档召回 → RRF 融合 → 精排 → 阈值过滤
  generate_answer() / stream_answer() 依据证据生成

上下文为空时直接返回「未找到相关资料」，不调模型。"""

import os
import sys

# 必须放在所有项目内 import 之前：
# 顶层 import 在模块加载时就执行，放到 __main__ 里再改 sys.path 已经晚了
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import contextlib
import json
import logging
from typing import Any

from langchain_chroma import Chroma
from langchain_community.chat_models import ChatTongyi
from langchain_community.embeddings import DashScopeEmbeddings
from langchain_core.messages import BaseMessage

from config.setting import QaConfig
from core.cache import build_cache, corpus_fingerprint
from core.context_budget import estimate_tokens
from core.metrics import metrics
from core.postcheck import postcheck
from core.tracing import span
from indexing.vector_storage import VectorStoreManager
from querying.answer import AnswerGenerator
from querying.hybrid_retriever import HybridRetriever

log = logging.getLogger("querying.pipeline")

# 用绝对导入：querying 目录没有 __init__.py，
# 写 from .xxx import 直接运行时会报 "attempted relative import with no known parent package"
from querying.query_rewrite import QueryRewriter
from querying.retrank import RerankPipeline, RetrievedEvidence
from querying.rrf import rrf_fuse


def _documents_attr(config, prefix: str, docs, role: str = "") -> dict:
    """把检索/精排结果压成 OpenInference 的文档属性。

    RETRIEVER 用 retrieval.documents.N.document.*，
    RERANKER 用 reranker.output_documents.N.document.* —— 属性名对上了，
    Phoenix / Langfuse 才会把它渲染成「文档列表 + 分数」，而不是一堆散装标签。

    正文（document.content）受 OTEL_RECORD_CONTENT 控制：默认只记来源页码和分数，
    够回答「卡在哪一步、召回了哪几页」，但不会把内部资料原文送进追踪系统。
    """
    record = getattr(config, "otel_record_content", False)
    key = f"{prefix}.{role}_documents" if role else f"{prefix}.documents"
    out: dict = {}
    for i, d in enumerate((docs or [])[:10]):
        meta = getattr(d, "metadata", None)
        meta = meta if isinstance(meta, dict) else {}
        source = getattr(d, "source", None) or meta.get("source") or ""
        page = getattr(d, "page", None)
        if page is None:
            page = meta.get("page")
        score = getattr(d, "score", None)
        doc_id = getattr(d, "parent_id", None) or meta.get("id") or f"doc-{i}"
        base = f"{key}.{i}.document"
        out[f"{base}.id"] = str(doc_id)
        if score is not None:
            with contextlib.suppress(TypeError, ValueError):
                out[f"{base}.score"] = float(score)
        if source or page is not None:
            out[f"{base}.metadata"] = json.dumps(
                {"source": os.path.basename(str(source)), "page": page}, ensure_ascii=False
            )
        if record:
            body = getattr(d, "page_content", None)
            if body is None:
                body = getattr(d, "content", "")
            out[f"{base}.content"] = str(body)[:300]
    return out


def _render_evidence(ev: RetrievedEvidence, idx: int) -> str:
    """单条证据的上下文格式。

    格式必须与提示词约定一致（`编号对应上下文的【证据N】`），
    也和 RerankPipeline 内部保持一致 —— 两处格式不同会让引用编号对不上。
    """
    page = f"第{ev.page + 1}页" if ev.page is not None else "未知页"
    where = f"{page} | {ev.parent_title}" if getattr(ev, "parent_title", None) else page
    return f"[证据{idx} | 来源：{ev.source} | {where}]\n{ev.content}"


def _dump_evidence(ev: RetrievedEvidence) -> dict:
    """证据对象 → 可 JSON 序列化的 dict（缓存用）"""
    return {"content": ev.content, "source": ev.source, "page": ev.page, "score": ev.score}


def _build_skills():
    """建技能注册表；目录不存在或解析失败就返回 None（绝不阻断问答）。

    技能是「锦上添花」：它规定同类问题的组织方式，不该成为启动的硬依赖。
    """
    from pathlib import Path

    from skills.registry import SkillRegistry

    root = Path(__file__).resolve().parent.parent / "skills"
    if not root.is_dir():
        return None
    try:
        reg = SkillRegistry(str(root))
        reg.index()
        return reg
    except Exception as exc:
        log.warning("技能注册表加载失败，按无技能运行：%s: %s", type(exc).__name__, exc)
        return None


class RagPipeline:
    """RAG 在线问答流水线"""

    def __init__(self, config: QaConfig):
        self._config = config
        self._llm = ChatTongyi(model=self._config.chat_model)
        self._embeddings = DashScopeEmbeddings(model=self._config.embedding_model)
        self._vectorstores = {}  # 缓存向量库
        self._hybrid_cache = {}  # 缓存混合检索器（BM25 索引建一次就够）

        # 检索缓存：key 里带「语料指纹」，加/删文档后自动失效，不靠人记得清。
        # 没配 REDIS_URL 时自动退化成进程内缓存，服务照常起。
        self._cache = build_cache(os.getenv("REDIS_URL"), namespace="zy")

        # 技能注册表：只读 front-matter 建目录，命中才展开正文。
        # 几十个技能也只占几行上下文 —— 全塞进提示词等于每次都付一遍钱。
        self._skills = _build_skills()

        # 构造时就建好子组件（原来是懒加载，并行调用时可能拿到 None）
        self._rewriter = QueryRewriter(self._llm)
        self._rerank_pipeline = RerankPipeline(self._config)
        self._answer_gen = AnswerGenerator(self._llm)

    def _load_vectorstore(self, file_hash: str) -> Chroma:
        """加载向量库（带缓存）"""
        cache_key = file_hash
        if cache_key not in self._vectorstores:
            manager = VectorStoreManager(self._config, self._embeddings)
            self._vectorstores[cache_key] = manager.load_or_build(file_hash)
        return self._vectorstores[cache_key]

    def _get_hybrid(self, vectorstore, cache_key: str) -> HybridRetriever:
        """混合检索器按文档缓存：BM25 索引只需要建一次"""
        if cache_key not in self._hybrid_cache:
            self._hybrid_cache[cache_key] = HybridRetriever(vectorstore, self._config)
        return self._hybrid_cache[cache_key]

    def skills_text(self, question: str) -> str:
        """按问题匹配技能，返回要注入提示词的正文（没命中就是空串）。

        匹配靠 front-matter 里的 keywords + summary，不做语义检索 ——
        技能数量级是几十，关键词足够；真到几百个再换向量召回。
        """
        if not self._skills:
            return ""
        try:
            return self._skills.render(question, max_skills=1)
        except Exception as exc:  # 技能坏了不能拖垮问答
            log.warning("技能渲染失败，按无技能处理：%s: %s", type(exc).__name__, exc)
            return ""

    def rewrite_query(
        self,
        question: str,
        chat_history: list[BaseMessage],
        entity_hint: str = "",
        entities: list[str] | None = None,
    ) -> str:
        """
        对外暴露的查询改写入口。

        Agent 需要「先判要不要改写、再决定跑不跑」，直接访问 self._rag._rewriter
        属于跨层拿私有成员，这里包一层公开方法收口。

        entity_hint / entities 是多轮消解的拐杖：上一轮聊的是哪个错误码、哪份文档，
        由 Agent 抽好再传进来，改写器不用自己从 chat_history 里猜。
        """
        return self._rewriter.rewrite(
            question, chat_history, entity_hint=entity_hint, entities=entities
        )

    def query(
        self,
        file_hash: str,
        question: str,
        chat_history: list[BaseMessage],
        *,
        recall_k: int = 10,
        top_k: int = 4,
        precomputed_query: str = None,
    ) -> dict[str, Any]:
        """
        单文档查询 —— 保留旧签名，内部走多文档逻辑（只传一份）。

        兼容原因：eval_retrieval.py、tests、老的调用方都还是按单文档写的，
        多文档改造不应该让它们全部返工。
        """
        return self.query_multi(
            [file_hash],
            question,
            chat_history,
            recall_k=recall_k,
            top_k=top_k,
            precomputed_query=precomputed_query,
        )

    def query_multi(
        self,
        file_hashes: list[str],
        question: str,
        chat_history: list[BaseMessage],
        *,
        recall_k: int = 10,
        top_k: int = 4,
        precomputed_query: str = None,
    ) -> dict[str, Any]:
        """
        跨多份文档的 RAG 查询（检索 + 生成，一次性返回）。

        内部拆成两步：retrieve_multi() 负责找证据，这里再调模型生成。
        拆开是为了让流式接口复用同一套检索逻辑（先检索，再逐字流式生成）。
        """
        found = self.retrieve_multi(
            file_hashes,
            question,
            chat_history,
            recall_k=recall_k,
            top_k=top_k,
            precomputed_query=precomputed_query,
        )

        # 没有任何一条证据过阈值：直接给固定答复，不调模型。
        # 既省一次调用，也从根上杜绝「拿无关内容硬编」。
        if not found["context"]:
            found["answer"] = "未找到相关资料。"
        else:
            # 注意：这里传【原始问题】而不是改写后的 search_query。
            # 改写的目的是「让检索更准」，不是「替换用户的话」——
            # 用户原话里的编号、时间、限定词一旦被改写丢掉，答案就会跑偏。
            raw = self._answer_gen.generate(
                question, chat_history, found["context"], self.skills_text(question)
            )
            found["answer"], found["postcheck"] = self.verify(raw, found["evidence"])
        return found

    def verify(self, answer: str, evidence_list: list[RetrievedEvidence]) -> tuple[str, dict]:
        """生成后的校验：抓「证据里没有的错误码/数字/日期」。

        刻意不做「自动改写数字」—— 把 15 分钟改回 5 分钟，等于用程序替模型
        编第二个答案，比原来的错更危险。这里只做两件事：
          · 关键事实在证据里找不到 → 整条替换为保守话术；
          · 引用了不存在的片段编号 → 只移除编号，重排会把引用指错。
        """
        contents = [e.content for e in evidence_list]
        report = postcheck(answer, contents, len(contents))
        if not report.ok:
            log.warning(
                "后置校验未通过 action=%s kinds=%s",
                report.action,
                [v.kind for v in report.violations],
            )
        return report.answer, report.as_dict()

    def retrieve_multi(
        self,
        file_hashes: list[str],
        question: str,
        chat_history: list[BaseMessage],
        *,
        recall_k: int = 10,
        top_k: int = 4,
        precomputed_query: str = None,
    ) -> dict[str, Any]:
        """
        只做检索，不生成答案。

        Args:
            file_hashes: 本次会话已绑定的所有文档指纹（一份文档一个 Chroma 集合）
            question: 用户原始问题
            chat_history: 对话上下文（含摘要与事实槽）
            recall_k: **每份文档**各自召回的条数
            top_k: 精排后最终保留的证据条数
            precomputed_query: 外部已经算好的改写结果（与意图识别并行时复用）

        Returns:
            dict: evidence / context / search_query / rewritten / doc_count / doc_total

        为什么跨文档要再过一次 RRF：
            每份文档都是各自召回的，各自的相关性分数不可比（不同集合的向量距离、
            不同 BM25 语料统计），所以只能按「在这份文档里排第几」来合并 ——
            这正是 RRF 的适用场景，和单文档内「向量 vs BM25」融合是同一个道理。
        """
        # 1. 查询改写（消除指代，把追问变成能独立检索的查询）
        search_query = precomputed_query or self._rewriter.rewrite(question, chat_history)

        # 1.5 检索缓存：改写之后、召回之前。
        # key 用「改写后的查询」而不是原问题 —— 同一个问题在不同上下文里
        # 改写结果不同（「那它呢」指代不同），用原问题做 key 会串答案。
        # 参数也进 key：调了 recall_k / min_score 就应该是另一个结果。
        fp = corpus_fingerprint(file_hashes or [])
        cache_key = self._cache.build_key(
            "retrieve",
            search_query,
            corpus_fp=fp,
            params={
                "recall_k": recall_k,
                "top_k": top_k,
                "min_score": self._config.min_score,
                "min_score_relaxed": getattr(self._config, "min_score_relaxed", None),
                "enable_relaxed": getattr(self._config, "enable_relaxed", None),
                # 检索模式/权重/融合参数必须进缓存键：否则同一问题的纯向量
                # 与混合结果会互相复用，E5 对照就被缓存污染了。
                "retrieval_mode": getattr(self._config, "retrieval_mode", "hybrid"),
                "dense_weight": getattr(self._config, "dense_weight", None),
                "bm25_weight": getattr(self._config, "bm25_weight", None),
                "rrf_k": getattr(self._config, "rrf_k", None),
                # 换了 embedding / rerank 模型，旧向量与旧分数都不再可比
                "emb": self._config.embedding_model,
                "rerank": self._config.rerank_model,
            },
        )
        cached = self._cache.get_json(cache_key)
        metrics.incr("cache_hit" if cached and "context" in cached else "cache_miss")
        if cached and "context" in cached:
            cached["evidence"] = [RetrievedEvidence(**e) for e in cached.get("evidence", [])]
            cached.setdefault("relaxed", False)
            cached.setdefault("retrieval_degraded", [])
            cached["cached"] = True
            return cached

        # 2. 逐份文档做混合召回
        per_doc_hits: list[list] = []
        retrieval_degraded: list[dict[str, object]] = []
        with span(
            "retrieve.recall",
            kind="RETRIEVER",
            zy={"documents": len(file_hashes or []), "k": recall_k},
        ) as sp:
            for file_hash in file_hashes or []:
                try:
                    vectorstore = self._load_vectorstore(file_hash)
                    retriever = self._get_hybrid(vectorstore, file_hash)
                    docs = retriever.retrieve(search_query, k=recall_k)
                    # 记录本次实际降级的分支；评测结果可据此判断“向量失败
                    # 后是否偷偷用了 BM25”，而不是只看最终答案。
                    branches = list(getattr(retriever, "last_degraded", []) or [])
                    if branches:
                        retrieval_degraded.append({"file_hash": file_hash, "branches": branches})
                    if docs:
                        per_doc_hits.append(docs)
                except Exception as e:
                    # 单份文档坏了（比如集合被清空、文件损坏）不该拖垮整个会话，
                    # 跳过它继续查其余文档，把问题记到日志里。
                    print(
                        f"[pipeline] 文档 {file_hash[:8]} 召回失败，已跳过：{type(e).__name__}: {e}"
                    )
            if sp is not None:
                flat = [d for hits in per_doc_hits for d in hits]
                sp.set_attribute("zy.hits", len(flat))
                # OpenInference 的 RETRIEVER 约定：召回结果放 retrieval.documents。
                # 有了它，Phoenix 才能把「召回了哪些片段、各得多少分」渲染成列表，
                # 而不是让你在一堆 attribute 里数。正文受 OTEL_RECORD_CONTENT 控制。
                for k, v in _documents_attr(self._config, "retrieval", flat).items():
                    sp.set_attribute(k, v)

        # 3. 跨文档融合：只有一份就直接用，多份按排名融合
        with span("retrieve.fuse", kind="CHAIN", **{"zy.per_doc": len(per_doc_hits)}) as sp:
            if not per_doc_hits:
                recalled_docs = []
            elif len(per_doc_hits) == 1:
                recalled_docs = per_doc_hits[0]
            else:
                recalled_docs = rrf_fuse(per_doc_hits, k=self._config.rrf_k)
            if sp is not None:
                sp.set_attribute("zy.merged", len(recalled_docs))

        # 4. 精排 + 阈值过滤（低于 QaConfig.min_score 的片段在这里被丢掉）
        # 候选池放大到 rerank_candidate_n：真正的条数交给预算决定。
        # top_k 从「目标条数」退化为「上限保护」—— 小块文档不至于塞太多，
        # 大块文档也不会因为写死 3 条而必然超预算。
        candidate_n = max(top_k, getattr(self._config, "rerank_candidate_n", 8))
        with span(
            "retrieve.rerank",
            kind="RERANKER",
            reranker={
                "model_name": getattr(self._config, "rerank_model", ""),
                "query": search_query
                if getattr(self._config, "otel_record_content", False)
                else "",
                "top_k": candidate_n,
            },
            zy={"candidates": len(recalled_docs), "candidate_n": candidate_n},
        ) as sp:
            evidence_list, _, ranked = self._rerank_pipeline.rerank(
                query=search_query,
                recalled_docs=recalled_docs,
                final_top_n=candidate_n,
                return_ranked=True,
            )
            if sp is not None:
                sp.set_attribute("zy.kept", len(evidence_list))
                # 精排的输出才是真正喂给模型的证据，按 RERANKER 约定记在
                # reranker.output_documents 上 —— 排查「为什么这条没进来」时直接看这张表。
                for k, v in _documents_attr(
                    self._config, "reranker", evidence_list, "output"
                ).items():
                    sp.set_attribute(k, v)

        # 4.1 父子分块去重：命中的是子块，喂的是父块。同一章命中三块时，
        # 三份同样的父块正文只会重复占预算 —— 留分最高的那条即可。
        evidence_list = self._dedupe_by_parent(evidence_list)

        # 4.2 阈值降级：正常阈值下一条都不剩时，看最高分够不够放宽的资格。
        # 排序候选由本次 rerank 调用直接返回，不读可能属于上一问的共享状态。
        evidence_list, relaxed = self._relax_if_empty(evidence_list, ranked)

        # 4.5 上下文预算：超出总预算的证据整条丢弃（不截断，半句话比没有更误导），
        # 编号按保留后的顺序重排 —— 否则会出现 [1][3][5]，模型引用会乱。
        with span("retrieve.budget", kind="CHAIN", **{"zy.candidates": len(evidence_list)}) as sp:
            evidence_list, context, ctx_stats = self._fit_budget(evidence_list, max_items=top_k)
            if sp is not None:
                sp.set_attribute("zy.kept", len(evidence_list))
                sp.set_attribute("zy.tokens", ctx_stats.get("used_tokens", 0))

        # 5. 只返回检索结果，生成交给调用方（普通问答 / 流式问答共用这一份）
        result = {
            "answer": "",
            "context": context,
            "evidence": evidence_list,
            "search_query": search_query,
            "rewritten": search_query != question,
            "doc_count": len(evidence_list),
            "doc_total": len(file_hashes or []),
            "context_stats": ctx_stats,
            "cached": False,
            # 走了降级：这批证据是放宽阈值后拿到的，置信度低于正常路径。
            # 上层可以在答案里提示一句，评测也靠它区分「严格命中」和「降级命中」
            "relaxed": relaxed,
            "retrieval_degraded": retrieval_degraded,
        }
        # 命中率低的场景（同一份制度被反复问）收益最大；空结果不缓存（Cache 内部已挡）
        self._cache.set_json(
            cache_key,
            {**result, "evidence": [_dump_evidence(e) for e in evidence_list]},
        )
        return result

    def debug_retrieval(self, file_hashes, question: str, top_k: int = 3) -> dict:
        """只检索、不生成，把「进了上下文的」和「被阈值挡掉的」分开返回。

        排查「答不出」时，这两种情况要区分开：
          · dropped 里根本没有正确片段 → 召回或切分有问题
          · dropped 里有、但分数不够 → 阈值定高了
        以前只能靠加日志、重启、再问一遍，这个接口把过程直接摊开。
        """
        cfg = self._config
        found = self.retrieve_multi(
            file_hashes, question, [], top_k=top_k, precomputed_query=question
        )
        ranked = getattr(self._rerank_pipeline, "last_ranked", None) or []
        kept_n = len(found["evidence"])

        def brief(doc, score):
            meta = doc.metadata or {}
            return {
                "score": round(float(score), 4) if score is not None else None,
                "page": meta.get("page"),
                "source": meta.get("source"),
                "chars": len(doc.page_content),
                "preview": doc.page_content.replace("\n", " ")[:160],
            }

        return {
            "question": question,
            "file_hashes": list(file_hashes or []),
            "min_score": cfg.min_score,
            "min_score_relaxed": getattr(cfg, "min_score_relaxed", None),
            "relaxed": bool(found.get("relaxed")),
            "context_chars": len(found.get("context") or ""),
            "total_candidates": len(ranked),
            "kept": [brief(d, s) for d, s in ranked[:kept_n]],
            "dropped": [brief(d, s) for d, s in ranked[kept_n:]],
        }

    @staticmethod
    def _dedupe_by_parent(evidence_list: list[RetrievedEvidence]) -> list[RetrievedEvidence]:
        """按 parent_id 去重，保留首次出现（精排已按分数降序）。

        没有 parent_id 的（小文档走普通切分）原样保留，行为不变。
        """
        seen: set[str] = set()
        out: list[RetrievedEvidence] = []
        for ev in evidence_list:
            pid = getattr(ev, "parent_id", None)
            if pid:
                if pid in seen:
                    continue
                seen.add(pid)
            out.append(ev)
        return out

    def _relax_if_empty(self, evidence_list: list[RetrievedEvidence], ranked: list[tuple]):
        """正常阈值下一条证据都不剩时，用降级阈值再挑一次（只挑 top-1）。

        为什么需要这一步：min_score=0.45 会砍掉一部分「措辞和原文不同、但答案确实在」
        的问题（实测 20 道题里 5 道），直接回「没找到」等于把能答的题答死。
        但也不能无差别放宽 —— 最高分低于 min_score_relaxed 就是真无关，
        放进来等于让模型拿着无关内容编，那比答不出更糟。

        三个约束：
          · 只降一次，不做循环放宽；
          · 只取 top-N（默认 1 条），不把整批放回 —— 宁可少给，不硬塞；
          · 每次都记一笔，频繁触发说明 min_score 该重测了。

        Returns:
            (证据列表, 是否走了降级)
        """
        if evidence_list:
            return evidence_list, False

        cfg = self._config
        if not getattr(cfg, "enable_relaxed", True):
            return [], False

        relaxed_line = getattr(cfg, "min_score_relaxed", 0.0)
        raw = ranked or []

        # 最高分都够不到降级线：说明这批候选和问题确实无关，保持「没找到」
        if not raw or raw[0][1] is None or raw[0][1] < relaxed_line:
            return [], False

        keep = [(d, s) for d, s in raw if s is not None and s >= relaxed_line]
        keep = keep[: getattr(cfg, "relaxed_top_n", 1)]
        evs, _ = self._rerank_pipeline.to_evidence(keep)
        if not evs:
            return [], False

        metrics.incr("relaxed")
        log.info(
            "阈值降级：正常阈值下为空，放宽到 %.2f 取 %d 条（top1=%.3f）",
            relaxed_line,
            len(evs),
            raw[0][1],
        )
        # 记降级次数（按天计）。这个数一直往上涨，说明 min_score 定高了。
        # 计数失败不影响问答，所以直接吞掉。
        with contextlib.suppress(Exception):
            self._cache.incr("relaxed", 86400)
        return evs, True

    def _fit_budget(self, evidence_list: list[RetrievedEvidence], max_items: int | None = None):
        """按总预算挑选证据，返回 (保留的证据, 上下文文本, 统计)。

        按精排分数降序（rerank 已排好），装不下就停 —— 后面的分数更低，
        硬塞进来只会稀释重点。至少保留一条：全丢等于告诉用户「没有」，
        而实际上第一条可能就是答案。
        """
        budget = getattr(self._config, "context_budget", 2600)
        limit = max_items if max_items else len(evidence_list)
        kept: list[RetrievedEvidence] = []
        used = 0
        for ev in evidence_list:
            if len(kept) >= limit:
                break  # 条数上限（保护），不是目标
            cost = estimate_tokens(_render_evidence(ev, len(kept) + 1))
            if kept and used + cost > budget:
                break  # 预算满（真正的限制）
            kept.append(ev)
            used += cost

        context = "\n\n".join(_render_evidence(ev, idx) for idx, ev in enumerate(kept, 1))
        stats = {
            "budget": budget,
            "used_tokens": used,
            "kept": len(kept),
            "dropped": max(0, len(evidence_list) - len(kept)),
        }
        return kept, context, stats

    def stream_answer(self, question: str, chat_history: list[BaseMessage], context: str):
        """
        流式生成答案（逐 token 产出），供 SSE 接口使用。

        为什么单独开一个方法而不是给 query_multi 加参数：
            检索（改写 / 召回 / 精排）必须一次性完成 —— 你得先知道证据是什么，
            才能开始生成。所以流式只在「生成」这一段有意义，
            检索部分照旧同步执行，代码路径反而更简单。
        """
        return self._answer_gen.stream(question, chat_history, context, self.skills_text(question))

    def generate_answer(self, question: str, chat_history: list[BaseMessage], context: str) -> str:
        """
        一次性生成答案（与 stream_answer 配对）。

        上下文为空时直接返回「未找到相关资料。」，不走模型 ——
        这条短路保证了「库里没有就不编」这个产品承诺是代码层面的硬约束，
        而不只是提示词里的一句请求。
        """
        if not context:
            return "未找到相关资料。"
        return self._answer_gen.generate(
            question, chat_history, context, self.skills_text(question)
        )
