"""
广告自动投放 AI Agent Bot
入口文件 - 组装所有模块并启动
"""
from __future__ import annotations

import asyncio

from telegram import BotCommand, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    filters,
)

from config import config
from utils.logger import logger
from core.event_bus import event_bus
from core.plugin_manager import plugin_manager
from task_queue_pkg.task_queue import TaskQueue
from services.llm_service import llm_service
from handlers.conversation_manager import conversation_manager
from handlers.callback_router import callback_router

# ── 插件导入 ──
from plugins.ad_manager import AdManagerPlugin
from plugins.material_gen import MaterialGenPlugin
from plugins.auto_flow import AutoFlowPlugin
from plugins.image_gen import ImageGenPlugin
from plugins.content_pack import ContentPackPlugin
from services.image_service import image_service

# ── 全局引用 ──
queue: TaskQueue | None = None
cleanup_task: asyncio.Task | None = None


async def post_init(application: Application) -> None:
    """Application 初始化后回调 - 注册插件、启动队列"""
    global queue, cleanup_task

    logger.info("=== AdBot Agent Starting ===")

    # 1. 任务队列
    queue = TaskQueue(
        concurrency=config.AD_MAX_CONCURRENT,
        retry_times=config.AD_RETRY_TIMES,
        retry_delay=config.AD_RETRY_DELAY,
    )

    # 2. 插件上下文
    ctx = {
        "app": application,
        "event_bus": event_bus,
        "queue": queue,
        "llm": llm_service,
        "config": config,
    }

    # 3. 注册插件
    plugin_manager.register(AdManagerPlugin())
    plugin_manager.register(MaterialGenPlugin())
    plugin_manager.register(AutoFlowPlugin())
    plugin_manager.register(ImageGenPlugin())
    plugin_manager.register(ContentPackPlugin())

    # 4. 初始化
    await plugin_manager.init_all(ctx)
    conversation_manager.init()

    # 5. 注册回调路由
    callback_router.register("gen:", "material-gen")
    callback_router.register("stop_ad:", "ad-manager")
    callback_router.register("run_flow:", "auto-flow")
    callback_router.register("pack:", "content-pack")

    # 6. 设置事件响应器
    _setup_event_responders(application)

    # 7. 注册命令列表
    await _set_bot_commands(application)

    # 8. 启动队列
    await queue.start()

    # 9. 定期清理
    cleanup_task = asyncio.create_task(_periodic_cleanup())

    logger.info("=== AdBot Agent Ready ===")


async def post_shutdown(application: Application) -> None:
    """Application 关闭后回调"""
    global cleanup_task

    logger.info("Shutting down...")
    if cleanup_task:
        cleanup_task.cancel()
    await plugin_manager.shutdown_all()
    if queue:
        await queue.stop()
    await llm_service.close()
    await image_service.close()
    logger.info("Shutdown complete")


# ── 消息管道：对话流 -> AI Agent ──

async def handle_message(update: Update, context) -> None:
    if not update.message or not update.message.text:
        return

    # 1. 尝试对话流
    handled = await conversation_manager.handle_message(update, context)
    if handled:
        return

    # 2. AI Agent
    await agent_handle(update, context)


