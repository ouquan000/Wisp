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

# 关键帧抽帧默认参数（短教程 16 帧，长教程放宽到 28 帧并自动分段给大肥鱼拆解）
MAX_VIDEO_HEIGHT = 1080
MAX_KEYFRAMES_SHORT = 16
MAX_KEYFRAMES_LONG = 28
LONG_VIDEO_THRESHOLD_SEC = 240
MAX_KEYFRAMES_FOR_LLM = 16
CONTACT_SHEET_TILE_SIZE = (720, 405)
PANEL_CROP_TILE_SIZE = (460, 480)
FRAME_JPEG_QUALITY = 86

# 模型接口请求超时（秒）与分段规划参数
PLANNER_HTTP_TIMEOUT = 110.0
PLANNER_CHUNK_FRAMES = 12
PLANNER_CHUNK_OVERLAP = 2

# 本地硬字幕提取参数（无外挂字幕时自动触发）
HARD_SUB_MAX_SAMPLES = 150
HARD_SUB_MIN_INTERVAL = 2.0
HARD_SUB_MAX_INTERVAL = 4.0

# 本地 RapidOCR 调优参数（局部小图 ~127ms）
OCR_OPTIONS = {
    "use_cls": False,
    "intra_op_num_threads": 8,
    "det_limit_side_len": 640,
}
