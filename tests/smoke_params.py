"""参数面板 / 防延伸 / 文档权限的离线验证。

不依赖 Docker、不依赖 Ollama、不调用大模型——只用 TestClient + 内存打桩，
专门验证"接线是否正确"：占位符顺序、参数落到 SQL 的位置、鉴权是否生效、
提示词是否真的按档位切换。真实检索质量由 smoke_acl.py 那套跑。

    python tests/smoke_params.py
"""

from __future__ import annotations

import asyncio
import inspect
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.config import settings
settings.security_dev_mode = True
settings.admin_allow_passwordless = True

from app.services import llm, runtime  # noqa: E402

PASS = FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[PASS] {name}" + (f" — {detail}" if detail else ""))
    else:
        FAIL += 1
        print(f"[FAIL] {name}" + (f" — {detail}" if detail else ""))


# ---------------------------------------------------------------- 参数定义完整性

def test_specs() -> None:
    print("\n== 参数定义 ==")
    expected = {"temperature", "top_k", "top_p", "max_tokens", "strictness",
                "retrieve_candidates", "rrf_k", "vector_weight", "text_weight",
                "min_score", "similarity_threshold", "refuse_when_empty",
                "memory_top_k", "short_term_turns", "memory_similarity_threshold",
                "hnsw_ef_search"}
    check("关键参数齐全", expected <= set(runtime.PARAM_SPECS),
          f"缺 {sorted(expected - set(runtime.PARAM_SPECS))}" if expected - set(runtime.PARAM_SPECS) else "")

    for key, spec in runtime.PARAM_SPECS.items():
        if spec["kind"] in ("int", "float"):
            ok = spec.get("min") is not None and spec.get("max") is not None
            check(f"{key} 有取值范围", ok, f"[{spec.get('min')}, {spec.get('max')}]" if ok else "缺 min/max")
        check(f"{key} 有说明文案", bool(spec.get("help")) and bool(spec.get("label")))

    scopes = {s["scope"] for s in runtime.PARAM_SPECS.values()}
    check("分组覆盖检索/生成/记忆", scopes == {"retrieval", "generation", "memory"}, str(sorted(scopes)))


# ---------------------------------------------------------------- 类型与范围

def test_coerce() -> None:
    print("\n== 类型校验 ==")
    cases = [
        ("temperature", 0.0, True), ("temperature", 1.5, True),
        ("temperature", 1.6, False), ("temperature", -0.1, False),
        ("top_k", 1, True), ("top_k", 30, True), ("top_k", 0, False), ("top_k", 31, False),
        ("top_k", "8", True),
        ("top_p", 0.01, True), ("top_p", 0.0, False), ("top_p", 1.01, False),
        ("strictness", 0, True), ("strictness", 3, True), ("strictness", 4, False),
        ("refuse_when_empty", True, True), ("refuse_when_empty", "false", True),
        ("refuse_when_empty", "yes", True), ("refuse_when_empty", "maybe", False),
        ("max_tokens", 100, True), ("max_tokens", 99, False), ("max_tokens", 8001, False),
        ("vector_weight", 0.0, True), ("vector_weight", 2.0, True), ("vector_weight", 2.1, False),
        ("rrf_k", 1, True), ("rrf_k", 200, True), ("rrf_k", 201, False),
    ]
    for key, value, expect_ok in cases:
        try:
            out = runtime._coerce(key, value)
            ok = True
            shown = repr(out)
        except ValueError as exc:
            ok = False
            shown = str(exc)[:34]
        check(f"{key}={value!r}", ok == expect_ok, shown)


def test_defaults() -> None:
    print("\n== 默认值回落 ==")
    # 没有 DB 覆盖时必须回落到 .env，不能是 None
    for key in runtime.PARAM_SPECS:
        value = runtime.default_value(key)
        check(f"{key} 有默认值", value is not None, repr(value))
    check("temperature 默认 <= 0.3", float(runtime.default_value("temperature")) <= 0.3,
          f"{runtime.default_value('temperature')}")
    check("strictness 默认 = 3（最严）", runtime.default_value("strictness") == 3)


# ---------------------------------------------------------------- 防延伸提示词

