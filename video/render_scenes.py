from __future__ import annotations

import json
import subprocess
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from playwright.sync_api import sync_playwright

VIDEO_DIR = Path(__file__).resolve().parent
CACHE_DIR = VIDEO_DIR / ".cache"
SCENES_DIR = CACHE_DIR / "scenes"
VENDOR_DIR = CACHE_DIR / "vendor"
MATHJAX_JS = VENDOR_DIR / "tex-svg-full.js"
STAGE_HTML = VIDEO_DIR / "stage.html"

MATHJAX_URLS = [
    "https://cdn.jsdelivr.net/npm/mathjax@3.2.2/es5/tex-svg-full.js",
    "https://unpkg.com/mathjax@3.2.2/es5/tex-svg-full.js",
]


def _ensure_mathjax() -> Path:
    if MATHJAX_JS.exists() and MATHJAX_JS.stat().st_size > 100_000:
        return MATHJAX_JS
    VENDOR_DIR.mkdir(parents=True, exist_ok=True)
    last_err: Exception | None = None
    for url in MATHJAX_URLS:
        try:
            data = urllib.request.urlopen(url, timeout=20.0).read()
            if len(data) < 100_000:
                raise RuntimeError(f"Unexpected small MathJax payload from {url}")
            tmp = MATHJAX_JS.with_suffix(".tmp")
            tmp.write_bytes(data)
            tmp.replace(MATHJAX_JS)
            print(f"[render] Cached MathJax tex-svg-full.js ({len(data)} bytes)")
            return MATHJAX_JS
        except Exception as exc:
            last_err = exc
    raise RuntimeError("Failed to download MathJax tex-svg-full.js") from last_err


def _probe_duration(path: Path) -> float:
    out = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return float(out)


def _launch_browser(pw: Any) -> Any:
    for channel in ("chrome", "msedge", None):
        try:
            if channel:
                return pw.chromium.launch(channel=channel, headless=True)
            return pw.chromium.launch(headless=True)
        except Exception:
            continue
    raise RuntimeError("No Chromium browser available for Playwright.")


def _fit_live_clip(
    src_mp4: Path,
    dst_mp4: Path,
    target_frames: int,
    fps: int,
    raw_stones: list[float],
    global_offset: float,
) -> list[float]:
    src_dur = _probe_duration(src_mp4)
    target_dur = target_frames / fps
    ratio = target_dur / max(0.01, src_dur)

    if ratio <= 1.35:
        pts_factor = ratio
        pad_filter = ""
        stone_scale = ratio
    else:
        pts_factor = 1.25
        stretched = src_dur * 1.25
        pad_dur = max(0.0, target_dur - stretched + 0.1)
        pad_filter = f",tpad=stop_mode=clone:stop_duration={pad_dur:.4f}"
        stone_scale = 1.25

    vf = f"setpts={pts_factor:.6f}*PTS{pad_filter},fps={fps},format=yuv420p"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-i",
            str(src_mp4),
            "-vf",
            vf,
            "-frames:v",
            str(target_frames),
            "-c:v",
            "libx264",
            "-crf",
            "10",
            "-preset",
            "ultrafast",
            "-tune",
            "stillimage",
            "-an",
            str(dst_mp4),
        ],
        check=True,
    )

    fitted_stones = []
    for st in raw_stones:
        scaled = st * stone_scale
        if 0.0 <= scaled <= target_dur - 0.05:
            fitted_stones.append(round(global_offset + scaled, 3))
    return fitted_stones


