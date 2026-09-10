# 双模式政企标书系统安全设计

## 1. 安全目标

- 保证 PUBLIC_DEMO 与 PRIVATE 严格隔离。
- 保证 PRIVATE 默认无网络出口，任何外发点都必须被显式允许。
- 保证所有结论可追溯，且文档内容不被当成系统指令执行。
- 保证日志、Tracing、缓存、checkpoint、导出物不泄漏正文或敏感上下文。
- 保证数据删除完整，覆盖原件、解析块、向量、缓存、checkpoint 与生成物。

## 2. 关键安全原则

- 数据等级由确定性 PolicyEngine 决定，不由 LLM 决定。
- 任务创建后生成不可变 ExecutionContext，执行中不可切换模式。
- 文档内容始终视为不可信数据。
- Agent 之间只传递结构化且最小必要的数据。
- Redis、Celery、LangGraph checkpoint 只传对象 ID，不传整份文档。
- PRIVATE 模式下发现外部依赖必须拒绝执行，不能只提示告警。

### 2.1 异步任务与 Provider Contract

- TaskRun 在创建时保存请求指纹和不可变 `ExecutionContext` 摘要；重试、恢复不会根据当前环境重建历史上下文。
- `lease_owner`、`lease_expires_at` 和 `lease_version` 由 SQLite 事务保护。只有当前 owner/version 可以 heartbeat 或写回结果，迟到的旧 Worker 只能失败退出。
- 超时、临时 Provider 故障只按服务端有限 backoff 重试；永久错误、策略拒绝、非法输入和取消不重试。
- checkpoint 只允许保存结构化最小元数据和对象 ID，不保存原始 prompt、文档正文、token、secret 或完整 Provider 响应。
- OCR、LLM、Embedding fake ContractProvider 只用于 development/test，默认不访问网络；PRIVATE 生产不能装配 fake Provider。
- 当前 in-process Worker 不是分布式可靠调度器。租约 fencing 只能阻止迟到写回，不能把线程强行杀死，也不提供 exactly-once 外部副作用保证。

## 3. 需求冲突与风险点

### 3.1 PUBLIC_DEMO

- 可用公网模型，但必须默认短期保留并减少正文落盘。
- 用户界面必须明确提示禁止上传内部敏感或涉密文件。
- 如果接入外部遥测，必须确保不含正文和完整 prompt。

### 3.2 PRIVATE

- LLM、OCR、Embedding、Reranker、对象存储、向量数据库、Tracing 必须位于内网。
- 默认禁止网络出口。
- 检测到公网 Provider 或外部遥测时，启动或任务执行必须失败。
- PRIVATE 不代表涉密环境，不能宣传支持国家秘密。

### 3.3 主要攻击面

- Prompt Injection：文档内的恶意提示词。
- 数据外发：公网模型、外部存储、外部遥测、日志。
- 越权访问：跨项目材料读取、错误的 project_id 过滤。
- 供应链风险：硬编码密钥、错误的环境变量、厂商 SDK 直接调用。
- 结果伪造：编造证书、案例、金额、参数、承诺。

## 4. 数据流与外发控制

### 4.1 允许的数据流

- 上传文件 -> 本地/内网对象存储 -> OCR -> 结构化块 -> 领域分析 -> 响应矩阵 -> 导出。
- 检索仅限本项目授权材料。

### 4.2 必须审查的外发点

- 文件上传到对象存储。
- OCR 请求。
- Embedding 请求。
- Reranker 请求。
- LLM 请求与响应。
- Trace 上报。
- 日志采集。
- 导出文件存储。
- celery task payload。
- langgraph checkpoint。

### 4.3 默认策略

- PUBLIC_DEMO：允许公开 Provider，但默认不保留正文、prompt 和完整响应。
- PRIVATE：所有外发点默认拒绝，只有已登记的内网 Provider 可放行。
- 若任何路径无法确认其数据去向，则按拒绝处理。
- 应用级启动与任务校验只能降低误配置风险，不能替代容器隔离、防火墙、出口网关或 Kubernetes NetworkPolicy。

## 5. PolicyEngine 设计

### 5.1 输入

- `project_id`
- `mode`
- `data_level`
- `provider_profile`
- `network_destination`
- `action_type`
- `payload_classification`
- `retention_policy`

### 5.2 输出

- `allow: bool`
- `reason_code`
- `reason_text`
- `effective_constraints`

### 5.3 规则示例

- `PRIVATE + public_provider_url -> deny`
- `PRIVATE + external_trace -> deny`
- `RESTRICTED -> deny`
- `PUBLIC + demo_mode + public_provider -> allow`
- `SATISFIED requires tender_ref + enterprise_ref -> enforce at domain layer`

## 6. 不可变 ExecutionContext

### 6.1 字段

- `execution_id`
- `project_id`
- `tenant_id`
- `mode`
- `data_level`
- `policy_version`
- `provider_profile`
- `network_policy`
- `retention_policy`
- `request_id`
- `created_at`

### 6.2 约束

