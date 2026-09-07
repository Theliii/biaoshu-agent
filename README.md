# 标书agent

面向政企招投标场景的 Python + TypeScript 工程。当前仓库已经完成了一个可本地运行的“安全边界 + 文档解析 + 检索/评分/需求/技术参数闭环 + 项目级 AnalysisRun + React 工作台”版本：后端提供 FastAPI 路由，前端提供本地工作台用于项目管理、文档上传、OCR 任务、搜索、评分、导出和审计查看。

这仍然不是完整产品。仓库已经包含若干 Provider 适配器、认证/授权骨架和本地/部署两套启动入口，但真实生产环境里的 LLM/OCR/Embedding/Reranker/ObjectStorage/VectorStore/Trace Provider 组合、密钥管理和生产级治理仍需要按部署环境继续配置和硬化。

## 项目进度总览

- Phase 0 安全与骨架：已完成。`PolicyEngine`、不可变 `ExecutionContext`、启动期安全校验、审计、删除基础链路已经落地。
- Phase 1 文档解析闭环：已完成。公开/合成文档上传、本地 PDF/DOCX 解析、blocks/tables 落库、OCR 任务状态机和本地 worker 已可用。
- Phase 2 核心分析 Agent：已完成。评分项抽取、需求项抽取、技术参数抽取和项目级 AnalysisRun 编排已经落地，支持多文档选集、子运行复用和确定性评分聚合。
- Phase 3 规则校验与 Review：部分完成。响应矩阵、确定性规则校验、人工审核状态机（含审核历史、乐观锁）和 ReviewAgent 已落地，生产级认证授权仍待补齐。
- Phase 4 导出与恢复：部分完成。项目 JSON、响应矩阵 XLSX、审核报告 DOCX、不可变快照、导出运行、权限下载、审计、7 天本地制品过期和 reconciliation 已实现；AnalysisRun 阶段级 checkpoint 恢复和子运行复用已补齐，对象存储和完整跨组件 checkpoint 恢复仍未完成。

## 当前能力

按模块看，当前已经实现或有真实测试覆盖的能力如下：

- `api/`
  - FastAPI 启动入口：`api.main:app`
  - 统一错误响应：`code`、`message`、`request_id`、可选 `details`
  - HTTP request id 透传：`x-request-id`
  - 项目、文档、OCR、检索、评分运行、需求运行、技术参数、AnalysisRun、导出和审计的 REST 路由
- `domain/`
  - `DataLevel`、`DeploymentMode`、`ProviderKind` 等基础枚举
  - 不可变 `ExecutionContext`
  - 确定性 `PolicyEngine`
  - 评分结果、证据引用和状态约束
  - 技术参数运行记录、技术参数项、AnalysisRun 阶段记录和证据引用
  - 需求项、响应矩阵、确定性规则引擎、审核状态机和 ReviewAgent 建议记录
- `application/`
  - 项目创建、导出审批、删除和审计
  - 文件上传前校验
  - 文档上传、解析、删除
  - 项目级关键词检索与混合检索编排
  - 评分抽取服务、幂等和 lease 恢复逻辑
  - 技术参数抽取服务、幂等、lease 恢复、结构化持久化和证据校验
  - 需求项抽取服务与响应矩阵、规则校验、人工审核编排
  - 项目级 AnalysisRun 编排，用于串联需求抽取、评分抽取、技术参数抽取、响应矩阵初始化和规则校验，并输出评分汇总与规范化评分项
  - AnalysisRun 阶段级恢复、子运行复用、已完成阶段跳过和矩阵人审保护
  - OCR task 的 lease claim / takeover / fencing 和 DB-backed polling worker
- `providers/`
  - LLM 抽象和 Fake Provider
  - 评分、需求和技术参数的确定性离线 Provider 与远端 HTTP Adapter
  - Embedding、VectorStore、Trace 和对象存储 Provider 适配器
  - 本地文档解析 Provider
  - OCR HTTP Adapter 和 Fake Provider
  - 测试用 Fake Parser
- `infrastructure/`
  - SQLite 持久化
  - 项目隔离查询
  - 文档、解析块、表格、任务、需求运行、需求项、技术参数运行、技术参数项、AnalysisRun、响应矩阵、审核历史和评分运行记录
- `workflow/`
  - 评分项抽取节点
  - 节点级安全校验
