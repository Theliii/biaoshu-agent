# MVP 任务拆分

本文档将 MVP 拆成可以由单次 AI 编程会话独立完成并独立验收的任务。每个任务都必须在同一会话内完成实现、测试与最小验证，不允许把“实现整个后端”这类大任务直接当作单个条目。

## 任务状态约定

- `PENDING`：未开始，或已有局部代码但尚未满足本任务完整验收标准
- `IN_PROGRESS`：当前正在推进
- `DONE`：已完成并通过代码与测试验收

## 2026-08-10 实物验收结论

本次验收只依据当前代码、配置、测试与实际运行结果，不依据本文档原有状态推断完成度。当前只有 `T03 - 数据分级与 PolicyEngine` 满足 `DONE` 标准；其他任务即使已有局部实现，也因缺少完整验收链路、启动入口、Provider 全套接口、数据库、前端、导出或端到端测试，暂不标记为 `DONE`。详细结论见 `docs/acceptance-report.md`。

## 2026-08-11 增量验收结论

本次已实现并验证“文档解析 Provider 和结构化入库”这一真实能力。已通过正式 API 门面跑通：上传公开/合成 PDF 或 DOCX -> 创建解析任务 -> 调用真实本地解析 Provider -> 提取页、文本块、DOCX 表格结构和可用位置信息 -> SQLite 持久化 -> API 查询解析块/表格 -> 删除清理。`T08 - 文档解析 Provider` 和 `T09 - 页面、文本块和表格结构化存储` 可标记为 `DONE`；`T07 - 文件上传与对象存储` 仍不整体标记 `DONE`，因为当前只有本地文件存储和上传校验，没有 ObjectStorageProvider。真实 OCR、业务 Agent、响应矩阵和前端未实现。

## 2026-08-28 可审计导出增量

- 已增加 `ExportRun`、`ExportArtifact`、幂等创建、不可变快照、JSON/XLSX 制品、SHA-256 下载校验和项目删除清理。
- FINAL 由确定性规则检查审批、必填响应、校验结果和证据来源；DRAFT 明确标记为“内部草稿，非投标承诺”。
- XLSX 包含项目信息、响应矩阵、校验明细和审核历史四个工作表，并执行公式注入防护。
- React 导出中心已接入工作台，展示 JSON/XLSX/DOCX；支持 FINAL/DRAFT、`project.export` 权限提示、幂等创建、有限轮询、完成制品下载和安全错误展示。
- 本地制品默认保留 7 天；下载前执行项目归属、状态、路径边界、文件存在、大小和 SHA-256 校验。提供受权限保护的 reconciliation API，处理过期、缺失、孤立、越界和哈希不匹配文件。
- 生产对象存储、制品扫描、自动调度和生产级备份/告警仍为 `PENDING`。本地 reconciliation 不是生产灾备能力。

## 2026-08-28 异步任务与 Provider Contract 增量

- 通用 `TaskRun` 已支持完整状态集合、项目级幂等指纹冲突、持久化执行上下文摘要、取消、恢复、heartbeat 和 stale recovery。
- Worker 领取任务使用 `lease_owner`、`lease_expires_at` 和 `lease_version`；完成、失败、重试写回必须匹配当前租约，旧 Worker 不能覆盖新 Worker。
- 可重试错误使用服务端有限指数退避，并持久化 `next_retry_at`；客户端不能提交 provider、endpoint、model、timeout 或 retry policy。
- OCR、LLM、Embedding 已提供统一的 network-free fake ContractProvider，仅供 development/test。没有接入真实云端 Provider。
- 当前 Worker 是最小 in-process daemon thread，用于本地演练和测试；它不是分布式可靠队列，也不承诺进程崩溃后的 exactly-once 执行。
- 同步解析、需求抽取、评分、审核和导出 API 保持原有路径与生命周期，异步 API 当前只创建和管理通用 TaskRun，未强行重写既有业务链路。

## 排除范围

以下内容不纳入当前 MVP 任务：

