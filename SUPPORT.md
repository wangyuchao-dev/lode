# 获取帮助

感谢使用矿脉（lode）。按问题类型，走下面的入口最快：

| 问题类型 | 先看这里 |
|---|---|
| 安装、启动、配置 | [README 快速开始](README.md#快速开始)、[docs/deployment.md](docs/deployment.md) |
| 评测怎么跑 / 用例怎么写 | [eval/README.md](eval/README.md)、[docs/eval-framework.md](docs/eval-framework.md) |
| 功能异常 / 结果不对 | 开一个 [Bug Issue](https://github.com/wangyuchao-dev/lode/issues/new/choose)（附版本、复现步骤、已脱敏日志） |
| 功能建议 | 开一个 [Feature Issue](https://github.com/wangyuchao-dev/lode/issues/new/choose) |
| 安全漏洞 | 按 [SECURITY.md](SECURITY.md) 私密报告，**不要开公开 issue** |

**维护者**：王玉超（[@wangyuchao-dev](https://github.com/wangyuchao-dev)）。
这是一个人维护的开源项目，响应目标为 72 小时内（安全漏洞优先）。

提交 issue 前请先确认：

- 已跑过 `scripts/check.ps1`（或 `pytest -q`）
- 未在 issue 中粘贴 API Key、`.env` 内容、内网地址或真实业务文档
