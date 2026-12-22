## ToolSearch Benchmark

该 benchmark 位于 `toolsearch`，用于评测 `trpc-agent-go/plugin/toolsearch` 和 Responses API
的原生工具搜索。它：

- 评估集为**多个 EvalCase 的多轮会话**（每个 case 一个 session，每行一轮）；用户输入写在
  `data/<app>/<evalset>.evalset.json` 的 `conversation` 里
- 使用 `trpc-agent-go/evaluation` 执行评估，指标为 `tool_trajectory_avg_score`（阈值 1，regex + subset）
- 输出 tokens 使用量（区分主对话 chat vs tool-search 阶段）与运行耗时（整体 + 每轮）

### 工具库
镜像插件集成测试 `plugin/toolsearch/accuracy_test.go` 的自定义目录：7 个业务命名空间
（`filesystem` / `git` / `document` / `process` / `network` / `iam` / `crm`）+ 一组无命名空间通用工具 +
一个 preset（`web_search`）。全部为「仅元数据」的打桩工具，详见 `trpc-agent-go-impl/catalog`。

### 检索模式
- `none`：不启用插件，所有工具直接给主模型（baseline）
- `keyword`：`tool_search` 用内置关键词匹配（新默认）
- `embedding`：`tool_search` 用 embedding 语义检索
- `dispatch`：模型通过 `tool_search` 和 `call_tool` 搜索和调用延迟工具
- `hosted`：使用 Responses API 的原生服务端 Tool Search（需指定 `-protocol responses`）
- `client`：使用 Responses API 的原生客户端 Tool Search，接入内置关键词 Handler（需指定 `-protocol responses`）

### 快速开始
评估资产（evalset/metrics）通常只需生成一次，仓库内已放在 `data/` 下；日常跑评估直接执行即可。

在 `toolsearch/trpc-agent-go-impl` 目录运行（四种模式各跑一次，产出可对比的 summary）：
- `go run . -model <MODEL_NAME> -mode none      -evalset toolsearch-catalog-multiturn -max-tools 5`
- `go run . -model <MODEL_NAME> -mode keyword   -evalset toolsearch-catalog-multiturn -max-tools 5`
- `go run . -model <MODEL_NAME> -mode embedding -evalset toolsearch-catalog-multiturn -max-tools 5`
- `go run . -model <MODEL_NAME> -mode dispatch  -evalset toolsearch-catalog-multiturn -max-tools 5`

### Responses API 的前缀缓存对照

用同一个 Responses 模型和 52 轮会话题集比较静态工具、插件搜索以及 Responses 原生搜索。
原生客户端搜索可分别用关键词（`client`）、向量（`client-embedding`）和 Decider（`client-decision`），
三种方式使用同一套延迟工具和结果上限。

```bash
# 在 toolsearch/trpc-agent-go-impl 中运行，先配置 OPENAI_API_KEY。
for mode in none keyword dispatch hosted client client-embedding client-decision; do
  go run . -protocol responses -model gpt-5.6-luna -mode "$mode" \
    -evalset toolsearch-catalog-multiturn -max-tools 3 -num-runs 1 \
    -embed-model text-embedding-3-small -decision-model gpt-6-luna \
    -output-dir "/tmp/toolsearch-prefix-cache/$mode"
done
```

主模型端点需要支持相应的 Tool Search 模式，并在 usage 中返回缓存 token。
如果搜索后端需要使用不同的密钥或端点，配置 `EMBEDDING_API_KEY` / `EMBEDDING_BASE_URL`
或 `DECISION_API_KEY` / `DECISION_BASE_URL`。
详见[实测结果](ResponsesPrefixCache.md)和[前缀缓存指标](trpc-agent-go-impl/README.md#responses-api-前缀缓存指标)。

### 输入与产物
- 评估输入：`data/<app>/<evalset>.evalset.json`（用户输入在 evalset 内的 `conversation` 里）
- 产物：
  - `data/<app>/<evalset>.evalset.json`
  - `data/<app>/<evalset>.metrics.json`
  - `output/<app>_*_*.evalset_result.json`
  - `output/<evalSetResultId>_<mode>.summary.json`（本次运行的结构化 summary）

更详细参数说明见 `trpc-agent-go-impl/README.md`。
