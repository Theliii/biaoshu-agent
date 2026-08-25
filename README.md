# 标书agent

面向政企招投标场景的 Python 后端工程。当前仓库已经具备“最小可运行 HTTP 后端闭环”：可以通过 FastAPI 创建项目、上传并解析合成/公开文档、查询 blocks/tables、执行项目级关键词检索、接入配置驱动的 OCR provider，并在注入 `ScoringExtractionService` 后创建和查询评分运行。OCR 还带有一个默认关闭的、基于 SQLite 的 polling worker，用来在本地进程内回收和执行待处理任务。

这仍然不是完整产品。仓库目前聚焦后端核心链路和安全边界，不包含前端工作台、真实 LLM 配置、Embedding、VectorStore、Redis/Celery 式外部异步队列、响应矩阵、人工审核或 Word/Excel 导出。容器化部署已有 Docker Compose 配置，并已在真机完成运行时验收。

当前仓库已新增桌面端前端工作台，位于 `frontend/`。它以 Vite + React + TypeScript 实现，通过本地开发代理访问后端 `/health`、`/ready` 和 `/v1/...` 接口，首屏直接进入项目、文档、OCR、检索和评分操作区。

## 当前能力

已实现并有测试覆盖的能力：

- `api/`
  - FastAPI 启动入口：`api.main:app`
  - 统一错误响应：`code`、`message`、`request_id`、可选 `details`
  - HTTP request id 透传：`x-request-id`
  - 项目、文档、OCR、检索、评分运行的最小 REST 路由
- `domain/`
  - `DataLevel`、`DeploymentMode`、`ProviderKind` 等基础枚举
  - 不可变 `ExecutionContext`
  - 确定性 `PolicyEngine`
  - 评分结果、证据引用和状态约束
- `application/`
  - 项目创建与策略校验
  - 文件上传前校验
  - 文档上传、解析、删除
  - 项目级关键词检索
  - 评分抽取服务、幂等和 lease 恢复逻辑
  - OCR task 的 lease claim / takeover / fencing 和 DB-backed polling worker
- `providers/`
  - LLM 抽象和 Fake Provider
  - 本地文档解析 Provider
  - OCR HTTP Adapter 和 Fake Provider
  - 测试用 Fake Parser
- `infrastructure/`
  - SQLite 持久化
  - 项目隔离查询
  - 文档、解析块、表格、任务、需求运行和评分运行记录
- `workflow/`
  - 评分项抽取节点
  - 节点级安全校验
- `tests/`
  - PolicyEngine
  - 文档解析与结构化入库
  - 检索服务
  - 评分抽取
  - HTTP 全链路、安全边界、幂等和错误响应

## HTTP 接口

当前最小后端注册以下路由：

- `GET /health`
- `GET /ready`
- `POST /v1/projects`
- `GET /v1/projects/{project_id}`
- `POST /v1/projects/{project_id}/documents`
- `POST /v1/documents/{document_id}/parse`
- `POST /v1/documents/{document_id}/ocr-tasks`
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

路由层只负责参数校验、项目/文档/OCR run 归属查找、`ExecutionContext` 构建、service 调用和响应包装。检索、评分、证据校验、数据策略和幂等逻辑复用 `DocumentApi`、`application/` 和 `domain/` 中的现有实现。

## 快速开始

### 环境要求

- Python 3.12+

### 安装依赖

```bash
python -m pip install -e ".[dev]"
```

如果本机只提供 `python3`，可以使用：

```bash
python3 -m pip install -e ".[dev]"
```

### 启动本地 HTTP 服务

```bash
uvicorn api.main:app --reload
```

### 启动前端工作台

```bash
cd frontend
npm install
npm run dev
```

前端开发服务器默认监听 `http://127.0.0.1:5173`，并代理后端到 `http://127.0.0.1:8000`。如果后端不在本机 8000 端口运行，可以通过 `VITE_API_BASE_URL` 覆盖基础地址。

默认数据目录为当前工作目录下的 `.bid-agent-data/`。测试中通常通过 `create_app(data_dir=...)` 注入临时目录和临时 SQLite，避免依赖固定开发机路径。

如果要走部署入口和启动期安全校验，使用：

```bash
export BID_AGENT_DEPLOYMENT_MODE=PUBLIC_DEMO
export BID_AGENT_OCR_PROVIDER_KIND=fake
uvicorn api.launch:create_deployment_app --factory --host 127.0.0.1 --port 8000
```

部署和探针口径见 `docs/deployment.md`。

容器化部署使用仓库内的 `Dockerfile` 和 `docker-compose.yml`，把部署拆成 `migrate`、`api`、`worker` 三个角色：

```bash
cp .env.example .env
docker compose build
docker compose up -d --scale worker=2
```

`.env` 是硬前置条件：三个服务都声明了 `env_file: - .env`，缺失时 `docker compose` 会直接失败。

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