- 报价生成
- 完整标书自动生成
- 真实招投标平台对接
- 国家秘密处理
- Agentic RL
- 租户计费
- 复杂组织权限
- 无法通过实验说明价值的额外 Agent

---

## T01 - 项目骨架和本地开发环境

- **目标**：建立可运行的仓库骨架、本地开发约定、基础目录结构和最小启动入口。
- **前置依赖**：无。
- **输入与输出**：
  - 输入：项目目标、架构文档、开发规范。
  - 输出：基础目录、README 占位（如需要）、开发脚本、环境示例、最小运行入口。
- **涉及模块**：`api/`、`application/`、`domain/`、`workflow/`、`providers/`、`infrastructure/`、`export/`、`tests/`、`docs/`。
- **非目标**：不实现业务逻辑、不接入真实模型、不实现文档解析。
- **验收标准**：
  - 仓库可在本地启动一个最小服务或占位应用。
  - 目录结构与 `AGENTS.md`、`docs/architecture.md` 一致。
  - 基础配置可被测试或启动命令读取。
- **单元测试与集成测试**：
  - 单元：目录常量、配置加载、基础环境变量校验。
  - 集成：最小启动命令和健康检查。
- **安全检查**：
  - 不硬编码密钥、模型名、外部地址、绝对路径。
  - 不在启动日志中输出正文或敏感配置。
- **实际验证命令**：
  - `python -m pytest`
  - `python -m ruff check .`
- **风险点**：目录结构一次性设计错误会影响后续所有任务。
- **当前状态**：`PENDING`

---

## T02 - 双模式配置模型

- **目标**：实现 `PUBLIC_DEMO` / `PRIVATE` 的配置模型、启动参数和模式路由基础。
- **前置依赖**：T01。
- **输入与输出**：
  - 输入：模式定义、数据等级定义、部署约束。
  - 输出：模式配置对象、环境配置解析、启动时模式选择结果。
- **涉及模块**：`infrastructure/`、`application/`、`domain/`。
- **非目标**：不实现 Provider 细节、不做任务编排。
- **验收标准**：
  - 能区分两种模式并加载不同配置。
  - PRIVATE 与 PUBLIC_DEMO 的默认约束不同且可验证。
- **单元测试与集成测试**：
  - 单元：模式解析、默认值、非法模式拒绝。
  - 集成：不同环境配置下启动结果不同。
- **安全检查**：
  - PRIVATE 模式必须默认禁止外网依赖配置。
  - 不允许静默降级为 PUBLIC_DEMO。
- **实际验证命令**：
  - `python -m pytest`
  - `python -m ruff check .`
- **风险点**：模式与数据等级混用会导致后续 PolicyEngine 失真。
- **当前状态**：`PENDING`

---

## T03 - 数据分级与 PolicyEngine

- **目标**：实现项目数据分级、模式准入、外发判定和拒绝原因输出。
- **前置依赖**：T02。
- **输入与输出**：
  - 输入：项目、数据等级、模式、Provider 计划、目标网络位置。
  - 输出：`allow / deny / reason` 决策结果。
- **涉及模块**：`domain/`、`application/`。
- **非目标**：不做 LLM 判断，不做文档内容语义推断。
- **验收标准**：
  - `RESTRICTED` 一律拒绝。
  - PRIVATE 下公网 Provider、外部遥测、外部对象存储拒绝。
  - PolicyEngine 是唯一入口，不允许绕过。
- **单元测试与集成测试**：
  - 单元：各模式、各数据等级、各外发点规则。
  - 集成：从项目创建到策略校验的完整拒绝链路。
- **安全检查**：
  - 不在 Agent 内做数据是否允许外发的判断。
  - 拒绝原因不能泄露敏感正文。
- **实际验证命令**：
  - `python -m pytest`
  - `python -m ruff check .`
- **风险点**：规则遗漏会直接破坏 PRIVATE 安全边界。
- **当前状态**：`DONE`

---

## T04 - Provider 接口和 Fake Provider

