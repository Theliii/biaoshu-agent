# 部署与运维演练

本文档记录当前仓库可重复的启动、迁移、探针和 worker 演练口径。

## 1. 启动入口

### 本地烟测

用于本地开发和快速接口检查：

```bash
uvicorn api.main:app --reload
```

这个入口默认绑定 `FakeOCRProvider`，适合纯本地联调，不代表生产配置。

### 部署入口

用于真实部署和运维演练：

```bash
export BID_AGENT_DEPLOYMENT_MODE=PUBLIC_DEMO
export BID_AGENT_OCR_PROVIDER_KIND=fake
export BID_AGENT_DATA_DIR=.bid-agent-data
uvicorn api.launch:create_deployment_app --factory --host 127.0.0.1 --port 8000
```

如果要接真实 OCR Provider，把 `BID_AGENT_OCR_PROVIDER_KIND` 改成 `http` 或 `vendor`，并补齐下面的 OCR 配置。

制品治理配置：

```bash
export BID_AGENT_ENVIRONMENT=production
export BID_AGENT_ARTIFACT_SCANNER=clamav
export BID_AGENT_CLAMAV_HOST=127.0.0.1
export BID_AGENT_CLAMAV_PORT=3310
export BID_AGENT_CLAMAV_TIMEOUT_SECONDS=5
export BID_AGENT_CLAMAV_MAX_SCAN_BYTES=104857600
export BID_AGENT_ARTIFACT_RETENTION_DAYS=7
export BID_AGENT_ENABLE_ARTIFACT_MAINTENANCE=true
export BID_AGENT_ARTIFACT_MAINTENANCE_POLL_INTERVAL_SECONDS=300
```

`noop` / `none` 扫描器仅在显式 development/test 的 PUBLIC_DEMO local 配置时可用。
生产 local、PRIVATE 和所有 S3 配置都必须接入真实扫描器；否则部署入口启动失败。
`BID_AGENT_ARTIFACT_SCANNER=clamav` 只在启动期校验配置，不主动连接 clamd；host 不能为空，
port 必须是 `1..65535`，timeout 必须为正数，`BID_AGENT_CLAMAV_MAX_SCAN_BYTES`
必须为正整数。未扫描、超过扫描大小限制、扫描器不可达、感染或扫描异常的
制品保持不可下载。维护任务会按项目执行过期清理和对象 reconciliation，也可由
受保护的 `/v1/operations/artifacts:reconcile` 手工触发。
`/v1/operations/artifacts/metrics` 只返回数量和状态，不返回文件内容、密钥或扫描报告。

检索治理配置：

```bash
export BID_AGENT_RETRIEVAL_MODE=keyword
```

`keyword` 是默认值，继续使用 SQLite 中已解析 blocks 的项目内关键词检索，不装配
embedding 或 vector store。显式设置为 `vector` 或 `hybrid` 时，部署入口必须同时配置
`BID_AGENT_EMBEDDING_PROVIDER_KIND`、`BID_AGENT_EMBEDDING_DIMENSION`、
`BID_AGENT_VECTOR_STORE_KIND` 和 `BID_AGENT_VECTOR_DIMENSION`，且两个 dimension 必须一致。
当前 build 可装配 `local_hash` embedding，也可通过 `http` / `vendor` 装配仓库定义的远端
embedding HTTP 契约。当前可实际查询的 vector store 仍只有 `memory`，它只允许
`PUBLIC_DEMO` 的 development/test 演练：

```bash
export BID_AGENT_RETRIEVAL_MODE=hybrid
export BID_AGENT_ENVIRONMENT=development
export BID_AGENT_EMBEDDING_PROVIDER_KIND=local_hash
export BID_AGENT_EMBEDDING_DIMENSION=32
export BID_AGENT_VECTOR_STORE_KIND=memory
export BID_AGENT_VECTOR_DIMENSION=32
```

使用远端 embedding 时还必须配置：

```bash
export BID_AGENT_EMBEDDING_PROVIDER_KIND=http
export BID_AGENT_EMBEDDING_ENDPOINT=https://embedding.internal.example.com
export BID_AGENT_EMBEDDING_MODEL_NAME=embedding-model
export BID_AGENT_EMBEDDING_TENANT_ID=tenant-a
export BID_AGENT_EMBEDDING_AUTH_TOKEN=...
export BID_AGENT_EMBEDDING_VENDOR_KEY=...
export BID_AGENT_EMBEDDING_TIMEOUT_SECONDS=30
```

`PRIVATE`、production 以及任何需要持久化索引的部署不得使用 `memory`、`fake`、`none`
作为 vector store；这些配置会在 `api.launch:create_deployment_app` 启动期失败。`qdrant`、
`milvus`、`pgvector` 目前只做启动期必填项校验（endpoint、collection、api key、dimension），
配置完整后仍会明确失败为当前 build 未实现，不会伪装成可用远端向量库。`/v1/projects/{id}/search`
请求体仍只接受 `query` 和 `top_k`，检索模式与 provider 配置只能来自启动期环境变量。

Tracing 治理配置：

```bash
export BID_AGENT_TRACE_PROVIDER_KIND=noop
```

当前仓库可装配本地轻量 trace provider，也可通过 `http` / `otlp` 装配远端 metadata-only
trace emitter。`api.launch:create_deployment_app` 不在 HTTP 请求体中接受 trace provider、
endpoint、headers、token 或 sampling 配置；这些只能来自启动期环境变量。

- 未设置 `BID_AGENT_TRACE_PROVIDER_KIND` 时，`PUBLIC_DEMO` 的 development/test 默认使用
  进程内 `noop`；`PRIVATE` 和 production 默认保持 tracing disabled，不装配 provider。
- `noop`、`logging`、`memory` 只允许 `PUBLIC_DEMO` development/test 演练。`memory` 只保存
  trace 名称、`project_id`、`request_id` 和属性键名；`logging` 也只输出这些元数据，不写正文、
  prompt、token、Authorization 头、provider payload 或 traceback。
