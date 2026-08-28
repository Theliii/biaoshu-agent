# 验收审计报告

审计日期：2026-08-10

更新日期：2026-08-28

## 2026-08-28 可审计导出 v1 增量验收

当前代码已经增加导出运行与制品持久化、项目级 `project.export` 权限、认证主体请求人、不可变快照、FINAL/DRAFT 资格边界、JSON 与四工作表 XLSX、幂等冲突、临时文件原子替换、SHA-256 下载校验和导出审计。普通导出查询不会返回 `snapshot_json`、`storage_key` 或本地绝对路径。

本轮专项测试覆盖 DRAFT 幂等重放、同 key 参数冲突、下载哈希、必需工作表、冻结首行、筛选、草稿声明、公式注入处理，以及过期、缺失、孤立、哈希篡改和 storage key 越界制品的 reconciliation。前端已接入导出中心，支持 JSON/XLSX、FINAL/DRAFT、权限感知、有限轮询和完成制品下载。FINAL 表示系统审核条件满足，不是法律或商务批准。

生产边界仍包括：本地文件系统不是对象存储；仍需接入 OIDC/JWT、对象存储、恶意文件扫描、生产级备份、自动调度和运维监控。当前制品默认 7 天过期，reconciliation 是显式维护 API，不等同于生产灾备或后台调度。DOCX 是辅助分析报告，不是最终投标文件。

## 1. 验收口径

本报告只依据当前仓库中的实际代码、配置文件、测试和本轮实际运行结果判断完成度。不依据 `docs/tasks.md` 中已有状态直接判定任务完成，不把设计文档、静态样例或 Fake Provider 测试扩大解释为真实业务闭环。

本轮在既有认证、响应矩阵和导出链路基础上，补充了 React 导出中心、制品生命周期校验与 reconciliation；本报告同时记录这些实现及验证结果。

## 2. 总体结论

当前仓库不是完整的“政企标书智能分析与辅助编制系统”，而是一个 Python 后端安全、文档处理与检索骨架。已真实实现并通过测试验证的范围集中在：数据分级枚举、确定性 `PolicyEngine`、不可变 `ExecutionContext`、LLM Provider 抽象、Fake LLM Provider、评分项抽取 `ScoringAgent`、评分 LangGraph 节点前置安全校验、双模式启动/任务安全校验函数，以及文档上传、解析、SQLite 结构化落库、项目隔离查询和应用层检索编排。

当前仍不能验收完整业务链路。虽然已经存在 `api/` 的正式门面和 `infrastructure/` 的文档仓库，但它们仍然只是可测试的应用/存储层实现，不是完整 HTTP 服务。项目创建、真实对象存储、OCR/版面解析、真实 embedding 索引、真实向量库、正式 HTTP 路由、响应矩阵、ReviewAgent、人工审核、Excel 导出、前端工作台、Docker Compose、真实服务启动入口仍未形成可执行闭环。

## 3. 实际仓库结构核对

已存在：

- `domain/`：数据等级、部署模式、策略枚举、`ExecutionContext`、`PolicyEngine`。
- `application/`：启动和任务执行前的安全校验、文档解析编排、检索编排。
- `api/`：可测试的文档 API 门面，不是 FastAPI 路由。
- `providers/`：LLM Provider 抽象、ProviderRegistry、FakeLLMProvider、DocumentParserProvider、LocalDocumentParserProvider、LocalHashEmbeddingProvider。
- `infrastructure/`：SQLite 文档仓库、迁移、项目隔离存储。
- `agents/`：评分项抽取相关 Pydantic Schema 和 `ScoringAgent`。
- `workflow/`：评分项抽取节点 `extract_scoring_node`。
- `tests/`：PolicyEngine、ScoringAgent、安全校验、文档解析与检索测试。
- `docs/`：架构、安全、路线图、任务拆分文档。
- `pyproject.toml`：Python 依赖和测试/lint/type 配置。

未发现：

- 真实 FastAPI 路由或 HTTP server 启动入口。
- `package.json`，因此不存在可运行的前端 lint/test/build。
- `docker-compose*.yml`，因此不存在可验证的 Compose 配置。
- `alembic.ini` 或 Alembic migration，数据库迁移不可执行。
- `.env*` 示例或环境模板。
- 真实向量库、真实 embedding 索引、真实对象存储配置、真实 Provider 适配器。

## 4. 实际运行结果

本轮实际执行并通过的命令：

- `python3 -m pytest tests/test_document_parsing.py tests/test_retrieval_service.py tests/test_evaluation_harness.py tests/test_retrieval_models.py`
  - 结果：通过。
  - 输出摘要：`35 passed`。
- `python3 -m ruff check .`
  - 结果：通过。
  - 输出摘要：`All checks passed!`。
- `python3 -m ruff format --check .`
  - 结果：通过。
  - 输出摘要：`45 files already formatted`。
- `python3 -m mypy .`
  - 结果：通过。
  - 输出摘要：`Success: no issues found in 17 source files`。

2026-08-10 针对 PRIVATE 进程环境默认校验修复后，实际执行并通过的命令：

- 复现命令：`HTTPS_PROXY=http://proxy.example.com:8080 python3 - <<'PY' ... validate_startup_security(...) ... PY`
  - 修改前实际结果：`allowed=True`、`violations=[]`，说明 `RuntimeSecurityConfig.environment=None` 时没有读取真实进程环境。
- 失败回归测试命令：`python3 -m pytest tests/test_security_validation.py -q`
  - 修改前实际错误：`test_private_startup_checks_process_environment_by_default` 失败，断言 `result.allowed is False` 时实际为 `True`。
- 修复后复验命令：`HTTPS_PROXY=http://proxy.example.com:8080 python3 - <<'PY' ... validate_startup_security(...) ... PY`
  - 修改后实际结果：`allowed=False`、`violations=['PRIVATE_PROXY_ENV_DENIED']`。
- `python3 -m pytest tests/test_security_validation.py -q`
  - 结果：通过，`23 passed`。
- `python3 -m pytest tests/test_scoring_agent.py tests/test_security_validation.py -q`
  - 结果：通过，`33 passed`。
