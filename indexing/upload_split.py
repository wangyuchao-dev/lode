"""PDF 加载与切分：清洗 → 按句号/问号/分号后切，保证不腰斩句子。

按换行硬切会把「年假须提前三个工作日提交」切成两半，两半都检索不到完整语义。

清洗放在切分之前（这里就是唯一正确的位置）：
页眉页脚是「跨页重复」的，切完就只剩碎片，再也认不出来。
"""

from pathlib import Path

from langchain_community.document_loaders import PyMuPDFLoader
from langchain_core.documents import Document
from langchain_text_splitters import RecursiveCharacterTextSplitter

from config.setting import QaConfig
from indexing.clean import clean_pages


class PdfIngestor:
    """PDF文档加载与切分"""

    def __init__(self, config: QaConfig) -> None:
        """初始化PDF加载器"""
        self._config = config
        self._splitter = RecursiveCharacterTextSplitter(
            chunk_size=self._config.chunk_size,
            chunk_overlap=self._config.chunk_overlap,
            is_separator_regex=True,
            separators=["(?<=。)", "(?<=！)", "(?<=？)", "(?<=；)", "(?<=，)", " ", ""],
        )
        # 最近一次清洗的统计，供建库流水线做质量门槛与日志
        self.last_clean_stats: dict = {}

    def ingest(self, pdf_source: str) -> list[Document]:
        """从 PDF 文件路径加载、清洗并切分（只要结果，不要统计）"""
        chunks, _ = self.ingest_with_stats(pdf_source)
        return chunks

    def ingest_with_stats(self, pdf_source: str) -> tuple[list[Document], dict]:
        """加载 → 清洗 → 切分，同时返回清洗统计。

        统计必须能带出去：入库了多少字、去掉多少页眉，是判断「这份 PDF 值不值得入库」
        的唯一依据，只留在日志里等于没有。
        """
        return self._ingest_from_file(pdf_source)

    # PDF 加载器
    def _ingest_from_file(self, file_path: str) -> tuple[list[Document], dict]:
        """从本地文件加载 PDF 并清洗"""
        path = Path(file_path)
        documents = PyMuPDFLoader(str(path)).load()

        # 逐页清洗（页眉按整篇识别，页码 metadata 保留）
        documents, stats = clean_pages(documents)
        self.last_clean_stats = stats

        # 大文档走父子分块：子块用于检索，父块用于喂模型。
        # 小文档不走 —— 父块和 top-k 拼起来体量相近，多一层只会增加复杂度。
        cfg = self._config
        if getattr(cfg, "parent_child_enabled", True) and stats.get("kept_chars", 0) >= getattr(
            cfg, "parent_child_min_chars", 5000
        ):
            return self._split_parent_child(documents), stats

        return self._split_documents(documents), stats

    def _split_parent_child(self, documents: list[Document]) -> list[Document]:
        """切父子块：子块入向量库，父块正文塞进子块 metadata。

        为什么把父块正文冗余存进每条子块：检索时只需要一次 get 就拿到完整上下文，
        不用再回查原文或维护第二张表。代价是每块多存 900 字 —— 相对向量本身的
        6KB 不是瓶颈。

        为什么保留页码：出处是这个系统的核心卖点。父子切分基于全文，
        子块不带页码，用「子块开头在原文中的位置」反查一次即可。
        """
        from indexing.parent_child import ParentChildIndex

        text_parts, offsets, pos = [], [], 0
        for d in documents:
            t = (d.page_content or "") + "\n"
            offsets.append((pos, pos + len(t), (d.metadata or {}).get("page")))
            text_parts.append(t)
            pos += len(t)
        full = "".join(text_parts)
        source = (documents[0].metadata or {}).get("source", "Unknown") if documents else "Unknown"

        def page_at(index: int):
            if index is None or index < 0:
                return None
            for start, end, page in offsets:
                if start <= index < end:
                    return page
            return None

        def locate(needle: str) -> int:
            """在全文里定位子块，返回原文下标。

            为什么不直接 full.find：父子切分会重排空白（段落之间补换行、
            行内换行去掉），子块里的字符串未必是全文的**精确子串**。
            实测 39 个块里有 30 个 find 失败 → 页码全变成 None，
            后果是引用没有页号、评测的 recall 也永远匹配不上「文档名#页码」。
            所以先精确找，找不到再把两边空白去掉找，并把结果映射回原文下标。
            """
            if not needle:
                return -1
            i = full.find(needle)
            if i >= 0:
                return i
            norm_chars, idx_map = [], []
            for j, ch in enumerate(full):
                if not ch.isspace():
                    norm_chars.append(ch)
                    idx_map.append(j)
            norm_full = "".join(norm_chars)
            norm_needle = "".join(c for c in needle if not c.isspace())
            if not norm_needle:
                return -1
            k = norm_full.find(norm_needle[:40])
            return idx_map[k] if k >= 0 else -1

        idx = ParentChildIndex()
        doc = idx.add("doc", full)
        parents = {p.id: p for p in doc.parents}

        out: list[Document] = []
        for child in doc.children:
            parent = parents.get(child.parent_id)
            if not parent:
                continue
            hit = locate(child.text[:40])
            out.append(
                Document(
                    page_content=child.text,
                    metadata={
                        "source": source,
                        "page": page_at(hit) if hit >= 0 else None,
                        "parent_id": child.parent_id,
                        "parent_text": parent.text,
                        "parent_title": parent.title,
                    },
                )
            )
        return out

    # 递归分割器
    def _split_documents(self, documents: list[Document]) -> list[Document]:
        """切分文档为文本块，并把过短的碎片处理掉。

        为什么要单独处理短块：
            按标点切分时，封面、页标题、章节标题会各自变成独立的块。
            实测一份 3 页的制度文档，切出 8 块里有 1 块是 64 字的封面
            （「企业知识库文档管理规范 / 内部规范 · 信息技术部归口管理 / 文件编号…」）。
            这种块在向量空间里没有任何语义，却因为「字面上和标题相近」拿到
            0.45 分，挤进上下文占位置 —— 它不可能回答问题，只会稀释注意力。

        规则两条：
            · 不足 30 字且不含数字 → 判定为纯标题，直接丢弃；
            · 不足 80 字 → 与**同一页**的下一块合并（跨页合并会让出处页码指错）。
        """
        chunks = self._splitter.split_documents(documents)
        chunks = [c for c in chunks if (c.page_content or "").strip()]
        return self._merge_short_chunks(chunks)

    @staticmethod
    def _merge_short_chunks(chunks: list[Document]) -> list[Document]:
        MIN_CHUNK = 80  # 低于这个长度视为碎片
        DROP_BELOW = 30  # 低于这个长度且没有数字，视为纯标题

        merged: list[Document] = []
        for chunk in chunks:
            text = chunk.page_content.strip()
            page = (chunk.metadata or {}).get("page")

            if len(text) < DROP_BELOW and not any(ch.isdigit() for ch in text):
                continue  # 纯标题碎片，丢了不影响信息

            # 封面特例：第一页的短块往往只写标题、编号、版本，没有完整句子。
            # 它跨不到下一页（页码会错），留着又只会以低分挤进上下文，所以直接丢。
            # 判据「不含句号」是为了不误伤真的从第一页开始的正文。
            if page == 0 and len(text) < MIN_CHUNK and not any(p in text for p in "。！？"):
                continue

            # 上一块太短且同页 → 并进来，而不是各占一条
            if (
                merged
                and len(merged[-1].page_content.strip()) < MIN_CHUNK
                and (merged[-1].metadata or {}).get("page") == page
            ):
                merged[-1].page_content = merged[-1].page_content.rstrip() + "\n" + text
                continue

            merged.append(chunk)

        # 末尾遗留的短块并入前一块，否则它自己会成为一个孤块
        if len(merged) >= 2 and len(merged[-1].page_content.strip()) < MIN_CHUNK:
            tail = merged.pop()
            if (merged[-1].metadata or {}).get("page") == (tail.metadata or {}).get("page"):
                merged[-1].page_content = (
                    merged[-1].page_content.rstrip() + "\n" + tail.page_content.strip()
                )
            else:
                merged.append(tail)  # 跨页就别合了，页码会错

        return merged