- `http` / `otlp` 会在启动期要求 `BID_AGENT_TRACE_ENDPOINT`、
  `BID_AGENT_TRACE_TIMEOUT_SECONDS`、`BID_AGENT_TRACE_HEADERS` 和
  `BID_AGENT_TRACE_AUTH_TOKEN`。`BID_AGENT_TRACE_HEADERS` 不能包含 `authorization` 或
  `proxy-authorization`，认证 token 必须走独立 secret 变量。
- 远端 trace 配置会登记为 `ProviderKind.TRACE` 并进入启动期安全校验；PRIVATE 当前按既有
  `PRIVATE_TELEMETRY_ENABLED` 策略拒绝。PUBLIC_DEMO 配置完整后会装配 `HttpTraceProvider`；
  上报 payload 只包含 trace 名称、`project_id`、`request_id`、mode、data level 和属性键名，
  不包含正文、prompt、provider 原始响应、密钥、属性值或 Authorization header。

## 1.1 异步任务 Worker 与 fake Provider

异步任务 API 使用数据库中的 `task_runs` 表保存状态、幂等指纹、执行上下文摘要和租约信息：

```text
POST /v1/projects/{project_id}/tasks
GET  /v1/projects/{project_id}/tasks
GET  /v1/projects/{project_id}/tasks/{task_id}
POST /v1/projects/{project_id}/tasks/{task_id}:cancel
POST /v1/projects/{project_id}/tasks/{task_id}:recover
```

`api.main` 中的最小 `TaskWorker` 是 in-process daemon thread，仅用于 development/test
和本地演练。它具备数据库租约与 fencing，但不等价于跨进程可靠调度、持久队列或
exactly-once 执行；生产部署不得据此宣称任务已经可靠后台运行。

任务重试由服务端决定，使用有限指数退避并受最大延迟限制。客户端不能提交 provider、
endpoint、model、timeout 或 retry policy。当前异步 API 只管理通用 TaskRun，既有同步
解析、需求抽取、评分和导出链路不因该 Worker 自动改写。

开发测试可使用 network-free fake ContractProvider：

```python
from providers import FakeProviderRegistry
```

Fake Provider 支持成功、超时、临时失败、永久失败、策略拒绝、取消和无效响应；
development/test 之外不得将其作为生产 Provider。

容器化部署见第 6 节 Docker Compose。

## 2. OCR Provider 环境变量

当 `BID_AGENT_OCR_PROVIDER_KIND=http` 时，需要配置：

- `BID_AGENT_OCR_ENDPOINT`
- `BID_AGENT_OCR_PROVIDER_NAME`
- `BID_AGENT_OCR_PROVIDER_VERSION`
- `BID_AGENT_OCR_MODEL_NAME`
- `BID_AGENT_OCR_TIMEOUT_SECONDS`

可选项：

- `BID_AGENT_OCR_REQUEST_PATH`
- `BID_AGENT_OCR_API_KEY`
- `BID_AGENT_OCR_REGION`
- `BID_AGENT_OCR_ALLOW_HTTP`

当使用内网 HTTP Provider 时，PRIVATE 部署还可以按需配置：

- `BID_AGENT_PRIVATE_ALLOWED_DOMAINS`
- `BID_AGENT_PRIVATE_ALLOWED_CIDRS`

这些 allowlist 用逗号分隔，例如：

```bash
export BID_AGENT_PRIVATE_ALLOWED_DOMAINS="ocr.internal.example.com"
export BID_AGENT_PRIVATE_ALLOWED_CIDRS="10.0.0.0/8,192.168.0.0/16"
```

## 2.1 评分 Provider 与评分服务装配

评分服务的注入边界是 `create_app(scoring_service=...)`；`api/launch.py` 按模式装配它，路由层只拿到接口实例。

- `BID_AGENT_SCORING_PROVIDER_KIND` 未设置：不构造 `ScoringExtractionService`，`POST /v1/projects/{id}/scoring-runs` 与 `GET /v1/scoring-runs/{id}` 继续返回结构化 503 `SCORING_SERVICE_ERROR`（`message` 为 `scoring service is not configured`）。显式设置 `none` 或 `disabled` 只允许 `PUBLIC_DEMO` development/test；`PRIVATE` 或 production 会在启动期失败，不能把禁用配置当成生产评分实现。
- `BID_AGENT_SCORING_PROVIDER_KIND=fake`、`local` 或 `heuristic`：使用进程内的 `DeterministicScoringLLMProvider`（`providers/scoring_llm.py`），端点为 `local://deterministic-scoring-llm`，无外部 LLM 依赖。它只解析 `ScoringAgent` 已经放进 prompt 的 `TEXT_BLOCKS` / `TABLE_REFERENCES`，对形如 `20 分` 的行产出评分项，`source_refs.quote` 是原文行本身，因此仍然通过 `ScoringAgent` 的引用与分值校验；输出不依赖时钟或随机数，可复现。所有条目都带 `needs_review`，因为正则只能定位分值，不能判断评分规则。这些本地 provider 只允许 `PUBLIC_DEMO` development/test，`PRIVATE` 或 production 启动失败。
- `BID_AGENT_SCORING_PROVIDER_KIND=http` 或 `vendor`：部署入口先校验 `BID_AGENT_SCORING_ENDPOINT`、`BID_AGENT_SCORING_MODEL_NAME`、`BID_AGENT_SCORING_TENANT_ID`、`BID_AGENT_SCORING_AUTH_TOKEN`、`BID_AGENT_SCORING_VENDOR_KEY` 和 `BID_AGENT_SCORING_TIMEOUT_SECONDS`。配置完整后由 `HttpScoringLLMProvider` 调用仓库定义的稳定 HTTP 契约；缺项、非法 timeout/token/vendor key 或非法 endpoint 会稳定失败且不回显 secret。其他取值同样在启动时失败。
装配细节：

