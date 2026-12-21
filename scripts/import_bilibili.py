"""CLI entry point for Step 1: Bilibili / local video -> Wisp Guide (JSON + Markdown)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import DEFAULT_PROFILE, PREFERRED_BROWSER
from core.guide_store import guide_dir
from core.ingest import ingest_video
from core.planner import plan_guide


def main() -> int:
    parser = argparse.ArgumentParser(description="Wisp 备课工具：导入 B 站或本地教程视频生成图文攻略")
    parser.add_argument("source", help="B 站视频链接、BV 号或本地视频文件路径")
    parser.add_argument("--profile", default=DEFAULT_PROFILE, help="软件卡带 (auto / ae / blender / houdini / shader)")
    parser.add_argument("--browser", default=PREFERRED_BROWSER, help="借用登录态的浏览器 (edge / chrome)")
    parser.add_argument("--no-cookies", action="store_true", help="不读取浏览器登录态")
    parser.add_argument("--force-redownload", action="store_true", help="忽略本机视频缓存重新下载")
    parser.add_argument("--no-review", action="store_true", help="跳过二号模型交叉质检")
    args = parser.parse_args()

    def on_progress(stage: str, pct: int, msg: str) -> None:
        print(f"[{pct:3d}%] ({stage}) {msg}", flush=True)

    ingest = ingest_video(
        args.source,
        browser=args.browser,
        use_cookies=not args.no_cookies,
        profile_id=args.profile,
        force_redownload=args.force_redownload,
        progress_cb=on_progress,
    )
    guide = plan_guide(
        ingest,
        profile_id=args.profile,
        progress_cb=on_progress,
        enable_review=not args.no_review,
    )
    folder = guide_dir(guide.id)
    print(f"\n完成！攻略已保存至：{folder}")
    print(f"  - 图文 Markdown: {folder / 'guide.md'}")
    print(f"  - 结构化剧本:    {folder / 'guide.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