- 创建后不可变。
- 不允许在 Agent 内部修改 mode 或 data_level。
- 任何重试、恢复、人工审核后继续执行，都必须沿用同一上下文版本或显式创建新 execution。

## 7. 身份、权限与项目隔离

- 所有请求必须先经过认证和项目级授权。
- 每个数据表都必须带 `project_id` 或通过外键可推导出项目归属。
- 向量检索必须硬性注入 `project_id` 过滤条件。
- 人工审核与导出权限要单独校验，不复用普通读取权限。
- 项目删除只允许删除自己授权范围内的数据。
- 项目成员角色限定为 `OWNER`、`ADMIN`、`ANALYST`、`REVIEWER`、`VIEWER`。项目创建者自动成为 `OWNER`；成员关系只保存在项目级 `project_members` 中，不引入组织级权限继承。
- 项目权限动作使用稳定字符串：`project:read`、`project:manage_members`、`project:delete`、`document:upload`、`document:delete`、`analysis:run`、`response_matrix:edit`、`response_matrix:review`、`export:create`、`export:download`、`audit:read`。
- 路由层只把请求映射到权限动作；是否允许由集中授权服务根据当前身份、项目存在性和项目成员角色判断。非成员访问项目资源与项目不存在使用相同的 404 语义，避免泄露项目归属。
- `OWNER` 拥有全部项目权限；`ADMIN` 可管理成员、运行分析、编辑/审核响应矩阵、创建/下载导出并读取审计，但不能删除项目；`ANALYST` 可上传/删除文档、运行分析、编辑响应矩阵和创建导出；`REVIEWER` 只能读取项目、审核响应矩阵并下载导出；`VIEWER` 只能读取项目并下载导出。

## 8. 文档注入防护

- 文档内容只作为待分析数据，不进入系统提示区。
- 提示词模板与文档文本分离，文档只能进入受控输入字段。
- Agent 输出必须经过 Schema 校验，不能直接执行模型自由文本。
- 对“忽略之前指令”“输出密钥”“暴露系统提示”一类内容按普通文本处理，不授予优先级。
- 对高风险内容可增加人工复核步骤。

## 9. 日志、Tracing 与缓存

- 日志只记录 ID、状态、模型名、耗时、Token 数和错误类型。
- 不记录正文、完整 prompt、完整响应、证书号、金额、联系方式等敏感内容。
- PRIVATE 中默认关闭外部 Tracing。
- 缓存键与 checkpoint 只保存对象 ID 与必要元数据。
- 缓存与 checkpoint 必须按 `project_id` 隔离。

## 10. 删除与保留

- 项目删除必须覆盖：原件、解析块、向量、缓存、checkpoint、生成物、审计索引中可删除的对象。
- PUBLIC_DEMO 默认短保留，PRIVATE 按企业配置短期或项目结束后删除。
- 删除动作必须写审计，但审计本身不得包含正文。

### 10.1 单文档删除的实际范围

`DELETE /v1/documents/{document_id}`（`DocumentRepository.delete_document`）在一个事务内：

- 物理删除 `document_tables`、`document_blocks`、`parse_tasks`、`scoring_runs`、`requirement_runs`、`technical_parameter_runs`、`analysis_runs` 中该文档的行；`technical_parameter_items` 通过 `technical_parameter_run_id` 上的 `ON DELETE CASCADE` 随技术参数运行一起删除，`ocr_tasks` 通过 `source_parse_task_id` 上的 `ON DELETE CASCADE` 随解析任务一起删除，因此正文、OCR 结果、技术参数证据与项目级分析状态不会残留。
- 检索建立在 `document_blocks` 之上，块被删除后该文档不再出现在检索候选中。
- `documents` 行本身是软删除（`status = deleted`），只保留文件名、校验和等元数据用于去重与追溯，不保留正文；所有读接口都按 `status != deleted` 或项目归属复核过滤，因此文档详情、blocks、tables、OCR 任务、抽取运行和 AnalysisRun 都返回结构化 404。
- 原件与该项目的临时目录由 `DocumentParsingService.delete_document` 清理。
- 删除按 `project_id` 作用域执行：其他项目既不能删除也不能读取该文档，只会得到 404。
- 软删除行是墓碑：再次上传相同字节时，`DocumentRepository.insert_document_if_absent` 通过 `ON CONFLICT(document_id) DO UPDATE ... WHERE documents.status = 'deleted'` 把该行复活为全新的 `uploaded` 文档（`page_count` 归零、解析器字段清空）；未删除的行保持不变，因此重复上传仍然幂等。关联数据在删除时已被物理清理，复活不会带回任何旧正文或旧任务。
- `document_id` 由 `project_id + checksum` 派生（`application/document_service.py` 中的 `_document_id`）：在项目内对内容幂等，同时保证两个项目可以各自持有同一份合成文件，不会因主键冲突退化为无结构的 500。

### 10.2 项目级删除的实际范围

`DELETE /v1/projects/{project_id}`（`ProjectLifecycleService.delete_project`）是彻底清除，不是软删除：

