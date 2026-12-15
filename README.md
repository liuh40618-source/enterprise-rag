# Enterprise-RAG | 企业知识库问答

基于 FastAPI、PostgreSQL 16、pgvector 和 Ollama 的中文知识库。员工可以跨文档提问、逐条核对出处。管理员可以管理知识库权限、排查检索结果，并用同一组问题比较不同排序策略。

[快速启动](#快速启动) · [架构](#架构) · [质量升级与复测](#质量升级与复测) · [API 使用](#api-使用) · [测试](#测试) · [项目对比](COMPARISON.md)

## 界面预览

以下截图使用[合成制度文档](tests/fixtures/corpus)。问答内容、检索分数和调试台耗时为演示数据，评测中心展示本机运行的[逐题报告](reports/2026-12-15-local.json)。

**知识库问答** · 点击回答中的编号，展开对应制度的原文和字符范围。

![跨文档回答中展开差旅报销条款](docs/images/chat.png)

**检索调试台** · 查看考勤和差旅条款如何命中，对照向量分、关键词分、融合排名与精排位置。

![检索调试台中展开两条命中文档](docs/images/retrieval.png)

**评测中心** · 对比 RRF 与精排的召回率、引用覆盖率和延迟，展开单题检查参考答案和实际排名。

![评测中心对比四次运行并展开住宿费问题](docs/images/evaluation.png)

## 质量升级与复测

已有环境更新 `requirements.lock.txt` 中的依赖后，用 `python scripts/migrate.py up` 执行迁移，再重启 API 和 Worker。开发启动脚本也会自动执行迁移。009 使用 PostgreSQL 16 的 `IS JSON OBJECT`，恢复旧的双重编码元数据，将无法还原的字符串保存在 `_legacy`，并把文档属性合入分块。迁移不重算向量。**旧文档缺失的尾部和字符位置需要通过管理后台替换文件重新入库**，重复上传会命中去重。

管理后台的「检索」显示命中原文、向量分、关键词分、融合分和排名。「评测」支持导入、编辑、导出题集，选择租户、用户、排序和 Top-K，提交后由 Worker 执行。默认仅检索，勾选生成答案会调用当前配置的回答模型。评测不读取或写入会话记忆。历史保存于 `async_jobs`，页面显示最近 50 次，点数据集可查明细、重新载入和导出。清理队列历史前请先导出需要保留的报告。单个 Worker 会顺序完成整批题，繁忙环境建议给上传任务预留额外 Worker。

本地复现使用 [7 份合成文档](tests/fixtures/corpus) 和 [6 道题](tests/fixtures/rag_cases.json)。确认数据库连接指向测试环境，Ollama 已有 `bge-m3` 和 `qwen2.5:7b`。脚本使用随机租户并在退出时清理本次文档。后台导入题集时需要在对应知识库另行上传同名文档并授权测试用户。

```powershell
.venv/Scripts/python.exe scripts/evaluate.py
.venv/Scripts/python.exe scripts/evaluate.py --answers --output .run/qa.json
.venv/Scripts/python.exe scripts/evaluate.py --rescore .run/qa.json --output .run/rescored.json
```

| 2026-12-15 本机 CPU 首轮 | Recall@5 | MRR | 引用覆盖率 | P95 | 精排回退 |
| --- | --- | --- | --- | --- | --- |
| RRF 检索 | 100% | 1.00 | 不适用 | 0.35 秒 | 0/6 |
| 精排检索 | 100% | 1.00 | 不适用 | 30.64 秒 | 1/6 |
| RRF 问答 | 100% | 1.00 | 90% | 56.69 秒 | 0/6 |
| 精排问答 | 100% | 1.00 | 90% | 91.84 秒 | 3/6 |

[逐题结果](reports/2026-12-15-local.json) 使用首轮原始记录重新计分。精排当时固定 8192 上下文，随后改为沿用模型配置并另做[纯检索复测](reports/2026-12-15-retrieval.json)。两组问答都漏引了跨文档题中的一份文件。题集小，且每题最多只有 7 个候选，不能据此推断生产质量或大库精排收益。

- 可回答题的 `documents` 填目标文件名，跨库同名时用 `kb_ids` 限定范围。Recall@5 是前五个分块覆盖的目标文件比例，MRR 按第一个正确文件排名取倒数。`refuse: true` 的题不参与这两项。
- 引用准确率按 `[n]` 对应文件是否正确计分，无引用计零。引用覆盖率按已引用目标文件占比计分。关键词覆盖按 `keywords` 匹配，拒答判断按固定话术匹配，`reference` 供人工复核。系统不将这些规则分数视为语义忠实度或回答相关性。
- 指标按适用题目取平均。错误题单列，精排回退按实际返回的 RRF 结果计分。P95 包含失败与回退，采用最近秩法，6 题时即最大值。

「参数」中可独立开启规则改写、父块扩展和本地精排，默认都关闭。规则改写保留原问题，支持部分请假、报销问法和结合上一轮问题的追问。精排用 Ollama 对融合候选排序，默认每路至少 30 条，精排池 20 条，最终 8 条。`RERANK_MODEL` 控制模型，`RERANK_TIMEOUT` 默认 30 秒。需要父子分块时，在 Worker 设置 `HIERARCHICAL_CHUNKS=true` 后入库，默认父块 1600 字符、子块 400 字符。编辑时仅复用同文档、同模型名、内容完全相同的向量，更换模型权重时应使用新的模型名。

新增 XLSX 可见工作表按首个非空行作为列名，读取公式缓存值。PPTX 解析文本框和表格。PNG、JPEG 与 PDF 无文字层的页面使用本地 OCR，关键金额、单位和日期需对照原图。点击回答引用可展开所用分块，字符区间按解析后的节内文本计数，从零开始，结束位置不包含在内。PDF 和幻灯片页码从 1 开始。校验只检查编号范围，事实是否得到原文支持仍需复核。

## 架构

```mermaid
flowchart TD
    A[文档上传] --> B[Worker 解析 / OCR / 分块]
    B --> C[复用已有向量或调用 bge-m3]
    C --> D[(PostgreSQL)]
    Q[用户提问] --> R[原问题与可选规则改写]
    R --> S[按租户和知识库权限限定范围]
    D --> V[pgvector 向量召回]
    D --> K[pg_trgm 关键词召回]
    S --> V & K
    V & K --> F[RRF 融合与可选精排]
    F --> P[选取证据与可选父块扩展]
    P --> L[LLM 流式回答]
    L --> T[引用编号校验与原文定位]
```

关键设计：
- **HNSW 索引**：`vector_cosine_ops`，插入提交后新向量**立即可检索**，不需要重建索引。这是"上传即可查"的核心。
- **双路召回 + RRF**：语义相似度和关键词短语各召回一路，用 Reciprocal Rank Fusion 融合，避免纯向量对专有名词/编号失效。
- **幂等上传**：按 `tenant_id + sha256` 去重，重复文件直接复用，不产生重复分块。
- **多租户**：`tenant_id` 参与过滤与唯一约束；生产环境建议叠加 PostgreSQL RLS。
- **异步摄取**：上传接口立即返回 `pending`，后台 worker 完成解析→分块→向量化→事务入库；`wait=true` 可同步等待。

## 安全默认（严格模式）

`.env` 默认开启严格模式，不再有免密管理端、匿名写与全开 CORS：

- `ADMIN_PASSWORD_HASH` 和 `ADMIN_PASSWORD` 二选一，推荐使用哈希。登录令牌使用独立的 `ADMIN_SECRET` 签名。
- 管理端写接口统一要求有效 token；用户接口与 `/ws` 要求同源签发的短期票据 `X-RAG-Ticket`，票据绑定 `tenant_id` / `user_id`，中间件拒绝客户端冒充其它租户。
- `CORS_ALLOW_ORIGINS` 白名单 + WebSocket Origin 校验；默认只放行本机 8000 端口。
- 上传限制 `MAX_UPLOAD_BYTES` 与扩展名白名单，`kb_id` 必须属于当前租户；SSE/WS 错误统一脱敏。
- `docker-compose.yml` 的 DB / Ollama / API 端口只绑 `127.0.0.1`；`POSTGRES_PASSWORD` 无默认值。
- `requirements.lock.txt` 固定已验证版本；依赖审计可执行 `pip install pip-audit && pip-audit -r requirements.lock.txt`。

`SECURITY_DEV_MODE=1` 仅供本地开发测试，会放开匿名写入与客户端自报身份。
连接器 webhook 在严格模式下需带 `X-Webhook-Secret: <CONNECTOR_WEBHOOK_SECRET>`。

## 一键拉取执行（部署 / 更新）

把「拉代码 → 建虚拟环境 → 装依赖 → 启停服务」合成一条命令，跨平台（Windows / Linux）。
底层复用 `scripts/dev.py` 做实际启停，跑的始终是拉取后的最新代码。

```bash
# 首次部署到新目录
./deploy.sh init --repo https://github.com/liuh40618-source/enterprise-rag.git --dir /opt/rag

# 日常更新：拉取 → 依赖有变化才重装 → 平滑重启
./deploy.sh update

# 只装环境，不改代码不启动（新机器 / CI 缓存预热）
./deploy.sh bootstrap

# 透传 dev.py：start / stop / status / logs / doctor / db / run
./deploy.sh dev status
```

Windows 用 `.\deploy.ps1`，参数写法相同（`--repo` 也可写成 `-Repo`）。
也可直接调 Python：`python scripts/deploy.py <子命令> [参数]`。

安全与幂等：
- 本地有未提交改动时 `update` **默认拒绝拉取且不碰当前服务**；加 `--force` 会先 `git stash` 保存改动再拉（拉完 `git stash pop` 恢复）。
- 依赖按 `requirements.txt` 的 SHA-256 指纹安装，内容没变就跳过 pip；强制重装删 `.venv/.req-hash`。
- `--no-start` 只拉代码 + 自举环境，不启服务，方便验证或 CI。
- 目标目录没有 `.git` 时，`update` 自动降级为「只自举 + 启动」，本地一键也能用。

## 快速启动

先安装 Python、Docker 和 Ollama。在仓库根目录初始化环境，已有 `.env` 时跳过复制步骤。

```bash
python -m venv .venv
.venv/bin/python -m pip install -r requirements.lock.txt
cp .env.example .env
```

PowerShell 中将 `.venv/bin/python` 换成 `.\.venv\Scripts\python.exe`。编辑 `.env`，替换 `POSTGRES_PASSWORD` 并同步修改 `DATABASE_URL`，设置独立的 `ADMIN_SECRET`（至少 32 字符）和管理员口令（至少 12 字符，或改用哈希），填写 `LLM_BASE_URL`、`LLM_MODEL` 和 `LLM_API_KEY`。

运行 `./start.sh`（PowerShell 用 `.\start.ps1`）。启动脚本会自动完成以下操作。

1. 检查 Docker 引擎，没起 PostgreSQL 就拉起来（容器已存在则 `docker start`，不重建）
2. 检查 Ollama，没起就 `ollama serve`（自动清代理，避开拉模型失败的老坑）
3. 检查 `bge-m3` 模型，缺了自动 `ollama pull`
4. 执行版本化数据库迁移（`scripts/migrate.py up`，自动 baseline 存量库并记录 checksum）
5. 启动 API 和 worker，等 `/health` 通过
6. 打开浏览器

其他命令：

```bash
./start.sh run      # 前台启动，Ctrl+C 一起停（IDE 终端 / CI 里用这个）
./start.sh status   # 看 PostgreSQL / Ollama / API / Worker 四个组件
./start.sh db       # 只起 PostgreSQL，不碰 API/worker
./start.sh doctor   # 起不来时先跑这个，逐项定位并给下一步动作
./start.sh stop     # 停掉 API 和 worker（PostgreSQL 容器保留）
./start.sh logs     # 跟踪 logs/api.log 和 logs/worker.log
```

> **别在 Docker Desktop 界面里对 `pgvector/pgvector:pg16` 镜像点「Run」。**
> 裸镜像没有 `POSTGRES_PASSWORD`，PostgreSQL 首次初始化会直接退出：
>
> ```
> Error: Database is uninitialized and superuser password is not specified.
> ```
>
> 而且 `5432` 已经被 `rag-postgres` 占着，再起一个必然端口冲突。
> 想单独起数据库就 `./start.sh db`——它用的是 `docker-compose.yml` 里那套
> 用户名/密码/库名/端口，和项目其余部分一致。

`./start.sh doctor` 会依次检查 Docker Desktop 是否运行、Linux 引擎是否就绪、
`rag-postgres` 容器状态、有没有异常退出的残留容器、5432/8000/11434 端口占用、
Ollama 与 `bge-m3`、`.env` 与 `LLM_API_KEY`，每一项都直接给出该执行的命令。

Docker 相关最常见的两种失败，脚本现在能分开提示：

- **Docker Desktop 没启动** → 提示 `docker desktop start`，而不是抛一堆 docker 原生错误
- **Desktop 起来了但 Linux 引擎还在转** → 提示等托盘图标变 Running，或 `docker desktop restart`

`docker info` 在 Desktop 挂掉时会一直等命名管道，所以脚本里加了 10 秒超时，不会卡死。

默认的 `./start.sh` 是**后台模式**：子进程脱离控制台，关掉终端服务继续跑。
如果宿主会回收整棵进程树（部分 IDE 内置终端、CI runner），后台进程活不过命令结束，
改用 `./start.sh run` 前台阻塞运行即可——两种模式共用同一套依赖检查和迁移逻辑。

> **启动后 API / Worker 立刻消失？** 先看 `logs/api.log`。
> 若出现 `ValueError: Formatting field not found in record: 'request_id'`，是旧版
> 日志过滤器只挂在 root logger 上、没覆盖子 logger 造成的，现已修复：
> 现在从 `LogRecord` 工厂层兜底注入 `request_id`，并给所有 handler 再挂一层 Filter。
> 若日志里服务已正常 `Application startup complete` 但进程仍随命令结束而退出，
> 则是宿主回收后台进程，不是项目代码问题——用 `./start.sh run` 即可稳定保持服务在线。
> `./start.sh start` 现在会在启动阶段检测进程存活并直接打印日志尾部，不再误报「服务已启动」。

日志在 `logs/`，进程 PID 在 `.run/`，都已加进 `.gitignore`。

> `.env` 里的 `DATABASE_URL` / `OLLAMA_BASE_URL` 默认写 `localhost`，因为 API 跑在宿主机上。
> 用 `docker compose` 起容器时，`docker-compose.yml` 会自动把它们覆盖成容器网络里的
> `postgres` / `ollama`，不需要你手动改。

<details>
<summary>不用脚本的手动启动（排查问题时用）</summary>

```bash
# 先按快速启动说明配置 .env

docker compose up -d

# 拉取 embedding 模型（首次需要，约 1.2GB）
docker exec rag-ollama ollama pull bge-m3

# 验证
curl http://localhost:8000/health
curl http://localhost:8000/api/v1/documents/stats/summary
```

</details>

> **本机混合部署**（Docker 只跑 pgvector，Ollama 和 API 跑本机）时，不要改 `.env`，用环境变量覆盖：
>
> ```bash
> set -a && source .env && set +a
> export DATABASE_URL=postgresql://rag:rag123@localhost:5432/rag
> export OLLAMA_BASE_URL=http://localhost:11434
> export UPLOAD_DIR=./uploads
> .venv/Scripts/python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
> # 另开终端起 worker，可起多个
> .venv/Scripts/python.exe -m app.worker
> ```
>
> 本机 Ollama 拉模型若报 `something went wrong`，先清代理再启动：
> `env -u HTTPS_PROXY -u HTTP_PROXY -u https_proxy -u http_proxy ollama.exe serve`
>
> **改了 `app/` 下任何代码，必须同时重启 API 和全部 worker**，否则旧进程继续消费任务、跑旧逻辑。

服务地址：
- API：http://localhost:8000 （Swagger 文档：http://localhost:8000/docs）
- PostgreSQL：localhost:5432
- Ollama：localhost:11434

## API 使用

以下示例使用有权访问 `default` 租户的管理员令牌。将 `POST /api/v1/admin/login` 返回的 `token` 放入当前终端的 `ADMIN_TOKEN` 环境变量。用户端问答也可使用 `X-RAG-Ticket`，请求身份须与票据一致。

### 1. 上传文档（异步，推荐批量）

```bash
curl -X POST http://localhost:8000/api/v1/documents/upload \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -F "files=@./产品手册.pdf" \
  -F "files=@./报销制度.docx" \
  -F "tenant_id=default" \
  -F 'metadata={"category":"内部制度"}'
```

返回 `pending`，后台处理。查状态：

```bash
curl -H "Authorization: Bearer $ADMIN_TOKEN" http://localhost:8000/api/v1/documents
```

### 2. 上传并立即入库（小文件/需要立刻可查）

```bash
curl -X POST http://localhost:8000/api/v1/documents/upload \
  -H "Authorization: Bearer $ADMIN_TOKEN" -F "wait=true" \
  -F "files=@./制度.md" -F "tenant_id=default"
```

`wait=true` 会等待解析+向量化完成再返回，返回体里带 `chunk_count`。

### 3. 检索调试（不生成答案）

```bash
curl -X POST http://localhost:8000/api/v1/query/search \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"query":"差旅报销标准是多少","top_k":5,"tenant_id":"default"}'
```

### 4. 问答

```bash
curl -X POST http://localhost:8000/api/v1/query/ask \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"query":"差旅报销标准是多少？","top_k":8,"tenant_id":"default"}'
```

流式（SSE）：`POST /api/v1/query/ask/stream`，事件依次为 `sources` → 多个 `delta` → 可选 `citations` → `done`。`citations` 包含 `cited_indices` 与 `invalid_indices`，普通问答返回同名字段。关闭 `include_sources` 时来源数组为空，流式不发送引用校验事件。

### 5. 带元数据过滤

```json
{
  "query": "年假怎么算",
  "top_k": 5,
  "tenant_id": "hr",
  "metadata_filter": {"category": "内部制度"}
}
```

## 配置要点

| 变量 | 说明 | 默认值 |
|---|---|---|
| `EMBEDDING_MODEL` / `EMBEDDING_DIM` | 必须与数据库 `vector(1024)` 一致 | `bge-m3` / `1024` |
| `CHUNK_SIZE` / `CHUNK_OVERLAP` | 中文按字符计，`800/120` 是通用起点 | 800 / 120 |
| `HNSW_EF_SEARCH` | 查询精度，越大越准越慢 | 100 |
| `RETRIEVE_CANDIDATES` | 每路召回候选数 | 30 |
| `RRF_K` | 融合常数 | 60 |
| `WORKER_POLL_INTERVAL` | Worker 轮询间隔（秒） | 0.5 |
| `LLM_BASE_URL` | 任意 OpenAI 兼容接口 | DeepSeek |

换 embedding 模型时：**同时改 `EMBEDDING_DIM` 和 `init-db/001_init.sql` 里的 `vector(1024)`**，已有数据需要清库重建。

## 生产加固清单

当前是"能跑通、可验证"的版本。上生产前至少补这几项：

1. **认证鉴权**：网关或 FastAPI 中间件加 API Key/JWT，`tenant_id` 从 token 推导，不要信任请求体。
2. **行级安全（RLS）**：对 `documents` / `chunks` 开启 RLS，用 `current_setting('app.tenant_id')` 强制隔离。
3. **队列可观测**：监控 `async_jobs` 积压与失败任务。运行 `cleanup_old_jobs` 前先导出需保留的评测报告。
4. **扫描件 OCR**：补充混合图文页面和复杂表格的版面识别。
5. **Rerank**：对比本地列表精排与专用 cross-encoder 的效果和耗时。
6. **评测集**：扩充真实业务问题、复杂拒答和人工逐条证据标注。
7. **可观测性**：记录检索分数、LLM token、延迟；慢查询监控 HNSW 召回。
8. **备份**：`pg_dump` + Ollama 模型卷备份。

## 目录结构

```
app/
  main.py               # FastAPI 入口、lifespan
  config.py             # 环境变量
  db.py                 # asyncpg 连接池、向量字面量
  parsers/__init__.py   # PDF/DOCX/HTML/TXT 解析
  services/
    embeddings.py       # Ollama bge-m3
    chunking.py         # 语义分块
    ingestion.py        # 上传队列与后台摄取
    retriever.py        # 混合检索 + RRF
    llm.py              # OpenAI 兼容问答、事实抽取
    qa.py               # RAG 编排、记忆召回、锚点注入
    jobqueue.py         # PostgreSQL 持久化队列（SKIP LOCKED）
    memory.py           # 会话/消息/长期记忆
    retriever.py        # 混合检索 + RRF
  external_kb/
    base.py             # 外部文档模型与来源接口
    mcp_client.py       # 通用 MCP 客户端
    mcp_source.py       # 通用 MCP 知识源
    feishu_oauth.py     # 飞书 OAuth + 云文档读取
    oauth.py            # state / token / 连接状态
    sync.py             # 预览与同步入库
  api/
    documents.py        # 上传/列表/删除/统计
    query.py            # 检索/问答/流式
    conversations.py    # 会话回放/记忆回溯
    admin.py            # 管理端登录 + 看板数据
  worker.py             # 独立多进程 worker 入口
  mcp_server.py         # 对外 MCP server
web/index.html          # 用户端：只问答
web/admin.html          # 管理端：登录 + 看板 + 数据管理
scripts/dev.py          # 一键启动/停止/状态/日志/诊断
start.sh / start.ps1    # 薄封装，跨 shell 使用
init-db/001_init.sql    # 扩展、表、HNSW/GIN 索引
init-db/002_async_memory.sql  # 队列/会话/记忆表迁移
```

## 双端界面

界面按角色拆成两个入口，互相不越界：

| 入口 | 页面 | 能做什么 |
|---|---|---|
| `/` | `web/index.html` | **用户端**：只有提问框。流式回答 + 参考来源，多轮追问，新对话。没有上传、没有外部库、不暴露租户概念 |
| `/admin` | `web/admin.html` | **管理端**：登录后看概览看板，并管理文档、外部库、记忆、会话 |

用户端默认租户是 `default`，可用 `?tenant=xxx` 切换（不在界面上暴露输入框）。

### 管理端登录

默认使用管理员口令登录。服务端通过独立的 `ADMIN_SECRET` 签发令牌，默认有效期 12 小时，可通过 `ADMIN_TOKEN_TTL` 调整。浏览器将令牌保存在 `sessionStorage`。

仅在隔离的本机开发环境中使用免密登录，需同时设置 `SECURITY_DEV_MODE=1` 与 `ADMIN_ALLOW_PASSWORDLESS=1`。留空口令不会自动开启免密登录。

### 概览看板

管理端首页，六张统计卡片 + 四个图表，全部手写 SVG，没有引入图表库：

- **统计卡片**：文档数（就绪/失败）、分块数、提问数（消息数）、会话数、长期记忆数、存储体积
- **文档类型分布**：环形图，按扩展名分组
- **近 7 天提问量**：柱状图，用 `generate_series` 补齐没有数据的日期，不会因为某天没人问就断档
- **处理队列**：排队/执行中/失败 三项，以及文档就绪与失败数
- **最近上传 / 最近会话**：各取 5 条

数据来自 `GET /api/v1/admin/overview`，需要 `Authorization: Bearer <token>`。

## 管理端功能

- **知识库与参数**：管理访问范围，调整检索和生成策略
- **检索与评测**：查看各路召回分数，批量运行题集并导出报告

- **文档**：上传（点击或拖拽，支持多选），实时看入库状态；点「✎ 编辑」打开原文，二进制格式显示「◉ 只读」
- **外部库**：连接飞书等外部知识库账号，预览并同步外部文档到本地
- **记忆**：列出长期记忆，支持语义搜索；点任意一条设为「锚点」
- **会话**：列出会话，点击完整回放问答，可继续追问

## 权限与范围控制

用户端检索**只返回当前用户有权看、且属于当前业务范围的数据**。三层防护，缺一层都会漏：

### 1. 服务端算权限，不信任前端

前端传来的 `kb_ids` 只是"想要什么"，不是"能拿到什么"。后端先算真实权限集合，再与请求取交集：

```python
# app/services/qa.py
allowed = await access.resolve_allowed_kbs(req.tenant_id, req.user_id, req.kb_ids)
hits = await retriever.search(..., kb_ids=allowed, params=params)
```

- 交集为空 → `retriever.search()` 直接返回 `[]`，不会退化成"查全部"
- 租户**没注册任何知识库** → 兼容老数据，视为单库模式，只放行 `default`
- 租户**一旦注册了知识库** → 必须存在 active 用户且有授权记录，否则一律拒绝（fail closed）

### 2. 过滤条件下推到 SQL（pre-filtering）

关键点：**绝不能先取 Top-K 再在 Python 里过滤**。那样权限过滤后可能只剩 0~1 条，
用户看到的是"知识库里没有"，实际是"被过滤掉了"。

```sql
FROM chunks c
JOIN documents d ON d.id = c.document_id
WHERE c.tenant_id = $2
  AND ($8::text[] IS NULL OR c.kb_id = ANY($8::text[]))
  AND d.status = 'ready'      -- 未就绪（解析中/失败）不可见
  AND d.is_enabled            -- 整篇下架不可见
  AND c.is_active             -- 单条切片禁用不可见
```

`vector_hits` 和 `text_hits` **两路召回都带同一套条件**——只给向量路加，关键词路就成了绕过权限的后门。
`smoke_params.py` 里有专门断言检查这一点。

### 3. 上下架分层开关

| 层级 | 字段 | 用途 |
|---|---|---|
| 知识库 | `knowledge_bases.is_enabled` | 整库停用（项目下线、外包合同到期） |
| 文档 | `documents.is_enabled` | 整篇下架（旧版制度作废） |
| 文档状态 | `documents.status = 'ready'` | 未就绪不参与检索 |
| 切片 | `chunks.is_active` | 单条切片禁用（脏数据、含敏感信息的一小段） |

下架**不改数据**，只让检索的 pre-filter 排除它。要恢复上架，把开关打回去即可，分块和向量都还在。

### 4. 路由 / 意图分流

三种模式并存，由 `req.kb_ids` 是否为空决定：

- **显式指定**：前端下拉选了某个库 → 只查该库（仍需通过权限交集）
- **自动路由**：`access.route_kbs()` 按知识库名字/描述与问题做词面匹配，**只有唯一命中时才收窄**
- **多库召回**：不确定就查全部有权限的库——宁可多召回，也不要因猜错领域导致查不到

> `route_kbs()` 是轻量词面匹配，不是语义分类器。真正的语义路由应该接独立分类器，
> 现在的实现是"明显吻合才收窄，否则放开"的保守策略。

### 管理端接口

```bash
# 知识库
GET    /api/v1/kb/list?tenant_id=default
POST   /api/v1/kb/create                    {"id":"finance","name":"财务制度库","description":"报销 差旅 预算"}
PUT    /api/v1/kb/{kb_id}/enabled?enabled=false
# 用户与授权
GET    /api/v1/kb/users?tenant_id=default
POST   /api/v1/kb/users                     {"user_id":"zhangsan","display_name":"张三"}
GET    /api/v1/kb/grants?tenant_id=default
POST   /api/v1/kb/grant                     {"user_id":"zhangsan","kb_id":"finance"}
DELETE /api/v1/kb/revoke                    {"user_id":"zhangsan","kb_id":"finance"}
# 文档
PUT    /api/v1/documents/{id}/enabled?enabled=false
PUT    /api/v1/documents/{id}/kb?kb_id=finance      # 整篇挪库，切片一起改
POST   /api/v1/documents/{id}/replace               # 二进制替换（PDF/DOCX）
```

写接口默认要求管理端 token；`ADMIN_ALLOW_ANON_WRITE=1`（默认开启）时放行，方便本地调试。
**对外暴露前把它设成 `0`**，否则任何人都能给自己授权、把知识库停用。

## 管理端参数调节

管理端「参数」标签页可以在线调整检索与生成行为，**改完下一轮问答立即生效，不用重启**。

### 为什么存数据库而不是改 .env

`.env` 是部署配置，改它要重启；调 `temperature` 这种事不该重启服务。
所以 `app_settings` 表只做**覆盖层**：没存过的参数一律回落到 `.env`，
配置文件仍是唯一的事实来源。三层优先级：

```
数据库该租户的值  >  数据库 tenant_id='*' 的全局值  >  .env / config.py
```

有 `settings_audit` 表记录每次改动（谁、什么时候、从什么改成什么）。

### 可调参数

**检索**

| 参数 | 范围 | 说明 |
|---|---|---|
| `top_k` | 1–30 | 送进大模型的片段数 |
| `retrieve_candidates` | 10–200 | 两路召回各取多少条进 RRF 融合 |
| `rrf_k` | 1–200 | RRF 融合常数，经验值 60 |
| `hnsw_ef_search` | 10–400 | HNSW 探测深度，越大越准越慢 |
| `vector_weight` | 0–2 | 向量路权重，问法口语化时调高 |
| `text_weight` | 0–2 | 关键词路权重，专有名词/编号多时调高 |
| `min_score` | 0–1 | 融合后分数下限，低于此值丢弃 |
| `similarity_threshold` | 0–1 | 向量相似度下限，只卡纯向量命中的片段 |

**生成 · 防延伸**

| 参数 | 范围 | 说明 |
|---|---|---|
| `temperature` | 0–1.5 | **默认 0.2**，知识库问答建议 0~0.2 |
| `top_p` | 0.01–1 | 核采样，默认 1.0 |
| `max_tokens` | 100–8000 | 回答长度上限 |
| `strictness` | 0–3 | **防延伸强度，默认 3（最严）** |
| `refuse_when_empty` | bool | 无召回时直接拒答，默认开 |

**记忆**

| 参数 | 范围 | 说明 |
|---|---|---|
| `memory_top_k` | 0–10 | 每次注入几条长期记忆，0 = 关闭 |
| `short_term_turns` | 0–20 | 带最近多少轮对话 |
| `memory_similarity_threshold` | 0–1 | 记忆召回阈值 |

### 防延伸：四档严格度

`strictness` 控制 `SYSTEM_PROMPT` 的措辞强度。默认第 3 档，**目标是不延伸、不推断**：

| 档位 | 名称 | 行为 |
|---|---|---|
| 0 | 自由 | 可用通用知识补充，但需标注"不属于知识库内容" |
| 1 | 宽松 | 主要依据资料，允许语言组织，不得引入新事实/数字 |
| 2 | 严格 | 禁用内部知识，不补充资料外的建议/示例 |
| 3 | **只复述**（默认） | 每个事实必须有原文依据；禁止推断、外推、常识补全；资料冲突时并列陈述不替用户裁决；资料未提及的一律写"资料中未提及" |

第 3 档的原文摘录：

> 1. 答案中的每一个事实、数字、条件、名称，都必须能在【参考资料】或【已知的用户信息】里找到原文依据。
> 2. 禁止推断。资料说"A 适用于 B"，你不能说"A 也适用于类似 B 的情况"；资料给了区间，你不能替用户选一个值。
> 3. 禁止外推。资料没写的原因、影响、建议、操作步骤，一律不补充，即使常识上显然。
> 4. 禁止用你自己的行业常识、法规知识、经验判断来"完善"答案。
> 5. 资料之间冲突时，并列陈述两边并标注各自来源编号，不要替用户裁决。
> 6. 资料只能部分回答时，只回答资料覆盖的部分，其余明确写"资料中未提及"。

第 3 档还会在 user 消息末尾**再钉一次**"只复述资料中明确写出的内容"——
只靠 system prompt 一句话，模型在多轮对话里容易飘。

管理端可以点「看当前提示词」直接读原文，改档位前先确认措辞。

### 接口

```bash
GET    /api/v1/admin/settings?tenant_id=default          # 全部参数 + 审计
PUT    /api/v1/admin/settings                            # {"values":{"temperature":0,"strictness":3}}
DELETE /api/v1/admin/settings?tenant_id=default&keys=    # 恢复默认，keys 留空=全部
GET    /api/v1/admin/settings/preview-prompt?strictness=3
```

`PUT` 只传要改的字段，没传的保持不变。值会按 spec 校验类型并夹到范围内，越界返回 400。

### 缓存

进程内 TTL 缓存 3 秒。管理端写完立刻 invalidate 本进程；
多进程部署时其他进程最多滞后 3 秒——对低频调参完全可以接受，比每次问答都查库划算得多。

## 文档上传与修改

管理端对文档有完整权限：

| 操作 | 接口 | 适用 |
|---|---|---|
| 上传 | `POST /documents/upload`（带 `kb_id`） | 任意格式，可多选 |
| 在线编辑 | `PUT /documents/{id}/content` | 纯文本（md/txt/csv/json/py…） |
| 整体替换 | `POST /documents/{id}/replace` | 任意格式，PDF/DOCX 走这条 |
| 挪库 | `PUT /documents/{id}/kb` | 文档 + 全部切片一起改 |
| 上下架 | `PUT /documents/{id}/enabled` | 不改数据，只让检索排除 |
| 删除 | `DELETE /documents/{id}` | 级联删切片 |

两条修改路径的区别：

- **在线编辑**只接受纯文本，适合改错别字、调措辞。带 `expected_sha256` 做乐观锁，
  别人先保存了会返回 409 而不是静默覆盖。
- **整体替换**接受任意二进制。换文件名时会清掉旧文件——否则 `_stored_path()` 的 glob
  会拿到旧内容，改了等于没改。

两条路径都以 `replace: true` 入队，worker 会先删掉该文档的旧分块再重建，
否则旧内容仍会被检索到。


右侧输入问题，流式显示答案。点击编号展开原文，或在下方查看引用和召回条目。
选中锚点后顶部出现紫色锚点栏，输入框提示变为「基于这条记忆，你想问什么？」，可随时点 ✕ 清除。

两个页面都由 FastAPI 同源托管，无需单独起前端服务，也没有任何构建步骤。

## 文件在线查看与编辑

上传的原文可以在线打开。只有纯文本格式能改：`.md/.txt/.html/.csv/.json/.yaml/.yml/.toml/.ini/.xml/.log/.py/.js/.ts/.css/.sql` 等；PDF/DOCX 只能看元数据，按钮显示只读，接口也会拒绝写入。

保存时前端先弹确认框，明确提示会覆盖原文件并重建索引；确认后才会提交。

```bash
# 读取原文（不可编辑格式返回 content="" 并带 editable_reason）
curl "http://localhost:8000/api/v1/documents/{id}/content?tenant_id=default"

# 保存修改：expected_sha256 传打开时拿到的值，防止覆盖别人的修改
curl -X PUT "http://localhost:8000/api/v1/documents/{id}/content" \
  -H "Content-Type: application/json" \
  -d '{"content":"新的正文内容","tenant_id":"default","expected_sha256":"打开时的sha256"}'
```

保存链路：原子写回磁盘 → 更新 sha256/状态 → 投递摄取任务并同步等待 → **先删旧分块再写新分块**。如果漏掉删除这一步，旧内容会继续被检索到。
内容与其他文档重复时返回 409；版本过期也返回 409，需要重新打开编辑器。

## 外部知识库（登录自己的账号）

前端「外部库」标签页里可以连接自己的飞书账号，授权后直接搜索并同步你的云文档/知识库，不需要手动下载再上传。

### 飞书：OAuth 授权流程

1. 飞书开放平台建一个自建应用，开通 `wiki:wiki`、`docx:document`、`drive:drive`、`search:docs:read`。
2. 安全设置 → 重定向 URL 填 `http://localhost:8000/api/v1/external/feishu/oauth/callback`，必须和 `FEISHU_REDIRECT_URI` 完全一致。
3. `.env` 填 `FEISHU_APP_ID` / `FEISHU_APP_SECRET`，重启 API。
4. 前端「外部库」→ 飞书卡片点「↗ 连接账号」→ 弹出飞书授权页 → 用自己的账号登录并同意。
5. 授权成功回跳到本地回调页，页面自动关闭，源列表显示「已连接 你的名字」。
6. 输入关键词 → 预览（只拉取不入库）→ 确认后同步。

```bash
# 状态（不返回任何 token）
curl "http://localhost:8000/api/v1/external/sources?tenant_id=default"

# 生成授权地址
curl "http://localhost:8000/api/v1/external/feishu/oauth/url?tenant_id=default"

# 预览 / 同步
curl -X POST http://localhost:8000/api/v1/external/feishu/preview \
  -H "Content-Type: application/json" \
  -d '{"query":"报销制度","tenant_id":"default","limit":20}'

curl -X POST http://localhost:8000/api/v1/external/feishu/sync \
  -H "Content-Type: application/json" \
  -d '{"query":"报销制度","tenant_id":"default","limit":20,"wait":true}'
```

同步后的文档会带 `metadata.source=feishu`、`source_id`、`source_url`，在文档列表里能直接看到来源，也能继续用在线编辑修改。

### 钉钉 / 企业微信 / 任意 MCP 源

这三个没有成熟的账号级 OAuth 知识库接口，走通用 MCP 配置：填 `DINGTALK_MCP_COMMAND` / `ARGS` / `LIST_TOOL` / `READ_TOOL`（企微用 `WECOM_` 前缀，任意源用 `EXTERNAL_` 前缀），指向一个能列出和读取文档的 MCP server 即可。

个人微信没有官方知识库 API，不接入。

### 安全说明

- `access_token` 只存在服务端 `external_accounts` 表，接口只返回 `connected` 和账号名，绝不回显 token。
- 当前是明文存储，生产必须换成 KMS 或列级加密，并给 `oauth_states` 加过期清理。
- OAuth `state` 一次性使用，校验 provider，防止 CSRF 和串号。

## 外部平台连接器（IM 推送）

支持把问答结果推送到飞书、钉钉、企业微信，或接收这些平台的群消息自动问答。凭证全部走环境变量，接口只返回"是否已配置"，不回显任何密钥。

```bash
# 看各平台状态
curl http://localhost:8000/api/v1/connectors

# 问答后推送到飞书群
curl -X POST http://localhost:8000/api/v1/connectors/feishu/ask \
  -H "Content-Type: application/json" \
  -d '{"question":"差旅住宿标准是多少？","tenant_id":"default"}'

# 接收平台回调，自动问答并回同一个群（自定义机器人无需验签）
curl -X POST http://localhost:8000/api/v1/connectors/dingtalk/webhook \
  -H "Content-Type: application/json" \
  -d '{"text":{"content":"@机器人 差旅标准"}}'
```

在 `.env` 里配：

| 平台 | 变量 |
|---|---|
| 飞书 | `FEISHU_WEBHOOK_URL`、`FEISHU_SECRET`（HMAC-SHA256 加签） |
| 钉钉 | `DINGTALK_WEBHOOK_URL`、`DINGTALK_SECRET`（时间戳 + 加签） |
| 企业微信 | `WECOM_WEBHOOK_URL` |
| 个人微信 | **不接入**。没有官方 API，第三方方案是逆向/Hook，有封号和合规风险 |

如需让外部 agent 直接读写飞书文档/知识库，用 `mcp-config.example.json`：里面同时挂了本项目的 `enterprise-rag` MCP server 和飞书官方 `lark-mcp`，替换占位符后复制到 MCP 客户端配置。钉钉/企微用上面的 webhook 连接器即可。

企业应用事件订阅（而非自定义机器人）必须在网关层校验平台签名后再转发到 `/webhook`，本接口不负责验签。

## 异步多进程、记忆与 MCP

### 异步多进程队列

上传不再依赖进程内队列。接口只写 `documents` 记录 + 投递 `async_jobs` 表，立即返回；独立 worker 进程用 `SELECT ... FOR UPDATE SKIP LOCKED` 抢占任务。

```bash
# 起 N 个 worker，安全并发，重启不丢任务
python -m app.worker
python -m app.worker

# Docker 横向扩容
docker compose up -d --scale worker=4
```

任务类型：`ingest`（文档摄取）、`memory_extract`（长期记忆抽取）。失败自动重试，指数退避，最多 3 次。

### 短期记忆 + 长期记忆

- **短期**：会话 + 消息表。每次问答自动创建/复用会话，最近 6 轮注入 prompt，解决"它/上面那个"这类指代。
- **长期**：worker 异步用 LLM 从问答中抽取可复用事实，向量化存 `memories` 表（HNSW 索引），下次问答按相似度召回注入。抽取不阻塞问答。

```bash
# 会话 API
GET  /api/v1/conversations?tenant_id=default
GET  /api/v1/conversations/{id}          # 会话回放：元信息 + 全部消息
DELETE /api/v1/conversations/{id}
GET  /api/v1/conversations/memories/list?tenant_id=default
POST /api/v1/conversations/memories/search   # {"query":"...","tenant_id":"default","top_k":10}
GET  /api/v1/conversations/memories/{id}
DELETE /api/v1/conversations/memories/{id}
```

问答请求带 `conversation_id` 复用会话，`use_memory=false` 可关闭长期记忆。

### 记忆回溯与二次提问

不只是被动注入记忆，还能显式回溯历史、选中一条记忆作为锚点重新提问。

```bash
# 1. 语义回溯：找出与问题相关的历史记忆
curl -X POST http://localhost:8000/api/v1/conversations/memories/search \
  -H "Content-Type: application/json" \
  -d '{"query":"之前定过的住宿标准","tenant_id":"default","top_k":10}'

# 2. 拿返回的记忆 id 作为锚点二次提问
curl -X POST http://localhost:8000/api/v1/query/ask \
  -H "Content-Type: application/json" \
  -d '{"query":"按这个标准，我这次能报多少？",
       "tenant_id":"default",
       "anchor_memory_id":"<上一步返回的记忆 id>"}'
```

响应新增 `anchor` 字段（本轮实际使用的锚点内容）；SSE 的 `sources` 事件同样带 `anchor`。
锚点会被置顶注入 prompt 并标为「用户显式选中，必须优先依据此条回答」，普通召回记忆不重复注入。
锚点不存在或不属于当前租户时返回 **400**，不会静默忽略。

**冲突优先级**：锚点 > 自动召回的长期记忆 > 文档检索结果。
LLM 被要求在与文档冲突时明确指出冲突。若只信任文档、不想要历史记忆干扰，传 `use_memory=false`。

### MCP Server

判断：**主链路不需要 MCP client**（没有外部工具调用场景）；**暴露为 MCP server 有价值**——让 Claude Desktop / Cursor 等外部 agent 直接查知识库。

```bash
# stdio（MCP 客户端拉起）
python -m app.mcp_server

# SSE（远程连接）
python -m app.mcp_server --transport sse --port 8001
```

暴露 3 个工具：`search_knowledge_base`、`ask_knowledge_base`、`list_knowledge_stats`。

### 新表迁移

已有库依次执行：`psql -f init-db/002_async_memory.sql`、`psql -f init-db/003_external_accounts.sql`。全新部署自动执行。

Docker 里的库可以直接：`docker exec -i rag-postgres psql -U rag -d rag < init-db/003_external_accounts.sql`。

## 企业级改造（分阶段完成）

### 阶段 0 · 基线固化
- 项目纳入 git 版本控制，每阶段一个可回滚提交
- `python scripts/check.py` 一键回归，自动探测依赖并分组
- 启动配置门禁：弱口令、免密、缺省密钥直接拒绝启动（`STRICT_SECURITY=1`）

### 阶段 1 · 安全地基
- 口令哈希：`python scripts/hash_password.py` 生成 `ADMIN_PASSWORD_HASH`（PBKDF2，60 万次迭代）
- admin token 携带租户声明；租户限定 token 只能管自己的租户
- 用户票据签发、跨租户看板强制范围校验

### 阶段 2 · 数据可靠性
- 版本化迁移：`python scripts/migrate.py status|up`（checksum 防篡改，存量库自动 baseline）
- 全量审计：文档删除、权限授予/撤销、外部库删除、登录均写入 `audit_log`
  管理端查看 `/api/v1/admin/audit`
- 备份恢复：`python scripts/backup.py create|list|verify|restore <文件> --yes`
  备份带 sha256 校验；恢复前强制校验且必须显式确认

### 阶段 3 · 可观测性
- 每个响应带 `X-Request-ID`，日志自动注入，报障时提供这个 ID 即可串起全链路
- `/health` 是 liveness；`/health/ready` 真探数据库与 Ollama，失败返回 503
- `/metrics` 输出 Prometheus 文本格式（请求数、延迟、限流拒绝数）

### 阶段 4 · 韧性与工程化
- 写接口令牌桶限流，超限 429 并带 `X-RateLimit-*` 头
- 幂等原语 `services/idempotency.py`（DB 表 + 主键竞争，适合 webhook 重试）
- Dockerfile 多阶段构建、非 root 运行、使用 lock 文件
- `.github/workflows/ci.yml`：每次 push 跑离线回归 + 镜像构建
- 前端 CSS/JS 拆到 `web/assets/`，HTML 只留结构

**Linux 宿主部署注意**：容器以 uid 10001 运行，用 bind mount 挂载 `uploads` 时需先
`sudo chown -R 10001:10001 uploads`。Windows/macOS 的 Docker Desktop 自动处理。

## 测试

一键跑全部离线测试（不需要 Docker / Ollama / 大模型）：

```bash
.venv/Scripts/python.exe scripts/check.py
.venv/Scripts/python.exe scripts/check.py --all   # 探测到服务后自动补跑集成测试
```

单项测试：

```bash
# 不需要 Docker / PostgreSQL / Ollama，验证代码层闭环（16 项）
.venv/Scripts/python.exe tests/smoke_closed_loop.py

# 服务真实跑起来后，验证端到端闭环
.venv/Scripts/python.exe tests/smoke_e2e.py

# 验证多进程队列 + 短期/长期记忆（需服务 + 至少 1 个 worker，14 项）
.venv/Scripts/python.exe tests/smoke_memory.py

# 验证记忆回溯、二次提问、会话回放、锚点真的改变回答（23 项）
.venv/Scripts/python.exe tests/smoke_revisit.py

# 验证文件编辑、只读限制、旧分块清理、乐观锁（15 项）
.venv/Scripts/python.exe tests/smoke_file_editor.py

# 验证连接器配置状态与边界拒绝，不需要任何平台凭证（12 项）
.venv/Scripts/python.exe tests/smoke_connectors.py

# 验证外部知识库预览/同步/来源标记/OAuth 边界，用替身 MCP（22 项）
.venv/Scripts/python.exe tests/smoke_external_kb.py

# 验证双端分离：用户端只问答、管理端鉴权与看板、免密/密码两条分支（30 项）
.venv/Scripts/python.exe tests/smoke_dual_ui.py

# 验证权限与范围：跨库隔离、越权、下架/未就绪/禁用切片（27 项，需服务）
.venv/Scripts/python.exe tests/smoke_acl.py

# 验证参数面板与防延伸分档：不需要 Docker / Ollama（148 项）
.venv/Scripts/python.exe tests/smoke_params.py
```

`smoke_closed_loop.py` 用替身替换 DB / Embedding / LLM，只验证编排逻辑（记忆链路在此关闭）；
`smoke_e2e.py` 验证真实 pgvector 与模型链路；`smoke_memory.py` 验证队列与记忆——注意长期记忆**只收用户自身的信息**（身份、偏好、职责），不收文档事实，所以用例里专门有一轮带用户身份的对话，否则模型正确地返回空；
`smoke_revisit.py` 构造「文档 800 元 vs 锚点记忆 1500 元」的冲突场景，验证锚点确实压过检索结果；`smoke_file_editor.py` 验证改完文件后旧内容真的不再被检索到；`smoke_connectors.py` 不发送真实消息，只校验配置状态与拒绝逻辑；
`smoke_acl.py` 用独立 psql 进程改测试数据（避免与 TestClient 的事件循环抢连接池）；`smoke_params.py` 完全不碰外部依赖，只校验接线——SQL 占位符顺序、参数是否落到正确位置、提示词是否真按档位切换、写接口是否挂了鉴权。

十套合计 326 项。注意：MCP SDK 必须锁 `mcp<2`，2.x 把 `FastMCP` 改名了。

## 常见问题

- **`vector dimension mismatch`**：模型输出维度和 `vector(1024)` 不一致，见"配置要点"。
- **上传后查不到**：默认异步，检查 `GET /documents` 状态是否 `ready`；或直接用 `wait=true`。
- **PDF 解析失败**：检查是否加密、Worker 是否已安装 OCR 依赖，以及扫描图像是否清晰。
- **中文关键词召回为空**：短于 3 字符的查询无法生成 trigram，此时靠向量召回兜底，属正常现象。
