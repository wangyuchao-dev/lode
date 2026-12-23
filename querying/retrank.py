"""精排 + 阈值过滤：用专用 rerank 模型对融合结果逐条重打分。

QaConfig.min_score 在这里生效：低于阈值的片段直接丢弃 ——
宁可变空让模型说「未找到」，也不把无关内容硬塞进上下文。
精排接口异常时降级为按召回顺序返回，不让整个问答失败。"""

import os
import sys

# 必须放在所有项目内 import 之前：
# 顶层 import 在模块加载时就执行，放到 __main__ 里再改 sys.path 已经晚了
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dataclasses import dataclass

import dashscope
from langchain_core.documents import Document

from config.setting import QaConfig


@dataclass
class RetrievedEvidence:
    """检索到的证据片段（经过重排序后输出的结构化信息）"""

    content: str  # 证据内容
    source: str  # 证据来源
    page: int | None  # 证据所在页码（0-based）
    score: float  # 证据相关性分数
    # 父子分块：命中的是子块，喂给模型的是它所属的父块。
    # 带上 id 是为了去重 —— 同一章命中三块时只留一份上下文。
    parent_id: str | None = None
    parent_title: str | None = None


class RerankPipeline:
    """
    重排序 Pipeline：召回 → 专用 Rerank 模型精排
    """

    def __init__(self, config: QaConfig, model: str = None) -> None:
        self.__config = config
        self.__model = model or config.rerank_model
        # 最近一次精排的完整排序（过滤前），供上层的「阈值放宽」复用
        self.last_ranked: list[tuple] = []

    def rerank(
        self,
        query: str,
        recalled_docs: list[Document],
        final_top_n: int = 4,
        *,
        return_ranked: bool = False,
    ) -> tuple[list[RetrievedEvidence], str] | tuple[list[RetrievedEvidence], str, list[tuple]]:
        """
        重排序流程入口

        :param query: 检索查询
        :param recalled_docs: 已召回的文档列表
        :param final_top_n: 最终输出的证据数量
        :param return_ranked: 同时返回过滤前的完整排序，供同一次调用的阈值放宽使用；
                              不依赖实例共享状态，避免连续/并发调用串候选。
        :return: (evidence_list, formatted_context)，或额外带 ranked

        相关性下限（QaConfig.min_score）就是在这一步生效的：
        精排模型给出的 relevance_score 是 0~1，低于阈值的片段直接丢弃 ——
        宁可返回空、让模型说「未找到相关资料」，也不要把无关内容硬塞进去。
        """

        # 每次调用先清掉上一次的排序：旧实现在空召回时提前 return，留下
        # 上一问的 last_ranked，下一问会被“阈值放宽”错误复用。
        self.last_ranked = []

        # 1. 预过滤（长度 + 内容去重）
        pre_docs = self.__filter(recalled_docs)

        # 召回为空时直接返回：不去调精排接口（传空 documents 会报错）
        if not pre_docs:
            if return_ranked:
                return [], "", []
            return [], ""

        # 2. 专用 Rerank 模型精排（返回 [{index, relevance_score}]，按相关性降序）
        docs = [doc.page_content for doc in pre_docs]
        try:
            resp = dashscope.TextReRank.call(
                model=self.__model,
                query=query,
                documents=docs,
                top_n=min(final_top_n, len(docs)),
                return_documents=False,
            )
            results = resp.output["results"] if getattr(resp, "output", None) else []
        except Exception as e:
            # 精排是「锦上添花」不是「必经之路」：
            # 接口抖动时退化成按召回顺序取前 N 条，别让整个问答 500。
            print(f"[rerank] 精排调用失败，退化为召回顺序：{type(e).__name__}: {e}")
            results = [{"index": i, "relevance_score": None} for i in range(len(pre_docs))]

        # 注意：res["index"] 是相对 documents（也就是 pre_docs）的下标，
        # 不能用 recalled_docs 取 —— 一旦预过滤剔掉了文档，下标就全错位了
        ranked = [
            (pre_docs[res["index"]], res.get("relevance_score"))
            for res in results
            if res.get("index") is not None and res["index"] < len(pre_docs)
        ]

        # 3. 阈值过滤 + 截断
        # 保留过滤前的完整排序：上层做「阈值放宽」时直接用这份，
        # 不必为了看一眼低分候选再调一次精排（那是白花一次钱和 1 秒钟）。
        self.last_ranked = ranked

        min_score = getattr(self.__config, "min_score", 0.0)
        kept = []
        for doc, score in ranked:
            # score 为 None 表示精排降级了，此时不过滤（否则会把结果全丢光）
            if score is not None and score < min_score:
                continue
            kept.append((doc, score))

        evidence, context = self.to_evidence(kept[:final_top_n])
        if return_ranked:
            return evidence, context, ranked
        return evidence, context

    def to_evidence(self, items) -> tuple[list[RetrievedEvidence], str]:
        """把 [(doc, score)] 转成 (证据列表, 上下文文本)。

        抽成公开方法，是因为「阈值放宽」时需要从 last_ranked 里重新挑一批，
        但转换格式必须和正常路径完全一致 —— 否则引用编号会和上下文对不上。
        """
        evidence_list, context_lines = [], []
        for idx, (doc, score) in enumerate(items, 1):
            meta = doc.metadata or {}
            # 父子分块：用父块正文替换子块。检索靠子块（精准），喂模型靠父块（完整）——
            # 这是父子分块的全部意义，替换必须发生在打分之后，否则精排会对着长文打分。
            ev = RetrievedEvidence(
                content=meta.get("parent_text") or doc.page_content,
                source=meta.get("source", "Unknown"),
                page=meta.get("page"),
                score=float(score) if score is not None else 0.0,
                parent_id=meta.get("parent_id"),
                parent_title=meta.get("parent_title"),
            )
            evidence_list.append(ev)
            if ev.content:
                page_str = f"第{ev.page + 1}页" if ev.page is not None else "未知页"
                context_lines.append(f"[证据{idx} | 来源：{ev.source} | {page_str}]\n{ev.content}")
        return evidence_list, "\n\n".join(context_lines)

    def __filter(
        self, docs: list[Document], min_len: int = 40, max_len: int = 2000
    ) -> list[Document]:
        """过滤掉太短/太长的片段，再按内容去重"""
        filtered = []
        for doc in docs:
            text = doc.page_content
            if min_len <= len(text) <= max_len:
                filtered.append(doc)

        # 去重：内容完全一样的只留一条
        seen = set()
        kept = []
        for doc in filtered:
            key = doc.page_content
            if key not in seen:
                seen.add(key)
                kept.append(doc)
        return kept
