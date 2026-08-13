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