删除会清理解析块、表格、解析任务、需求运行和评分运行，并将文档标记为 deleted。后续 HTTP 查询不应再暴露已删除内容。

### 项目级关键词检索

```bash
curl -X POST http://127.0.0.1:8000/v1/projects/{project_id}/search \
  -H "Content-Type: application/json" \
  -d '{"query":"评分办法","top_k":10}'
```

当前 HTTP 路径只暴露基于已解析 blocks 的项目级关键词检索。向量检索和混合检索的服务编排存在于应用层，但 HTTP 最小闭环不配置真实 Embedding 或 VectorStore。

### OCR Provider

OCR 现在支持显式 provider 装配：

- `BID_AGENT_OCR_PROVIDER_KIND=http`
- `BID_AGENT_OCR_PROVIDER_KIND=fake`

`http` provider 需要显式配置 endpoint、provider name、provider version、model name 和 timeout；`fake` 仅用于测试和本地边界检查。服务层对 OCR 执行做有界重试，只重试 timeout、network failure、429 和部分可恢复 5xx，401/403、配置错误和非法响应不会重试。失败后的 task 会进入 `FAILED`，不会写入半截 blocks。

OCR worker 是默认关闭的 opt-in 组件。开启后，它会在 FastAPI `lifespan` 中随应用启动，在进程内用 SQLite 轮询 `ocr_tasks`，对 `PENDING` task 做原子 claim，对过期 `RUNNING` task 做 takeover，并用 `lease_owner` 做写回 fencing。worker 重启后会优先复用 task 里持久化的 `execution_context_json`，只有缺失时才回退到 `PolicyEngine`。这里不依赖 Redis、Celery、外部队列或 broker。

OCR 执行日志只记录 `task_id`、`project_id`、`provider`、`attempt`、`duration_ms` 和 `result`，不会写入正文、凭据、绝对路径、原始响应或 traceback。

### 评分运行

评分 HTTP 接口复用 `DocumentApi.extract_scoring(...)` 和 `DocumentApi.get_scoring_result(...)`，并要求应用已注入 `ScoringExtractionService`。默认 `api.main:app` 不配置真实 LLM provider，因此生产化评分配置仍需后续补齐。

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

## 安全边界

当前最小后端保留以下安全约束：

- `PUBLIC_DEMO` 只应处理公开、合成或不可逆脱敏数据。
- `PRIVATE` 仍通过 `PolicyEngine` 创建 `ExecutionContext`，并使用内部网络/Tracing/导出审批策略。
- `ExecutionContext` 是 frozen dataclass，创建后不可变。
- HTTP 请求体不能覆盖 Provider 配置、运行时安全配置或任意数据等级。
- 文档本地绝对存储路径不出现在 HTTP 响应中。
- 错误响应不返回 SQLite traceback、完整正文、完整 prompt、Provider 原始响应或敏感配置。
- 跨项目访问统一按不存在处理，避免通过错误差异泄露资源归属。
- 未解析文档不会产生检索候选，也不会产生伪造评分证据。

## 测试与验收

建议的最低验证顺序：

```bash
python -m pytest
python -m ruff check .
python -m ruff format --check .
python -m mypy .
```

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

## 目录说明

- `api/`：FastAPI 路由和 `DocumentApi` façade
- `application/`：用例编排、校验、解析、检索、评分服务
- `domain/`：领域模型、策略、上下文、检索结果、评分结果
- `providers/`：外部能力抽象接口和本地/Fake 实现
- `infrastructure/`：SQLite 仓库和迁移
- `workflow/`：评分工作流节点
- `tests/`：单元测试和集成测试
- `cli/`：评测 CLI 和数据库迁移入口
- `docs/`：架构、安全、路线图、验收记录、部署说明

## 已知限制

- 没有前端工作台。
- 没有真实 OCR、Embedding、Reranker、对象存储、向量库或 Trace provider。
- 没有异步队列、Redis、Celery、分布式锁、KMS/密钥管理服务或真实生产环境验证。
- 默认 HTTP app 没有真实 LLM provider 配置。
- 没有完整响应矩阵与人工审核流。
- 没有 Word / Excel 导出模块。
- Docker Compose 部署已在真机验收通过；`restart: unless-stopped` 的异常退出重启未验证，也未提供 Kubernetes 清单。
- 数据库迁移由仓库内 SQLite migration 代码管理，入口是 `python -m cli.migrate`，当前没有 Alembic 迁移链。

这些限制是当前实现边界，不是文档遗漏。

## 许可与边界

这个仓库面向招投标辅助分析，不做自动报价决策、不生成法律意见、不替代商务承诺。

PUBLIC_DEMO 只应处理公开、合成或不可逆脱敏文件。PRIVATE 只应处理经授权的一般内部敏感文件，且必须满足内网 Provider 和默认无网络出口的要求。当前实现不宣称支持国家秘密环境。
