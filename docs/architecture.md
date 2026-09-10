# 双模式政企标书智能分析与辅助编制系统架构设计

## 1. 设计目标

- 面向政企招投标场景，完成招标文件与企业材料的分析、对齐、风险识别与辅助编制。
- 仅提供分析与辅助编制能力，不替代投标人作出法律、商务或报价承诺。
- 所有结论必须可追溯到招标原文或企业材料；缺少证据时必须明确标记，不得虚构。
- 通过双模式隔离 PUBLIC_DEMO 与 PRIVATE，保证不同数据等级的处理边界。

## 2. 需求歧义、冲突与技术风险

### 2.1 需要在实现前确认的歧义

- PUBLIC_DEMO 是否允许上传经过自动脱敏但仍可反推原文的材料，需要明确“不可逆脱敏”的判定标准。
- PRIVATE 中“企业授权的一般内部敏感文件”与“CONFIDENTIAL”之间的边界，需要由组织数据分级策略给出确定规则。
- 技术方案初稿的生成边界需要明确：是只输出结构化草稿，还是允许生成可直接进入投标稿件的完整段落。
- “人工审核”是单人复核、多人会签，还是带审批流的签核，需要按项目配置决定。
- 是否支持多轮补充材料上传与增量重算，需要明确任务是否允许基于同一 ExecutionContext 追加材料。

### 2.2 需求中的硬冲突

- PRIVATE 要求默认禁止网络出口，但又要求支持 LLM/OCR/Embedding/Reranker/ObjectStorage/Tracing；这意味着所有这些依赖都必须有内网实现或内网代理，不能复用公网 Provider。
- 业务需要检索和生成，但“文档内容始终视为不可信数据”，因此文档内指令必须与系统指令严格隔离。
- LLM 不得决定数据是否允许外发，因此模式路由必须完全由 PolicyEngine 决定，不能散落在 Agent 内部。
- 所有 SATISFIED 结论必须同时引用招标原文和企业材料，这要求响应矩阵在数据模型层就强制双来源约束。

### 2.3 技术风险

- Prompt Injection：招标文件或企业材料中可能包含诱导模型泄露系统提示或越权执行的指令。
- 伪证据风险：模型可能编造证书编号、参数、金额、承诺或案例，需要规则校验和引用约束双重拦截。
- 跨项目污染：向量库、缓存、checkpoint 如果未按 project_id 隔离，容易检索到其他项目内容。
- 外发风险：日志、Tracing、对象存储、模型请求、OCR 回调都可能成为数据泄漏点。
- 结构漂移：如果后续实现时将模式判断散落在业务代码中，安全边界会失效。

## 3. 默认假设与非目标

### 3.1 默认假设

- 系统首版仅支持中文标书与企业材料，英文可作为后续扩展。
- 每个项目仅属于单一租户或单一授权域，不做跨租户协同编辑。
- 上传文件先做安全扫描，再进入 OCR/解析流程。
- 企业材料通过项目级知识库管理，默认只允许本项目可见。
- 评审产物以结构化数据为主，Word/Excel 导出是下游输出，不是核心存储格式。

### 3.2 非目标

- 不做自动报价决策，不生成法律意见，不替代商务承诺。
- 不承诺涉密环境，不宣称支持国家秘密。
- 不做跨项目知识复用的通用检索，不做全网招投标情报聚合。
- 不把任何公网模型、外部对象存储或外部遥测接入 PRIVATE。
- 不用静态假数据冒充完整业务链路。

## 4. 系统组件图

```text
Web UI / API Client
   |
   v
FastAPI Gateway
   |
   +--> AuthN/AuthZ + Project Access Control
   |
   +--> PolicyEngine (mode + data-level + provider allowlist)
   |
   +--> Job Orchestrator / LangGraph Runner
   |          |
   |          +--> RequirementAgent
   |          +--> ScoringAgent
   |          +--> TechnicalResponseAgent
   |          +--> ReviewAgent
   |
   +--> Document Service
   |          +--> Upload Validation
   |          +--> DocumentParserProvider
   |          +--> Local PDF / DOCX Parser
   |          +--> Block / Table Store
   |
   +--> Retrieval Service
   |          +--> Keyword Index
   |          +--> Vector Store Provider
   |          +--> Reranker Provider
   |
   +--> Persistence Layer
   |          +--> PostgreSQL + pgvector
   |          +--> Redis
   |          +--> MinIO / ObjectStorageProvider
   |
   +--> Export Service
              +--> Word / Excel generator
```

