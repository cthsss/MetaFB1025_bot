from __future__ import annotations

import asyncio
import time
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from core.base_plugin import BasePlugin
from core.event_bus import event_bus
from services.llm_service import llm_service
from utils.logger import logger


class AutoFlowPlugin(BasePlugin):
    """自动流程插件 - 定义/执行/调度自动化工作流"""

    name = "auto-flow"
    description = "自动化流程引擎"

    def __init__(self) -> None:
        super().__init__()
        self._flows: dict[str, dict] = {}
        self._timers: dict[str, asyncio.Task] = {}

    async def init(self, ctx: Any) -> None:
        await super().init(ctx)
        queue = ctx["queue"]
        queue.register_processor("flow:execute", self._process_execution)

        event_bus.subscribe("flow:request:run", self._on_request_run)

        self.register_command("flows", "查看自动化流程", self.cmd_list_flows)
        self.register_command("newflow", "创建自动化流程", self.cmd_new_flow)
        self.register_command("runflow", "手动执行流程", self.cmd_run_flow)

    async def destroy(self) -> None:
        for task in self._timers.values():
            task.cancel()
        self._timers.clear()

    # ── 注册流程 ──

    def register_flow(self, flow_def: dict) -> str:
        fid = flow_def["id"]
        self._flows[fid] = {
            "id": fid,
            "name": flow_def["name"],
            "steps": flow_def.get("steps", []),
            "schedule": flow_def.get("schedule"),
            "user_id": flow_def.get("user_id"),
            "status": "idle",
            "last_run": None,
            "run_count": 0,
            "created_at": time.time(),
        }

        schedule = flow_def.get("schedule")
        if isinstance(schedule, (int, float)) and schedule > 0:
            self._timers[fid] = asyncio.create_task(self._schedule_loop(fid, schedule))

        logger.info(f"Flow registered: {fid} - {flow_def['name']}")
        return fid

    async def _schedule_loop(self, flow_id: str, interval: float) -> None:
        while True:
            await asyncio.sleep(interval)
            await event_bus.publish("flow:request:run", {"flow_id": flow_id})

    # ── 队列处理 ──

    async def _process_execution(self, data: dict) -> list[dict]:
        flow = self._flows.get(data["flow_id"])
        if not flow:
            raise ValueError(f"Flow {data['flow_id']} not found")

        flow["status"] = "running"
        flow["last_run"] = time.time()
        flow["run_count"] += 1

        results = []
        for step in flow["steps"]:
            try:
                result = await self._execute_step(step, flow)
                results.append({"step": step["action"], "status": "ok", "result": result})
            except Exception as e:
                results.append({"step": step["action"], "status": "error", "error": str(e)})
                logger.error(f"Flow {flow['id']} step failed: {step['action']} - {e}")
                break

        flow["status"] = "idle"
        await event_bus.publish("flow:completed", {
            "flow_id": flow["id"],
            "results": results,
            "user_id": flow.get("user_id"),
        })
        return results

    async def _execute_step(self, step: dict, flow: dict) -> Any:
        step_type = step.get("type", "")

        if step_type == "llm":
            return await llm_service.chat(
                step.get("params", {}).get("prompt", ""),
                step["action"],
            )

        if step_type == "notify":
            app = self.ctx.get("app")
            uid = flow.get("user_id")
            if app and uid:
                await app.bot.send_message(uid, f"🔔 流程通知 [{flow['name']}]\n{step['action']}")
            return "notified"

        if step_type == "delay":
            await asyncio.sleep(step.get("params", {}).get("seconds", 1))
            return "delayed"

        logger.warning(f"Unknown step type: {step_type}")
        return None

    def _on_request_run(self, data: dict) -> None:
        self.ctx["queue"].add("flow:execute", data, priority=4)

    # ── 命令 ──

    async def cmd_list_flows(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = update.effective_user.id
        user_flows = [f for f in self._flows.values() if f.get("user_id") == uid]

        if not user_flows:
            await update.message.reply_text("📭 暂无自动化流程。使用 /newflow 创建。")
            return

        lines = []
        for f in user_flows:
            icon = "⚡" if f["status"] == "running" else "💤"
            last = f["last_run"]
            last_str = time.strftime("%m-%d %H:%M", time.localtime(last)) if last else "从未"
            lines.append(f"{icon} *{f['name']}*\n   执行次数: {f['run_count']} | 上次: {last_str}")

        await update.message.reply_text(
            "🔄 *你的自动化流程*\n\n" + "\n\n".join(lines),
            parse_mode="Markdown",
        )

    async def cmd_new_flow(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await update.message.reply_text("🔧 创建自动化流程\n请输入流程名称：")
        await event_bus.publish("conversation:await", {
            "user_id": update.effective_user.id,
            "chat_id": update.effective_chat.id,
            "step": "flow_create_name",
            "plugin": self.name,
        })

    async def cmd_run_flow(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = update.effective_user.id
        user_flows = [f for f in self._flows.values() if f.get("user_id") == uid]

        if not user_flows:
            await update.message.reply_text("没有可执行的流程。")
            return

        keyboard = [
            [InlineKeyboardButton(f"▶️ {f['name']}", callback_data=f"run_flow:{f['id']}")]
            for f in user_flows
        ]
        await update.message.reply_text(
            "选择要执行的流程：",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )

    # ── 对话步骤 ──

    async def handle_conversation_step(
        self, step: str, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> str | None:
        uid = update.effective_user.id

        if step == "flow_create_name":
            flow_id = f"flow_{int(time.time())}"
            self.register_flow({
                "id": flow_id,
                "name": update.message.text,
                "steps": [{"type": "notify", "action": f"流程 \"{update.message.text}\" 已启动"}],
                "user_id": uid,
            })
            await update.message.reply_text(
                f"✅ 流程 *{update.message.text}* 已创建！\n后续可通过 /runflow 手动执行。",
                parse_mode="Markdown",
            )
            return None

        return None

    # ── 回调 ──

    async def handle_callback(
        self, data: str, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if data.startswith("run_flow:"):
            flow_id = data.split(":", 1)[1]
            await event_bus.publish("flow:request:run", {"flow_id": flow_id})
            await update.callback_query.answer("正在执行流程...")
            await update.callback_query.message.reply_text(f"▶️ 流程 `{flow_id}` 已触发执行", parse_mode="Markdown")
