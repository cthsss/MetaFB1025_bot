from __future__ import annotations

from typing import Any

from core.base_plugin import BasePlugin
from core.event_bus import event_bus
from utils.logger import logger


class PluginManager:
    """插件管理器 - 统一注册、初始化、销毁"""

    def __init__(self) -> None:
        self._plugins: dict[str, BasePlugin] = {}
        self._order: list[str] = []

    def register(self, plugin: BasePlugin) -> "PluginManager":
        if plugin.name in self._plugins:
            logger.warning(f"Plugin '{plugin.name}' already registered, skipping")
            return self
        self._plugins[plugin.name] = plugin
        self._order.append(plugin.name)
        logger.info(f"Plugin registered: {plugin.name}")
        return self

    async def init_all(self, ctx: Any) -> None:
        for name in self._order:
            plugin = self._plugins[name]
            try:
                await plugin.init(ctx)
                logger.info(f"Plugin initialized: {name}")
                await event_bus.publish("plugin:initialized", {"name": name})
            except Exception as e:
                logger.error(f"Plugin init failed: {name} - {e}")
                await event_bus.publish("plugin:error", {"name": name, "error": str(e)})

    async def shutdown_all(self) -> None:
        for name in reversed(self._order):
            try:
                await self._plugins[name].destroy()
                logger.info(f"Plugin destroyed: {name}")
            except Exception as e:
                logger.error(f"Plugin destroy failed: {name} - {e}")

    def get(self, name: str) -> BasePlugin | None:
        return self._plugins.get(name)

    def list_names(self) -> list[str]:
        return list(self._order)

    def all_plugins(self) -> list[BasePlugin]:
        return [self._plugins[n] for n in self._order]


plugin_manager = PluginManager()
