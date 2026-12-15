# 可观测性：三种手段，各回答一个问题

> 这份文档回答：**线上说不清哪里慢、哪里断的时候，先看什么、在哪看。**

代码在 `core/tracing.py`（埋点）、`api/routes/debug.py`（读接口）、`web/trace.html`（页面）。
跑法与开关见 [docs/deployment.md](deployment.md#11-链路追踪一次上传一次问答都能拆到每一段)。

## 一、先分清三种手段

| 手段 | 回答的问题 | 粒度 | 存储 | 看的地方 |
|---|---|---|---|---|
| `/metrics` | 这一段时间**整体**怎么样 | 聚合计数 | Prometheus | Grafana / `curl` |
| `llm_trace` 表 | 模型调用**花了多少** | 每次调用一行 | SQLite | `/api/stats/llm` |
| trace | **这一次**慢在哪、断在哪 | 每个环节一个 span | JSONL / OTLP | `/trace.html` |

三者不能互相替代，原因很具体：

- `/metrics` 只有计数器，看到「P95 涨了」也不知道是哪一段涨的；
- `llm_trace` 能看单步耗时，但**没有 trace_id**，多轮之间串不起来，也看不到检索内部
  （召回、融合、精排、装配）的分段；
- trace 有完整调用树，但它是逐次的，不适合算 QPS 和错误率。

一句话：**metrics 看趋势，llm_trace 看钱，trace 看路径。**

## 二、trace 的骨架

### 问答链路

```
chat                3157.5ms  ← 根
├─ retrieve.recall    517.9ms  documents=1 k=8 hits=9
├─ retrieve.fuse        0.0ms  per_doc=1 merged=9      （单文档不融合，所以是 0）
├─ retrieve.rerank    160.8ms  candidates=9 → kept=4
└─ retrieve.budget      0.0ms  2 条 / 1521 tokens
（意图、改写、生成在 chat 内部，模型调用明细走 llm_trace）
```

### 建库链路

```
ingest.document      2873.4ms  ← 根，zy.file_hash 是它与问答之间的唯一纽带
├─ ingest.hash          1.2ms
├─ ingest.parse      2410.7ms  pages=12 kept_ratio=0.93 chunks=38
└─ ingest.embed       461.5ms  chunks=38
```

建库这条链是补出来的。以前只有问答有 span，用户传完文件问不出东西时，只能看到「检索没命中」，
看不到是解析失败、清洗删光了正文、还是向量化超时 —— 那一段完全是黑的。
现在 `ingest.parse` 会把 `kept_ratio` 打在 span 上，一眼能判断清洗是不是删多了。

### 根 span 为什么放在 `Agent.chat()`，不放路由

HTTP 普通问答、流式问答、脚本调用、评测跑批，**都从 `Agent.chat()` 这一层进**。
埋在路由里，脚本和评测就没有 trace，或者每个入口一棵碎树。放在业务入口，才能保证
「任何调用方式的 trace 都是一棵完整的树」。

## 三、按 OpenInference 语义约定命名

span 名是业务语义（`retrieve.rerank`），但 `openinference.span.kind` 用的是社区规范：

| span | kind | 关键属性 |
|---|---|---|
| `chat` | `CHAIN` | `session.id`、`zy.question_chars`、`zy.intent` |
| `retrieve.recall` | `RETRIEVER` | `zy.documents`、`zy.k`、`zy.hits`、`retrieval.documents.N.document.*` |
| `retrieve.fuse` | `CHAIN` | `zy.per_doc`、`zy.merged` |
| `retrieve.rerank` | `RERANKER` | `zy.candidates`、`zy.candidate_n`、`zy.kept`、`reranker.output_documents.N.document.*` |
| `retrieve.budget` | `CHAIN` | `zy.candidates`、`zy.kept`、`zy.tokens` |
| `ingest.document` | `CHAIN` | `zy.file_hash`、`input.documents.0.document.url` |
| `ingest.hash` | `CHAIN` | 无额外属性 —— 只用来把「哈希计算」这段耗时从总时长里分出来 |
| `ingest.parse` | `CHAIN` | `zy.pages`、`zy.kept_ratio`、`zy.chunks`、`zy.parent_child` |
| `ingest.embed` | `EMBEDDING` | `embedding.model_name`、`zy.chunks` |

为什么要对齐：**Phoenix / Langfuse 按 `span.kind` 决定怎么渲染**。给了 `RETRIEVER`，
它会把检索结果渲染成文档列表（能看到召回了哪几段、分值多少）；不给，就只是一坨 attribute。
自己写页面时也一样 —— 语义约定让「换工具不换埋点」成为可能。

嵌套结构（证据列表）必须压成扁平属性：`retrieval.documents.0.document.id`。
OTel 的属性值只接受标量与标量数组，直接塞 `list[dict]` 会在导出时被丢掉，
而且**不会报错** —— 这是埋点最常见的静默失败。`core/tracing.py` 的 `_flatten()` 负责这件事。

## 四、数据怎么落地

`OTEL_EXPORTER` 三选一（加 `ENABLE_TRACING=0` 全关）：

| 取值 | 行为 | 适用 |
|---|---|---|
| `file`（默认） | 一行一个 span 写 `runtime/traces.jsonl` | 本地 / 演示 / 单机排障 |
| `console` | 打到 stderr | 临时看一条链路 |
| `otlp` | 发到 `OTEL_ENDPOINT`（默认 `:4318/v1/traces`） | 接 Jaeger / Tempo / Phoenix |
| `none` | 只建 provider 不导出 | 测试里挂内存 exporter |

**为什么默认是 file 而不是 Jaeger**：Jaeger / Phoenix 要起容器，排障时「先起个后端」这一步
足够劝退所有人；落一行 JSON 的成本几乎为零，`/api/traces` 读尾部 512 KB 直接返回，
页面轮询一下就是实时视图。真要接 Phoenix，把 exporter 换成 `otlp` 即可，埋点代码一个字不动。

JSONL 每行一条 span，字段：

```json
{
  "name": "retrieve.rerank",
  "context": {"trace_id": "0x…", "span_id": "0x…"},
  "parent_id": "0x…",
  "start_time": "2026-12-01T07:41:02.531Z",
  "end_time": "2026-12-01T07:41:02.692Z",
  "attributes": {"openinference.span.kind": "RERANKER", "zy.candidates": 9, "zy.kept": 4},
  "status": {"status_code": "UNSET"}
}
```

文件超过 8 MB 整体轮转（旧的留一份 `.1`），避免长期运行把磁盘写满。
`SimpleSpanProcessor` 而不是 `BatchSpanProcessor`：一次问答 5 个 span、每条 <1 ms，
用同步写换「打开页面就有」，这个交换是划算的。

## 五、一次真实排查怎么走

**现象：用户传了 PDF，问相关问题，答「未找到」。**

1. 打开 `/trace.html`，找这次 `chat`，看 `retrieve.recall` 的 `hits`：
   - `hits=0` → 问题不在生成，往上找建库那条 trace；
   - `hits>0` → 看 `retrieve.rerank` 的 `kept`：`kept=0` 说明全被阈值挡了。
2. 切到 `ingest.document`（同一个页面，按 `zy.file_hash` 对上）：
   - `ingest.parse` 失败 → 解析器不支持，或文件损坏；
   - `kept_ratio` 很低 → 清洗规则把正文删了（页眉页脚规则误伤）；
   - `chunks=0` → 质量门槛拒收，`zy.rejected` 上有原因。
3. 需要看具体片段时再走 `/api/documents/<hash>/chunks` 与 `/api/search`（都不调模型、不花钱）。

**现象：答案通顺，但答的不是文档里的内容。**

看 `chat` 的 `zy.intent` 和 `retrieve.*` 是否存在：
- 没有 `retrieve.*` → 意图被判成闲聊，根本没检索；
- 有检索但 `kept=0` 且伴随 `relaxed` → 阈值放过了不相关片段，属于「降级救场过度」，
  应该看 `zy_events_total{kind="relaxed"}` 是不是在持续增长。

## 六、噪音治理：压掉框架自带的细粒度 span

FastAPI 从 0.165 起会为一次请求自动建一层遥测：请求本身、依赖解析、endpoint 处理、响应序列化，
各建一个 span。开着自研埋点时，后三个是纯噪音 —— 它们和 `chat` 这棵树重复，只会把瀑布图撑长。

处理方式分两步（`api/main.py`）：

```python
app = FastAPI(
    ...,
    telemetry={
        "operation_spans": False,  # 关掉 dependencies / endpoint / serialization 三个细粒度 span
        "exclude": _skip_telemetry,  # 健康检查 / 指标这类探测请求连请求级 span 也不建
    },
)
```

保留请求级 span，是因为它能答一个业务埋点答不了的问题：**一次 `/api/chat` 从进来到返回总共多久**
（包含鉴权、限流、序列化），而 `chat` 只覆盖业务逻辑。

定位过程本身值得记一笔：一开始怀疑是插桩包、`.pth` 文件、pip 依赖，绕了几圈没结果；
最后用 `TracerProvider.get_tracer` 打调用栈，栈顶直接指向 `fastapi/telemetry/_asgi.py` —— **框架自己在建 span**。
结论：怀疑「谁在偷偷埋点」时，打调用栈比自己猜快得多。

关掉之后：三次健康检查产生 0 条业务外的 span，一次问答的树从 22 行降到 11 行。

## 七、隐私与开销

- **默认不记问题原文**：只记 `session.id`、`zy.question_chars`、`zy.intent`。
  企业知识库的提问本身就是敏感信息，而追踪面板的访问控制通常比业务库松。
  要看内容时显式设 `OTEL_RECORD_CONTENT=1`，并且把 `traces.jsonl` 当敏感数据管理（进 .gitignore、不共享）。
- **文件名会记**（`input.documents.0.document.url`），因为排查「哪份文件建的库坏了」必须有它；
  如果文件名本身敏感，这条也应该在导出前脱敏。
- **关闭时是真零开销**：`ENABLE_TRACING=0` 时 `span()` 直接走 no-op 分支，不构造任何 OTel 对象；
  OTel 自带的 no-op tracer 仍会建对象，这也是为什么外面要自己包一层。
- **失败不影响主流程**：追踪初始化异常只告警并降级为关闭；单个 span 序列化失败只跳过那一条。

## 八、已知限制

- **单进程假设**：`file` exporter 与 `/api/traces` 都读本机同一个文件，多 worker 下每个进程写同一个
  JSONL（追加写有锁，不会写坏，但顺序会交错）；要严谨得多副本，应该上 OTLP + Collector；
- **没有采样**：全量记录。本地够用，高流量场景需要 `TraceIdRatioBased` 或尾部采样；
- **日志还没串 trace_id**：`current_trace_id()` 已实现，但日志格式化器还没接；
  接上之后「日志里看到一行错误」能直接跳到对应 trace；
- **trace 与 llm_trace 未打通**：模型调用明细在 SQLite，靠时间对齐，没有共享 id；
- **JSONL 是追加日志，不是数据库**：只能看最近 512 KB（`/api/traces` 的读取上限），
  早期数据要归档得自己搬。