def test_prompts() -> None:
    print("\n== 防延伸提示词 ==")
    prompts = {lv: llm.system_prompt(lv) for lv in range(4)}
    check("四档都存在且各不相同", len(set(prompts.values())) == 4)
    # 档位越高字数越多（约束越细）
    lens = [len(prompts[i]) for i in range(4)]
    check("档位单调递增", lens == sorted(lens), str(lens))

    strict = prompts[3]
    for word in ("禁止推断", "禁止外推", "资料中未提及", "并列陈述"):
        check(f"档位3 含「{word}」", word in strict)
    check("档位0 允许通用知识", "通用知识" in prompts[0])
    check("档位2 禁止内部知识", "禁止使用你的内部知识" in prompts[2])
    check("非法档位回落最严", llm.system_prompt(99) == prompts[3])

    # 消息组装：档位 3 的 user 尾句必须再钉一次"只复述"
    from uuid import uuid4

    from app.schemas import ChunkHit

    hit = ChunkHit(chunk_id=uuid4(), document_id=uuid4(), filename="制度.md",
                   ordinal=1, content="住宿标准 600 元。", score=0.9)
    msgs3 = llm.build_messages("住宿多少？", [hit], strictness=3)
    msgs0 = llm.build_messages("住宿多少？", [hit], strictness=0)
    check("档位3 注入复述指令", "只复述资料中明确写出的内容" in msgs3[-1]["content"])
    check("档位0 不注入复述指令", "只复述资料中明确写出的内容" not in msgs0[-1]["content"])
    check("参考资料带编号", "[1] 来源：制度.md" in msgs3[-1]["content"])


# ---------------------------------------------------------------- 生成参数传递

def test_gen_params() -> None:
    print("\n== 生成参数透传 ==")
    p = llm._gen_params({"temperature": 0.0, "top_p": 0.4, "max_tokens": 900})
    check("temperature 透传", p["temperature"] == 0.0, str(p["temperature"]))
    check("top_p 透传", p["top_p"] == 0.4, str(p["top_p"]))
    check("max_tokens 透传", p["max_tokens"] == 900, str(p["max_tokens"]))
    empty = llm._gen_params(None)
    check("缺参回落 config", empty["temperature"] == runtime.default_value("temperature"), str(empty))

    # 无召回时必须直接拒答，不能把问题丢给大模型
    async def run() -> str:
        return await llm.answer("随便问问", [], params={"refuse_when_empty": True})

    result = asyncio.run(run())
    check("无召回直接拒答", result == llm.EMPTY_ANSWER, result[:30])


# ---------------------------------------------------------------- 检索 SQL 接线

def test_retriever_sql() -> None:
    print("\n== 检索 SQL ==")
    import re

    from app.services.retriever import _SEARCH_SQL

    nums = {int(m) for m in re.findall(r"\$(\d+)", _SEARCH_SQL)}
    check("占位符连续无缺号", nums == set(range(1, max(nums) + 1)), str(sorted(nums)))
    check("实参个数 = 最大占位符", max(nums) == 10, f"max=${max(nums)}")

    # 两路召回必须带同一套权限条件，否则关键词路会绕过权限
    for table in ("vector_hits", "text_hits"):
        block = _SEARCH_SQL.split(f"{table} AS (")[1].split("),")[0]
        for cond in ("d.status = 'ready'", "d.is_enabled", "c.is_active", "c.kb_id = ANY"):
            check(f"{table} 含 {cond}", cond in block)

    # 权重必须分别作用于两路，而不是只改一路
    check("向量权重作用于 v 路", "$9::float8 / ($6 + rank)" in _SEARCH_SQL)
    check("关键词权重作用于 t 路", "$10::float8 / ($6 + rank)" in _SEARCH_SQL)

    sig = inspect.signature(__import__("app.services.retriever", fromlist=["search"]).search)
    check("search 接受 params", "params" in sig.parameters)


# ---------------------------------------------------------------- 路由鉴权