- `python3 -m ruff check .`
  - 结果：通过。
- `python3 -m ruff format --check .`
  - 结果：通过，`23 files already formatted`。
- `python3 -m mypy .`
  - 结果：通过，`Success: no issues found in 17 source files`。

未执行并记录为阻塞的检查：

- 前端 lint/type/test/build：阻塞，未发现 `package.json` 或前端工程。
- 后端服务启动/健康检查：阻塞，未发现应用启动入口或 README 启动命令。
- Docker Compose 配置校验：阻塞，未发现 `docker-compose*.yml`。
- 数据库迁移升级：阻塞，未发现 `alembic.ini`、迁移目录或数据库配置。
- Fake/local Provider 端到端业务链：阻塞，仅存在评分节点级 Fake LLM 测试，未存在上传到导出的业务链。
- Excel 非空且来自数据库数据的验证：阻塞，未发现数据库、响应矩阵持久化或 Excel 导出模块。
- 真实 PRIVATE 外网请求拦截：部分验证。测试中使用 monkeypatch 确认 PRIVATE 安全校验拒绝后不会调用 `socket.create_connection`，但没有真实运行时网络沙箱、容器网络策略或真实 Provider 连接绑定。

## 5. 能力完成度分类

### 已真实实现并验证

- 数据等级和部署模式枚举：`DataLevel`、`DeploymentMode`、Provider/网络/Tracing/导出策略枚举已实现并被测试覆盖。
- `PolicyEngine`：可确定性构造 `ExecutionContext`，拒绝 `RESTRICTED`，拒绝内部/机密数据进入 `PUBLIC_DEMO`，校验项目 ID、请求 ID、保留期、Provider 类型、PRIVATE 外部网络外发、导出审批。
- `ExecutionContext`：使用 frozen dataclass，构造时校验 PUBLIC/PRIVATE 策略组合，测试覆盖不可变和非法组合拒绝。
- LLM Provider 抽象和 `ProviderRegistry`：上层 `ScoringAgent` 依赖抽象 LLM Provider；PRIVATE 缺少 private LLM 时会拒绝。
- `FakeLLMProvider`：支持确定性响应、异常注入、请求记录和并发调用测试。
- `DocumentParserProvider` 与 `LocalDocumentParserProvider`：可以真实解析简单 PDF/DOCX，本地生成页面文本、文本块和表格结构。
- `DocumentRepository`：SQLite 持久化 `documents`、`parse_tasks`、`document_blocks`、`document_tables`，查询时按 `project_id` 隔离。
- `DocumentApi` 门面：可调用上传、解析、块查询、表查询和检索委托，但它仍只是可测试门面，不是 HTTP 路由。
- `application/retrieval_service.py` 的检索编排：存在 project-scoped block 查询、keyword/vector/hybrid 结果合并、去重、`retrieval_method` 标记和 `vector_score` 保留。
- `ScoringAgent` 评分项抽取：使用注入的 `ExecutionContext` 与 `LLMProvider`，Pydantic 校验输出，校验真实 `source_refs` 和 quote，拒绝假引用、缺失分值、重复项、非法 JSON、非法 Schema，并分类 timeout/provider unavailable。
- 评分 LangGraph 节点：节点输入校验，调用 `validate_task_security` 后再执行 Agent，状态 delta 不直接携带完整块正文。
- 双模式安全校验函数：`validate_startup_security` 和 `validate_task_security` 覆盖 PRIVATE 公网 Provider 拒绝、endpoint/DNS/IP/allowlist、proxy/telemetry env、redirect、Provider retention、任务上下文 Provider allowlist、PUBLIC_DEMO 显式 public provider 允许。
- 错误与审计元数据最小化：测试覆盖安全错误不泄露 secret connection string；ScoringAgent result 不返回原始模型响应。

### 已实现但未充分验证

- `mypy` 当前命令通过，但 `pyproject.toml` 中 mypy 配置重点是 `domain` 和 `tests`；虽然本轮 `python3 -m mypy .` 报告检查 17 个 source files，仍建议后续显式把 `agents`、`application`、`providers`、`workflow` 写入配置，避免工具行为变化造成漏检。
- `application/retrieval_service.py` 已有 hybrid fusion 逻辑，但没有真实 vector-store backend 或 embedding 索引，因此 vector 分支只能被视为应用层编排，不是完整检索基础设施。
- PRIVATE 环境变量校验依赖调用方传入 `RuntimeSecurityConfig.environment`。当前代码没有启动入口读取真实 `os.environ` 后强制注入校验，因此真实进程环境默认是否被检查尚未形成产品级保证。

### 部分实现

- 双模式配置模型：枚举和 `RuntimeSecurityConfig` 存在，安全校验存在，但没有环境配置文件、启动参数解析、DI 容器或服务启动入口。
- Provider 体系：只实现 LLM 抽象和 Fake LLM；文档解析 Provider 已有本地实现，但 OCR、Embedding、Reranker、ObjectStorage、VectorStore、TraceProvider 接口和 Fake 实现尚未齐全。
- LangGraph 工作流：只实现评分项抽取节点；没有完整 graph、`ValidatePolicy`、`UploadAndScan`、`OCRAndLayout`、`RunRuleChecks`、checkpoint 恢复或人工审核分支。
- 数据安全：策略和节点级校验存在；但没有实际日志系统、Tracing 系统、Redis/Celery/checkpoint 持久化、对象存储、删除流程，因此无法验证运行时泄漏边界和删除完整性。
- 并发、重试和幂等：Fake Provider 并发测试和 ScoringAgent retry 分类存在；上传、执行创建、恢复、审核、导出等业务幂等未实现。
- 检索能力：有项目隔离的 block/table 查询和应用层 hybrid 合并，但没有真实向量索引、检索服务 HTTP 入口或可验证的业务级召回链路。

### 仅有接口或 Mock

- 评分项抽取的 LLM 调用只通过 `FakeLLMProvider` 测试，没有真实 Provider 适配器。
- 文档块和表格引用是 Pydantic 输入对象，不是数据库或解析链路产物。
- PRIVATE DNS/IP 校验在测试中使用 Fake resolver；没有真实运行时连接绑定或 egress gateway 集成。
- `VectorStoreProvider` 仍然只是接口，仓库中没有真实向量存储实现。

