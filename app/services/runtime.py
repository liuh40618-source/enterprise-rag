"""运行时可调参数：管理端在线调整检索 / 生成行为，改完立即生效。

三层优先级（高 → 低）：
1. 数据库 `app_settings` 里该租户的值
2. 数据库 `app_settings` 里 tenant_id='*' 的全局值
3. `.env` / `config.py` 的默认值

为什么用 DB 做覆盖层而不是直接改 .env：
- .env 是部署配置，改它需要重启；调 temperature 这种事不该重启服务
- DB 有租户维度，能给不同业务线配不同的严格度
- 审计表能回答"这个值什么时候被谁改成了 0.8"

缓存：进程内 TTL 缓存（默认 3 秒）。管理端写完立刻 invalidate 本进程，
多进程部署时其他进程最多滞后 TTL 秒——对这种低频调参完全可以接受，
比每次问答都查一次库划算得多。
"""

from __future__ import annotations

import logging
import time
from typing import Any

from .. import db
from ..config import settings

logger = logging.getLogger(__name__)

GLOBAL_TENANT = "*"
_CACHE_TTL = 3.0
_cache: dict[str, tuple[float, dict[str, Any]]] = {}


# ---------------------------------------------------------------- 参数定义
#
# kind 决定校验方式和前端控件类型：
#   float / int / bool / enum
# scope 只用于前端分组展示：retrieval=检索，generation=生成，memory=记忆

PARAM_SPECS: dict[str, dict[str, Any]] = {
    # ---- 检索 ----
    "rewrite_enabled": {
        "kind": "bool", "default": False, "scope": "retrieval",
        "label": "问题改写", "help": "对口语问法和追问补充检索词，同时保留原问题召回。",
    },
    "expand_parents": {
        "kind": "bool", "default": False, "scope": "retrieval",
        "label": "父块上下文", "help": "在生成前合并同一父块中连续且可用的子块。需要分层入库。",
    },
    "rerank_enabled": {
        "kind": "bool", "default": False, "scope": "retrieval",
        "label": "本地模型精排", "help": "将融合候选交给 Ollama 排序，超时自动沿用融合顺序。",
    },
    "rerank_candidates": {
        "kind": "int", "default": 20, "min": 2, "max": 40, "scope": "retrieval",
        "label": "精排候选数", "help": "过滤后交给模型的片段数量，至少取 top-k 条。",
    },
    "top_k": {
        "kind": "int", "default": None, "min": 1, "max": 30, "scope": "retrieval",
        "label": "召回条数 top-k",
        "help": "送进大模型的片段数。调大=依据更多但更慢、更容易混入噪声；调小=更聚焦但可能漏信息。",
    },
    "retrieve_candidates": {
        "kind": "int", "default": None, "min": 10, "max": 200, "scope": "retrieval",
        "label": "候选池大小",
        "help": "向量召回与关键词召回各取多少条进入 RRF 融合。top-k 的 3 倍以内一般够用。",
    },
    "rrf_k": {
        "kind": "int", "default": None, "min": 1, "max": 200, "scope": "retrieval",
        "label": "RRF 融合常数 k",
        "help": "越大越平滑（两路结果更均衡），越小越偏向排名靠前的单路结果。经验值 60。",
    },
    "hnsw_ef_search": {
        "kind": "int", "default": None, "min": 10, "max": 400, "scope": "retrieval",
        "label": "HNSW 探测深度",
        "help": "越大召回越准、越慢。库小可以调小换速度。",
    },
    "vector_weight": {
        "kind": "float", "default": 1.0, "min": 0.0, "max": 2.0, "scope": "retrieval",
        "label": "向量路权重",
        "help": "乘以向量召回的 RRF 分数。语义理解强，问法口语化时调高。",
    },
    "text_weight": {
        "kind": "float", "default": 1.0, "min": 0.0, "max": 2.0, "scope": "retrieval",
        "label": "关键词路权重",
        "help": "乘以关键词召回的 RRF 分数。专有名词、编号、条款号多时调高。",
    },
    "min_score": {
        "kind": "float", "default": 0.0, "min": 0.0, "max": 1.0, "scope": "retrieval",
        "label": "相关度下限",
        "help": "融合后分数低于此值的片段直接丢弃。调高=宁缺勿滥，资料不够时会直接回答「查不到」。",
    },
    "similarity_threshold": {
        "kind": "float", "default": 0.0, "min": 0.0, "max": 1.0, "scope": "retrieval",
        "label": "语义相似度阈值",
        "help": "向量相似度低于此值视为不相关。用于压制「看着沾边其实无关」的片段。0=不启用。",
    },

    # ---- 生成 ----
    "temperature": {
        "kind": "float", "default": None, "min": 0.0, "max": 1.5, "scope": "generation",
        "label": "Temperature（随机性）",
        "help": "知识库问答建议 0~0.2。调到 0 输出最稳定、最贴资料；越高越会自由发挥。",
    },
    "top_p": {
        "kind": "float", "default": 1.0, "min": 0.01, "max": 1.0, "scope": "generation",
        "label": "top-p（核采样）",
        "help": "只从累计概率前 p 的词里选。调低（如 0.5）能明显收窄表达自由度。",
    },
    "max_tokens": {
        "kind": "int", "default": None, "min": 100, "max": 8000, "scope": "generation",
        "label": "回答长度上限",
        "help": "超长会被截断。答案要完整又不啰嗦，1200~1500 一般合适。",
    },
    "strictness": {
        "kind": "int", "default": 3, "min": 0, "max": 3, "scope": "generation",
        "label": "防延伸强度（0-3）",
        "help": "0=自由发挥；1=要求标注引用；2=不许用资料外知识；"
                "3=最严，只允许复述资料原文、任何推断都不给，资料不足直接说查不到。",
    },
    "refuse_when_empty": {
        "kind": "bool", "default": True, "scope": "generation",
        "label": "无召回时拒绝作答",
        "help": "关掉后即使没检索到内容也让大模型回答——强烈不建议，等于放弃知识库约束。",
    },

    # ---- 记忆 ----
    "memory_top_k": {
        "kind": "int", "default": None, "min": 0, "max": 10, "scope": "memory",
        "label": "记忆注入条数",
        "help": "每次问答带几条长期记忆。调 0 等于关闭长期记忆注入。",
    },
    "short_term_turns": {
        "kind": "int", "default": None, "min": 0, "max": 20, "scope": "memory",
        "label": "短期记忆轮数",
        "help": "带上最近多少轮对话。多轮追问需要，单轮问答调小可省 token。",
    },
    "memory_similarity_threshold": {
        "kind": "float", "default": None, "min": 0.0, "max": 1.0, "scope": "memory",
        "label": "记忆召回阈值",
        "help": "低于此相似度的历史记忆不注入，避免无关记忆干扰回答。",
    },
}