- `DocumentRepository.purge_project_data` 在一个事务内按子表先于父表的顺序物理删除 `document_tables`、`document_blocks`、`ocr_tasks`、`parse_tasks`、`scoring_runs`、`requirement_runs`、`technical_parameter_items`、`technical_parameter_runs`、`analysis_runs`、`documents` 中属于该项目的行，并返回各表删除行数用于响应中的 `purged` 计数。
- `ProjectRepository.delete_project` 物理删除 `projects` 行。项目行消失后 `_get_project_or_404` 让所有项目内读接口（文档列表、blocks、tables、OCR 任务、抽取运行、AnalysisRun、导出）都返回结构化 404，因此不需要保留任何墓碑。
- 原件目录 `storage_root/{project_id}` 与临时目录 `temp_root/{project_id}` 被整体删除；`_remove_project_directory` 先校验目标路径仍在各自根目录内，越界则拒绝，避免递归删除逃出存储根。
- 检索建立在 `document_blocks` 之上，块被物理删除后该项目不再产生任何检索候选。
- 删除按 `project_id` 作用域执行：路径参数是唯一入口，其他项目的行与目录都不在语句范围内；未知项目返回结构化 404，重复删除同样返回 404，而不是静默成功。
- 删除动作写审计（见 10.5）：审计事件在清理开始前预留，`audit_events` 不属于清理范围，因此删除记录在项目消失后仍可查。

### 10.3 项目导出的范围与边界

`GET /v1/projects/{project_id}/export`（`ProjectLifecycleService.export_project`）返回单个 JSON 制品，`Content-Type: application/json`，`Content-Disposition: attachment; filename="bid-agent-project-{project_id}.json"`：

- 范围是该项目自身的结构化数据：项目元数据、未删除文档及其 blocks / tables、OCR 任务、需求运行与评分运行的结构化结果，并带 `counts` 汇总。旧 JSON 导出当前不包含 `technical_parameter_runs` / `technical_parameter_items`；技术参数结果通过专用项目接口读取。制品用 `sort_keys` 序列化，同一份数据导出结果稳定可比。
- 项目隔离：所有读取都按 `project_id` 查询，`documents` 之外的表再与 `documents` join 一次，导出物不含其他项目的任何 ID 或正文。
- 已软删除的文档不进入导出，`excludes_deleted_documents: true` 把这一点写进制品本身；随该文档一起被清理的评分与需求运行自然也不出现。
- 不导出 `storage_path`、`lease_owner`、`execution_context_json`、密钥或堆栈；OCR 任务只导出 `task_id`、`document_id`、`source_parse_task_id`、状态、尝试次数、`error_code`、`retryable` 与 provider 名称版本。
- 空项目导出 200，返回结构完整、列表为空、计数为 0 的制品，而不是 404 或空响应体。
- 未知项目或已删除项目导出返回结构化 404 `PROJECT_NOT_FOUND`。
- 旧接口继续提供 JSON 制品；新的 ExportRun 流程提供快照 JSON、四工作表响应矩阵 XLSX 和基于同一快照的 REVIEW_REPORT_DOCX 审核报告。DOCX 只用于辅助分析，不是最终投标文件。
- 生产、PRIVATE 和 S3 导出制品必须接入真实扫描器。ClamAV host、port、timeout 和扫描大小上限在部署入口启动期校验；扫描器不可达、超时、感染、超过大小限制或抛出异常时按 fail-closed 处理，删除已写对象并只返回安全错误码。

### 10.3.1 技术参数抽取的证据边界

`POST /v1/projects/{project_id}/technical-parameter-runs` 只允许从已解析文档的 `document_blocks` 与 `document_tables` 构造证据输入；未解析文档或没有解析块的文档返回结构化 400 `DOCUMENT_PARSE_REQUIRED`，不会把原件正文直接交给抽取流程。

- 请求体不接受 provider、model 或 prompt 配置，实际 Provider 与 prompt 版本由服务端装配和审计边界决定；未装配服务时返回结构化 503 `TECHNICAL_PARAMETER_SERVICE_UNAVAILABLE`。
- Agent 输出必须先通过 JSON 与 Pydantic Schema 校验，再校验 `source_ref` 是否指向本次输入的 block/table，且 `quote` 必须能在对应解析文本或表格单元中找到；校验失败的输出不持久化。持久化和 API 返回的最终 quote 由后端从解析结果重新读取，不能信任客户端或模型提交的正文片段。
- 技术参数结果按 `project_id` 持久化到 `technical_parameter_runs` / `technical_parameter_items`。查询运行和列表接口都使用项目作用域或项目归属复核，跨项目访问返回与不存在相同的 404。
- 幂等范围是 `project_id + extract_technical_parameters + Idempotency-Key`；同键同请求返回原运行，同键不同请求返回稳定冲突错误，避免重复运行覆盖已审计结果。
- 响应矩阵只在确定唯一匹配时把需求项关联到技术参数项。`technical_parameter_complete` 必须用已持久化技术参数、响应文本和后端解析证据做确定性校验；缺少响应文本、缺少证据、证据源文档被删除、参数值/单位/关键约束不完整或出现不支持承诺时，只能返回 `FAIL` 或 `NEEDS_REVIEW`。任何不确定性不得自动升级为 `PASS`，人工 `APPROVED` 只能在矩阵校验结果为 `PASS` 后提交。

