"""查询改写：把「那这个呢」这类带指代的追问，还原成能独立检索的查询。

只在问题含指代词时才调用（见 Agent._need_rewrite），省一次模型调用。

多轮题一直是最弱的一类（dynamic 64%），根因不是模型不会改写，而是**模型没拿到
上一轮到底在聊哪个实体**：chat_history 里虽然有原文，但改写提示词只说"消除指代"，
模型只能靠猜。这里加了两件事：

1. `entity_hint`：把上一轮的实体（错误码 / 条款号 / 文档名 / 金额期限）显式写进提示词，
   模型不用再猜"它"是谁；
2. `preserve_entities()`：改写结果出来后做一次确定性兜底 —— 提示词给了实体、
   模型还是把它丢了，就补回去。这一步不依赖模型，可单测。
"""

import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


from langchain_core.messages import BaseMessage
from langchain_core.output_parsers import StrOutputParser
from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder

from config.prompts import REWRITE_PROMPT
from core.llm_trace import timed

# 实体识别：与 Agent._extract_entities 保持同一套口径，但这里只关心「改写必须保留」的那几类
_ENTITY_PATTERNS = (
    re.compile(r"\b[A-Z]{2,4}-\d{4}-\d{3,}\b"),  # 制度编号 HR-2026-001
    re.compile(r"\b[Ee]\d{3,5}\b"),  # 错误码 E1017
    re.compile(r"第\s*\d+(?:\.\d+)?\s*条"),  # 条款号 第3条 / 第 3.2 条
    re.compile(r"[\u4e00-\u9fffA-Za-z0-9]+\.pdf"),  # 文件名
    re.compile(r"《[^》]{2,20}》"),  # 书名号里的制度名
    re.compile(
        r"\d+(?:\.\d+)?\s*(?:个工作日|工作日|分钟|小时|天|年|个月|个月|元|万元|次|人|MB|GB)"
    ),  # 带单位数值
)

# 最多保留几个：多了会把查询变成关键词清单，反而伤召回
_MAX_ENTITIES = 5


def extract_entities(text: str) -> list[str]:
    """从一段文本里抠出「必须保留」的实体，按出现顺序去重。"""
    found: list[str] = []
    for pattern in _ENTITY_PATTERNS:
        for match in pattern.findall(text or ""):
            item = match.strip()
            if item and item not in found:
                found.append(item)
            if len(found) >= _MAX_ENTITIES:
                return found
    return found


def preserve_entities(query: str, entities: list[str]) -> str:
    """改写结果里丢了实体就补回去。

    为什么是补而不是重写：模型改写整体上是有用的（它会把"那它呢"扩展成完整句子），
    错的只是偶尔丢实体。整体不用，只补缺失项，风险最小。

    比较时忽略大小写与空格（"E1017" vs "e1017" 算同一个）。
    """
    query = (query or "").strip()
    if not query or not entities:
        return query

    haystack = re.sub(r"\s+", "", query).lower()
    missing = [e for e in entities if re.sub(r"\s+", "", e).lower() not in haystack]
    if not missing:
        return query
    return f"{query} {' '.join(missing)}"


class QueryRewriter:
    """查询改写器：消除指代，生成独立检索查询"""

    def __init__(self, llm) -> None:
        self._llm = llm
        self._prompt = ChatPromptTemplate.from_messages(
            [
                ("system", REWRITE_PROMPT),
                MessagesPlaceholder("chat_history"),
                ("human", "{hint}用户问题：{question}\n改写后的查询："),
            ]
        )
        self._chain = self._prompt | llm | StrOutputParser()

    def rewrite(
        self,
        question: str,
        chat_history: list[BaseMessage] | None = None,
        entity_hint: str = "",
        entities: list[str] | None = None,
    ) -> str:
        """返回改写后的独立查询；问题本身已清晰时模型会原样返回。

        entity_hint 是给模型看的上下文（上一轮在聊什么），entities 是给兜底用的实体清单。
        两者都可以不传，行为与之前一致。
        """
        question = (question or "").strip()
        chat_history = chat_history or []
        hint = f"上一轮上下文：{entity_hint}\n" if entity_hint else ""

        model = getattr(self._llm, "model_name", None) or getattr(self._llm, "model", "unknown")
        with timed("rewrite", model, len(question or "")) as tr:
            rewrite = self._chain.invoke(
                {"question": question, "chat_history": chat_history, "hint": hint}
            )
            tr["output_chars"] = len(rewrite or "")
        rewrite = (rewrite or "").strip()

        # 模型没改（或改丢了实体）时，用确定性规则兜一次底
        if entities:
            rewrite = preserve_entities(rewrite, entities)
        return rewrite