- `frontend/`
  - React + TypeScript + Vite 本地工作台
  - 项目、文档、OCR、检索、评分、导出和审计查看入口
  - 需求项与响应矩阵工作台：规则结果详情、审核状态筛选、审核意见、审核动作和审核历史
  - 导出中心：PROJECT_JSON / RESPONSE_MATRIX_XLSX / REVIEW_REPORT_DOCX、FINAL / DRAFT、权限感知、有限轮询和制品下载
- 异步任务与 Provider Contract
  - TaskRun 状态、项目隔离、幂等指纹、不可变执行上下文摘要
  - lease owner/version fencing、stale recovery、有限指数退避
  - OCR / LLM / Embedding 的 network-free fake ContractProvider
  - 最小 in-process Worker 仅用于开发和测试，不等价于分布式可靠调度
- `tests/`
  - PolicyEngine
  - 文档解析与结构化入库
  - 检索服务
  - 评分抽取
  - 技术参数 HTTP 创建、查询、持久化、幂等、未配置和跨项目隔离
  - AnalysisRun 成功编排、阶段失败、幂等、跨项目隔离、未配置 Provider、阶段级恢复和恢复边界
  - 需求规则、审核状态流转、审核并发冲突
  - HTTP 全链路、安全边界、幂等和错误响应

## HTTP 接口

当前后端注册了以下常用路由（非完整清单）：

- `GET /health`
- `GET /ready`
- `GET /v1/auth/session`
- `POST /v1/projects`
- `GET /v1/projects`
- `GET /v1/projects/{project_id}`
- `GET /v1/projects/{project_id}/permissions`
- `GET /v1/projects/{project_id}/members`
- `PUT /v1/projects/{project_id}/members`
- `DELETE /v1/projects/{project_id}`
- `POST /v1/projects/{project_id}/documents`
- `GET /v1/projects/{project_id}/documents`
- `POST /v1/documents/{document_id}/parse`
- `POST /v1/documents/{document_id}/ocr-tasks`
- `GET /v1/ocr-tasks/{task_id}`
- `POST /v1/ocr-tasks/{task_id}:start`
- `POST /v1/ocr-tasks/{task_id}:complete`
- `POST /v1/ocr-tasks/{task_id}:retry`
- `POST /v1/ocr-tasks/{task_id}:fail`
- `GET /v1/documents/{document_id}/blocks`
- `GET /v1/documents/{document_id}/tables`
- `DELETE /v1/documents/{document_id}`
- `POST /v1/projects/{project_id}/search`
- `POST /v1/projects/{project_id}/scoring-runs`
- `GET /v1/scoring-runs/{run_id}`
- `POST /v1/projects/{project_id}/requirement-runs`
- `GET /v1/requirement-runs/{run_id}`
- `GET /v1/projects/{project_id}/requirements`
- `POST /v1/projects/{project_id}/technical-parameter-runs`
- `GET /v1/technical-parameter-runs/{run_id}`
- `GET /v1/projects/{project_id}/technical-parameters`
- `POST /v1/projects/{project_id}/analysis-runs`
- `GET /v1/analysis-runs/{run_id}`
- `POST /v1/projects/{project_id}/response-matrix`
- `GET /v1/projects/{project_id}/response-matrix`
- `PATCH /v1/response-matrix/{matrix_item_id}`
- `POST /v1/projects/{project_id}/response-matrix:validate`
- `GET /v1/response-matrix/{matrix_item_id}/validation`
- `POST /v1/response-matrix/{matrix_item_id}:review`
- `GET /v1/response-matrix/{matrix_item_id}/review-history`
- `POST /v1/projects/{project_id}/review-agent-runs`
- `GET /v1/review-agent-runs/{run_id}`
- `GET /v1/projects/{project_id}/review-suggestions`
- `GET /v1/projects/{project_id}/export`
- `POST /v1/projects/{project_id}/export-runs`
- `GET /v1/projects/{project_id}/export-runs`
- `GET /v1/export-runs/{export_run_id}`
- `GET /v1/export-artifacts/{artifact_id}/download`
- `POST /v1/projects/{project_id}/export-artifacts:reconcile`
- `POST /v1/operations/artifacts:reconcile`
- `GET /v1/operations/artifacts/metrics`
- `GET /v1/projects/{project_id}/audit-events`
- `POST /v1/projects/{project_id}/tasks`
- `GET /v1/projects/{project_id}/tasks`
- `GET /v1/projects/{project_id}/tasks/{task_id}`
- `POST /v1/projects/{project_id}/tasks/{task_id}:cancel`
- `POST /v1/projects/{project_id}/tasks/{task_id}:recover`

