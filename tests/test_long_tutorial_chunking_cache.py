"""Offline 1-hour synthetic timeline stress & regression tests for Stage A (012).

Covers all Stage A acceptance criteria 100% offline with isolated temp WORK_DIR/GUIDES_DIR:
1. 1-hour (3600s) sparse + dense synthetic timeline adaptive chunking:
   - Seamless coverage of [0.0, 3600.0], every chunk <= 600s, dense chunks significantly shorter.
   - Core frames strictly pairwise-disjoint and union == all frames.
   - Cut points prefer operation boundaries (subtitle pause / frame gap).
   - Per-chunk subtitle_slice never sends the full transcript or distant timestamps.
2. Out-of-order concurrent completion + unique step ownership + chronological merge + cross-chunk
   Houdini node dependency audit (resolved cross-chunk `box -> polybevel` & unresolved `ghost_node -> scatter`).
3. Mid-chunk timeout -> atomic save of completed chunks, NEVER publish partial guide.json,
   no auto-retry loop on timeout -> restart resume with ZERO duplicate calls to completed chunks.
4. Cache corruption detection (truncated JSON + tampered payload missing `title`) -> precise rerun
   of ONLY corrupted chunks while intact chunks hit 100% cache.
5. 6-dimensional cache key invalidation (format_version / source / range / input+preprocess /
   model_params / prompts) + end-to-end invalidation on subtitle, frame bytes, model_override,
   prompt, and FRAME_JPEG_QUALITY + `plan_chunks_subset` formal cache reuse by `plan_guide`.
6. Standalone `reviewer.resume_review_guide` (zero planner calls, explicit cross-family vision
   model override `cn:kimi-k3.2-flash`, random spot-check sampling, never auto-upgrades/falls back to Pro on HTTP 500).
7. Default timeout baseline (`config.PLANNER_HTTP_TIMEOUT == 240.0`) & no downgraded `reasoning_effort`.
"""

from __future__ import annotations

import json
import re
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from unittest.mock import patch

from PIL import Image

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import config
import core.guide_store as guide_store
import core.model_settings as ms
import core.planner as planner
import core.reviewer as reviewer
from core.chunk_cache import (
    CHUNK_CACHE_FORMAT_VERSION,
    chunk_cache_dir,
    chunk_cache_file,
    compute_chunk_cache_key,
    inspect_cache_dir,
    sanitize_namespace,
)
from core.chunking import (
    ChunkPlan,
    merge_and_audit_chunks,
    parse_subtitle_lines,
    plan_adaptive_chunks,
    slice_subtitles_for_window,
)
from core.guide_store import load_guide, save_guide
from core.ingest import ExtractedFrame, IngestResult
from core.models import Guide, GuideStep, StepParam, format_timestamp

_CHUNK_LABEL_RE = re.compile(r"第\s*(\d+)\s*/\s*(\d+)\s*段")


def _make_jpeg_frame(path: Path, color: tuple[int, int, int], size: tuple[int, int] = (160, 90)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, color)
    img.save(path, format="JPEG", quality=85)


def _format_sub_ts(sec: float) -> str:
    total = max(0, int(round(sec)))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"[{h:02d}:{m:02d}:{s:02d}]"
    return f"[{m:02d}:{s:02d}]"


