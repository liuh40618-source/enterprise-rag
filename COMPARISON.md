# 同类 RAG 项目对比（数据快照：2026-12-11）

## 结论先行

本工程属于**轻量服务层**，直接对标 `LibreChat-AI/rag-api`，不是 Dify / RAGFlow / MaxKB 那类完整平台。

- **强项**：pgvector + pg_trgm 双路混合检索（RRF）、HNSW 保证"上传即可查"、带引用的 SSE 问答、一条 Docker Compose 起全套、代码完全可控。
- **短板**：没有鉴权/RLS、没有 rerank、没有 OCR、没有评测集、前端较简、自动化测试覆盖有限。
- **已补齐**（2026-12-13）：PostgreSQL 持久化多进程队列、短期/长期记忆、Web 前端、MCP server、端到端测试。
- **定位**：适合做企业内部 RAG 的可控后端底座；如果需要立刻给业务人员用、要 UI/权限/审计，直接用 MaxKB / WeKnora / Dify 更省事。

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
| Rerank | 无 | 无 | 有（rerankers/FlashRank） | 有（cross-encoder/LLM） |
| 增量入库 | 上传 API + 后台 worker，HNSW 提交即可查 | 文件级同步/异步 ingestion | 库调用 `insert_documents` | 监听目录/S3/Drive/SharePoint，增删改秒级同步 |
| 问答层 | 有，带引用 + SSE | 无，只做检索 | 有，带引用 + stream + adaptive RAG | 有，带引用 + Chat UI |
| 鉴权/租户 | `tenant_id` 字段，无鉴权/RLS | JWT scope，近期修过越权问题 | 无 | 无（建议前置反向代理） |
| 文档解析 | PDF/DOCX/HTML/TXT/MD | 多格式 + 批量嵌入 | PDF→Markdown、Pandoc、Mistral OCR | 文本/Office/PDF/扫描件/音频/视频 |
| 评测 | 无 | 有单元测试，无 RAG 评测 | Ragas + query adapter | FRAMES 基准 + 50GB 索引压测 |
| 前端 | 无（Swagger 调试） | 无 | Chainlit | Web Chat |
| 上手成本 | `docker compose up` | Docker / 本地 | `pip install raglite` | pip + Pathway 免费 license |

## 逐个说人话

**vs rag-api（最像）**
它本质上是 LibreChat 的检索后端，按 `file_id` 组织向量，embedding provider 覆盖 OpenAI/Azure/Bedrock/Vertex/Ollama 等，批处理、内存控制、测试都做得成熟，还有 JWT scope 的越权修复。它不做生成和引用。我们比它多了中文混合检索、引用问答、SSE 和幂等去重；少的是鉴权、批量嵌入、provider 覆盖和自动化测试。它的 README 里那串越权修复记录值得抄：把 owner 解析集中到一处，在排序**之前**过滤，别靠第一个命中授权整个结果集。

**vs RAGLite（算法最重）**
它是库不是服务：late chunking、语义分块（用整数规划解最优切分）、自适应检索、query adapter、rerank、MCP server、Ragas 评测全有，且刻意不用 LangChain/PyTorch。我们赢在"开箱即用的 HTTP 服务 + 中文 pg_trgm 混合检索 + Docker 一键起"，输在检索算法深度、OCR、评测和生态接入。

**vs serviette（实时增量最强）**
它解决的是"**源数据变了，向量库自动跟着变**"——监控文件夹/云盘，增删改秒级反映到答案里；8 种向量库、多模态、Prometheus、50GB 压测和 FRAMES 评测都齐。我们的 `wait=true` + HNSW 解决的是"**手工上传后立刻可查**"，不是同一件事。差距在：没有源头监听、没有 rerank、没有 OCR/音视频、没有可观测指标。

**vs 完整平台**
Dify 是低代码 Agent 工作流平台，RAGFlow 强在文档理解和多跳，MaxKB/WeKnora 直接给企业级 UI、权限、多租户和评测，AnythingLLM/FastGPT 偏本地优先和可视化编排。这些不是"替代我们的后端"，而是"如果业务侧要马上用，就该买/用它们"。

## 选型建议

- 要后端可控、接自己的前端、内网部署、中文文档混合检索 → **继续用本工程**。
- 要立刻给业务人员用、要 UI/权限/审计 → **MaxKB / WeKnora / Dify**。
- 要扫描件、表格、多跳文档理解 → **RAGFlow**。
- 要实时同步大量文件、多向量库、多模态 → **serviette**。
- 要研究检索算法、做评测 → **RAGLite**。

## 从对比里提炼的优先级

- **P0**：鉴权 + PostgreSQL RLS（照 rag-api 的教训做，owner 在排序前过滤）；持久化队列；rerank；基础测试。
- **P1**：扫描件 OCR、评测集、索引新鲜度与检索分数可观测。
- **P2**：前端 Chat UI、多向量库适配、MCP server。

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