路由层只负责参数校验、项目/文档/OCR run/抽取 run/AnalysisRun 归属查找、`ExecutionContext` 构建、service 调用和响应包装。检索、评分、技术参数、AnalysisRun、证据校验、数据策略和幂等逻辑复用 `DocumentApi`、`application/` 和 `domain/` 中的现有实现。

## 快速开始

### 环境要求

- Python 3.12+
- Node.js 18+（仅前端工作台需要）

除特别说明外，下面的命令都假设当前目录是仓库根目录：

```bash
cd biaoshu-agent
```

### 安装依赖

```bash
python -m pip install -e ".[dev]"
```

如果本机只提供 `python3`，可以使用：

```bash
python3 -m pip install -e ".[dev]"
```

### 配置文件与环境变量

本地直接运行 `api.main:app` 时可以只用环境变量；Docker Compose 和部署入口建议先复制配置模板：

```bash
cp .env.example .env
```

`.env` 已被 git 忽略，不能提交真实密钥。生产环境里的 OCR、OIDC、S3、导出审批口令等凭据应由部署平台或密钥管理系统注入。

常用环境变量按用途分为：

- 启动模式：`BID_AGENT_DEPLOYMENT_MODE=PUBLIC_DEMO|PRIVATE`
- 数据目录：`BID_AGENT_DATA_DIR=.bid-agent-data`
- OCR：`BID_AGENT_OCR_PROVIDER_KIND=fake|http`，`http` 还需要 endpoint、provider name、version、model 和 timeout
- 分析 Provider：`BID_AGENT_SCORING_PROVIDER_KIND`、`BID_AGENT_REQUIREMENT_PROVIDER_KIND`、`BID_AGENT_TECHNICAL_PROVIDER_KIND`（兼容旧的 `BID_AGENT_TECHNICAL_PARAMETER_PROVIDER_KIND`）
- 检索：`BID_AGENT_VECTOR_STORE_KIND`、`BID_AGENT_VECTOR_DIMENSION`
- Trace：`BID_AGENT_TRACE_PROVIDER_KIND`
- 认证：`BID_AGENT_AUTH_MODE`、`BID_AGENT_AUTH_IDENTITIES`、`BID_AGENT_OIDC_*`
- 导出审批：`BID_AGENT_EXPORT_APPROVAL_TOKEN`
- 制品存储：`BID_AGENT_ARTIFACT_STORAGE=local|s3` 和 `BID_AGENT_S3_*`
- 制品扫描与清理：`BID_AGENT_ARTIFACT_SCANNER`、`BID_AGENT_ENABLE_ARTIFACT_MAINTENANCE`、`BID_AGENT_ARTIFACT_RETENTION_DAYS`
- PRIVATE 网络边界：`BID_AGENT_PRIVATE_ALLOWED_DOMAINS`、`BID_AGENT_PRIVATE_ALLOWED_CIDRS`

`fake` Provider 只用于 PUBLIC_DEMO、本地演练和测试；PRIVATE 模式下会在启动期拒绝使用这些替身 Provider。更完整的部署变量解释见 `docs/deployment.md`，OCR 适配说明见 `docs/ocr.md`。

### 启动本地 HTTP 服务

```bash
uvicorn api.main:app --reload
```

`api.main:app` 是本地开发入口，默认只装配固定的 fake OCR provider。需求项抽取、评分项抽取和技术参数抽取需要显式打开对应的确定性离线 Provider：

```bash
export BID_AGENT_REQUIREMENT_PROVIDER_KIND=fake
export BID_AGENT_SCORING_PROVIDER_KIND=fake
export BID_AGENT_TECHNICAL_PROVIDER_KIND=fake
uvicorn api.main:app --reload
```

