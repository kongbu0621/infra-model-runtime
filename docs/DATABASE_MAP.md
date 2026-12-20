# 从数据库看知识库：谁管理、谁使用、保存什么

**以数据库或存储区为中心，沿连线看相关仓库。** 本图覆盖 7 个 Public 组件与 2 个 Private 仓库，包含 D1～D7 七组存储角色、25 条用途连线；不是七个必须新建的数据库实例，也不是安装或部署清单。

[![数据库与存储到九个仓库的关系图](diagrams/knowledge-database-map.svg)](https://github.com/kongbu0621/infra-model-runtime/raw/5e9a05d62b1a11f276df93ac182231a439b26557/docs/diagrams/knowledge-database-map.png)

[打开高清原图，点击放大](https://github.com/kongbu0621/infra-model-runtime/raw/5e9a05d62b1a11f276df93ac182231a439b26557/docs/diagrams/knowledge-database-map.png) · [SVG](diagrams/knowledge-database-map.svg) · [Mermaid 图源](diagrams/knowledge-database-map.mmd) · [生成说明](diagrams/KNOWLEDGE_DIAGRAMS.md#database-map)

图中从存储展开参与者，**箭头不表示数据流向或可以直接连接数据库**。实线表示组件管理所属记录的规则及写入；虚线表示通过管理者接口、宿主端口使用数据，或交回结果由宿主保存。图中的计划和可选标注保留制图时点，当前组件范围见[版本说明](ARCHITECTURE_MAPS.md)。公共组件可以供其他宿主复用。

- **D1 共库、分记录归属：** 工作台与 Runtime 按既有同库事务合同协作；语义组件计划经宿主适配落库。共享连接不允许任意跨组件改表。
- **D2 按内容版本关联：** Ledger 保存准确字节，业务状态留在相应状态库；一个逻辑 D2 可以对应不同宿主绑定的物理实例。
- **D3 是文件，D7 是派生结构：** 经验 Git/文件不是 SQLite；索引可在保留准确来源和构建配置后重建，不能替代权威内容及业务记录。
- **D4/D5/D6 各管状态：** K、P、Local Hand 各自负责知识、生产、执行事实，按需通过接口组合。Wiki 没有独立数据库。

<a id="database-usage-tables"></a>

## 每组存储的一对多说明

一张表对应一个存储中心，一行对应图中的一条连线。每行同时说明记录内容和访问方式，避免把“通过接口引用”理解成“直接改别人数据库”。Wiki 和语义组件已有基础合同，新增检索与业务适配仍须分项验收。已有接口不等于本工作区已经安装和接通全部流程。

[D1 宿主协调 SQLite](#d1) · [D2 Ledger 内容 SQLite](#d2) · [D3 经验 Git 与文件](#d3) · [D4 K 知识状态库](#d4) · [D5 P 生产状态库](#d5) · [D6 Local Hand 执行存储](#d6) · [D7 派生检索索引](#d7)

<a id="d1"></a>

### D1：宿主协调 SQLite

工作台与 Runtime 在现有合同下协作；新增语义记录计划复用宿主存储适配。Wiki 返回的候选关联也由宿主保存。共享数据库保留各组件的记录所有权和接口边界。

**调用列表只有一条，预算为什么计了三次？** 例如，R3 通过 [`ClosedHistory`](R3_CLOSED_HISTORY.md) 接续两次已发放、已结清的旧调用，随后在同一库中登记并发放一次新调用。`budget().issued_calls` 为 3，Runtime 的 `list_calls` 只列出新调用。Runtime 接收封存来源摘要、累计用量和容量占用，宿主保留逐笔旧记录。工作台可按读权合并展示新旧记录。

- **查列表。** [`list_calls(namespace, after=None, limit=32)`](../src/infra_model_runtime/model.py) 按单个命名空间内的 `request_id` 升序分页，预算覆盖全库。将本页最后一个编号作为 `after`，下一页只取比它大的编号。翻页期间若有新请求排在游标之前，后续页会漏掉它。页内任一条被拒读时，整次查询失败，不能按空页处理。
- **查首答。** 列表中的每一项都是 `CallState`。已发放的请求在捕获响应前和捕获后尚未结算时，列表记录可能完全相同。用原 `namespace` 和 `request_id` 查 [`status`](../README.md#切换模型后如何核对首答) 的 `response_captured`。对于封存旧调用，Runtime 可能报 `NOT_FOUND`，仍须到宿主的历史入口核对。

**执行名额空闲，为什么登记新请求仍报 `LIMIT`？** 假设 `max_queued=1`，库里只有一条已过绝对截止时间的请求。只要 `call.issued` 和 `call.cancelled` 都为假，它仍占着唯一的排队位置。此时 `budget().execution_occupied` 为 0，在另一个命名空间用 [`submit`](../src/infra_model_runtime/model.py) 登记新请求也会报 `LIMIT`。重开库和 `recover` 都不会自动取消原请求。

- **先核对截止时间。** 发放事务提交前报 `EXPIRED`，可能只是本次 `run` 的等待时间已用完。原请求仍在期限内、未发放且未取消时，可用原编号再次执行 `run`，重新检查[发放条件](R2_CONTRACT.md#状态预算与恢复)。已发放的请求不会重发。即使后来确认 `not_sent`，`budget().issued_calls` 仍计一次发放。
- **再核对登记容量。** 取消未发放的请求会腾出排队位置。原记录仍计入 `max_requests`，输入、请求体和为响应预留的 256 KiB 仍计入 [`max_payload_bytes`](R2_CONTRACT.md#内容与容量)。R3 接续[封存历史](R3_CLOSED_HISTORY.md)时，这两项还要分别加上旧账的 `request_count` 和 `payload_reserved`。

**怎样核对本地结算后的用量？** 先确认 `call.observation_revision` 大于 0。下面假设一次 Chat 调用预留 32 个输出 token，已完整捕获 HTTP 200，除列出的变化外，响应和输出均合格。

- **缺少用量。** `usage_status` 为 `missing`，`call.output_units` 为空。调用已终结并释放执行名额，可按读权交付原文。用量尚未定案，`call.output_reserved` 仍为 32。
- **报告输出 32，缺少响应 `id`。** 用量字段一致，`usage_status` 为 `known`，预留归零。但 `call.terminal` 和 `call.usage_final` 都为假，调用仍占用执行名额。
- **报告输出 25，总数与输入加输出不符。** `usage_status` 为 `invalid`。调用已终结，按下界计入 25，保留 7，用量尚未定案。
- **报告输出 33，用量字段一致。** `usage_status` 为 `known`，调用已终结，用量定案。全额计入 33，预留归零。

后两例都报 `USAGE_CONTRACT_VIOLATION`。`read_result` 无可交付结果，具备读权时仍可用 `read_payload` 核对响应字节。即使执行名额已释放，`budget().quarantined` 仍会阻止本库发放新调用。见[回包分类](../src/infra_model_runtime/model.py)、[用量及隔离测试](../tests/test_r2_model.py)和[预算结算](../src/infra_model_runtime/runtime.py)。

**取消回执丢失后，怎样核对原调用？** R2 和 R3 都按 `namespace` 和 `request_id` 定位调用。只想查看进度时，用 `status(namespace, request_id)` 查 `call.cancelled`。它能说明本地是否已取消，但无法区分是哪次取消生效。

- **登记回执。** 切换默认模型或取消后，用 `submit` 重放完全相同的 `Generation` 仍会返回原登记回执。同一调用若改用另一个合法的截止时间，或只调换 `allowed_profiles` 的顺序，都会报 `CONFLICT`。
- **管理回执。** 假设批准模型时用了编号 `shared`，随后执行 `cancel("ns", "k", "shared")`。此时 [`control_status("shared")`](../src/infra_model_runtime/model.py) 仍返回那次批准的回执。若该编号只用于取消，查询管理回执会报 `NOT_FOUND`。
- **取消回执。** 若仍要完成取消，按原样重放 [`cancel("ns", "k", "shared")`](../src/infra_model_runtime/runtime.py)。这是写操作。原事务已提交时返回原回执，未提交时本次可能首次写入。核对 `operation` 为 `cancel` 且 `identity` 为 `("ns", "k", "shared")`。每次调用最多记录 8 个不同的取消编号，满额后仍可重放已有编号。

**撤销批准的回执丢失后，能直接重试吗？** 先用原管理编号查 [`control_status`](R2_CONTRACT.md#操作与约束)，与原命令核对。批准和撤销的回执中，`operation` 都是 `application`，`revision` 都是 1。仅凭这两个字段无法判断哪次批准仍有效。

假设 `revoke("withdraw", "local")` 报错且 `commit_state` 为 `unknown`，随后有人重新批准了 `local`。若原撤销已提交，原样重放只返回原回执。若 `control_status("withdraw")` 报 `NOT_FOUND`，重试可能首次执行撤销，使新批准失效。只想查记录时不要调用 `revoke`。

**撤销批准后，原请求还会发送吗？** 撤销批准不会取消原调用。假设其他发放条件都满足，先看撤销生效时发放事务是否已经提交。

- **先撤销。** 排队请求的 `run` 会报 `DENIED`。用新编号重新批准同一目标后，原请求仍绑定旧批准，[`run` 会报 `STALE`](../tests/test_r2_model.py)。
- **先发放。** 即使撤销发生在 HTTP 请求发出之前，原执行者仍可能发送一次。按原调用编号核对 `send_state` 和[结算记录](R2_CONTROL_REVIEW.md)。尚未捕获响应时，不能推断请求没有发出。

**取消后仍要查发放和结算记录。** `call.cancelled` 为真时，再查 `call.issued`。发放前取消会阻止发送。发放后取消不能证明远端已停，也不会释放未决占用。原调用尚无成功结果时，R3 的 `read_result` 报 `UNAVAILABLE`。已有成功结果时，当前读取报 `CANCELLED`，具备读权且副本完好时仍可用 `read_result(..., history=True)` 核对原文。见[取消与重复运行](R3_HOSTED_CONTRACT.md#取消与重复运行)。

对应图中 **4 条连线**：

| 相关仓库（类型） | 与这组存储的关系 | 管理、保存或使用什么 | 访问方式与边界 |
| --- | --- | --- | --- |
| [knowledge-intake-workbench](https://github.com/kongbu0621/knowledge-intake-workbench)<br/>Private | **管理：业务、任务、修订与采用** | 管理材料登记、草稿与提案正文、修订、权限、任务、策略、审阅发布及采用记录。来源引用关联 D2 的材料版本。 | 宿主提供协调库路径和锁。应用通过受限事务端口操作声明范围内的业务记录，不直接改写 Runtime 表。 |
| [infra-model-runtime](https://github.com/kongbu0621/infra-model-runtime)<br/>Public | **管理：调用身份、状态、预算与恢复** | 管理原调用身份、状态、用量、预算占用/结算和恢复记录。 | R3 在 D1 暂存输入、协议请求体和捕获响应。D2 副本的写入与读回在事务外进行，D1 记录确认状态。 |
| [knowledge-semantics](https://github.com/kongbu0621/knowledge-semantics)<br/>Public | **计划管理：定义、关系、血缘记录** | 计划管理版本化定义、概念关系、证据关联与血缘记录，引用 D2 的准确材料。 | 关系持久化仍待实现。通过明确存储接口落到宿主库，首次写入同时交付格式、迁移和恢复合同。 |
| [llm-wiki-core](https://github.com/kongbu0621/llm-wiki-core)<br/>Public | **交回候选与引用映射** | Wiki 可返回绑定基础修订的候选，宿主记录任务、生成依据和修订关联。 | 不直接写 D1，也不拥有另一套稿件状态。需要上下文时经宿主获取获准输入。 |

<a id="d2"></a>

### D2：Ledger 内容 SQLite

Ledger 管理稳定内容身份、不可变版本、来源引用和操作回执。其他组件使用 Ledger 接口、宿主内容端口或准确版本引用。图中一个 D2 不表示所有应用和机器都访问同一个数据库文件。

**保存草稿与发布文档分两步核对。** 工作台保存研究草稿、人工修订和更新提案时，把正文与对应回执写入 D1。D2 中的原始模型回复可能包含这些文字，但不能据此认定已保存草稿。以 Ledger 为发布目标时，工作台在 D1 登记发布计划，执行发布时才把指定修订及审阅记录组成的文档写入 D2。图中工作台与 D2 相连的“稿件”指这类发布内容。

**回执丢失后，先核对 D1 是否已确认响应副本。** 假设 D2 已写入完整响应，用 `status` 查到 `code` 为 `OK`、`call.observation_revision` 为 0。若 D1 的 `content-confirm` 事务报 `commit_state=unknown`，提交和回滚都有可能。具备读权时，用原调用身份查 R3 的 `read_payload(..., "response")`。

- 报 `CONTENT_PENDING` 时，D1 尚未确认。即使 D2 已写入，也要沿原内容身份读回确认。
- 读到原始字节时，D1 已确认。结算提交前，`read_result(..., history=True)` 仍报 `UNAVAILABLE`。

两种情况都可用 `recover` 核对响应并接续结算。见[确认事务提交前后测试](../tests/test_r3_confirmation_commit.py)和[内容写入后丢回执测试](../tests/test_r3_tool_delivery.py)。

**结算成功后还要核对三份副本。** 在三份外部副本中，R3 的 [`recover`](../src/infra_model_runtime/hosted.py) 只核对响应。`read_result` 交付前还会依次读回 `input`、`wire` 和 `response`，历史读取也一样。例如，已确认的请求体副本丢失而响应仍完好时，结算可以成功，读取结果却会报 `INTEGRITY_FAILURE`。若已确认的响应副本丢失或内容不符，[`recover` 也会报 `INTEGRITY_FAILURE`](../tests/test_r3_hosted.py)。保留现场核查，禁止用暂存内容重建已确认的副本或另发请求。

**相同的响应字节也可能对应不同的捕获状态。** 例如，完整响应体恰好为 256 KiB。若服务在末尾多返回一个空格，当前[传输实现](../src/infra_model_runtime/transport.py)只保留前 256 KiB。两份副本的长度和内容摘要相同，后一份的 `capture_complete` 为假。即使这些字节能解析成合法 JSON，也不能据此交付首答。

对应图中 **8 条连线**：

| 相关仓库（类型） | 与这组存储的关系 | 管理、保存或使用什么 | 访问方式与边界 |
| --- | --- | --- | --- |
| [infra-artifact-ledger](https://github.com/kongbu0621/infra-artifact-ledger)<br/>Public | **管理：内容身份、版本、字节与回执** | 在内容库保存元数据、准确字节、来源引用与读写回执，提供 create/append/read 等内容操作。 | 当前公共 SQLite 实现用 payloads BLOB 保存内容。保存成功确认内容事实，不决定稿件发布或知识生效。 |
| [knowledge-intake-workbench](https://github.com/kongbu0621/knowledge-intake-workbench)<br/>Private | **接口读写：材料、模型内容与稿件** | 按准确版本保存或读回原材料、模型调用内容及发布到 Ledger 的文档。 | 工作台在 D1 记录发布进度，单独保存草稿不会在 D2 创建发布版本。 |
| [infra-model-runtime](https://github.com/kongbu0621/infra-model-runtime)<br/>Public | **端口读写：准确请求与返回内容** | R3 发放前经宿主端口确认输入和协议请求体，捕获后另行确认响应。 | 请求体存在不能证明已发送，响应存在不能证明已收全或已结算。沿[原调用](R3_HOSTED_CONTRACT.md#正常链及失败接续)核对 D1。 |
| [llm-wiki-core](https://github.com/kongbu0621/llm-wiki-core)<br/>Public | **交回带引用的候选** | 工作台按需把候选保存为 D1 中的草稿或提案。图中经宿主把摘要等内容交给 D2 的计划仍须另验。 | 没有独立正文库，不直接连 D2；候选的保存、采用和发布由宿主分别处理。 |
| [knowledge-semantics](https://github.com/kongbu0621/knowledge-semantics)<br/>Public | **核对证据与来源版本** | 宿主按权限独立读回原件，交给语义组件核对版本、全文摘要和摘录字节。 | 关系及血缘持久化计划由宿主适配 D1。引用 D2 不授予写库权限。 |
| [domain-operational-knowledge-core](https://github.com/kongbu0621/domain-operational-knowledge-core)<br/>Public | **接口读写：知识材料与准确版本** | 保存或读回正式知识所引用的材料和内容，K 的审查、有效性及采用记录引用准确版本。 | 使用 K 配置绑定的 Ledger 实例；生命周期状态属于 D4，不由 Ledger 判定。 |
| [control-production-plane](https://github.com/kongbu0621/control-production-plane)<br/>Public | **接口读写：成果归档与版本读回** | 通过已有适配归档成果，并按指定版本读回；生产运行与验收记录引用这些内容。 | 使用 P 配置绑定的 Ledger；验收事实属于 D5，归档成功不等于成果验收通过。 |
| [infra-local-hand](https://github.com/kongbu0621/infra-local-hand)<br/>Public | **可选接口：封存结果与证据归档** | 按配置将已封存的结果和证据归档，并保留准确内容引用供调用方核对。 | Ledger 归档可选；机器任务状态和工作文件仍归 D6，不因归档而合并为一个库。 |

<a id="d3"></a>

### D3：经验 Git 与文件

经验正文以 Git、Markdown 和附件文件保存。工作台可以按配置导入指定版本；写回经验库须走明确的发布流程。Git 原文与 Ledger 导入快照通过来源版本关联。

对应图中 **2 条连线**：

| 相关仓库（类型） | 与这组存储的关系 | 管理、保存或使用什么 | 访问方式与边界 |
| --- | --- | --- | --- |
| [engineering-experience](https://github.com/kongbu0621/engineering-experience)<br/>Private | **管理：经验正文、案例与 Git 历史** | 维护成功和失败案例、适用条件、证据与正文修订，是这些经验源文件的维护方。 | 通过 Git/文件流程变更正文；经验收录不会自动完成 K 的正式知识准入。 |
| [knowledge-intake-workbench](https://github.com/kongbu0621/knowledge-intake-workbench)<br/>Private | **经流程：固定提交导入；批准后发布** | 选定 Git 提交、文件及摘要，导入获准材料到 D2，并在 D1 记录来源；批准发布时走原发布流程。 | 具体配置和接入需核对；导入不是同步覆盖，AI 生成或采用草稿不自动修改经验源文件。 |

<a id="d4"></a>

### D4：K 知识状态库

K 管理正式运行知识的生命周期。调用方通过 K 接口查询资格、提交候选、登记采用和反馈；准确内容保存在绑定的 Ledger，状态记录保存在 K 的库中。

对应图中 **3 条连线**：

| 相关仓库（类型） | 与这组存储的关系 | 管理、保存或使用什么 | 访问方式与边界 |
| --- | --- | --- | --- |
| [domain-operational-knowledge-core](https://github.com/kongbu0621/domain-operational-knowledge-core)<br/>Public | **管理：审查、有效性、使用与退役** | 维护候选、审查、正式版本、适用条件、采用/使用、反馈、修订与退役状态。 | K 决定状态是否合法变化；稿件已发布与知识已生效是不同事实。 |
| [control-production-plane](https://github.com/kongbu0621/control-production-plane)<br/>Public | **经 K：查询资格、采用与反馈** | 按生产任务查询知识，核对指定版本，登记采用并反馈结果；P 保存 K 返回的回执引用。 | 已有接口适配不等于新工作台流程已接通；P 不直接修改 knowledge.sqlite。 |
| [knowledge-intake-workbench](https://github.com/kongbu0621/knowledge-intake-workbench)<br/>Private | **计划经 K：递交候选、读取资格** | 业务确需正式知识时，通过 K 接口递交候选或使用已获准版本，并记录业务关联。 | 按需接入；普通阅读、编辑或草稿保存不以 K 为前置，工作台不能自行把 K 状态改成有效。 |

<a id="d5"></a>

### D5：P 生产状态库

P 管理生产目标及执行协调过程。知识资格来自 K，机器执行事实来自 Local Hand，准确成果来自 Ledger；P 在自己的状态库中关联这些结果并记录生产验收。

对应图中 **2 条连线**：

| 相关仓库（类型） | 与这组存储的关系 | 管理、保存或使用什么 | 访问方式与边界 |
| --- | --- | --- | --- |
| [control-production-plane](https://github.com/kongbu0621/control-production-plane)<br/>Public | **管理：运行、尝试、验收与接续** | 管理生产运行、修订、动作/尝试、候选成果、验收决定、事件和原请求回执。 | 使用自己的 runs.sqlite；通过原接口接续，不改写 K、Local Hand 或 Ledger 的内部事实。 |
| [knowledge-intake-workbench](https://github.com/kongbu0621/knowledge-intake-workbench)<br/>Private | **计划经 P：提交目标、查询生产结果** | 需要生产协调时提交获准目标、输入与条件，读取运行进度、成果引用和验收结果。 | 通过 P 接口使用；D1 可保留业务任务到 P 运行的关联，不复制一份独立可改的生产验收状态。 |

<a id="d6"></a>

### D6：Local Hand 执行存储

Local Hand 管理机器任务状态及执行产物。数据库记录和工作/证据文件需要一起理解；P 或业务宿主通过执行与查询接口获取结果。

对应图中 **3 条连线**：

| 相关仓库（类型） | 与这组存储的关系 | 管理、保存或使用什么 | 访问方式与边界 |
| --- | --- | --- | --- |
| [infra-local-hand](https://github.com/kongbu0621/infra-local-hand)<br/>Public | **管理：任务状态、工作文件与封存证据** | 管理获准任务、执行状态、结果、工作目录和证据封存，返回可核对的执行事实。 | jobs.sqlite 保存状态，文件保存执行产物；不会因机器成功退出就替 P 验收或替 K 宣告知识有效。 |
| [control-production-plane](https://github.com/kongbu0621/control-production-plane)<br/>Public | **经 Hand：委托、查询与提取证据** | 按任务委托执行，查询原任务状态并取得证据；在 D5 保存执行关联和验收记录。 | 已有公共接口适配；不直接写 jobs.sqlite，也不把 P 的验收决定当成机器执行记录。 |
| [knowledge-intake-workbench](https://github.com/kongbu0621/knowledge-intake-workbench)<br/>Private | **计划经 Hand：执行请求与结果查询** | 业务确需机器操作时可直接委托并查询结果；若通过 P 委托，则由 P 负责执行协调。 | 不能同时以两个新任务重复执行同一操作。工作台只保存业务关联，不绕过机器授权或改写执行库。 |

<a id="d7"></a>

### D7：派生检索索引

D7 是检索结构的逻辑角色，不代表必须新增一台数据库服务。它可保存 RAPTOR 分层索引、GraphRAG 图/向量投影等派生产物；源内容、定义和业务事实仍由原所有者管理。

对应图中 **3 条连线**：

| 相关仓库（类型） | 与这组存储的关系 | 管理、保存或使用什么 | 访问方式与边界 |
| --- | --- | --- | --- |
| [knowledge-intake-workbench](https://github.com/kongbu0621/knowledge-intake-workbench)<br/>Private | **计划管理：构建、查询、版本与重建** | 组织获准材料的索引构建、版本切换、查询和重建，记录来源版本、配置与完成进度。 | 具体实现可复用现有设施或按需增加后端。已有文字搜索不代表高级索引已实现；过期或不完整结果必须可识别。 |
| [knowledge-semantics](https://github.com/kongbu0621/knowledge-semantics)<br/>Public | **计划支撑：关系投影、血缘与查询** | 提供关系和来源映射，支持查询适配及变更影响判断，帮助索引找到应更新的部分。 | 权威定义/关系归 D1，准确内容归 D2；派生投影不能成为另一个可独立修改的事实来源。 |
| [llm-wiki-core](https://github.com/kongbu0621/llm-wiki-core)<br/>Public | **计划消费：宿主提供的检索证据** | 消费宿主提供的有界检索结果，生成有引用的摘要或综合候选；来源要能回到准确内容。 | 不直接打开索引数据库；宿主核对当前权限及来源版本，Wiki 不把索引命中自动当作充分证据。 |

**Graphiti 时态后端单独评估。** 尚未选定物理引擎及记录归属，不能把完整时态事实都塞进“可删除重建的 D7 缓存”。若引入需要独立持久化的时态后端，应先明确它与 D1 定义/血缘、D2 来源内容的事实归属、同步、撤销、迁移和恢复合同，再更新本图；目前不凭图新增部署。

## 同一份材料怎样跨存储关联

| 发生什么 | 保存位置及负责人 | 保留什么关联 |
| --- | --- | --- |
| 经验正文产生新修订 | 经验库维护 D3 Git/文件 | 固定 Git 提交、文件路径和摘要 |
| 工作台导入获准版本 | 经 Ledger 保存 D2；工作台在 D1 登记材料 | D1 材料记录引用 D2 的准确内容版本及 D3 来源 |
| 整理并读回候选 | Runtime 在 D1 记录调用和预算，宿主经 D2 核对调用内容，用 Wiki 重放原回复 | 原任务、原调用身份、材料版本、生成依据及按需绑定的定义版本 |
| 保存草稿或提案 | 工作台在 D1 保存正文、引用与修订或提案记录 | 绑定原材料版本和出处。更新提案还记录[生成时选定的基础修订和登记时的当前修订](TECHNICAL_ROADMAP.md#draft-revisions) |
| 审阅后发布到 Ledger | 工作台在 D1 记录发布状态，经 Ledger 将发布文档写入 D2 | 指定修订、审阅记录和发布内容版本可相互核对 |
| 按需生成检索索引 | 工作台通过索引适配管理 D7 | 来源内容版本、定义版本、索引配置和构建版本；过期投影不伪装成最新 |
| 按需用于正式知识与生产 | K 管 D4、P 管 D5、Hand 管 D6，各自调用 Ledger | 知识版本、生产运行、机器任务及成果版本分别关联；执行成功不自动等于验收或知识生效 |

同一个业务对象可以在多处有相关记录；**同一事实仍由一个组件负责修改**。Git 原文、Ledger 导入快照、稿件新版本和检索索引各有用途及来源，不能变成几份彼此竞争的可编辑正文。

D1 内的同库协作按既有事务合同进行；D1、D2、Git 和 K/P/Hand 状态库之间不能假定存在一次覆盖所有存储的事务。跨存储操作须保留原操作身份、逐步回执和未完成状态，部分失败后查询并接续；此图与列表不构成一致性已实现的验收证据。

## 实现来源与相关视图

公共存储名称与内容形式可核对：[Ledger 的元数据与 BLOB](https://github.com/kongbu0621/infra-artifact-ledger/blob/5f83569fd443d3dcec9f19feee5113d9606edb18/src/infra_artifact_ledger/sqlite_store.py)、[K 的 knowledge.sqlite](https://github.com/kongbu0621/domain-operational-knowledge-core/blob/524f7967dee2529faa00d5f0d5be14fbb66b2ea3/src/domain_operational_knowledge_core/database.py)、[P 的 runs.sqlite](https://github.com/kongbu0621/control-production-plane/blob/480ac6de782ff9139fb54abb8d2712f4bf48d38c/src/control_production_plane/store.py)、[Local Hand 的 jobs.sqlite](https://github.com/kongbu0621/infra-local-hand/blob/c6b321b9215571a7872df48469aa7b60da5bc147/tools/local_hand_jobs/cli.py)。这些是源码事实，不据此推断当前安装或部署。

[技术 → 仓库应用图与六张表](TECHNICAL_ROADMAP.md#technology-usage-tables) · [按仓库反查数据归属](TECHNICAL_ROADMAP.md#repository-storage) · [九仓协作关系](ARCHITECTURE_MAPS.md#repositories)

旧[交付流程图](diagrams/knowledge-delivery-storage.svg)中的“正文版本 → D2”是设计示意。核对现行草稿与发布流程时请使用[上面的存储说明](#d2)。这里公开的是已确认的仓库名称和职责，不包含私有正文、部署路径或凭据。