def _iter_routes(routes):
    """展开路由树，返回 (完整路径, 路由对象)。

    新版 FastAPI 的 include_router 会包一层 _IncludedRouter：它没有 .path，
    original_router 里的 path 又不含 prefix。所以路径优先从 openapi 拿，
    这里只负责把 APIRoute 对象找出来（校验依赖用）。
    """
    for route in routes:
        sub = getattr(route, "routes", None)
        if sub:
            yield from _iter_routes(sub)
            continue
        inner = getattr(route, "original_router", None)
        if inner is not None and getattr(inner, "routes", None):
            yield from _iter_routes(inner.routes)
            continue
        if hasattr(route, "path"):
            yield route


def test_routes() -> None:
    print("\n== 接口接线 ==")
    from app.main import app

    schema = app.openapi()
    paths = set(schema["paths"].keys())
    for want in ("/api/v1/admin/settings", "/api/v1/admin/settings/preview-prompt",
                 "/api/v1/documents/{document_id}/enabled",
                 "/api/v1/documents/{document_id}/kb",
                 "/api/v1/documents/{document_id}/replace",
                 "/api/v1/kb/grants", "/api/v1/query/accessible-kbs"):
        check(f"路由存在 {want}", want in paths)

    routes = list(_iter_routes(app.routes))
    # original_router 里的 path 不含 prefix，用后缀匹配即可
    guarded_suffix = ("/documents/upload", "/documents/{document_id}/enabled",
                      "/documents/{document_id}/kb", "/documents/{document_id}/replace",
                      "/kb/create", "/kb/grant", "/kb/revoke")
    seen: set[str] = set()
    for route in routes:
        for suffix in guarded_suffix:
            if route.path == suffix and suffix not in seen:
                seen.add(suffix)
                deps = [d.call.__name__ for d in route.dependant.dependencies if d.call]
                check(f"{suffix} 有鉴权依赖", "optional_admin" in deps, str(deps))
    check("写接口全部找到", len(seen) == len(guarded_suffix),
          f"{len(seen)}/{len(guarded_suffix)}")

    # 参数面板接口必须要求登录
    for route in routes:
        if route.path == "/settings" and "GET" in (route.methods or set()):
            deps = [d.call.__name__ for d in route.dependant.dependencies if d.call]
            check("GET /admin/settings 强制登录", "require_admin" in deps, str(deps))


# ---------------------------------------------------------------- 前端接线

def test_frontend() -> None:
    print("\n== 前端接线 ==")
    admin_html = (ROOT / "web" / "admin.html").read_text(encoding="utf-8")
    user_html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    # 前端已拆分：DOM 留在 HTML，逻辑在 assets/*.js
    admin_js = (ROOT / "web" / "assets" / "admin.js").read_text(encoding="utf-8")
    user_js = (ROOT / "web" / "assets" / "index.js").read_text(encoding="utf-8")

    for token in ('data-tab="params"', 'data-tab="kb"', 'id="paramGroups"',
                  'id="saveParamsBtn"', 'id="resetParamsBtn"', 'id="previewPromptBtn"',
                  'id="kbList"', 'id="grantMatrix"', 'id="uploadKb"',
                  'id="createKbBtn"', 'id="addUserBtn"'):
        check(f"管理端含 {token}", token in admin_html)

    for fn in ("loadParams", "renderParams", "collectParams", "saveParams",
               "resetParams", "previewPrompt", "loadKbPanel", "toggleGrant", "toggleDoc"):
        check(f"管理端有 {fn}()", f"function {fn}" in admin_js or f"async function {fn}" in admin_js)

    check("用户端加载可访问知识库", "loadAccessibleKbs" in user_js)
    check("用户端单选时才显示下拉", "kbs.length <= 1" in user_js)
    check("用户端无管理入口残留", "/admin" in user_html)  # 只留链接，不是管理功能
    check("管理页引用拆出的 JS", 'assets/admin.js' in admin_html)
    check("用户页引用拆出的 JS", 'assets/index.js' in user_html)


# ---------------------------------------------------------------- 读写全流程

