from __future__ import annotations

import asyncio
import json
import re
from collections import defaultdict
from typing import Any

import aiohttp

from config import config
from utils.logger import logger


class LLMService:
    """
    Gemini LLM 服务 - 通过 OpenAI 兼容中转 API 调用
    职责：对话、多轮记忆、意图识别、素材生成
    """

    def __init__(self) -> None:
        self.api_base = config.GEMINI_API_BASE.rstrip("/")
        self.api_key = config.GEMINI_API_KEY
        self.model = config.GEMINI_MODEL
        # userId -> [{"role": "user"|"assistant", "content": "..."}]
        self._history: dict[int, list[dict]] = defaultdict(list)
        self._session: aiohttp.ClientSession | None = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=120)
            )
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def chat(
        self,
        prompt: str,
        user_message: str,
        temperature: float = 0.7,
        max_tokens: int = 2048,
    ) -> str:
        """单次请求（无上下文记忆）"""
        messages: list[dict] = []
        if prompt:
            messages.append({"role": "system", "content": prompt})
        messages.append({"role": "user", "content": user_message})
        return await self._request(messages, temperature, max_tokens)

    async def conversation(
        self, user_id: int, user_message: str, system_prompt: str = ""
    ) -> str:
        """多轮对话（带上下文记忆）"""
        history = self._history[user_id]
        history.append({"role": "user", "content": user_message})

        # 保留最近 20 轮（40 条消息）
        if len(history) > 40:
            self._history[user_id] = history[-40:]
            history = self._history[user_id]

        messages: list[dict] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.extend(history)

        try:
            reply = await self._request(messages)
            history.append({"role": "assistant", "content": reply})
            return reply
        except Exception:
            history.pop()  # 移除失败的用户消息
            raise

    async def detect_intent(self, user_message: str) -> dict:
        """意图识别"""
        prompt = (
            "你是一个广告投放助手的意图识别模块。根据用户消息判断意图，仅返回JSON。\n"
            "可选意图：\n"
            "- create_ad: 创建广告\n"
            "- check_status: 查看状态\n"
            "- generate_material: 生成广告文案/标题等文字素材\n"
            "- generate_image: 生成图片/画图/出图（用户提到生成图、画、图片等）\n"
            "- modify_ad: 修改广告\n"
            "- stop_ad: 停止广告\n"
            "- help: 帮助\n"
            "- chat: 普通聊天\n\n"
            '返回格式: {"intent": "xxx", "confidence": 0.9, "entities": {}}'
        )
        try:
            result = await self.chat(prompt, user_message, temperature=0.1, max_tokens=256)
            cleaned = re.sub(r"```json?\n?|```", "", result).strip()
            return json.loads(cleaned)
        except Exception as e:
            logger.warning(f"Intent detection failed: {e}")
            return {"intent": "chat", "confidence": 0.5, "entities": {}}

    def clear_history(self, user_id: int) -> None:
        self._history.pop(user_id, None)

    async def _request(
        self,
        messages: list[dict],
        temperature: float = 0.7,
        max_tokens: int = 2048,
    ) -> str:
        """发送 OpenAI 兼容格式请求，429 自动退避重试（最多3次）"""
        url = f"{self.api_base}/chat/completions"

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

        body = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }

        session = await self._get_session()
        last_error = None

        for attempt in range(3):
            async with session.post(url, json=body, headers=headers) as resp:
                if resp.status == 429:
                    text = await resp.text()
                    last_error = RuntimeError(f"LLM API error 429: {text[:300]}")
                    wait = (attempt + 1) * 5  # 5s, 10s, 15s
                    logger.warning(f"LLM 429 rate limited, retry in {wait}s (attempt {attempt + 1}/3)")
                    await asyncio.sleep(wait)
                    continue
                if resp.status != 200:
                    text = await resp.text()
                    raise RuntimeError(f"LLM API error {resp.status}: {text[:500]}")
                data = await resp.json()

            # 成功
            try:
                return data["choices"][0]["message"]["content"]
            except (KeyError, IndexError) as e:
                raise RuntimeError(f"Unexpected API response: {json.dumps(data)[:300]}") from e

        # 3次都429
        raise last_error


llm_service = LLMService()