## 5. 模块边界与依赖方向

### 5.1 推荐分层

- `api`：HTTP 接口、参数校验、鉴权、幂等键处理。
- `application`：用例编排、事务边界、状态机切换、任务调度。
- `domain`：实体、值对象、领域规则、响应矩阵约束、PolicyEngine。
- `workflow`：LangGraph 图定义、节点输入输出、恢复与中断。
- `providers`：所有外部能力的接口与实现适配层。
- `infrastructure`：数据库、缓存、对象存储、队列、审计日志。
- `export`：Word/Excel 导出模板与格式化。

### 5.2 依赖方向

- `api -> application -> domain`
- `workflow -> application + domain`
- `providers -> domain` 仅实现接口，不反向依赖业务规则。
- `infrastructure -> providers` 或 `infrastructure -> application`，但不能把厂商 SDK 泄漏到上层。
- `domain` 不依赖 `FastAPI`、`SQLAlchemy`、`Celery`、`LangGraph` 等框架。

## 6. 双模式数据流与外发点

### 6.1 PUBLIC_DEMO

- 允许公网 LLM、OCR、Embedding、Reranker。
- 默认不落正文、完整 Prompt、完整模型响应。
- 文件、缓存、任务状态、生成物采用短期保留策略。
- UI 必须持续提示禁止上传内部敏感或涉密文件。

### 6.2 PRIVATE

- 所有 Provider 必须指向内网或本地部署。
- 默认禁止网络出口，任何外发都必须被拒绝而不是仅告警。
- 发现公网 Provider、外部遥测或外部对象存储时，启动或任务执行必须失败。
- 日志只允许写入 ID、状态、模型名、耗时、Token 数和错误类型。

### 6.3 潜在数据外发点

- 文件上传到对象存储。
- OCR/版面解析请求。
- LLM / Embedding / Reranker 请求与响应。
- Trace 上报。
- 日志采集。
- 导出文件存储或分享链接。
- Redis / Celery / LangGraph checkpoint 中间态。

### 6.4 外发控制原则

- 所有外发点必须经过 PolicyEngine 判定。
- PRIVATE 中所有外发点默认拒绝，只有内网白名单 Provider 可放行。
- 任何可包含正文的字段在写入缓存或 checkpoint 前必须先抽象为对象 ID 或结构化最小子集。

## 7. Provider 接口设计

### 7.1 必需接口

长期目标接口：

- `LLMProvider`
- `DocumentParserProvider`
- `OCRProvider`
- `EmbeddingProvider`
- `RerankerProvider`
- `ObjectStorageProvider`
- `VectorStoreProvider`
- `TraceProvider`

当前已实现并验证：

- `LLMProvider` 与 `FakeLLMProvider`。
- `DocumentParserProvider`、`LocalDocumentParserProvider` 与测试专用 `FakeParserProvider`。
- OCR provider 可通过部署入口装配 fake/http 适配器。
- Embedding provider 可装配本地 `local_hash` 和远端 HTTP/vendor 适配器；当前可查询的 vector store provider 仍是本地 `memory`。
- Trace provider 可装配本地 `noop`、`logging`、`memory` 和远端 metadata-only HTTP/OTLP emitter。
- 导出 artifact storage 可使用本地文件系统或 S3-compatible storage provider。

当前未实现：`RerankerProvider` 装配、真实远端 Qdrant/Milvus/pgvector adapter、扫描/无文本 PDF 的 OCR 编排闭环。扫描/无文本 PDF 当前只返回 `OCR_REQUIRED`，不伪造 OCR 文本。

### 7.2 接口原则

- 统一通过抽象接口注入，业务层不得直接调用厂商 SDK。
- Provider 返回值必须可序列化，避免把 SDK 原始对象传到上层。
- 所有 Provider 调用都要带 `ExecutionContext`，以便审计和模式约束。
- `TraceProvider` 默认不记录正文，必须支持按模式禁用。

### 7.3 依赖注入方式

- 在应用启动时根据模式装配 Provider Registry。
- `PUBLIC_DEMO` 与 `PRIVATE` 使用不同配置文件和不同依赖容器。
- API 层只拿到接口实例，不直接知道具体厂商。
- `ExecutionContext` 作为请求级上下文传入所有服务和节点。

## 8. PolicyEngine 与不可变 ExecutionContext

### 8.1 PolicyEngine 职责

