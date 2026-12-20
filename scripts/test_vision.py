"""Step 0 摸底体检：
1. 生成一张 1280x720 模拟 AE 2025 中文版界面图；
2. 测本地 RapidOCR 查找指定中文词的耗时与坐标精度；
3. 测 magpie 网关 wb-panel/cn:deepseek-v4.1-flash 的看图连通性、耗时与参数/位置识别准确度。
"""

import base64
import json
import sys
import time
from io import BytesIO
from pathlib import Path

import httpx
from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from config import DEFAULT_MODEL, MAGPIE_API_KEY, MAGPIE_BASE_URL, WORK_DIR


def load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in (
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
    ):
        if Path(path).exists():
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def build_mock_ae_image(out_path: Path) -> dict[str, tuple[int, int]]:
    """绘制一张深色模拟 AE 2025 中文界面，返回几个目标文字的真实中心点。"""
    img = Image.new("RGB", (1280, 720), (30, 30, 30))
    d = ImageDraw.Draw(img)
    f_sm = load_font(15)
    f_md = load_font(17)
    f_lg = load_font(22)

    # 顶部菜单栏
    d.rectangle([0, 0, 1280, 32], fill=(42, 42, 42))
    menus = ["文件", "编辑", "合成", "图层", "效果", "动画", "视图", "窗口", "帮助"]
    x = 18
    targets: dict[str, tuple[int, int]] = {}
    for m in menus:
        d.text((x, 6), m, fill=(220, 220, 220), font=f_sm)
        if m == "效果":
            targets["效果"] = (x + 15, 16)
        x += 58

    # 工具栏
    d.rectangle([0, 33, 1280, 68], fill=(35, 35, 35), outline=(55, 55, 55))
    d.rectangle([16, 40, 42, 62], fill=(56, 117, 215))  # 选区
    d.text((62, 42), "抓手   缩放   旋转   钢笔   文字", fill=(200, 200, 200), font=f_sm)

    # 左侧：效果控件面板
    d.rectangle([6, 74, 340, 470], fill=(35, 35, 35), outline=(60, 60, 60))
    d.rectangle([6, 74, 340, 102], fill=(45, 45, 45))
    d.text((18, 79), "效果控件 · 霓虹文字", fill=(235, 235, 235), font=f_sm)
    d.text((22, 118), "▼ 高斯模糊", fill=(225, 225, 225), font=f_md)
    targets["高斯模糊"] = (65, 128)
    d.text((42, 152), "模糊度", fill=(200, 200, 200), font=f_sm)
    d.text((195, 152), "28.5", fill=(79, 166, 255), font=f_sm)
    targets["模糊度"] = (64, 161)
    d.text((42, 182), "模糊维度", fill=(200, 200, 200), font=f_sm)
    d.text((195, 182), "水平和垂直", fill=(200, 200, 200), font=f_sm)
    d.text((42, 212), "重复边缘像素", fill=(200, 200, 200), font=f_sm)

    d.text((22, 256), "▼ 发光", fill=(225, 225, 225), font=f_md)
    d.text((42, 290), "发光阈值", fill=(200, 200, 200), font=f_sm)
    d.text((195, 290), "62.0%", fill=(79, 166, 255), font=f_sm)
    d.text((42, 320), "发光半径", fill=(200, 200, 200), font=f_sm)
    d.text((195, 320), "45.0", fill=(79, 166, 255), font=f_sm)
    d.text((42, 350), "发光强度", fill=(200, 200, 200), font=f_sm)
    d.text((195, 350), "1.8", fill=(79, 166, 255), font=f_sm)

    # 中间：合成预览
    d.rectangle([346, 74, 980, 470], fill=(15, 15, 18), outline=(60, 60, 60))
    d.rectangle([346, 74, 980, 102], fill=(45, 45, 45))
    d.text((358, 79), "合成: 合成 1", fill=(235, 235, 235), font=f_sm)
    d.text((590, 260), "NEON 2026", fill=(100, 235, 255), font=f_lg)

    # 右侧：效果和预设
    d.rectangle([986, 74, 1274, 470], fill=(35, 35, 35), outline=(60, 60, 60))
    d.rectangle([986, 74, 1274, 102], fill=(45, 45, 45))
    d.text((998, 79), "效果和预设", fill=(235, 235, 235), font=f_sm)
    d.rectangle([1000, 114, 1260, 142], fill=(24, 24, 24), outline=(85, 85, 85))
    d.text((1010, 119), "搜索效果...", fill=(130, 130, 130), font=f_sm)

    # 底部：时间轴
    d.rectangle([6, 476, 1274, 712], fill=(32, 32, 32), outline=(60, 60, 60))
    d.rectangle([6, 476, 1274, 504], fill=(45, 45, 45))
    d.text((18, 481), "时间轴 · 合成 1", fill=(235, 235, 235), font=f_sm)
    d.rectangle([16, 514, 520, 544], fill=(46, 78, 115))
    d.text((30, 520), "1   T  霓虹文字   [模式: 正常]", fill=(235, 235, 235), font=f_sm)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path)
    return targets


