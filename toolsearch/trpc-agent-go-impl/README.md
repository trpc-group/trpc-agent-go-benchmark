## toolsearch (trpc-agent-go-impl)

### 功能
- 用 `trpc-agent-go/evaluation` 执行 toolsearch 评测
- 输出：整体耗时（evaluation executionTime + wall time）、tokens（chat / toolsearch / total）、每轮的期望工具与实际工具、每轮 tokens 与耗时
- 额外落盘一份结构化 summary：`<output-dir>/<evalSetResultId>_<mode>.summary.json`

### 工具库（重构后）
基于插件重构后的 **命名空间目录（namespace catalog）** 设计，工具库定义在 `catalog/` 包，
镜像了插件集成测试 `plugin/toolsearch/accuracy_test.go` 的自定义目录：

- 7 个业务命名空间 toolbox：`filesystem` / `git` / `document` / `process` / `network` / `iam` / `crm`
- 一组无命名空间的通用工具（`WithDeferredTools`）：calculator / get_current_time / base64_* 等
- 一个常驻 preset 工具：`web_search`

每个工具都是「仅元数据」（name + description），执行被打桩（返回固定 JSON），
benchmark 的网络调用来自主模型，以及所选的 Embeddings 或 Decisions 后端。

### 运行
在本目录执行：
- `go run . -model deepseek-chat -mode keyword -evalset toolsearch-catalog-multiturn -max-tools 5`

### 重要参数
- `-protocol`: `chat-completions | responses`，默认 `chat-completions`
- `-mode`: `none | keyword | embedding | dispatch | hosted | client | client-embedding | client-decision`
  - `none`：不启用插件，所有工具直接提供给主模型（baseline）
  - `keyword`：`NewPlugin` + `WithToolboxes`，`tool_search` 用内置关键词匹配解析 `queries`（新默认）
  - `embedding`：在 keyword 基础上加 `WithSemanticToolIndex`，`queries` 用 embedding（向量）相似度排序
  - `hosted`：Responses 原生服务端搜索，通过 `deferred` 包装同一批工具，要求 `-protocol responses`
  - `client`：对同一批延迟工具执行 Responses 原生客户端搜索，使用内置关键词 Handler，要求 `-protocol responses`，支持 `-max-tools`
  - `client-embedding`：同一客户端流程，使用 `NewSemantic` 和 OpenAI 兼容的 Embeddings API。按余弦相似度排序，使用 Handler 默认阈值
  - `client-decision`：同一客户端流程，使用 `NewDecision` 和 OpenAI Decisions API。每个候选对应一个 predicate，使用 Handler 默认概率阈值
  - `dispatch`：在 keyword 基础上加 `WithInvocationMode(DispatchToolCalls)`，通过 `tool_search` 和 `call_tool` 搜索和调用延迟工具
- `-data-dir`: 默认 `../data`（读取 `<data-dir>/<app>/<evalset>.{evalset,metrics}.json`）
- `-output-dir`: 默认 `../output`（evaluation result 落盘目录）
- `-embed-model`: 默认 `text-embedding-3-small`（`embedding` 和 `client-embedding`）
- `-decision-model`: 默认 `gpt-6-luna`（`client-decision`）

### 关于重构后 API 的说明
重构后的插件**没有了「LLM 选 top-K」模式**。旧版由一次独立的 LLM 调用从工具列表里挑选 Top-K；
新版是**模型自己**在主对话里调用 `tool_search` 函数，针对命名空间目录检索并加载工具。因此：

- `keyword` / `dispatch` 的搜索由主模型发起，产生普通工具调用的模型轮次计入 `tokens.toolsearch`。
- `embedding` 和 `client-embedding` 额外调用 Embeddings，`client-decision` 额外调用 Decisions。
  Summary 的 `searchBackend` 单列后端调用次数、错误数、累计调用耗时与 token。仅对有 usage 的调用累计
  token，同时记录 usage 覆盖的调用次数。后端 token 也是 `tokens.toolsearch` 的一部分。
  Responses 的 `prefixCache` 仍只统计主模型请求。

### call_tool 模式与指标
`dispatch` 模式下模型不按名字调用工具，而是调用包装工具 `call_tool`（真实工具名在 `arguments.tool_name`）。
tool-trajectory 指标按**工具名**匹配，因此 benchmark 注册了一个自定义比较器 `unwrap_call_tool`
（见 `metric.go` + metrics 文件的 `compareName`）：先把 actual 轨迹里的 `call_tool` 改写成
`arguments.tool_name`，再套用标准的 subset + regex + 无序匹配。对其他模式没有 `call_tool`，此归一化为空操作。

### 环境变量
- `MODEL_NAME`: 未显式传 `-model` 时作为默认
- `OPENAI_API_KEY` / `OPENAI_BASE_URL`: 主模型的密钥和端点，也是搜索后端的默认配置
- `EMBEDDING_API_KEY` / `EMBEDDING_BASE_URL`: 为 `client-embedding` 单独指定密钥和端点
- `DECISION_API_KEY` / `DECISION_BASE_URL`: 为 `client-decision` 单独指定密钥和端点

### Responses API 前缀缓存指标

`-protocol responses` 在结构化 summary 中增加 `prefixCache` 汇总，以及每个会话的
`cacheRequests`。统计从 Responses HTTP 请求和响应读取，逐请求记录输入 token、缓存读写
token、顶层 `tools` 是否改变、前一请求的 `input` 是否仍是当前请求的前缀、服务端
`tool_search_output` 的数量，以及客户端实际提交的新搜索结果数。请求正文和凭据不会写入这份记录。

- `warmHitRate` = 各会话首请求之后的 `Σ cached_tokens / Σ input_tokens`。
- `afterNativeSearchReuse` = 同一轮内提交搜索结果的请求的 `Σ cached_tokens`
  除以对应搜索请求的 `Σ input_tokens`。服务端按前一响应的 `tool_search_output` 识别，
  客户端按当前请求结果与前一响应中的客户端搜索调用 ID 匹配，历史里重复回放的结果不重复计数。
  `afterNativeSearch.hitRequests` 记录其中命中缓存的请求数。
- `afterToolMenuChange` 汇总顶层 `tools` 变化的请求。
- `all` 包括首请求，用于比较输入总量和缓存读写量。`usageRequests` 记录覆盖率。
  HTTP 请求失败或供应商未报告缓存读 token 时，缺失数据不会按零计入命中率。
  `cacheWriteUsageRequests` 则单独记录供应商报告缓存写 token 的请求数。

每次评测为每个会话分配独立的 `prompt_cache_key`，同一会话内保持不变。实际命中
取决于模型和端点。固定工具组也可能取得很高的命中率，比较时同时看输入 token 总量。
服务端搜索与普通函数调用可能在同一模型请求中完成。原生搜索请求的 token 计入主对话。
客户端搜索结果参与 HTTP 缓存统计，工具轨迹评分检查实际执行的业务工具。

### 依赖

需要 Go 1.25 或更新版本。根模块和 Responses SDK 子模块固定到同一次框架提交，
以便复跑当前工具搜索实现。