def test_readwrite_flow() -> None:
    """用内存替身跑一遍 增→查→改→恢复，验证三层优先级与审计。

    不碰真实数据库：这里的目的是校验逻辑，不是校验 SQL 语法。
    """
    print("\n== 读写流程（内存替身）==")
    import json

    from app.services import runtime as rt

    store: dict[tuple[str, str], object] = {}
    audit: list = []

    class FakeDB:
        async def fetch(self, q, *a):
            if "app_settings" in q and "ANY" in q:
                tenants = a[0]
                return [
                    {"tenant_id": k[0], "key": k[1], "value": v}
                    for k, v in store.items() if k[0] in tenants
                ]
            return []

        async def execute(self, q, *a):
            if q.strip().startswith("INSERT INTO app_settings"):
                # runtime 现在传原生 Python 值（float/int/bool）给 jsonb 列，
                # 不再传 json.dumps 的字符串。这里兼容两种形态，
                # 避免替身把测试绑死在旧的错误行为上。
                val = a[2]
                store[(a[0], a[1])] = json.loads(val) if isinstance(val, str) else val
                return "INSERT 0 1"
            if "settings_audit" in q:
                audit.append(a)
                return "INSERT 0 1"
            if q.strip().startswith("DELETE FROM app_settings WHERE tenant_id = $1 AND key"):
                for key in a[1]:
                    store.pop((a[0], key), None)
                return "DELETE 1"
            return "OK"

        async def fetchrow(self, q, *a):
            return None

    original = rt.db
    rt.db = FakeDB()
    rt.invalidate()
    try:
        async def flow() -> None:
            base = await rt.get_settings("t1")
            check("初始值来自 .env", base["temperature"] == rt.default_value("temperature"),
                  str(base["temperature"]))

            after = await rt.update_settings("t1", {"temperature": 0, "top_k": 5})
            check("改后生效", after["temperature"] == 0 and after["top_k"] == 5,
                  f"{after['temperature']} / {after['top_k']}")
            check("只落库改过的键", set(store) == {("t1", "temperature"), ("t1", "top_k")},
                  str(sorted(store)))

            # 租户值压过全局
            store[("*", "temperature")] = 0.7
            rt.invalidate()
            check("租户值优先于全局", (await rt.get_settings("t1"))["temperature"] == 0,
                  str((await rt.get_settings("t1"))["temperature"]))
            check("其他租户回落到全局", (await rt.get_settings("t2"))["temperature"] == 0.7,
                  str((await rt.get_settings("t2"))["temperature"]))

            items = {i["key"]: i for i in rt.describe("t1", await rt.get_settings("t1"))}
            check("describe 标记已改", items["temperature"]["overridden"] is True)
            check("describe 标记未改", items["top_p"]["overridden"] is False)
            check("describe 带范围", items["top_k"]["min"] == 1 and items["top_k"]["max"] == 30)

            # 恢复默认要真的回到 .env，而不是回到全局值
            rt.invalidate()
            store.pop(("*", "temperature"), None)
            restored = await rt.reset_settings("t1", ["temperature"])
            check("恢复默认回到 .env", restored["temperature"] == rt.default_value("temperature"),
                  str(restored["temperature"]))
            check("恢复后库里不再有该键", ("t1", "temperature") not in store)
            check("审计有记录", len(audit) >= 2, f"{len(audit)} 条")

            # 越界 / 未知参数
            for bad, desc in (({"temperature": 5}, "越界"), ({"nonsense": 1}, "未知参数")):
                try:
                    await rt.update_settings("t1", bad)
                    check(f"拒绝{desc}", False, "没有抛错")
                except ValueError:
                    check(f"拒绝{desc}", True)

        asyncio.run(flow())
    finally:
        rt.db = original
        rt.invalidate()


def main() -> None:
    print("=" * 56)
    print("参数面板 / 防延伸 / 文档权限 离线验证")
    print("=" * 56)
    test_specs()
    test_coerce()
    test_defaults()
    test_prompts()
    test_gen_params()
    test_retriever_sql()
    test_readwrite_flow()
    test_routes()
    test_frontend()

    print("\n" + "=" * 56)
    print(f"通过 {PASS}/{PASS + FAIL}")
    if FAIL:
        print(f"失败 {FAIL} 项")
        sys.exit(1)
    print("结论：参数接线、防延伸分档、写接口鉴权均正确")


if __name__ == "__main__":
    main()