- **目标**：定义所有 Provider 抽象接口，并提供可用于本地测试的 Fake Provider。
- **前置依赖**：T02、T03。
- **输入与输出**：
  - 输入：Provider 合同、最小请求/响应 Schema。
  - 输出：`LLMProvider`、`OCRProvider`、`EmbeddingProvider`、`RerankerProvider`、`ObjectStorageProvider`、`VectorStoreProvider`、`TraceProvider` 接口与 Fake 实现。
- **涉及模块**：`providers/`、`domain/`、`tests/`。
- **非目标**：不接真实厂商 SDK，不做高保真模型能力。
- **验收标准**：
  - 所有上层代码只依赖抽象接口。
  - Fake Provider 能支撑单元测试和集成测试。
- **单元测试与集成测试**：
  - 单元：接口契约、返回值序列化、错误分支。
  - 集成：Fake Provider 在完整流程中可替换真实 Provider。
- **安全检查**：
  - 不能把厂商 SDK 直接暴露到业务层。
  - 不能让 Fake Provider 冒充真实外部连接。
- **实际验证命令**：
  - `python -m pytest`
  - `python -m ruff check .`
- **风险点**：接口设计不稳会导致后续所有适配层返工。
- **当前状态**：`PENDING`
- **2026-08-10 实物验收备注**：已验证 `LLMProvider`、`ProviderRegistry` 和 `FakeLLMProvider` 的局部能力；但未实现 `OCRProvider`、`EmbeddingProvider`、`RerankerProvider`、`ObjectStorageProvider`、`VectorStoreProvider`、`TraceProvider` 及其 Fake 实现，未达到本任务完整验收标准。

---

## T05 - PRIVATE 启动安全校验

- **目标**：实现 PRIVATE 启动前的确定性安全检查和拒绝机制。
- **前置依赖**：T02、T04。
- **输入与输出**：
  - 输入：启动配置、Provider 地址、Tracing 配置、存储配置。
  - 输出：通过/拒绝结果和明确拒绝原因。
- **涉及模块**：`application/`、`infrastructure/`、`domain/`。
- **非目标**：不做运行时自动修复，不做仅告警不拒绝的处理。
- **验收标准**：
  - PRIVATE 发现公网 Provider、外部 Tracing、外部对象存储时拒绝启动。
  - 检查结果可追踪、可测试。
- **单元测试与集成测试**：
  - 单元：每类配置违规场景。
  - 集成：启动命令在违规配置下失败退出。
- **安全检查**：
  - 失败必须拒绝，不允许只打印 warning。
  - 不输出密钥和正文到日志。
- **实际验证命令**：
  - `python -m pytest`
  - `python -m ruff check .`
- **风险点**：启动期安全检查若可绕过，后续所有任务都不可信。
- **当前状态**：`PENDING`
- **2026-08-10 实物验收备注**：已验证 `validate_startup_security`、`validate_task_security` 的配置级拒绝逻辑和测试覆盖；并修复了 `RuntimeSecurityConfig.environment=None` 时未读取真实进程环境的缺口。仓库仍没有真实启动入口、启动命令、配置加载或违规配置下失败退出链路，未达到本任务完整验收标准。

---

## T06 - 项目、文档和任务领域模型

- **目标**：建立项目、文档、任务、执行上下文和证据引用的核心领域模型。
- **前置依赖**：T02、T03。
- **输入与输出**：
  - 输入：项目创建信息、上传文档元数据、执行请求。
  - 输出：`Project`、`Document`、`ExecutionContext`、`Task`、`SourceRef` 等领域对象。
- **涉及模块**：`domain/`、`application/`、`infrastructure/`。
- **非目标**：不做复杂权限系统，不做跨租户共享。
- **验收标准**：
  - 领域对象能表达项目、文档、执行、任务和引用关系。
  - `ExecutionContext` 不可变。
  - `SourceRef` 满足最小字段要求。
- **单元测试与集成测试**：
  - 单元：构造、校验、不可变约束。
  - 集成：创建项目后可关联文档与执行。