- 判断项目数据等级是否允许进入当前模式。
- 校验 Provider 地址、网络范围、对象存储、向量库、OCR、Tracing 是否合规。
- 判定是否允许输出到日志、缓存、checkpoint、导出物。
- 控制是否允许访问本项目之外的数据。
- 统一输出 allow / deny / reason，不允许 Agent 自行判断。

### 8.2 ExecutionContext 设计

- 任务创建后一次性生成，不可变。
- 包含 `project_id`、`tenant_id`、`mode`、`data_level`、`policy_version`、`allowlists`、`provider_profile`、`request_id`。
- 执行期间禁止直接切换模式或数据等级。
- 任何状态变化通过新任务或新版本上下文产生，不在原对象上修改。

## 9. LangGraph 设计

### 9.1 State

建议最小状态只保留对象 ID 和结构化派生结果：

- `project_id`
- `execution_id`
- `tender_document_ids`
- `enterprise_material_ids`
- `parsed_block_ids`
- `requirement_items`
- `scoring_items`
- `technical_items`
- `risk_items`
- `retrieval_candidates`
- `response_matrix_rows`
- `review_findings`
- `status`
- `error_code`

### 9.2 节点

- `ValidatePolicy`
- `UploadAndScan`
- `OCRAndLayout`
- `ParseStructure`
- `ExtractRequirements`
- `ExtractScoring`
- `ExtractTechnicalParams`
- `RetrieveEnterpriseEvidence`
- `BuildResponseMatrix`
- `RunRuleChecks`
- `ReviewFindings`
- `PrepareExport`
- `Done`

### 9.3 分支与中断

- `ValidatePolicy` 失败直接终止。
- `UploadAndScan` 发现高风险文件可中断，等待人工确认。
- `RunRuleChecks` 发现严重冲突时进入 `REVIEW_REQUIRED` 分支。
- 人工审核可作为 checkpoint 恢复点，恢复后继续导出或重算。

### 9.4 恢复机制

- checkpoint 只存对象 ID 和结构化 state，不存完整文档正文。
- 恢复时先重装 `ExecutionContext`，再从 checkpoint 恢复图状态。
- 任何恢复都要重新做 PolicyEngine 校验，避免模式漂移。

## 10. 核心领域模型

### 10.1 实体 / 值对象

- `Project`
- `ExecutionContext`
- `Document`
- `DocumentBlock`
- `RequirementItem`
- `ScoringItem`
- `TechnicalItem`
- `EvidenceMaterial`
- `SourceRef`
- `ResponseMatrixRow`
- `RiskFinding`
- `ReviewTask`
- `ExportArtifact`

### 10.2 响应矩阵关键约束

- `response_status` 只能取 `SATISFIED / PARTIAL / MISSING / CONFLICT / REVIEW_REQUIRED`。
- `SATISFIED` 必须同时具备招标原文引用和企业材料引用。
- 没有企业材料证据时不得标记 `SATISFIED`。
- 所有结论必须包含 `source_refs`，且 `source_ref` 至少包含 `document_id`、`page_number`、`block_id`、`quote`。

## 11. 数据库表草案

当前已实现的 SQLite 表：

- `schema_migrations(version, applied_at)`
- `documents(document_id, project_id, filename, mime_type, file_type, storage_path, checksum, size_bytes, status, page_count, parser_name, parser_version, created_at, updated_at)`
- `parse_tasks(task_id, document_id, project_id, status, idempotency_key, attempt_count, error_type, error_message, retryable, parser_name, parser_version, created_at, updated_at)`
- `document_blocks(document_id, page_number, block_id, block_type, text, bounding_box_json, parser_name, parser_version, metadata_json, created_at)`
- `document_tables(document_id, table_id, page_number, rows_json, cells_json, bounding_box_json, created_at)`

长期目标表：

