"""素材包生成插件 - 一次性生成 视频/图片素材 + 标题素材 + 内容文本素材，
打包在一个对话中发送给用户。

流程：
  /pack -> 选择素材类型（视频/图片） -> 输入描述 -> 并行生成三项 -> 合并发送

场景：自动化工作流可通过事件 ``content_pack:request:generate`` 触发，
也可由用户通过 /pack 命令手动触发。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from core.base_plugin import BasePlugin
from core.event_bus import event_bus
from services.image_service import image_service
from services.llm_service import llm_service
from utils.logger import logger


class ContentPackPlugin(BasePlugin):
    """素材包生成 - 视频/图片 + 标题 + 文案一键生成"""

    name = "content-pack"
    description = "一键生成素材包（视频/图片+标题+文案）"

    def __init__(self) -> None:
        super().__init__()
        # user_id -> { 收集中的结果 }
        self._pending: dict[int, dict] = {}
        # user_id -> "video" | "image"  用户选择的媒体类型
        self._media_choice: dict[int, str] = {}
        # task_id -> user_id  用于失败时找到对应用户
        self._task_user_map: dict[str, int] = {}

    async def init(self, ctx: Any) -> None:
        await super().init(ctx)
        queue = ctx["queue"]
        queue.register_processor("pack:generate_media", self._process_media)
        queue.register_processor("pack:generate_title", self._process_title)
        queue.register_processor("pack:generate_copy", self._process_copy)

        event_bus.subscribe("content_pack:request:generate", self._on_request)
        event_bus.subscribe("queue:task:failed", self._on_task_failed)

        self.register_command("pack", "一键生成素材包（视频/图片+标题+文案）", self.cmd_pack)

    # ── 命令入口 ──

    async def cmd_pack(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        keyboard = [
            [
                InlineKeyboardButton("🖼️ 图片素材", callback_data="pack:media:image"),
                InlineKeyboardButton("🎬 视频素材", callback_data="pack:media:video"),
            ],
        ]
        await update.message.reply_text(
            "📦 *素材包生成*\n\n"
            "请选择要生成的媒体素材类型：",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )

    # ── 回调：选择媒体类型 ──

    async def handle_callback(
        self, data: str, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not data.startswith("pack:media:"):
            return

        media_type = data.split(":", 2)[2]  # "image" or "video"
        uid = update.effective_user.id
        chat_id = update.effective_chat.id

        self._media_choice[uid] = media_type
        type_label = "🎬 视频" if media_type == "video" else "🖼️ 图片"

        await update.callback_query.answer()
        await update.callback_query.message.reply_text(
            f"已选择：{type_label} 素材\n\n"
            f"请描述你的产品/服务，我将一次性为你生成：\n"
            f"{type_label} 素材\n"
            f"🏷️ 广告标题（5条）\n"
            f"📝 广告文案（3条）\n\n"
            f"请发送描述：",
        )
        await event_bus.publish("conversation:await", {
            "user_id": uid,
            "chat_id": chat_id,
            "step": "pack_input_desc",
            "plugin": self.name,
        })

    # ── 对话步骤 ──

    async def handle_conversation_step(
        self, step: str, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> str | None:
        if step != "pack_input_desc":
            return None

        uid = update.effective_user.id
        chat_id = update.effective_chat.id
        desc = update.message.text

        # 判断媒体类型：优先用户选择 > AI识别描述中的关键词 > 默认图片
        media_type = self._media_choice.pop(uid, None)
        if not media_type:
            media_type = self._detect_media_type(desc)

        type_label = "🎬 视频" if media_type == "video" else "🖼️ 图片"

        await update.message.reply_text(
            f"⏳ 正在为你生成素材包，请稍候...\n"
            f"{type_label} 素材生成中...\n"
            f"🏷️ 标题生成中...\n"
            f"📝 文案生成中..."
        )

        self._dispatch_pack(uid, chat_id, desc, media_type)
        return None

    @staticmethod
    def _detect_media_type(desc: str) -> str:
        """从描述文本中检测用户想要的媒体类型，默认图片"""
        video_keywords = (
            "视频", "动画", "动态", "video", "clip", "motion",
            "短片", "影片", "录像", "vlog", "抖音", "reels",
        )
        text_lower = desc.lower()
        for kw in video_keywords:
            if kw in text_lower:
                return "video"
        return "image"

    # ── 外部事件触发入口（供自动化工作流调用） ──

    def _on_request(self, data: dict) -> None:
        uid = data["user_id"]
        chat_id = data["chat_id"]
        desc = data["description"]
        media_type = data.get("media_type", "image")
        self._dispatch_pack(uid, chat_id, desc, media_type)

    # ── 分发三个子任务到队列 ──

    def _dispatch_pack(self, user_id: int, chat_id: int, description: str, media_type: str) -> None:
        """同时提交媒体、标题、文案三个生成任务"""
        self._pending[user_id] = {
            "chat_id": chat_id,
            "description": description,
            "media_type": media_type,
            "media": None,
            "title": None,
            "copy": None,
            "failed": [],  # 记录失败的部分
            "ts": time.time(),
        }

        base = {
            "user_id": user_id,
            "chat_id": chat_id,
            "description": description,
            "media_type": media_type,
        }
        q = self.ctx["queue"]
        t1 = q.add("pack:generate_media", {**base}, priority=5)
        t2 = q.add("pack:generate_title", {**base}, priority=4)
        t3 = q.add("pack:generate_copy", {**base}, priority=4)

        # 记录 task_id -> user_id 映射
        self._task_user_map[t1] = user_id
        self._task_user_map[t2] = user_id
        self._task_user_map[t3] = user_id

    # ── 队列处理函数 ──

    async def _process_media(self, data: dict) -> dict:
        uid = data["user_id"]
        desc = data["description"]
        media_type = data.get("media_type", "image")

        if media_type == "video":
            prompt = (
                f"根据以下产品描述生成一段高质量广告短视频：{desc}\n"
                f"要求：专业、有冲击力、适合社交媒体广告投放"
            )
            record = await image_service.generate_video(
                prompt=prompt,
                user_id=uid,
                metadata={"source": "content_pack"},
            )
        else:
            prompt = (
                f"根据以下产品描述生成一张高质量广告图片：{desc}\n"
                f"要求：专业、高端、适合社交媒体广告投放"
            )
            record = await image_service.generate(
                prompt=prompt,
                user_id=uid,
                metadata={"source": "content_pack"},
            )

        result = {
            "record_id": record.id,
            "file_path": record.file_path,
            "prompt": record.prompt,
            "media_type": record.media_type,
        }
        await self._collect_result(uid, "media", result)
        return result

    async def _process_title(self, data: dict) -> dict:
        desc = data["description"]
        uid = data["user_id"]
        prompt = (
            f"你是一个标题优化专家。为以下内容生成5个吸引眼球的广告标题：\n"
            f"内容描述：{desc}\n"
            f"要求：简短、有冲击力、引发好奇心。每行一个标题。"
        )
        result = await llm_service.chat(prompt, desc)
        await self._collect_result(uid, "title", result)
        return {"title": result}

    async def _process_copy(self, data: dict) -> dict:
        desc = data["description"]
        uid = data["user_id"]
        prompt = (
            f"你是一个专业的广告文案写手。根据以下信息生成3条广告文案：\n"
            f"产品/服务描述：{desc}\n"
            f"要求：简洁有力、有吸引力、适合社交媒体投放。每条文案不超过100字。"
        )
        result = await llm_service.chat(prompt, desc)
        await self._collect_result(uid, "copy", result)
        return {"copy": result}

    # ── 结果收集 & 合并发送 ──

    async def _on_task_failed(self, data: dict) -> None:
        """监听任务失败事件，标记素材包中对应部分失败"""
        task_id = data.get("id", "")
        user_id = self._task_user_map.pop(task_id, None)
        if user_id is None:
            return  # 不是素材包的任务

        pending = self._pending.get(user_id)
        if not pending:
            return

        task_type = data.get("type", "")
        part_map = {
            "pack:generate_media": "media",
            "pack:generate_title": "title",
            "pack:generate_copy": "copy",
        }
        part = part_map.get(task_type)
        if not part:
            return

        # 标记该部分为失败
        pending["failed"].append(part)
        pending[part] = "__FAILED__"

        logger.info(f"ContentPack: part '{part}' failed for user {user_id}")

        # 检查是否所有部分都已完成或失败
        await self._check_and_send(user_id)

    async def _collect_result(self, user_id: int, part: str, result: Any) -> None:
        pending = self._pending.get(user_id)
        if not pending:
            logger.warning(f"ContentPack: no pending for user {user_id}, part={part}")
            return

        pending[part] = result

        await self._check_and_send(user_id)

    async def _check_and_send(self, user_id: int) -> None:
        """检查三部分是否全部有结果（成功或失败），然后发送"""
        pending = self._pending.get(user_id)
        if not pending:
            return

        # 三部分都有结果了（成功的有数据，失败的是 "__FAILED__"）
        if pending["media"] is None or pending["title"] is None or pending["copy"] is None:
            return  # 还有部分没完成

        failed_parts = pending.get("failed", [])

        if len(failed_parts) == 3:
            # 全部失败
            chat_id = pending["chat_id"]
            await event_bus.publish("content_pack:all_failed", {
                "user_id": user_id,
                "chat_id": chat_id,
            })
        else:
            # 至少有部分成功，发送成功的部分 + 失败提示
            await self._send_pack(user_id, pending)

        self._pending.pop(user_id, None)

    async def _send_pack(self, user_id: int, pack: dict) -> None:
        """素材完成（可能部分失败），打包发送到同一个对话"""
        failed_parts = pack.get("failed", [])

        await event_bus.publish("content_pack:completed", {
            "user_id": user_id,
            "chat_id": pack["chat_id"],
            "description": pack["description"],
            "media_type": pack["media_type"],
            "media": pack["media"] if "media" not in failed_parts else None,
            "title": pack["title"] if "title" not in failed_parts else None,
            "copy": pack["copy"] if "copy" not in failed_parts else None,
            "failed_parts": failed_parts,
        })