### 仅有设计文档

- 项目创建、真实对象存储、OCR/版面解析、响应矩阵、ReviewAgent、人工审核、Excel 导出、前端工作台、删除完整性、数据库审计查询、完整双模式部署说明、真实向量检索后端与 HTTP 服务化。

### 仅有页面或静态数据

- 未发现前端页面。
- 未发现静态业务页面或静态业务数据用于冒充系统闭环。

### 未实现

- 真实 HTTP 服务、鉴权、权限、分页、错误响应封装、幂等键。
- 数据库模型、迁移、真实数据落库与查询。
- Redis/Celery/LangGraph checkpoint 持久化。
- 真实对象存储删除、恶意文件扫描、完整上传链路服务化。
- OCR、复杂结构化解析、表格抽取、块级持久化。
- 真实向量索引和向量库后端。
- 响应矩阵与规则校验。
- ReviewAgent 和人工审核。
- Excel 导出及数据库来源非空验证。
- 前端核心工作台。
- Docker Compose、本地部署脚本、健康检查。

## 6. 双模式行为审计

PUBLIC_DEMO：

- 已验证：`PolicyEngine` 默认把 `PUBLIC` 数据路由到 `PUBLIC_DEMO`；`validate_startup_security` 允许显式配置的 public provider。
- 未验证：没有真实 public provider 配置文件、启动入口、上传限制 UI 或运行时数据保留策略。

PRIVATE：

- 已验证：内部/机密数据默认路由到 `PRIVATE`；`ExecutionContext` 要求 `INTERNAL_ONLY` 网络和 tracing、导出审批 required；PRIVATE 安全校验拒绝 public provider、外部 endpoint、public IP、混合 DNS 结果、proxy/telemetry env、redirect、provider-retained data。
- 部分验证：评分节点会在 Provider 调用前运行任务安全校验。
- 未验证：没有真实启动流程强制调用安全校验；没有容器、防火墙、Kubernetes NetworkPolicy、egress gateway；DNS 校验结果没有与真实 provider socket 连接强绑定。

## 7. 核心业务链路审计

目标链路：项目创建 -> 上传 -> 解析 -> 抽取 -> 检索 -> 响应矩阵 -> 审核 -> 导出。

实际情况：

- 项目创建：未实现。
- 上传：存在本地项目隔离文件写入和校验逻辑，但不是完整对象存储服务。
- 解析：已实现本地 `DocumentParserProvider`，可解析简单 PDF/DOCX 并入库。
- 评分项抽取：已实现并用 Fake LLM 验证单节点能力。
- 需求项抽取、技术参数抽取：未实现。
- 企业证据检索：存在 project-scoped block 查询和应用层 hybrid 编排，但没有真实向量索引或 HTTP 检索服务。
- 响应矩阵：未实现。
- 规则检查：未实现。
- ReviewAgent：未实现。
- 人工审核：未实现。
- Excel 导出：未实现。

结论：链路中有上传/解析/存储/检索编排的局部真实实现，但完整业务闭环仍未实现，不能验收端到端产品能力。

## 8. Agent 行为与安全审计

已验证：

- `ScoringAgent` 不直接选择外发策略，只依赖注入的 `ExecutionContext` 和 `ProviderRegistry`。
- 模型输出必须先通过 Pydantic Schema，再校验真实引用和分值。
- 假引用、quote 不存在、分值不在引用原文中、重复项会被拒绝或降级为 partial。
- prompt injection 文本被作为文档正文处理，测试中不会变成系统指令。
- 失败结果只携带错误码、状态、token、耗时等元数据，不携带完整模型响应。

未覆盖或残余风险：

- 只有 ScoringAgent，一个完整多 Agent 工作流尚不存在。
- 没有统一 Agent 日志、trace、checkpoint 持久化实现，无法验证真实落盘内容。
- ProviderRegistry 只是内存对象，尚无应用级 DI/启动装配来保证所有 Provider 都经过安全校验。
- 真实 LLM provider 适配器不存在，无法验证 HTTP client 是否禁用 redirects、是否绑定 DNS 校验结果、是否绕过代理。

## 9. 数据安全审计

已验证：

- Policy 和安全校验审计对象只含结构化元数据。
- 安全错误消息测试覆盖不泄露 secret connection string。
- ScoringAgent 不返回 raw response。
- 评分节点避免把完整 blocks 放进 checkpointed state 参数，改由调用方外部传入。

未实现或不可验证：

- 没有日志框架配置，无法验证日志采样和脱敏。
- 没有 Tracing Provider，无法验证 PRIVATE 禁用外部 tracing 的实际链路。
- 没有 Redis/Celery/checkpoint 存储，无法验证是否落正文。
- 没有对象存储、向量库、数据库，无法验证项目隔离、删除完整性、保留策略。
- 没有上传/解析/导出模块，无法验证文件类型、大小、恶意文件、临时文件、导出敏感字段。
- 没有真实运行时网络隔离，应用级校验不能替代容器、防火墙、egress gateway 或 Kubernetes NetworkPolicy。

## 10. 工程完整性审计

通过项：

- Python 测试、lint、format、type check 本轮全部通过。
- 当前 Python 模块结构清晰，业务代码未发现真实硬编码密钥。
- 未发现 `TODO`、`FIXME`、`NotImplementedError`、空 `pass` 作为业务占位。

阻塞项：

- 无 README，启动命令和本地开发流程不可验收。
- 无 lock file，依赖可重复安装性未锁定。
- 无 env 示例，配置项和 secret 注入方式不可验收。
- 无 Docker Compose，部署依赖和服务编排不可验收。
- 无 Alembic，数据库 schema 连续性不可验收。
- 无前端工程，UI 权限提示和前端绕权不可验收。
- 无真实数据库数据，无法按“数据库数据和测试结果”验证业务产物。
- 无 Excel 导出物，无法验证导出内容非空且来自数据库。

## 11. 任务状态建议