- Provider 以 `ProviderKind.LLM`、`DataRetention.NONE`、`telemetry_enabled=False` 写入 `RuntimeSecurityConfig`；本地 deterministic provider 使用 `DeploymentScope.PRIVATE`，远端 provider 按部署模式使用 PUBLIC 或 PRIVATE scope，因此启动期与任务期安全校验都覆盖它。
- `ScoringExtractionService` 复用 API 同一个 SQLite 数据库（`resolve_database_path(BID_AGENT_DATA_DIR)`），运行结果按 `project_id + extract_scoring + idempotency_key` 落库。
- HTTP 请求体只接受 `requirement_run_id`、`timeout_seconds` 和 `max_retries`；provider kind、backend、endpoint、model、prompt version、token、tenant 和 vendor key 都只能来自服务端启动配置。
- 远端 HTTP 请求固定为 `POST BID_AGENT_SCORING_ENDPOINT`，headers 包含 `Authorization: Bearer <BID_AGENT_SCORING_AUTH_TOKEN>`、`X-Bid-Agent-Tenant-ID`、`X-Bid-Agent-Vendor-Key`、`X-Bid-Agent-Provider: scoring` 和 `X-Bid-Agent-Model`。JSON body 由服务端构造，包含 `operation=extract_scoring`、`model_name`、`tenant_id`、`prompt_version`、`system_prompt`、`user_prompt`、`response_schema_name`、`response_schema_json`、`temperature`、`timeout_seconds`、`max_output_tokens` 和最小 execution context 元数据。
- 远端响应必须是 JSON object，`content` 字段必须是评分输出 envelope（JSON object 或 JSON string），结构为 `{"items": [...]}` 且每个 item 满足 `ScoringOutputEnvelope` / `ScoreItem` schema；`model_name`、token 计数和 `latency_ms` 可选。adapter 会先校验响应结构，再把 canonical JSON 交给现有 `ScoringAgent` 做 source ref、分值和去重校验。
- 超时与重试来自请求体的 `timeout_seconds` / `max_retries`；provider 超时与不可用会落成 `failed` 运行并持久化 `TIMEOUT` / `PROVIDER_UNAVAILABLE` 错误码，HTTP 仍是 200（运行本身创建成功）。
- 重复提交同一幂等键返回同一 `scoring_run_id` 与同一结果，不会重复调用 provider。
- 响应与错误体只包含 ID、状态、错误码和引用原文，不包含密钥、绝对路径、prompt 或堆栈。

演练启动：

```bash
export BID_AGENT_DEPLOYMENT_MODE=PUBLIC_DEMO
export BID_AGENT_OCR_PROVIDER_KIND=fake
export BID_AGENT_SCORING_PROVIDER_KIND=fake
export BID_AGENT_DATA_DIR=.bid-agent-data
uvicorn api.launch:create_deployment_app --factory --host 127.0.0.1 --port 8000
```

## 2.2 需求抽取 Provider 与服务装配

需求抽取服务的注入边界是 `create_app(requirement_service=...)`；`api/launch.py` 按模式装配它，路由层只拿到接口实例。

- `BID_AGENT_REQUIREMENT_PROVIDER_KIND` 未设置：不构造 `RequirementExtractionService`，`POST /v1/projects/{id}/requirement-runs` 继续返回结构化 503 `REQUIREMENT_SERVICE_UNAVAILABLE`。显式设置 `none` 或 `disabled` 只允许 `PUBLIC_DEMO` development/test；`PRIVATE` 或 production 会在启动期失败，不能把禁用配置当成生产需求抽取实现。
- `BID_AGENT_REQUIREMENT_PROVIDER_KIND=fake`、`local` 或 `heuristic`：使用进程内的 `DeterministicRequirementLLMProvider`（`providers/requirement_llm.py`），端点为 `local://deterministic-requirement-llm`，无外部 LLM 依赖。它只解析 `RequirementAgent` 已经放进 prompt 的文档块和表格引用，输出仍经过结构化 schema、source ref 和 quote 校验；所有条目都带 `needs_review`，因为本地规则只能定位义务，不能替代业务判断。这些本地 provider 只允许 `PUBLIC_DEMO` development/test，`PRIVATE` 或 production 启动失败。
- `BID_AGENT_REQUIREMENT_PROVIDER_KIND=http` 或 `vendor`：部署入口先校验 `BID_AGENT_REQUIREMENT_ENDPOINT`、`BID_AGENT_REQUIREMENT_MODEL_NAME`、`BID_AGENT_REQUIREMENT_TENANT_ID`、`BID_AGENT_REQUIREMENT_AUTH_TOKEN`、`BID_AGENT_REQUIREMENT_VENDOR_KEY` 和 `BID_AGENT_REQUIREMENT_TIMEOUT_SECONDS`。配置完整后由 `HttpRequirementLLMProvider` 调用仓库定义的稳定 HTTP 契约；缺项、非法 timeout/token/vendor key 或非法 endpoint 会稳定失败且不回显 secret。其他取值同样在启动时失败。
- Provider 以 `ProviderKind.LLM`、`DataRetention.NONE`、`telemetry_enabled=False` 写入 `RuntimeSecurityConfig`；本地 deterministic provider 使用 `DeploymentScope.PRIVATE`，远端 provider 按部署模式使用 PUBLIC 或 PRIVATE scope，因此启动期与任务期安全校验都覆盖它。
- HTTP 请求体只接受 `document_id`、`timeout_seconds` 和 `max_retries`；provider kind、backend、endpoint、model、prompt version、prompt、token、tenant 和 vendor key 都只能来自服务端启动配置。
- 远端 HTTP 请求固定为 `POST BID_AGENT_REQUIREMENT_ENDPOINT`，headers 包含 `Authorization: Bearer <BID_AGENT_REQUIREMENT_AUTH_TOKEN>`、`X-Bid-Agent-Tenant-ID`、`X-Bid-Agent-Vendor-Key`、`X-Bid-Agent-Provider: requirement` 和 `X-Bid-Agent-Model`。JSON body 由服务端构造，包含 `operation=extract_requirements`、`model_name`、`tenant_id`、`prompt_version`、`system_prompt`、`user_prompt`、`response_schema_name`、`response_schema_json`、`temperature`、`timeout_seconds`、`max_output_tokens` 和最小 execution context 元数据。
- 远端响应必须是 JSON object，`content` 字段必须是需求抽取输出 envelope（JSON object 或 JSON string），结构为 `{"requirements": [...]}` 且每个 item 满足 `RequirementOutputEnvelope` / `RequirementOutputItem` schema；`model_name`、token 计数和 `latency_ms` 可选。adapter 会先校验响应结构，再把 canonical JSON 交给现有 `RequirementAgent` 做 source ref、quote、去重和本地 `requirement_id` 生成校验。
- 超时会转成 `provider_timeout` 失败运行；连接失败、非 2xx、非法 JSON 和非法 schema 会转成 `provider_unavailable` 失败运行。失败结果和错误响应不包含 auth token、vendor key、Authorization header、prompt、招标正文、provider 原始响应、traceback 或内部 URL path/query。

