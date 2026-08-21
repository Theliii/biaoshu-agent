# 解析兼容性与质量基线

本文记录 v0.1.0 本地 HTTP 闭环下的真实文档解析能力。当前解析器为 `LocalDocumentParserProvider`，只使用 Python 标准库，不调用外部 OCR、LLM、Embedding、VectorStore、前端或异步队列。

## 当前支持范围

- 文件类型：PDF、DOCX。
- 上传大小：单文件最大 20 MiB，超过后返回 `FILE_TOO_LARGE`。
- PDF 页数：最多 200 页，超过后解析任务失败，错误类型为 `PARSER_ERROR`。
- DOCX ZIP 包：
  - 最多 256 个成员。
  - 解压后总大小最多 25 MiB。
  - 单成员压缩比最大 100。
  - 禁止绝对路径、`..` 路径穿越和反斜杠路径穿越。
- 解析模式：同步本地解析。当前没有可强制中断标准库解析过程的跨平台超时机制；已通过文件大小、页数、ZIP 成员数、解压体积和压缩比限制降低资源风险。

## 样本矩阵

| 样本 | 最终状态 | 页数/逻辑页 | blocks | tables | 关键文本 | 顺序/表格 | OCR | 稳定错误 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 正常文本 PDF | completed | 1 | >=1 | 0 | 出现 | 文本顺序稳定 | 否 | 无 |
| 多页文本 PDF | completed | 实际页数，最大 200 | 每页文本块 | 0 或 pipe 表格 | 出现 | 按页顺序稳定 | 否 | 无 |
| 扫描型 PDF | parse_failed | 可识别页数 | 0 | 0 | 不回传正文 | 不生成伪 blocks | 是 | `OCR_REQUIRED` |
| 文本与扫描页混合 PDF | parse_failed | 可识别页数 | 0 | 0 | 不回传正文 | 不忽略扫描页 | 是 | `OCR_REQUIRED` |
| 普通 DOCX | completed | 1 | >=1 | 0 | 出现 | 文档 XML 顺序稳定 | 否 | 无 |
| 含标题、段落和表格的 DOCX | completed | 1 | 文本块 + 表格块 | >=1 | 出现 | 表格行列基本保持 | 否 | 无 |
| 空 DOCX | parse_failed | 1 | 0 | 0 | 不回传正文 | 不生成伪 blocks | 否 | `NO_TEXT_EXTRACTED` |
| 损坏或截断 PDF/DOCX | parse_failed | 不保证 | 0 | 0 | 不回传正文 | 不生成伪 blocks | 否 | `PARSER_ERROR` |
| 扩展名与内容不一致 | unsupported/validation failed | 不适用 | 0 | 0 | 不回传正文 | 不适用 | 否 | `VALIDATION_ERROR` 或 `UNSUPPORTED_FILE_TYPE` |
| DOCX 压缩比或解压体积异常 | parse_failed | 不适用 | 0 | 0 | 不回传正文 | 不适用 | 否 | `PARSER_ERROR` |

说明：

- 表中的 `completed` 对应 parse task `succeeded` 和 document status `parsed`。
- 表中的 `parse_failed` 对应 parse task `failed` 和 document status `failed`；当前领域模型没有单独的 document status `ocr_required`，OCR 需求通过 parse task `error_type=OCR_REQUIRED` 表达。
- HTTP 解析接口保持现有成功响应结构：解析请求本身可返回 200，失败信息体现在 `parse_task.status=failed`、`parse_task.error_type` 和 `parsed_document=null`。

## OCR_REQUIRED 判断依据

当前不会对扫描页做 OCR，也不会伪造空文本结果。满足以下任一条件时使用 `OCR_REQUIRED`：

- PDF 没有可提取文本 stream。
- PDF 包含图片/XObject 内容但没有可提取文本。
- PDF 页数多于可提取文本页数，例如文本页和扫描页混合。

`OCR_REQUIRED` 是 retryable 失败，表示后续接入真实 OCR 后可以重试；当前阶段不接入 OCR 服务。

## 安全与错误响应

- 上传和解析错误不返回本地绝对路径。
- 错误信息不包含文档正文、完整 prompt、Provider 原始响应或 SQLite traceback。
- DOCX 解析只读取 ZIP 内部文件，不解压到目标目录，因此路径穿越样本会在读取前失败。
- 解析任务临时目录会在成功或失败后清理。
- 扫描 PDF、空文档和损坏文件不会落库伪造 blocks 或 tables。

## 仍无法处理的文档类型

- 图片型 PDF 的文字识别。
- 同一 PDF 中文本层与扫描页混合时的部分成功抽取。
- 复杂 PDF 字体编码、布局重建、跨列阅读顺序、坐标还原。
- DOC、WPS、ODT、XLS/XLSX、PPT/PPTX、图片文件。
- 加密 PDF、密码保护 DOCX。
- 需要真实 OCR、版面分析或表格识别模型的文档。