根据本轮实物验收，只有 `T03 - 数据分级与 PolicyEngine`、`T08 - 文档解析 Provider`、`T09 - 页面、文本块和表格结构化存储` 可以保持 `DONE`。它们具备实际代码和测试覆盖。其他任务即使存在局部实现，也没有满足各自任务的完整验收标准，不能标记为 `DONE`。

特别说明：

- `T04 - Provider 接口和 Fake Provider` 不能标记 `DONE`，因为目前只有 LLM Provider 与 Fake LLM，文档解析 Provider 是本地实现，但 OCR/Embedding/Reranker/ObjectStorage/VectorStore/TraceProvider 仍不齐全。
- `T05 - PRIVATE 启动安全校验` 不能标记 `DONE`，因为安全校验函数已实现并测试，但没有真实启动入口或启动失败退出链路。
- `T10 - LangGraph 状态与节点骨架` 不能标记 `DONE`，因为只有 Scoring 节点，没有完整 LangGraph 状态机和关键节点。
- `T11 - 证据检索与匹配` 不能标记 `DONE`，因为已有应用层 hybrid 合并和项目隔离查询，但没有真实向量索引、向量库后端或 HTTP 检索服务。
- `T17 - 业务完整闭环验收` 不能标记 `DONE`，因为完整链路未实现。

## 12. 下一轮优先级

建议先补齐工程底座，再继续业务能力：

1. 完成 T01：README、最小启动入口、配置加载、健康检查、env 示例。
2. 完成 T02/T05 的启动装配：真实读取环境、构造 `RuntimeSecurityConfig`、启动时强制执行安全校验。
3. 补齐 T04 Provider 接口全套抽象和 Fake 实现，优先把 Embedding / VectorStore / Trace 的真实可测契约补齐。
4. 让 T11 的检索链从应用层编排升级为真实向量检索后端，再进入更高层业务链路。

## 13. 2026-08-11 增量验收：文档解析 Provider 与结构化入库

本轮已真实实现并验证第一个文档能力：通过正式 API 门面上传公开/合成 PDF 或 DOCX，创建解析任务，调用本地 `DocumentParserProvider`，提取页面、文本块、DOCX 表格结构和可用位置信息，写入 SQLite，并通过 API 查询解析结果。

已实现并验证：

- `DocumentParserProvider` 协议、`LocalDocumentParserProvider` 和测试专用 `FakeParserProvider`。
- `ProviderKind.DOCUMENT_PARSER` 纳入 `PolicyEngine` 和启动/任务安全校验。
- `local://...` Provider endpoint 表示本地无网络解析；PRIVATE 公网解析 Provider 会在任务执行前拒绝。
- 上传校验覆盖扩展名、MIME、大小、空文件和基础文件头。
- 解析任务状态覆盖 `pending`、`running`、`succeeded`、`failed`。
- SQLite 结构化表：`documents`、`parse_tasks`、`document_blocks`、`document_tables`。
- PDF 简单文本流解析、DOCX OOXML 文本和表格解析。
- 合成 PDF 解析后质量核对覆盖页码、重复页眉页脚过滤、保守跨页续段、简单管道表格结构保存。
- 扫描/无文本 PDF 返回 `OCR_REQUIRED`，触发后续 OCR 能力入口但不伪造 OCR 文本。
- 重复解析任务按 `document_id + idempotency_key` 幂等；重复执行替换旧块，不生成重复块。
- API 查询按 `project_id` 隔离；原文引用可通过 `document_id + page_number + block_id` 找回；删除会清理解析块、表格、任务、本地文件和临时目录。
- Pydantic schema 校验用于文档记录、任务记录、解析块、表格和解析结果。

本轮实际执行并通过的命令：

- `python3 -m pytest tests/test_document_parsing.py`：`13 passed`。
- `python3 -m pytest`：`66 passed in 0.32s`。
- `python3 -m ruff check .`：`All checks passed!`。
- `python3 -m ruff format --check .`：`40 files already formatted`。
- `python3 -m mypy .`：`Success: no issues found in 33 source files`。
- `python3 -c 'from pathlib import Path; from infrastructure import migrate_database; print(migrate_database(Path("var/document_parse_verify.sqlite3")))'`：输出 `1`。

## 11. RequirementAgent 阶段验收

本轮验收结论：**未通过**。

已验证的事实：

- 仓库中没有独立的 `RequirementAgent` 实现、对应任务服务或持久化入口。
- 当前可运行的 Agent 是 `ScoringAgent`，其能力边界和 Requirement 阶段不一致。
- 当前 API 仅覆盖文档上传、解析任务和解析结果读取，不存在要求提取任务 API。
- 当前任务状态机仅覆盖 `pending -> running -> succeeded / failed` 的文档解析流程，没有 `review_required`、`cancelled` 或 requirement 任务流转。

实际运行结果：

- `python3 -m ruff check .` 通过。
- `python3 -m mypy .` 未通过，报出若干 provider/agent 契约不一致错误。
- `python3 -m pytest "tests/test_scoring_agent.py" "tests/test_document_parsing.py" "tests/test_retrieval_service.py" "tests/test_retrieval_models.py"` 未通过。

阻塞原因：

- 缺少 `RequirementAgent` 本体。
- 缺少要求提取 API、状态机、幂等键链路、取消链路和结果持久化链路。
- 现有 `ScoringAgent` / provider 契约与部分测试还存在接口不一致，不能直接拿来冒充 Requirement 验收通过。

结论：

- 当前仓库不满足进入 `ScoringAgent` 前置验收。
- 不应将 `RequirementAgent` 阶段标记为已完成。

仍未实现或不可扩大解释：

- 真实 OCR 未实现；扫描 PDF 只触发 `OCR_REQUIRED` 并记录限制。
- 复杂 PDF 版面、真实 bbox、图片 OCR、通用跨页版面恢复未实现；当前只支持合成简单文本流中的保守跨页续段。
- FastAPI Web 路由未实现；当前是可测试的正式 API facade。
- ObjectStorageProvider 未实现；当前使用本地项目隔离文件路径。
- 向量检索、Reranker、RequirementAgent、ReviewAgent、响应矩阵和导出未在本轮实现。