- **安全检查**：
  - 不让文档内容污染领域规则。
  - 不保存正文到不该保存的对象中。
- **实际验证命令**：
  - `python -m pytest`
- **风险点**：领域模型一旦缺少关键字段，后续响应矩阵会补不回来。
- **当前状态**：`PENDING`

---

## T07 - 文件上传与对象存储

- **目标**：实现文件上传、文件类型与大小校验、对象存储写入和删除入口。
- **前置依赖**：T04、T05、T06。
- **输入与输出**：
  - 输入：上传文件流、文件元数据、项目上下文。
  - 输出：文件对象 ID、存储 URI、校验结果。
- **涉及模块**：`api/`、`application/`、`infrastructure/`、`providers/`。
- **非目标**：不做 OCR，不做结构化解析。
- **验收标准**：
  - 非法文件类型和超限文件被拒绝。
  - 文件能按项目隔离存储。
  - 支持删除和回收标记。
- **单元测试与集成测试**：
  - 单元：校验逻辑、存储路径生成、删除语义。
  - 集成：上传后可在对象存储中读取，删除后不可再读。
- **安全检查**：
  - PRIVATE 对象存储必须位于内网。
  - 上传日志不得包含正文。
- **实际验证命令**：
  - `python -m pytest`
  - `python -m ruff check .`
- **风险点**：存储隔离错位会引发跨项目泄漏。
- **当前状态**：`PENDING`

---

## T08 - 文档解析 Provider

- **目标**：接入文档解析 Provider，并完成本地 PDF / DOCX 解析的最小适配。
- **前置依赖**：T04、T05、T07。
- **输入与输出**：
  - 输入：上传后本地存储中的原始文档。
  - 输出：解析后的页面文本、文本块、DOCX 表格结构和 parser 元数据。
- **涉及模块**：`providers/`、`application/`、`api/`、`tests/`。
- **非目标**：不做 OCR，不做最终响应矩阵，不做导出，不做向量检索、Reranker 或 Agent。
- **验收标准**：
  - 能对 PDF 和 DOCX 完成真实本地解析，不使用静态字符串或预置 JSON 冒充结果。
  - 扫描型无文本 PDF 返回 `OCR_REQUIRED`，触发后续 OCR 能力入口但不伪造 OCR 文本。
  - PUBLIC_DEMO 和 PRIVATE 均通过 `DocumentParserProvider` 接口调用解析器。
  - PRIVATE 下公网解析 Provider 在任务执行前被拒绝。
  - FakeParserProvider 只用于测试。
- **单元测试与集成测试**：
  - 单元：FakeParserProvider 请求记录与异常注入。
  - 集成：合成 PDF、合成 DOCX、扫描 PDF、解析失败、PRIVATE 公网 Provider 拒绝。
- **安全检查**：
  - PRIVATE 只能走本地或内网解析路径。
  - 不把正文写入日志或完整 trace；失败只记录错误类型和概括信息。
- **实际验证命令**：
  - `python3 -m pytest tests/test_document_parsing.py`
  - `python3 -m pytest`
  - `python3 -m ruff check .`
  - `python3 -m ruff format --check .`
  - `python3 -m mypy .`
- **风险点**：当前标准库 PDF 解析器仅支持简单可抽取文本流，复杂 PDF 或扫描件仍需要后续真实 OCR/版面引擎。
- **当前状态**：`DONE`
- **2026-08-11 实物验收备注**：已验证 `LocalDocumentParserProvider` 使用标准库解析真实 PDF 内容流和 DOCX OOXML，表格以行/列和 cells JSON 保存；合成 PDF 质量核对覆盖页码、重复页眉页脚过滤、保守跨页续段、简单管道表格、扫描件 `OCR_REQUIRED`、引用找回和重复解析幂等；当前无真实 OCR 能力。

---

## T09 - 页面、文本块和表格结构化存储