未设置对应变量时，需求抽取、评分抽取、技术参数抽取和矩阵相关路由返回统一的结构化 503，不会出现 None service、未捕获异常或 traceback 泄漏。AnalysisRun 会复用这些服务；如果某个子阶段缺少 Provider/Service，父运行只持久化安全的阶段失败码和失败文案。取值只允许 `fake`、`none` 或不设置；`http` / `vendor` 这类部署型配置请走 `api.launch:create_deployment_app`，`api.main:app` 本地入口不会装配它们，`PRIVATE` 模式下 `fake` 会被 `api.launch` 拒绝。

如果要启动更完整的部署配置，并让 OCR、评分、需求抽取和技术参数抽取都按环境变量装配，使用：

```bash
export BID_AGENT_DEPLOYMENT_MODE=PUBLIC_DEMO
export BID_AGENT_OCR_PROVIDER_KIND=fake
export BID_AGENT_REQUIREMENT_PROVIDER_KIND=fake
export BID_AGENT_SCORING_PROVIDER_KIND=fake
export BID_AGENT_TECHNICAL_PROVIDER_KIND=fake
export BID_AGENT_DATA_DIR=.bid-agent-data
uvicorn api.launch:create_deployment_app --factory --host 127.0.0.1 --port 8000
```

`api.launch:create_deployment_app` 会执行启动期安全校验，并按环境变量装配 OCR、评分、需求、技术参数、Embedding、VectorStore、Trace、认证、导出审批、制品存储和制品扫描。`BID_AGENT_ENVIRONMENT=production`、PRIVATE 模式或 S3 存储下不能使用未扫描制品的 noop 配置，通常需要配置 `BID_AGENT_ARTIFACT_SCANNER=clamav`。

### 启动前端工作台

```bash
cd frontend
npm install
npm run dev
```

前端开发服务器默认监听 `http://127.0.0.1:5173`，并代理后端到 `http://127.0.0.1:8000`。如果后端不在本机 8000 端口运行，可以通过 `VITE_API_BASE_URL` 覆盖基础地址。

默认数据目录为当前工作目录下的 `.bid-agent-data/`。测试中通常通过 `create_app(data_dir=...)` 注入临时目录和临时 SQLite，避免依赖固定开发机路径。

部署和探针口径见 `docs/deployment.md`。

容器化部署使用仓库内的 `Dockerfile` 和 `docker-compose.yml`，把部署拆成 `migrate`、`api`、`worker` 三个角色：

```bash
cp .env.example .env
docker compose build
docker compose up -d --scale worker=2
```

`.env` 是硬前置条件：三个服务都声明了 `env_file: - .env`，缺失时 `docker compose` 会直接失败。Compose 会先运行一次性 `migrate` 服务，再启动不承载 worker 的 `api` 服务和可横向扩容的 `worker` 服务；只有 `api` 映射到宿主机 `127.0.0.1:8000`。

该流程已于 2026-08-25 在 Docker Desktop 4.87.0（Engine 29.7.2，Compose v5.4.0，darwin/arm64）上真实跑通：迁移门控、探针、双 worker 副本、容器级 claim 互斥 / lease takeover / fencing、`run --rm migrate` 幂等、`stop` / `start` 数据保留均通过。仍未验证的项目（`restart: unless-stopped` 的异常退出重启、Kubernetes、真实 PRIVATE 出口阻断、真实 OCR 厂商 Provider）见 `docs/deployment.md` 第 7.3 节，已验证清单见第 7.6 节。

### 健康检查

```bash
curl http://127.0.0.1:8000/health
```

预期返回：

```json
{"status":"ok"}
```

### 就绪检查与运行状态

```bash
curl http://127.0.0.1:8000/ready
```

预期返回：

```json
{
  "status":"ready",
  "database":"ok",
  "ocr_worker":{
    "enabled":false,
    "running":false,
    "thread_alive":false,
    "stop_requested":false,
    "last_error_type":null
  }
}
```

`/ready` 只暴露最小运行态快照，不会返回正文、堆栈或 provider 原始响应。`/health` 继续保持最小活性探针语义。

## 常见流程

### 项目生命周期

创建项目：

```bash
curl -X POST http://127.0.0.1:8000/v1/projects \
  -H "Content-Type: application/json" \
  -d '{"name":"Synthetic tender project","data_level":"PUBLIC","deployment_mode":"PUBLIC_DEMO"}'
```

查询项目：

```bash
curl http://127.0.0.1:8000/v1/projects/{project_id}
```