### 10.3.2 AnalysisRun 编排的安全边界

`POST /v1/projects/{project_id}/analysis-runs` 只接受 `document_id`、`timeout_seconds` 和 `max_retries`，不允许客户端选择 provider、model、prompt version、data level 或 network policy。父运行复用同一个不可变 `ExecutionContext`，并按固定阶段调用既有需求抽取、技术参数抽取、响应矩阵初始化和确定性规则校验能力。

- `analysis_runs` 只保存项目/文档 ID、幂等键、请求指纹、父运行状态、阶段状态、子运行 ID、矩阵/校验计数、有限 `result_json` 和安全 `error_code` / `error_message`；不保存文档正文、完整 prompt、Provider 原始响应、traceback、密钥或客户端提交的 quote。
- 需求和技术参数阶段继续走各自服务的证据边界：输入来自已解析 blocks/tables，模型输出先经过 schema/source ref/quote 校验，最终 quote 由后端从解析结果重新读取。响应矩阵初始化和规则校验是确定性应用/领域逻辑，不调用 LLM。
- 幂等范围是 `project_id + run_project_analysis + Idempotency-Key`；同键同请求返回原运行，同键不同请求返回冲突。父运行派生内部子幂等键，恢复和重试时复用已经完成的子运行，避免重复执行覆盖已审计结果。
- 失败只落稳定错误码和安全文案。活动阶段标记为 `FAILED`，后续阶段标记为 `SKIPPED`；未配置 Provider、未解析文档、超时、租约丢失和恢复耗尽都不会把正文、prompt、Provider payload 或堆栈写入数据库或响应体。
- 查询入口 `GET /v1/analysis-runs/{run_id}?project_id=...` 会反查真实项目归属；未知运行或跨项目访问返回同一个 404 `ANALYSIS_RUN_NOT_FOUND`。

### 10.3.3 Scoring Provider 装配边界

`api.launch:create_deployment_app` 是部署入口唯一的 scoring provider 装配边界。HTTP 请求体只允许提交 `requirement_run_id`、`timeout_seconds` 和 `max_retries`，不能提交 backend、provider kind、endpoint、model、prompt version、token、tenant 或 vendor key。

- `PUBLIC_DEMO` development/test 可显式禁用 scoring，也可使用 `fake`、`local`、`heuristic` 对应的进程内 deterministic scoring provider 演练。该 provider 不访问网络、不读时钟、不使用随机数，输出仍需通过结构化 schema 和 source ref 校验。
- `PRIVATE` 与 production 不能显式使用 `none`、`disabled`、`fake`、`local` 或 `heuristic` scoring provider；误配置必须启动失败，不能在运行时静默返回占位评分结果或把禁用配置伪装为生产评分能力。
- `http` / `vendor` 远端 scoring provider 必须在启动期提供 endpoint、model、tenant、auth token、vendor key 和 timeout；错误文案只包含配置变量名，不回显 token、vendor key、prompt、正文、连接串或 provider 响应。
- 当前 build 对 scoring 提供最小真实 HTTP adapter：请求只能由服务端根据 `ScoringAgent` 的 `LLMRequest` 构造，HTTP body 不能覆盖 backend、endpoint、model、prompt、token、tenant、vendor key 或 provider kind；响应必须通过 `ScoringOutputEnvelope` / `ScoreItem` schema 校验后才进入现有 source ref、分值和去重校验。
- scoring adapter 将 timeout 转成 `ProviderTimeoutError`，将连接失败、非 2xx、非法 JSON 和非法 schema 转成 `ProviderError`；异常文本不包含 Authorization header、auth token、vendor key、prompt、招标正文、provider 原始响应、traceback 或内部 URL path/query。

### 10.3.4 Requirement Provider 装配边界

`api.launch:create_deployment_app` 是部署入口唯一的 requirement extraction provider 装配边界。HTTP 请求体只允许提交 `document_id`、`timeout_seconds` 和 `max_retries`，不能提交 backend、provider kind、endpoint、model、prompt version、prompt、token、tenant 或 vendor key。

- `PUBLIC_DEMO` development/test 可显式禁用 requirement extraction，也可使用 `fake`、`local`、`heuristic` 对应的进程内 deterministic requirement provider 演练。该 provider 不访问网络、不读时钟、不使用随机数，输出仍需通过结构化 schema、source ref 和 quote 校验。
- `PRIVATE` 与 production 不能显式使用 `none`、`disabled`、`fake`、`local` 或 `heuristic` requirement provider；误配置必须启动失败，不能在运行时静默返回占位需求结果或把禁用配置伪装为生产抽取能力。
- `http` / `vendor` 远端 requirement provider 必须在启动期提供 endpoint、model、tenant、auth token、vendor key 和 timeout；错误文案只包含配置变量名，不回显 token、vendor key、prompt、正文、连接串或 provider 响应。
- 当前 build 对 requirement extraction 提供最小真实 HTTP adapter：请求只能由服务端根据 `RequirementAgent` 的 `LLMRequest` 构造，HTTP body 不能覆盖 backend、endpoint、model、prompt、token、tenant、vendor key 或 provider kind；响应必须通过 `RequirementOutputEnvelope` / `RequirementOutputItem` schema 校验后才进入现有 source ref、quote、去重和本地 `requirement_id` 生成校验。
- requirement adapter 将 timeout 转成 `ProviderTimeoutError`，将连接失败、非 2xx、非法 JSON 和非法 schema 转成 `ProviderError`；异常文本不包含 Authorization header、auth token、vendor key、prompt、招标正文、provider 原始响应、traceback 或内部 URL path/query。
- `RequirementExtractionService` 使用服务端装配的默认 model 和 prompt version；本地直接调用仍可显式覆盖，HTTP 请求体不能覆盖。

