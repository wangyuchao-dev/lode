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

        return self._split_documents(documents), stats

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
