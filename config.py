import os
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
WORK_DIR = ROOT_DIR / "work"
GUIDES_DIR = ROOT_DIR / "guides"
PROFILES_DIR = ROOT_DIR / "profiles"
ICONS_DIR = ROOT_DIR / "assets" / "icons"
UI_DIR = ROOT_DIR / "ui"

DEFAULT_PROFILE = "auto"

# 本地 magpie OpenAI 兼容网关
MAGPIE_BASE_URL = "http://127.0.0.1:3425/v1"
MAGPIE_API_KEY = "magpie-local"

# 主力与多模型协同分工（均走免费管够的 wb-panel/cn，1M 上下文、text+image）
DEFAULT_MODEL = "wb-panel/cn:deepseek-v4.1-flash"          # 主力备课员
FALLBACK_VISION_MODEL = "wb-panel/cn:glm-5.3-flash"        # 备课备用 & 极速自动认卡带员
REVIEWER_MODEL = "wb-panel/cn:kimi-k3.1-pro"               # 二号异构质检官（交叉审稿 & 补漏）
REVIEWER_FALLBACK_MODEL = "wb-panel/cn:glm-5.3-flash"      # 质检官备用
AUTO_PROFILE_MODEL = "wb-panel/cn:glm-5.3-flash"           # 自动识别领域与生成新卡带（~1.8s）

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

def _env_positive_float(name: str, default: float) -> float:
    raw = str(os.environ.get(name, "") or "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
        return val if val > 0.0 else default
    except ValueError:
        return default


# 模型接口请求超时（秒，可经环境变量 WISP_PLANNER_HTTP_TIMEOUT 覆盖，初值 240s 保留深度思考基线）与分段规划参数
PLANNER_HTTP_TIMEOUT = _env_positive_float("WISP_PLANNER_HTTP_TIMEOUT", 240.0)
PLANNER_CHUNK_FRAMES = 12
PLANNER_CHUNK_OVERLAP = 2
PLANNER_CHUNK_TARGET_SEC = 300.0   # 目标约 5 分钟
PLANNER_CHUNK_MAX_SEC = 600.0      # 单段不超过 10 分钟
PLANNER_CHUNK_MIN_SEC = 45.0       # 极密集段保护下限
PLANNER_CHUNK_MAX_FRAMES = 10      # 密集段按图像/特写密度提前切短
PLANNER_CHUNK_MAX_SUB_CHARS = 4500
PLANNER_CHUNK_MAX_OCR_CHARS = 4500
PLANNER_CHUNK_MAX_EST_OUTPUT_TOKENS = 3200
PLANNER_MAX_CONCURRENCY = 3        # 单轮有界并发上限（遵守 WB <=3 红线）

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