`data_level` 和 `deployment_mode` 会经过 `PolicyEngine`，例如 `INTERNAL` 数据不能被路由到 `PUBLIC_DEMO`。

### 文档上传与解析

上传 DOCX/PDF：

```bash
curl -X POST http://127.0.0.1:8000/v1/projects/{project_id}/documents \
  -F "file=@sample.docx;type=application/vnd.openxmlformats-officedocument.wordprocessingml.document"
```

解析文档：

```bash
curl -X POST "http://127.0.0.1:8000/v1/documents/{document_id}/parse?project_id={project_id}"
```

查询解析块：

```bash
curl "http://127.0.0.1:8000/v1/documents/{document_id}/blocks?project_id={project_id}"
```

查询表格：

```bash
curl "http://127.0.0.1:8000/v1/documents/{document_id}/tables?project_id={project_id}"
```

删除文档：

```bash
curl -X DELETE "http://127.0.0.1:8000/v1/documents/{document_id}?project_id={project_id}"
```

删除会清理解析块、表格、解析任务、需求运行、评分运行、技术参数运行和 AnalysisRun，并将文档标记为 deleted。后续 HTTP 查询不应再暴露已删除内容。

### 项目级关键词检索

```bash
curl -X POST http://127.0.0.1:8000/v1/projects/{project_id}/search \
  -H "Content-Type: application/json" \
  -d '{"query":"评分办法","top_k":10}'
```

当前 HTTP 路径只暴露基于已解析 blocks 的项目级关键词检索。向量检索和混合检索需要通过 `api.launch:create_deployment_app` 并配置 `BID_AGENT_VECTOR_STORE_KIND` 和 `BID_AGENT_VECTOR_DIMENSION`；`api.main:app` 本地闭环不会装配真实 Embedding 或 VectorStore。

### OCR Provider

OCR 的环境变量装配只对 `api.launch:create_deployment_app` 生效；`api.main:app` 本地入口固定使用 fake OCR provider。

OCR 现在支持显式 provider 装配：

- `BID_AGENT_OCR_PROVIDER_KIND=http`
- `BID_AGENT_OCR_PROVIDER_KIND=fake`

`http` provider 需要显式配置 endpoint、provider name、provider version、model name 和 timeout；`fake` 仅用于测试和本地边界检查。服务层对 OCR 执行做有界重试，只重试 timeout、network failure、429 和部分可恢复 5xx，401/403、配置错误和非法响应不会重试。失败后的 task 会进入 `FAILED`，不会写入半截 blocks。

OCR worker 是默认关闭的 opt-in 组件。开启后，它会在 FastAPI `lifespan` 中随应用启动，在进程内用 SQLite 轮询 `ocr_tasks`，对 `PENDING` task 做原子 claim，对过期 `RUNNING` task 做 takeover，并用 `lease_owner` 做写回 fencing。worker 重启后会优先复用 task 里持久化的 `execution_context_json`，只有缺失时才回退到 `PolicyEngine`。这里不依赖 Redis、Celery、外部队列或 broker。

OCR 执行日志只记录 `task_id`、`project_id`、`provider`、`attempt`、`duration_ms` 和 `result`，不会写入正文、凭据、绝对路径、原始响应或 traceback。

### 评分运行

评分 HTTP 接口复用 `DocumentApi.extract_scoring(...)` 和 `DocumentApi.get_scoring_result(...)`，并要求应用已注入 `ScoringExtractionService`。默认 `api.main:app` 不配置评分 provider，因此这些路由会返回结构化 503；如果设置 `BID_AGENT_SCORING_PROVIDER_KIND=fake`，本地入口也会装配确定性评分服务。远端 `http` / `vendor` 配置仍只在部署入口装配。

创建评分运行：

```bash
curl -X POST http://127.0.0.1:8000/v1/projects/{project_id}/scoring-runs \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: score-run-key" \
  -d '{"requirement_run_id":"req-run-001","model_name":"score-model","prompt_version":"score-v1","max_retries":0}'
```

查询评分运行：

```bash
curl "http://127.0.0.1:8000/v1/scoring-runs/{run_id}?project_id={project_id}"
```

`GET /v1/scoring-runs/{run_id}` 会从持久化记录反查真实项目归属；如果客户端传入不匹配的 `project_id`，返回统一 404，不暴露跨项目数据。