def _render_stage_task(task: dict[str, Any]) -> None:
    out_mp4 = Path(task["out_mp4"])
    frames = int(task["frames"])
    fps = int(task["fps"])
    logical_w = int(task["logical_w"])
    logical_h = int(task["logical_h"])
    dsf = float(task["dsf"])
    dur = frames / fps

    print(
        f"[render] Stage {task['label']} ({frames} frames, {dur:.2f}s, "
        f"{int(logical_w * dsf)}x{int(logical_h * dsf)})..."
    )
    ff_cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-f",
        "image2pipe",
        "-c:v",
        "png",
        "-framerate",
        str(fps),
        "-i",
        "-",
        "-c:v",
        "libx264",
        "-crf",
        "10",
        "-preset",
        "ultrafast",
        "-tune",
        "stillimage",
        "-pix_fmt",
        "yuv420p",
        str(out_mp4),
    ]
    ff = subprocess.Popen(ff_cmd, stdin=subprocess.PIPE)
    assert ff.stdin is not None

    try:
        with sync_playwright() as pw:
            browser = _launch_browser(pw)
            try:
                ctx = browser.new_context(
                    viewport={"width": logical_w, "height": logical_h},
                    device_scale_factor=dsf,
                )
                page = ctx.new_page()
                page.goto(STAGE_HTML.as_uri(), wait_until="load")
                if not page.evaluate("() => Boolean(window.MathJax && window.MathJax.tex2svg)"):
                    page.add_script_tag(path=str(MATHJAX_JS))
                page.evaluate("() => window.MathJax.startup.promise")
                page.evaluate(
                    "cfg => window.configureScene(cfg)",
                    {
                        "mode": task["mode"],
                        "title": task["title"],
                        "ui": task["ui"],
                        "duration_sec": dur,
                    },
                )
                if page.locator('[data-mml-node="merror"]').count() > 0:
                    raise RuntimeError(f"MathJax parse error detected in {task['label']}")

                last_png: bytes | None = None
                for f in range(frames):
                    local_sec = f / fps
                    changed = page.evaluate(
                        "([t, d]) => window.renderFrame(t, d)",
                        [local_sec, dur],
                    )
                    if changed or last_png is None:
                        last_png = page.screenshot(type="png")
                    ff.stdin.write(last_png)
                ctx.close()
            finally:
                browser.close()
    finally:
        ff.stdin.close()
        ret = ff.wait()
        if ret != 0:
            raise RuntimeError(f"ffmpeg failed rendering {out_mp4} with code {ret}")


