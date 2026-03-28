from __future__ import annotations

import time
from typing import Any

from telegram import Update
from telegram.ext import ContextTypes

from core.event_bus import event_bus
from core.plugin_manager import plugin_manager
from utils.logger import logger

TIMEOUT = 5 * 60  # 5 分钟超时


class ConversationState:
    __slots__ = ("step", "plugin", "chat_id", "expires_at")

    def __init__(self, step: str, plugin: str, chat_id: int) -> None:
        self.step = step
        self.plugin = plugin
        self.chat_id = chat_id
        self.expires_at = time.time() + TIMEOUT


class ConversationManager:
    """对话状态管理器 - 跟踪多步对话流"""

    def __init__(self) -> None:
        self._states: dict[int, ConversationState] = {}

    def init(self) -> None:
        event_bus.subscribe("conversation:await", self._on_await)

    def _on_await(self, data: dict) -> None:
        uid = data["user_id"]
        self._states[uid] = ConversationState(
            step=data["step"],
            plugin=data["plugin"],
            chat_id=data["chat_id"],
        )
        logger.debug(f"Conversation await: user={uid} step={data['step']} plugin={data['plugin']}")

    async def handle_message(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> bool:
        """尝试处理消息，返回 True 表示已处理"""
        uid = update.effective_user.id
        state = self._states.get(uid)
        if not state:
            return False

        if time.time() > state.expires_at:
            del self._states[uid]
            return False

        plugin = plugin_manager.get(state.plugin)
        if not plugin:
            del self._states[uid]
            return False

        try:
            next_step = await plugin.handle_conversation_step(state.step, update, context)
            if next_step:
                state.step = next_step
                state.expires_at = time.time() + TIMEOUT
            else:
                del self._states[uid]
            return True
        except Exception as e:
            logger.error(f"Conversation step error: {e}")
            self._states.pop(uid, None)
            return False

    def cancel(self, user_id: int) -> None:
        self._states.pop(user_id, None)

    def is_active(self, user_id: int) -> bool:
        return user_id in self._states


conversation_manager = ConversationManager()