### 技术参数抽取

技术参数抽取要求已装配 technical parameter provider（见上文 `BID_AGENT_TECHNICAL_PROVIDER_KIND`，兼容旧的 `BID_AGENT_TECHNICAL_PARAMETER_PROVIDER_KIND`）。请求体只能选择已解析文档和执行预算，不能传 provider、model、prompt version、data level 或 network policy。

创建技术参数抽取运行：

```bash
curl -X POST http://127.0.0.1:8000/v1/projects/{project_id}/technical-parameter-runs \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: tech-param-run-key" \
  -d '{"document_id":"{document_id}","timeout_seconds":30,"max_retries":0}'
```

查询运行和项目级技术参数：

```bash
curl "http://127.0.0.1:8000/v1/technical-parameter-runs/{run_id}?project_id={project_id}"
curl "http://127.0.0.1:8000/v1/projects/{project_id}/technical-parameters"
```

`POST /v1/projects/{project_id}/technical-parameter-runs` 会先读取当前项目下的 parsed blocks/tables，再调用技术参数抽取服务；未解析文档返回 400 `DOCUMENT_PARSE_REQUIRED`，未配置服务返回 503 `TECHNICAL_PARAMETER_SERVICE_UNAVAILABLE`。模型输出必须通过结构化 schema、source ref 和 quote 校验；最终写入 `technical_parameter_runs` / `technical_parameter_items` 和返回给客户端的 quote 会由后端从解析结果重新读取，不信任客户端或模型提交的正文片段。`GET /v1/technical-parameter-runs/{run_id}` 会反查真实项目归属；传入不匹配的 `project_id` 时返回统一 404 `TECHNICAL_PARAMETER_RUN_NOT_FOUND`。

### 需求项抽取、响应矩阵与人工审核

需求抽取要求已装配 requirement provider（见上文 `BID_AGENT_REQUIREMENT_PROVIDER_KIND`）。请求体不能选择 model 或 prompt version，这些由启动期装配决定。评分、需求和技术参数的 `http` / `vendor` 配置只在 `api.launch:create_deployment_app` 中生效。

创建需求抽取运行：

```bash
curl -X POST http://127.0.0.1:8000/v1/projects/{project_id}/requirement-runs \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: req-run-key" \
  -d '{"document_id":"{document_id}","timeout_seconds":30,"max_retries":0}'
```

初始化响应矩阵、编辑响应文本并引用证据：

```bash
curl -X POST "http://127.0.0.1:8000/v1/projects/{project_id}/response-matrix"

curl -X PATCH "http://127.0.0.1:8000/v1/response-matrix/{matrix_item_id}?project_id={project_id}" \
  -H "Content-Type: application/json" \
  -d '{"expected_version":1,"response_text":"完全响应，附第 3 章说明","evidence":[{"document_id":"{document_id}","page_number":1,"block_id":"p1-b1"}]}'
```

证据只接受 `document_id + page_number + block_id` 定位符，`quote` 由后端从已解析 block 重新读取，请求无法附带伪造引文或跨项目正文。任何响应编辑都会把 `validation_status` 重置为 `DRAFT` 并清空规则结论。

运行确定性规则校验并提交审核：

```bash
curl -X POST "http://127.0.0.1:8000/v1/projects/{project_id}/response-matrix:validate"

curl "http://127.0.0.1:8000/v1/response-matrix/{matrix_item_id}/validation?project_id={project_id}"

curl -X POST "http://127.0.0.1:8000/v1/response-matrix/{matrix_item_id}:review?project_id={project_id}" \
  -H "Content-Type: application/json" \
  -d '{"review_status":"NEEDS_REVIEW","expected_version":2,"review_comment":"请补充参数证据"}'

curl "http://127.0.0.1:8000/v1/response-matrix/{matrix_item_id}/review-history?project_id={project_id}"
```

规则集合是纯确定性判断，不调用 LLM，每条规则返回 `rule_code`、`status`（`PASS` / `FAIL` / `NEEDS_REVIEW` / `NOT_APPLICABLE`）和固定安全文案：

- `mandatory_response_required`
- `evidence_required`
- `technical_parameter_complete`
- `deleted_source_invalid`
- `unsupported_claim_requires_review`