def render_all() -> dict[str, Any]:
    SCENES_DIR.mkdir(parents=True, exist_ok=True)
    timeline = json.loads((CACHE_DIR / "timeline.json").read_text(encoding="utf-8"))
    clip_events = json.loads((CACHE_DIR / "clips" / "stone_events.json").read_text(encoding="utf-8"))
    meta = timeline["meta"]
    fps = int(meta["fps"])
    logical_w = int(meta.get("logical_width", 1920))
    logical_h = int(meta.get("logical_height", 1080))
    dsf = float(meta.get("device_scale_factor", 2))

    ordered_chunks: list[dict[str, Any]] = []
    stage_tasks: list[dict[str, Any]] = []
    all_stone_times: list[float] = []

    for scene in timeline["scenes"]:
        sid = scene["id"]
        kind = scene["kind"]

        if kind == "live":
            clip_info = clip_events[scene["clip"]]
            out_mp4 = SCENES_DIR / f"{sid}.mp4"
            stones = _fit_live_clip(
                Path(clip_info["path"]),
                out_mp4,
                int(scene["frames"]),
                fps,
                clip_info["stones"],
                float(scene["start_sec"]),
            )
            all_stone_times.extend(stones)
            ordered_chunks.append({"id": sid, "path": str(out_mp4), "frames": scene["frames"]})

        elif kind == "split_live_stage":
            part_live = scene["parts"][0]
            part_stage = scene["parts"][1]
            clip_info = clip_events[scene["clip"]]

            out_live = SCENES_DIR / f"{sid}__live.mp4"
            stones = _fit_live_clip(
                Path(clip_info["path"]),
                out_live,
                int(part_live["frames"]),
                fps,
                clip_info["stones"],
                float(part_live["start_sec"]),
            )
            all_stone_times.extend(stones)
            ordered_chunks.append(
                {"id": f"{sid}__live", "path": str(out_live), "frames": part_live["frames"]}
            )

            out_stage = SCENES_DIR / f"{sid}__stage.mp4"
            stage_tasks.append(
                {
                    "label": f"{sid}__stage",
                    "mode": scene["stage_mode"],
                    "title": scene["title"],
                    "ui": scene["ui"],
                    "frames": int(part_stage["frames"]),
                    "fps": fps,
                    "logical_w": logical_w,
                    "logical_h": logical_h,
                    "dsf": dsf,
                    "out_mp4": str(out_stage),
                }
            )
            all_stone_times.append(round(float(part_stage["start_sec"]) + 0.2, 3))
            ordered_chunks.append(
                {"id": f"{sid}__stage", "path": str(out_stage), "frames": part_stage["frames"]}
            )

        elif kind == "stage":
            out_mp4 = SCENES_DIR / f"{sid}.mp4"
            stage_tasks.append(
                {
                    "label": sid,
                    "mode": scene["stage_mode"],
                    "title": scene["title"],
                    "ui": scene["ui"],
                    "frames": int(scene["frames"]),
                    "fps": fps,
                    "logical_w": logical_w,
                    "logical_h": logical_h,
                    "dsf": dsf,
                    "out_mp4": str(out_mp4),
                }
            )
            ordered_chunks.append({"id": sid, "path": str(out_mp4), "frames": scene["frames"]})

            s_start = float(scene["start_sec"])
            s_dur = float(scene["duration_sec"])
            if scene["stage_mode"] == "nnue_line11":
                all_stone_times.append(round(s_start + 1.2, 3))
            elif scene["stage_mode"] == "tactical_vcf":
                vcf_start = max(4.5, s_dur * 0.32)
                all_stone_times.append(round(s_start + 1.4, 3))
                for step_i in range(1, 7):
                    all_stone_times.append(round(s_start + vcf_start + step_i * 0.85, 3))

        elif kind == "split_stage":
            p_verify, p_close = scene["parts"][0], scene["parts"][1]
            out_verify = SCENES_DIR / f"{sid}__verify.mp4"
            out_close = SCENES_DIR / f"{sid}__closing.mp4"

            stage_tasks.append(
                {
                    "label": f"{sid}__verify",
                    "mode": scene["stage_mode"],
                    "title": scene["title"],
                    "ui": scene["ui"],
                    "frames": int(p_verify["frames"]),
                    "fps": fps,
                    "logical_w": logical_w,
                    "logical_h": logical_h,
                    "dsf": dsf,
                    "out_mp4": str(out_verify),
                }
            )
            stage_tasks.append(
                {
                    "label": f"{sid}__closing",
                    "mode": scene["closing_mode"],
                    "title": "",
                    "ui": scene["ui"],
                    "frames": int(p_close["frames"]),
                    "fps": fps,
                    "logical_w": logical_w,
                    "logical_h": logical_h,
                    "dsf": dsf,
                    "out_mp4": str(out_close),
                }
            )
            c_start = float(p_close["start_sec"])
            for i in range(5):
                all_stone_times.append(round(c_start + 0.4 + i * 0.22, 3))

            ordered_chunks.append(
                {"id": f"{sid}__verify", "path": str(out_verify), "frames": p_verify["frames"]}
            )
            ordered_chunks.append(
                {"id": f"{sid}__closing", "path": str(out_close), "frames": p_close["frames"]}
            )

    _ensure_mathjax()
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(_render_stage_task, t) for t in stage_tasks]
        for fut in as_completed(futures):
            fut.result()

    manifest = {
        "chunks": ordered_chunks,
        "stone_times": sorted(all_stone_times),
    }
    (CACHE_DIR / "rendered_manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    print(f"[render] Rendered {len(ordered_chunks)} chunks, {len(all_stone_times)} stone SFX cues.")
    return manifest


if __name__ == "__main__":
    render_all()