async def agent_handle(update: Update, context) -> None:
    uid = update.effective_user.id
    chat_id = update.effective_chat.id
    text = update.message.text

    try:
        intent = await llm_service.detect_intent(text)
        logger.info(f"Intent: {intent.get('intent')} ({intent.get('confidence')}) user={uid}")

        intent_name = intent.get("intent", "chat")

        if intent_name == "create_ad":
            await event_bus.publish("conversation:await", {
                "user_id": uid, "chat_id": chat_id,
                "step": "ad_create_name", "plugin": "ad-manager",
            })
            await update.message.reply_text("好的，开始创建广告！\n📋 请发送广告名称：")

        elif intent_name == "generate_image":
            await event_bus.publish("conversation:await", {
                "user_id": uid, "chat_id": chat_id,
                "step": "image_input_prompt", "plugin": "image-gen",
            })
            await update.message.reply_text("🎨 好的，请发送图片描述（提示词），我来生成：")

        elif intent_name == "generate_pack":
            # 通过 /pack 命令的按钮流程让用户选择媒体类型
            pack_plugin = plugin_manager.get("content-pack")
            if pack_plugin:
                await pack_plugin.cmd_pack(update, context)
            else:
                await update.message.reply_text("⚠️ 素材包插件未就绪")

        elif intent_name == "generate_material":
            await event_bus.publish("conversation:await", {
                "user_id": uid, "chat_id": chat_id,
                "step": "material_copy_desc", "plugin": "material-gen",
            })
            await update.message.reply_text("📝 好的，请描述你的产品/服务，我来生成素材：")

        elif intent_name == "check_status":
            ad_plugin = plugin_manager.get("ad-manager")
            stats = queue.stats()
            ad_count = len(ad_plugin.get_user_ads(uid)) if ad_plugin else 0
            await update.message.reply_text(
                f"📊 *系统状态*\n\n"
                f"队列: 等待 {stats['pending']} | 运行 {stats['running']} "
                f"| 完成 {stats['completed']} | 失败 {stats['failed']}\n"
                f"广告数: {ad_count}",
                parse_mode="Markdown",
            )

        elif intent_name == "help":
            await cmd_help(update, context)

        else:
            # 普通对话
            system_prompt = (
                "你是一个广告投放AI助手。你可以帮助用户：\n"
                "1. 创建和管理广告计划\n"
                "2. 生成广告文案和素材\n"
                "3. 分析受众和投放策略\n"
                "4. 管理自动化流程\n"
                "请用简洁友好的中文回答。如果用户想执行操作，提示他们使用对应命令。"
            )
            reply = await llm_service.conversation(uid, text, system_prompt)
            await update.message.reply_text(reply)

    except Exception as e:
        logger.error(f"Agent error: {e}")
        await update.message.reply_text("⚠️ 处理失败，请稍后重试。")


# ── 事件 -> 用户通知 ──