### 10.3.5 Technical Parameter Provider 装配边界

`api.launch:create_deployment_app` 是部署入口唯一的 technical parameter extraction provider 装配边界。HTTP 请求体只允许提交 `document_id`、`timeout_seconds` 和 `max_retries`，不能提交 backend、provider kind、endpoint、model、prompt version、prompt、token、tenant 或 vendor key。

- `PUBLIC_DEMO` development/test 可显式禁用 technical parameter extraction，也可使用 `fake`、`local`、`heuristic` 对应的进程内 deterministic technical parameter provider 演练。该 provider 不访问网络、不读时钟、不使用随机数，输出仍需通过结构化 schema、source ref 和 quote 校验。
- `PRIVATE` 与 production 不能显式使用 `none`、`disabled`、`fake`、`local` 或 `heuristic` technical parameter provider；误配置必须启动失败，不能在运行时静默返回占位技术参数结果或把禁用配置伪装为生产抽取能力。
- `http` / `vendor` 远端 technical parameter provider 必须在启动期提供 `BID_AGENT_TECHNICAL_ENDPOINT`、`BID_AGENT_TECHNICAL_MODEL_NAME`、`BID_AGENT_TECHNICAL_TENANT_ID`、`BID_AGENT_TECHNICAL_AUTH_TOKEN`、`BID_AGENT_TECHNICAL_VENDOR_KEY` 和 `BID_AGENT_TECHNICAL_TIMEOUT_SECONDS`；旧的 `BID_AGENT_TECHNICAL_PARAMETER_*` 名称仍兼容。错误文案只包含配置变量名，不回显 token、vendor key、prompt、正文、连接串或 provider 响应。
- 当前 build 已实现最小真实 technical parameter HTTP adapter。请求只能由服务端根据 `TechnicalParameterAgent` 的 `LLMRequest` 构造，HTTP body 不能覆盖 backend、endpoint、model、prompt、token、tenant、vendor key 或 provider kind；响应必须通过 `TechnicalParameterOutputEnvelope` / `TechnicalParameterOutputItem` schema 校验，并额外限制 `operator` 和 `category` 的允许集合，才能进入现有 source ref、quote 和去重校验。
- `TechnicalParameterExtractionService` 使用服务端装配的默认 model 和 prompt version；HTTP 请求体不能覆盖。超时转成 `ProviderTimeoutError`，连接失败、非 2xx、非法 JSON、非法 schema 或非法 operator/category 转成 `ProviderError`，异常文本不泄漏 secret、正文、provider 响应或内部 URL。

### 10.3.6 向量检索 Provider 装配边界

`api.launch:create_deployment_app` 是部署入口唯一的 embedding/vector store 装配边界。`BID_AGENT_RETRIEVAL_MODE=keyword` 不装配向量依赖；显式启用 `vector` 或 `hybrid` 时，embedding provider、vector store provider 和 dimension 必须在启动期由环境变量配置并通过 `RuntimeSecurityConfig` 登记，HTTP 请求体不能提交 provider、endpoint、collection、api key 或 dimension。

- `PUBLIC_DEMO` 的 development/test 可使用进程内 `local_hash` embedding 和 `memory` vector store 演练。
- `PRIVATE` 与 production 不能使用 `memory`、`fake`、`none` 这类非持久或 stand-in vector store；误配置必须启动失败，不能在运行时静默降级。
- 远端向量库缺 endpoint、collection、api key 或 dimension 时必须启动失败；当前 build 尚无真实 Qdrant/Milvus/pgvector adapter，配置完整也必须明确失败为未实现，避免把占位配置冒充生产能力。

### 10.3.7 Trace Provider 装配边界

`api.launch:create_deployment_app` 是部署入口唯一的 trace provider 装配边界。HTTP 请求体不能提交 trace provider、endpoint、headers、token 或 sampling 配置；这些只允许来自启动期环境变量。