响应矩阵项会在可确定唯一匹配时关联 `requirement_id` 与 `technical_parameter_id`。`technical_parameter_complete` 会同时检查必填响应文本、响应证据、已关联技术参数的值/单位/关键约束完整性、证据文档生命周期和不支持的承诺；不确定结论一律落到 `NEEDS_REVIEW`，不会自动 `PASS`。若一条矩阵项没有任何规则给出 `PASS`（例如全部 `NOT_APPLICABLE`），聚合结果仍是 `NEEDS_REVIEW`。重复调用 `:validate` 在结论未变时不写库，`version` 不会漂移。

审核状态机只允许以下流转，其它组合返回 409 `INVALID_REVIEW_TRANSITION`：

- `DRAFT -> NEEDS_REVIEW`
- `NEEDS_REVIEW -> APPROVED`
- `NEEDS_REVIEW -> REJECTED`
- `REJECTED -> DRAFT`
- `APPROVED -> NEEDS_REVIEW`

`APPROVED` 还有额外硬性前置：响应文本不能为空、必须已经跑过规则校验、且校验结果必须是 `PASS`，否则返回 409 `REVIEW_NOT_ALLOWED`。审核写入和响应编辑都基于 `expected_version` 做条件更新，版本过期返回 409 `RESPONSE_MATRIX_VERSION_CONFLICT`，避免并发覆盖。每次审核动作都会在 `response_matrix_reviews` 留下 `project_id`、`matrix_item_id`、`previous_status`、`new_status`、`reviewer_id`、`review_comment`、`request_id` 和 `created_at`。

默认本地开发入口使用开发身份，并在 `/v1/auth/session` 中标记 `auth_mode=dev`。部署入口支持配置 token 身份和 OIDC/JWT 身份解析，当前身份统一包含 `user_id`、`display_name`、`email`、`tenant_id`、`roles` 和 `auth_mode`；`reviewer_id`、export actor、audit actor 等主体字段由路由层从当前身份解析，不再由业务服务写入未认证占位主体。

### 项目级 AnalysisRun 编排

AnalysisRun 是项目/文档作用域的同步编排入口，用于按固定顺序串联需求项抽取、评分项抽取、技术参数抽取、响应矩阵初始化和确定性规则校验。请求体只能选择已解析的 `document_id`、`timeout_seconds` 和 `max_retries`，不能传 provider、model、prompt version、data level 或 network policy。

创建项目级分析运行：

```bash
curl -X POST http://127.0.0.1:8000/v1/projects/{project_id}/analysis-runs \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: analysis-run-key" \
  -d '{"document_id":"{document_id}","timeout_seconds":30,"max_retries":0}'
```

查询分析运行：

```bash
curl "http://127.0.0.1:8000/v1/analysis-runs/{run_id}?project_id={project_id}"
```

父运行状态为 `pending`、`running`、`completed` 或 `failed`。阶段固定为 `REQUIREMENT_EXTRACTION`、`SCORING_EXTRACTION`、`TECHNICAL_PARAMETER_EXTRACTION`、`RESPONSE_MATRIX_INITIALIZATION`、`VALIDATION`，阶段状态为 `PENDING`、`RUNNING`、`SUCCEEDED`、`FAILED` 或 `SKIPPED`。评分阶段会聚合多文档子运行结果，父结果中会带上 `scoring_run_ids`、`scoring_item_count`、`canonical_scoring_item_count`、`scoring_summary` 和 `canonical_scoring_items`；其他阶段只记录子运行 ID、矩阵/校验数量和安全错误码/文案，不保存文档正文、prompt、Provider 原始响应或 traceback。

幂等范围是 `project_id + run_project_analysis + Idempotency-Key`。同键同请求返回原运行；同键不同请求返回稳定冲突错误。父运行会给需求抽取和技术参数抽取派生内部子幂等键，恢复或重试时复用已有子运行，不重复覆盖已完成结果。未解析文档会把需求阶段标记为 `FAILED` 并跳过后续阶段；跨项目查询 `GET /v1/analysis-runs/{run_id}?project_id=...` 返回统一 404 `ANALYSIS_RUN_NOT_FOUND`。

## 安全边界

当前最小后端保留以下安全约束：