演练启动：

```bash
export BID_AGENT_DEPLOYMENT_MODE=PUBLIC_DEMO
export BID_AGENT_OCR_PROVIDER_KIND=fake
export BID_AGENT_REQUIREMENT_PROVIDER_KIND=fake
export BID_AGENT_DATA_DIR=.bid-agent-data
uvicorn api.launch:create_deployment_app --factory --host 127.0.0.1 --port 8000
```

## 2.3 技术参数抽取 Provider 与服务装配

技术参数抽取服务的注入边界是 `create_app(technical_parameter_service=...)`；`api/launch.py` 按模式装配它，路由层只拿到接口实例。

- `BID_AGENT_TECHNICAL_PROVIDER_KIND` 未设置：不构造 `TechnicalParameterExtractionService`，`POST /v1/projects/{id}/technical-parameter-runs` 继续返回结构化 503 `TECHNICAL_PARAMETER_SERVICE_UNAVAILABLE`。显式设置 `none` 或 `disabled` 只允许 `PUBLIC_DEMO` development/test；`PRIVATE` 或 production 会在启动期失败，不能把禁用配置当成生产技术参数抽取实现。
- `BID_AGENT_TECHNICAL_PROVIDER_KIND=fake`、`local` 或 `heuristic`：使用进程内的 `DeterministicTechnicalParameterLLMProvider`（`providers/technical_parameter_llm.py`），端点为 `local://deterministic-technical-parameter-llm`，无外部 LLM 依赖。它只解析 `TechnicalParameterAgent` 已经放进 prompt 的文档块和表格引用，输出仍经过结构化 schema、source ref 和 quote 校验；所有条目都带 `needs_review`，因为本地规则只能定位参数，不能替代技术符合性判断。这些本地 provider 只允许 `PUBLIC_DEMO` development/test，`PRIVATE` 或 production 启动失败。
- `BID_AGENT_TECHNICAL_PROVIDER_KIND=http` 或 `vendor`：部署入口先校验 `BID_AGENT_TECHNICAL_ENDPOINT`、`BID_AGENT_TECHNICAL_MODEL_NAME`、`BID_AGENT_TECHNICAL_TENANT_ID`、`BID_AGENT_TECHNICAL_AUTH_TOKEN`、`BID_AGENT_TECHNICAL_VENDOR_KEY` 和 `BID_AGENT_TECHNICAL_TIMEOUT_SECONDS`；旧的 `BID_AGENT_TECHNICAL_PARAMETER_*` 名称仍兼容。配置完整后由 `HttpTechnicalParameterLLMProvider` 调用仓库定义的稳定 HTTP 契约；缺项、非法 timeout/token/vendor key 或非法 endpoint 会稳定失败且不回显 secret。`PRIVATE` 和 production 都可以使用这条远端链路，前提是启动期安全校验通过。其他取值同样在启动时失败。
- Provider 以 `ProviderKind.LLM`、`DataRetention.NONE`、`telemetry_enabled=False` 写入 `RuntimeSecurityConfig`，因此启动期与任务期安全校验都覆盖它。
- HTTP 请求体只接受 `document_id`、`timeout_seconds` 和 `max_retries`；provider kind、backend、endpoint、model、prompt version、token、tenant 和 vendor key 都只能来自服务端启动配置。

演练启动：

```bash
export BID_AGENT_DEPLOYMENT_MODE=PUBLIC_DEMO
export BID_AGENT_OCR_PROVIDER_KIND=fake
export BID_AGENT_TECHNICAL_PROVIDER_KIND=fake
export BID_AGENT_DATA_DIR=.bid-agent-data
uvicorn api.launch:create_deployment_app --factory --host 127.0.0.1 --port 8000
```

## 2.4 导出审批口令

`GET /v1/projects/{id}/export` 经过 `PolicyEngine.authorize_export`。审批口令由 `BID_AGENT_EXPORT_APPROVAL_TOKEN` 提供，注入边界是 `create_app(export_approval=...)`，`api/launch.py` 在启动期从环境构造并校验它。

- 未设置：`PUBLIC_DEMO` 项目（策略 `OPTIONAL`）照常导出；`PRIVATE` 项目（策略 `REQUIRED`）一律拒绝，返回结构化 403 `EXPORT_APPROVAL_REQUIRED`。这是 fail-closed 默认值。
- 已设置：客户端在导出请求上带 `x-export-approval` 头，值与配置一致才放行，比对是常量时间比对。前端项目面板提供「导出审批口令」输入框，只留在内存，不写 localStorage。
- 非法值在启动期失败：少于 16 个字符、带首尾空白或含不可打印字符时抛 `ExportApprovalConfigError`，不会带着被忽略的配置启动。
- 口令请从密钥管理注入，不要写进镜像、`docker-compose.yml` 或共享的 `.env`。
- 项目删除与导出审批都会写 `audit_events`；审计不可写时删除返回结构化 503 `AUDIT_UNAVAILABLE` 且不清理任何数据，导出只记 warning 并继续。审计读取入口是 `GET /v1/projects/{id}/audit-events`。

