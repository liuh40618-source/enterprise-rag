"""外部库增删改的离线验证：内存替身模拟 asyncpg，不需要 Docker。

为什么要这套替身：
- 沙箱会回收 Docker Desktop 进程，真库经常连不上
- 但"删外部库只删外部文档、保留本地文档"这类语义是安全相关的，
  必须能反复验证，不能靠"跑一次看看"

替身只实现本模块用到的能力：fetch / fetchrow / execute / acquire（事务）。
SQL 用子串匹配识别，不追求通用——它只服务这一个模块。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app.config import settings
settings.security_dev_mode = True
settings.admin_allow_passwordless = True

_pass = 0
_fail = 0


def ok(name, detail=""):
    global _pass
    _pass += 1
    print(f"  [PASS] {name}" + (f" — {detail}" if detail else ""))


def bad(name, detail=""):
    global _fail
    _fail += 1
    print(f"  [FAIL] {name}" + (f" — {detail}" if detail else ""))


def check(name, cond, detail=""):
    (ok if cond else bad)(name, detail)


# ---------------------------------------------------------------- 内存库

class FakeDB:
    """极简内存数据库，只覆盖 external_library 用到的查询形状。"""

    def __init__(self):
        self.kbs = {}          # (tenant, kb_id) -> dict
        self.sources = {}      # (tenant, kb_id) -> dict
        self.docs = {}         # id -> dict
        self._seq = 0

    def _next_id(self):
        self._seq += 1
        return f"doc-{self._seq}"

    # ---- 查询入口 ----
    async def fetchrow(self, sql, *args):
        rows = await self.fetch(sql, *args)
        return rows[0] if rows else None

    async def fetch(self, sql, *args):
        s = " ".join(sql.split())

        # 单条外部库
        if "FROM external_sources WHERE tenant_id=$1 AND kb_id=$2" in s:
            row = self.sources.get((args[0], args[1]))
            return [dict(row)] if row else []

        # 外部库列表（带 LEFT JOIN 聚合）
        if "FROM external_sources s" in s:
            out = []
            for (tenant, kb_id), src in self.sources.items():
                if tenant != args[0]:
                    continue
                docs = [d for d in self.docs.values()
                        if d["tenant_id"] == tenant and d["kb_id"] == kb_id
                        and "source" in (d["metadata"] or {})]
                out.append({
                    **src,
                    "doc_count": len(docs),
                    "ready_count": sum(1 for d in docs if d["status"] == "ready"),
                    "chunk_count": sum(d["chunk_count"] for d in docs),
                    "total_bytes": sum(d["size_bytes"] for d in docs),
                })
            return out

        # 库内文档列表
        if "metadata->>'source' = $3" in s and s.startswith("SELECT id, filename"):
            tenant, kb_id, provider = args[0], args[1], args[2]
            docs = [d for d in self.docs.values()
                    if d["tenant_id"] == tenant and d["kb_id"] == kb_id
                    and (d["metadata"] or {}).get("source") == provider]
            return [self._doc_view(d) for d in docs]

        # 计数
        if s.startswith("SELECT count(*) AS n FROM documents"):
            tenant, kb_id = args[0], args[1]
            if "metadata->>'source' = $3" in s:
                provider = args[2]
                n = sum(1 for d in self.docs.values()
                        if d["tenant_id"] == tenant and d["kb_id"] == kb_id
                        and (d["metadata"] or {}).get("source") == provider)
            else:
                n = sum(1 for d in self.docs.values()
                        if d["tenant_id"] == tenant and d["kb_id"] == kb_id)
            return [{"n": n}]

        # 单篇文档
        if "FROM documents WHERE id=$1 AND tenant_id=$2 AND kb_id=$3" in s:
            d = self.docs.get(str(args[0]))
            if d and d["tenant_id"] == args[1] and d["kb_id"] == args[2]:
                return [{"id": d["id"], "filename": d["filename"],
                         "metadata": d["metadata"]}]
            return []

        # 孤儿
        if "LEFT JOIN external_sources s" in s:
            groups = {}
            for d in self.docs.values():
                if d["tenant_id"] != args[0]:
                    continue
                meta = d["metadata"] or {}
                if "source" not in meta:
                    continue
                if (d["tenant_id"], d["kb_id"]) in self.sources:
                    continue
                key = (d["kb_id"], meta["source"])
                groups[key] = groups.get(key, 0) + 1
            return [{"kb_id": k[0], "provider": k[1], "n": v}
                    for k, v in groups.items()]

        # DELETE ... RETURNING
        if s.startswith("DELETE FROM documents"):
            if "metadata->>'source' = $3" in s:
                tenant, kb_id, provider = args[0], args[1], args[2]
                hit = [d for d in self.docs.values()
                       if d["tenant_id"] == tenant and d["kb_id"] == kb_id
                       and (d["metadata"] or {}).get("source") == provider]
            else:
                tenant, kb_id = args[0], args[1]
                hit = [d for d in self.docs.values()
                       if d["tenant_id"] == tenant and d["kb_id"] == kb_id]
            for d in hit:
                self.docs.pop(d["id"], None)
            return [{"id": d["id"], "filename": d["filename"]} for d in hit]

        return []

    async def execute(self, sql, *args):
        s = " ".join(sql.split())

        if s.startswith("INSERT INTO knowledge_bases"):
            key = (args[0], args[1])
            if key not in self.kbs:
                self.kbs[key] = {"tenant_id": args[0], "id": args[1],
                                 "name": args[2], "description": args[3]}
                return "INSERT 0 1"
            return "INSERT 0 0"

        if s.startswith("INSERT INTO external_sources"):
            self.sources[(args[0], args[1])] = {
                "tenant_id": args[0], "kb_id": args[1], "provider": args[2],
                "name": args[3], "description": args[4],
                "default_query": args[5], "sync_limit": args[6],
                "is_enabled": True, "last_sync_at": None,
                "last_sync_count": 0, "last_sync_status": "never",
                "created_at": None,
            }
            return "INSERT 0 1"

        if s.startswith("UPDATE external_sources SET "):
            src = self.sources.get((args[0], args[1]))
            if not src:
                return "UPDATE 0"
            # 按 SQL 里出现的 "col = $N" 反查参数位置，不依赖列顺序——
            # update_library 只更新传入的列，占位符序号会跳号
            import re as _re
            for col, pos in _re.findall(r"(\w+) = \$(\d+)", s):
                if col in src:
                    src[col] = args[int(pos) - 1]
            return "UPDATE 1"

        if s.startswith("UPDATE knowledge_bases SET name="):
            kb = self.kbs.get((args[0], args[1]))
            if kb:
                kb["name"] = args[2]
                return "UPDATE 1"
            return "UPDATE 0"

        if s.startswith("UPDATE external_sources SET last_sync_at"):
            src = self.sources.get((args[0], args[1]))
            if src:
                src["last_sync_count"] = args[2]
                src["last_sync_status"] = args[3]
            return "UPDATE 1"

        if s.startswith("DELETE FROM knowledge_bases"):
            self.kbs.pop((args[0], args[1]), None)
            return "DELETE 1"

        if s.startswith("DELETE FROM external_sources"):
            self.sources.pop((args[0], args[1]), None)
            return "DELETE 1"

        if s.startswith("DELETE FROM documents WHERE id=$1"):
            self.docs.pop(str(args[0]), None)
            return "DELETE 1"

        return "OK"

    def acquire(self):
        return _FakeAcquire(self)

    # ---- 辅助 ----
    def _doc_view(self, d):
        meta = d["metadata"] or {}
        return {
            "id": d["id"], "filename": d["filename"], "status": d["status"],
            "chunk_count": d["chunk_count"], "size_bytes": d["size_bytes"],
            "is_enabled": d["is_enabled"], "metadata": meta,
            "created_at": None, "updated_at": None,
        }

    def add_doc(self, tenant, kb_id, title, source=None, size=100):
        doc_id = self._next_id()
        meta = {"source": source, "source_id": doc_id,
                "source_title": title} if source else {}
        self.docs[doc_id] = {
            "id": doc_id, "tenant_id": tenant, "kb_id": kb_id,
            "filename": f"{doc_id}.md", "status": "ready", "chunk_count": 2,
            "size_bytes": size, "is_enabled": True, "metadata": meta,
        }
        return doc_id


class _FakeAcquire:
    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        return _FakeConn(self.db)

    async def __aexit__(self, *exc):
        return False


class _FakeConn:
    def __init__(self, db):
        self.db = db

    def transaction(self):
        return _FakeTx()

    async def execute(self, sql, *args):
        return await self.db.execute(sql, *args)

    async def fetch(self, sql, *args):
        return await self.db.fetch(sql, *args)


class _FakeTx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


# ---------------------------------------------------------------- 测试

async def main() -> int:
    import app.services.external_library as el
    from app.services.external_library import ExternalLibraryError

    fake = FakeDB()
    el.db = fake                       # 替换模块级 db

    # 文件清理走空实现，避免碰真实 uploads 目录
    async def no_files(rows):
        return 0
    el._purge_files = no_files

    T = "t1"

    print("== 1. 登记外部库 ==")
    lib = await el.create_library(T, "kb1", "feishu", "飞书制度库", "说明", "制度", 30)
    check("返回 kb_id", lib["kb_id"] == "kb1")
    check("平台中文名", lib["provider_label"] == "飞书知识库", lib["provider_label"])
    check("sync_limit 写入", lib["sync_limit"] == 30)
    check("knowledge_bases 同步建", (T, "kb1") in fake.kbs)

    print("\n== 2. 非法输入 ==")
    for args, why in (
        ((T, "", "feishu", "名"), "空 kb_id"),
        ((T, "x1", "feishu", ""), "空名称"),
        ((T, "x2", "wechat", "名"), "非法平台"),
        ((T, "x3", "feishu", "名", "", "", 0), "sync_limit 下界"),
        ((T, "x4", "feishu", "名", "", "", 501), "sync_limit 上界"),
    ):
        try:
            await el.create_library(*args)
            bad(f"{why} 应报错")
        except ExternalLibraryError:
            ok(f"{why} 被拒")

    print("\n== 3. 重复登记 ==")
    try:
        await el.create_library(T, "kb1", "feishu", "重复")
        bad("重复应报错")
    except ExternalLibraryError as e:
        ok("重复被拒", str(e))

    print("\n== 4. 修改配置 ==")
    upd = await el.update_library(T, "kb1", name="新名", sync_limit=80, default_query="新词")
    check("改名", upd["name"] == "新名", upd["name"])
    check("上限", upd["sync_limit"] == 80, str(upd["sync_limit"]))
    check("默认词", upd["default_query"] == "新词", upd["default_query"])
    check("kb 名字同步", fake.kbs[(T, "kb1")]["name"] == "新名")

    try:
        await el.update_library(T, "kb1", sync_limit=999)
        bad("越界应报错")
    except ExternalLibraryError:
        ok("越界被拒")

    print("\n== 5. 文档浏览隔离 ==")
    a = fake.add_doc(T, "kb1", "制度A", source="feishu")
    fake.add_doc(T, "kb1", "制度B", source="feishu")
    local = fake.add_doc(T, "kb1", "本地上传")
    other = fake.add_doc(T, "kb1", "钉钉来的", source="dingtalk")

    listing = await el.list_documents(T, "kb1")
    check("只列 feishu 文档", listing["total"] == 2, f"{listing['total']} 篇")
    check("标题用 source_title",
          {i["title"] for i in listing["items"]} == {"制度A", "制度B"})
    ids = {i["id"] for i in listing["items"]}
    check("本地文档不混入", local not in ids)
    check("他平台文档不混入", other not in ids)

    print("\n== 6. 删单篇的越权保护 ==")
    try:
        await el.delete_document(T, "kb1", local)
        bad("删本地文档应被拒")
    except ExternalLibraryError as e:
        ok("拒绝删本地文档", str(e))

    try:
        await el.delete_document(T, "kb1", other)
        bad("删他平台文档应被拒")
    except ExternalLibraryError as e:
        ok("拒绝删他平台文档", str(e))

    try:
        await el.delete_document(T, "kb1", "不存在的id")
        bad("删不存在应报错")
    except ExternalLibraryError:
        ok("拒绝删不存在的")

    await el.delete_document(T, "kb1", a)
    check("删 feishu 文档成功", a not in fake.docs)
    check("同库本地文档还在", local in fake.docs)
    check("同库他平台文档还在", other in fake.docs)

    print("\n== 7. 删库默认保留本地文档 ==")
    res = await el.delete_library(T, "kb1", purge_kb=False)
    check("删了 1 篇外部文档", res["deleted_documents"] == 1, str(res["deleted_documents"]))
    check("scope=external_only", res["scope"] == "external_only")
    check("kept_kb=True", res["kept_kb"] is True)
    check("本地文档保留", local in fake.docs)
    check("他平台文档保留", other in fake.docs)
    check("登记已删", (T, "kb1") not in fake.sources)
    check("knowledge_bases 保留", (T, "kb1") in fake.kbs)

    print("\n== 8. purge_kb 全删 ==")
    await el.create_library(T, "kb2", "dingtalk", "钉钉库")
    fake.add_doc(T, "kb2", "钉钉A", source="dingtalk")
    d2local = fake.add_doc(T, "kb2", "本地B")

    res = await el.delete_library(T, "kb2", purge_kb=True)
    check("连本地文档一起删", res["deleted_documents"] == 2, str(res["deleted_documents"]))
    check("scope=kb", res["scope"] == "kb")
    check("kept_kb=False", res["kept_kb"] is False)
    check("knowledge_bases 已删", (T, "kb2") not in fake.kbs)
    check("文档清空", d2local not in fake.docs)

    print("\n== 9. 不存在的库 ==")
    try:
        await el.get_library(T, "nope")
        bad("应报 404")
    except ExternalLibraryError as e:
        ok("报不存在", str(e))

    try:
        await el.delete_library(T, "nope")
        bad("删不存在应报错")
    except ExternalLibraryError:
        ok("删不存在被拒")

    print("\n== 10. 孤儿识别 ==")
    # 前面已经把 kb1 的登记删了，它现在是"有外部文档但没登记"的状态，
    # 所以 kb1/dingtalk 出现在孤儿里是**正确**的
    fake.add_doc(T, "loose-kb", "散落文档", source="wecom")
    await el.create_library(T, "kb3", "wecom", "已登记库")
    fake.add_doc(T, "kb3", "正常文档", source="wecom")

    orphans = await el.orphan_documents(T)
    check("识别未登记来源",
          any(o["kb_id"] == "loose-kb" and o["provider"] == "wecom" for o in orphans),
          str(orphans))
    check("登记后又删掉的库算孤儿",
          any(o["kb_id"] == "kb1" for o in orphans),
          "kb1 登记已被删除，其 dingtalk 文档应算孤儿")
    check("仍登记的库不算孤儿",
          not any(o["kb_id"] == "kb3" for o in orphans),
          str(orphans))

    print("\n" + "=" * 58)
    print(f"通过 {_pass} / 失败 {_fail}")
    print("=" * 58)
    return 1 if _fail else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
