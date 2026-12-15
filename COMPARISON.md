# 同类 RAG 项目对比

外部项目的功能和 Star 数沿用 2026-12-11 的快照。本工程更新至 2026-12-15，详见[界面预览](README.md#界面预览)与[评测结果](README.md#质量升级与复测)。

## 结论先行

本工程属于**轻量服务层**，直接对标 `LibreChat-AI/rag-api`，不是 Dify / RAGFlow / MaxKB 那类完整平台。

- **强项**：pgvector + pg_trgm 双路混合检索（RRF）、HNSW 保证"上传即可查"、带引用的 SSE 问答、一条 Docker Compose 起全套、代码完全可控。
- **已实现**的能力包括管理端认证、知识库授权、审计、持久化队列、会话记忆、MCP、OCR、检索调试和批量评测。
- **待验证**的重点是大库检索质量、复杂表格识别与证据忠实度。当前评测只有 7 份合成文档和 6 道题，不能据此比较项目间的准确率。

## 数据快照

| 项目 | Star | 语言 | 定位 |
|---|---:|---|---|
| **本工程** | — | Python | FastAPI + pgvector 轻量问答服务 |
| LibreChat-AI/rag-api | 929 | Python | ID-based RAG FastAPI，LibreChat 后端 |
| superlinear-ai/raglite | 1,219 | Python | RAG 工具库，算法最重 |
| pathwaycom/serviette | 58,612 | Python | no-code、实时增量、8 种向量库 |
| 1Panel-dev/MaxKB | 23,297 | Python | 企业级智能体/知识库平台 |
| Tencent/WeKnora | 39,336 | Go | 开源知识平台，多租户 + rerank + 评测 |
| langgenius/dify | 162,832 | Python | Agentic workflow + RAG 平台 |
| infiniflow/ragflow | 95,439 | Go | 深度文档理解 + 上下文引擎 |
| Mintplex-Labs/anything-llm | 69,092 | JavaScript | 本地优先的全栈 RAG 应用 |
| labring/FastGPT | 30,193 | TypeScript | 可视化知识库/工作流 |
| chatchat-space/Langchain-Chatchat | 38,728 | Python | LangChain 中文知识库，FAISS/Milvus 为主 |

## 轻量层能力矩阵

| 维度 | 本工程 | rag-api | RAGLite | serviette |
|---|---|---|---|---|
| 向量库 | pgvector | pgvector / Atlas Mongo | DuckDB / PostgreSQL | 8 种（含 pgvector） |
| 混合检索 | 向量 + pg_trgm，RRF | 纯向量 | tsvector + pgvector，RRF | 向量 + 进程内 BM25，RRF |
| Rerank | Ollama 列表精排，默认关闭 | 无 | 有（rerankers/FlashRank） | 有（cross-encoder/LLM） |
| 增量入库 | 后台 Worker，编辑时复用未变分块的向量 | 文件级同步/异步 ingestion | 库调用 `insert_documents` | 监听目录/S3/Drive/SharePoint，增删改秒级同步 |
| 问答层 | 有，带引用 + SSE | 无，只做检索 | 有，带引用 + stream + adaptive RAG | 有，带引用 + Chat UI |
| 鉴权/租户 | 管理员令牌、用户票据、知识库 ACL，未启用 RLS | JWT scope，近期修过越权问题 | 无 | 无（建议前置反向代理） |
| 文档解析 | PDF、DOCX、HTML、TXT、MD、XLSX、PPTX、图片与扫描页 OCR | 多格式 + 批量嵌入 | PDF→Markdown、Pandoc、Mistral OCR | 文本/Office/PDF/扫描件/音频/视频 |
| 评测 | Recall@5、MRR、引用与拒答指标、P95 | 有单元测试，无 RAG 评测 | Ragas + query adapter | FRAMES 基准 + 50GB 索引压测 |
| 前端 | 问答、管理、检索调试、评测 | 无 | Chainlit | Web Chat |
| 上手成本 | `docker compose up` | Docker / 本地 | `pip install raglite` | pip + Pathway 免费 license |

## 能力差异

**vs rag-api（最像）**
rag-api 按 `file_id` 组织向量，支持多种嵌入服务。本工程在召回时按租户和可访问知识库过滤候选，生成回答后支持点击引用核对原文。

**vs RAGLite（算法最重）**
RAGLite 提供自适应检索、query adapter 和 Ragas 评测。本工程提供 HTTP 服务、规则改写、父块扩展和本地精排。评测中心可检查引用文件及关键词覆盖，语义忠实度仍需人工复核。

**vs serviette（实时增量最强）**
serviette 支持持续监听目录和云盘。本工程在上传或编辑时触发更新，可通过 `wait=true` 等待入库，尚未实现通用目录监听与音视频解析。

**vs 完整平台**
Dify 是低代码 Agent 工作流平台，RAGFlow 强在文档理解和多跳，MaxKB/WeKnora 直接给企业级 UI、权限、多租户和评测，AnythingLLM/FastGPT 偏本地优先和可视化编排。这些不是"替代我们的后端"，而是"如果业务侧要马上用，就该买/用它们"。

## 选型建议

- 要后端可控、接自己的前端、内网部署、中文文档混合检索 → **继续用本工程**。
- 要可视化搭建业务工作流 → **MaxKB / WeKnora / Dify**。
- 要扫描件、表格、多跳文档理解 → **RAGFlow**。
- 要实时同步大量文件、多向量库、多模态 → **serviette**。
- 要研究检索算法、做评测 → **RAGLite**。

## 从对比里提炼的优先级

- **P0** 扩充真实业务评测集，标注跨文档证据，跟踪漏引和精排超时。
- **P1** 评估 PostgreSQL RLS、复杂版面识别和版本恢复。
- **P2** 按业务需求评估外部数据源监听与跨文档推理。

## 数据来源

- GitHub Search API：项目 star / 语言 / 更新时间，查询时间 2026-12-11。
- 各项目 README：
  - https://github.com/LibreChat-AI/rag-api
  - https://github.com/superlinear-ai/raglite
  - https://github.com/pathwaycom/serviette
  - https://github.com/1Panel-dev/MaxKB
  - https://github.com/Tencent/WeKnora
  - https://github.com/langgenius/dify
  - https://github.com/infiniflow/ragflow
