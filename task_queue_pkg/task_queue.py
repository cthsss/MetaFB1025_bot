from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Coroutine

from core.event_bus import event_bus
from utils.logger import logger


class TaskStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass
class Task:
    id: str
    type: str
    data: Any
    priority: int = 0
    retries: int = 0
    status: TaskStatus = TaskStatus.PENDING
    created_at: float = field(default_factory=time.time)
    result: Any = None
    error: str | None = None


class TaskQueue:
    """
    异步任务队列 - 基于 asyncio
    支持：优先级排序、失败重试、并发控制、处理器注册
    """

    def __init__(
        self,
        concurrency: int = 3,
        retry_times: int = 3,
        retry_delay: float = 5.0,
    ) -> None:
        self.concurrency = concurrency
        self.retry_times = retry_times
        self.retry_delay = retry_delay

        self._tasks: dict[str, Task] = {}
        self._processors: dict[str, Callable] = {}
        self._queue: asyncio.PriorityQueue = asyncio.PriorityQueue()
        self._workers: list[asyncio.Task] = []
        self._running = False

    def register_processor(self, task_type: str, processor: Callable) -> None:
        self._processors[task_type] = processor
        logger.info(f"TaskQueue: processor registered for '{task_type}'")

    async def start(self) -> None:
        """启动 worker 协程池"""
        if self._running:
            return
        self._running = True
        for i in range(self.concurrency):
            worker = asyncio.create_task(self._worker(f"worker-{i}"))
            self._workers.append(worker)
        logger.info(f"TaskQueue started with {self.concurrency} workers")

    async def stop(self) -> None:
        """优雅停止"""
        self._running = False
        for w in self._workers:
            w.cancel()
        await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()
        logger.info("TaskQueue stopped")

    def add(self, task_type: str, data: Any, priority: int = 0) -> str:
        task_id = uuid.uuid4().hex[:12]
        task = Task(id=task_id, type=task_type, data=data, priority=priority)
        self._tasks[task_id] = task
        # PriorityQueue: 越小越优先，所以取负
        self._queue.put_nowait((-priority, task.created_at, task_id))
        logger.debug(f"TaskQueue: added {task_id} type='{task_type}'")
        asyncio.ensure_future(event_bus.publish("queue:task:added", {"id": task_id, "type": task_type}))
        return task_id

    def get_task(self, task_id: str) -> Task | None:
        return self._tasks.get(task_id)

    def stats(self) -> dict[str, int]:
        counts = {"pending": 0, "running": 0, "completed": 0, "failed": 0}
        for t in self._tasks.values():
            counts[t.status.value] = counts.get(t.status.value, 0) + 1
        counts["total"] = len(self._tasks)
        return counts

    async def _worker(self, name: str) -> None:
        while self._running:
            try:
                priority, ts, task_id = await asyncio.wait_for(
                    self._queue.get(), timeout=1.0
                )
            except (asyncio.TimeoutError, asyncio.CancelledError):
                continue

            task = self._tasks.get(task_id)
            if not task or task.status not in (TaskStatus.PENDING,):
                continue

            processor = self._processors.get(task.type)
            if not processor:
                task.status = TaskStatus.FAILED
                task.error = f"No processor for type '{task.type}'"
                await event_bus.publish("queue:task:failed", {"id": task.id, "error": task.error})
                continue

            task.status = TaskStatus.RUNNING
            try:
                task.result = await processor(task.data)
                task.status = TaskStatus.COMPLETED
                await event_bus.publish(
                    "queue:task:completed",
                    {"id": task.id, "type": task.type, "result": task.result},
                )
            except Exception as e:
                # 不可重试的错误（如内容审核拒绝）直接失败
                from services.image_service import ContentRefusedError
                if isinstance(e, ContentRefusedError):
                    task.status = TaskStatus.FAILED
                    task.error = str(e)
                    logger.warning(f"Task {task.id} refused (no retry): {e}")
                    await event_bus.publish("queue:task:failed", {
                        "id": task.id, "type": task.type, "error": str(e), "data": task.data,
                    })
                    continue

                task.retries += 1
                if task.retries <= self.retry_times:
                    logger.warning(f"Task {task.id} failed, retry {task.retries}/{self.retry_times}")
                    task.status = TaskStatus.PENDING
                    await asyncio.sleep(self.retry_delay)
                    self._queue.put_nowait((-task.priority, task.created_at, task.id))
                else:
                    task.status = TaskStatus.FAILED
                    task.error = str(e)
                    logger.error(f"Task {task.id} permanently failed: {e}")
                    await event_bus.publish("queue:task:failed", {
                        "id": task.id, "type": task.type, "error": str(e), "data": task.data,
                    })

    def cleanup(self, older_than: float = 3600) -> int:
        """清理已完成/失败的旧任务"""
        cutoff = time.time() - older_than
        to_delete = [
            tid
            for tid, t in self._tasks.items()
            if t.status in (TaskStatus.COMPLETED, TaskStatus.FAILED) and t.created_at < cutoff
        ]
        for tid in to_delete:
            del self._tasks[tid]
        return len(to_delete)