def test_local_ocr(img_path: Path) -> None:
    print("=== [1/2] 本地 RapidOCR 测速 ===")
    try:
        from rapidocr_onnxruntime import RapidOCR
    except ImportError:
        print("MISS: rapidocr_onnxruntime 未安装")
        return

    t0 = time.perf_counter()
    ocr = RapidOCR(use_cls=False, intra_op_num_threads=8, det_limit_side_len=640)
    t_init = (time.perf_counter() - t0) * 1000

    import numpy as np
    img_np = np.array(Image.open(img_path))
    crop_np = img_np[70:400, 0:350]
    ocr(crop_np)  # 预热一次

    # 局部小图测速（模拟右键菜单/效果面板）
    t2 = time.perf_counter()
    res_crop, _ = ocr(crop_np)
    t_crop = (time.perf_counter() - t2) * 1000

    # 全图测速
    t1 = time.perf_counter()
    res, _ = ocr(img_np)
    t_full = (time.perf_counter() - t1) * 1000
    print(f"初始化耗时: {t_init:.0f} ms | 局部小图 (350x330): {t_crop:.0f} ms | 1280x720 全图: {t_full:.0f} ms | 识别条目: {len(res or [])}")
    for box, text, score in res_crop or []:
        if any(k in text for k in ("模糊度", "28.5", "发光半径", "45.0")):
            cx = int(sum(p[0] for p in box) / 4)
            cy = int(sum(p[1] for p in box) / 4) + 70
            print(f"  命中: '{text}' (置信度 {score:.2f}) -> 中心 ({cx}, {cy})")


def test_magpie_vision(img_path: Path) -> None:
    print(f"\n=== [2/2] Magpie 视觉测速 ({DEFAULT_MODEL}) ===")
    buf = BytesIO()
    Image.open(img_path).save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    prompt = (
        "这是一张 1280x720 的 After Effects 中文版截图。"
        "请只输出 JSON，不要解释，包含以下字段：\n"
        '{"blur_value": "高斯模糊的模糊度数值", '
        '"glow_radius": "发光半径数值", '
        '"glow_intensity": "发光强度数值", '
        '"layer_name": "时间轴里的图层名", '
        '"blur_label_xy": [x, y]} '
        "其中 blur_label_xy 是“模糊度”文字大概的像素中心坐标。"
    )

    payload = {
        "model": DEFAULT_MODEL,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                ],
            }
        ],
        "temperature": 0,
    }

    t0 = time.perf_counter()
    try:
        with httpx.Client(trust_env=False, timeout=60.0) as client:
            resp = client.post(
                f"{MAGPIE_BASE_URL}/chat/completions",
                headers={"Authorization": f"Bearer {MAGPIE_API_KEY}"},
                json=payload,
            )
        dt = (time.perf_counter() - t0) * 1000
        print(f"HTTP {resp.status_code} | 耗时: {dt:.0f} ms")
        if resp.status_code != 200:
            print("响应:", resp.text[:500])
            return
        data = resp.json()
        content = data["choices"][0]["message"]["content"]
        print("模型回复:\n" + content)
    except Exception as exc:
        print(f"请求失败: {exc}")


if __name__ == "__main__":
    img_path = WORK_DIR / "mock_ae.png"
    targets = build_mock_ae_image(img_path)
    print(f"已生成模拟 AE 截图: {img_path} | 真实参考点: {targets}")
    test_local_ocr(img_path)
    test_magpie_vision(img_path)
