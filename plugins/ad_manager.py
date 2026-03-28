from __future__ import annotations

import time
import random
import string
from datetime import datetime
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from core.base_plugin import BasePlugin
from core.event_bus import event_bus
from utils.logger import logger


def _gen_ad_id() -> str:
    suffix = "".join(random.choices(string.ascii_lowercase + string.digits, k=6))
    return f"ad_{int(time.time())}_{suffix}"


class AdManagerPlugin(BasePlugin):
    """广告管理插件 - 创建/查看/停止广告"""

    name = "ad-manager"
    description = "广告投放管理"

    def __init__(self) -> None:
        super().__init__()
        self._ads: dict[str, dict] = {}
        self._pending: dict[int, dict] = {}  # userId -> 创建中的广告

    async def init(self, ctx: Any) -> None:
        await super().init(ctx)
        queue = ctx["queue"]

        queue.register_processor("ad:create", self._process_create)
        queue.register_processor("ad:update", self._process_update)
        queue.register_processor("ad:stop", self._process_stop)

        event_bus.subscribe("ad:request:create", self._on_request_create)
        event_bus.subscribe("ad:request:stop", self._on_request_stop)

        self.register_command("newad", "创建新广告计划", self.cmd_new_ad)
        self.register_command("ads", "查看所有广告", self.cmd_list_ads)
        self.register_command("stopad", "停止广告", self.cmd_stop_ad)

    # ── 队列处理器 ──

    async def _process_create(self, data: dict) -> dict:
        ad_id = _gen_ad_id()
        ad = {
            "id": ad_id,
            "user_id": data["user_id"],
            "name": data.get("name", "未命名广告"),
            "budget": data.get("budget", 0),
            "target": data.get("target", {}),
            "material": data.get("material"),
            "status": "active",
            "metrics": {"impressions": 0, "clicks": 0, "cost": 0},
            "created_at": datetime.now().isoformat(),
        }
        self._ads[ad_id] = ad
        logger.info(f"Ad created: {ad_id} by user {data['user_id']}")
        await event_bus.publish("ad:created", ad)
        return ad

    async def _process_update(self, data: dict) -> dict:
        ad = self._ads.get(data["ad_id"])
        if not ad:
            raise ValueError(f"Ad {data['ad_id']} not found")
        ad.update(data.get("updates", {}))
        ad["updated_at"] = datetime.now().isoformat()
        await event_bus.publish("ad:updated", ad)
        return ad

    async def _process_stop(self, data: dict) -> dict:
        ad = self._ads.get(data["ad_id"])
        if not ad:
            raise ValueError(f"Ad {data['ad_id']} not found")
        ad["status"] = "stopped"
        ad["stopped_at"] = datetime.now().isoformat()
        await event_bus.publish("ad:stopped", ad)
        return ad

    # ── 事件监听 ──

    def _on_request_create(self, data: dict) -> None:
        self.ctx["queue"].add("ad:create", data, priority=5)

    def _on_request_stop(self, data: dict) -> None:
        self.ctx["queue"].add("ad:stop", data, priority=8)

    # ── Telegram 命令 ──

    async def cmd_new_ad(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await update.message.reply_text("📋 开始创建广告计划！\n请发送广告名称：")
        await event_bus.publish("conversation:await", {
            "user_id": update.effective_user.id,
            "chat_id": update.effective_chat.id,
            "step": "ad_create_name",
            "plugin": self.name,
        })

    async def cmd_list_ads(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = update.effective_user.id
        user_ads = [a for a in self._ads.values() if a["user_id"] == uid]

        if not user_ads:
            await update.message.reply_text("📭 暂无广告计划。使用 /newad 创建。")
            return

        lines = []
        for a in user_ads:
            icon = "🟢" if a["status"] == "active" else "🔴"
            m = a["metrics"]
            lines.append(
                f"{icon} *{a['name']}*\n"
                f"   ID: `{a['id']}`\n"
                f"   预算: {a['budget']} | 展示: {m['impressions']} | 点击: {m['clicks']}"
            )

        await update.message.reply_text(
            f"📊 *你的广告计划*\n\n" + "\n\n".join(lines),
            parse_mode="Markdown",
        )

    async def cmd_stop_ad(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = update.effective_user.id
        active = [a for a in self._ads.values() if a["user_id"] == uid and a["status"] == "active"]

        if not active:
            await update.message.reply_text("没有正在运行的广告。")
            return

        keyboard = [
            [InlineKeyboardButton(f"🔴 {a['name']}", callback_data=f"stop_ad:{a['id']}")]
            for a in active
        ]
        await update.message.reply_text(
            "选择要停止的广告：",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )

    # ── 对话步骤 ──

    async def handle_conversation_step(
        self, step: str, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> str | None:
        uid = update.effective_user.id
        text = update.message.text

        if step == "ad_create_name":
            self._pending[uid] = {"name": text, "user_id": uid}
            await update.message.reply_text("💰 请输入预算金额（数字）：")
            return "ad_create_budget"

        if step == "ad_create_budget":
            try:
                self._pending[uid]["budget"] = float(text)
            except ValueError:
                self._pending[uid]["budget"] = 0
            await update.message.reply_text("🎯 请描述目标受众（如：25-35岁，互联网从业者）：")
            return "ad_create_target"

        if step == "ad_create_target":
            pending = self._pending.pop(uid, {})
            pending["target"] = {"description": text}
            await event_bus.publish("ad:request:create", pending)
            await update.message.reply_text(
                f"✅ 广告 *{pending.get('name', '')}* 已提交创建！\n"
                f"预算: {pending.get('budget', 0)}\n"
                f"受众: {text}\n\n系统正在处理...",
                parse_mode="Markdown",
            )
            return None

        return None

    # ── 回调 ──

    async def handle_callback(
        self, data: str, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if data.startswith("stop_ad:"):
            ad_id = data.split(":", 1)[1]
            await event_bus.publish("ad:request:stop", {"ad_id": ad_id})
            await update.callback_query.answer("正在停止广告...")
            await update.callback_query.message.reply_text(f"⏹️ 广告 `{ad_id}` 已发送停止请求", parse_mode="Markdown")

    # ── 公共查询 ──

    def get_user_ads(self, user_id: int) -> list[dict]:
        return [a for a in self._ads.values() if a["user_id"] == user_id]