def _setup_event_responders(app: Application) -> None:
    async def notify_ad_created(ad: dict) -> None:
        try:
            await app.bot.send_message(
                ad["user_id"],
                f"🎉 广告创建成功！\n\n*{ad['name']}*\nID: `{ad['id']}`\n状态: 🟢 运行中",
                parse_mode="Markdown",
            )
        except Exception as e:
            logger.error(f"Notify ad created failed: {e}")

    async def notify_ad_stopped(ad: dict) -> None:
        try:
            await app.bot.send_message(
                ad["user_id"],
                f"🔴 广告 *{ad['name']}* 已停止",
                parse_mode="Markdown",
            )
        except Exception as e:
            logger.error(f"Notify ad stopped failed: {e}")

    async def notify_material(data: dict) -> None:
        try:
            type_names = {"copy": "广告文案", "title": "标题", "audience_analysis": "受众分析"}
            label = type_names.get(data["type"], "素材")
            await app.bot.send_message(
                data["user_id"],
                f"✨ *{label}生成完成*\n\n{data['result']}",
                parse_mode="Markdown",
            )
        except Exception as e:
            logger.error(f"Notify material failed: {e}")

    async def notify_flow(data: dict) -> None:
        uid = data.get("user_id")
        if not uid:
            return
        try:
            lines = [
                f"{'✅' if r['status'] == 'ok' else '❌'} {r['step']}"
                for r in data.get("results", [])
            ]
            await app.bot.send_message(
                uid,
                f"🔄 *流程执行完成*\n流程ID: `{data['flow_id']}`\n\n" + "\n".join(lines),
                parse_mode="Markdown",
            )
        except Exception as e:
            logger.error(f"Notify flow failed: {e}")

    async def notify_image(data: dict) -> None:
        """图片生成完成 -> 发送图片回 Telegram"""
        chat_id = data.get("chat_id") or data.get("user_id")
        file_path = data.get("file_path")
        record_id = data.get("record_id", "?")
        prompt = data.get("prompt", "")
        if not chat_id or not file_path:
            return
        try:
            from pathlib import Path
            img_path = Path(file_path)
            if not img_path.exists():
                await app.bot.send_message(chat_id, f"❌ 图片文件未找到: {file_path}")
                return
            caption = (
                f"🖼️ *{record_id}*\n"
                f"提示词: _{prompt[:200]}_\n"
                f"文件: `{img_path.name}`"
            )
            with open(img_path, "rb") as photo:
                await app.bot.send_photo(
                    chat_id=chat_id,
                    photo=photo,
                    caption=caption,
                    parse_mode="Markdown",
                    read_timeout=60,
                    write_timeout=60,
                )
            logger.info(f"Sent image {record_id} to chat {chat_id}")
        except Exception as e:
            logger.error(f"Notify image send_photo failed: {e}, trying send_document...")
            try:
                with open(img_path, "rb") as doc:
                    await app.bot.send_document(
                        chat_id=chat_id,
                        document=doc,
                        caption=caption,
                        parse_mode="Markdown",
                        read_timeout=60,
                        write_timeout=60,
                    )
                logger.info(f"Sent image {record_id} as document to chat {chat_id}")
            except Exception as e2:
                logger.error(f"Notify image send_document also failed: {e2}")
                await app.bot.send_message(chat_id, f"❌ 图片发送失败，文件已保存: `{img_path.name}`", parse_mode="Markdown")

    async def notify_content_pack(data: dict) -> None:
        """素材包完成 -> 在同一个对话中依次发送 视频/图片 + 标题 + 文案"""
        chat_id = data.get("chat_id") or data.get("user_id")
        if not chat_id:
            return
        try:
            from pathlib import Path

            desc = data.get("description", "")
            media_data = data.get("media")
            media_type = data.get("media_type", "image")
            title_text = data.get("title")
            copy_text = data.get("copy")
            failed_parts = data.get("failed_parts", [])

            # 1. 发送媒体素材（视频或图片）
            if media_data and isinstance(media_data, dict):
                file_path = media_data.get("file_path")
                if file_path:
                    media_path = Path(file_path)
                    if media_path.exists():
                        if media_type == "video":
                            caption = (
                                f"📦 *素材包 - 视频素材*\n"
                                f"产品描述: _{desc[:100]}_"
                            )
                            with open(media_path, "rb") as video:
                                await app.bot.send_video(
                                    chat_id=chat_id,
                                    video=video,
                                    caption=caption,
                                    parse_mode="Markdown",
                                    read_timeout=120,
                                    write_timeout=120,
                                )
                        else:
                            caption = (
                                f"📦 *素材包 - 图片素材*\n"
                                f"产品描述: _{desc[:100]}_"
                            )
                            with open(media_path, "rb") as photo:
                                await app.bot.send_photo(
                                    chat_id=chat_id,
                                    photo=photo,
                                    caption=caption,
                                    parse_mode="Markdown",
                                    read_timeout=60,
                                    write_timeout=60,
                                )

            # 2. 组装文本消息
            type_label = "🎬 视频" if media_type == "video" else "🖼️ 图片"
            parts = [f"📦 *素材包生成结果* ({type_label})\n━━━━━━━━━━━━━━━━\n"]

            if title_text and title_text != "__FAILED__":
                parts.append(f"🏷️ *广告标题素材*\n{title_text}\n")
            if copy_text and copy_text != "__FAILED__":
                parts.append(f"━━━━━━━━━━━━━━━━\n\n📝 *广告文案素材*\n{copy_text}")

            # 3. 失败部分提示
            if failed_parts:
                fail_labels = {
                    "media": f"{type_label}素材",
                    "title": "标题生成",
                    "copy": "文案生成",
                }
                fail_msgs = [f"  - {fail_labels.get(p, p)}" for p in failed_parts]
                parts.append(
                    "\n━━━━━━━━━━━━━━━━\n\n"
                    "⚠️ *以下部分生成失败：*\n"
                    + "\n".join(fail_msgs)
                    + "\n\n请检查模型配置或稍后重试 /pack"
                )

            text_msg = "\n".join(parts)
            if len(text_msg) > 4000:
                text_msg = text_msg[:4000] + "\n\n... (内容过长已截断)"
            await app.bot.send_message(chat_id, text_msg, parse_mode="Markdown")

            logger.info(f"Content pack ({media_type}) sent to chat {chat_id}, failed={failed_parts}")
        except Exception as e:
            logger.error(f"Notify content pack failed: {e}")
            try:
                await app.bot.send_message(chat_id, f"⚠️ 素材包发送出错: {e}")
            except Exception:
                pass

    async def notify_content_pack_all_failed(data: dict) -> None:
        """素材包三部分全部失败"""
        chat_id = data.get("chat_id") or data.get("user_id")
        if not chat_id:
            return
        try:
            await app.bot.send_message(
                chat_id,
                "❌ *素材包生成全部失败*\n\n"
                "图片/视频、标题、文案均未能成功生成。\n"
                "可能原因：模型不可用或服务暂时繁忙。\n\n"
                "请稍后重试 /pack",
                parse_mode="Markdown",
            )
        except Exception as e:
            logger.error(f"Notify pack all failed error: {e}")

    async def notify_task_failed(data: dict) -> None:
        """任务失败 -> 翻译成用户能看懂的消息发到 Telegram"""
        task_data = data.get("data", {})
        chat_id = task_data.get("chat_id") or task_data.get("user_id")
        if not chat_id:
            return

        task_type = data.get("type", "")
        raw_error = data.get("error", "未知错误")

        # 把技术错误翻译成人话
        if "503" in raw_error and "无可用渠道" in raw_error:
            friendly = "当前模型暂时不可用（服务商没有可用渠道），请稍后重试或联系管理员更换模型。"
        elif "503" in raw_error:
            friendly = "服务暂时不可用，服务器繁忙，请稍后重试。"
        elif "404" in raw_error and ("Unsupported model" in raw_error or "model" in raw_error.lower()):
            friendly = "当前使用的AI模型不存在或不受支持，请联系管理员检查模型配置。"
        elif "404" in raw_error:
            friendly = "请求的服务地址不存在，请联系管理员检查API配置。"
        elif "429" in raw_error or "rate" in raw_error.lower():
            friendly = "请求太频繁，已被限流，请等一会儿再试。"
        elif "timeout" in raw_error.lower() or "timed out" in raw_error.lower():
            friendly = "生成超时了，可能是内容太复杂或服务器响应慢，请稍后重试。"
        elif "refused" in raw_error.lower() or "拒绝" in raw_error or "审核" in raw_error:
            friendly = "内容未通过审核，请修改描述后重试。"
        elif "reference" in raw_error.lower() and "url" in raw_error.lower():
            friendly = "该模型需要提供参考图片/视频才能生成，当前不支持纯文字生成。"
        else:
            friendly = f"生成失败，请稍后重试。\n错误信息：{raw_error[:150]}"

        # 任务类型翻译
        type_labels = {
            "pack:generate_media": "素材包 - 媒体生成",
            "pack:generate_title": "素材包 - 标题生成",
            "pack:generate_copy": "素材包 - 文案生成",
            "image:generate": "图片生成",
            "material:generate": "素材生成",
            "ad:create": "广告创建",
        }
        label = type_labels.get(task_type, task_type)

        try:
            await app.bot.send_message(
                chat_id,
                f"❌ *{label}失败*\n\n{friendly}",
                parse_mode="Markdown",
            )
        except Exception as e:
            logger.error(f"Notify task failed error: {e}")

    event_bus.subscribe("ad:created", notify_ad_created)
    event_bus.subscribe("ad:stopped", notify_ad_stopped)
    event_bus.subscribe("material:generated", notify_material)
    event_bus.subscribe("flow:completed", notify_flow)
    event_bus.subscribe("image:generated", notify_image)
    event_bus.subscribe("content_pack:completed", notify_content_pack)
    event_bus.subscribe("content_pack:all_failed", notify_content_pack_all_failed)
    event_bus.subscribe("queue:task:failed", notify_task_failed)