- `PUBLIC_DEMO` 只应处理公开、合成或不可逆脱敏数据。
- `PRIVATE` 仍通过 `PolicyEngine` 创建 `ExecutionContext`，并使用内部网络/Tracing/导出审批策略。
- `ExecutionContext` 是 frozen dataclass，创建后不可变。
- HTTP 请求体不能覆盖 Provider 配置、运行时安全配置或任意数据等级。
- 文档本地绝对存储路径不出现在 HTTP 响应中。
- 错误响应不返回 SQLite traceback、完整正文、完整 prompt、Provider 原始响应或敏感配置。
- 跨项目访问统一按不存在处理，避免通过错误差异泄露资源归属。
- 未解析文档不会产生检索候选，也不会产生伪造评分或技术参数证据。

## 测试与验收

建议的最低验证顺序：

```bash
python -m pytest
python -m ruff check .
python -m ruff format --check .
python -m mypy .
```

前端还可以补跑：

```bash
cd frontend
npm run typecheck
npm run build
npm run lint
npm run test
```

`npm run lint` 目前与 `npm run typecheck` 等价，都是 `tsc -p tsconfig.json --noEmit`。

如果本机只提供 `python3`，使用：

```bash
python3 -m pytest
python3 -m ruff check .
python3 -m ruff format --check .
python3 -m mypy .
```

仓库中的验收记录和阶段结论见：

- `docs/acceptance-report.md`
- `docs/tasks.md`

## 公开/合成数据评测

```bash
python -m cli.evaluate
```

默认读取：

- `demo_data/evaluation/scoring-v1/manifest.json`

默认输出到：

- `reports/evaluation/`

可通过参数覆盖：

```bash
python -m cli.evaluate \
  --manifest demo_data/evaluation/scoring-v1/manifest.json \
  --output-dir reports/evaluation
```

## 运维命令

- 数据库迁移：

```bash
python -m cli.migrate
```

- 审计归档与保留清理：

```bash
python -m cli.audit_retention --dry-run
python -m cli.audit_retention
```

`cli.audit_retention` 不会删除审计记录，只会把过期事件移入归档表，`GET /v1/projects/{project_id}/audit-events` 仍可读取。

## 目录说明

- `api/`：FastAPI 路由和 `DocumentApi` façade
- `application/`：用例编排、校验、解析、检索、评分和技术参数服务
- `domain/`：领域模型、策略、上下文、检索结果、评分结果、技术参数记录
- `providers/`：外部能力抽象接口和本地/Fake 实现
- `infrastructure/`：SQLite 仓库和迁移
- `workflow/`：评分工作流节点
- `tests/`：单元测试和集成测试
- `cli/`：评测 CLI 和数据库迁移入口
- `docs/`：架构、安全、路线图、验收记录、部署说明

## 下一步推进

- 真实 Provider 装配：OCR、评分、需求、技术参数、Embedding、Reranker、ObjectStorage、VectorStore、Trace Provider 的启动期校验和部署装配已经收口到 `api.launch:create_deployment_app`，后续主要是按环境继续补齐真实 endpoint、密钥和网络边界。
- 核心分析闭环：需求项、评分项和技术参数已经接入项目级 AnalysisRun，后续重点是继续扩展真实 Provider、样本集和评测覆盖。
- 审核流程：ReviewAgent、真实审核人身份和可恢复 checkpoint 还需要补齐。
- 导出能力：JSON、响应矩阵 XLSX 和审核报告 DOCX 已进入统一 ExportRun 模型；DOCX 是辅助分析报告，不是最终投标文件。
- 生产化边界：仍需 OIDC/JWT、KMS/密钥管理、恶意文件扫描、生产级对象存储和更完整的部署治理；当前 7 天过期与 reconciliation 只覆盖本地文件生命周期，不是生产灾备或调度系统。

这些是当前实现边界，不是文档遗漏。

## 许可与边界

这个仓库面向招投标辅助分析，不做自动报价决策、不生成法律意见、不替代商务承诺。

导出是辅助分析产物。`FINAL` 只表示创建快照时系统内的审核和确定性校验条件满足，不代表法律、商务或投标审批；`DRAFT` 制品明确标记“内部草稿，非投标承诺”。

PUBLIC_DEMO 只应处理公开、合成或不可逆脱敏文件。PRIVATE 只应处理经授权的一般内部敏感文件，且必须满足内网 Provider 和默认无网络出口的要求。当前实现不宣称支持国家秘密环境。
