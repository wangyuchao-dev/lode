# 部署与运维

默认配置只适合本机调试。这份文档讲三件事：**对外提供服务前必须改什么**、**怎么判断它在正常运转**、**出问题时从哪查起**。

README 里只放了一张速查表，细节都在这里。

## 目录

1. [四个必改的开关](#1-四个必改的开关)
2. [调接口要带凭证](#2-调接口要带凭证)
3. [限流按客户端分桶](#3-限流按客户端分桶)
4. [指标在 metrics](#4-指标在-metrics)
5. [压测结果](#5-压测结果单实例本机)
6. [扩容路径](#6-扩容路径)
7. [优雅停机](#7-优雅停机)
8. [建库走异步](#8-建库走异步大文档必开)
9. [模型调用花在哪](#9-模型调用能看到花在哪)
10. [答不出时看哪两个接口](#10-答不出的时候先看这两个接口)
11. [链路追踪](#11-链路追踪一次上传一次问答都能拆到每一段)
12. [评测进 CI](#12-评测进-ci不只看跑通还看有效)



## 1. 四个必改的开关

| 环境变量 | 作用 | 不配的后果 |
|---|---|---|
| `API_KEY` | 接口鉴权（Bearer 或 X-API-Key） | 生产环境**直接拒绝启动** |
| `CORS_ORIGINS` | 允许的跨源，逗号分隔 | 生产环境填 `*` 会**拒绝启动** |
| `RATE_LIMIT_PER_MINUTE` | 每客户端每分钟上限，0 关闭 | 一个 for 循环能刷完当天模型额度 |
| `MAX_UPLOAD_MB` | 单文件上限 | 一个 2G 文件能打满磁盘与内存 |

生成密钥：

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

启动时会自检（`core/config_check.py`）：生产环境缺 Key、Key 短于 16 位、CORS 为 `*`，都**拒绝启动**并打印原因。
开发环境缺 Key 只告警 —— 留一个能起来的空壳，便于先确认端口和健康检查，再去配 Key。

## 2. 调接口要带凭证

```bash
curl -H "Authorization: Bearer $API_KEY" http://127.0.0.1:8000/api/chat \
  -H "Content-Type: application/json" \
  -d '{"session_id":"s1","question":"审计日志要保留多久"}'
```

不需要凭证的只有 `/api/health`、`/api/ready`、`/api/version`、`/metrics` 和前端静态页。
这几个必须公开：编排要靠健康检查判活，Prometheus 要从内网直接抓。

## 3. 限流按客户端分桶

令牌桶，不是固定窗口 —— 固定窗口在边界会放过两倍流量。
`/api/chat` 一次算 3 个令牌（它触发检索 + 生成），其余接口算 1 个。
超限返回 `429` 并带 `Retry-After`，日志里记 `rate_limited` 指标。

单进程内存计数：多副本时每个副本各限各的，总速率约等于副本数 × 限值。
要全局精确限流得上 Redis（`INCR` + `EXPIRE`），这一版留了扩展点没做。

## 4. 指标在 `/metrics`

Prometheus 文本格式，无需额外依赖：

```
zy_http_requests_total{method,path,status}      请求数
zy_http_request_duration_seconds{path}          耗时直方图
zy_events_total{kind}                           cache_hit / cache_miss / relaxed / rate_limited / ingest_rejected
zy_uptime_seconds                               进程运行时长
```

`path` 会做归一化（长 id 抹成 `{id}`），否则每来一个文档就多一条时间序列，Prometheus 会被打挂。

抓取配置：

```yaml
scrape_configs:
  - job_name: lode
    metrics_path: /metrics
    static_configs:
      - targets: ["10.0.0.12:8000"]
```

建议的三条告警：5xx 比例 > 1%、P95 超基线（230 条版离线评测里 p95 是 7.8 s，多轮改写是长尾主因，
所以阈值要按自己的语料定，拿 5 s 去卡会一直报）、`zy_events_total{kind="relaxed"}` 持续增长
（后者说明相关性阈值定高了，降级在频繁救场）。

## 5. 压测结果（单实例，本机）

| 接口 | 并发 | 总请求 | QPS | P95 | 备注 |
|---|---|---|---|---|---|
| `GET /api/health` | 20 | 300 | 833 | 60 ms | 纯框架路径 |
| `GET /api/health` | 50 | 500 | 1038 | 59 ms | 并发翻倍，QPS 仍在线性区 |
| `GET /api/documents` | 20 | 200 | 616 | 102 ms | 含鉴权 + 查会话绑定 |
| `POST /api/chat` | 5 | 10 | — | ≈ 1.8 s | 受模型生成限制，见下 |

复现：`python scripts/loadtest.py --path /api/health --concurrency 50 --requests 500`

**结论：框架不是瓶颈，模型调用才是。** 轻接口单实例能到 1000 QPS，
而问答一次要 1.7 s —— 单实例的问答容量 ≈ 线程池 40 / 1.7 s ≈ **23 QPS**。

> 1.7 s 是压测口径：短问句、单轮、不触发改写。230 条版评测报告里的 p50 是 4.1 s，
> 因为里面有多轮追问和长文档，会多一次改写调用。两个数都对，
> 但**做容量规划要用前者、谈用户体验要用后者**，别混着引用。

## 6. 扩容路径

问答接口是同步函数，FastAPI 会放到线程池执行（不阻塞事件循环），所以单实例并发上限取决于线程池大小。
往上走的顺序：

1. **先加副本**（`--workers 2` 或多容器），配合 Redis 共享检索缓存；
2. **把文档绑定从进程内存挪到库里** —— 现在 `_session_docs` 在进程内，多 worker 下同一会话的两次请求可能落到不同进程，第二次就找不到文档了。这是当前版本上多副本的**硬前提**；
3. 读多写少的场景可以把 `/api/documents` 的结果缓存一层；
4. 真到模型侧成瓶颈，再考虑请求队列 + 异步任务（上传建库本来就适合异步化）。

## 7. 优雅停机

收到 `SIGTERM` 后：停止接新连接 → 等进行中的请求结束（默认 20 s）→ 退出。
SSE 长连接会被这个时间兜住，不会在部署时被硬切断。
容器里要给足时间：K8s 的 `terminationGracePeriodSeconds` 必须大于这个值，否则会被 SIGKILL。

## 8. 建库走异步（大文档必开）

同步上传的问题是反直觉的：一份 50 页 PDF 要建库 20–60 秒，网关 60 秒超时先返回 504，
而**后台其实已经把库建好了**。用户看到失败、重新上传，你告诉他其实成功了 ——
这是最难解释的一种故障。

加 `?async=true` 走异步：

```bash
# 1) 上传，立刻返回 202 + task_id（实测 35 ms，同步要 2.7 s）
curl -X POST "http://127.0.0.1:8000/api/documents?async=true&session_id=s1" \
  -H "Authorization: Bearer $API_KEY" \
  -F "file=@samples/04-带页眉页脚的采购报销办法.pdf"
# → {"task_id":"374e8576...","status":"pending","poll":"/api/tasks/374e8576..."}

# 2) 轮询
curl -H "Authorization: Bearer $API_KEY" http://127.0.0.1:8000/api/tasks/374e8576...
# → {"status":"succeeded","result":{"file_hash":"...","bound_to":"s1"}}
```

状态流转：`pending → running → succeeded / failed / interrupted`。
`interrupted` 是进程重启留下的任务 —— 明确告诉客户端「这个任务没了，请重传」，
而不是让它永远等一个不会再完成的任务。

建库并发度默认 2。开到 8 不会更快：embedding 接口会限流，问答线程也会被饿死。

## 9. 模型调用能看到花在哪

```bash
curl -H "Authorization: Bearer $API_KEY" "http://127.0.0.1:8000/api/stats/llm?days=7"
```

按步骤（`intent` / `rewrite` / `answer` / `answer_stream`）给出调用次数、失败数、
平均与 P95 延迟、输入输出字符数。三个信号各有含义：

- **失败率在涨** → 模型侧出问题，不是你的代码
- **prompt 字符数在涨** → 上下文预算失效，答案会越来越贵
- **P95 远高于平均** → 有慢请求在拖尾，通常是长文档检索

记字符不记 token：token 依赖具体分词器，本地估的和账单上的数对不上，
写出来会让人误以为是成本数据。

## 10. 答不出的时候，先看这两个接口

```bash
# 它到底被切成了什么
curl -H "Authorization: Bearer $API_KEY" \
  "http://127.0.0.1:8000/api/documents/<file_hash>/chunks?limit=20"

# 检索的每个候选：进上下文的 vs 被阈值挡掉的
curl -X POST -H "Authorization: Bearer $API_KEY" -H "Content-Type: application/json" \
  -d '{"question":"审计日志保留多久","file_hashes":["<file_hash>"],"top_k":3}' \
  http://127.0.0.1:8000/api/search
```

`/api/search` 把 `kept` 和 `dropped` 分开返回，这个区分决定了排查方向：

| 现象 | 结论 |
|---|---|
| `dropped` 里根本没有正确片段 | 召回或切分有问题 —— 去看 chunks |
| `dropped` 里有、只是分数不够 | 阈值定高了 —— 调 `MIN_SCORE` |
| 一条都没有 | 文档里确实没写，系统答「未找到」是对的 |

这两个接口不调生成模型，调试不花钱。

**它们上线第一天就抓到一个真问题**：3 页的制度文档切出 8 块，其中 1 块是 64 字的封面
（标题 + 文档编号 + 版本），以 0.451 分混进上下文 —— 它不可能回答问题，只会稀释注意力。
修完 01 文档变成 7 块、最短块 152 字，top1 从 0.851 升到 0.872。

## 11. 链路追踪：一次上传、一次问答都能拆到每一段

前两节给的是「整体」和「模型调用」，中间那段一直是黑的：一次问答 3 秒，
到底花在召回、融合、精排还是装配上？用户传了文件却问不出东西，是解析失败、
清洗把正文删光了，还是向量化超时？以前只能翻日志按时间戳手工拼。

现在**一次操作一个 trace**，每个环节一个 span，问答和建库都覆盖：

```
chat                3157.5ms  ← 根（Agent.chat，任何入口都从这棵树下长出来）
├─ retrieve.recall    517.9ms  documents=1 k=8 hits=9
├─ retrieve.fuse        0.0ms  per_doc=1 merged=9        （单文档不融合，所以是 0）
├─ retrieve.rerank    160.8ms  candidates=9 → kept=4
└─ retrieve.budget      0.0ms  2 条 / 1521 tokens

ingest.document      2873.4ms  ← 一条独立的 trace，zy.file_hash 是它与问答之间的纽带
├─ ingest.hash          1.2ms
├─ ingest.parse      2410.7ms  pages=12 kept_ratio=0.93 chunks=38
└─ ingest.embed       461.5ms  chunks=38
```

第一棵树直接说明：**生成占了 2.4 秒，检索只占 0.68 秒**。所以优化顺序是先减少模型调用
（规则快判意图、按需改写），而不是先优化检索 —— 检索侧再怎么优化，上限也就几百毫秒。
第二棵树是「传了文件却问不出」时的第一现场：`ingest.parse` 的 `kept_ratio` 掉下去，
就说明清洗把正文删了，不用再去看检索。

三处设计：

- **根 span 放在 `Agent.chat()`，不在路由层** —— HTTP 普通问答、流式问答、脚本调用、评测跑批
  都从这一层进，埋在这里才能保证「任何入口的 trace 都是一棵完整的树」；
- **按 OpenInference 语义约定命名**：`CHAIN` / `RETRIEVER` / `RERANKER` / `EMBEDDING`，
  证据列表按 `retrieval.documents.N.document.id` 展开。给了 kind，Phoenix / Langfuse 才会
  把检索结果渲染成文档列表，而不是一坨 attribute；
- **关掉 FastAPI 自带的 telemetry**：框架从 0.165 起会给每个路由自动建 span，一次健康检查
  就多出十几行噪音，把真正的业务链路淹了。`api/main.py` 里用 `telemetry={"operation_spans": False}`
  只留自己的埋点。

看链路的三个入口：

| 入口 | 用途 |
|---|---|
| `http://127.0.0.1:8000/trace.html` | 瀑布图，5 秒轮询，按 trace_id 分组；上传和问答在同一页里看 |
| `GET /api/traces?limit=400` | 同一份数据的 JSON（读 `runtime/traces.jsonl` 尾部） |
| `python scripts/trace_view.py` | 把 JSONL 渲染成离线 HTML，给不启服务的人看 |

默认写**本地文件**（`OTEL_EXPORTER=file` → `runtime/traces.jsonl`，超过 8 MB 自动轮转一份 `.1`）。
理由很实际：Jaeger / Phoenix 要起容器，排障时「先起个后端」这一步足够劝退所有人；
落一行 JSON 的成本几乎为零，页面轮询一下就是实时视图。真要接 OTLP，改一个环境变量即可，
埋点代码一个字不动：

```bash
# 本地：默认就好，start.ps1 会设 ENABLE_TRACING=1 / OTEL_EXPORTER=file
ENABLE_TRACING=1 uvicorn api.main:app

# 接 Jaeger / Tempo / Phoenix：只换 exporter
ENABLE_TRACING=1 OTEL_EXPORTER=otlp OTEL_ENDPOINT=http://127.0.0.1:4318/v1/traces uvicorn api.main:app
```

关掉（`ENABLE_TRACING=0`）时 `span()` 是纯 no-op，不构造任何 OTel 对象，开销接近零。

**属性里默认不记问题原文**，只记 `session.id`、`zy.question_chars`、`zy.intent`、`zy.file_hash`
这类元信息 —— 企业知识库的提问内容本身可能就是敏感信息，追踪面板通常比业务库的访问控制更松。
需要看内容时显式打开 `OTEL_RECORD_CONTENT=1`，并把 `traces.jsonl` 当敏感数据处理。

三种观测手段的分工：

| 手段 | 回答的问题 | 存储 |
|---|---|---|
| `/metrics` | 整体怎么样（QPS、错误率、缓存命中、降级次数） | Prometheus |
| `llm_trace` 表 | 模型调用花了多少（每步耗时、输入输出字符数） | SQLite |
| trace | **这一次**慢在哪一段、卡在哪一步 | JSONL / OTLP |

设计取舍与字段清单见 [docs/observability.md](observability.md)。

## 12. 评测进 CI：不只看「跑通」，还看「有效」

`eval/` 有一套 **230 条用例、7 类能力维度**的评测（静态 45 / 多轮 35 / 多跳 35 / 多文档 35 / 无答案 35 / 安全 35 / 故障 10），
其中 197 条 dev 用于调参、33 条 holdout 名单；其中 18 条在 12-09 后被修过，不作干净终评（只作诊断子集）。
以前只在本地手动跑 —— 改了检索参数，只有自己记得去跑，**回归靠自觉**。

现在 CI 里跑 `--adapter mock --split dev`：不联网、不花钱、结果由 hash 派生所以可复现。
它验的不是「效果好不好」，而是「评测链路还能不能分辨好坏」。
CI 只跑 dev：每次提交都跑 holdout，等于每天看一眼答案（这 33 条里已有 18 条被改过，只作诊断子集）。

而且不止跑一遍，还有门禁（`eval/gate.py`）断言八项：

```
评测门禁 · all / dev / mock / hybrid-v1
  ✓ 有逐条记录: 197 条记录、197 个用例
  ✓ 用例数完整: 197 条（split=dev，基线 ≥190；少了通常是数据集被误删）
  ✓ 记录数与声明一致: 声明 197 条、记录里 197 个不同用例
  ✓ 非故障用例无异常: 100%（190 条非 fault 用例；有异常说明链路真的坏了）
  ✓ 任务成功率: 84.7%（基线 ≥75%）
  ✓ 证据支撑度: 0.60（基线 ≥0.5）
  ✓ 检索 recall@3: 0.84（基线 ≥0.7）
  ✓ 提示词指纹有效: f2f1a2423b9f（取不到说明 config/prompts.py 路径变了，结果无法追溯版本）
```

> 这组数字来自 mock，只证明「链路和判定函数都还活着」，**不能当效果引用**。
> 真实效果看 [README 的 230 条真实评测](../README.md#端到端230-条真实评测)（2026-12-23 live 会话隔离基线，黑盒全库绑定）。

为什么要门禁：**评测跑通 ≠ 评测有效**。适配器退化成「永远答对」、数据集被删一半、
判定函数写错，都会让流水线全绿而实际什么都没验。

最后那行「提示词指纹」是另一件事：`prompts.py` 的内容哈希写进每份结果，
这样「上次 91.8% 用的是哪版提示词」能答出来。没有它，改了措辞之后效果变差，
回滚时只能对着时间戳猜。

---

返回 [README](../README.md) · 相关：[可观测性](observability.md) · [评测框架](eval-framework.md)
