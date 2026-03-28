from __future__ import annotations

from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from core.base_plugin import BasePlugin
from core.event_bus import event_bus
from services.llm_service import llm_service
from utils.logger import logger


class MaterialGenPlugin(BasePlugin):
    """素材生成插件 - 基于 LLM 生成广告文案/标题/受众分析"""

    name = "material-gen"
    description = "广告素材AI生成"

    def __init__(self) -> None:
        super().__init__()
        self._pending_type: dict[int, str] = {}  # userId -> gen type

    async def init(self, ctx: Any) -> None:
        await super().init(ctx)
        queue = ctx["queue"]
        queue.register_processor("material:generate", self._process_generate)

        event_bus.subscribe("material:request:generate", self._on_request)

        self.register_command("gen", "生成广告素材", self.cmd_gen)
        self.register_command("copywrite", "生成广告文案", self.cmd_copywrite)

    # ── 队列处理 ──

    async def _process_generate(self, data: dict) -> dict:
        gen_type = data.get("type", "copy")
        desc = data.get("description", "")
        audience = data.get("audience", "通用")

        prompts = {
            "copy": (
                f"你是一个专业的广告文案写手。根据以下信息生成3条广告文案：\n"
                f"产品/服务描述：{desc}\n目标受众：{audience}\n"
                f"要求：简洁有力、有吸引力、适合社交媒体投放。每条文案不超过100字。"
            ),
            "title": (
                f"你是一个标题优化专家。为以下内容生成5个吸引眼球的广告标题：\n"
                f"内容描述：{desc}\n要求：简短、有冲击力、引发好奇心。"
            ),
            "audience_analysis": (
                f"你是一个受众分析专家。分析以下产品的最佳目标受众：\n"
                f"产品描述：{desc}\n"
                f"请给出：年龄段、兴趣标签、投放平台建议、投放时段建议。"
            ),
        }

        prompt = prompts.get(gen_type, prompts["copy"])
        result = await llm_service.chat(prompt, desc)
        await event_bus.publish("material:generated", {
            "user_id": data["user_id"],
            "type": gen_type,
            "result": result,
        })
        return {"type": gen_type, "result": result}

    def _on_request(self, data: dict) -> None:
        self.ctx["queue"].add("material:generate", data, priority=3)

    # ── 命令 ──

    async def cmd_gen(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        keyboard = [
            [InlineKeyboardButton("📝 广告文案", callback_data="gen:copy")],
            [InlineKeyboardButton("🏷️ 标题优化", callback_data="gen:title")],
            [InlineKeyboardButton("👥 受众分析", callback_data="gen:audience_analysis")],
        ]
        await update.message.reply_text(
            "选择要生成的素材类型：",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )

    async def cmd_copywrite(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await update.message.reply_text("📝 请描述你的产品/服务，我来生成广告文案：")
        await event_bus.publish("conversation:await", {
            "user_id": update.effective_user.id,
            "chat_id": update.effective_chat.id,
            "step": "material_copy_desc",
            "plugin": self.name,
        })

    # ── 对话步骤 ──

    async def handle_conversation_step(
        self, step: str, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> str | None:
        uid = update.effective_user.id
        text = update.message.text

        if step in ("material_copy_desc", "material_gen_desc"):
            gen_type = (
                "copy" if step == "material_copy_desc"
                else self._pending_type.get(uid, "copy")
            )
            await update.message.reply_text("⏳ 正在生成中...")
            await event_bus.publish("material:request:generate", {
                "user_id": uid,
                "type": gen_type,
                "description": text,
            })
            return None

        return None

    # ── 回调 ──

    async def handle_callback(
        self, data: str, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not data.startswith("gen:"):
            return

        gen_type = data.split(":", 1)[1]
        uid = update.effective_user.id
        type_names = {"copy": "广告文案", "title": "标题优化", "audience_analysis": "受众分析"}

        self._pending_type[uid] = gen_type
        await update.callback_query.answer()
        await update.callback_query.message.reply_text(
            f"请描述你的产品/服务（用于{type_names.get(gen_type, '生成')}）："
        )
        await event_bus.publish("conversation:await", {
            "user_id": uid,
            "chat_id": update.effective_chat.id,
            "step": "material_gen_desc",
            "plugin": self.name,
        })