任务状态调整：`T08 - 文档解析 Provider`、`T09 - 页面、文本块和表格结构化存储` 可标记为 `DONE`。`T07 - 文件上传与对象存储` 仍为 `PENDING`，因为缺少 ObjectStorageProvider 和完整对象存储验收链路。

- Hybrid + reranker `Recall@5`: `1.0`。
- Hybrid + reranker `MRR@10`: `1.0`。
- Hybrid + reranker `NDCG@10`: `1.0`。
- `degradation_count`: `0`。
- `cross_project_input_candidate_count`: `1`。
- `cross_project_error_recall_count`: `0`。

仍未实现或不可扩大解释：

- 当前 reranker 是本地 lexical reranker，不是生产级语义 reranker 或厂商模型适配器。
- 真实向量库、真实 embedding 索引和正式 HTTP 检索服务仍未实现。
- Reranker 评测使用合成候选，不使用真实企业标书、客户材料或内部文件。
- Reranker 分数只用于候选排序，不能转换为 `SATISFIED`、`PARTIAL` 或其他业务结论。
- `T11 - 证据检索与匹配` 仍保持 `PENDING`，因为完整证据检索基础设施和业务匹配闭环尚未完成。

## 14. 2026-08-24 部署演练与运维验收

本轮验收聚焦部署入口、数据库初始化、启动期安全校验、健康探针、OCR worker 生命周期以及 lease/takeover/fencing 的代码级验证。

已真实实现并验证：

- 新增部署入口 `api.launch:create_deployment_app --factory`，会先从环境变量构造 `RuntimeSecurityConfig`，再运行 `validate_startup_security(...)`，最后创建 FastAPI 应用。
- `BID_AGENT_DEPLOYMENT_MODE` 必须显式提供，未设置会在启动阶段拒绝。
- OCR Provider 可以通过环境变量选择 `fake` 或 `http`，并可从注入的环境映射中读取配置，便于部署和测试复用同一条路径。
- `DocumentRepository` 与 `ProjectRepository` 在启动时仍会自动执行 SQLite migration；数据库初始化与升级路径不依赖手工脚本。
- `GET /health` 与 `GET /ready` 的探针语义保持稳定，`/ready` 只返回数据库状态和 OCR worker 最小运行态。
- `BID_AGENT_ENABLE_OCR_WORKER=1` 时，worker 会在 FastAPI `lifespan` 中启动并在退出时停止。
- 单 worker、重启恢复、lease takeover、attempt 计数和 fencing 语义仍由现有测试覆盖。

本轮实际执行并通过的命令：

- `python3 -m pytest tests/test_launch.py tests/test_http_api.py tests/test_ocr_worker.py tests/test_run_lease_migration.py tests/test_repository_concurrency.py tests/test_security_validation.py`
  - 结果：通过，`63 passed`。
- `python3 -m ruff check .`
  - 结果：通过，`All checks passed!`。
- `python3 -m mypy .`
  - 结果：通过，`Success: no issues found in 65 source files`。
- `python3 -m pytest`
  - 结果：通过，`298 passed`。

未验证原因：

- 真实 Docker Compose 启停：仓库没有 Compose 文件。
- 真实 Kubernetes readiness/liveness：仓库没有集群清单。
- 真实多实例滚动升级：没有部署编排和共享存储环境。
- 真实 PRIVATE 网络出口阻断：只能通过安全校验和测试覆盖，未接入真实网络策略。

原因不是代码缺失，而是仓库当前没有对应的基础设施配置。

## 15. 2026-08-25 Docker Compose 部署方案验收

本轮新增容器化部署方案，并明确 API、OCR worker、数据库和迁移执行之间的边界。业务代码、API 契约、数据库模型、任务状态和并发语义未变更。

新增文件：

- `Dockerfile`：单镜像多角色，非 root 用户 `bidagent`，数据目录 `/var/lib/bid-agent`。
- `docker-compose.yml`：`migrate` / `api` / `worker` 三个角色，共用 named volume `bid-agent-data`。
- `.dockerignore`、`.env.example`：镜像瘦身与配置模板。
- `cli/migrate.py`：显式迁移入口，复用已有 `infrastructure.migrate_database`。
- `tests/test_deployment_compose.py`：部署拓扑契约测试。

对既有代码的唯一改动是在 `api/main.py` 中抽出 `DEFAULT_DATA_DIR`、`DATABASE_FILENAME`、`resolve_data_root()` 和 `resolve_database_path()`，让 `create_app` 和迁移入口共用同一条路径解析逻辑，避免数据库文件名重复硬编码。行为等价。

### 已真实验证

- `BID_AGENT_DATA_DIR=var/compose-rehearsal python3 -m cli.migrate` 实际输出 `{"action": "migrate", "database_filename": "app.sqlite3", "result": "succeeded", "schema_version": 7}`。
- 迁移幂等；作为独立子进程执行成功；输出不含绝对路径。
- 真实启动两个 uvicorn 进程共享同一数据目录：
  - API 角色（`BID_AGENT_ENABLE_OCR_WORKER=0`，端口 8071）`/ready` 返回 `"ocr_worker":{"enabled":false,"running":false,...}`。
  - worker 角色（`=1`，端口 8072）`/ready` 返回 `"ocr_worker":{"enabled":true,"running":true,"thread_alive":true,...}`。
- 停止 worker 进程后，API 进程 `/health` 与 `/ready` 仍然正常，worker 端口关闭；两个进程日志都出现 `Application shutdown complete`，无正文或凭据泄漏。
- 双 worker 副本竞争同一 `PENDING` task：只有一个执行成功，provider 只被调用一次，`attempt_count = 1`。
- 崩溃副本的过期 lease 被重启副本接管并完成，`attempt_count = 2`。
- 被 fence 的副本无法 claim 或 takeover 活跃 lease，也不会写入 blocks。
- `Dockerfile`、`docker-compose.yml`、`.env.example` 中不存在被赋值的密钥变量。

### 本轮实际执行并通过的命令

- `python3 -m pytest tests/test_deployment_compose.py`
  - 结果：通过，`9 passed`。
- `python3 -m ruff check .`
  - 结果：通过，`All checks passed!`。
- `python3 -m ruff format --check .`
  - 结果：通过，`79 files already formatted`。