## 2.5 审计保留与归档

审计保留窗口由 `BID_AGENT_AUDIT_RETENTION_DAYS` 提供（单位：天，1 到 3650）。默认未设置，未设置就什么都不做，不套用默认窗口。

## 2.6 可审计导出制品

导出运行使用 SQLite 保存不可变快照和制品元数据，本地制品位于数据目录下的项目隔离 `exports/` 子目录。文件先写临时文件，再通过原子替换发布；下载前重新校验项目归属和 SHA-256。

本地文件存储只适合单机开发与验收，不是生产对象存储。生产环境必须替换为项目隔离的内网对象存储，并补充恶意文件扫描、加密、备份、保留/过期策略和运维告警。`FINAL` 仅表示系统审核条件满足，不构成法律或商务批准。

本地制品默认保留 7 天。制品清理和一致性检查通过显式 API 执行，调用方应提供项目 ID 和已认证的 `project.export` 权限：

```bash
curl -X POST \
  http://127.0.0.1:8000/v1/projects/{project_id}/export-artifacts:reconcile
```

响应只返回 `checked`、`expired`、`missing`、`orphaned`、`hash_mismatch`、`cleaned` 和 `failed` 等统计。该接口只扫描受控的项目导出目录，使用 realpath/resolve 边界校验；它不是自动调度、备份或生产灾备方案，生产环境应由部署方调度并接入内网对象存储和告警。

导出中心前端提供 `PROJECT_JSON`、`RESPONSE_MATRIX_XLSX` 和 `REVIEW_REPORT_DOCX`。DOCX 是基于不可变快照的辅助审核报告，不是最终投标文件。`FINAL` 与 `DRAFT` 都需要遵守系统的法律/商务边界，DRAFT 明确显示“内部草稿，非投标承诺”。

过期事件不被删除，只被搬进同库冷表 `audit_events_archive`，读取入口对两张表取并集，所以删除审计在归档后仍然可读，只是响应里 `archived` 为 `true`。

## 2.7 生产对象存储

制品通过 `ArtifactStorageProvider` 访问。默认 `local` 继续把文件放在数据目录的项目隔离 `exports/` 下；生产环境可切换为 S3 兼容对象存储：

```bash
export BID_AGENT_ARTIFACT_STORAGE=s3
export BID_AGENT_S3_ENDPOINT_URL=https://s3.internal.example
export BID_AGENT_S3_BUCKET=bid-agent-artifacts
export BID_AGENT_S3_REGION=cn-north-1
export BID_AGENT_S3_PREFIX=bid-agent
export BID_AGENT_S3_PRESIGN_SECONDS=300
export BID_AGENT_S3_CONNECT_TIMEOUT_SECONDS=5
export BID_AGENT_S3_READ_TIMEOUT_SECONDS=30
export BID_AGENT_S3_MAX_ATTEMPTS=3
```

`BID_AGENT_S3_ENDPOINT_URL`、`BID_AGENT_S3_BUCKET` 和 `BID_AGENT_S3_REGION` 是 S3 模式启动必填项；`BID_AGENT_S3_PRESIGN_SECONDS`、连接/读取 timeout 和 `BID_AGENT_S3_MAX_ATTEMPTS` 如果配置非法，也会在 `api.launch:create_deployment_app` 启动期失败，不等到 export/download 请求路径。

访问密钥通过部署平台 Secret 注入 `BID_AGENT_S3_ACCESS_KEY_ID` 和 `BID_AGENT_S3_SECRET_ACCESS_KEY`，不得写入镜像、仓库或普通日志；如果运行环境使用云身份，则必须显式提供对应的身份环境变量。S3 endpoint 会进入启动期 Provider 安全校验；PRIVATE 环境必须将其配置为允许的内网地址。启动期错误只指向配置变量，不回显 credential、bucket 内部路径、本地绝对路径或 storage key。

下载请求仍先由服务端执行项目归属、`project.export`、运行状态、过期、对象大小和 SHA-256 校验。S3 模式校验成功后只返回短时 `307` 预签名地址，不向客户端暴露 bucket、内部路径或长期公开 URL；本地模式保持原始文件响应。

对象写入失败或扫描未通过会删除已上传对象并将运行标记为 `FAILED`。导出请求返回结构化 503 `EXPORT_SERVICE_UNAVAILABLE`，不回显 traceback、本地路径、bucket、object key、凭据或扫描器原始响应。过期清理、孤立对象 reconciliation 和项目删除均通过 Provider 执行，数据库中的 `storage_key` 仍是项目隔离的相对 key，不保存绝对路径。

仓库没有调度器，归档是显式维护命令：

```bash
BID_AGENT_DATA_DIR=.bid-agent-data BID_AGENT_AUDIT_RETENTION_DAYS=180 python -m cli.audit_retention
```

输出是一行 JSON，例如：

```json
{"action": "audit-retention", "archived": 3, "archived_events": 3, "batch_size": 500, "batches": 1, "database_filename": "app.sqlite3", "dry_run": false, "expired_before_run": 3, "live_events": 2, "result": "succeeded", "retention_days": 180}
```

- 只包含计数与设置项，没有 `event_id`、项目名、绝对路径或凭据。
- `--dry-run` 只报告过期数量，不搬迁；`--retention-days` 覆盖环境变量；`--batch-size` 调整单事务搬迁条数。
- 未配置窗口时返回 `{"result": "not_configured", "reason": "AUDIT_RETENTION_NOT_CONFIGURED", "archived": 0}` 并以退出码 1 结束；窗口非法时输出 `AUDIT_RETENTION_INVALID_CONFIG` 并以退出码 2 结束。两种情况都不搬迁任何事件。
- 命令幂等：重复执行只会搬 0 条。需要周期执行时，由部署方的调度器（cron、systemd timer、K8s CronJob）调用它。

## 3. 数据目录与数据库初始化