# ── 内置命令 ──

async def cmd_start(update: Update, context) -> None:
    name = update.effective_user.first_name or "User"
    await update.message.reply_text(
        f"👋 你好 {name}！我是广告投放AI助手。\n\n"
        f"我可以帮你：\n"
        f"📋 创建和管理广告计划\n"
        f"📝 AI生成广告素材\n"
        f"🔄 设置自动化投放流程\n"
        f"💬 智能对话分析策略\n\n"
        f"输入 /help 查看所有命令，或直接对我说话！"
    )


async def cmd_help(update: Update, context) -> None:
    sections = [
        "📌 *基础命令*",
        "/start - 开始使用",
        "/help - 帮助信息",
        "/status - 系统状态",
        "/cancel - 取消当前操作",
    ]

    for plugin in plugin_manager.all_plugins():
        cmds = plugin.get_commands()
        if cmds:
            sections.append(f"\n*{plugin.description or plugin.name}*")
            for cmd in cmds:
                sections.append(f"/{cmd['command']} - {cmd['description']}")

    sections.append("\n💬 你也可以直接发消息，AI会智能理解你的需求！")

    await update.message.reply_text("\n".join(sections), parse_mode="Markdown")


async def cmd_status(update: Update, context) -> None:
    stats = queue.stats()
    plugins = plugin_manager.list_names()
    history = event_bus.history(3)

    await update.message.reply_text(
        f"📊 系统状态\n\n"
        f"任务队列\n"
        f"├ 等待: {stats['pending']}\n"
        f"├ 运行: {stats['running']}\n"
        f"├ 完成: {stats['completed']}\n"
        f"└ 失败: {stats['failed']}\n\n"
        f"插件 ({len(plugins)}): {', '.join(plugins)}\n\n"
        f"最近事件: {', '.join(e['event'] for e in history) if history else '无'}",
    )


