from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
WORK_DIR = ROOT_DIR / "work"
GUIDES_DIR = ROOT_DIR / "guides"
ICONS_DIR = ROOT_DIR / "assets" / "icons"

# 本地 magpie OpenAI 兼容网关
MAGPIE_BASE_URL = "http://127.0.0.1:3425/v1"
MAGPIE_API_KEY = "magpie-local"

# 主力与备用视觉模型
DEFAULT_MODEL = "wb-panel/cn:deepseek-v4.1-flash"
FALLBACK_VISION_MODEL = "wb-panel/cn:glm-5.3-flash"
