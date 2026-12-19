from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
WORK_DIR = ROOT_DIR / "work"
GUIDES_DIR = ROOT_DIR / "guides"
PROFILES_DIR = ROOT_DIR / "profiles"
ICONS_DIR = ROOT_DIR / "assets" / "icons"
UI_DIR = ROOT_DIR / "ui"

DEFAULT_PROFILE = "ae"

# 本地 magpie OpenAI 兼容网关
MAGPIE_BASE_URL = "http://127.0.0.1:3425/v1"
MAGPIE_API_KEY = "magpie-local"

# 主力与备用视觉模型（均为 1M 上下文、text+image）
DEFAULT_MODEL = "wb-panel/cn:deepseek-v4.1-flash"
FALLBACK_VISION_MODEL = "wb-panel/cn:glm-5.3-flash"

# B 站抓取配置（自动借用本机浏览器登录态，用于拿高清画质与 AI 字幕）
PREFERRED_BROWSER = "edge"
FALLBACK_BROWSERS = ("edge", "chrome", "firefox")

# 关键帧抽帧默认参数（16 帧拼成 4 张 2x2 清晰图，大肥鱼实测 ~20~35s 稳定出稿）
MAX_VIDEO_HEIGHT = 720
MAX_KEYFRAMES_FOR_LLM = 16
CONTACT_SHEET_TILE_SIZE = (720, 405)
FRAME_JPEG_QUALITY = 84

# 本地 RapidOCR 调优参数（局部小图 ~127ms）
OCR_OPTIONS = {
    "use_cls": False,
    "intra_op_num_threads": 8,
    "det_limit_side_len": 640,
}
