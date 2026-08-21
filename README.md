# 标书agent

面向政企招投标场景的 Python 后端工程，当前重点覆盖：

- 招标文档上传、解析、结构化落库
- 项目级检索与混合检索编排
- 数据分级、模式路由和安全校验
- 评分项抽取与结果校验
- 公开/合成数据的评测入口

这个仓库目前还不是完整产品闭环。它更接近一个可验证的后端骨架，已经把最关键的安全边界和部分文档处理链路做实了，但项目创建、完整 HTTP 服务、前端工作台、响应矩阵、审核流、导出和真实 OCR/向量库等能力仍未完成。

## 现状概览

已实现并有测试覆盖的能力：

- `domain/`
  - `DataLevel`、`DeploymentMode`、`ProviderKind` 等基础枚举
  - 不可变 `ExecutionContext`
  - 确定性 `PolicyEngine`
- `application/`
  - 上传前文件校验
  - PRIVATE 启动/任务安全校验
  - 文档上传、解析、删除
  - 基于 SQLite 的项目级检索编排
  - 评分抽取服务
- `providers/`
  - LLM 抽象和 Fake Provider
  - 本地文档解析 Provider
  - 测试用 Fake Parser
- `infrastructure/`
  - SQLite 文档仓库
  - 项目隔离查询
  - 解析块、表格、任务、评分运行记录的持久化
- `api/`
  - 版本化 API 语义门面
  - 当前以可测试 facade 形式存在，不是 FastAPI 路由
- `workflow/`
  - 评分项抽取节点
  - 节点级安全校验
- `tests/`
  - PolicyEngine
  - 文档解析与结构化入库
  - 检索服务
  - 评分抽取
  - 需求解析输出校验

未完成或只完成局部的能力：

- 真实 FastAPI 服务入口
- `project` 创建与执行编排闭环
- OCR、Embedding、Reranker、ObjectStorage、VectorStore、Trace Provider 的真实实现
- 完整 LangGraph 状态机
- `RequirementAgent`、`TechnicalResponseAgent`、`ReviewAgent`
- 响应矩阵
- 人工审核
- Word / Excel 导出
- 前端工作台
- Docker Compose
- Alembic 迁移

## 设计原则

本仓库遵循以下约束：

- `PUBLIC_DEMO` 与 `PRIVATE` 必须严格隔离
- 数据等级由 `PolicyEngine` 决定，不能由 Agent 或 LLM 决定
- `ExecutionContext` 创建后不可变
- 文档内容始终视为不可信输入
- Agent 之间只传结构化且最小必要的数据
- 日志、Trace、checkpoint 不能泄露正文
- 所有重要结论必须可回链到 `document_id`、`page_number`、`block_id`、`quote`

对应设计说明见：

- `docs/architecture.md`
- `docs/security.md`
- `docs/roadmap.md`

## 目录说明

- `domain/`：领域模型、策略、上下文、检索结果等核心对象
- `application/`：用例编排、校验、解析、检索、评分服务
- `providers/`：外部能力抽象接口和本地/Fake 实现
- `infrastructure/`：SQLite 仓库和迁移
- `api/`：文档 API 门面
- `workflow/`：LangGraph 节点
- `tests/`：单元测试和集成测试
- `cli/`：评测 CLI
- `docs/`：架构、安全、路线图、验收记录

## 快速开始

### 环境要求

- Python 3.12+

### 安装依赖

```bash
python -m pip install -e ".[dev]"
```

### 运行测试

```bash
python -m pytest
```

### 代码检查

```bash
python -m ruff check .
python -m ruff format --check .
python -m mypy .
```

## 常见操作

### 运行公开/合成数据评测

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

### 文档上传与解析

当前仓库提供的是可测试的 API facade，不是 Web 服务器。典型流程是：

1. 上传公开或合成 PDF/DOCX
2. 创建解析任务
3. 执行解析任务
4. 查询解析块和表格
5. 删除文档并清理本地数据

对应语义由 `api/document_api.py` 暴露，实际解析逻辑在 `application/document_service.py`。

### 检索

当前支持两类检索：

- 基于已解析块的项目级关键词检索
- 注入 `EmbeddingProvider` / `VectorStoreProvider` 后的向量检索
- 混合检索编排

对应实现位于 `application/retrieval_service.py`。

### 评分抽取

评分项抽取由 `application/scoring_service.py` 和 `workflow/scoring_node.py` 驱动，特点是：

- 依赖 `ExecutionContext`
- 依赖 `ProviderRegistry`
- 模型输出必须先过 Schema 校验
- 结果必须带证据引用
- 无效 JSON、假引用、缺分值、重复项都会被拒绝或降级

## 配置与运行说明

目前仓库没有完整的应用启动器、`.env` 示例或 Docker Compose 文件，因此还不能直接按“启动一个完整服务”的方式验收。

当前最可靠的验证方式是：

- 跑测试
- 跑静态检查
- 运行评测 CLI

如果后续补齐 Web 服务入口，这里再补启动命令和部署说明。

## 已知限制

- 没有真实 FastAPI 路由
- 没有前端工程
- 没有真实 OCR、Embedding、Reranker、对象存储、向量库、Trace provider
- 没有完整响应矩阵与审核流
- 没有 Word / Excel 导出模块
- 没有 Alembic 迁移

这些不是文档遗漏，而是当前仓库真实的实现状态。

## 测试与验收

建议的最低验证顺序：

```bash
python -m pytest
python -m ruff check .
python -m ruff format --check .
python -m mypy .
```

仓库中的验收记录和阶段结论见：

- `docs/acceptance-report.md`
- `docs/tasks.md`

## 许可与边界

这个仓库面向招投标辅助分析，不做自动报价决策、不生成法律意见、不替代商务承诺。

PUBLIC_DEMO 只应处理公开、合成或不可逆脱敏文件。PRIVATE 只应处理经授权的一般内部敏感文件，且必须满足内网 Provider 和默认无网络出口的要求。