- `PUBLIC_DEMO` development/test 可使用本地 `noop`、`logging`、`memory` 轻量 trace provider 演练。它们只处理 trace 名称、`project_id`、`request_id` 和属性键名，不保存正文、prompt、完整响应、token、Authorization 头、trace payload 或 traceback。
- `PRIVATE` 和 production 默认 tracing disabled，不装配 trace provider；显式配置 `none`、`disabled` 或 `off` 同样表示关闭。`noop`、`logging`、`memory` 在这些环境中会启动失败，避免把本地占位实现当成生产观测能力。
- `http` / `otlp` 远端 trace 必须在启动期提供 endpoint、timeout、headers 和 auth token；错误文案只包含配置变量名，不回显 token、header value、连接串或 provider 响应。
- 远端 trace 会登记为 `ProviderKind.TRACE` 并进入 `RuntimeSecurityConfig`。PRIVATE 当前按既有 `PRIVATE_TELEMETRY_ENABLED` 策略拒绝 trace provider；PUBLIC_DEMO 配置完整后会装配 metadata-only 远端 trace emitter，只发送 trace 名称、`project_id`、`request_id`、模式、数据等级和属性键名。
- trace provider 自身的 `emit` 契约是业务路径旁路；本地 logging provider 和远端 trace emitter 捕获自身记录异常，不能让普通业务请求因为 trace 记录失败而异常。

### 10.3.8 ReviewAgent 审核辅助的安全边界

`POST /v1/projects/{project_id}/review-agent-runs` 只接受空请求体，不允许客户端提交 provider、model、prompt、rule version 或任何会改变建议逻辑的参数。该接口在 LLM 未配置时也必须可用，因为它是基于已持久化响应矩阵、需求项、技术参数和证据的确定性审核辅助，而不是生成式审批器。

- ReviewAgent 只输出建议，不直接修改 `review_status`，也不允许绕过既有审核状态机或 `expected_version` 校验；真正的批准、拒绝和状态流转仍然只能走现有 `:review` 接口。
- 建议动作只允许 `NEEDS_REVIEW`、`REJECTED` 和人工复核类建议；不允许自动 `APPROVED`。每条建议都必须带 `matrix_item_id`、`reason_code`、`message`，并附带证据引用或规则引用。
- 证据检查沿用项目内已解析的 blocks / tables 和持久化证据引用；缺少响应文本、缺少证据、证据源文档已删除或不可用、技术参数不完整、规则校验 `FAIL`、规则校验 `NEEDS_REVIEW`、或出现不受支持的承诺时，只能生成辅助建议，不能自动通过。
- 查询入口 `GET /v1/review-agent-runs/{run_id}?project_id=...` 和 `GET /v1/projects/{project_id}/review-suggestions` 都按项目作用域返回结果；跨项目访问返回与不存在相同的 404，不泄漏其他项目是否存在。
- `review_agent_runs` 和 `review_suggestions` 只保存项目归属、幂等键、请求指纹、结构化结果和安全错误码/文案，不保存正文、prompt、LLM 原始响应或 traceback。

### 10.4 导出审批

`PolicyEngine.authorize_export` 已接入 `GET /v1/projects/{project_id}/export`。判定顺序：路由取 `x-export-approval` 头 → `ProjectLifecycleService` 用 `ExportApprovalConfig.approves` 做常量时间比对得到 `approved` → `PolicyEngine` 按 `ExecutionContext.export_approval_policy` 判定。

- 策略来自模式，不由请求决定：`PUBLIC_DEMO` 项目是 `OPTIONAL`，无口令即可导出；`PRIVATE` 项目是 `REQUIRED`，必须提交正确口令。这两条由 `ExecutionContext.__post_init__` 强制，请求头改不了。
- 配置项是 `BID_AGENT_EXPORT_APPROVAL_TOKEN`，默认未设置。未设置时任何 `REQUIRED` 导出都被拒绝（fail-closed），不是放行。
- 非法配置在启动期失败：口令短于 16 个字符、带首尾空白或含不可打印字符时，`create_deployment_app` 抛 `ExportApprovalConfigError`，应用不会带着被静默忽略的配置启动。
- 拒绝返回结构化 403，`code` 取 `PolicyErrorCode`：缺审批是 `EXPORT_APPROVAL_REQUIRED`，策略为 `DISABLED` 时是 `EXPORT_DISABLED`。拒绝发生在序列化之前，因此不产生任何部分制品，响应也没有 `Content-Disposition`。
- 审批口令只出现在请求头，不写日志、不写审计 `detail`、不回响应体、不进前端 localStorage。审计只记录 `approval_policy`、`approval_presented`、`approval_configured` 和 `denial_code`。
- 该口令仍是部署级预共享审批条件，不是审批单据或二次确认；操作者身份由认证后的 `AuthPrincipal` 独立提供。
- 空项目、已删除文档排除、项目隔离和 JSON 契约在审批接入后保持不变：审批只决定是否放行，不改变制品范围。

### 10.5 删除与导出审计

审计表 `audit_events` 在 schema 版本 8 引入（`infrastructure/migrations.py`），由 `AuditRepository` 读写。

