"""独立 worker 进程。

启动多个进程即可并发消费 PostgreSQL 队列：
    python -m app.worker
    python -m app.worker   # 再开一个，安全抢任务

任务类型在 app/services/jobqueue.py 注册。
"""

from __future__ import annotations

import asyncio
import logging
import signal

from . import db
from .config import settings
from .services import embeddings, jobqueue, llm
from .services import evaluation, ingestion, memory

logger = logging.getLogger(__name__)

_running = True


def _stop(signum, frame) -> None:
    global _running
    logger.info("收到退出信号 %s，worker 将在当前任务后停止", signum)
    _running = False


async def handle_job(job: dict) -> None:
    job_type = job["job_type"]
    payload = dict(job["payload"])
    payload["worker_id"] = job.get("locked_by", "")

    if job_type == jobqueue.JOB_INGEST:
        await ingestion.process_ingest_job(payload)
    elif job_type == jobqueue.JOB_MEMORY_EXTRACT:
        await memory.process_memory_extract_job(payload)
    elif job_type == jobqueue.JOB_EVALUATE:
        batch = evaluation.Batch.model_validate(payload["batch"])
        if batch.tenant_id != job["tenant_id"]:
            raise ValueError("评测租户不匹配")
        report = await evaluation.run(batch)
        await db.execute(
            "UPDATE async_jobs SET payload = jsonb_set(payload, '{report}', $2::jsonb) WHERE id=$1",
            job["id"], report,
        )
    else:
        raise ValueError(f"未知任务类型: {job_type}")


async def run_worker() -> None:
    worker_id = jobqueue.default_worker_id()
    logging.basicConfig(
        level=logging.INFO,
        format=f"%(asctime)s %(levelname)s [worker:{worker_id}] %(message)s",
    )
    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    await db.init_db()
    await embeddings.init_embeddings()
    await llm.init_llm()
    logger.info("worker %s 启动，轮询间隔 %.2fs", worker_id, settings.worker_poll_interval)

    processed = 0
    try:
        while _running:
            job = await jobqueue.claim(worker_id)
            if job is None:
                await asyncio.sleep(settings.worker_poll_interval)
                continue
            try:
                await handle_job(job)
                await jobqueue.complete(str(job["id"]))
                processed += 1
                logger.info("任务 %s (%s) 完成", job["id"], job["job_type"])
            except Exception as exc:  # noqa: BLE001
                logger.exception("任务 %s (%s) 处理失败", job["id"], job["job_type"])
                will_retry = await jobqueue.fail(str(job["id"]), str(exc))
                logger.warning("任务 %s %s", job["id"], "将重试" if will_retry else "已失败（不再重试）")
    finally:
        await llm.close_llm()
        await embeddings.close_embeddings()
        await db.close_db()
        logger.info("worker %s 停止，共处理 %d 个任务", worker_id, processed)


if __name__ == "__main__":
    asyncio.run(run_worker())