默认数据目录是 `.bid-agent-data/`，容器部署中是 `/var/lib/bid-agent`。仓库里的 `ProjectRepository` 和 `DocumentRepository` 在实例化时会自动执行 SQLite migration，所以启动应用本身就会把数据库初始化到当前 schema。

容器部署应该把迁移作为显式前置步骤，不要依赖应用启动时的隐式迁移，避免 API 和 worker 同时首启时互相竞争建表：

```bash
BID_AGENT_DATA_DIR=.bid-agent-data python -m cli.migrate
```

输出是一行 JSON，例如：

```json
{"action": "migrate", "database_filename": "app.sqlite3", "result": "succeeded", "schema_version": 9}
```

这条输出只包含 schema 版本、数据库文件名和结果，不包含绝对路径、连接串或凭据。也可以用 `--data-dir` 显式覆盖目录。

## 4. 探针配置

### Liveness

```bash
curl http://127.0.0.1:8000/health
```

预期：

```json
{"status":"ok"}
```

### Readiness

```bash
curl http://127.0.0.1:8000/ready
```

预期返回结构化快照，至少包含：

- `status`
- `database`
- `ocr_worker.enabled`
- `ocr_worker.running`
- `ocr_worker.thread_alive`
- `ocr_worker.stop_requested`
- `ocr_worker.last_error_type`

`/ready` 不返回正文、SQL、堆栈或 provider 原始响应。

## 5. OCR worker 生命周期

`BID_AGENT_ENABLE_OCR_WORKER=1` 时，worker 会在 FastAPI `lifespan` 中启动，并在进程退出时停止。

建议的演练方式：

```bash
export BID_AGENT_DEPLOYMENT_MODE=PUBLIC_DEMO
export BID_AGENT_OCR_PROVIDER_KIND=fake
export BID_AGENT_ENABLE_OCR_WORKER=1
uvicorn api.launch:create_deployment_app --factory --host 127.0.0.1 --port 8000
```

然后检查：

- `/ready` 中 `ocr_worker.enabled` 为 `true`、`running` 为 `true`、`thread_alive` 为 `true`
- 进程退出时出现 uvicorn 的 `Application shutdown complete`，且退出后 `/ready` 不再可达
- `SIGTERM` 后不会在日志里泄漏正文或 provider 原始响应

关于日志判据：`worker_started` 与 `worker_stopped` 是 `application/ocr_worker.py` 用 `logger.info` 输出的结构化事件。uvicorn 只配置自己的 logger，应用 logger 沿用根 logger 的默认 `WARNING` 级别，因此**默认配置下这两条 INFO 事件不会出现在 stdout / 容器日志里**；只有 `logger.warning` / `logger.error` 级别的事件（例如 `ocr worker stop timed out`、`ocr worker failed to execute task`）默认可见。要把这两条事件作为判据，必须先显式把应用 logger 调到 `INFO`（例如通过 `logging.basicConfig(level=logging.INFO)` 或 uvicorn 的 `--log-config`），这属于部署方自己的日志配置，仓库不预设。所以本文档统一以 `/ready` 的运行态快照作为 worker 生命周期判据。

## 6. Docker Compose 部署

仓库提供 `Dockerfile` 和 `docker-compose.yml`，把部署拆成三个角色，共用同一个镜像 `bid-agent:local` 和同一个 named volume `bid-agent-data`。

### 6.1 角色边界

- `migrate`：一次性任务，执行 `python -m cli.migrate`，`restart: "no"`。API 和 worker 都通过 `depends_on.condition: service_completed_successfully` 等它成功退出。
- `api`：`BID_AGENT_ENABLE_OCR_WORKER=0`，只提供 HTTP 接口，映射到 `127.0.0.1:8000`，healthcheck 打 `/health`。
- `worker`：`BID_AGENT_ENABLE_OCR_WORKER=1`，跑同一个 ASGI 应用但只用于承载 OCR worker 和自身探针，不发布主机端口，healthcheck 打 `/ready`。

数据库和文档存储都在 `bid-agent-data` 这一个 volume 上，三个角色挂到同一路径 `/var/lib/bid-agent`，所以 lease、takeover 和 fencing 对所有副本可见。

### 6.2 配置与 Secret 注入

```bash
cp .env.example .env
```

`.env` 已被 `.gitignore` 排除，仓库里只提供 `.env.example`。三个服务都声明了 `env_file: - .env` 且没有 `required: false`，所以 `.env` 是启动的硬前置条件：不先执行上面的 `cp` 命令，`docker compose` 会因为缺少 `.env` 直接失败。2026-08-25 的容器运行时验收就是按这一步先在本地生成 `.env`（未提交、无真实凭据）后才启动的。

规则：

- 镜像里不写任何密钥；`Dockerfile` 和 `docker-compose.yml` 都不出现 `BID_AGENT_OCR_API_KEY`。
- `.env.example` 只列出变量名并注释掉，不赋值。
- 真实密钥通过编排平台的 secret 机制注入进程环境，或写入未提交的本地 `.env`。
- `/health`、`/ready`、迁移输出和 worker 日志都不回显凭据。

### 6.3 首次部署

```bash
docker compose build
docker compose up -d
docker compose up -d --scale worker=2
```

检查：

```bash
docker compose ps
curl -s http://127.0.0.1:8000/health
curl -s http://127.0.0.1:8000/ready
docker compose logs migrate
docker compose logs worker
```

预期：`migrate` 已退出且 exit code 为 0，`api` 的 `/ready` 中 `ocr_worker.enabled` 为 `false`，两个 worker 副本各自 `healthy` 且容器内 `/ready` 的 `ocr_worker.running` 为 `true`。不要用容器日志里的 `worker_started` 作为判据，原因见第 5 节末尾：该事件是 INFO 级，默认日志配置下不输出。

worker 副本的运行态可以这样确认：

```bash
docker compose exec worker python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/ready', timeout=3).read().decode())"
```

### 6.4 升级

