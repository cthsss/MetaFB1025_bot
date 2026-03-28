from __future__ import annotations

from typing import Callable

from telegram import Update
from telegram.ext import ContextTypes

from core.plugin_manager import plugin_manager
from utils.logger import logger


class CallbackRouter:
    """回调路由器 - 按 callback_data 前缀分发到对应插件"""

    def __init__(self) -> None:
        self._routes: dict[str, str] = {}  # prefix -> plugin_name

    def register(self, prefix: str, plugin_name: str) -> None:
        self._routes[prefix] = plugin_name

    async def handle(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not query or not query.data:
            return

        data = query.data

        for prefix, plugin_name in self._routes.items():
            if data.startswith(prefix):
                plugin = plugin_manager.get(plugin_name)
                if plugin:
                    try:
                        await plugin.handle_callback(data, update, context)
                    except Exception as e:
                        logger.error(f"Callback error [{prefix}]: {e}")
                        await query.answer("处理失败，请重试")
                return

        # 未匹配到路由
        await query.answer("未知操作")


callback_router = CallbackRouter()
