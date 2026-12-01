# 知渊 · 企业知识库问答

[![CI](https://github.com/wangyuchao-dev/zhiyuan/actions/workflows/ci.yml/badge.svg)](https://github.com/wangyuchao-dev/zhiyuan/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.12-blue)
![Tests](https://img.shields.io/badge/tests-213-brightgreen)
![Coverage](https://img.shields.io/badge/coverage-78%25-brightgreen)
![License](https://img.shields.io/badge/license-MIT-green)

把几十页制度 PDF 变成「问一句话、答案带出处」的知识库。
核心不是把文档塞进向量库，而是**把检索做准**：意图先分流、双路召回、按名次融合、精排压噪、阈值兜底，每一步的收益都用同一套 34 题评测集量化过。

[![知渊架构图：上传建库 + 双路召回 → RRF → 精排 → 阈值 → 预算装配 → 生成 → 硬校验](docs/archify/zhiyuan-architecture.png)](https://wangyuchao-dev.github.io/zhiyuan/archify/zhiyuan-architecture.html)

> **点图进在线交互版** —— 鼠标拖拽画布、点任意节点看上下游链路、按 `/` 搜节点、按 `F` 进演示模式、右上角可导出 SVG / PNG。
> 图不是手绘的，是从 [docs/archify/zhiyuan-architecture.json](docs/archify/zhiyuan-architecture.json) 这份结构化描述渲染出来的（archify，单文件离线 HTML，无外部依赖）。

## 效果

| 指标 | 纯向量基线 | 混合检索 | 说明 |
|---|---|---|---|
| 34 题命中率 | 28/34（82.4%） | **31/34（91.2%）** | 判定口径：召回首条命中期望关键词 |
| 编号密集型 | 5/8 | **8/8** | 纯向量召不回 `E1017` 这类纯符号，BM25 精确命中 |
| 语义类 | 11/13（85%） | 11/13（85%） | 持平——混合检索不是万灵药 |
| 典型问答耗时 | 7 s | **2.3 s** | 规则快判意图省一次模型调用 + 无指代词时跳过改写 |

单元测试 **126 个**，`pytest` **不联网、不花钱、不依赖数据库**，约 6 秒跑完，覆盖率 75%。

## 目录

```
config/       setting.py（全部可调参数 + 环境分层）· prompts.py（6 块提示词）· version.py（版本单一来源）
indexing/     clean（清洗与质量门槛）· hash_calculate（MD5 指纹）· upload_split（PDF 切分）
              parent_child（父子分块，已实现未启用，原因见文件头）· vector_storage · indexing_pipeline
querying/     query_rewrite · vector_retriever · bm25_retriever · rrf · hybrid_retriever
              retrank（精排）· answer（生成）· pipeline（串联）· eval_retrieval / eval_single_doc（评测）
agent/        intent（意图）· chat_history_manager · facts_manager · summary_manager
              memory（中枢）· persistence（SQLite）· orchestrator（主流程）
              plan（显式计划 + 有界重试）· memory_policy（四类记忆与严格检索）
core/         errors（五类错误 + 重试策略）· context_budget（上下文分级预算）
              cache（Redis 优先，自动降级）· postcheck（后置校验：抓编造）· logging（结构化日志）
tools/        registry（function calling 注册表）· mcp_adapter（MCP 描述互转）
skills/       registry（懒加载）· fault-code-lookup/SKILL.md（示例技能）
eval/         七维评测框架（见下方「评测」）
api/          main（装配）· deps（懒加载）· middleware（请求 ID）· schemas
              routes/ops（health / ready / version）· routes/chat · routes/documents
tests/        test_core · test_wiring · test_agent_infra · test_data_pipeline · test_logging（共 126 例）
samples/      样例语料（6 份 PDF，见 samples/README.md）：常规文档 / 错误码手册 / 带页眉页脚 / 扫描件 / 长文档
web/          index.html（Vue 3 单页）
scripts/      check.ps1（与 CI 同款）· lint.ps1 · test.ps1 · make_samples.py（重新生成样例）
.github/      workflows/ci.yml · workflows/release.yml · PR 与 Issue 模板
```

## 快速开始

```powershell
# 1. 环境
uv venv --python 3.12 .venv
uv pip install --python .venv\Scripts\python.exe -r requirements-dev.txt

# 2. 配置密钥（.env 已被 .gitignore 忽略）
copy .env.example .env      # 然后填入 DASHSCOPE_API_KEY

# 3. 起服务：双击 start.bat，或
.\start.bat                 # http://127.0.0.1:8000（前端与接口同端口）
```

也可以容器起（自带健康检查与数据卷）：

```bash
docker compose up -d --build
```

传一份 PDF 到 `uploads/`（或走 `POST /api/documents` 上传），系统会切分、向量化、写入 `indexing/chroma_db/`。
首次没有向量库也能起服务：`/api/health` 只看进程活着，`/api/ready` 会逐项告诉你缺什么（密钥 / 向量库 / 运行目录）。

> 仓库自带 6 份样例语料在 `samples/`（见 `samples/README.md`），上传其中任意一份即可复现。
> 向量库不随仓库提供（体积大、可重建），首次入库会自动生成。

## 工程化

一个人开发也按团队流程走 —— 不是流程本身重要，而是**任何一次上线都能回答「这个版本在 test 上验过吗」**。

### 分支模型

```
feature/xxx ──┐
              ├─> develop ──> test ──> main
hotfix/xxx ───┘         (CI)     (CI)    (CI + 打 tag 出镜像)
```

| 分支 | 用途 | 规则 |
|---|---|---|
| `main` | 生产，随时可发版 | 只接受来自 `test` 的 PR，禁止直推 |
| `test` | 验收环境 | 只接受来自 `develop` 的 PR |
| `develop` | 日常开发主线 | 功能分支从这里切、合回这里 |
| `feature/*` / `hotfix/*` | 单功能 / 线上急修 | hotfix 修完要同时回合并 `main` 与 `develop` |

提交信息用 Conventional Commits（`feat` / `fix` / `refactor` / `docs` / `ci` …），正文写**为什么**。
细节见 [CONTRIBUTING.md](CONTRIBUTING.md)。

### 依赖锁定

`requirements.txt` 是**区间**（`fastapi>=0.110`），`requirements.lock` 是**精确版本**
（由 uv 编译生成，`--universal` 保证 Linux 和 Windows 解析一致）。

| 场景 | 装什么 | 为什么 |
|---|---|---|
| 本地开发 | `requirements-dev.txt` | 区间，方便升级 |
| CI / 部署 | `requirements-dev.lock` | 精确，保证「装的和测的是同一套」 |

两个都要的理由：区间会漂。同一份代码今天装 FastAPI 0.110、下个月装 0.120，
出了问题无法复现 —— **「本机过了 CI 挂」多半就是这么来的**。

更新依赖时改 `requirements.txt` 再重新编译，不要手改 lock：

```bash
uv pip compile requirements-dev.txt -o requirements-dev.lock --universal --python-version 3.12
```

### CI 与质量门槛

`.github/workflows/ci.yml` 在 PR 与三个主分支上跑四个任务：

| 任务 | 内容 | 不过会怎样 |
|---|---|---|
| `quality` | `ruff check` + `ruff format --check` | 挡住不合规的代码进主干 |
| `test` | `pytest --cov`，**覆盖率门槛 65%**（当前 73%） | 挡住「新加一堆没测的代码」 |
| `docker` | 镜像可构建 | 挡住「本地能跑、镜像起不来」 |

依赖 `quality` 通过才构建镜像 —— 镜像构建慢，没必要给不合规的代码排队。

测试**全部离线**：不调模型、不连数据库、不需要 API Key。哪天某个测试开始依赖外部服务，CI 上会立刻暴露。

### 本地与 CI 同款

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\check.ps1
```

三条命令：`ruff check` → `ruff format --check` → `pytest --cov`。提交前跑一次，就不会出现「推上去才发现红」。
装了 `pre-commit` 之后，commit 时也会自动跑 ruff 与 `detect-private-key`（拦 API Key、私钥）。

### 环境分层

`APP_ENV` 取 `development` / `test` / `production`：

| 环境 | 日志 | 用途 |
|---|---|---|
| `development` | 可读文本，带 request_id 前 8 位 | 本地调试 |
| `test` | 同开发 | 验收环境 |
| `production` | **JSON 一行一条**，带 request_id | 接 Loki / ELK 采集 |

敏感值只从环境变量读，代码里没有任何默认 Key。`QaConfig.load()` 支持 `CHAT_MODEL`、`MIN_SCORE` 等覆盖，方便按环境切便宜模型或临时调阈值。

### 运维端点

| 端点 | 回答什么问题 | 依赖挂了会怎样 |
|---|---|---|
| `/api/health` | 进程还活着吗 | **仍返回 200** —— 否则编排系统会反复重启一个没坏的进程 |
| `/api/ready` | 现在能接流量吗 | 返回 503，让负载均衡先把流量摘走 |
| `/api/version` | 跑的是哪个版本 | — |

`/api/ready` 只检查必要条件（Key 是否配、向量库目录是否在），**不真的调一次模型** —— 它会被每几秒打一次，调模型既费钱又会被限流。

## 上生产：从「能跑」到「能扛」

这一节是给部署的人看的。默认配置只适合本机调试，对外提供服务前必须改四处。

### 1. 四个必改的开关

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

### 2. 调接口要带凭证

```bash
curl -H "Authorization: Bearer $API_KEY" http://127.0.0.1:8000/api/chat \
  -H "Content-Type: application/json" \
  -d '{"session_id":"s1","question":"审计日志要保留多久"}'
```

不需要凭证的只有 `/api/health`、`/api/ready`、`/api/version`、`/metrics` 和前端静态页。
这几个必须公开：编排要靠健康检查判活，Prometheus 要从内网直接抓。

### 3. 限流按客户端分桶

令牌桶，不是固定窗口 —— 固定窗口在边界会放过两倍流量。
`/api/chat` 一次算 3 个令牌（它触发检索 + 生成），其余接口算 1 个。
超限返回 `429` 并带 `Retry-After`，日志里记 `rate_limited` 指标。

单进程内存计数：多副本时每个副本各限各的，总速率约等于副本数 × 限值。
要全局精确限流得上 Redis（`INCR` + `EXPIRE`），这一版留了扩展点没做。

### 4. 指标在 `/metrics`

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
  - job_name: zhiyuan
    metrics_path: /metrics
    static_configs:
      - targets: ["10.0.0.12:8000"]
```

建议的三条告警：5xx 比例 > 1%、P95 > 5s、`zy_events_total{kind="relaxed"}` 持续增长
（后者说明相关性阈值定高了，降级在频繁救场）。

### 5. 压测结果（单实例，本机）

| 接口 | 并发 | 总请求 | QPS | P95 | 备注 |
|---|---|---|---|---|---|
| `GET /api/health` | 20 | 300 | 833 | 60 ms | 纯框架路径 |
| `GET /api/health` | 50 | 500 | 1038 | 59 ms | 并发翻倍，QPS 仍在线性区 |
| `GET /api/documents` | 20 | 200 | 616 | 102 ms | 含鉴权 + 查会话绑定 |
| `POST /api/chat` | 5 | 10 | — | ≈ 1.8 s | 受模型生成限制，见下 |

复现：`python scripts/loadtest.py --path /api/health --concurrency 50 --requests 500`

**结论：框架不是瓶颈，模型调用才是。** 轻接口单实例能到 1000 QPS，
而问答一次要 1.7 s —— 单实例的问答容量 ≈ 线程池 40 / 1.7 s ≈ **23 QPS**。

### 6. 扩容路径

问答接口是同步函数，FastAPI 会放到线程池执行（不阻塞事件循环），所以单实例并发上限取决于线程池大小。
往上走的顺序：

1. **先加副本**（`--workers 2` 或多容器），配合 Redis 共享检索缓存；
2. **把文档绑定从进程内存挪到库里** —— 现在 `_session_docs` 在进程内，多 worker 下同一会话的两次请求可能落到不同进程，第二次就找不到文档了。这是当前版本上多副本的**硬前提**；
3. 读多写少的场景可以把 `/api/documents` 的结果缓存一层；
4. 真到模型侧成瓶颈，再考虑请求队列 + 异步任务（上传建库本来就适合异步化）。

### 7. 优雅停机

收到 `SIGTERM` 后：停止接新连接 → 等进行中的请求结束（默认 20 s）→ 退出。
SSE 长连接会被这个时间兜住，不会在部署时被硬切断。
容器里要给足时间：K8s 的 `terminationGracePeriodSeconds` 必须大于这个值，否则会被 SIGKILL。

### 8. 建库走异步（大文档必开）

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

### 9. 模型调用能看到花在哪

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

### 10. 答不出的时候，先看这两个接口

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

### 11. 链路追踪：一次请求拆到每一段

前两节给的是「整体」和「模型调用」，中间那段一直是黑的：一次问答 3 秒，
到底花在召回、融合、精排还是装配上？以前只能翻日志按时间戳手工拼。

打开追踪后，一次问答是一个 trace，每段一个 span：

```
chat              3157.5ms  ← 根
├─ retrieve.recall  517.9ms  documents=1 k=8 hits=9
├─ retrieve.fuse      0.0ms  per_doc=1 merged=9        （单文档不融合，所以是 0）
├─ retrieve.rerank  160.8ms  candidates=9 → kept=4
└─ retrieve.budget    0.0ms  2 条 / 1521 tokens
```

这张表直接说明：**生成占了 2.4 秒，检索只占 0.68 秒**。所以优化顺序是先减少模型调用
（规则快判意图、按需改写），而不是先优化检索 —— 检索侧再怎么优化，上限也就几百毫秒。

开启方式（默认关闭，关着时 `span()` 是 no-op，几乎零开销）：

```bash
# 打到 stderr，本地看链路用，不需要 collector
ENABLE_TRACING=1 uvicorn api.main:app

# 发到 OTLP 端点，接 Jaeger / Tempo / Langfuse
ENABLE_TRACING=1 OTEL_EXPORTER=otlp OTEL_ENDPOINT=http://127.0.0.1:4318/v1/traces uvicorn api.main:app
```

**属性里不记问题原文**，只记 `zy.session`、`zy.question_chars`、`zy.intent` 这类元信息 ——
企业知识库的提问内容本身可能就是敏感信息，追踪面板通常比业务库的访问控制更松。

三种观测手段的分工：

| 手段 | 回答的问题 | 存储 |
|---|---|---|
| `/metrics` | 整体怎么样（QPS、错误率、缓存命中、降级次数） | Prometheus |
| `llm_trace` 表 | 模型调用花了多少（每步耗时、输入输出字符数） | SQLite |
| trace | **这一次**慢在哪一段 | 控制台 / OTLP |

### 12. 评测进 CI：不只看「跑通」，还看「有效」

`eval/` 有一套 39 条用例、四类套件（静态 / 动态 / 安全 / 故障注入）的评测。
以前只在本地手动跑 —— 改了检索参数，只有自己记得去跑，**回归靠自觉**。

现在 CI 里跑 `--adapter mock`：不联网、不花钱、结果由 hash 派生所以可复现。
它验的不是「效果好不好」，而是「评测链路还能不能分辨好坏」。

而且不止跑一遍，还有门禁（`eval/gate.py`）断言六件事：

```
✓ 用例数完整: 39 条（少了通常是数据集被误删）
✓ 非故障用例无异常: 100%（34 条；有异常说明链路真的坏了）
✓ 任务成功率: 79.4%（基线 ≥75%）
✓ 证据支撑度: 0.61（基线 ≥0.5）
✓ 检索 recall@3: 0.82（基线 ≥0.7）
✓ 提示词指纹有效: f2f1a2423b9f
```

为什么要门禁：**评测跑通 ≠ 评测有效**。适配器退化成「永远答对」、数据集被删一半、
判定函数写错，都会让流水线全绿而实际什么都没验。

最后那行「提示词指纹」是另一件事：`prompts.py` 的内容哈希写进每份结果，
这样「91.2% 那次用的是哪版提示词」能答出来。没有它，改了措辞之后效果变差，
回滚时只能对着时间戳猜。

## 父子分块：什么时候真的有用

这个功能在仓库里挂了很久「已实现未启用」，因为 3 页文档上它毫无区别。
用一份 7000 字、10 章的制度汇编测过边界之后，才敢打开。

**结论：它在「答案跨多个小节、且落在同一章内」时才赢，不是文档一大就赢。**

同一道题（报销要走哪些环节、每级谁审批、多久拿到钱——答案分散在 4.2 申请、4.3 审批、4.4 支付）：

| 方案 | 检索条数 | 上下文 | 覆盖 |
|---|---|---|---|
| 普通切分 k=1 | 1 | 260 字 | 1/3 |
| 普通切分 k=2 | 2 | 518 字 | 2/3 |
| 普通切分 k=4 | 4 | 976 字 | 2/3 |
| 父子分块 | 1 | 926 字 | 3/3 |

注意最后两行：**普通切分堆到 4 条，上下文反而比父块还多，却仍然覆盖不全。**
因为它召回的是「和问题相似的片段」，不是「同一章节的内容」——4.2 和 4.4 在语义上并不相似。
父子分块靠「子块精准命中 + 回溯整章」解决的是这个问题，不是「上下文不够大」。

### 运行规则

- 文档 **≥5000 字**才启用（`parent_child_min_chars`），小文档走普通切分，行为不变
- 父块按**章**切（「第X章」「一、」），不按小节 —— 按小节切就救不了跨节问题
- 检索用子块（220 字，精度高），精排后按 `parent_id` 去重，喂模型时换成父块（约 900 字）
- 父块占预算多，2600 token 一轮只装得下 1–2 个，这是有意的取舍
- **条数由预算决定，不是由 top_k 决定**：`rerank_candidate_n=8` 是候选池，
  `rerank_top_n=3` 只是上限保护。装几条取决于每块多大 —— 写死条数会让
  「3 条」对父块来说变成空承诺（一个父块 926 字，三个就超预算了）

想让两个都跑一遍对比，`python scripts/loadtest.py` 之外还可以直接看：

```bash
curl -X POST -H "Authorization: Bearer $API_KEY" -H "Content-Type: application/json" \
  -d '{"question":"报销要走哪些环节","file_hashes":["<hash>"],"top_k":3}' \
  http://127.0.0.1:8000/api/search
```

返回里每条证据会带 `parent_title`，一眼能看出它展开到哪一章。

## 主链路：一次问答经过哪些环节

每条线都是一个可单测的模块，不是散在路由函数里的 if-else：

| 环节 | 做什么 | 失败时 |
|---|---|---|
| 清洗（入库时） | 页眉页脚按整篇识别、页码/目录/全角字符逐页清 | 清洗后不足 50 字或丢失超 70% → **拒收**（400），不灌脏数据 |
| 切分 | 在句号/问号/分号后切，不腰斩句子 | — |
| 意图 | 规则快判（寒暄/投诉/文档特征词）→ 判不出才调模型 | 模型超时 → 按「需要查文档」处理 |
| 改写 | 有指代词才改写，否则跳过（省一次调用） | 改写失败 → 用原问题检索 |
| 召回 | 向量 + BM25 **并行**，RRF 按名次融合（0.7/0.3） | 单路异常 → 只用另一路，记 `last_degraded` |
| 精排 | qwen3-rerank + 阈值 0.45 | 接口抖动 → 退化为召回顺序，不过阈值 |
| 阈值降级 | 严格阈值下为空、但最高分 ≥0.35 → 放宽一次只取 top-1 | 最高分不够格 → 保持「未找到」，绝不硬答 |
| 预算 | 超总预算的证据整条丢弃，编号重排 | — |
| 生成 | 只依据上下文，标注 `[N]` 出处；命中技能时按其格式作答 | — |
| 校验 | 错误码/带单位数字/日期必须在证据里；引用越界只移除编号 | 不通过 → 换保守话术（不自动改数字） |

### 实测（单文档，本机）

| 指标 | 数值 | 说明 |
|---|---|---|
| 检索段耗时（冷） | 308–707 ms | 含向量召回 + BM25 + 精排；首次含 BM25 建索引 |
| 检索段耗时（命中缓存） | < 2 ms | 进程内缓存；换 Redis 约一次网络往返 |
| 完整问答（冷 → 热） | 2958 ms → 1689 ms | 缓存省掉检索，生成仍要调模型 |
| 技能命中 | 468 字注入 | 「E1017 是什么错误」命中 `fault-code-lookup`，未命中的问题注入 0 字 |
| 上下文预算 | 2600 token | 实测单次用 614–693 token，4 条证据全部装下、丢弃 0 条 |
| 校验拦截 | 见测试 | 「保留 99 年」拦下；「三年」与「3 年」都放行（归一化后一致） |
| 阈值调优 | 0.3 → 0.45 | 0.3 下 20 道题 **0 道被过滤**（等于没过滤）；0.45 下 5 道为空，靠降级救回 |

## 四个我认为值得说的设计

### 1. 意图先用规则快判，判不了才调模型

`agent/intent.py` 里有三类意图：文档问答、闲聊、投诉。规则能判的直接走对应提示词（省一次模型调用，约 3 秒）；
判不了才让模型分类。

**为什么一个意图一块提示词**：投诉那条根本不需要查文档，走 RAG 反而会拿制度条款去回应情绪；文档问答必须严格要求「只依据材料回答」。

### 2. 三层记忆，各管一段

| 层 | 存什么 | 为什么单独一层 |
|---|---|---|
| 历史 | 最近若干轮原文 | 保证指代消解（「那它呢」能接上） |
| 事实 | 用户说过的稳定信息（部门、岗位） | 反复问同一件事不该反复说 |
| 摘要 | 更早对话的压缩摘要 | 长对话不爆上下文，又不完全丢信息 |

三张表落 SQLite，重启不丢；换 Redis 只改 `agent/persistence.py`。

### 3. 阈值 0.3 是「精排分」的阈值，不是向量相似度

建库时强制 **cosine 距离** —— 只有这样 0.3 才有明确含义（换 L2 之后同一个数值含义完全不同）。
精排分数低于 0.3 的片段直接丢，宁可答「材料里没有」，也不拿不相关段落凑上下文。

### 4. 多文档：一份文档一个集合，跨文档用 RRF 而不是分数相加

不同集合的相似度分数**不可比**（各自的分布不同），所以跨文档只能按**名次**融合 —— 这正是 RRF 的适用场景。

## 评测怎么做

`querying/eval_retrieval.py` 读 34 题（21 道精确编号类 + 13 道语义类），覆盖 4 份文档 42 个片段，
判定「召回首条是否包含期望关键词」，输出按题型分组的命中率。

> 只看总数会骗人：编号类从 5/8 到 8/8 是结构性改善，语义类持平说明混合检索解决的不是语义泛化问题。

## 评测（七维）

不报单一「准确率」，而是拆七维：**结果 / 检索 / 证据 / 过程 / 稳定性 / 成本 / 安全**。
用例 39 条（静态 20 / 动态 8 / 安全 6 / 故障 5），可离线跑、不花钱。

```bash
python eval/runner.py --suite all --runs 5 --adapter mock --variant hybrid-v1   # 验证链路
python eval/runner.py --suite static --adapter live --doc <file_hash>           # 真跑
python eval/report.py eval/results/a.json eval/results/b.json > report.md       # 版本对比
```

- 设计口径：[docs/eval-framework.md](docs/eval-framework.md)（七维怎么定义、静态/动态为什么分开、TSR 为什么只取首次）
- 跑法与用例格式：[eval/README.md](eval/README.md)
- 样例报告：[eval/results/sample-report.md](eval/results/sample-report.md) —— **mock 生成，只验证链路，数字不可引用**


## 已知边界

- 34 题样本量小，看趋势不看绝对值；扩文档后要重跑
- 单机 SQLite，没有并发压测；多 worker 下会话绑定仍在进程内存里（代码注释里写明了）
- BM25 用 bi-gram 切词（不依赖 jieba），中文长词召回略弱于分词方案
- 精排依赖 DashScope，离线环境会退化成「只用 RRF 排序」

## 配套文档

| 文档 | 内容 |
|---|---|
| [docs/agent-design.md](docs/agent-design.md) | 十个绕不开的设计问题：ReAct/Plan、Agent/Workflow、工具失败、多 Agent、MCP 与 Function Calling、记忆、召回、MCP/SKILL、评估、上下文 |
| [docs/eval-framework.md](docs/eval-framework.md) | 七维评测的口径与局限，以及「表面对」为什么会骗人 |
| [docs/data-and-storage.md](docs/data-and-storage.md) | 四个判断：要不要加 Redis、要不要换 Milvus、要不要做后置覆盖、要不要单独清洗（含 68 万字压测数据） |
| [eval/README.md](eval/README.md) | 评测框架怎么跑、用例怎么写 |