```bash
docker compose build
docker compose run --rm migrate
docker compose up -d --no-deps --scale worker=2 api worker
```

先构建，再单独跑一次迁移，最后滚动替换 API 和 worker。迁移是幂等的，重复执行返回同一 schema 版本。

### 6.5 停止与恢复

```bash
docker compose stop
docker compose start
```

`docker compose down` 会删除容器但保留 `bid-agent-data` volume；只有显式 `docker compose down -v` 才会删除数据，这是不可逆操作，执行前必须确认。

worker 副本被 kill 后，`restart: unless-stopped` 会重启它。重启后的副本会接管自己或其他副本留下的过期 `RUNNING` lease，`attempt_count` 递增，旧持有者的写回被 fencing 拒绝。

### 6.6 排障

- `migrate` 失败：先看 `docker compose logs migrate`。常见原因是 volume 权限或 `BID_AGENT_DATA_DIR` 不一致。
- `api` 或 `worker` 启动即退出：通常是启动期安全校验拒绝。`BID_AGENT_DEPLOYMENT_MODE` 未设置会直接失败；PRIVATE 模式下 OCR endpoint 不在 `BID_AGENT_PRIVATE_ALLOWED_DOMAINS` / `BID_AGENT_PRIVATE_ALLOWED_CIDRS` 内会抛 `PRIVATE_ENDPOINT_NOT_ALLOWED`。
- `/ready` 里 `ocr_worker.last_error_type` 非空：worker 线程遇到过异常。日志里只有结构化字段和错误类型，不含正文或 provider 原始响应。
- OCR 任务长期停在 `RUNNING`：确认至少有一个 worker 副本 `running` 为 `true`，并检查 lease 是否已过期待接管。
- 任务重复执行：确认所有副本挂的是同一个 volume；不同 volume 会让 lease 失去互斥意义。
- `docker compose build` 报 `error listing credentials - err: exec: "docker-credential-desktop": executable file not found in $PATH`：Docker Desktop 的凭据助手不在当前 shell 的 `PATH` 里。把 `~/.docker/bin` 加入 `PATH` 后即可，不需要改仓库配置。
- `docker compose build` 报 `failed to dial gRPC: ... header key "x-docker-expose-session-sharedkey" contains value with non-printable ASCII characters`：BuildKit 会把构建上下文的绝对路径放进 HTTP/2 header，而本仓库目录名含非 ASCII 字符（`标书agent`）。绕过方式是用 classic builder：`DOCKER_BUILDKIT=0 COMPOSE_DOCKER_CLI_BUILD=0 docker compose build`；根治方式是把仓库放到纯 ASCII 路径下。这是工具链限制，不是 `Dockerfile` 的问题。
- 拉取 `python:3.12-slim` 报 `failed to fetch anonymous token: ... context deadline exceeded`：到 `auth.docker.io` 的出口不稳定，重试即可（本轮第 3 次重试成功），或改用内网镜像仓库。

## 7. 已验证与未验证

### 7.1 进程级已真实验证

- `python -m cli.migrate` 在全新数据目录上创建数据库并返回 `schema_version = 7`；重复执行结果一致；作为独立子进程命令执行成功。
- 迁移输出不含绝对路径。
- 两个进程分别以 API 角色和 worker 角色启动、共享同一数据目录：API 的 `/ready` 显示 `ocr_worker.enabled = false`，worker 的 `/ready` 显示 `enabled = true`、`running = true`。
- 停止 worker 进程后 API 进程的 `/health` 和 `/ready` 仍然正常，worker 端口关闭；两个进程都走完 `Application shutdown complete`。
- 两个 worker 副本竞争同一个 `PENDING` task 时只有一个成功执行，provider 只被调用一次，`attempt_count = 1`。
- 崩溃副本留下的过期 lease 被重启副本接管并完成，`attempt_count = 2`。
- 被 fence 的副本无法再 claim 或 takeover 活跃 lease，不会写入 blocks。

### 7.2 镜像内容与 Compose 配置已静态验证

在没有 Docker 的前提下，用以下方式验证了镜像和 Compose 配置本身，而不是容器运行时：

- **构建上下文模拟**：把 `Dockerfile` 中 `COPY` 的那一组路径（且仅这一组）复制到临时目录，在其中执行真实的 `pip install`，9 个包全部安装成功。这说明 `RUN pip install --no-cache-dir .` 不会因为漏 `COPY` 而失败。
- **容器命令可执行性**：在仓库目录之外、只把上述安装产物加入 `PYTHONPATH` 的条件下执行两个容器命令：
  - `python -m cli.migrate` 输出 `schema_version = 7` 并建库，重复执行结果一致；
  - `api.launch:create_deployment_app` 工厂可导入并暴露 `/health` 与 `/ready`，`BID_AGENT_ENABLE_OCR_WORKER=0` 时 `app.state.ocr_worker` 为 `None`。
  - 这说明镜像里被 `COPY` 的内容足够支撑两个角色启动，不依赖仓库中未进入镜像的文件。
- **Compose 配置结构**：`docker-compose.yml` 可被 YAML 解析，且断言了三个角色、`migrate` 的 `restart: "no"` 与 `command`、`api` 与 `worker` 的 `service_completed_successfully` 门控、worker 角色开关互斥、只有 `api` 发布主机端口、三个角色挂同一 volume 与同一 `BID_AGENT_DATA_DIR`、探针路径与 `restart: unless-stopped`。
- **Dockerfile COPY 路径**：全部存在于仓库中。
- `Dockerfile`、`docker-compose.yml`、`.env.example` 不包含被赋值的密钥变量。

对应测试：`tests/test_deployment_compose.py`。Compose 结构断言依赖 PyYAML；PyYAML 当前只是传递依赖，未声明在 dev 依赖里，因此这几条断言在缺少 PyYAML 的环境会被 skip 而不是失败。最近一轮复核的环境中 PyYAML 6.0.3 在位，这 6 条断言真实执行、未被 skip。

进程级与静态复核的完整命令记录见 `docs/acceptance-report.md` 第 17 节。

