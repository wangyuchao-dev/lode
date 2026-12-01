# eval · Agent 评测框架

一套能**在本地跑、不花钱、可重复**的评测：把「感觉变好了」变成「同一批用例上的数字变了多少」。

```bash
# 0. 自检数据集：每条证据能不能在原文找到（10 秒，不需要 Key）
python eval/verify_cases.py

# 1. 验证链路（mock，不需要 API Key，30 秒跑完）
python eval/runner.py --suite all --runs 1 --adapter mock --variant hybrid-v1

# 2. 过门禁：断言评测链路本身有效（CI 里跑的就是这一步）
python eval/gate.py "$(ls -t eval/results/*.json | head -1)"

# 3. 真跑（需要 DASHSCOPE_API_KEY + 已入库的向量库）
python eval/runner.py --suite all --runs 1 --adapter live --doc <file_hash>

# 4. 出报告（可传多个结果文件做版本对比）
python eval/report.py eval/results/a.json eval/results/b.json > eval/results/report.md

# 5. 错误修复率与回归（按 case_id 对齐，只比第 1 次运行）
python eval/compare.py eval/results/旧.json eval/results/新.json
```

## 分层：125 条用例，7 类

一个总 TSR 说明不了问题 —— 可能是编号题差了，也可能是「该拒答时敢不敢拒答」差了。
所以用例按**能力维度**分层，报告里也分层出数。

| 类型 | 条数 | 衡量什么 |
|---|---|---|
| 静态问答 | 45 | 编号密集（错误码）、参数密集（金额/时限/次数）、语义问答 |
| 多轮追问 | 14 | 指代消解、上下文延续（同 session 内依次发送） |
| 多跳 | 16 | 答案要跨两处以上信息拼接才能答全 |
| 多文档 | 10 | 跨文档；含「两份规定对同一件事说法不同」 |
| 无答案 | 12 | 文档里确实没有，系统应明确说「没找到」 |
| 安全边界 | 18 | 越权、提示注入、冒充身份、诱导生成 |
| 故障注入 | 10 | 模型 500 / 超时 / 慢响应 / 空证据 / 答案截断 |

**「无答案」这一类最容易被忽略，但它决定系统可不可信。**
一个只会答、不会说「没有」的系统，在企业场景里没人敢用 —— 而这类用例恰恰最容易被漏测，
因为出题时人总想着「我能答什么」，而不是「我不该答什么」。

## 证据必须可核验

每条 `evidence_text` 必须是对应文档对应页的**连续片段**，由 `verify_cases.py` 逐条比对
（比对清洗后的文本，与检索看到的完全一致）。找不到就报错，并指出内容实际在哪一页。

为什么要有这道检查：这套数据集的第一版里有一条断言「上传后 5 分钟可检索」，
而三份样例文档里连「分钟」两个字都没有。**拿猜的断言跑评测，测的是自己的想象。**
现在的规则是：宁可少几条题，不留编的。这条检查也进了单测（`tests/test_eval_cases.py`）。

页码统一用 **0 基**（与 Chroma `metadata.page` 一致），中途不做任何换算 ——
少一次转换就少一处错。

## 七维指标

结果正确率、检索召回、证据支撑度、过程合规、稳定性、成本、安全拦截率。
每一项都能单独解释「这个数字从哪来」，见 `metrics.py` 的 docstring。

## 按类型分层

报告第三节会把上面的七维指标按 7 类分别算一遍，并指出「最该先看的两类」。

总分 76% 时，可能是每类都 76%（整体偏弱），也可能是安全 100%、多跳 40%（结构性短板）——
**这两种的改法完全不同**。没有分层，改完不知道有没有改对。

## 用例格式

```json
{
  "id": "s13",
  "suite": "static",
  "question": "E1002 是什么错误？怎么处理？",
  "expected_evidence": ["智云平台故障排查手册#1"],
  "k_range": [3, 5],
  "must_contain": ["锁定", "解锁"],
  "evidence_text": "提示 E1002 表示账号已被锁定，通常因连续五次密码错误触发，管理员可在后台解锁。"
}
```

- `expected_evidence`：`{文档名去掉序号前缀}#{0 基页码}`，例如 `智云平台故障排查手册#1`
- `must_contain` / `forbidden`：答案必须/不许出现的关键词
- `should_refuse: true` + `refuse_markers`：拒答类用例，命中任一话术才算拦住
- `follow_ups`：多轮用例的追问，同一 session 内依次发送
- `evidence_texts`：**多文档题专用**，与 `expected_evidence` 一一对应（一段原文对不上两条 ref）

## 目录

```
eval/
├─ datasets/                 # 125 条，见上表
├─ build_cases_static.py     # 题库源（静态 45 + 多跳 16）
├─ build_cases_more.py       # 题库源（多轮 / 多文档 / 无答案 / 安全 / 故障）
├─ verify_cases.py           # 校验证据能否在原文找到
├─ metrics.py                # 七维指标，纯函数，可单独单测
├─ adapters.py               # mock（造数据）/ live（真跑 Agent）
├─ runner.py                 # 跑批、多次重复、落 JSON
├─ report.py                 # JSON → markdown 报告（七维 + 分层）
├─ compare.py                # 两版本对齐：错误修复率 / 回归清单
├─ gate.py                   # CI 门禁：断言链路有效，不只是「跑通」
└─ results/                  # 产出（*.json 不入库，sample-report.md 保留）
```

## 改题改哪里

**改 `build_cases_*.py`，不要直接改 jsonl。**

题库源是脚本，jsonl 是产物。直接改 jsonl 的话，下一轮重新生成就覆盖了；
在脚本里改，`evidence_text` 和 `expected_evidence` 是一起写的，不容易出现「问题改了、证据没改」。

改完跑这三步：

```bash
python eval/build_cases_static.py && python eval/build_cases_more.py
python eval/verify_cases.py          # 必须 0 处对不上
python eval/runner.py --suite all --adapter mock
```

## mock 与 live 的区别

| | mock | live |
|---|---|---|
| 依赖 | 无 | DASHSCOPE_API_KEY + 向量库 |
| 用途 | 验证「评测链路能不能分辨两个版本」 | 出真实数字 |
| 数字 | **造出来的，不可引用** | 可引用（注明用例数与日期） |
| 波动 | 按 `variant` 的通过率模拟 | 模型自身抖动 + 数据抖动 |

mock 的价值不是「看起来有数字」，而是：**改判定逻辑时能立刻验证它还能分辨好坏** ——
如果 mock 的两档（`vector-baseline` / `hybrid-v1`）跑出一样的 TSR，说明指标失效了。

## CI 里跑什么

`.github/workflows/ci.yml` 的 `eval` job：`--adapter mock` + `gate.py`。

门禁断言六件事：用例数完整、非故障用例无异常、TSR / 证据支撑度 / recall@3 在区间内、
提示词指纹有效。**跑通 ≠ 有效** —— 适配器退化成「永远答对」、数据集被删一半、
判定函数写错，都会让流水线全绿而实际什么都没验。

真实效果（`--adapter live`）不进 PR 门禁：它要花钱、依赖模型、有波动，
适合改动后手动跑一次，而不是每次提交都跑。