class _ChunkAwareGatewayServer:
    """Thread-safe local mock OpenAI-compatible gateway supporting out-of-order delays & timeouts."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []
        self.completion_order: list[int] = []
        self._inflight = 0
        self.max_inflight = 0
        self._responder: Callable[[dict[str, Any]], tuple[int, Any]] | None = None
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(length) if length > 0 else b""
                try:
                    body = json.loads(raw.decode("utf-8")) if raw else {}
                except Exception:
                    body = {}

                user_text = ""
                messages = body.get("messages")
                if isinstance(messages, list) and len(messages) >= 2:
                    content = messages[1].get("content")
                    if isinstance(content, list):
                        user_text = "\n".join(
                            str(blk.get("text") or "")
                            for blk in content
                            if isinstance(blk, dict) and blk.get("type") == "text"
                        )
                    elif isinstance(content, str):
                        user_text = content

                match = _CHUNK_LABEL_RE.search(user_text)
                chunk_idx = int(match.group(1)) if match else None
                total_chunks = int(match.group(2)) if match else None

                req_info = {
                    "path": self.path,
                    "model": body.get("model"),
                    "body_keys": sorted(body.keys()),
                    "body": body,
                    "chunk_index": chunk_idx,
                    "total_chunks": total_chunks,
                    "user_text": user_text,
                    "received_at": time.perf_counter(),
                }
                with parent._lock:
                    parent._inflight += 1
                    if parent._inflight > parent.max_inflight:
                        parent.max_inflight = parent._inflight
                    parent.requests.append(req_info)
                    responder = parent._responder

                try:
                    if responder is None:
                        status, payload = 500, {"error": "no responder configured"}
                    else:
                        status, payload = responder(req_info)
                finally:
                    with parent._lock:
                        parent._inflight -= 1

                if chunk_idx is not None:
                    with parent._lock:
                        parent.completion_order.append(chunk_idx)

                if isinstance(payload, str):
                    wire = json.dumps(
                        {
                            "choices": [{"message": {"content": payload}}],
                            "usage": {"prompt_tokens": 120, "completion_tokens": 80, "total_tokens": 200},
                        },
                        ensure_ascii=False,
                    ).encode("utf-8")
                else:
                    wire = json.dumps(payload, ensure_ascii=False).encode("utf-8")

                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(wire)))
                    self.end_headers()
                    self.wfile.write(wire)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    # Expected when client timed out and closed the socket before handler finished sleeping
                    return

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}/v1"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def set_responder(self, fn: Callable[[dict[str, Any]], tuple[int, Any]]) -> None:
        with self._lock:
            self._responder = fn

    def reset_logs(self) -> None:
        with self._lock:
            self.requests.clear()
            self.completion_order.clear()

    def snapshot_requests(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self.requests)

    def snapshot_completion_order(self) -> list[int]:
        with self._lock:
            return list(self.completion_order)

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


def _build_default_chunk_payload(
    plan: ChunkPlan,
    *,
    extra_steps: list[dict[str, Any]] | None = None,
    step_overrides: list[dict[str, Any]] | None = None,
) -> str:
    """Create a valid planner JSON response for a given ChunkPlan with 2 well-spaced core steps."""
    span = max(2.0, plan.core_end_sec - plan.core_start_sec)
    t1 = round(plan.core_start_sec + span * 0.25, 2)
    t2 = round(plan.core_start_sec + span * 0.70, 2)
    f1 = plan.core_frames[0].rel_path if plan.core_frames else (plan.frames[0].rel_path if plan.frames else "")
    f2 = plan.core_frames[-1].rel_path if plan.core_frames else f1

    steps: list[dict[str, Any]] = [
        {
            "index": 1,
            "title": f"分段{plan.index}前置节点配置",
            "timestamp_sec": t1,
            "action_type": "quick_search",
            "target": f"node_c{plan.index}_a",
            "panel": "Network View",
            "params": [{"name": "divisions", "value": str(plan.index + 1), "note": "合成测试参数"}],
            "instruction": f"在第 {plan.index} 段前半放置并配置首个测试节点。",
            "reason": f"验证第 {plan.index} 段合并排序。",
            "frame_file": f1,
            "needs_review": False,
            "review_note": "",
        },
        {
            "index": 2,
            "title": f"分段{plan.index}参数微调",
            "timestamp_sec": t2,
            "action_type": "hint",
            "target": f"node_c{plan.index}_b",
            "panel": "Parameters",
            "params": [{"name": "scale", "value": f"0.{plan.index}", "note": "可微调"}],
            "instruction": f"在第 {plan.index} 段后半微调几何参数并确认预览。",
            "reason": f"确保第 {plan.index} 段后半覆盖无断层。",
            "frame_file": f2,
            "needs_review": False,
            "review_note": "",
        },
    ]
    if step_overrides:
        for i, override in enumerate(step_overrides):
            if i < len(steps):
                steps[i].update(override)
    if extra_steps:
        steps.extend(extra_steps)

    return json.dumps(
        {
            "summary": f"Houdini 长教程分段 {plan.index} 摘要",
            "prerequisites": ["Houdini 22.0"],
            "warnings": [],
            "steps": steps,
        },
        ensure_ascii=False,
    )


class TestLongTutorialChunkingAndCache(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_work = Path(self._tmp.name)
        self.guides_dir = self.tmp_work / "guides"

        self._work_patch = patch.object(config, "WORK_DIR", self.tmp_work)
        self._guides_patch = patch.object(guide_store, "GUIDES_DIR", self.guides_dir)
        self._work_patch.start()
        self._guides_patch.start()

        self.server = _ChunkAwareGatewayServer()
        self._tracked_urls: list[str] = [self.server.base_url]
        ms.save_settings(
            {
                "base_url": self.server.base_url,
                "api_key": "wb2api-test-long-chunk-secret-8888",
                "planner_model": "cn:deepseek-v4.1-flash",
                "reviewer_model": "cn:kimi-k3.1-pro",
                "advisor_model": "cn:deepseek-v4.1-flash",
                "auto_profile_model": "cn:glm-5.3-flash",
                "strict_channel_lock": True,
            }
        )

    def tearDown(self) -> None:
        self.server.close()
        for url in self._tracked_urls:
            try:
                ms.clear_api_key(url)
            except Exception:
                pass
        self._guides_patch.stop()
        self._work_patch.stop()
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # Helpers to construct synthetic multi-chunk / 1-hour tutorials
    # ------------------------------------------------------------------
    def _build_1h_sparse_dense_timeline(
        self, guide_id: str = "g_1h_stress"
    ) -> tuple[list[ExtractedFrame], str, dict[str, str], float]:
        """Build a 3600s synthetic timeline: sparse [0,900], dense [900,1800], medium [1800,3600]."""
        frames_dir = self.guides_dir / guide_id / "frames"
        frames: list[ExtractedFrame] = []
        frame_ocr: dict[str, str] = {}
        sub_lines: list[str] = []
        frame_seq = 0

        def add_frame(ts: float, ocr_text: str) -> None:
            nonlocal frame_seq
            frame_seq += 1
            label = format_timestamp(ts)
            rel = f"frames/frame_{frame_seq:03d}_{int(ts):04d}s.jpg"
            abs_p = frames_dir / f"frame_{frame_seq:03d}_{int(ts):04d}s.jpg"
            _make_jpeg_frame(abs_p, ((frame_seq * 17) % 250, (frame_seq * 31) % 250, 60), size=(64, 36))
            frames.append(
                ExtractedFrame(
                    timestamp_sec=float(ts),
                    timestamp_label=label,
                    rel_path=rel,
                    abs_path=abs_p,
                )
            )
            frame_ocr[rel] = ocr_text

        # Zone 1: Sparse [0, 900) -> 9 frames (~100s apart), sparse subtitles (~60s apart), light OCR
        for t in range(40, 900, 100):
            add_frame(t, f"Overview Viewport CamPos={t}")
        for t in range(30, 880, 60):
            sub_lines.append(f"{_format_sub_ts(t)} 稀疏开场讲解阶段第{t}秒，展示整体场景结构与构图。")

        # Zone 2: High-density parameter editing [900, 1800)
        # 10 blocks of 90s each: [0..82s] active high-density + [82..90s] explicit 8s operation pause (>= 3s)
        dense_ocr_template = (
            "PolyBevel2.0 Offset=0.045 Divisions=4 FilletShape=Round "
            "CollisionDetect=On LimitOffset=1 Miter=Uniform "
            "AttribWrangle v@N=normalize(@N); f@pscale=fit01(rand(@ptnum),0.2,1.4); "
            "Scatter2.0 ForceTotalCount=12000 RelaxIterations=6 Seed=42 "
            "CopyToPoints PackAndInstance=1 TargetPointAttrib=pscale "
            "MountainNoise Amplitude=0.18 ElementSize=0.65 Roughness=0.52 "
            "Remesh TargetEdgeLength=0.025 Iterations=3 PreserveHardEdges=1"
        )
        for blk in range(10):
            blk_start = 900 + blk * 90
            # 7 dense frames inside [blk_start + 4 .. blk_start + 76] (12s interval)
            for offset in (4, 16, 28, 40, 52, 64, 76):
                ft = blk_start + offset
                add_frame(ft, f"[BLK{blk}@{ft}] " + dense_ocr_template)
            # High-density subtitles every 1.5s inside [blk_start + 1 .. blk_start + 81], leaving >= 8s pause to next block
            st = blk_start + 1.0
            while st <= blk_start + 81.0:
                sub_lines.append(
                    f"{_format_sub_ts(st)} 密集调参块{blk}时刻{int(st)}秒：调整倒角偏移、法线重算、散布密度与噪波振幅参数。"
                )
                st += 1.5

        # Zone 3: Medium [1800, 3600] -> frames every ~45s, moderate OCR & subtitles with 6s pauses every 180s
        for seg in range(10):
            seg_start = 1800 + seg * 180
            for offset in (15, 60, 105, 150):
                ft = seg_start + offset
                if ft <= 3590:
                    add_frame(ft, f"MaterialX Shader Roughness=0.25 Metallic=0.8 IOR=1.45 Frame={ft} LightingRig=Dome")
            st = seg_start + 4.0
            while st <= seg_start + 172.0:
                sub_lines.append(
                    f"{_format_sub_ts(st)} 中速材质灯光阶段{int(st)}秒：配置 Karma 渲染器与环境光贴图。"
                )
                st += 10.0

        return frames, "\n".join(sub_lines), frame_ocr, 3600.0

    def _build_synthetic_ingest(
        self,
        guide_id: str,
        *,
        duration_sec: float = 3600.0,
        frame_interval_sec: float = 100.0,
        profile_id: str = "houdini",
    ) -> IngestResult:
        """Build a real on-disk IngestResult with distinct JPEGs and timestamped subtitles."""
        guide_folder = self.guides_dir / guide_id
        frames_dir = guide_folder / "frames"
        frames_dir.mkdir(parents=True, exist_ok=True)

        frames: list[ExtractedFrame] = []
        frame_ocr: dict[str, str] = {}
        sub_lines: list[str] = []

        t = max(20.0, frame_interval_sec * 0.4)
        idx = 0
        while t < duration_sec - 5.0:
            idx += 1
            label = format_timestamp(t)
            rel = f"frames/frame_{idx:03d}_{int(t):04d}s.jpg"
            abs_p = frames_dir / f"frame_{idx:03d}_{int(t):04d}s.jpg"
            _make_jpeg_frame(abs_p, ((idx * 23) % 240 + 10, (idx * 41) % 240 + 10, 75))
            frames.append(
                ExtractedFrame(
                    timestamp_sec=round(t, 2),
                    timestamp_label=label,
                    rel_path=rel,
                    abs_path=abs_p,
                )
            )
            frame_ocr[rel] = f"NodeParam_{idx} Offset=0.{idx:02d} Divisions={idx % 6 + 1}"
            sub_lines.append(
                f"{_format_sub_ts(t)} 时刻 {int(t)} 秒操作：配置第 {idx} 组 Houdini 节点与参数。"
            )
            t += frame_interval_sec

        return IngestResult(
            guide_id=guide_id,
            guide_folder=guide_folder,
            title=f"Houdini 长教程合成压测 ({int(duration_sec)}s)",
            source_url=f"https://example.com/{guide_id}",
            uploader="wisp_qa",
            duration_sec=duration_sec,
            subtitle_source="synthetic_srt",
            subtitles_text="\n".join(sub_lines),
            frames=frames,
            frame_ocr=frame_ocr,
            resolved_profile_id=profile_id,
        )

    # ==================================================================
    # 1. 1-hour (3600s) sparse + dense synthetic timeline adaptive chunking
    # ==================================================================
    def test_1_one_hour_sparse_and_dense_adaptive_chunking(self) -> None:
        frames, full_subtitles, frame_ocr, duration_sec = self._build_1h_sparse_dense_timeline()
        plans = plan_adaptive_chunks(frames, full_subtitles, frame_ocr, duration_sec)

        self.assertGreaterEqual(len(plans), 12, "1-hour mixed timeline should split into >= 12 chunks")

        # 1a. Seamless contiguous coverage of [0.0, 3600.0] and every chunk <= 600s
        self.assertAlmostEqual(plans[0].core_start_sec, 0.0, places=3)
        self.assertAlmostEqual(plans[-1].core_end_sec, 3600.0, places=3)
        for i, cp in enumerate(plans):
            self.assertEqual(cp.index, i + 1)
            span = cp.core_end_sec - cp.core_start_sec
            self.assertGreater(span, 0.0)
            self.assertLessEqual(span, 600.0 + 1e-6, f"chunk {cp.index} exceeded 600s: {span}s")
            if i > 0:
                self.assertAlmostEqual(
                    cp.core_start_sec,
                    plans[i - 1].core_end_sec,
                    places=6,
                    msg=f"gap/overlap between chunk {i} and {i + 1}",
                )

        # 1b. Dense region [900, 1800] chunks must be significantly shorter than sparse region [0, 900] chunks
        sparse_durations = [
            cp.core_end_sec - cp.core_start_sec
            for cp in plans
            if cp.core_end_sec <= 900.0 + 30.0
        ]
        dense_durations = [
            cp.core_end_sec - cp.core_start_sec
            for cp in plans
            if cp.core_start_sec >= 900.0 - 15.0 and cp.core_end_sec <= 1800.0 + 15.0
        ]
        self.assertGreaterEqual(len(sparse_durations), 2)
        self.assertGreaterEqual(len(dense_durations), 5)
        avg_sparse = sum(sparse_durations) / len(sparse_durations)
        avg_dense = sum(dense_durations) / len(dense_durations)
        self.assertLess(
            avg_dense,
            avg_sparse * 0.65,
            f"dense chunks should adaptively shrink (avg_dense={avg_dense:.1f}s vs avg_sparse={avg_sparse:.1f}s)",
        )
        self.assertLess(max(dense_durations), avg_sparse)

        # 1c. All core_frames strictly pairwise disjoint and union == full frame set
        seen_paths: set[str] = set()
        total_core_frames = 0
        for i, cp in enumerate(plans):
            is_last = i == len(plans) - 1
            for f in cp.core_frames:
                self.assertNotIn(f.rel_path, seen_paths, f"duplicate core frame {f.rel_path}")
                seen_paths.add(f.rel_path)
                total_core_frames += 1
                self.assertGreaterEqual(f.timestamp_sec, cp.core_start_sec - 1e-6)
                if is_last:
                    self.assertLessEqual(f.timestamp_sec, cp.core_end_sec + 1e-6)
                else:
                    self.assertLess(f.timestamp_sec, cp.core_end_sec + 1e-6)
        self.assertEqual(total_core_frames, len(frames))
        self.assertEqual(seen_paths, {f.rel_path for f in frames})

        # 1d. Cut points prefer operation boundaries (subtitle pause / frame gap)
        parsed_subs = parse_subtitle_lines(full_subtitles)
        sub_ts = [ts for ts, _ in parsed_subs]
        boundary_hits = 0
        non_last_cuts = plans[:-1]
        for cp in non_last_cuts:
            cut_t = cp.core_end_sec
            has_boundary_reason = ("subtitle_pause" in cp.cut_reason) or ("frame_gap" in cp.cut_reason)
            # Also verify actual subtitle gap straddling cut_t
            left_subs = [t for t in sub_ts if t <= cut_t]
            right_subs = [t for t in sub_ts if t > cut_t]
            sub_gap = (right_subs[0] - left_subs[-1]) if (left_subs and right_subs) else 0.0
            if has_boundary_reason or sub_gap >= 2.0:
                boundary_hits += 1
        self.assertGreaterEqual(
            boundary_hits,
            int(len(non_last_cuts) * 0.8),
            f"Expected >=80% cuts on operation boundaries, got {boundary_hits}/{len(non_last_cuts)}",
        )

        # 1e. Per-chunk subtitle_slice NEVER sends the full transcript or distant-time subtitles
        full_len = len(full_subtitles)
        for cp in plans:
            self.assertLess(
                len(cp.subtitle_slice),
                full_len * 0.25,
                f"chunk {cp.index} subtitle_slice unexpectedly large ({len(cp.subtitle_slice)} vs {full_len})",
            )
            slice_parsed = parse_subtitle_lines(cp.subtitle_slice)
            for ts, _line in slice_parsed:
                self.assertGreaterEqual(
                    ts,
                    cp.window_start_sec - 1e-3,
                    f"chunk {cp.index} leaked earlier subtitle @{ts}s (win_start={cp.window_start_sec}s)",
                )
                self.assertLessEqual(
                    ts,
                    cp.window_end_sec + 1e-3,
                    f"chunk {cp.index} leaked later subtitle @{ts}s (win_end={cp.window_end_sec}s)",
                )

        # Spot-check distant markers explicitly absent
        self.assertNotIn("中速材质灯光阶段", plans[0].subtitle_slice)
        self.assertNotIn("稀疏开场讲解阶段", plans[-1].subtitle_slice)

        # Bonus: untimestamped transcript in multi-chunk mode also never duplicates whole text
        untimed = "\n".join(f"无时间戳第 {i} 行讲解内容" for i in range(200))
        s1 = slice_subtitles_for_window(
            untimed, 0.0, 300.0, total_duration_sec=3600.0, is_single_chunk=False
        )
        self.assertTrue(s1)
        self.assertLess(len(s1), len(untimed) * 0.25)

    # ==================================================================
    # 2. Out-of-order completion + unique ownership + merge sort + cross-chunk dependency audit
    # ==================================================================
    def test_2_out_of_order_merge_oob_filter_and_cross_chunk_dependencies(self) -> None:
        ingest = self._build_synthetic_ingest(
            "g_ooo_dep_01", duration_sec=1500.0, frame_interval_sec=80.0, profile_id="houdini"
        )
        plans = plan_adaptive_chunks(
            ingest.frames, ingest.subtitles_text, ingest.frame_ocr, ingest.duration_sec
        )
        self.assertGreaterEqual(len(plans), 4, "Need >= 4 chunks for out-of-order & dependency test")
        plan_by_idx = {p.index: p for p in plans}

        # Deliberate out-of-order delays: later chunks return significantly earlier than chunk 1 & 2
        delays = {1: 0.28, 2: 0.16, 3: 0.01, 4: 0.05}

        def responder(req: dict[str, Any]) -> tuple[int, Any]:
            c_idx = int(req["chunk_index"] or 1)
            time.sleep(delays.get(c_idx, 0.01))
            cp = plan_by_idx[c_idx]

            if c_idx == 1:
                return 200, _build_default_chunk_payload(
                    cp,
                    step_overrides=[
                        {
                            "title": "创建基础 Box 几何体",
                            "expected_state": {
                                "required": {"node_types": ["box"]},
                            },
                        }
                    ],
                )
            if c_idx == 2:
                # Inject 1 out-of-bounds step belonging deep inside chunk 1's core range (> 3s OOB)
                oob_ts = round(max(10.0, plan_by_idx[1].core_end_sec - 30.0), 2)
                oob_step = {
                    "index": 99,
                    "title": "误输出的前文参考区越界重复步",
                    "timestamp_sec": oob_ts,
                    "action_type": "hint",
                    "target": "box_duplicate",
                    "panel": "Network View",
                    "params": [],
                    "instruction": "这条步骤落在第 1 段核心区间，应被唯一归属过滤剔除。",
                    "frame_file": plan_by_idx[1].core_frames[-1].rel_path,
                    "needs_review": False,
                    "review_note": "",
                }
                # Cross-chunk resolved dependency: box (chunk 1) -> polybevel (chunk 2)
                return 200, _build_default_chunk_payload(
                    cp,
                    step_overrides=[
                        {
                            "title": "连接 PolyBevel 倒角",
                            "expected_state": {
                                "required": {
                                    "node_types": ["polybevel"],
                                    "connections": [
                                        {
                                            "from_type": "box",
                                            "from_output": 0,
                                            "to_type": "polybevel",
                                            "to_input": 0,
                                        }
                                    ],
                                }
                            },
                        }
                    ],
                    extra_steps=[oob_step],
                )
            if c_idx == 3:
                # Cross-chunk UNRESOLVED upstream dependency: ghost_node -> scatter
                return 200, _build_default_chunk_payload(
                    cp,
                    step_overrides=[
                        {
                            "title": "在未定义节点后连接 Scatter",
                            "expected_state": {
                                "required": {
                                    "node_types": ["scatter"],
                                    "connections": [
                                        {
                                            "from_type": "ghost_node",
                                            "from_output": 0,
                                            "to_type": "scatter",
                                            "to_input": 0,
                                        }
                                    ],
                                }
                            },
                        }
                    ],
                )
            return 200, _build_default_chunk_payload(cp)

        self.server.set_responder(responder)
        report: dict[str, Any] = {}
        guide = planner.plan_guide(
            ingest,
            profile_id="houdini",
            enable_review=False,
            max_concurrency=3,
            use_cache=True,
            run_report_out=report,
        )

        # Verify actual out-of-order completion occurred
        comp_order = self.server.snapshot_completion_order()
        self.assertEqual(sorted(comp_order), [p.index for p in plans])
        self.assertNotEqual(comp_order, sorted(comp_order), f"Expected out-of-order completion, got {comp_order}")

        # Verify wire-level subtitle slicing: chunk 1 never receives last chunk's subtitles & vice versa
        req_by_chunk = {int(r["chunk_index"] or 0): r for r in self.server.snapshot_requests()}
        first_chunk_sub = f"时刻 {int(plans[0].core_frames[0].timestamp_sec)} 秒操作"
        last_chunk_sub = f"时刻 {int(plans[-1].core_frames[-1].timestamp_sec)} 秒操作"
        self.assertIn(first_chunk_sub, req_by_chunk[1]["user_text"])
        self.assertNotIn(last_chunk_sub, req_by_chunk[1]["user_text"])
        self.assertIn(last_chunk_sub, req_by_chunk[plans[-1].index]["user_text"])
        self.assertNotIn(first_chunk_sub, req_by_chunk[plans[-1].index]["user_text"])

        # Strict chronological ordering & consecutive 1..M indexing, no missing chunks
        timestamps = [s.timestamp_sec for s in guide.steps]
        self.assertEqual(timestamps, sorted(timestamps))
        self.assertEqual([s.index for s in guide.steps], list(range(1, len(guide.steps) + 1)))
        self.assertEqual(len(guide.steps), len(plans) * 2)

        # OOB duplicate step was filtered out
        titles = [s.title for s in guide.steps]
        self.assertNotIn("误输出的前文参考区越界重复步", titles)
        merge_audit = report["merge_audit"]
        self.assertGreaterEqual(merge_audit["out_of_bounds_dropped"], 1)
        self.assertEqual(merge_audit["empty_chunks"], [])

        # Cross-chunk dependencies detected: both resolved (box->polybevel) and unresolved (ghost_node->scatter)
        deps = merge_audit["cross_chunk_dependencies"]
        resolved_match = [
            d
            for d in deps
            if d["from_type"] == "box"
            and d["to_type"] == "polybevel"
            and d["status"] == "resolved_cross_chunk"
            and d["defined_in_chunk"] == 1
        ]
        unresolved_match = [
            d
            for d in deps
            if d["from_type"] == "ghost_node"
            and d["to_type"] == "scatter"
            and d["status"] == "unresolved_upstream"
            and d["defined_in_chunk"] is None
        ]
        self.assertEqual(len(resolved_match), 1, f"Missing resolved cross-chunk dep in {deps}")
        self.assertEqual(len(unresolved_match), 1, f"Missing unresolved upstream dep in {deps}")
        self.assertEqual(merge_audit["unresolved_dependency_count"], 1)

        # Clear warning recorded on guide
        self.assertTrue(
            any("跨段上游节点依赖" in w for w in guide.warnings),
            f"Expected cross-chunk dependency warning in {guide.warnings}",
        )

    # ==================================================================
    # 3. Mid-chunk timeout -> atomic save, NO partial guide.json -> resume with ZERO duplicate calls
    # ==================================================================
    def test_3_mid_chunk_timeout_atomic_cache_and_zero_duplicate_resume(self) -> None:
        # Full 1-hour (3600s) synthetic timeline (~12 chunks)
        ingest = self._build_synthetic_ingest(
            "g_1h_timeout_resume", duration_sec=3600.0, frame_interval_sec=100.0, profile_id="houdini"
        )
        plans = plan_adaptive_chunks(
            ingest.frames, ingest.subtitles_text, ingest.frame_ocr, ingest.duration_sec
        )
        self.assertGreaterEqual(len(plans), 6)
        plan_by_idx = {p.index: p for p in plans}
        failing_chunk_idx = len(plans) // 2  # middle chunk

        release_timeout_event = threading.Event()
        timeout_enabled = True

        def responder(req: dict[str, Any]) -> tuple[int, Any]:
            c_idx = int(req["chunk_index"] or 1)
            if timeout_enabled and c_idx == failing_chunk_idx:
                # Hold longer than timeout_sec=0.4 so httpx raises ReadTimeout; release fast once test resumes
                release_timeout_event.wait(timeout=1.5)
                return 200, _build_default_chunk_payload(plan_by_idx[c_idx])
            return 200, _build_default_chunk_payload(plan_by_idx[c_idx])

        self.server.set_responder(responder)

        # Round 1: middle chunk times out; all other chunks succeed & atomically save to chunk_cache
        try:
            with self.assertRaises(RuntimeError) as ctx:
                planner.plan_guide(
                    ingest,
                    profile_id="houdini",
                    enable_review=False,
                    timeout_sec=0.4,
                    max_concurrency=3,
                    use_cache=True,
                )
        finally:
            release_timeout_event.set()

        err_msg = str(ctx.exception)
        self.assertIn(f"第 {failing_chunk_idx}/{len(plans)} 段", err_msg)
        self.assertIn("不会发布残缺笔记", err_msg)

        # Partial guide.json MUST NOT be created/published
        guide_json_path = ingest.guide_folder / "guide.json"
        self.assertFalse(guide_json_path.exists(), "Partial guide.json must never be published on chunk failure")

        # Failed chunk must be requested EXACTLY ONCE (no automatic retry loop on timeout)
        round1_reqs = self.server.snapshot_requests()
        req_counts: dict[int, int] = {}
        for r in round1_reqs:
            ci = int(r["chunk_index"] or 0)
            req_counts[ci] = req_counts.get(ci, 0) + 1
        self.assertEqual(
            req_counts.get(failing_chunk_idx, 0),
            1,
            f"Timed-out chunk {failing_chunk_idx} must not auto-retry (counts={req_counts})",
        )

        # All other N-1 chunks are atomically persisted in chunk_cache with ZERO residual .tmp files
        cdir = chunk_cache_dir(ingest.guide_id)
        self.assertTrue(cdir.is_dir())
        leftover_tmps = [p.name for p in cdir.iterdir() if ".tmp" in p.name or p.name.startswith(".")]
        self.assertEqual(leftover_tmps, [], f"Residual temp files found: {leftover_tmps}")

        cached_summary = inspect_cache_dir(cdir)
        cached_indices = {item["chunk_index"] for item in cached_summary if item["status"] == "ok"}
        expected_saved = {p.index for p in plans if p.index != failing_chunk_idx}
        self.assertEqual(cached_indices, expected_saved)

        # Round 2: "Restart & resume" (timeout resolved) -> ZERO duplicate calls for already completed chunks
        timeout_enabled = False
        self.server.reset_logs()
        resume_report: dict[str, Any] = {}
        guide = planner.plan_guide(
            ingest,
            profile_id="houdini",
            enable_review=False,
            timeout_sec=5.0,
            max_concurrency=3,
            use_cache=True,
            run_report_out=resume_report,
        )

        round2_reqs = self.server.snapshot_requests()
        self.assertEqual(
            len(round2_reqs),
            1,
            f"Resume should only request the 1 previously failed chunk, got {len(round2_reqs)} requests",
        )
        self.assertEqual(round2_reqs[0]["chunk_index"], failing_chunk_idx)

        cache_stats = resume_report["cache_stats"]
        self.assertEqual(set(cache_stats["cache_hits"]), expected_saved)
        self.assertEqual(cache_stats["executed_chunks"], [failing_chunk_idx])

        # Final published guide.json is complete, chronologically ordered, and has no empty chunks
        self.assertTrue(guide_json_path.exists())
        reloaded = load_guide(ingest.guide_id)
        self.assertEqual(len(reloaded.steps), len(plans) * 2)
        ts_list = [s.timestamp_sec for s in reloaded.steps]
        self.assertEqual(ts_list, sorted(ts_list))
        self.assertEqual(resume_report["merge_audit"]["empty_chunks"], [])

    # ==================================================================
    # 4. Cache corruption detection & precise rerun of ONLY corrupted chunks
    # ==================================================================
    def test_4_cache_corruption_detection_and_precise_rerun(self) -> None:
        ingest = self._build_synthetic_ingest(
            "g_corrupt_01", duration_sec=1500.0, frame_interval_sec=80.0, profile_id="houdini"
        )
        plans = plan_adaptive_chunks(
            ingest.frames, ingest.subtitles_text, ingest.frame_ocr, ingest.duration_sec
        )
        self.assertGreaterEqual(len(plans), 4)
        plan_by_idx = {p.index: p for p in plans}

        self.server.set_responder(
            lambda req: (200, _build_default_chunk_payload(plan_by_idx[int(req["chunk_index"] or 1)]))
        )

        # Initial full run populates all chunk cache files
        planner.plan_guide(
            ingest, profile_id="houdini", enable_review=False, max_concurrency=3, use_cache=True
        )
        cdir = chunk_cache_dir(ingest.guide_id)
        ns = sanitize_namespace("cn:deepseek-v4.1-flash")

        # Corrupt chunk 1: truncate into broken JSON
        c1_path = chunk_cache_file(cdir, 1, namespace=ns)
        c1_path.write_text('{"format_version": "2026-12-26.v1", "payload": {"steps": [', encoding="utf-8")

        # Tamper chunk 2: valid JSON & cache_key, but remove required `title` from step 1
        c2_path = chunk_cache_file(cdir, 2, namespace=ns)
        c2_data = json.loads(c2_path.read_text(encoding="utf-8"))
        c2_data["payload"]["steps"][0].pop("title", None)
        c2_path.write_text(json.dumps(c2_data, ensure_ascii=False, indent=2), encoding="utf-8")

        # Re-run: ONLY chunks 1 and 2 must be re-executed; all intact chunks hit 100% cache
        self.server.reset_logs()
        report: dict[str, Any] = {}
        guide = planner.plan_guide(
            ingest,
            profile_id="houdini",
            enable_review=False,
            max_concurrency=3,
            use_cache=True,
            run_report_out=report,
        )

        rerun_indices = sorted(int(r["chunk_index"] or 0) for r in self.server.snapshot_requests())
        self.assertEqual(rerun_indices, [1, 2])
        self.assertEqual(sorted(report["cache_stats"]["executed_chunks"]), [1, 2])
        self.assertEqual(report["cache_stats"]["cache_misses"].get(1), "corrupted_json")
        self.assertEqual(report["cache_stats"]["cache_misses"].get(2), "invalid_payload")
        intact_expected = [p.index for p in plans if p.index not in (1, 2)]
        self.assertEqual(sorted(report["cache_stats"]["cache_hits"]), intact_expected)
        self.assertEqual(len(guide.steps), len(plans) * 2)

        # Third run immediately after repair -> 100% cache hit, 0 model requests
        self.server.reset_logs()
        planner.plan_guide(
            ingest, profile_id="houdini", enable_review=False, max_concurrency=3, use_cache=True
        )
        self.assertEqual(len(self.server.snapshot_requests()), 0)

    # ==================================================================
    # 5. 6-dimensional cache key invalidation + plan_chunks_subset reuse
    # ==================================================================
    def test_5a_six_dimensional_cache_key_unit_invalidation(self) -> None:
        base_kwargs: dict[str, Any] = {
            "source_fingerprint": "src_fp_abc123",
            "chunk_index": 2,
            "core_start_sec": 300.0,
            "core_end_sec": 600.0,
            "window_start_sec": 290.0,
            "window_end_sec": 612.0,
            "frame_fingerprints": [("frames/f1.jpg", "sha_f1"), ("frames/f2.jpg", "sha_f2")],
            "subtitle_slice": "[05:10] 添加 PolyBevel 节点",
            "ocr_slice": "Offset=0.05 Divisions=3",
            "profile_id": "houdini",
            "preprocess_params": {"frame_jpeg_quality": 86, "tile": [720, 405]},
            "model": "cn:deepseek-v4.1-flash",
            "temperature": 0.1,
            "reasoning_effort": None,
            "system_prompt": "system prompt v1",
            "user_text": "user text v1",
            "format_version": CHUNK_CACHE_FORMAT_VERSION,
        }
        base_key = compute_chunk_cache_key(**base_kwargs)
        # Determinism check (same content, reordered dict keys)
        reordered = dict(base_kwargs)
        reordered["preprocess_params"] = {"tile": [720, 405], "frame_jpeg_quality": 86}
        self.assertEqual(compute_chunk_cache_key(**reordered), base_key)

        # Mutate each of the 6 dimensions and verify key changes every time
        mutations: list[tuple[str, dict[str, Any]]] = [
            ("1_format_version", {"format_version": "2026-12-26.v2"}),
            ("2_source_fingerprint", {"source_fingerprint": "src_fp_changed"}),
            ("3_range_core_end", {"core_end_sec": 605.0}),
            ("4a_frame_bytes", {"frame_fingerprints": [("frames/f1.jpg", "sha_f1_NEW"), ("frames/f2.jpg", "sha_f2")]}),
            ("4b_subtitle_slice", {"subtitle_slice": "[05:10] 添加 PolyExtrude 节点"}),
            ("4c_ocr_slice", {"ocr_slice": "Offset=0.08 Divisions=3"}),
            ("4d_preprocess_params", {"preprocess_params": {"frame_jpeg_quality": 70, "tile": [720, 405]}}),
            ("5a_model", {"model": "cn:glm-5.3-flash"}),
            ("5b_temperature", {"temperature": 0.2}),
            ("5c_reasoning_effort", {"reasoning_effort": "high"}),
            ("6a_system_prompt", {"system_prompt": "system prompt v2"}),
            ("6b_user_text", {"user_text": "user text v2"}),
        ]
        for label, delta in mutations:
            mutated = dict(base_kwargs)
            mutated.update(delta)
            new_key = compute_chunk_cache_key(**mutated)
            self.assertNotEqual(new_key, base_key, f"Dimension '{label}' did not invalidate cache key")

    def test_5b_end_to_end_invalidation_on_inputs_model_prompt_preprocess(self) -> None:
        ingest = self._build_synthetic_ingest(
            "g_inval_6d", duration_sec=1200.0, frame_interval_sec=80.0, profile_id="houdini"
        )
        plans = plan_adaptive_chunks(
            ingest.frames, ingest.subtitles_text, ingest.frame_ocr, ingest.duration_sec
        )
        self.assertGreaterEqual(len(plans), 4)
        plan_by_idx = {p.index: p for p in plans}
        self.server.set_responder(
            lambda req: (200, _build_default_chunk_payload(plan_by_idx[int(req["chunk_index"] or 1)]))
        )

        # Baseline cached run with explicit namespace so model_override change tests cache_key itself too
        base_report: dict[str, Any] = {}
        planner.plan_guide(
            ingest,
            profile_id="houdini",
            enable_review=False,
            cache_namespace="shared_ns",
            run_report_out=base_report,
        )
        self.assertEqual(len(self.server.snapshot_requests()), len(plans))

        # Immediate repeat -> 0 requests (100% cache hit)
        self.server.reset_logs()
        planner.plan_guide(ingest, profile_id="houdini", enable_review=False, cache_namespace="shared_ns")
        self.assertEqual(len(self.server.snapshot_requests()), 0)

        # (1) Change subtitle content -> triggers re-run with key_mismatch
        ingest_sub = IngestResult(
            **{
                **ingest.__dict__,
                "subtitles_text": ingest.subtitles_text.replace("配置第 3 组", "修改后第 3 组"),
            }
        )
        self.server.reset_logs()
        rep_sub: dict[str, Any] = {}
        planner.plan_guide(
            ingest_sub, profile_id="houdini", enable_review=False, cache_namespace="shared_ns", run_report_out=rep_sub
        )
        self.assertGreater(len(self.server.snapshot_requests()), 0)
        self.assertIn("key_mismatch", rep_sub["cache_stats"]["cache_misses"].values())

        # (2) Change frame image bytes on disk -> triggers re-run with key_mismatch
        target_frame = ingest_sub.frames[len(ingest_sub.frames) // 2]
        _make_jpeg_frame(target_frame.abs_path, (250, 10, 10))
        self.server.reset_logs()
        rep_img: dict[str, Any] = {}
        planner.plan_guide(
            ingest_sub, profile_id="houdini", enable_review=False, cache_namespace="shared_ns", run_report_out=rep_img
        )
        self.assertGreater(len(self.server.snapshot_requests()), 0)
        self.assertIn("key_mismatch", rep_img["cache_stats"]["cache_misses"].values())

        # (3) Change model_override (even with same cache_namespace!) -> key_mismatch + calls new model
        self.server.reset_logs()
        rep_model: dict[str, Any] = {}
        planner.plan_guide(
            ingest_sub,
            profile_id="houdini",
            enable_review=False,
            model_override="cn:glm-5.3-flash",
            cache_namespace="shared_ns",
            run_report_out=rep_model,
        )
        reqs_model = self.server.snapshot_requests()
        self.assertEqual(len(reqs_model), len(plans))
        self.assertTrue(all(r["model"] == "cn:glm-5.3-flash" for r in reqs_model))
        self.assertIn("key_mismatch", rep_model["cache_stats"]["cache_misses"].values())

        # (4) Change system prompt -> triggers re-run with key_mismatch
        orig_prompt_fn = planner._build_system_prompt
        self.server.reset_logs()
        rep_prompt: dict[str, Any] = {}
        with patch.object(
            planner,
            "_build_system_prompt",
            side_effect=lambda prof, chunk_note="": orig_prompt_fn(prof, chunk_note) + "\n# prompt-rev-2",
        ):
            planner.plan_guide(
                ingest_sub,
                profile_id="houdini",
                enable_review=False,
                model_override="cn:glm-5.3-flash",
                cache_namespace="shared_ns",
                run_report_out=rep_prompt,
            )
        self.assertEqual(len(self.server.snapshot_requests()), len(plans))
        self.assertIn("key_mismatch", rep_prompt["cache_stats"]["cache_misses"].values())

        # (5) Change preprocessing parameters on config ONLY (verifies no static value binding in planner)
        self.server.reset_logs()
        rep_pre: dict[str, Any] = {}
        with patch.object(config, "FRAME_JPEG_QUALITY", 72):
            planner.plan_guide(
                ingest_sub,
                profile_id="houdini",
                enable_review=False,
                model_override="cn:glm-5.3-flash",
                cache_namespace="shared_ns",
                run_report_out=rep_pre,
            )
        self.assertEqual(len(self.server.snapshot_requests()), len(plans))
        self.assertIn("key_mismatch", rep_pre["cache_stats"]["cache_misses"].values())

        self.server.reset_logs()
        rep_tile: dict[str, Any] = {}
        with patch.object(config, "CONTACT_SHEET_TILE_SIZE", (640, 360)):
            planner.plan_guide(
                ingest_sub,
                profile_id="houdini",
                enable_review=False,
                model_override="cn:glm-5.3-flash",
                cache_namespace="shared_ns",
                run_report_out=rep_tile,
            )
        self.assertEqual(len(self.server.snapshot_requests()), len(plans))
        self.assertIn("key_mismatch", rep_tile["cache_stats"]["cache_misses"].values())

    def test_5c_plan_chunks_subset_reused_by_plan_guide_zero_duplicate(self) -> None:
        ingest = self._build_synthetic_ingest(
            "g_subset_reuse", duration_sec=1200.0, frame_interval_sec=80.0, profile_id="houdini"
        )
        plans = plan_adaptive_chunks(
            ingest.frames, ingest.subtitles_text, ingest.frame_ocr, ingest.duration_sec
        )
        self.assertGreaterEqual(len(plans), 4)
        plan_by_idx = {p.index: p for p in plans}
        self.server.set_responder(
            lambda req: (200, _build_default_chunk_payload(plan_by_idx[int(req["chunk_index"] or 1)]))
        )

        subset_indices = [1, 3]
        subset_out = planner.plan_chunks_subset(
            ingest,
            subset_indices,
            profile_id="houdini",
            model_override="cn:deepseek-v4.1-flash",
            max_concurrency=3,
            use_cache=True,
        )
        self.assertEqual(sorted(subset_out["results"].keys()), subset_indices)
        self.assertEqual(
            sorted(int(r["chunk_index"] or 0) for r in self.server.snapshot_requests()),
            subset_indices,
        )
        self.assertFalse((ingest.guide_folder / "guide.json").exists())

        # Now run full plan_guide with the same model: chunks 1 & 3 MUST be reused with ZERO duplicate requests
        self.server.reset_logs()
        full_report: dict[str, Any] = {}
        guide = planner.plan_guide(
            ingest,
            profile_id="houdini",
            model_override="cn:deepseek-v4.1-flash",
            enable_review=False,
            max_concurrency=3,
            use_cache=True,
            run_report_out=full_report,
        )

        expected_remaining = [p.index for p in plans if p.index not in subset_indices]
        actual_requested = sorted(int(r["chunk_index"] or 0) for r in self.server.snapshot_requests())
        self.assertEqual(actual_requested, expected_remaining)
        self.assertEqual(sorted(full_report["cache_stats"]["cache_hits"]), subset_indices)
        self.assertEqual(sorted(full_report["cache_stats"]["executed_chunks"]), expected_remaining)
        self.assertEqual(len(guide.steps), len(plans) * 2)

    # ==================================================================
    # 6. Standalone resume_review_guide (0 planner calls, cross-family override,
    #    random spot-check sampling, never auto-upgrades/falls back to Pro)
    # ==================================================================
    def test_6_standalone_resume_review_model_override_sampling_and_no_pro_fallback(self) -> None:
        guide_id = "g_resume_review_01"
        gdir = self.guides_dir / guide_id
        frames_dir = gdir / "frames"
        frames_dir.mkdir(parents=True, exist_ok=True)
        for i in range(1, 7):
            _make_jpeg_frame(frames_dir / f"frame_{i:03d}_00m{i * 10:02d}s.jpg", (40 + i * 20, 60, 90))

        steps = [
            GuideStep(
                index=i,
                title=f"步骤 {i}",
                timestamp_sec=float(i * 10),
                action_type="quick_search",
                target=f"op_{i}",
                panel="Parameters",
                params=[StepParam(name="offset", value="未看清" if i == 2 else f"0.{i}")],
                instruction=f"执行第 {i} 步操作。",
                frame_file=f"frames/frame_{i:03d}_00m{i * 10:02d}s.jpg",
                needs_review=(i == 2),
                review_note="偏移数值模糊" if i == 2 else "",
            )
            for i in range(1, 7)
        ]
        guide = Guide(
            id=guide_id,
            profile_id="houdini",
            software_name="SideFX Houdini",
            title="独立续审验证教程",
            duration_sec=80.0,
            model_used="cn:deepseek-v4.1-flash",
            steps=steps,
        )
        save_guide(guide)

        # 6a. Success path with explicit cross-family model `cn:kimi-k3.2-flash` + 2 random samples
        review_payload = json.dumps(
            {
                "score": 93,
                "coverage_note": "已复核标黄步骤与随机抽样步骤，补齐偏移参数。",
                "remove_indices": [],
                "patches": [
                    {
                        "index": 2,
                        "params": [{"name": "offset", "value": "0.08", "note": "复核确认"}],
                        "needs_review": False,
                        "review_note": "",
                    }
                ],
                "add_steps": [],
                "remaining_issues": [],
            },
            ensure_ascii=False,
        )
        self.server.set_responder(lambda _req: (200, review_payload))
        self.server.reset_logs()

        with patch.object(
            planner,
            "_call_vision_model_with_meta",
            side_effect=AssertionError("resume_review_guide must never call planner"),
        ):
            reviewed = reviewer.resume_review_guide(
                guide_id,
                reviewer_model_override="cn:kimi-k3.2-flash",
                sample_extra_count=2,
                sample_seed=42,
            )

        reqs = self.server.snapshot_requests()
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0]["model"], "cn:kimi-k3.2-flash")
        self.assertNotIn("reasoning_effort", reqs[0]["body"])
        self.assertEqual(reviewed.audit["status"], "ok")
        self.assertEqual(reviewed.audit["score"], 93)
        self.assertEqual(reviewed.audit["reviewer_model"], "cn:kimi-k3.2-flash")

        sampled = reviewed.audit["sampled_step_indices"]
        self.assertEqual(len(sampled), 2)
        self.assertNotIn(2, sampled, "Random sampling should pick from unflagged steps")
        self.assertTrue(set(sampled).issubset({1, 3, 4, 5, 6}))

        # Verify patched param persisted on disk
        reloaded = load_guide(guide_id)
        step2 = next(s for s in reloaded.steps if s.index == 2)
        self.assertFalse(step2.needs_review)
        self.assertEqual(step2.params[0].value, "0.08")

        # 6b. HTTP 500 on explicit override MUST NOT fall back or auto-upgrade to Pro even with strict_channel_lock=False
        ms.save_settings(
            {
                "base_url": self.server.base_url,
                "api_key": "wb2api-test-long-chunk-secret-8888",
                "planner_model": "cn:deepseek-v4.1-flash",
                "reviewer_model": "cn:kimi-k3.1-pro",
                "advisor_model": "cn:deepseek-v4.1-flash",
                "auto_profile_model": "cn:glm-5.3-flash",
                "strict_channel_lock": False,
            }
        )
        self.server.set_responder(lambda _req: (500, {"error": "kimi flash temporary 500"}))
        self.server.reset_logs()

        with patch.object(
            planner,
            "_call_vision_model_with_meta",
            side_effect=AssertionError("resume_review_guide must never call planner"),
        ):
            failed_reviewed = reviewer.resume_review_guide(
                guide_id,
                reviewer_model_override="cn:kimi-k3.2-flash",
                sample_extra_count=2,
                sample_seed=42,
            )

        reqs_500 = self.server.snapshot_requests()
        self.assertEqual(
            len(reqs_500),
            1,
            f"HTTP 500 with explicit override must NOT retry or upgrade to Pro; got {[r['model'] for r in reqs_500]}",
        )
        self.assertEqual(reqs_500[0]["model"], "cn:kimi-k3.2-flash")
        self.assertEqual(failed_reviewed.audit["status"], "failed")
        self.assertIsNone(failed_reviewed.audit["score"])
        self.assertIn("500", failed_reviewed.audit["error_reason"])
        self.assertEqual(len(failed_reviewed.audit["sampled_step_indices"]), 2)
        self.assertEqual(len(failed_reviewed.steps), 6)

    # ==================================================================
    # 7. Default timeout baseline (240.0s) & no downgraded reasoning_effort
    # ==================================================================
    def test_7_default_timeout_240s_and_no_downgraded_reasoning_effort(self) -> None:
        self.assertEqual(config.PLANNER_HTTP_TIMEOUT, 240.0)
        self.assertEqual(config.PLANNER_CHUNK_MAX_SEC, 600.0)
        self.assertLessEqual(config.PLANNER_MAX_CONCURRENCY, 3)

        # Verify actual planner HTTP payload never injects downgraded `reasoning_effort`
        ingest = self._build_synthetic_ingest(
            "g_timeout_probe", duration_sec=60.0, frame_interval_sec=25.0, profile_id="houdini"
        )
        plans = plan_adaptive_chunks(
            ingest.frames, ingest.subtitles_text, ingest.frame_ocr, ingest.duration_sec
        )
        self.server.set_responder(lambda _req: (200, _build_default_chunk_payload(plans[0])))
        self.server.reset_logs()

        planner.plan_guide(ingest, profile_id="houdini", enable_review=False, use_cache=False)

        reqs = self.server.snapshot_requests()
        self.assertEqual(len(reqs), 1)
        self.assertNotIn("reasoning_effort", reqs[0]["body"])
        self.assertNotIn("reasoning", reqs[0]["body"])
        self.assertEqual(reqs[0]["model"], "cn:deepseek-v4.1-flash")

    # ==================================================================
    # 8. Bounded concurrency cap <= 3, existing guide.json preservation,
    #    and merge_audit dedupe/time_gaps consistency
    # ==================================================================
    def test_8_concurrency_cap_existing_guide_preserved_and_merge_dedupe_gaps(self) -> None:
        # 8a. Concurrency cap <= 3 even when caller asks for max_concurrency=6
        ingest_c = self._build_synthetic_ingest(
            "g_conc_cap", duration_sec=2400.0, frame_interval_sec=100.0, profile_id="houdini"
        )
        plans = plan_adaptive_chunks(
            ingest_c.frames, ingest_c.subtitles_text, ingest_c.frame_ocr, ingest_c.duration_sec
        )
        self.assertGreaterEqual(len(plans), 6)
        plan_by_idx = {p.index: p for p in plans}

        def slow_ok(req: dict[str, Any]) -> tuple[int, Any]:
            time.sleep(0.08)
            return 200, _build_default_chunk_payload(plan_by_idx[int(req["chunk_index"] or 1)])

        self.server.set_responder(slow_ok)
        self.server.reset_logs()
        self.server.max_inflight = 0
        planner.plan_guide(
            ingest_c,
            profile_id="houdini",
            enable_review=False,
            use_cache=False,
            max_concurrency=6,
        )
        self.assertLessEqual(self.server.max_inflight, 3)

        # 8b. Existing valid guide.json must NOT be overwritten when a subsequent re-run fails mid-way
        guide_json_path = self.guides_dir / "g_conc_cap" / "guide.json"
        self.assertTrue(guide_json_path.exists())
        original_content = guide_json_path.read_text(encoding="utf-8")

        def fail_chunk_2(req: dict[str, Any]) -> tuple[int, Any]:
            c_idx = int(req["chunk_index"] or 1)
            if c_idx == 2:
                return 500, {"error": "simulated mid-run failure"}
            return 200, _build_default_chunk_payload(plan_by_idx[c_idx])

        self.server.set_responder(fail_chunk_2)
        with self.assertRaises(RuntimeError):
            planner.plan_guide(
                ingest_c,
                profile_id="houdini",
                enable_review=False,
                use_cache=False,
            )
        self.assertEqual(guide_json_path.read_text(encoding="utf-8"), original_content)

        # 8c. Merge dedupe (duplicates_removed >= 1) and time_gaps detection + versioned Houdini node match
        step_a = GuideStep(
            index=1,
            title="添加倒角节点",
            timestamp_sec=100.0,
            action_type="quick_search",
            target="polybevel",
            instruction="添加 PolyBevel 节点。",
            params=[StepParam(name="Offset", value="0.05")],
            expected_state={"required": {"node_types": ["polybevel::2.0"]}},
        )
        step_b_dup = GuideStep(
            index=2,
            title="添加倒角节点",
            timestamp_sec=103.0,
            action_type="quick_search",
            target="polybevel",
            instruction="添加 PolyBevel 节点并调整分段。",
            params=[StepParam(name="Offset", value="0.05"), StepParam(name="Divisions", value="3")],
        )
        step_c_gap = GuideStep(
            index=1,
            title="连接细分",
            timestamp_sec=420.0,
            action_type="quick_search",
            target="subdivide",
            instruction="把倒角输出接入 Subdivide。",
            expected_state={
                "required": {
                    "node_types": ["subdivide"],
                    "connections": [{"from_type": "polybevel", "to_type": "subdivide"}],
                }
            },
        )
        merged, ma = merge_and_audit_chunks(
            plans[:2],
            {1: [step_a, step_b_dup], 2: [step_c_gap]},
            ingest_c.frames,
            600.0,
        )
        self.assertEqual(len(merged), 2)
        self.assertGreaterEqual(ma["duplicates_removed"], 1)
        self.assertEqual(len(merged[0].params), 2)
        self.assertTrue(any(g["gap_sec"] >= 60.0 for g in ma["time_gaps"]))
        self.assertEqual(ma["unresolved_dependency_count"], 0)
        self.assertTrue(
            any(d["status"] == "resolved_cross_chunk" for d in ma["cross_chunk_dependencies"])
        )


if __name__ == "__main__":
    unittest.main()
