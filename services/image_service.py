from __future__ import annotations

import base64
import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import aiohttp

from config import config
from utils.logger import logger

LOG_MD = "image_log.md"
VIDEO_DIR = "generated_videos"

# 内容审核拒绝的关键词
_REFUSAL_KEYWORDS = ("不能", "无法", "不可以", "拒绝", "违反", "sorry", "cannot", "can't", "i can't")


class ContentRefusedError(Exception):
    """模型拒绝生成（内容审核），不应重试"""
    pass


class MediaRecord:
    """单次媒体生成记录（图片或视频）"""
    __slots__ = ("id", "prompt", "file_path", "user_id", "created_at", "model", "media_type", "metadata")

    def __init__(
        self,
        record_id: str,
        prompt: str,
        file_path: str,
        user_id: int,
        model: str,
        media_type: str = "image",
        metadata: dict | None = None,
    ) -> None:
        self.id = record_id
        self.prompt = prompt
        self.file_path = file_path
        self.user_id = user_id
        self.created_at = datetime.now().isoformat()
        self.model = model
        self.media_type = media_type  # "image" or "video"
        self.metadata = metadata or {}


# 向后兼容别名
ImageRecord = MediaRecord


class ImageService:
    """
    图片生成服务 - gpt-image-1 / dall-e-3 通过中转 API
    使用 /v1/images/generations 接口
    """

    def __init__(self) -> None:
        # 图片生成使用独立的 API 配置，未配置时回退到 LLM 的配置
        self.api_base = (config.IMAGE_API_BASE or config.GEMINI_API_BASE).rstrip("/")
        self.api_key = config.IMAGE_API_KEY or config.GEMINI_API_KEY
        self.model = config.IMAGE_MODEL
        # 视频生成使用独立的 API 配置，未配置时回退到 LLM 的配置
        self.video_api_base = (config.VIDEO_API_BASE or config.GEMINI_API_BASE).rstrip("/")
        self.video_api_key = config.VIDEO_API_KEY or config.GEMINI_API_KEY
        self.video_model = config.VIDEO_MODEL
        self.default_size = config.IMAGE_SIZE
        self.save_dir = Path(config.IMAGE_SAVE_DIR)
        self.video_dir = Path(VIDEO_DIR)
        self._session: aiohttp.ClientSession | None = None
        self._counter: int = 0
        self._video_counter: int = 0

        self.save_dir.mkdir(parents=True, exist_ok=True)
        self.video_dir.mkdir(parents=True, exist_ok=True)
        self._init_counter()
        self._init_video_counter()
        self._init_log_md()

    def _init_counter(self) -> None:
        max_id = 0
        for f in self.save_dir.glob("IMG_*.png"):
            try:
                num = int(f.stem.split("_")[1])
                max_id = max(max_id, num)
            except (IndexError, ValueError):
                pass
        self._counter = max_id

    def _init_video_counter(self) -> None:
        max_id = 0
        for f in self.video_dir.glob("VID_*.mp4"):
            try:
                num = int(f.stem.split("_")[1])
                max_id = max(max_id, num)
            except (IndexError, ValueError):
                pass
        self._video_counter = max_id

    def _next_id(self) -> tuple[int, str]:
        self._counter += 1
        return self._counter, f"IMG_{self._counter:05d}"

    def _next_video_id(self) -> tuple[int, str]:
        self._video_counter += 1
        return self._video_counter, f"VID_{self._video_counter:05d}"

    def _init_log_md(self) -> None:
        log_path = self.save_dir / LOG_MD
        if not log_path.exists():
            log_path.write_text(
                "# Image Generation Log\n\n"
                "> 此文件自动记录所有 AI 生成的图片，供后续工作流回溯使用。\n\n"
                "---\n\n",
                encoding="utf-8",
            )

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=60)  # 60秒超时，不再等3分钟
            )
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def generate(
        self,
        prompt: str,
        user_id: int,
        size: str = "",
        metadata: dict | None = None,
    ) -> ImageRecord:
        """生成图片 -> 成功后分配编号 -> 保存 -> 写日志"""
        use_size = size or self.default_size
        logger.info(f"ImageService: generating prompt='{prompt[:60]}' user={user_id} model={self.model}")

        # 先调 API，成功才分配编号
        image_bytes = await self._call_api(prompt, use_size)

        # 分配编号 & 保存
        num, img_id = self._next_id()
        file_path = self.save_dir / f"{img_id}.png"
        file_path.write_bytes(image_bytes)
        logger.info(f"ImageService: saved {img_id} -> {file_path} ({len(image_bytes)} bytes)")

        record = ImageRecord(
            record_id=img_id,
            prompt=prompt,
            file_path=str(file_path),
            user_id=user_id,
            model=self.model,
            metadata={**(metadata or {}), "size": use_size, "file_size": len(image_bytes)},
        )
        self._append_log(record)
        return record

    async def generate_video(
        self,
        prompt: str,
        user_id: int,
        metadata: dict | None = None,
    ) -> MediaRecord:
        """生成视频 -> 分配编号 -> 保存 -> 写日志"""
        logger.info(f"ImageService: generating video prompt='{prompt[:60]}' user={user_id} model={self.video_model}")

        video_bytes = await self._call_video_api(prompt)

        num, vid_id = self._next_video_id()
        file_path = self.video_dir / f"{vid_id}.mp4"
        file_path.write_bytes(video_bytes)
        logger.info(f"ImageService: saved {vid_id} -> {file_path} ({len(video_bytes)} bytes)")

        record = MediaRecord(
            record_id=vid_id,
            prompt=prompt,
            file_path=str(file_path),
            user_id=user_id,
            model=self.video_model,
            media_type="video",
            metadata={**(metadata or {}), "file_size": len(video_bytes)},
        )
        self._append_log(record)
        return record

    async def _call_video_api(self, prompt: str) -> bytes:
        """
        自动选择视频生成方式：
        - DashScope (dashscope.aliyuncs.com) -> 异步任务 API
        - 其他中转站 -> OpenAI 兼容 chat/completions
        """
        is_dashscope = "dashscope" in self.video_api_base
        if is_dashscope:
            return await self._call_video_dashscope(prompt)
        else:
            return await self._call_video_openai(prompt)

    async def _call_video_openai(self, prompt: str) -> bytes:
        """中转站 OpenAI 兼容格式 (chat/completions)"""
        url = f"{self.video_api_base}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.video_api_key}",
            "Content-Type": "application/json",
        }
        body = {
            "model": self.video_model,
            "messages": [{"role": "user", "content": prompt}],
        }

        logger.info(f"ImageService: POST {url} model={self.video_model}")

        session = await self._get_session()
        timeout = aiohttp.ClientTimeout(total=300)
        async with session.post(url, json=body, headers=headers, timeout=timeout) as resp:
            logger.info(f"ImageService: video API responded status={resp.status}")
            if resp.status != 200:
                text = await resp.text()
                raise RuntimeError(f"Video API error {resp.status}: {text[:500]}")
            data = await resp.json()

        # 从 chat/completions 响应提取视频
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError) as e:
            raise RuntimeError(f"Unexpected video response: {json.dumps(data)[:300]}") from e

        logger.info(f"ImageService: video content type={type(content).__name__}, preview={str(content)[:200]}")
        return await self._extract_video_content(content, session)

    async def _extract_video_content(self, content: Any, session: aiohttp.ClientSession) -> bytes:
        """从 chat/completions 的 content 中提取视频数据"""
        # content 是列表
        if isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                url = None
                if part.get("type") == "video_url":
                    url = part.get("video_url", {}).get("url", "")
                elif part.get("type") == "video" and part.get("url"):
                    url = part["url"]
                elif part.get("type") == "video" and part.get("data"):
                    return base64.b64decode(part["data"])
                if url and url.startswith("http"):
                    logger.info(f"ImageService: downloading video from URL ({url[:80]}...)")
                    async with session.get(url) as resp:
                        if resp.status != 200:
                            raise RuntimeError(f"Video download failed: {resp.status}")
                        return await resp.read()

        # content 是字符串
        if isinstance(content, str):
            if content.startswith("http"):
                logger.info("ImageService: downloading video from string URL")
                async with session.get(content) as resp:
                    if resp.status != 200:
                        raise RuntimeError(f"Video download failed: {resp.status}")
                    return await resp.read()
            if ";base64," in content:
                b64 = content.split(";base64,", 1)[1]
                return base64.b64decode(b64)

        raise RuntimeError(f"Cannot extract video: {str(content)[:300]}")

    async def _call_video_dashscope(self, prompt: str) -> bytes:
        """DashScope 原生异步任务 API"""
        import asyncio as _asyncio

        base = self.video_api_base.replace("/compatible-mode/v1", "/api/v1")
        submit_url = f"{base}/services/aigc/video-generation/video-synthesis"

        headers = {
            "Authorization": f"Bearer {self.video_api_key}",
            "Content-Type": "application/json",
            "X-DashScope-Async": "enable",
        }
        body = {
            "model": self.video_model,
            "input": {"prompt": prompt},
            "parameters": {"size": "1280*720", "duration": 5},
        }

        logger.info(f"ImageService: POST {submit_url} model={self.video_model}")
        session = await self._get_session()
        async with session.post(submit_url, json=body, headers=headers) as resp:
            logger.info(f"ImageService: video submit responded status={resp.status}")
            if resp.status != 200:
                text = await resp.text()
                raise RuntimeError(f"Video API submit error {resp.status}: {text[:500]}")
            data = await resp.json()

        task_id = data.get("output", {}).get("task_id")
        if not task_id:
            raise RuntimeError(f"No task_id in response: {json.dumps(data)[:300]}")
        logger.info(f"ImageService: video task submitted, task_id={task_id}")

        poll_url = f"{base}/tasks/{task_id}"
        poll_headers = {"Authorization": f"Bearer {self.video_api_key}"}

        max_polls = 40
        for i in range(max_polls):
            await _asyncio.sleep(15)
            async with session.get(poll_url, headers=poll_headers) as resp:
                if resp.status != 200:
                    text = await resp.text()
                    logger.warning(f"ImageService: poll error {resp.status}: {text[:200]}")
                    continue
                result = await resp.json()

            status = result.get("output", {}).get("task_status", "")
            logger.info(f"ImageService: video task {task_id} status={status} (poll {i+1}/{max_polls})")

            if status == "SUCCEEDED":
                video_url = result.get("output", {}).get("video_url", "")
                if not video_url:
                    raise RuntimeError(f"Task succeeded but no video_url: {json.dumps(result)[:300]}")
                logger.info(f"ImageService: downloading video from {video_url[:80]}...")
                async with session.get(video_url) as dl_resp:
                    if dl_resp.status != 200:
                        raise RuntimeError(f"Video download failed: {dl_resp.status}")
                    return await dl_resp.read()
            elif status == "FAILED":
                msg = result.get("output", {}).get("message", "unknown error")
                raise RuntimeError(f"Video generation failed: {msg}")

        raise RuntimeError(f"Video generation timed out after {max_polls * 15}s, task_id={task_id}")

    async def _call_api(self, prompt: str, size: str) -> bytes:
        """
        调用中转 API 生成图片
        Gemini 图片模型走 /chat/completions (OpenAI 兼容格式)
        GPT 图片模型走 /images/generations
        """
        is_gemini = "gemini" in self.model.lower()

        if is_gemini:
            return await self._call_gemini(prompt)
        else:
            return await self._call_openai_images(prompt, size)

    async def _call_gemini(self, prompt: str) -> bytes:
        """Gemini 图片模型 - 通过 chat/completions 接口"""
        url = f"{self.api_base}/chat/completions"

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

        body = {
            "model": self.model,
            "messages": [
                {"role": "user", "content": prompt}
            ],
        }

        logger.info(f"ImageService: POST {url} model={self.model}")

        session = await self._get_session()
        async with session.post(url, json=body, headers=headers) as resp:
            logger.info(f"ImageService: API responded status={resp.status}")
            if resp.status != 200:
                text = await resp.text()
                raise RuntimeError(f"Image API error {resp.status}: {text[:500]}")
            data = await resp.json()

        logger.info("ImageService: parsing Gemini response ...")
        return await self._extract_gemini_image(data, session)

    async def _call_openai_images(self, prompt: str, size: str) -> bytes:
        """GPT/DALL-E 图片模型 - 通过 /images/generations 接口"""
        url = f"{self.api_base}/images/generations"

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

        body: dict[str, Any] = {
            "model": self.model,
            "prompt": prompt,
            "n": 1,
            "size": size,
        }

        logger.info(f"ImageService: POST {url} model={self.model} size={size}")

        session = await self._get_session()
        async with session.post(url, json=body, headers=headers) as resp:
            logger.info(f"ImageService: API responded status={resp.status}")
            if resp.status != 200:
                text = await resp.text()
                raise RuntimeError(f"Image API error {resp.status}: {text[:500]}")
            data = await resp.json()

        logger.info("ImageService: parsing OpenAI response ...")
        return await self._extract_openai_image(data, session)

    async def _extract_gemini_image(self, data: dict, session: aiohttp.ClientSession) -> bytes:
        """
        从 Gemini chat/completions 响应中提取图片
        中转返回格式 (choices[0].message.content):
          - 列表: [{"type":"image_url","image_url":{"url":"data:image/png;base64,..."}}]
          - 字符串: data:image/png;base64,... 或 https://...
        """
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError) as e:
            logger.error(f"ImageService: unexpected Gemini response: {json.dumps(data)[:500]}")
            raise RuntimeError("Unexpected Gemini response structure") from e

        logger.info(f"ImageService: content type={type(content).__name__}, preview={str(content)[:200]}")

        # ── content 是列表 ──
        if isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue

                # {"type":"image_url","image_url":{"url":"data:image/...;base64,..."}}
                if part.get("type") == "image_url":
                    url = part.get("image_url", {}).get("url", "")
                    if ";base64," in url:
                        logger.info("ImageService: extracting inline base64 from image_url")
                        b64 = url.split(";base64,", 1)[1]
                        return base64.b64decode(b64)
                    if url.startswith("http"):
                        logger.info(f"ImageService: downloading from URL ({url[:80]}...)")
                        async with session.get(url) as img_resp:
                            if img_resp.status != 200:
                                raise RuntimeError(f"Image download failed: {img_resp.status}")
                            return await img_resp.read()

                # {"type":"image","data":"base64..."}
                if part.get("type") == "image" and part.get("data"):
                    logger.info("ImageService: extracting from type=image data field")
                    return base64.b64decode(part["data"])

                # 跳过文本部分
                if part.get("type") == "text":
                    continue

            raise RuntimeError(f"No image found in list: {json.dumps(content)[:300]}")

        # ── content 是字符串 ──
        if isinstance(content, str):
            # data:image/...;base64,xxx
            if ";base64," in content:
                logger.info("ImageService: extracting base64 from string content")
                b64 = content.split(";base64,", 1)[1]
                return base64.b64decode(b64)
            # 纯 URL
            if content.startswith("http"):
                logger.info("ImageService: downloading from string URL")
                async with session.get(content) as img_resp:
                    if img_resp.status != 200:
                        raise RuntimeError(f"Image download failed: {img_resp.status}")
                    return await img_resp.read()
            # 尝试直接 base64
            try:
                decoded = base64.b64decode(content)
                if len(decoded) > 1000:
                    logger.info("ImageService: decoded raw base64 string")
                    return decoded
            except Exception:
                pass

        # 检查是否是内容审核拒绝
        text_preview = str(content)[:500].lower()
        if any(kw in text_preview for kw in _REFUSAL_KEYWORDS):
            raise ContentRefusedError(f"模型拒绝生成: {str(content)[:200]}")

        raise RuntimeError(f"Cannot extract Gemini image: {str(content)[:300]}")

    async def _extract_openai_image(self, data: dict, session: aiohttp.ClientSession) -> bytes:
        """
        从 /images/generations 响应提取图片
        格式: {"data": [{"b64_json": "..."} | {"url": "..."} | {"b64_image": "..."}]}
        """
        try:
            items = data["data"]
            if not items:
                raise RuntimeError("Empty data array in response")
            item = items[0]
        except (KeyError, IndexError) as e:
            logger.error(f"ImageService: unexpected OpenAI response: {json.dumps(data)[:500]}")
            raise RuntimeError("Unexpected response structure") from e

        logger.info(f"ImageService: response keys={list(item.keys())}")

        if "b64_json" in item and item["b64_json"]:
            logger.info("ImageService: decoding b64_json")
            return base64.b64decode(item["b64_json"])

        if "b64_image" in item and item["b64_image"]:
            logger.info("ImageService: decoding b64_image")
            return base64.b64decode(item["b64_image"])

        if "url" in item and item["url"]:
            img_url = item["url"]
            logger.info(f"ImageService: downloading from URL ({img_url[:80]}...)")
            async with session.get(img_url) as img_resp:
                if img_resp.status != 200:
                    raise RuntimeError(f"Image download failed: {img_resp.status}")
                img_bytes = await img_resp.read()
                logger.info(f"ImageService: downloaded {len(img_bytes)} bytes")
                return img_bytes

        raise RuntimeError(f"Cannot extract image from: {json.dumps(item)[:300]}")

    def _append_log(self, record: ImageRecord) -> None:
        log_path = self.save_dir / LOG_MD
        now = datetime.now()

        entry = (
            f"## {record.id}\n\n"
            f"- **时间**: {now.strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"- **用户ID**: `{record.user_id}`\n"
            f"- **模型**: `{record.model}`\n"
            f"- **提示词**: {record.prompt}\n"
            f"- **文件**: `{record.file_path}`\n"
            f"- **大小**: {record.metadata.get('file_size', 0)} bytes\n"
        )

        if record.metadata:
            extras = {k: v for k, v in record.metadata.items() if k not in ("file_size", "size")}
            if extras:
                entry += f"- **附加信息**: {json.dumps(extras, ensure_ascii=False)}\n"

        entry += "\n---\n\n"

        with open(log_path, "a", encoding="utf-8") as f:
            f.write(entry)

    def get_record_count(self) -> int:
        return self._counter

    def get_log_path(self) -> str:
        return str(self.save_dir / LOG_MD)


image_service = ImageService()
