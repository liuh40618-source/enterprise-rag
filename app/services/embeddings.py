"""Ollama 本地 Embedding 客户端（bge-m3，1024 维）。"""

from __future__ import annotations

import logging

import httpx

from ..config import settings

logger = logging.getLogger(__name__)

_client: httpx.AsyncClient | None = None


async def init_embeddings() -> None:
    global _client
    if _client is None:
        # trust_env=False：Ollama 在本机，不能被系统代理劫持
        _client = httpx.AsyncClient(timeout=settings.embedding_timeout, trust_env=False)
        logger.info("Embedding 客户端已初始化：%s / %s", settings.ollama_base_url, settings.embedding_model)


async def close_embeddings() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


def _get_client() -> httpx.AsyncClient:
    if _client is None:
        raise RuntimeError("Embedding 客户端尚未初始化")
    return _client


async def embed_texts(texts: list[str]) -> list[list[float]]:
    """批量生成向量。Ollama /api/embed 支持一次传多条文本。"""
    if not texts:
        return []
    cleaned = [t if t.strip() else " " for t in texts]
    client = _get_client()
    url = f"{settings.ollama_base_url.rstrip('/')}/api/embed"

    try:
        resp = await client.post(
            url,
            json={"model": settings.embedding_model, "input": cleaned, "truncate": True},
        )
        resp.raise_for_status()
        data = resp.json()
        vectors = data.get("embeddings")
        if not vectors or len(vectors) != len(cleaned):
            raise ValueError(f"Ollama 返回向量数量异常：期望 {len(cleaned)}，实际 {len(vectors or [])}")
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        logger.warning("/api/embed 失败，尝试兼容接口 /api/embeddings: %s", exc)
        vectors = [await _embed_one(client, text) for text in cleaned]

    result: list[list[float]] = []
    for vec in vectors:
        if len(vec) != settings.embedding_dim:
            raise ValueError(
                f"向量维度不匹配：模型 {settings.embedding_model} 返回 {len(vec)} 维，"
                f"配置为 {settings.embedding_dim} 维。请检查 EMBEDDING_DIM 与数据库 vector(N)。"
            )
        result.append([float(x) for x in vec])
    return result


async def _embed_one(client: httpx.AsyncClient, text: str) -> list[float]:
    resp = await client.post(
        f"{settings.ollama_base_url.rstrip('/')}/api/embeddings",
        json={"model": settings.embedding_model, "prompt": text},
    )
    resp.raise_for_status()
    return resp.json()["embedding"]


async def embed_query(text: str) -> list[float]:
    vectors = await embed_texts([text])
    return vectors[0]
