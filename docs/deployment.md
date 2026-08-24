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

## 3. 数据目录与数据库初始化

默认数据目录是 `.bid-agent-data/`。仓库里的 `ProjectRepository` 和 `DocumentRepository` 在实例化时会自动执行 SQLite migration，所以启动应用本身就会把数据库初始化到当前 schema。

如果需要在启动前单独预热或验证 schema，可执行：

```bash
python -c 'from pathlib import Path; from infrastructure import migrate_database; print(migrate_database(Path(".bid-agent-data/app.sqlite3")))'
```

这条命令会在目标数据库文件上执行迁移并输出当前 schema version。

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

- `/ready` 中 `ocr_worker.enabled` 为 `true`
- 进程退出时日志出现 `worker_started` 和 `worker_stopped`
- `SIGTERM` 后不会在日志里泄漏正文或 provider 原始响应

## 6. 单 worker 与多 worker 说明

- API-only 实例建议保持 `BID_AGENT_ENABLE_OCR_WORKER=0`。
- 需要跑 OCR 时，建议单独起一个 worker 实例，把 `BID_AGENT_ENABLE_OCR_WORKER=1`。
- SQLite lease/takeover/fencing 已经由测试覆盖，多个进程共享同一个数据目录时不会重复确认同一任务。
- 当前仓库没有 Docker Compose、Kubernetes、Ingress 或真实多实例编排，因此跨主机、多副本滚动升级和故障转移只做了代码级和测试级验证，未做完整实机验收。

## 7. 未验证原因

以下内容仍未做真实环境验收：

- 真实多实例编排
- Kubernetes readiness/liveness 探针接入
- Docker Compose 启停
- 生产对象存储和外部消息系统
- 真实 PRIVATE 网络出口隔离

原因是仓库当前没有对应的部署清单、Compose 文件或集群配置。