- `python3 -m mypy .`
  - 结果：通过，`Success: no issues found in 67 source files`。
- `python3 -m pytest`
  - 结果：通过，`307 passed`。

### 未验证及原因

- `docker compose build` / `up` / `--scale worker=2` / `run --rm migrate` / `stop` / `start` 的真实执行：**未验证**。当前开发机没有 `docker` CLI，`docker version` 返回 `command not found`，无法构建镜像或启动容器。Compose 命令与拓扑来自配置文件本身和结构断言，尚未在真机跑通。
- 容器 healthcheck 真实生效、`depends_on.service_completed_successfully` 真实阻塞、`restart: unless-stopped` 真实重启：**未验证**，同上原因。多副本竞争、takeover 与 fencing 是按进程级共享 SQLite 验证的，不是容器级。
- Docker named volume 上的 SQLite 文件锁行为：**未验证**，本轮验证运行在宿主机文件系统上。
- Kubernetes 探针与多实例滚动升级：**未验证**，本阶段按约定只落地 Compose。
- 真实 PRIVATE 网络出口阻断：**未验证**，只有应用级启动校验。
- 真实 OCR 厂商 Provider：**未验证**，本轮只用 `fake` provider 和合成 PDF。

部署口径、升级、停止、恢复和排障流程见 `docs/deployment.md`。

## 16. 2026-08-25 Docker Compose 真实验收尝试

本轮目标是在具备 Docker 的环境中完成真实 Compose 验收。**该目标未达成**，原因是本机不存在任何容器运行时。未修改任何业务代码、worker、lease、takeover、fencing、retry、health、ready 或 runtime status 实现。

### 容器运行时探测结果

- `docker version` 与 `docker compose version` 均返回 `command not found`。
- `docker`、`docker-compose`、`podman`、`nerdctl`、`colima`、`lima`、`finch`、`orb` 均不在 `PATH`。
- Docker Desktop、OrbStack、Rancher Desktop 的常见安装路径均不存在。
- `/var/run/docker.sock` 与 `~/.docker/run/docker.sock` 均不存在。

因此本轮没有执行任何 `docker` 或 `docker compose` 命令，也没有把任何 Compose 行为记为通过。

### 改为执行的静态验证（本轮新增）

- **构建上下文模拟**：把 `Dockerfile` 中 `COPY` 的那一组路径（且仅这一组）复制到临时目录，在其中执行真实 `pip install`，`agents`、`api`、`application`、`cli`、`domain`、`evaluation`、`infrastructure`、`providers`、`workflow` 9 个包全部安装成功。这证明 `RUN pip install --no-cache-dir .` 不会因为漏 `COPY` 而失败。
- **容器命令可执行性**：在仓库目录之外、只把安装产物加入 `PYTHONPATH` 的条件下执行两个容器命令：
  - `python -m cli.migrate` 输出 `{"action": "migrate", "database_filename": "app.sqlite3", "result": "succeeded", "schema_version": 7}`，重复执行结果一致；
  - `api.launch:create_deployment_app` 工厂可导入，暴露 `/health` 与 `/ready`，`BID_AGENT_ENABLE_OCR_WORKER=0` 时 `app.state.ocr_worker` 为 `None`。
  - 这证明镜像里被 `COPY` 的内容足够支撑两个角色启动。
- **Compose 配置结构化断言**：把原先基于字符串匹配的两条断言升级为真实 YAML 解析，新增 6 个测试，覆盖三个角色、`migrate` 的 `command` 与 `restart: "no"`、`api` 与 `worker` 的 `service_completed_successfully` 门控、worker 角色开关互斥、只有 `api` 发布主机端口、三角色共用同一 volume 与同一 `BID_AGENT_DATA_DIR`、探针路径、`restart: unless-stopped`。
- **Dockerfile COPY 路径存在性**断言。
- 密钥不落盘断言保持不变。

Compose 结构断言依赖 PyYAML。PyYAML 当前只是传递依赖、未声明在 dev 依赖中，因此这些断言使用 `pytest.importorskip`，在缺少 PyYAML 的环境会 skip 而非误报通过。

### 本轮实际执行并通过的命令

- `python3 -m pytest tests/test_deployment_compose.py -v`
  - 结果：通过，`14 passed`。
- `python3 -m ruff check .`
  - 结果：通过，`All checks passed!`。
- `python3 -m ruff format --check .`
  - 结果：通过，`79 files already formatted`。
- `python3 -m mypy .`
  - 结果：通过，`Success: no issues found in 67 source files`。
- `python3 -m pytest`
  - 结果：通过，`312 passed`。

### 仍未验证（需要有 Docker 的环境）

- `docker compose build`：镜像能否真实构建，包括基础镜像拉取、`useradd`、在 linux/slim 下安装依赖。
- `docker compose up -d` 与 `--scale worker=2`：服务能否真实启动。
- `depends_on.condition: service_completed_successfully` 在运行时是否真实阻塞 API 与 worker。
- Compose healthcheck 在容器内是否真实通过。
- `restart: unless-stopped` 在副本被 kill 后是否真实重启。
- Docker named volume 上的 SQLite 文件锁行为。
- 容器级双 worker 竞争、容器级 lease takeover 与 fencing（当前只有进程级验证）。
- `docker compose run --rm migrate`、`stop`、`start`、`down` 的实际行为。

结论：第十六阶段的部署**配置与镜像内容**已具备可执行的静态证据，但**容器运行时行为整体未验收**。在有 Docker 的环境跑通第 6 节命令之前，不应把 Compose 部署视为已验证。

### 附带发现

`.gitignore` 本阶段新增了 `.bid-agent-data/`，但 `.bid-agent-data/app.sqlite3` 在更早提交中已被 git 跟踪，`.gitignore` 不影响已跟踪文件。该问题已在本阶段之后单独处理，处理结果见第 17 节。

## 17. 2026-08-25 免 Docker 复核与 SQLite 跟踪状态更正

本轮没有修改任何实现、配置或测试，只执行不依赖 Docker 的验证，并更正文档中已经过期的事实描述。未创建 commit。

### 17.1 本地 SQLite 的版本控制状态（更正第 16 节附带发现）