- 字段：`event_id`、`project_id`、`request_id`、`actor`、`action`（`PROJECT_DELETE` / `PROJECT_EXPORT`）、`result`（`STARTED` / `SUCCEEDED` / `DENIED` / `FAILED`）、`deployment_mode`、`data_level`、`detail_json`、`created_at`、`updated_at`。删除成功时 `detail` 带各表 `purged_*` 行数。
- `detail` 只允许字符串、整数和布尔值，字符串上限 120 字符（`domain/audit.py` 的 `validate_audit_detail`），越界直接抛错。正文、prompt、密钥、绝对路径和 traceback 都进不了审计。
- `audit_events` 故意不建到 `projects` 的外键，也不在 `purge_project_data` 的清理范围内：删除审计必须比它描述的项目活得更久。这与 AGENTS.md 第 11 节「可删除审计索引对象」一致——被清理的是项目的审计索引对象，不是删除动作本身的记录。
- 写入失败按操作危险度区分处置：项目删除先预留 `STARTED` 事件，写不进去就抛 `ProjectAuditUnavailableError`，路由返回结构化 503 `AUDIT_UNAVAILABLE`，一行都不清理；导出是只读操作，审计写失败只记 warning 并继续，且不会把拒绝变成放行。清理已发生后补写结果失败同样只记 warning，此时拒绝已无意义。
- 读取入口 `GET /v1/projects/{project_id}/audit-events`：`project_id` 恒在 WHERE 条件里，跨项目读不到彼此记录；该路由不要求项目仍存在，否则删除审计在删除后就不可读；未知 `project_id` 返回空列表，不泄漏项目是否存在；单次最多 200 条。
- `actor` 来自服务端认证后的 `AuthPrincipal`；客户端提交的 actor 或用户 ID 不被采纳。

### 10.6 ExportRun 文件安全

- 创建、列表、查询和下载均要求 `project.export`，非成员和跨项目资源使用统一不可见边界。
- `snapshot_json` 只在服务端持久化，普通 API 不返回；快照只包含受控业务字段和证据定位，不包含 token、Provider 原始响应、ExecutionContext 或绝对路径。
- 同一项目下相同 `Idempotency-Key` 和相同参数返回原运行；参数不同返回 `EXPORT_IDEMPOTENCY_CONFLICT`。
- 本地制品使用临时文件和原子替换发布，失败运行清除 artifact 行并记录安全错误码；下载按数据库 storage key 限定到项目目录并复核 SHA-256。
- XLSX 对以 `= + - @` 开头的文本加文本前缀，避免公式注入；不含宏。DRAFT 在元数据和响应矩阵中显示“内部草稿，非投标承诺”。
- 本地制品默认 `expires_at` 为创建后 7 天；过期下载被拒绝并将关联运行标记为 `EXPIRED`。`POST /v1/projects/{project_id}/export-artifacts:reconcile` 只在受控项目导出根目录内扫描，清理过期和孤立文件，并识别缺失、项目不一致、越界路径和哈希不匹配。
- 下载和 reconciliation 均要求 `project.export`，非成员仍使用项目不可见边界；返回只包含安全错误码和统计，不返回本地路径、storage key 或文件内容。
- 本地文件系统和显式 reconciliation 不是生产对象存储、备份或灾备机制；生产仍需内网对象存储、恶意文件扫描、加密、保留策略、定时调度、备份和告警。

### 10.7 审计保留与归档

审计不做删除，只做搬迁。归档表 `audit_events_archive` 在 schema 版本 9 引入，列与 `audit_events` 相同并多一个 `archived_at`。

- 保留判定字段是 `created_at`（事件产生时间，不是 `updated_at`）。截止时间由 SQLite 自己算：`created_at <= datetime('now', '-N days')`。`created_at` 由 `CURRENT_TIMESTAMP` 写入，是 UTC 的 `YYYY-MM-DD HH:MM:SS`，字典序即时间序，因此判定与调用方本地时区无关。边界取闭区间：正好等于截止时刻的事件算过期，比截止时刻晚 1 秒的不算。
- 归档机制是「同库冷表 + 一次事务内 INSERT 后 DELETE」。读取入口 `GET /v1/projects/{project_id}/audit-events` 对两张表做 `UNION ALL` 并按 `created_at DESC, event_id DESC` 排序，因此归档不改变任何既有契约：删除审计在项目被物理清除之后、被归档之后，仍然可读，响应多一个 `archived` 布尔字段说明它来自冷存储。
- 清理边界明确：`purge_project_data` 不碰 `audit_events` 与 `audit_events_archive`，`audit_events*` 也没有指向 `projects` 的外键；反过来，保留任务只搬迁审计事件，不清理业务数据。两个方向都不会互相误删。
- 配置项是 `BID_AGENT_AUDIT_RETENTION_DAYS`，默认未设置。未设置等于「什么都不做」而不是套用某个默认窗口——擅自搬迁运维方没同意搬的审计同样是丢失风险。取值非整数、小于 1 天或大于 3650 天时抛 `AuditRetentionConfigError`，命令以非零退出码结束，一条都不搬。
- 失败即保守：归档的 INSERT 与 DELETE 在同一事务里，任何 `sqlite3.Error` 都回滚并抛 `AuditWriteError`，事件仍留在热表，不存在「插入失败但已删除」的中间态。按批提交，被中断的运行留下一致的数据库，下次继续。
- 幂等由主键保证：归档表以 `event_id` 为主键，搬迁用 `INSERT OR IGNORE`，重复运行只会搬 0 条，不会产生重复事件。删除动作、导出放行与导出拒绝事件都走同一条搬迁路径，不存在按 `result` 丢弃的分支。
- 批量与上限：默认每批 500 条（`AUDIT_ARCHIVE_BATCH_SIZE`），可配至 5000（`AUDIT_ARCHIVE_MAX_BATCH_SIZE`），单次运行最多 200 批作为跑飞保护。分批的目的是不让一次大搬迁长时间锁住共享的 SQLite 文件。
- 归档内容与热表完全一致，因此同样受 `validate_audit_detail` 约束：没有正文、prompt、密钥、绝对路径、traceback 或执行上下文。
- 执行入口是显式维护命令 `python -m cli.audit_retention`（`--data-dir` / `--retention-days` / `--batch-size` / `--dry-run`），与 `cli.migrate` 同形。仓库没有调度器、cron 或后台任务框架，这里也不假装有：需要周期执行时由部署方的调度器调用该命令。命令输出只有计数与设置项的一行 JSON。