async def cmd_cancel(update: Update, context) -> None:
    conversation_manager.cancel(update.effective_user.id)
    await update.message.reply_text("✅ 已取消当前操作。")


async def _set_bot_commands(app: Application) -> None:
    commands = [
        BotCommand("start", "开始使用"),
        BotCommand("help", "帮助信息"),
        BotCommand("status", "系统状态"),
        BotCommand("cancel", "取消当前操作"),
    ]
    for plugin in plugin_manager.all_plugins():
        for cmd in plugin.get_commands():
            commands.append(BotCommand(cmd["command"], cmd["description"]))
    try:
        await app.bot.set_my_commands(commands)
        logger.info(f"Registered {len(commands)} bot commands")
    except Exception as e:
        logger.warning(f"Failed to set commands: {e}")


async def _periodic_cleanup() -> None:
    while True:
        await asyncio.sleep(3600)
        cleaned = queue.cleanup()
        if cleaned:
            logger.info(f"Cleaned {cleaned} old tasks")


# ── 入口 ──

def main() -> None:
    from telegram.request import HTTPXRequest

    request = HTTPXRequest(
        read_timeout=60,
        write_timeout=60,
        connect_timeout=30,
    )

    app = (
        Application.builder()
        .token(config.TELEGRAM_BOT_TOKEN)
        .request(request)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    # 内置命令
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("cancel", cmd_cancel))

    # 插件命令需要延迟注册（post_init 里插件才初始化）
    # 这里预注册已知插件命令名，handler 通过闭包延迟调用
    plugin_commands = {
        "newad": "ad-manager",
        "ads": "ad-manager",
        "stopad": "ad-manager",
        "gen": "material-gen",
        "copywrite": "material-gen",
        "flows": "auto-flow",
        "newflow": "auto-flow",
        "runflow": "auto-flow",
        "img": "image-gen",
        "imglog": "image-gen",
        "imgcount": "image-gen",
        "pack": "content-pack",
    }

    for cmd_name, plugin_name in plugin_commands.items():
        async def _proxy(update, context, _pn=plugin_name, _cn=cmd_name):
            plugin = plugin_manager.get(_pn)
            if plugin:
                for cmd in plugin.get_commands():
                    if cmd["command"] == _cn:
                        await cmd["handler"](update, context)
                        return
            await update.message.reply_text("⚠️ 插件未就绪，请稍后重试。")

        app.add_handler(CommandHandler(cmd_name, _proxy))

    # 回调按钮
    app.add_handler(CallbackQueryHandler(callback_router.handle))

    # 普通消息
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    logger.info("Starting bot with run_polling...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