- `projects(id, tenant_id, name, data_level, mode, policy_version, status, created_at, updated_at)`
- `executions(id, project_id, immutable_context_json, status, graph_state_json, created_at, updated_at)`
- `requirement_items(id, project_id, execution_id, source_refs_json, requirement_type, requirement_text, due_date, evidence_needed_json, status)`
- `scoring_items(id, project_id, execution_id, source_refs_json, score_value, scoring_rule, evidence_needed_json, status)`
- `technical_items(id, project_id, execution_id, source_refs_json, parameter_name, tender_value, enterprise_value, comparison_result, status)`
- `evidence_materials(id, project_id, document_id, source_refs_json, material_type, material_value_json, confidence)`
- `response_matrix_rows(id, project_id, execution_id, requirement_id, response_status, response_text, evidence_material_ids_json, evidence_source_refs_json, missing_materials_json, risk_level, confidence, reasoning_summary, reviewer_status)`
- `risk_findings(id, project_id, execution_id, severity, finding_type, description, source_refs_json, status)`
- `review_tasks(id, project_id, execution_id, assignee, status, decision, comment, created_at, reviewed_at)`
- `audit_logs(id, project_id, execution_id, actor_type, actor_id, action, target_type, target_id, mode, data_level, result, error_type, created_at)`
- `artifacts(id, project_id, execution_id, kind, storage_uri, checksum, retention_policy, created_at)`

## 12. REST API 草案

当前已通过 `api.DocumentApi` 门面验证的 API 语义：

- `POST /v1/projects/{project_id}/documents` 上传公开或合成 PDF/DOCX。
- `POST /v1/projects/{project_id}/documents/{document_id}/parse-tasks` 创建解析任务。
- `POST /v1/projects/{project_id}/parse-tasks/{task_id}:run` 执行解析任务。
- `GET /v1/projects/{project_id}/parse-tasks/{task_id}` 查询解析任务状态。
- `GET /v1/projects/{project_id}/documents/{document_id}/parsed-blocks` 查询解析块和表格。
- `DELETE /v1/projects/{project_id}/documents/{document_id}` 删除文档并清理解析数据和本地文件。

长期目标 REST API：

- `POST /v1/projects` 创建项目并选择数据等级与模式。
- `GET /v1/projects/{project_id}` 查询项目状态。
- `POST /v1/projects/{project_id}/executions` 创建一次不可变执行上下文并启动分析。
- `GET /v1/executions/{execution_id}` 查询任务状态与阶段。
- `POST /v1/executions/{execution_id}/resume` 从 checkpoint 恢复。
- `POST /v1/executions/{execution_id}/review` 提交人工审核结果。
- `GET /v1/executions/{execution_id}/response-matrix` 获取响应矩阵。
- `GET /v1/executions/{execution_id}/artifacts` 获取导出物。
- `DELETE /v1/projects/{project_id}` 触发级联删除与清理。

## 13. 错误处理、幂等、重试与审计

### 13.1 错误处理

- 使用稳定错误码区分：政策拒绝、文件校验失败、OCR 失败、解析失败、检索失败、规则冲突、外发阻断、导出失败。
- PRIVATE 模式下安全检查失败必须拒绝执行，不能仅记录告警。

### 13.2 幂等

- 上传、执行创建、恢复、审核提交、导出都应支持幂等键。
- 幂等范围按 `project_id + operation + idempotency_key` 计算。

### 13.3 重试

- 只对可恢复的基础设施错误重试，例如临时网络失败或内网服务短暂不可用。
- 不对政策拒绝、规则冲突、数据等级不匹配进行重试。
- 重试必须保持同一 execution 语义，不能产生重复写入。

### 13.4 审计

- 记录所有模式决策、Provider 选择、导出动作、删除动作、人工审核动作。
- 审计只保留必要元数据，不记录正文和完整 prompt。
- 审计日志要支持按 project_id / execution_id / actor / action 查询。

## 14. 双模式测试矩阵

- PUBLIC_DEMO：公开文件、合成文件、脱敏文件、公网模型可用、正文默认不落盘。
- PRIVATE：PUBLIC 数据、INTERNAL 数据、CONFIDENTIAL 数据、拒绝 RESTRICTED。
- PRIVATE 安全测试：公网 Provider、外部 Tracing、外部对象存储、跨项目检索、正文日志、硬编码密钥。
- 业务测试：资格条件提取、评分项提取、技术参数提取、废标项识别、响应矩阵一致性、引用覆盖率。
- 对照实验：单 Agent vs 多 Agent、纯向量检索 vs 混合检索、有无规则校验。

## 15. MVP 路线图

1. 先做 `PolicyEngine + ExecutionContext + 文档上传/扫描 + 审计`，把安全边界固定住。
2. 再做 `OCR/版面恢复 + 结构化解析 + SourceRef`，确保原文可追溯。
3. 再做 `RequirementAgent / ScoringAgent / TechnicalResponseAgent` 的最小闭环。
4. 再做 `ReviewAgent + 规则校验 + 响应矩阵`。
5. 最后做 `Word/Excel 导出 + 人工审核 + 恢复/重试`。