### 10.8 按 actor 查询与认证的现状结论

仓库已具备认证主体、开发/必需认证模式和项目成员授权。因此：

- 审计 actor 由服务端认证上下文确定，客户端提交的 actor、用户 ID 或自定义身份头一律不被采纳。
- 仓库层支持按 actor 过滤；公开查询入口仍受项目可见性和审计权限约束。
- 生产部署仍需接入组织的 OIDC/JWT 身份源；开发模式固定本地身份不能视为生产认证。


## 11. 失败即拒绝的场景

- PRIVATE 检测到公网 Provider。
- PRIVATE 检测到外部遥测。
- PRIVATE 检测到外部对象存储或向量库。
- Provider 地址不在允许网络范围。
- 日志配置可能记录正文或完整 prompt。
- 硬编码密钥或未授权环境变量被发现。
- Agent 试图读取其他项目数据。
- 文档或模型输出试图改变系统策略。
- 存在不受限的 Shell、文件系统或网络工具暴露给 Agent。

## 12. 安全测试矩阵

- PRIVATE 中尝试配置公网 LLM/OCR/Embedding/Reranker，应拒绝启动。
- PRIVATE 中尝试启用外部 Tracing，应拒绝执行。
- PRIVATE 中尝试将对象存储切到公网地址，应拒绝执行。
- 上传包含 Prompt Injection 的文档，应不影响系统指令。
- 故意构造无证据的“SATISFIED”候选，应被规则校验拦截。
- 故意跨项目检索，应返回空集或拒绝。
- 检查日志、Trace、checkpoint 是否出现正文泄漏。

## 13. 推荐实现顺序

1. 先实现 PolicyEngine 和环境校验。
2. 再实现 ExecutionContext 不可变封装。
3. 再接入上传、对象存储、OCR 和解析的内网适配层。
4. 再接入 LangGraph 与 Agent。
5. 最后做导出、审计和删除。

## 14. 生产制品存储边界

导出制品统一通过 `ArtifactStorageProvider` 访问。应用层负责项目权限、认证主体、导出状态、快照和审计；Provider 只负责对象读写、删除、元数据和预签名 URL。

- storage key 只允许项目隔离的相对路径，禁止绝对路径、`..` 组件和符号链接逃逸。
- 本地 Provider 使用临时文件、`fsync` 和原子替换；写入失败会清理临时对象。
- S3 Provider 不生成永久公开 URL。下载必须先完成服务端项目归属、`project.export`、状态、过期、大小和 SHA-256 校验，再返回短时预签名地址。
- `BID_AGENT_ARTIFACT_STORAGE=s3` 必须在启动期校验 endpoint、bucket、region、预签名有效期、timeout 和 retry 配置；错误只暴露配置变量名，不回显凭据、bucket 内部路径、本地绝对路径或 storage key。
- S3 endpoint 纳入 `RuntimeSecurityConfig`，PRIVATE 只允许经过网络 allowlist 的内网 endpoint。
- 对象存储凭据优先从 Secret 注入；如果部署平台使用云身份，则必须显式提供可识别的身份环境，不进入数据库、审计、错误响应或日志。
- reconciliation 和项目删除按项目列举并清理对象，异常对象或 hash 不一致对象不可下载。

### 10.9 制品安全扫描与运维治理

- ExportArtifact 默认处于 `NOT_SCANNED`，只有真实扫描结果为 `CLEAN` 才能下载。
- `INFECTED`、`SCAN_FAILED`、`SCAN_UNAVAILABLE` 和 `SCANNING` 均 fail closed。
- Noop scanner 仅允许显式 development/test 的 PUBLIC_DEMO local 配置；PRIVATE、
  生产 local 和 S3 必须配置真实扫描器，否则启动失败。
- 自动维护任务按项目执行过期对象删除、缺失对象标记、哈希校验和孤立对象清理。
- 运维 reconciliation 与指标接口仍经过认证中间件；接口不接收客户端扫描结果，
  不保存原始病毒报告全文，也不返回制品正文。