### 7.3 仍未验证及原因

容器运行时已在 Docker Desktop 4.87.0 / Engine 29.7.2（darwin/arm64）上真实验收，结果见 7.6。截至该轮，仍未验证的只剩：

- `restart: unless-stopped` 在**异常退出**后的自动重启：无法在本环境触发。`docker kill` / `docker stop` 属于用户主动停止，按 Docker 语义 `unless-stopped` 有意不重启（实测 exit 137、`RestartCount=0`，符合预期）；而容器内 `kill -9 1` 对 PID namespace 的 init 进程无效，因此构造不出真正的异常退出。策略本身已在 `docker inspect` 中确认为 `unless-stopped`。
- `docker compose down`：本轮按约束未执行，避免误删容器与 volume。
- Kubernetes 探针与滚动升级：本阶段按约定只落地 Compose。
- 真实 PRIVATE 网络出口阻断：只有应用级启动校验。
- 真实 OCR 厂商 Provider：本轮只用 `fake` provider 和合成 PDF。
- BuildKit（`docker buildx`）构建路径：见 6.6 排障最后一条，因仓库绝对路径含非 ASCII 字符而失败，本轮改用 classic builder 构建同一 `Dockerfile`。

### 7.4 本地 SQLite 的版本控制状态

`.bid-agent-data/app.sqlite3` 曾在更早的提交中被 git 跟踪，`.gitignore` 新增的 `.bid-agent-data/` 对已跟踪文件无效。现状：

- 已通过索引删除（`git rm --cached`）取消跟踪，`git ls-files .bid-agent-data` 输出为空。
- 该删除记录目前仍停留在暂存区，**尚未提交**。
- 本地 SQLite 文件仍然保留，内容未被修改、覆盖或重建。
- 历史提交中仍然存在该文件内容；本轮没有执行任何历史重写（`git filter-repo` / BFG / force push）。

要让取消跟踪生效到远端仍需一次提交；要从历史中彻底移除该 blob 则需要历史重写，属于不可逆操作，需单独评估。

### 7.5 观察与后续维护项

以下两项只是观察，本轮未修改任何代码或配置：

- `pyproject.toml` 的 `[tool.setuptools.packages.find].include` 含 `export*`，但 `Dockerfile` 不 COPY `export/`。当前无影响：`export/` 是空目录、未被 git 跟踪，且镜像内容中没有任何 `import export`。一旦 `export/` 落地代码，镜像会静默缺包，运行时才暴露 ImportError。
- `.dockerignore` 的 `__pycache__/` 是根级 pattern，Docker 不做隐式递归匹配，因此 9 个包目录内的嵌套 `__pycache__` 仍会进入镜像。只是体积噪音，不影响构建或运行；要排掉需写成 `**/__pycache__`。

### 7.6 容器运行时已真实验证（2026-08-25，Docker Desktop 4.87.0 / Engine 29.7.2，darwin/arm64）

以下每一条都由实际执行的命令与输出支撑，命令记录见 `docs/acceptance-report.md` 第 18 节：

- `docker compose config` 渲染通过，三个服务、门控、端口、volume 与探针与配置文件一致。
- `docker compose build` 构建出 `bid-agent:local`（304MB）。构建上下文 345.2kB，说明 `.dockerignore` 生效。
- `docker compose up -d` 在全新 volume `agent_bid-agent-data` 上完成首次部署：`migrate` 先运行并以 exit code 0 退出，输出 `{"action": "migrate", "database_filename": "app.sqlite3", "result": "succeeded", "schema_version": 7}`。
- `depends_on.condition: service_completed_successfully` 真实生效：`up` 过程中 API 与 worker 处于 `Waiting`，直到 `migrate` 退出后才 `Starting`。
- Compose healthcheck 真实通过：`api` 与 `worker` 均为 `healthy`，`FailingStreak=0`，`Health.Log` 有多次实际执行记录。
- 角色边界在容器内成立：宿主机 `curl 127.0.0.1:8000/ready` 显示 `ocr_worker.enabled=false`；worker 容器内 `/ready` 显示 `enabled/running/thread_alive` 均为 `true`。
- `docker compose up -d --scale worker=2` 起两个 worker 副本，都是 `healthy`，未发生端口冲突（worker 不发布主机端口）。
- 容器级并发与 lease：通过宿主机 HTTP 接口播种一个 `PENDING` OCR task 后，只有一个副本 claim 到（`attempt_count=1`，另一副本无执行记录）。
- 容器级 takeover：kill 掉持有 lease 的副本、重新拉起后，过期 lease 被接管，`attempt_count` 从 1 变为 2，`lease_owner` 换成新的 worker id。
- 容器级 fencing：用 `docker compose run --rm --no-deps worker` 起一个一次性容器，以陈旧 owner 身份对活跃 lease 调用 `claim_ocr_task_running` 与 `takeover_ocr_task_running`，两者都返回 `None`，`lease_owner` 未变。
- Docker named volume 上的 SQLite 并发：3 个容器同时读写同一 volume 上的 `app.sqlite3`，claim 互斥成立，`PRAGMA integrity_check` 为 `ok`。
- `docker compose run --rm migrate` 在已有 volume 上重复执行，输出与首次一致（幂等）。
- `docker compose stop` / `docker compose start`：全部容器停止后重启仍 `healthy`，volume 数据保留（`projects=1`、`ocr_tasks=1`、schema 版本 7、完整性 `ok`）。
- 容器日志无凭据与正文泄漏：4 个容器的 `api_key` / `BID_AGENT_OCR_API_KEY` / `Traceback` / `password` / `secret` 命中数均为 0。

本轮 OCR 执行使用 `fake` provider 且未配置任何预置响应，因此 task 会按预期以失败结束——验证到的是容器级的 claim 互斥、attempt 计数、takeover 与 fencing，**不是**成功的 OCR 产出。

本轮全程未执行 `docker compose down`、`down -v`、`docker system prune` 或 `docker volume prune`。
