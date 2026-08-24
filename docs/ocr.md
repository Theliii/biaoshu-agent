# OCR 接入说明

本文说明仓库当前 OCR 接入边界、配置方式和失败语义。

## 目标

- 业务层只依赖 `providers.OCRProvider` 和内部的 `OcrRecognitionResult`
- 真实厂商 HTTP 细节只保留在 `providers/ocr_adapter.py`
- `api/`、`application/` 和 `infrastructure/` 不直接接触厂商 SDK 响应

## Provider 选择

通过环境变量显式选择 OCR Provider：

- `BID_AGENT_OCR_PROVIDER_KIND=http`
- `BID_AGENT_OCR_PROVIDER_KIND=fake`

`fake` 仅用于测试或本地显式配置，不应作为生产默认值。

### HTTP Provider 配置

当 `BID_AGENT_OCR_PROVIDER_KIND=http` 时，还需要配置：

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

HTTP provider 的超时、重试次数和 backoff 由服务层配置控制，不会自动放大到无限重试。当前实现对 timeout、network failure、429 和部分明确可恢复的 5xx 才会重试，401/403、配置错误和响应格式错误不会重试。

示例：

```bash
export BID_AGENT_OCR_PROVIDER_KIND=http
export BID_AGENT_OCR_ENDPOINT="https://ocr.example.internal"
export BID_AGENT_OCR_PROVIDER_NAME="vendor-ocr"
export BID_AGENT_OCR_PROVIDER_VERSION="2026.08"
export BID_AGENT_OCR_MODEL_NAME="ocr-model"
export BID_AGENT_OCR_TIMEOUT_SECONDS=30
export BID_AGENT_OCR_REQUEST_PATH="/v1/ocr/recognize"
```

服务层 retry 配置当前由 `DocumentServiceConfig` 控制：

- `max_ocr_attempts`
- `ocr_retry_attempts`
- `ocr_retry_backoff_seconds`
- `ocr_retry_backoff_max_seconds`

这些值都经过范围校验，避免长时间阻塞 HTTP 请求。

## 请求与响应

HTTP adapter 会把本地文件读成 base64，并发送以下最小请求信息：

- `document_id`
- `file_type`
- `content_base64`
- `model_name`
- `region`
- `execution_context`

服务端返回的内容会被收敛成 `OcrRecognitionResult`：

- `document_id`
- `pages`
- `blocks`
- `provider_name`
- `provider_version`
- `request_id`

## 错误语义

HTTP adapter 会把 provider 失败稳定映射为可诊断错误码：

- `NETWORK_FAILURE`
- `AUTHENTICATION_FAILED`
- `RATE_LIMITED`
- `SERVICE_UNAVAILABLE`
- `INVALID_RESPONSE`
- `EMPTY_RESULT`
- `INVALID_PAGE_NUMBER`
- `DUPLICATE_BLOCK_ID`
- `INVALID_CONFIDENCE`

`application.document_service.run_ocr_task()` 的语义是：

- provider 超时、网络失败或厂商返回错误时，会在 retry 上限内重试
- 达到重试上限后，task 进入 `FAILED`
- provider 返回无效响应、空结果或校验失败时，task 进入 `FAILED`
- 失败后不会写入半截 blocks
- 只有任务不存在、状态非法或策略未授权这类前置错误才直接抛出异常

OCR worker 是一个默认关闭的、进程内的 SQLite polling worker。启用后，它会在 FastAPI `lifespan` 中启动并退出，轮询 `ocr_tasks`，对 `PENDING` 任务做原子 claim，对过期 `RUNNING` 任务做 takeover，并用 `lease_owner` 和 `lease_expires_at` fencing 写回结果。worker 重启后会优先恢复 task 自带的 `execution_context_json`，只有历史记录缺失该字段时才回退到 `PolicyEngine` 重新构建上下文。worker 的异常日志只保留结构化字段，不记录 traceback、正文或 provider 原始响应。这里没有 Redis、Celery、外部队列或 broker。

应用同时暴露一个轻量 `GET /ready` 就绪检查，用来查看数据库初始化是否完成以及 OCR worker 是否处于运行、停止或最近失败状态。这个接口只返回结构化快照，不包含正文、堆栈、SQL 或 provider 细节。

执行日志只记录这些结构化字段：

- `task_id`
- `project_id`
- `provider`
- `attempt`
- `duration_ms`
- `result`

日志不会记录 OCR 正文、绝对路径、凭据、原始响应或 traceback。

## 状态机

OCR 任务使用 `OcrTaskStatus`：

- `PENDING`: task is created and waiting to be claimed or completed
- `RUNNING`: task has been atomically claimed for execution
- `SUCCEEDED`: OCR output has been validated and persisted
- `FAILED`: OCR execution or validation failed

允许的迁移：

- `PENDING -> RUNNING`
- `PENDING -> SUCCEEDED`
- `PENDING -> FAILED`
- `RUNNING -> SUCCEEDED`
- `RUNNING -> FAILED`
- `FAILED -> PENDING` only through explicit retry

拒绝的迁移：

- `SUCCEEDED` cannot be started, failed, or retried
- Only `FAILED` tasks can be retried
- Non-retryable `FAILED` tasks cannot be retried
- Tasks whose `attempt_count` has reached `max_ocr_attempts` cannot be retried

## 幂等与重试

- OCR 创建按 `document_id + idempotency_key` 幂等
- 同一文档最多只能有一个未完成 OCR task
- `PENDING` 任务使用原子 claim 进入 `RUNNING`
- 已 `SUCCEEDED` 的任务重复完成时直接返回存储结果，不重写 blocks
- retry 会重新校验文档归属、策略和 runtime provider 安全配置
- retry 只允许重试 `FAILED` 且可重试的 task
- retry 只会覆盖当前 task 的状态，不会留下部分 blocks

## 原子持久化

OCR 完成前会先校验：

- page text
- duplicate page numbers
- generated blocks
- block ownership
- block type
- task metadata
- block id uniqueness

repository 在单个 SQLite 事务里写入：

- delete old parsed blocks and tables for the document
- insert all OCR blocks
- update the document to `PARSED`
- update the OCR task to `SUCCEEDED` with provider metadata and result summary

如果校验失败，事务不会开始；如果事务内写入失败，SQLite 回滚部分写入。

## 项目隔离

- create/start/retry/complete/fail/get 全部按 project scope 执行
- HTTP routes 只接受显式 `project_id`，并拒绝跨项目访问
- 请求体不能覆盖 `project_id`、`document_id`、provider 身份、deployment mode、`attempt_count` 或内部 task status
- Pydantic request models 使用 `extra="forbid"`

## 测试约定

- `tests/test_ocr_adapter.py` 覆盖 HTTP 转换、错误映射、失败落库和策略拒绝
- `FakeOCRProvider` 只用于测试或明确的本地注入
- 不要在测试里连接真实厂商服务
- 生产实现目前还没有 Redis/Celery 式异步队列、KMS/密钥管理服务或真实生产环境验证
- 文档不应声称已实现更完整的隐私、区域、审计或合规能力
