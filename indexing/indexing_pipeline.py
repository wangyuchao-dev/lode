"""离线建库流水线：算指纹 → 清洗切分 → 向量化入库。

三步串起来对外只暴露 build_from_source()，接口层不用关心细节。

清洗是硬门槛，不是「尽力而为」：清洗后字数太少、或丢了 70% 以上，
说明这份 PDF 本身有问题（扫描件 / 加密 / 乱码），直接拒收。
放进去的代价比拒收大得多 —— 脏数据一旦进向量库，后面所有评测都是白跑。
"""

from langchain_community.embeddings import DashScopeEmbeddings

from config.setting import QaConfig
from core.tracing import span
from indexing.clean import quality_gate_stats
from indexing.hash_calculate import HashCalculate
from indexing.upload_split import PdfIngestor
from indexing.vector_storage import VectorStoreManager


class IngestionRejected(ValueError):
    """文档质量不达标，拒绝入库（扫描件 / 加密 / 清洗后几乎没剩下内容）。"""


class IndexingPipeline:
    """索引构建流水线：PDF → 清洗切分 → Embedding → 持久化 Chroma"""

    def __init__(self, config: QaConfig) -> None:
        self._config = config
        self._hash_calculator = HashCalculate()
        self._ingestor = PdfIngestor(self._config)
        self._vector_store = VectorStoreManager(
            self._config,
            DashScopeEmbeddings(
                model=self._config.embedding_model,
            ),
        )

    @property
    def vector_store(self) -> VectorStoreManager:
        """只读暴露，给调试接口列切分块用。"""
        return self._vector_store

    def build_from_source(self, pdf_source: str) -> str:
        """算指纹 → 清洗切分 → 入库；已入过库的会复用，返回文件指纹

        整条链路埋了 4 个 span（CHAIN/EMBEDDING 按 OpenInference 约定）。
        以前只有问答链路有 span，用户传完文件问不出东西时，只能看到「检索没命中」，
        看不到是解析失败、清洗把正文删光了、还是向量化超时 —— 那一段是黑的。
        """
        import os

        with span(
            "ingest.document",
            kind="CHAIN",
            input={"documents": [{"document": {"url": os.path.basename(pdf_source)}}]},
        ) as root:
            with span("ingest.hash", kind="CHAIN"):
                file_hash = self._hash_calculator.compute_hash_from_file(pdf_source)

            with span("ingest.parse", kind="CHAIN") as sp:
                chunks, stats = self._ingestor.ingest_with_stats(pdf_source)
                if sp is not None:
                    sp.set_attribute("zy.pages", int(stats.get("pages", 0)))
                    sp.set_attribute("zy.kept_chars", int(stats.get("kept_chars", 0)))
                    sp.set_attribute("zy.kept_ratio", float(stats.get("kept_ratio", 0)))
                    sp.set_attribute("zy.chunks", len(chunks))
                    # 走了父子分块就是 true，排查「为什么返回整章」时看这个
                    sp.set_attribute(
                        "zy.parent_child",
                        bool(getattr(self._config, "parent_child_enabled", True))
                        and int(stats.get("kept_chars", 0))
                        >= int(getattr(self._config, "parent_child_min_chars", 5000)),
                    )

            ok, reason = quality_gate_stats(stats)
            if not ok:
                if root is not None:
                    root.set_attribute("zy.rejected", reason)
                raise IngestionRejected(reason)

            with span(
                "ingest.embed",
                kind="EMBEDDING",
                embedding={"model_name": self._config.embedding_model},
            ) as sp:
                self._vector_store.load_or_build(file_hash, chunks)
                if sp is not None:
                    sp.set_attribute("zy.chunks", len(chunks))

            if root is not None:
                # 这个指纹是上传与问答之间的唯一纽带：问答的 trace 里也能按它筛
                root.set_attribute("zy.file_hash", file_hash)
        return file_hash
