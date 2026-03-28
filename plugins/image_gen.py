from __future__ import annotations

import asyncio
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from core.base_plugin import BasePlugin
from core.event_bus import event_bus
from services.image_service import image_service
from utils.logger import logger


class ImageGenPlugin(BasePlugin):
    """图片生成插件 - 通过 Telegram 交互调用 Gemini 生图，本地存储+编号"""

    name = "image-gen"
    description = "AI图片生成"

    def __init__(self) -> None:
        super().__init__()

    async def init(self, ctx: Any) -> None:
        await super().init(ctx)
        queue = ctx["queue"]
        queue.register_processor("image:generate", self._process_generate)

        event_bus.subscribe("image:request:generate", self._on_request)

        self.register_command("img", "生成图片", self.cmd_img)
        self.register_command("imglog", "查看图片生成记录", self.cmd_img_log)
        self.register_command("imgcount", "查看已生成图片数量", self.cmd_img_count)

    # ── 队列处理 ──

    async def _process_generate(self, data: dict) -> dict:
        """队列 worker 执行图片生成"""
        prompt = data["prompt"]
        user_id = data["user_id"]
        chat_id = data["chat_id"]
        metadata = data.get("metadata", {})

        record = await image_service.generate(
            prompt=prompt,
            user_id=user_id,
            metadata=metadata,
        )

        # 发布完成事件（带文件路径，用于 Telegram 回传）
        await event_bus.publish("image:generated", {
            "user_id": user_id,
            "chat_id": chat_id,
            "record_id": record.id,
            "file_path": record.file_path,
            "prompt": record.prompt,
        })

        return {
            "record_id": record.id,
            "file_path": record.file_path,
        }

    def _on_request(self, data: dict) -> None:
        self.ctx["queue"].add("image:generate", data, priority=5)

    # ── 命令 ──

    async def cmd_img(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """入口命令：/img 直接进入输入提示词状态"""
        await update.message.reply_text(
            "🎨 *AI 图片生成*\n\n"
            "请发送你的提示词（prompt），我会生成图片并保存到本地。\n\n"
            "💡 提示：描述越详细，效果越好！\n"
            "示例：_一只橘猫坐在赛博朋克风格的霓虹灯街道上_",
            parse_mode="Markdown",
        )
        await event_bus.publish("conversation:await", {
            "user_id": update.effective_user.id,
            "chat_id": update.effective_chat.id,
            "step": "image_input_prompt",
            "plugin": self.name,
        })

    async def cmd_img_log(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """查看最近的图片生成日志"""
        log_path = image_service.get_log_path()
        try:
            with open(log_path, "r", encoding="utf-8") as f:
                content = f.read()

            # 取最后 3 条记录（按 --- 分割）
            sections = content.split("---")
            # 过滤空白
            sections = [s.strip() for s in sections if s.strip() and not s.strip().startswith("# Image")]
            recent = sections[-5:] if len(sections) > 5 else sections

            if not recent:
                await update.message.reply_text("📭 暂无图片生成记录。使用 /img 开始生成。")
                return

            text = "📋 *最近图片生成记录*\n\n" + "\n---\n".join(recent)
            # Telegram 消息限制 4096 字符
            if len(text) > 4000:
                text = text[:4000] + "\n\n... 更多请查看 image_log.md"

            await update.message.reply_text(text, parse_mode="Markdown")
        except FileNotFoundError:
            await update.message.reply_text("📭 暂无记录。")

    async def cmd_img_count(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        count = image_service.get_record_count()
        await update.message.reply_text(f"🖼️ 已生成图片总数: *{count}*", parse_mode="Markdown")

    # ── 对话步骤 ──

    async def handle_conversation_step(
        self, step: str, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> str | None:
        uid = update.effective_user.id
        text = update.message.text

        if step == "image_input_prompt":
            await update.message.reply_text(
                f"⏳ 正在生成图片...\n提示词: _{text}_\n\n请稍等，大约需要 10-30 秒。",
                parse_mode="Markdown",
            )
            await event_bus.publish("image:request:generate", {
                "user_id": uid,
                "chat_id": update.effective_chat.id,
                "prompt": text,
                "metadata": {"source": "telegram_cmd"},
            })
            return None  # 结束对话流，结果通过事件回调推送

        return None

    async def handle_callback(
        self, data: str, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        pass  # 预留：后续可加 "重新生成" / "变体" 等按钮
