from __future__ import annotations

import asyncio
import time
from collections import defaultdict
from typing import Any, Callable, Coroutine

from utils.logger import logger


class EventBus:
    """全局事件总线 - 解耦模块间通信，支持同步/异步处理器"""

    def __init__(self) -> None:
        self._handlers: dict[str, list[Callable]] = defaultdict(list)
        self._history: list[dict] = []

    def subscribe(self, event: str, handler: Callable) -> None:
        self._handlers[event].append(handler)

    def unsubscribe(self, event: str, handler: Callable) -> None:
        if handler in self._handlers[event]:
            self._handlers[event].remove(handler)

    async def publish(self, event: str, data: Any = None) -> None:
        logger.debug(f"EventBus: {event}")
        self._history.append({"event": event, "ts": time.time()})
        if len(self._history) > 500:
            self._history = self._history[-500:]

        for handler in self._handlers.get(event, []):
            try:
                result = handler(data)
                if asyncio.iscoroutine(result):
                    await result
            except Exception as e:
                logger.error(f"EventBus handler error on '{event}': {e}")

    def history(self, limit: int = 50) -> list[dict]:
        return self._history[-limit:]


# 单例
event_bus = EventBus()
