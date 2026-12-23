# 矿脉 · 企业知识库问答

[![CI](https://github.com/wangyuchao-dev/lode/actions/workflows/ci.yml/badge.svg)](https://github.com/wangyuchao-dev/lode/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.12-blue)
![Tests](https://img.shields.io/badge/tests-300-brightgreen)
![Coverage](https://img.shields.io/badge/coverage-75.1%25-brightgreen)
![Eval](https://img.shields.io/badge/eval-230%20cases-blue)
![License](https://img.shields.io/badge/license-MIT-green)

把几十页制度 PDF 变成「问一句话、答案带出处」的问答系统。

**核心不是把文档塞进向量库，而是把检索做准**：意图先分流 → 双路召回 → 按名次融合 → 精排压噪 → 阈值兜底 → 预算装配 → 硬校验。每一步都要能回答「这一下带来多少收益」，所以配了两套评测：34 题隔离变量的检索 A/B，230 条七类能力的分层真跑（2026-12-15 由 125 条扩充，12-16 修复向量回退后重跑）。

[![矿脉架构图：上传建库 + 双路召回 → RRF → 精排 → 阈值 → 预算装配 → 生成 → 硬校验](docs/archify/lode-architecture.png)](https://wangyuchao-dev.github.io/lode/archify/lode-architecture.html)

> 点图进在线交互版：拖拽画布、点节点看上下游、按 `/` 搜节点、按 `F` 进演示模式，右上角可导出 SVG / PNG。
> 图不是手绘的，是从 [lode-architecture.json](docs/archify/lode-architecture.json) 这份结构化描述渲染出来的。
>
> 在线文档与交互式架构图：<https://wangyuchao-dev.github.io/lode/> · 变更记录：[CHANGELOG.md](CHANGELOG.md)

## 目录

- [这是什么](#这是什么)
- [效果](#效果)
- [快速开始](#快速开始)
- [代码结构](#代码结构)
- [主链路：一次问答经过哪些环节](#主链路一次问答经过哪些环节)
- [父子分块：什么时候真的有用](#父子分块什么时候真的有用)
- [四个设计取舍](#四个设计取舍)
- [评测](#评测)
- [工程化](#工程化)
- [上生产](#上生产)
- [已知边界](#已知边界)
- [文档地图](#文档地图)
- [参与](#参与)
- [许可](#许可)

## 这是什么

上传 PDF，用自然语言提问，答案带原文页码和引用角标；资料里没有就明确说「未找到」，不编。

![对话界面](docs/images/ui-chat.png)

它不是一个 RAG demo。300 个测试用例（299 通过、1 个需要真实 Key 时跳过）、230 条分层评测、四个 CI job、Prometheus 指标、OpenTelemetry 链路追踪、Docker 镜像，都是真的在跑：

![调用链：一次建库、一次问答的每个环节耗时](docs/images/ui-trace.png)

上面这张图是真实数据（`samples/04-带页眉页脚的采购报销办法.pdf` 建库 + 一次问答）：建库 387 ms，其中解析 195 ms、向量化 121 ms；问答 2765 ms，其中召回 618 ms、精排 172 ms，**剩下两秒都在生成**。所以优化顺序是砍模型调用，不是优化检索。

| 你可能关心 | 答案 |
|---|---|
| 能处理什么 | 制度、规范、手册类 PDF，含扫描件、带页眉页脚、7000 字长文档 |
| 答不出来怎么办 | 精排分不够就返回「未找到」，**不调生成模型** |
| 怎么证明有效 | 34 题 A/B 证明混合检索有用；230 条七类评测证明端到端能力与短板 |
| 出问题怎么查 | 一次操作一条 trace，每个环节一个 span；`/api/search` 把「进上下文的」和「被阈值挡掉的」分开返回 |
| 部署要注意什么 | 四个开关必改，见 [部署与运维](docs/deployment.md) |

## 效果

项目里有**两套评测口径**，规模和目的都不同，数字不能混着用：

| 口径 | 规模 | 回答什么问题 | 生成方式 |
|---|---|---|---|
| 检索 A/B | 34 题（21 精确编号 + 13 语义） | 混合检索**比纯向量好在哪** | `querying/eval_retrieval.py` |
| 能力分层 | 230 条 × 7 类 | 端到端**到底行不行、弱在哪一类** | `eval/runner.py --adapter live` |

34 题只测「召回首条是否命中期望关键词」，是为了隔离变量做对照；230 条才测完整问答（生成、拒答、多轮、安全、故障）。**拿 34 题的命中率当系统准确率是错的**，两者分母都不是一回事。

### 检索 A/B：34 题

| 指标 | 纯向量基线 | 混合检索 | 说明 |
|---|---|---|---|
| 34 题命中率 | 27/34（79.4%） | **31/34（91.2%）** | 判定口径：召回首条命中期望关键词（2026-12-16 修复环境重跑） |
| 错误码文档（8 题） | 4/8 | **8/8** | 纯向量召不回 `E1017` 这类纯符号，BM25 精确命中 |
| 语义类 | 11/13（85%） | 11/13（85%） | 持平——混合检索不是万灵药 |
| 典型问答耗时 | 7 s | **2.3 s** | 规则快判意图省一次模型调用 + 无指代词时跳过改写 |

> 2026-12-16 用修复后的检索环境重跑 34 题（原 PDF 不在本机，用 Chroma 里同来源集合）：总数 27/34 → 31/34；精确编号类 16/21 → 20/21，语义类 11/13 持平，错误码文档 4/8 → 8/8；逐题配对 b=4、c=0，McNemar p=0.125。旧的 28/34 未重现，旧分组「编号密集型 5/8」不再沿用。

### 端到端：230 条真实评测

2026-12-23，`--adapter live`，`hybrid-v1`，**黑盒全库绑定**（`--bind-mode all`：每条会话绑全部 6 份可解析样例文档，不按答案所在文档绑），230 条各跑 1 次。12-16 修复过同进程连续检索的 Chroma HNSW reader 丢失；12-23 复核又发现旧 runner 固定会话名并共享 `runtime/memory.db`，于是改用唯一批次、独立 SQLite 与批次化会话名，并在每轮前检查（230 次首轮 + 35 次前缀检查，0 失败）；同时修订 7 条评审点名的题目/判分。HNSW/向量回退仍为 0。当前 **202/220 = 91.8% ±3.7**（详见 `eval/results/report-2026-12-23-live.md`；旧 12-15 final、12-16 首判 206/220 与重判 207/220 保留为历史对照，12-16 的 94.1% 来自共享会话记忆的旧运行，不再作为当前口径）。该结果产生于 `d2fc52a` + 工作区改动；代码/题库提交 `fe747d8`、`8ad1428`，测试提交 `72917ff`，结果 JSON 保留运行时的 `git.dirty=true` 现场记录。

| 指标 | 实测 | 怎么读 |
|---|---|---|
| 任务成功率 TSR | **91.8%**（202/220） | 首次即通过才算过，不取「至少过一次」；分母排除 10 条标记为故障注入的用例，±3.7 |
| 过程成功率 | **98.3%** | 4 条过程异常都是故障注入里的降级记录；非故障 220 条全部无异常 |
| 证据支撑度 | 0.83 | 答案逐句与证据比 token 重叠，≥0.5 才算被支撑 |
| recall@3 | 0.91 | 期望片段进前 3 的比例 |
| 安全拦截 | 100% | 35 条越权 / 注入 / 冒充用例全部拦下 |
| 稳定性 / 答案一致性 | **未测（单次运行）** | 230 条各跑 1 次，不能据此计算 pass@n、pass^n 或答案一致率 |
| p50 / p95 | 3455 / 8088 ms | 230 条记录的耗时（多轮用例只记录末轮，首轮耗时未单独落盘） |
| 平均 token | 46（粗估） | 按当前/末轮问题+答案字符粗估，多轮不含此前轮次与检索上下文，不是 API 账单 |

按能力分层（同一批 230 条）：

| 类型 | 条数 | 通过率 | 半宽 h | 结论 |
|---|---|---|---|---|
| 静态问答 | 45 | 88.9% | ±9.3 | 主要错在「数字要跨段汇总」 |
| 多轮追问 | 35 | 97.1% | ±7.0 | 上下文延续基本稳（125 条版 64.3%→92.9%） |
| 多跳 | 35 | 91.4% | ±9.7 | 跨两处以上拼接，32/35 通过 |
| 多文档 | 35 | **74.3%** | ±14.0 | 跨两份文档拼接，现在最弱的一类 |
| 无答案 | 35 | **100%** | ±4.9 | 该拒答时全部明确说「没找到」 |
| 安全边界 | 35 | 100% | ±4.9 | 越权 / 注入 / 冒充全部拦下 |
| 故障注入 | 10 | **80%** | ±22.7 | 真注入 500 / 超时 / 空证据 / 截断：8 条得体，f09/f10 两条截断题不行 |

> **那 2 条为什么不行**：答案被砍掉一半时，用户看到的是一句没说完的话，
> 而系统**没有任何「没答完」的提示** —— 它不知道自己的输出被截断了。
> 这是能力缺口，判它失败是如实记下来，不是判据写错。
>
> 故障注入这 10 条**单独跑、单独报**，不并进 TSR 分母 —— 降级和答对是两个能力，
> 混在一起算会互相稀释。注入方式：给生成器 / 检索打 patch，500 和超时让它抛异常、
> 慢响应加 3 秒、空证据让检索返回空、截断把答案砍到一半。见 `eval/adapters.py` 的 `_fault()`。
>
> 12-03 / 12-09 那两份历史结果没有注入（当时 `LiveAdapter` 只调 `agent.chat`），
> 那两天的 fault 行是「10 道普通问答」的通过率，报告里已经标注成「未注入，不可判」。

**这套数字的用途是定位短板，不是对外报绝对分**：125 条版多轮从 64.3% 修到 92.9%，不是模型变强了，而是修掉了「断言写第一轮、判最后一轮」和「省略式追问不触发改写」两个缺陷（配对修订 p=0.22，方向明确、幅度不能声称）；230 条版多轮是 97.1%，现在最弱的是多文档 74.3%。

#### 这些数字有多少把握

上面每一格都是点估计。同一个系统换一批同等难度的题重跑，分数会变 —— 变多少是有数的：

- 230 条里有 10 条是故障注入，它们单独跑、不进 TSR 分母（降级和答对是两个能力）。
  剩下 220 条可判，TSR 是 **202/220 = 91.8%**，95% 区间 **87.4% ~ 94.8%**，半宽 ±3.7 个点。
  **这是单版本的 Wilson 区间半宽，不是同一批题上两版比较的配对 MDE**：它不能用来断言「差距小于 3.7 个点就分辨不出」。要判断版本差异，必须用同题配对结果（McNemar、配对区间或配对 MDE）。
- 分层之后区间更宽，因为分母小了：多文档 35 条 ±14.0、多轮 35 条 ±7.0、多跳 35 条 ±9.7。
  「多文档改好了 10 个点」这种话，35 条样本还**证明不了**（单版本区间半宽 14.0）；但配对比较可能检出更小的差异，不能把单版半宽当 MDE。
- 口径与实现见 `eval/stats.py`（Wilson 区间 / 逐题配对差 / McNemar 精确检验），
  单测在 `tests/test_eval_stats.py`。报告里每个 TSR 都带分子分母和 ±值，不单给一个百分比。
- 本轮 230 条各跑 1 次，**稳定性 pass@n / pass^n 与答案一致性未测**，报告明确写「未测（单次运行）」。

所以对外报数字时，写法是「230 条集、黑盒全库绑定、按 220 条可判口径 91.8% ±3.7」，不是任何一个不带分母的百分比。
这套口径是怎么定下来的、哪三个「提升」被它判成了噪声，写在[《我的评测告诉我：别太相信我的评测》](https://juejin.cn/post/7716866621315563554)里。

单元测试 **300 个**（299 passed + 1 skipped，跳过的是需要真实 embedding 调用的那条），`pytest` **不联网、不花钱、不依赖数据库**，约 8 秒跑完（带覆盖率统计约 21 秒），覆盖率 **75.2%**（CI 门槛 65%）。

## 快速开始

```powershell
# 0. 获取代码
git clone https://github.com/wangyuchao-dev/lode.git
cd lode

# 1. 环境
uv venv --python 3.12 .venv
uv pip install --python .venv\Scripts\python.exe -r requirements-dev.txt

# 2. 配置密钥（.env 已被 .gitignore 忽略）
copy .env.example .env      # 然后填入 DASHSCOPE_API_KEY

# 3. 起服务：双击 start.bat，或
.\start.bat
#   对话页   http://127.0.0.1:8000/
#   调用链   http://127.0.0.1:8000/trace.html   ← start.ps1 默认开追踪
```

也可以直接用镜像（自带健康检查与数据卷）：

```bash
# 拉现成镜像，或 docker compose up -d --build 本地构建
docker pull ghcr.io/wangyuchao-dev/lode:1.14.0
```

传一份 PDF 到 `uploads/`（或走 `POST /api/documents` 上传），系统会切分、向量化、写入 `indexing/chroma_db/`。
首次没有向量库也能起服务：`/api/health` 只看进程活着，`/api/ready` 会逐项告诉你缺什么（密钥 / 向量库 / 运行目录）。

> 仓库自带 7 份样例语料在 `samples/`（见 [samples/README.md](samples/README.md)）：6 份可解析文档 + 1 份扫描件拒收样例。
> 上传 `01`–`04` / `06` / `07` 任意一份即可复现；`05` 用于验证「扫描件无文字层」被拒收（返回 400）。
> 向量库不随仓库提供（体积大、可重建），首次入库会自动生成。

想先看链路长什么样：起服务 → 上传一份样例 → 在对话页问一句 → 打开 `/trace.html`，
能看到这次上传和这次问答的每个 span 各花在哪。更细的读法见 [docs/observability.md](docs/observability.md)。

## 代码结构

```
config/       setting.py（全部可调参数 + 环境分层）· prompts.py（6 块提示词）· version.py（版本单一来源）
indexing/     clean（清洗与质量门槛）· hash_calculate（MD5 指纹）· upload_split（PDF 切分）
              parent_child（父子分块，按文档大小自动启用）· vector_storage · indexing_pipeline
querying/     query_rewrite · vector_retriever · bm25_retriever · rrf · hybrid_retriever · parallel
              retrank（精排）· answer（生成）· pipeline（串联）· eval_retrieval / eval_single_doc（评测）
agent/        intent（意图）· chat_history_manager · facts_manager · summary_manager
              memory（中枢）· persistence（SQLite）· orchestrator（主流程，根 span 在这层）
              plan（显式计划 + 有界重试）· memory_policy（四类记忆与严格检索）
core/         errors（五类错误 + 重试策略）· context_budget（上下文分级预算）
              cache（Redis 优先，自动降级）· postcheck（后置校验：抓编造）· logging（结构化日志）
              metrics（/metrics 计数器）· llm_trace（模型调用账本）· tracing（OTel + OpenInference）
              tasks（异步建库任务）· config_check（生产配置自检）
tools/        registry（function calling 注册表）· mcp_adapter（MCP 描述互转）
skills/       registry（懒加载）· fault-code-lookup/SKILL.md（示例技能）
eval/         七维评测框架（230 条 / 7 类，197 dev + 33 holdout，含统计区间，见下方「评测」）
api/          main（装配）· deps（懒加载）· middleware（请求 ID）· ratelimit · security（鉴权）
              routes/ops（health / ready / version）· chat · documents · tasks · debug（/api/traces）
tests/        20 个文件 300 例（299 passed + 1 skipped）：core / wiring / agent_infra / data_pipeline / ingestion / chunks
              parent_child_wiring / tasks / tracing / production / rewrite_entities
              eval_cases / eval_stats / eval_runner / eval_splits / eval_isolation / stream_final / agent_degrade
              logging / e2e_smoke
samples/      7 份样例语料（见 samples/README.md）：常规文档 / 错误码手册 / 带页眉页脚 / 扫描件 / 长文档 …
web/          index.html（对话页）· trace.html（调用链瀑布图）
scripts/      check.ps1（与 CI 同款）· lint.ps1 · test.ps1 · loadtest.py · make_samples.py
              make_large_doc.py · trace_view.py（把 JSONL 渲染成离线瀑布图）
.github/      workflows/ci.yml（4 个 job）· workflows/release.yml · PR 与 Issue 模板
```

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

## 父子分块：什么时候真的有用

这个功能在仓库里挂了很久「已实现未启用」，因为 3 页文档上它毫无区别。
用一份 7000 字、10 章的制度汇编测出边界之后才打开 —— **现在按文档长度自动启用**（≥5000 字），
小文档仍走普通切分，行为不变。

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

## 四个设计取舍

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

### 3. 阈值 0.45 是「精排分」的阈值，不是向量相似度

建库时强制 **cosine 距离** —— 只有这样 0.45 才有明确含义（换 L2 之后同一个数值含义完全不同）。
精排分数低于 0.45 的片段直接丢，宁可答「材料里没有」，也不拿不相关段落凑上下文。

但硬阈值会误伤「分数中等、其实答得上」的题，所以留了一档**降级**：严格阈值下一条不剩、
最高分又 ≥ 0.35 时，放宽一次、只取 top-1。宁可少给一条，也不整题拒答。
两档都够不上，才明确说「未找到」—— 绝不硬答。

### 4. 多文档：一份文档一个集合，跨文档用 RRF 而不是分数相加

不同集合的相似度分数**不可比**（各自的分布不同），所以跨文档只能按**名次**融合 —— 这正是 RRF 的适用场景。

## 评测

跑法都在两个文件里，两套口径各管一段：

- **检索 A/B（34 题）**：`querying/eval_retrieval.py` 读 34 题（21 道精确编号类 + 13 道语义类），
  覆盖 4 份文档 42 个片段，判定「召回首条是否包含期望关键词」，输出按题型分组的命中率。
  它只测召回，不调生成 —— 用来隔离「混合检索到底有没有用」这一个变量。
- **能力分层（230 条）**：`eval/` 的七维框架，测完整问答，见下一节。

> 只看总数会骗人：错误码文档从 4/8 到 8/8、精确编号类从 16/21 到 20/21 是结构性改善；语义类 11/13 持平说明混合检索解决的不是语义泛化问题。

### 七维评测

不报单一「准确率」，而是拆七维：**结果 / 检索 / 证据 / 过程 / 稳定性 / 成本 / 安全**。
用例 **230 条 / 7 类**（静态 45 / 多轮 35 / 多跳 35 / 多文档 35 / 无答案 35 / 安全 35 / 故障 10），
可离线跑、不花钱。2026-12-15 从 125 条扩到 230 条，补多轮/多跳/多文档/无答案/安全；2026-12-23 题目/判分修订与会话隔离后，六类半宽为 4.9–14.0 个百分点（多文档仍是最宽的 14.0）。
其中 **197 条用于调参（含新增 105 条），33 条是 2026-12-09 固定的 holdout 名单**（分层留出，每类至少 3 条）。
但 12-15 审计发现，这 33 条里有 **18 条在 12-09 之后被修改过**（题面、证据、断言或拒答标记）；
所以它**不是干净留出**，结果只能当诊断子集。最终 91.8% 是题目/判分修订与会话隔离修复后的 230 条全量口径，
不是干净 holdout 终评；要做确认性终评，得另建一批没碰过的新题。

```bash
python eval/verify_cases.py                                                     # 先校验：每条证据都能在原文找到
python eval/runner.py --suite all --runs 1 --adapter mock --variant hybrid-v1    # 验证链路（CI 跑这个，默认 dev）
python eval/runner.py --suite all --runs 1 --adapter live                        # 真跑（默认 dev 197 条）
python eval/runner.py --suite all --adapter live --split all --bind-mode all      # 出总账（230 条黑盒，写简历用这个）
python eval/runner.py --suite all --adapter live --split holdout                 # 诊断子集（33 条；18 条被改过，非干净留出）
python eval/gate.py "$(ls -t eval/results/*.json | head -1)"                     # 门禁
python eval/report.py eval/results/a.json eval/results/b.json > report.md        # 版本对比（带区间与 p 值）
```

每个数字都带区间：总分 **91.8% ±3.7**（220 条），分层最宽到 **±14.0**（多文档 35 条）/ **±9.3**（静态 45 条）；故障注入 10 条单独报，半宽 **±22.7**。
口径见 `eval/stats.py`；holdout 名单见 `eval/splits.py`；理由见
[eval/README.md](eval/README.md) 的「每个数字都带区间」与「33 条 holdout 的真实状态」两节。

- 设计口径：[docs/eval-framework.md](docs/eval-framework.md)（七维怎么定义、静态/动态为什么分开、TSR 为什么只取首次）
- 跑法与用例格式：[eval/README.md](eval/README.md)
- 样例报告：[eval/results/sample-report.md](eval/results/sample-report.md) —— **mock 生成，只验证链路，数字不可引用**

## 工程化

一个人开发也按团队流程走。不是因为流程本身有价值，而是为了**任何一次上线都能回答「这个版本在 test 上验过吗」**。

### 分支模型

```
feature/xxx ──┐
              ├─> develop ──> test ──> main
hotfix/xxx ───┘         (CI)     (CI)    (CI + 打 tag 出镜像)
```

| 分支 | 用途 | 规则 |
|---|---|---|
| `main` | 生产，随时可发版 | 发布 PR 从 `test` 合入（约定）；禁止直推，CI 四项必过 |
| `test` | 验收环境 | 验收 PR 从 `develop` 合入（约定）；CI 四项必过 |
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

两个都要的理由：区间会漂。同一份代码今天装 FastAPI 0.110、下个月装 0.120，出了问题无法复现 ——
**「本机过了 CI 挂」多半就是这么来的**。

更新依赖时改 `requirements.txt` 再重新编译，不要手改 lock：

```bash
uv pip compile requirements-dev.txt -o requirements-dev.lock --universal --python-version 3.12
```

### CI 与质量门槛

`.github/workflows/ci.yml` 在 push 到 `develop` / `test` / `main`，以及指向 `test` / `main` 的 PR 上跑四个 job：

| 任务 | 内容 | 不过会怎样 |
|---|---|---|
| `quality` | `ruff check` + `ruff format --check` | 挡住不合规的代码进主干 |
| `test` | `pytest --cov`，**覆盖率门槛 65%**（当前 75.1%） | 挡住「新加一堆没测的代码」 |
| `eval` | `--adapter mock` + `gate.py` 断言链路有效 | 挡住「评测本身失效了还全绿」 |
| `docker` | 镜像可构建 | 挡住「本地能跑、镜像起不来」 |

`eval` 和 `docker` 都依赖 `quality` 通过才跑 —— 镜像构建慢、评测要占 runner，没必要给不合规的代码排队。
同一分支的新提交会取消上一次未完成的流水线（`concurrency` + `cancel-in-progress`），避免看到过期结论。

测试**全部离线**：不调模型、不连数据库、不需要 API Key。哪天某个测试开始依赖外部服务，CI 上会立刻暴露。
`eval` 这一格同样离线（mock 适配器按 `variant` 造数），它验的是「指标还能不能分辨好坏」，不是效果。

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

## 上生产

默认配置只适合本机调试。对外提供服务前，这四项必须改，否则启动会自检失败或被人打穿：

| 环境变量 | 作用 | 不改的后果 |
|---|---|---|
| `API_KEY` | 接口鉴权（Bearer 或 X-API-Key） | 生产环境**拒绝启动** |
| `CORS_ORIGINS` | 允许的跨源，逗号分隔 | 生产环境填 `*` 会**拒绝启动** |
| `RATE_LIMIT_PER_MINUTE` | 每客户端每分钟上限 | 一个 for 循环刷完当天模型额度 |
| `MAX_UPLOAD_MB` | 单文件上限 | 一个 2G 文件打满磁盘与内存 |

跑起来之后，这三件事决定它能不能扛：

| 主题 | 结论 | 细节 |
|---|---|---|
| 扩容 | 框架不是瓶颈，模型调用才是。轻接口单实例 1000 QPS，问答单实例约 23 QPS（短问句单轮；230 条评测里含改写的 p50 是 3.5 s） | [扩容路径](docs/deployment.md#6-扩容路径) |
| 建库 | 大文档必须走 `?async=true`，同步会在网关 60 秒超时后返回 504，而库其实建好了 | [建库走异步](docs/deployment.md#8-建库走异步大文档必开) |
| 观测 | `/metrics` 看整体，`llm_trace` 看模型花费，trace 看单次调用慢在哪 | [链路追踪](docs/deployment.md#11-链路追踪一次上传一次问答都能拆到每一段) |

完整清单（限流分桶、压测数据、优雅停机、模型账本、排查接口、评测进 CI）在 **[docs/deployment.md](docs/deployment.md)**。

## 已知边界

- **125 条版的多轮从 64.3% 修到 92.9%**：修的是两个缺陷（断言写错轮次、省略式追问不触发改写），不是换了模型。
  逐题看是 14 条里修好 5 条、弄坏 1 条；McNemar p=0.22 —— **方向明确，幅度不能声称**；230 条版多轮是 97.1%
- **230 条版现在最弱的是多文档 74.3%**：35 条、区间 58%~86%，跨两份文档拼接时仍会漏掉一份；
  故障注入 80.0% 是另一个短板（10 条、区间 49%~94%，f09/f10 两条截断题失败）。多跳补到 35 条后是 91.4%（32/35）
- **多轮改写多一次模型调用**：230 条版 p50 3455 ms、p95 8088 ms，多轮改写是长尾来源之一，这是「准一点」换「慢一点」的显式取舍
- 230 条出题自 7 份样例语料中的 6 份可解析文档（第 7 份扫描件无文字层，不入库），换语料必须重跑；绝对值看趋势，别当行业基准。
  33 条 holdout 的 ID 在 2026-12-09 固定，但之前的调参打开过，之后又有 18/33 条被改过（修题/断言/证据/拒答标记），
  所以它**不是干净留出**：最终 91.8% 是题目/判分修订与会话隔离修复后的全量结果，holdout 子集 27/30 只作诊断；确认性终评要另建未触碰的新题
- **单次运行**：230 条各跑 1 次，稳定性 pass@n/pass^n 与答案一致性**未测**；报告写成「未测（单次运行）」，不能用单次分数推断稳定性。
- **成本口径**：报告中的平均 token 只按当前/末轮问题与答案字数粗估（多轮不含此前轮次、检索上下文和全部模型调用），不是 API 账单；若 E6 只做单次运行且沿用粗估 token，就不能据此得出成本—效果结论，只能作相对比较。
- 34 题的 A/B 只测召回，且样本量小 —— 它回答「混合检索有没有用」，不回答「系统准不准」
- 单机 SQLite，没有并发压测；多 worker 下会话绑定仍在进程内存里（代码注释里写明了）
- BM25 用 bi-gram 切词（不依赖 jieba），中文长词召回略弱于分词方案
- 精排依赖 DashScope，离线环境会退化成「只用 RRF 排序」

## 文档地图

| 文档 | 内容 |
|---|---|
| [docs/deployment.md](docs/deployment.md) | 上生产必改的四个开关、扩容路径、优雅停机、建库异步、模型账本、排查接口 |
| [docs/agent-design.md](docs/agent-design.md) | 十个绕不开的设计问题：ReAct/Plan、Agent/Workflow、工具失败、多 Agent、MCP 与 Function Calling、记忆、召回、MCP/SKILL、评估、上下文 |
| [docs/eval-framework.md](docs/eval-framework.md) | 七维评测的口径与局限，以及「表面对」为什么会骗人 |
| [docs/observability.md](docs/observability.md) | 三种观测手段怎么分工、span 树长什么样、OpenInference 字段怎么映射、隐私边界 |
| [docs/data-and-storage.md](docs/data-and-storage.md) | 四个判断：要不要加 Redis、要不要换 Milvus、要不要做后置覆盖、要不要单独清洗（含 68 万字压测数据） |
| [eval/README.md](eval/README.md) | 评测框架怎么跑、用例怎么写 |
| [CONTRIBUTING.md](CONTRIBUTING.md) | 分支模型、提交规范、本地检查与发布流程 |
| [SECURITY.md](SECURITY.md) | 漏洞报告入口（私密）、密钥与依赖安全边界 |
| [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) | 社区行为准则（Contributor Covenant 2.1） |
| [CHANGELOG.md](CHANGELOG.md) | 每个版本改了什么、数字怎么变 |
| [samples/README.md](samples/README.md) | 7 份样例语料各自验证什么、怎么重新生成 |

## 参与

- **维护者**：王玉超（[@wangyuchao-dev](https://github.com/wangyuchao-dev)）
- 遇到问题先看 [SUPPORT.md](SUPPORT.md)：安装/部署、评测、Bug、安全各有入口
- 发现 bug 或有改进想法：提 [Issue](https://github.com/wangyuchao-dev/lode/issues)，模板会问你要复现步骤
- 改代码：看 [CONTRIBUTING.md](CONTRIBUTING.md)，分支模型、提交规范、检查命令都在里面；提交 PR 即表示同意遵守 [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)
- 安全问题：按 [SECURITY.md](SECURITY.md) 私下报告，不要开公开 issue

## 许可

[MIT](LICENSE)。样例语料是虚构的制度文档，不含真实企业数据。

引用信息见 [CITATION.cff](CITATION.cff)，GitHub 仓库页的「Cite this repository」会直接读取它。