- 已通过索引删除（`git rm --cached`）取消跟踪，`git ls-files .bid-agent-data` 输出为空。
- 该删除记录目前仍停留在暂存区，`git diff --cached --name-status` 只有一条 `D .bid-agent-data/app.sqlite3`，**尚未提交**。
- 本地文件仍然保留且内容未变：sha256 `ac3527aa929f8f737b247491e915a5c1e7859b6f9d12efbe2b8e6511b9c5b827`，`106496 bytes`，`PRAGMA integrity_check` 为 `ok`，`schema_migrations` 最大版本为 7，与 `infrastructure/migrations.py` 的 `SCHEMA_VERSION = 7` 一致。访问全程使用 `mode=ro` 只读连接。
- 历史提交中仍然存在该文件内容。本轮**没有**执行任何历史重写（`git filter-repo` / BFG / force push）。
- `.DS_Store` 本轮未处理。

### 17.2 本轮实际执行并通过的命令

- `python3 -m pytest tests/test_deployment_compose.py -q` → `14 passed`。PyYAML 6.0.3 在位，6 条 Compose 结构断言真实执行，未被 `importorskip` 跳过。
- `python3 -m pytest` → `312 passed`。
- `python3 -m ruff check .` → `All checks passed!`
- `python3 -m ruff format --check .` → `79 files already formatted`
- `python3 -m mypy .` → `Success: no issues found in 67 source files`
- `git diff --check` → 通过。

### 17.3 进程级与静态验证（真实执行）

构建上下文模拟全部在 `/tmp` 临时目录内完成并已清理，未写入仓库：

- 把 `Dockerfile` 的 COPY 集合（`pyproject.toml`、`README.md` 加 9 个包目录，且仅这些）复制到临时目录并清除 `__pycache__`，在仓库不在 `sys.path` 的条件下运行两个容器角色命令。
- migrate 角色：`python3 -m cli.migrate` 输出 `{"action": "migrate", "database_filename": "app.sqlite3", "result": "succeeded", "schema_version": 7}`，重复执行输出一致。
- 两个真实 uvicorn 进程共享同一数据目录：API 角色（worker 开关为 `0`）`/health` 返回 `{"status":"ok"}`、`/ready` 中 `ocr_worker.enabled` 为 `false`；worker 角色（开关为 `1`）`/ready` 中 `enabled`、`running`、`thread_alive` 均为 `true`，`last_error_type` 为 `null`。
- 只停止 worker 进程：worker 端口关闭，API `/health` 仍正常；两个进程日志都出现 `Application shutdown complete`，对 `api_key`、`BID_AGENT_OCR_API_KEY`、`Traceback` 的扫描命中数均为 0。
- 镜像内容一致性交叉检查：11 个 COPY 路径没有任何一条被 `.dockerignore` 排除；COPY 目录内没有 `*.sqlite3`、`.env`、`.env.*`，也没有嵌套的 `tests/` 或 `docs/`。

### 17.4 因 Docker 环境阻塞而未验证（BLOCKED）

本机没有 Docker CLI，也没有任何替代容器运行时：`docker version` 与 `docker compose version` 均返回 `command not found`；`docker`、`docker-compose`、`podman`、`nerdctl`、`colima`、`lima`、`finch`、`orb` 均不在 `PATH`；`/var/run/docker.sock` 与 `~/.docker/run/docker.sock` 均不存在。本轮不安装软件，因此下列项目**全部 BLOCKED / NOT VERIFIED**，不得记为通过：

- `docker compose config`（配置渲染与校验本身也未执行）。
- `docker compose build`、`up -d`、`--scale worker=2`、`run --rm migrate`、`stop`、`start`。
- 容器 healthcheck 是否真实通过。
- `depends_on.condition: service_completed_successfully` 是否真实阻塞 API 与 worker。
- Docker named volume 上的 SQLite 文件锁行为。
- 容器级双 worker 并发、容器级 lease takeover 与 fencing。现有证据只到进程级。

### 17.5 部署前置条件：`.env` 缺失（未解决）

- 仓库当前**不存在** `.env`，只有 `.env.example`。本轮按约束没有创建 `.env`。
- `docker-compose.yml` 三个服务都声明 `env_file: - .env` 且没有 `required: false`，因此 `.env` 是启动的硬前置条件。
- 真实部署前必须先按 `docs/deployment.md` 第 6.2 节执行 `cp .env.example .env` 并补齐配置，凭据从 secret store 注入。
- 这一项属于未满足的前置条件，不能视为已解决。

### 17.6 观察与后续维护项（本轮不改代码或配置）

- `pyproject.toml` 的 `[tool.setuptools.packages.find].include` 含 `export*`，但 `Dockerfile` 不 COPY `export/`。当前无影响：`export/` 是空目录、未被 git 跟踪，镜像内容中没有任何 `import export`。若 `export/` 将来落地代码，镜像会静默缺包。
- `.dockerignore` 的 `__pycache__/` 是根级 pattern，Docker 不做隐式递归匹配，9 个包目录内的嵌套 `__pycache__` 仍会进入镜像。仅为体积噪音，需要 `**/__pycache__` 才能排掉。

### 17.7 结论

进程级与静态证据在本轮全部复核通过，容器运行时行为仍然整体未验收。在具备 Docker 的环境跑通 `docs/deployment.md` 第 6 节命令之前，Compose 部署不得视为已验证。（该限制已在第 18 节的真实容器运行时验收中解除，本节结论只反映当时的环境。）

## 18. 2026-08-25 Docker Compose 容器运行时真实验收

本轮在 Docker Desktop 4.87.0（Engine 29.7.2，Compose v5.4.0，darwin/arm64）上完成了第 15–17 节一直 BLOCKED 的容器运行时验收。未修改任何应用实现、`Dockerfile`、`docker-compose.yml`、`.dockerignore`、`cli/migrate.py` 或测试；未创建 commit；未执行 `docker compose down`、`down -v`、`docker system prune`、`docker volume prune`。宿主机 `.bid-agent-data/app.sqlite3` 全程未被访问写入，sha256 仍为 `ac3527aa929f8f737b247491e915a5c1e7859b6f9d12efbe2b8e6511b9c5b827`、`106496 bytes`。