# 参数名 → settings 上的属性名，用于回落到 .env 默认值
_FALLBACK_ATTR = {
    "top_k": "default_top_k",
    "max_tokens": "llm_max_tokens",
    "temperature": "llm_temperature",
    "similarity_threshold": None,   # 无对应配置项，默认 0（不启用）
    "vector_weight": None,
    "text_weight": None,
    "min_score": None,
    "top_p": None,
    "strictness": None,
    "refuse_when_empty": None,
}


def default_value(key: str) -> Any:
    """该参数在没有任何 DB 覆盖时的取值（来自 .env / config.py）。"""
    spec = PARAM_SPECS[key]
    attr = _FALLBACK_ATTR.get(key, key)
    if attr and hasattr(settings, attr):
        return getattr(settings, attr)
    return spec["default"]


def _coerce(key: str, raw: Any) -> Any:
    """按 spec 把任意输入转成正确类型并夹到范围内。非法值抛 ValueError。"""
    spec = PARAM_SPECS[key]
    kind = spec["kind"]
    if kind == "bool":
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, str):
            low = raw.strip().lower()
            if low in ("1", "true", "yes", "on"):
                return True
            if low in ("0", "false", "no", "off", ""):
                return False
        raise ValueError(f"{key} 需要布尔值，收到 {raw!r}")
    if kind == "int":
        try:
            value = int(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{key} 需要整数，收到 {raw!r}") from exc
    elif kind == "float":
        try:
            value = float(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{key} 需要数字，收到 {raw!r}") from exc
        if value != value:  # NaN
            raise ValueError(f"{key} 不能是 NaN")
    else:
        return raw

    low, high = spec.get("min"), spec.get("max")
    if low is not None and value < low:
        raise ValueError(f"{key} 不能小于 {low}")
    if high is not None and value > high:
        raise ValueError(f"{key} 不能大于 {high}")
    return value


# ---------------------------------------------------------------- 读写

def _unwrap(value: Any) -> Any:
    """兼容历史脏数据：早期版本用 json.dumps 写入，库里存成了 JSON 字符串。

    表现为 value 读出来是 str，如 '"0.35"' 或 '"3"'。
    这里尝试再解一层，解不出来就原样返回。
    """
    if isinstance(value, str):
        import json
        try:
            return json.loads(value)
        except (ValueError, TypeError):
            return value
    return value


async def _load_from_db(tenant_id: str) -> dict[str, Any]:
    rows = await db.fetch(
        "SELECT tenant_id, key, value FROM app_settings WHERE tenant_id = ANY($1::text[])",
        [tenant_id, GLOBAL_TENANT],
    )
    merged: dict[str, Any] = {}
    # 先铺全局，再用租户值覆盖
    for row in rows:
        if row["tenant_id"] == GLOBAL_TENANT:
            merged[row["key"]] = _unwrap(row["value"])
    for row in rows:
        if row["tenant_id"] == tenant_id and tenant_id != GLOBAL_TENANT:
            merged[row["key"]] = _unwrap(row["value"])
    return merged


async def get_settings(tenant_id: str = GLOBAL_TENANT) -> dict[str, Any]:
    """返回该租户生效的完整参数表（已合并默认值）。"""
    now = time.monotonic()
    cached = _cache.get(tenant_id)
    if cached and now - cached[0] < _CACHE_TTL:
        return cached[1]

    overrides = await _load_from_db(tenant_id)
    resolved: dict[str, Any] = {}
    for key in PARAM_SPECS:
        if key in overrides:
            try:
                resolved[key] = _coerce(key, overrides[key])
                continue
            except ValueError:
                logger.warning("参数 %s 的库内值非法（%r），回落到默认值", key, overrides[key])
        resolved[key] = default_value(key)

    _cache[tenant_id] = (now, resolved)
    return resolved


def invalidate(tenant_id: str | None = None) -> None:
    """清缓存。

    改全局值（tenant_id='*'）必须清**全部**缓存：全局值参与每个租户的
    合并结果，只清 '*' 自己的话，其他租户会继续用旧的合并值。
    """
    if tenant_id is None or tenant_id == GLOBAL_TENANT:
        _cache.clear()
    else:
        _cache.pop(tenant_id, None)


async def update_settings(
    tenant_id: str, changes: dict[str, Any], actor: str = "admin",
) -> dict[str, Any]:
    """写入覆盖值并记审计。返回更新后生效的完整参数表。"""
    unknown = set(changes) - set(PARAM_SPECS)
    if unknown:
        raise ValueError(f"未知参数：{', '.join(sorted(unknown))}")

    cleaned = {key: _coerce(key, value) for key, value in changes.items()}
    if not cleaned:
        return await get_settings(tenant_id)

    before = await _load_from_db(tenant_id)
    for key, value in cleaned.items():
        await db.execute(
            """
            INSERT INTO app_settings (tenant_id, key, value, updated_by)
            VALUES ($1, $2, $3::jsonb, $4)
            ON CONFLICT (tenant_id, key)
            DO UPDATE SET value = EXCLUDED.value, updated_at = now(),
                          updated_by = EXCLUDED.updated_by
            """,
            tenant_id, key, _json(value), actor,
        )
        await db.execute(
            """
            INSERT INTO settings_audit (tenant_id, key, old_value, new_value, changed_by)
            VALUES ($1, $2, $3::jsonb, $4::jsonb, $5)
            """,
            tenant_id, key,
            _json(before.get(key)) if key in before else None,
            _json(value), actor,
        )

    invalidate(tenant_id)
    logger.info("参数已更新：tenant=%s 变更=%s by=%s", tenant_id, cleaned, actor)
    return await get_settings(tenant_id)


async def reset_settings(tenant_id: str, keys: list[str] | None = None, actor: str = "admin") -> dict[str, Any]:
    """删除覆盖值，回落到 .env 默认。keys 为空则清空该租户全部覆盖。"""
    if keys:
        await db.execute(
            "DELETE FROM app_settings WHERE tenant_id = $1 AND key = ANY($2::text[])",
            tenant_id, keys,
        )
        await db.execute(
            "INSERT INTO settings_audit (tenant_id, key, new_value, changed_by) "
            "SELECT $1, unnest($2::text[]), NULL, $3",
            tenant_id, keys, actor,
        )
    else:
        await db.execute("DELETE FROM app_settings WHERE tenant_id = $1", tenant_id)
        await db.execute(
            "INSERT INTO settings_audit (tenant_id, key, new_value, changed_by) "
            "VALUES ($1, '*', NULL, $2)",
            tenant_id, actor,
        )
    invalidate(tenant_id)
    return await get_settings(tenant_id)


async def audit_log(tenant_id: str, limit: int = 20) -> list[dict]:
    rows = await db.fetch(
        "SELECT key, old_value, new_value, changed_by, changed_at FROM settings_audit "
        "WHERE tenant_id = $1 ORDER BY id DESC LIMIT $2",
        tenant_id, limit,
    )
    return [
        {
            "key": r["key"],
            "old_value": r["old_value"],
            "new_value": r["new_value"],
            "changed_by": r["changed_by"],
            "changed_at": r["changed_at"].isoformat(timespec="seconds"),
        }
        for r in rows
    ]


def _json(value: Any) -> Any:
    """给 jsonb 列准备值。

    注意：**不能**返回 json.dumps 后的字符串。
    asyncpg 对 `$n::jsonb` 传 str 时会把它当 JSON 字符串标量，
    存进去 jsonb_typeof(value) 是 'string' 而不是 'number'/'boolean'，
    结果是 SQL 侧比较（value > 0.5）失效、前端拿到带引号的 "0.35"。
    直接返回原生 Python 值，asyncpg 会按 JSON 编码，类型才正确。
    """
    return value


def describe(tenant_id: str, resolved: dict[str, Any]) -> list[dict]:
    """给前端用的参数清单：含默认值、生效值、是否被覆盖、取值范围。"""
    items = []
    for key, spec in PARAM_SPECS.items():
        base = default_value(key)
        effective = resolved.get(key, base)
        items.append({
            "key": key,
            "label": spec["label"],
            "help": spec["help"],
            "scope": spec["scope"],
            "kind": spec["kind"],
            "min": spec.get("min"),
            "max": spec.get("max"),
            "default": base,
            "value": effective,
            "overridden": effective != base,
        })
    return items