- **目标**：把解析结果落成页面、文本块、表格和引用位置的结构化存储。
- **前置依赖**：T06、T08。
- **输入与输出**：
  - 输入：解析后的页面内容、文本块、表格和可用位置信息。
  - 输出：`documents`、`parse_tasks`、`document_blocks`、`document_tables` 结构化数据和 API 查询结果。
- **涉及模块**：`domain/`、`infrastructure/`、`application/`、`api/`、`tests/`。
- **非目标**：不做业务抽取，不做证据判断，不做向量入库。
- **验收标准**：
  - 保存 `document_id`、`page_number`、`block_id`、`block_type`、`text`、`bounding_box`、`parser_name`、`parser_version`。
  - 表格保存结构化 rows/cells，不只保存纯文本。
  - 解析任务支持 `pending`、`running`、`succeeded`、`failed`。
  - 同一文档和同一解析幂等键重复提交返回稳定任务；重复解析替换旧块，不产生无关重复块。
  - API 查询按 `project_id` 隔离。
  - 原文引用可通过 `document_id + page_number + block_id` 找回对应解析块。
  - 删除文档清理解析块、表格、任务和本地文件/临时目录。
- **单元测试与集成测试**：
  - 集成：PDF/DOCX 入库查询、重复任务提交、重复解析、删除清理、SQLite migration。
- **安全检查**：
  - 不把完整正文写入错误或日志字段。
  - `project_id` 贯穿查询链路，块/表查询通过 documents 表做项目隔离。
- **实际验证命令**：
  - `python3 -m pytest tests/test_document_parsing.py`
  - `python3 -m pytest`
  - `python3 -m ruff check .`
  - `python3 -m ruff format --check .`
  - `python3 -m mypy .`
  - `python3 -c 'from pathlib import Path; from infrastructure import migrate_database; print(migrate_database(Path("var/document_parse_verify.sqlite3")))'`
- **风险点**：当前 SQLite 迁移是标准库本地迁移，不是 Alembic；后续接 PostgreSQL/Alembic 时需要迁移兼容。
- **当前状态**：`DONE`
- **2026-08-11 实物验收备注**：已验证结构化入库、API 查询、失败记录、引用块按 `document_id + page_number + block_id` 找回、幂等重试和删除清理；位置信息字段存在，当前标准库解析器无法取得真实 bbox 时保存为 `null`。

---

## T10 - LangGraph 状态与节点骨架

- **目标**：搭建 LangGraph State、节点框架、分支、暂停和恢复机制。
- **前置依赖**：T03、T06、T09。
- **输入与输出**：
  - 输入：`ExecutionContext`、文档 ID、块 ID、任务请求。
  - 输出：状态机流转结果、checkpoint、可恢复执行状态。
- **涉及模块**：`workflow/`、`application/`、`infrastructure/`。
- **非目标**：不实现复杂领域推理，不生成最终响应矩阵。
- **验收标准**：
  - 有清晰的 State 结构。
  - `ValidatePolicy`、`RunRuleChecks` 等关键节点存在。
  - 支持中断、恢复、重复执行。
- **单元测试与集成测试**：
  - 单元：节点状态转换、分支条件、恢复条件。
  - 集成：最小工作流可从输入流转到结束态。
- **安全检查**：
  - checkpoint 只保存最小状态与对象 ID。
  - 重新恢复后仍需重新执行 PolicyEngine。
- **实际验证命令**：
  - `python -m pytest`
- **风险点**：状态机一旦设计成不可恢复，后续人工审核和重试都难做。
- **当前状态**：`PENDING`
- **2026-08-10 实物验收备注**：已验证评分项抽取节点的最小状态 delta 和执行前安全校验；但没有完整 LangGraph State、graph 编排、`ValidatePolicy`、`RunRuleChecks`、中断恢复或最小工作流闭环，未达到本任务完整验收标准。
- **2026-08-13 Requirement 阶段验收备注**：当前仓库未发现独立 `RequirementAgent` 实现，且现有 `ScoringAgent` / provider 契约存在不一致；Requirement 阶段验收结论为未通过。

---
