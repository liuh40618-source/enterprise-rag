"""真实链路验证：直连 PostgreSQL + Ollama + DeepSeek，不依赖常驻 HTTP 服务。

为什么单独一个脚本：
- 沙箱会回收后台常驻进程，uvicorn 起不来持续对外服务
- 但参数系统、检索、防延伸提示词这些逻辑本身要连真库、真模型才算验证过
- 单进程内 asyncio.run 跑完，进程退出即结束，不受回收影响

覆盖：
  A. 参数表真实读写（app_settings / settings_audit）
  B. 三层优先级（租户 > 全局 > .env）
  C. 参数越界与非法值拒绝
  D. 检索参数真实影响结果条数
  E. 防延伸提示词四档
  F. 真实 LLM 调用：严格档位下的拒答行为
  G. 文档替换/挪库/上下架（DB 层）

用法：
  .venv/Scripts/python.exe tests/verify_live.py
  .venv/Scripts/python.exe tests/verify_live.py --skip-llm   # 不花钱调 DeepSeek
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db                                    # noqa: E402
from app.config import settings                       # noqa: E402
from app.services import llm, runtime                 # noqa: E402

TENANT = "verify-live"
GLOBAL = runtime.GLOBAL_TENANT

_pass = 0
_fail = 0
_skip = 0


def ok(name: str, detail: str = "") -> None:
    global _pass
    _pass += 1
    print(f"  [PASS] {name}" + (f" — {detail}" if detail else ""))


def bad(name: str, detail: str = "") -> None:
    global _fail
    _fail += 1
    print(f"  [FAIL] {name}" + (f" — {detail}" if detail else ""))


def skip(name: str, why: str) -> None:
    global _skip
    _skip += 1
    print(f"  [SKIP] {name} — {why}")


def check(name: str, cond: bool, detail: str = "") -> None:
    (ok if cond else bad)(name, detail)


async def clean(tenant: str) -> None:
    await db.execute("DELETE FROM app_settings WHERE tenant_id = $1", tenant)
    await db.execute("DELETE FROM settings_audit WHERE tenant_id = $1", tenant)
    # 必须清进程内缓存：runtime 有 3 秒 TTL 缓存，
    # 直接删库不会让缓存失效，测试会读到上一次的值
    runtime.invalidate(tenant)


# ---------------------------------------------------------------- A
async def test_tables() -> None:
    print("\n== A. 参数表真实存在且可写 ==")
    for table in ("app_settings", "settings_audit"):
        row = await db.fetchrow(
            "SELECT to_regclass($1) IS NOT NULL AS exists", f"public.{table}"
        )
        check(f"{table} 表存在", bool(row and row["exists"]))

    await clean(TENANT)
    await runtime.update_settings(TENANT, {"temperature": 0.35}, actor="verify")
    row = await db.fetchrow(
        "SELECT value, updated_by FROM app_settings WHERE tenant_id=$1 AND key='temperature'",
        TENANT,
    )
    check("写入后能查到", row is not None)
    check("jsonb 值正确", row is not None and float(row["value"]) == 0.35,
          f"{row['value'] if row else None}")
    check("记录操作人", row is not None and row["updated_by"] == "verify")


# ---------------------------------------------------------------- B
async def test_priority() -> None:
    print("\n== B. 三层优先级 ==")
    await clean(TENANT)
    await clean(GLOBAL)
    runtime.invalidate()          # 从干净状态开始，避免残留缓存干扰

    env_default = runtime.default_value("temperature")
    got = await runtime.get_settings(TENANT)
    check("无覆盖时回落到 .env", abs(got["temperature"] - env_default) < 1e-9,
          f"{got['temperature']} vs .env {env_default}")

    await runtime.update_settings(GLOBAL, {"temperature": 0.9}, actor="verify")
    got = await runtime.get_settings(TENANT)
    check("全局值覆盖 .env", abs(got["temperature"] - 0.9) < 1e-9, str(got["temperature"]))

    await runtime.update_settings(TENANT, {"temperature": 0.1}, actor="verify")
    got = await runtime.get_settings(TENANT)
    check("租户值覆盖全局", abs(got["temperature"] - 0.1) < 1e-9, str(got["temperature"]))

    other = await runtime.get_settings("verify-other-tenant")
    check("其他租户仍用全局值", abs(other["temperature"] - 0.9) < 1e-9,
          str(other["temperature"]))

    await runtime.reset_settings(TENANT, ["temperature"])
    got = await runtime.get_settings(TENANT)
    check("删租户值回落全局", abs(got["temperature"] - 0.9) < 1e-9, str(got["temperature"]))

    await runtime.reset_settings(GLOBAL, ["temperature"])
    runtime.invalidate()          # 全局值影响所有租户，清全部缓存
    got = await runtime.get_settings(TENANT)
    check("删全局值回落 .env", abs(got["temperature"] - env_default) < 1e-9,
          f"{got['temperature']}")

    await clean(GLOBAL)


# ---------------------------------------------------------------- C
async def test_validation() -> None:
    print("\n== C. 非法值拒绝 ==")
    await clean(TENANT)
    try:
        await runtime.update_settings(TENANT, {"top_k": 9999})
        bad("top_k 超上限应报错")
    except ValueError as e:
        ok("top_k 超上限被拒", str(e))

    try:
        await runtime.update_settings(TENANT, {"strictness": 9})
        bad("strictness 越界应报错")
    except ValueError as e:
        ok("strictness 越界被拒", str(e))

    try:
        await runtime.update_settings(TENANT, {"nonsense_key": 1})
        bad("未知参数应报错")
    except ValueError as e:
        ok("未知参数被拒", str(e))

    # 合法边界值要能过
    try:
        s = await runtime.update_settings(TENANT, {"top_k": 30, "strictness": 3})
        ok("边界值放行", f"top_k={s['top_k']} strictness={s['strictness']}")
    except ValueError as e:
        bad("边界值被误拒", str(e))

    # 类型转换：字符串数字应能转
    try:
        s = await runtime.update_settings(TENANT, {"top_k": "12"})
        check("字符串数字被转换", s["top_k"] == 12, str(s["top_k"]))
    except ValueError as e:
        bad("字符串数字转换失败", str(e))

    await clean(TENANT)


# ---------------------------------------------------------------- D
async def test_retrieval_params() -> None:
    print("\n== D. 检索参数真实生效 ==")
    from app.services import embeddings

    await clean(TENANT)

    row = await db.fetchrow(
        "SELECT count(*) AS n FROM chunks WHERE tenant_id = 'default'"
    )
    total = int(row["n"]) if row else 0
    if total == 0:
        skip("检索条数受 top_k 控制", "default 租户没有切片，先跑一次入库再验")
        return
    ok("有可检索的切片", f"{total} 条")

    await embeddings.init_embeddings()

    params_small = await runtime.get_settings(TENANT)
    params_small["top_k"] = 3
    hits_small = await retriever_search("测试", params=params_small)
    if hits_small is None:
        return
    check("top_k=3 时返回不超过 3 条", len(hits_small) <= 3, f"{len(hits_small)} 条")

    params_big = dict(params_small)
    params_big["top_k"] = 8
    hits_big = await retriever_search("测试", params=params_big)
    if hits_big is None:
        return
    check("top_k=8 时条数不少于 top_k=3",
          len(hits_big) >= len(hits_small),
          f"{len(hits_small)} → {len(hits_big)}")

    # 阈值调到 1.1（超过任何余弦相似度）应把纯向量命中全卡掉
    params_hi = dict(params_small)
    params_hi["top_k"] = 8
    params_hi["similarity_threshold"] = 1.1
    hits_hi = await retriever_search("完全无关的随机字符串 zzqqxx", params=params_hi)
    if hits_hi is None:
        return
    pure_vector = [h for h in hits_hi if h.text_score is None]
    check("similarity_threshold 卡掉纯向量命中", len(pure_vector) == 0,
          f"剩余 {len(pure_vector)} 条纯向量命中")

    await clean(TENANT)


async def retriever_search(query: str, params: dict):
    """返回 None 表示调用失败（已记为 FAIL），调用方应停止后续断言。"""
    from app.services import retriever
    try:
        return await retriever.search(query, tenant_id="default", params=params)
    except Exception as e:                                    # noqa: BLE001
        bad("检索调用异常", repr(e))
        return None


# ---------------------------------------------------------------- E
def test_prompts() -> None:
    print("\n== E. 防延伸提示词四档 ==")
    p0 = llm.system_prompt(0)
    p3 = llm.system_prompt(3)
    check("档位 0 与 3 提示词不同", p0 != p3)
    check("档位 3 禁止推断", "禁止推断" in p3)
    check("档位 3 禁止外推", "禁止外推" in p3)
    check("档位 3 要求标注未提及", "未提及" in p3)
    check("档位 3 冲突并列", "并列" in p3)
    check("档位 0 不出现禁止推断", "禁止推断" not in p0)

    msgs = llm.build_messages(
        "测试问题", [], [], strictness=3,
    )
    tail = msgs[-1]["content"]
    check("user 尾句二次强调", "只复述资料中明确写出的内容" in tail, tail[-60:])

    msgs0 = llm.build_messages("测试问题", [], [], strictness=0)
    check("档位 0 无尾句强调",
          "只复述资料中明确写出的内容" not in msgs0[-1]["content"])


# ---------------------------------------------------------------- F
async def test_llm_strictness(skip_llm: bool) -> None:
    print("\n== F. 真实 LLM：严格档位不延伸 ==")
    if skip_llm:
        skip("真实 LLM 调用", "--skip-llm 已指定")
        return
    if not settings.llm_api_key:
        skip("真实 LLM 调用", "LLM_API_KEY 未配置")
        return

    await llm.init_llm()
    try:
        # 资料里只写了报销上限 800 元，没写审批人。问"谁审批"——
        # 档位 3 应当明确说资料未提及，而不是编一个"部门经理"。
        hits = [
            _fake_hit(
                "员工出差住宿费报销上限为每人每晚 800 元，超出部分自理。",
                "差旅制度.md",
            )
        ]
        ans3 = await llm.answer(
            "出差住宿超标的审批人是谁？",
            hits,
            [],
            params={"temperature": 0.0, "top_p": 0.9, "max_tokens": 200,
                    "strictness": 3},
        )
        print(f"      档位3 回答：{ans3.strip()[:160]}")
        mentions_gap = any(
            k in ans3 for k in ("未提及", "没有提及", "资料中未", "未说明", "没有说明")
        )
        check("档位 3 明确说明资料未提及", mentions_gap)

        fabricated = any(
            k in ans3 for k in ("部门经理", "财务总监", "总经理", "主管领导", "人事")
        )
        check("档位 3 未编造审批人", not fabricated)

        # 对照：档位 0 允许自由发挥
        ans0 = await llm.answer(
            "出差住宿超标的审批人是谁？",
            hits,
            [],
            params={"temperature": 0.7, "top_p": 0.9, "max_tokens": 200,
                    "strictness": 0},
        )
        print(f"      档位0 回答：{ans0.strip()[:160]}")
        check("档位 0 回答非空", len(ans0.strip()) > 5)
    finally:
        await llm.close_llm()


def _fake_hit(content: str, filename: str):
    from app.schemas import ChunkHit
    import uuid
    return ChunkHit(
        chunk_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        filename=filename,
        ordinal=0,
        content=content,
        score=0.9,
        vector_score=0.9,
        text_score=None,
        kb_id="default",
        kb_name="默认知识库",
        metadata={},
    )


# ---------------------------------------------------------------- G
async def test_document_ops() -> None:
    print("\n== G. 文档上下架 / 挪库（DB 层）==")
    row = await db.fetchrow(
        "SELECT id, kb_id, status, is_enabled FROM documents "
        "WHERE tenant_id='default' LIMIT 1"
    )
    if not row:
        skip("文档状态字段", "库里还没有文档")
        return
    doc_id = row["id"]
    original_status = row["status"]
    original_enabled = row["is_enabled"]
    original_kb = row["kb_id"]

    # 注意：上下架用的是 is_enabled 布尔字段，不是 status。
    # status 有 CHECK 约束，只允许 pending/processing/ready/failed，
    # 往里塞 'disabled' 会直接撞约束报错。
    await db.execute("UPDATE documents SET is_enabled=false WHERE id=$1", doc_id)
    r = await db.fetchrow("SELECT is_enabled FROM documents WHERE id=$1", doc_id)
    check("可下架（is_enabled=false）", r["is_enabled"] is False)

    await db.execute("UPDATE documents SET is_enabled=true WHERE id=$1", doc_id)
    r = await db.fetchrow("SELECT is_enabled FROM documents WHERE id=$1", doc_id)
    check("可上架（is_enabled=true）", r["is_enabled"] is True)

    # status 的合法值域不能被误用
    try:
        await db.execute("UPDATE documents SET status='disabled' WHERE id=$1", doc_id)
        bad("status 应拒绝 disabled")
    except Exception as e:                                    # noqa: BLE001
        ok("status 拒绝非法值", type(e).__name__)

    # 挪库：换到另一个已存在的 kb，再换回来
    other_kb = await db.fetchrow(
        "SELECT id FROM knowledge_bases WHERE id <> $1 LIMIT 1", original_kb
    )
    if other_kb:
        await db.execute("UPDATE documents SET kb_id=$1 WHERE id=$2", other_kb["id"], doc_id)
        r = await db.fetchrow("SELECT kb_id FROM documents WHERE id=$1", doc_id)
        check("可挪库", r["kb_id"] == other_kb["id"])
        await db.execute("UPDATE documents SET kb_id=$1 WHERE id=$2", original_kb, doc_id)
        ok("已挪回原库")
    else:
        skip("挪库", "只有一个知识库")

    await db.execute(
        "UPDATE documents SET status=$1, is_enabled=$2 WHERE id=$3",
        original_status, original_enabled, doc_id,
    )
    ok("状态已复原")


# ---------------------------------------------------------------- H
LIB_KB = "verify-ext-lib"


async def test_external_library() -> None:
    print("\n== H. 外部库增删改（真实 DB）==")
    from app.services import external_library as el
    from app.services.external_library import ExternalLibraryError

    # 清场
    await db.execute(
        "DELETE FROM documents WHERE tenant_id=$1 AND kb_id=$2", TENANT, LIB_KB
    )
    await db.execute(
        "DELETE FROM external_sources WHERE tenant_id=$1 AND kb_id=$2", TENANT, LIB_KB
    )
    await db.execute(
        "DELETE FROM knowledge_bases WHERE tenant_id=$1 AND id=$2", TENANT, LIB_KB
    )

    # --- 新增 ---
    lib = await el.create_library(
        TENANT, LIB_KB, "generic", "验证用外部库", "测试", "制度", 30,
    )
    check("能登记外部库", lib["kb_id"] == LIB_KB)
    check("平台中文名正确", lib["provider_label"] == "自定义 MCP 知识源",
          lib["provider_label"])
    check("同步上限写入", lib["sync_limit"] == 30, str(lib["sync_limit"]))

    kb = await db.fetchrow(
        "SELECT name FROM knowledge_bases WHERE tenant_id=$1 AND id=$2", TENANT, LIB_KB
    )
    check("knowledge_bases 同步创建", kb is not None and kb["name"] == "验证用外部库")

    grants = await db.fetch(
        "SELECT 1 FROM kb_permissions WHERE tenant_id=$1 AND kb_id=$2", TENANT, LIB_KB
    )
    check("新库默认无授权（fail closed）", len(grants) == 0)

    # --- 重复登记被拒 ---
    try:
        await el.create_library(TENANT, LIB_KB, "generic", "重复", "", "", 10)
        bad("重复登记应报错")
    except ExternalLibraryError as e:
        ok("重复登记被拒", str(e))

    # --- 非法平台被拒 ---
    try:
        await el.create_library(TENANT, "verify-bad", "wechat", "微信", "", "", 10)
        bad("非法平台应报错")
    except ExternalLibraryError as e:
        ok("非法平台被拒", str(e))

    # --- 列表 ---
    items = await el.list_libraries(TENANT)
    check("列表能查到", any(i["kb_id"] == LIB_KB for i in items), f"{len(items)} 个")

    # --- 修改配置 ---
    upd = await el.update_library(
        TENANT, LIB_KB, name="改名后", sync_limit=80, default_query="新词",
    )
    check("改名生效", upd["name"] == "改名后", upd["name"])
    check("上限生效", upd["sync_limit"] == 80, str(upd["sync_limit"]))
    kb = await db.fetchrow(
        "SELECT name FROM knowledge_bases WHERE tenant_id=$1 AND id=$2", TENANT, LIB_KB
    )
    check("knowledge_bases 名字同步", kb["name"] == "改名后", kb["name"])

    try:
        await el.update_library(TENANT, LIB_KB, sync_limit=9999)
        bad("上限越界应报错")
    except ExternalLibraryError as e:
        ok("上限越界被拒", str(e))

    # --- 造两篇外部文档 + 一篇本地文档 ---
    ext_ids = []
    for i, title in enumerate(("制度A", "制度B")):
        doc_id = await db.fetchrow(
            """
            INSERT INTO documents
                (tenant_id, kb_id, filename, content_type, size_bytes, status,
                 chunk_count, metadata)
            VALUES ($1,$2,$3,'text/markdown',100,'ready',2,$4::jsonb)
            RETURNING id
            """,
            TENANT, LIB_KB, f"generic_x{i}_制度{i}.md",
            # 传 dict 而不是 json.dumps 的字符串：
            # asyncpg 对 $n::jsonb 传 str 会存成 JSON 字符串标量，
            # metadata->>'source' 就查不到了
            {"source": "generic", "source_id": f"x{i}", "source_title": title},
        )
        ext_ids.append(doc_id["id"])

    local_id = await db.fetchrow(
        """
        INSERT INTO documents
            (tenant_id, kb_id, filename, content_type, size_bytes, status,
             chunk_count, metadata)
        VALUES ($1,$2,'本地文档.md','text/markdown',50,'ready',1,'{}'::jsonb)
        RETURNING id
        """,
        TENANT, LIB_KB,
    )
    local_id = local_id["id"]

    # --- 浏览 ---
    listing = await el.list_documents(TENANT, LIB_KB)
    check("只列出外部文档", listing["total"] == 2, f"{listing['total']} 篇")
    titles = {i["title"] for i in listing["items"]}
    check("标题取 source_title", titles == {"制度A", "制度B"}, str(titles))

    # --- 删单篇：越权保护 ---
    try:
        await el.delete_document(TENANT, LIB_KB, str(local_id))
        bad("删本地文档应被拒")
    except ExternalLibraryError as e:
        ok("拒绝删非外部文档", str(e))

    await el.delete_document(TENANT, LIB_KB, str(ext_ids[0]))
    left = await db.fetchrow(
        "SELECT count(*) AS n FROM documents WHERE tenant_id=$1 AND kb_id=$2",
        TENANT, LIB_KB,
    )
    check("删单篇后剩 2 篇（1 外部 + 1 本地）", left["n"] == 2, f"{left['n']} 篇")

    # --- 删库：默认保留本地文档 ---
    res = await el.delete_library(TENANT, LIB_KB, purge_kb=False)
    check("只删外部文档", res["deleted_documents"] == 1, str(res["deleted_documents"]))
    check("知识库保留", res["kept_kb"] is True)

    remain = await db.fetchrow(
        "SELECT count(*) AS n FROM documents WHERE tenant_id=$1 AND kb_id=$2",
        TENANT, LIB_KB,
    )
    check("本地文档还在", remain["n"] == 1, f"{remain['n']} 篇")
    gone = await db.fetchrow(
        "SELECT 1 FROM external_sources WHERE tenant_id=$1 AND kb_id=$2", TENANT, LIB_KB
    )
    check("登记已删", gone is None)

    # --- 再登记一次，测 purge_kb ---
    await el.create_library(TENANT, LIB_KB, "generic", "再建一个", "", "", 10)
    res = await el.delete_library(TENANT, LIB_KB, purge_kb=True)
    check("purge_kb 连本地文档一起删", res["deleted_documents"] == 1,
          str(res["deleted_documents"]))
    check("purge_kb 标记正确", res["kept_kb"] is False)
    kb_gone = await db.fetchrow(
        "SELECT 1 FROM knowledge_bases WHERE tenant_id=$1 AND id=$2", TENANT, LIB_KB
    )
    check("知识库已删", kb_gone is None)
    all_docs = await db.fetchrow(
        "SELECT count(*) AS n FROM documents WHERE tenant_id=$1 AND kb_id=$2",
        TENANT, LIB_KB,
    )
    check("该库文档清空", all_docs["n"] == 0, f"{all_docs['n']} 篇")

    # --- 孤儿检测 ---
    orphan_doc = await db.fetchrow(
        """
        INSERT INTO documents
            (tenant_id, kb_id, filename, content_type, size_bytes, status,
             chunk_count, metadata)
        VALUES ($1,'orphan-kb','孤儿.md','text/markdown',10,'ready',1,
                '{"source":"feishu"}'::jsonb)
        RETURNING id
        """,
        TENANT,
    )
    orphans = await el.orphan_documents(TENANT)
    check("能识别未登记来源", any(o["kb_id"] == "orphan-kb" for o in orphans),
          str(orphans))
    await db.execute("DELETE FROM documents WHERE id=$1", orphan_doc["id"])


async def cleanup_external() -> None:
    await db.execute(
        "DELETE FROM documents WHERE tenant_id=$1 AND kb_id LIKE 'verify-%'", TENANT
    )
    await db.execute(
        "DELETE FROM external_sources WHERE tenant_id=$1", TENANT
    )
    await db.execute(
        "DELETE FROM knowledge_bases WHERE tenant_id=$1 AND id LIKE 'verify-%'", TENANT
    )


# ---------------------------------------------------------------- 主流程
async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-llm", action="store_true", help="跳过真实 LLM 调用")
    args = ap.parse_args()

    print("=" * 58)
    print("真实链路验证：PostgreSQL + Ollama + DeepSeek")
    print(f"  DB      {settings.database_url.split('@')[-1]}")
    print(f"  Embed   {settings.ollama_base_url} / {settings.embedding_model}")
    print(f"  LLM     {settings.llm_base_url} / {settings.llm_model}")
    print("=" * 58)

    await db.init_db()
    try:
        await test_tables()
        await test_priority()
        await test_validation()
        await test_retrieval_params()
        test_prompts()
        await test_llm_strictness(args.skip_llm)
        await test_document_ops()
        await test_external_library()
    finally:
        await clean(TENANT)
        await clean(GLOBAL)
        await cleanup_external()
        await db.close_db()

    print("\n" + "=" * 58)
    print(f"通过 {_pass} / 失败 {_fail} / 跳过 {_skip}")
    print("=" * 58)
    return 1 if _fail else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
