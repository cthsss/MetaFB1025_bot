import os
from dotenv import load_dotenv

load_dotenv()


class Config:
    # Telegram
    TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")

    # Gemini
    GEMINI_API_BASE = os.getenv("GEMINI_API_BASE", "https://generativelanguage.googleapis.com/v1beta")
    GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
    GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.0-flash")

    # 广告
    AD_MAX_CONCURRENT = int(os.getenv("AD_MAX_CONCURRENT", "5"))
    AD_RETRY_TIMES = int(os.getenv("AD_RETRY_TIMES", "3"))
    AD_RETRY_DELAY = float(os.getenv("AD_RETRY_DELAY", "5"))

    # 图片生成 (独立API)
    IMAGE_API_BASE = os.getenv("IMAGE_API_BASE", "")
    IMAGE_API_KEY = os.getenv("IMAGE_API_KEY", "")
    IMAGE_MODEL = os.getenv("IMAGE_MODEL", "gemini-2.5-flash-preview-image-generation")
    IMAGE_SIZE = os.getenv("IMAGE_SIZE", "1024x1024")
    IMAGE_SAVE_DIR = os.getenv("IMAGE_SAVE_DIR", "generated_images")

    # 视频生成 (独立API)
    VIDEO_API_BASE = os.getenv("VIDEO_API_BASE", "")
    VIDEO_API_KEY = os.getenv("VIDEO_API_KEY", "")
    VIDEO_MODEL = os.getenv("VIDEO_MODEL", "wan2.6-r2v-flash")

    # 日志
    LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")


config = Config()
