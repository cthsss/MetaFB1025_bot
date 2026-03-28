from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from telegram import Update
    from telegram.ext import ContextTypes


class BasePlugin:
    """插件基类 - 所有功能模块继承此类，标准化生命周期"""

    name: str = ""
    description: str = ""

    def __init__(self) -> None:
        self._commands: list[dict] = []
        self.ctx: Any = None  # 运行时上下文

    async def init(self, ctx: Any) -> None:
        """初始化钩子 - ctx 包含 bot, event_bus, queue, llm, config"""
        self.ctx = ctx

    async def destroy(self) -> None:
        """销毁钩子"""
        pass

    def register_command(self, command: str, description: str, handler) -> None:
        self._commands.append({
            "command": command,
            "description": description,
            "handler": handler,
        })

    def get_commands(self) -> list[dict]:
        return self._commands

    async def handle_conversation_step(
        self, step: str, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> str | None:
        """处理对话步骤，返回下一步名称或 None 表示结束"""
        return None

    async def handle_callback(
        self, data: str, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """处理内联按钮回调"""
        pass