按 6.2 节先由 `.env.example` 生成本地 `.env`（gitignored、未提交、不含真实凭据），这是启动的硬前置条件。

### 18.1 环境与前置

- `docker version`：Client 29.7.2 / Server Docker Desktop 4.87.0，Engine 29.7.2，linux/arm64。
- `docker compose version`：v5.4.0。
- `docker info --format '{{.ServerVersion}}'`：29.7.2。
- 起始状态为干净：无 `bid-agent` 相关 volume，无本项目容器，因此首次部署是真正的全新库初始化。

### 18.2 已真实验证并通过

- `docker compose config`：渲染通过，三个服务、`service_completed_successfully` 门控、`127.0.0.1:8000` 端口、共享 volume、探针与 `restart` 策略均与配置文件一致。
- `docker compose build`：构建出 `bid-agent:local`（`sha256:973a6dfe0bd6…`，304MB）。构建上下文 345.2kB，证明 `.dockerignore` 真实生效。
- `docker compose up -d`：创建 volume `agent_bid-agent-data` 并完成首次部署。`migrate` 输出 `{"action": "migrate", "database_filename": "app.sqlite3", "result": "succeeded", "schema_version": 7}`，`Exited (0)`。
- 迁移门控真实阻塞：`up` 日志中 API 与 worker 先 `Waiting`，`migrate` `Exited` 之后才 `Starting`。
- Compose healthcheck 真实通过：`api`（探 `/health`）与 `worker`（探 `/ready`）均 `healthy`，`FailingStreak=0`，`Health.Log` 累积 5 次实际检查。
- 角色边界：宿主机 `curl 127.0.0.1:8000/ready` → `"ocr_worker":{"enabled":false,...}`；worker 容器内 `/ready` → `enabled`、`running`、`thread_alive` 均 `true`，`last_error_type` 为 `null`。
- `docker compose up -d --scale worker=2`：两个副本均 `healthy`，无端口冲突。
- 容器级并发 claim：通过宿主机 HTTP 播种一个 `PENDING` OCR task（创建项目 → 上传合成扫描 PDF → parse 得 `OCR_REQUIRED` → 建 OCR task）后，只有一个副本取到，`attempt_count=1`，另一副本无执行记录。
- 容器级 lease takeover：`docker kill` 掉持有 lease 的副本并重新拉起，过期 lease 被接管，`attempt_count` 由 1 变 2，`lease_owner` 更换为新的 worker id。
- 容器级 fencing：`docker compose run --rm --no-deps worker` 起一次性容器，以陈旧 owner 对活跃 lease 调用 `claim_ocr_task_running` 与 `takeover_ocr_task_running`，两者均返回 `None`，`lease_owner`、`status`、`attempt_count` 均未变。
- named volume 上的 SQLite 并发：3 个容器同时读写同一 volume 上的 `app.sqlite3`，claim 互斥成立，`PRAGMA integrity_check` 为 `ok`。
- `docker compose run --rm migrate`：在已有 volume 上重复执行，输出与首次完全一致（幂等）。
- `docker compose stop` → `docker compose start`：容器全部停止后重启仍 `healthy`，`/health` 正常，volume 数据保留（`projects=1`、`ocr_tasks=1`、schema 版本 7、完整性 `ok`）。
- 日志卫生：4 个容器日志对 `api_key`、`BID_AGENT_OCR_API_KEY`、`Traceback`、`password`、`secret` 的命中数均为 0。

本轮 OCR 用 `fake` provider 且未配置预置响应，`FakeOCRProvider` 会抛 `RuntimeError`，task 因此按预期失败。验证到的是容器级 claim 互斥、attempt 计数、takeover 与 fencing，**不是**成功的 OCR 产出；worker 日志只有 `ocr worker failed to execute task` 一行，无正文与 traceback。

### 18.3 仍未验证（NOT VERIFIED）及原因

- `restart: unless-stopped` 在**异常退出**后自动重启：本环境无法构造。`docker kill` 属于用户主动停止，按 Docker 语义 `unless-stopped` 有意不重启（实测 `exit=137`、`RestartCount=0`，符合预期而非缺陷）；容器内 `kill -9 1` 对 PID namespace 的 init 进程无效。`docker inspect` 已确认策略为 `unless-stopped`，但策略在异常退出路径上的实际行为未被触发验证。
- `docker compose down`：按本轮约束未执行。
- Kubernetes 探针与滚动升级：本阶段按约定只落地 Compose。
- 真实 PRIVATE 网络出口阻断：仍只有应用级启动校验。
- 真实 OCR 厂商 Provider：仍只用 `fake` provider 与合成 PDF。
- BuildKit（`docker buildx`）构建路径：失败，见 18.4。本轮镜像由 classic builder 用同一个 `Dockerfile` 构建。

### 18.4 本轮遇到的环境问题（均为工具链/网络问题，未改仓库配置）

- `docker-credential-desktop` 不在非交互 shell 的 `PATH` 中，导致构建报 `error listing credentials`。把 `~/.docker/bin` 加入 `PATH` 解决。
- BuildKit 报 `failed to dial gRPC: ... header key "x-docker-expose-session-sharedkey" contains value with non-printable ASCII characters`：BuildKit 把构建上下文绝对路径写进 HTTP/2 header，而仓库目录名含非 ASCII 字符（`标书agent`）。改用 `DOCKER_BUILDKIT=0 COMPOSE_DOCKER_CLI_BUILD=0` 的 classic builder 后构建成功。根治需把仓库放到纯 ASCII 路径，与 `Dockerfile` 无关。
- 拉取 `python:3.12-slim` 时两次出现 `failed to fetch anonymous token: ... context deadline exceeded`，第 3 次重试成功。属于到 `auth.docker.io` 的出口不稳定。

### 18.5 结论

Compose 部署的容器运行时行为已可判定为通过，仅剩 18.3 列出的项目保持 NOT VERIFIED。第 15–17 节中标为 BLOCKED 的容器运行时条目由本节取代；`docs/deployment.md` 第 7.3 与 7.6 节已同步为同一口径。
