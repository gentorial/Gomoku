from __future__ import annotations

import argparse
import sys
from pathlib import Path

VIDEO_DIR = Path(__file__).resolve().parent
if str(VIDEO_DIR) not in sys.path:
    sys.path.insert(0, str(VIDEO_DIR))

import audio_mix  # noqa: E402
import capture_demos  # noqa: E402
import render_scenes  # noqa: E402
import tts_and_timeline  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="Build Gomoku ~3min showcase video.")
    parser.add_argument(
        "--skip-capture",
        action="store_true",
        help="Reuse cached Playwright clips (fast rebuild after editing script.toml).",
    )
    parser.add_argument(
        "--force-capture",
        action="store_true",
        help="Force re-recording all Playwright live clips.",
    )
    args = parser.parse_args()

    print("=== [1/4] Synthesizing TTS & Timeline ===")
    tl = tts_and_timeline.build_timeline()
    print(f"[build] Timeline ready: {tl['total_duration_sec']:.2f}s ({tl['total_frames']} frames)")

    if not args.skip_capture:
        print("=== [2/4] Capturing Live Browser Clips via Playwright ===")
        capture_demos.capture_all(force=args.force_capture)
    else:
        print("=== [2/4] Skipping Playwright Capture (--skip-capture) ===")

    print("=== [3/4] Rendering Motion Diagrams & Fitting Clips ===")
    render_scenes.render_all()

    print("=== [4/4] Mixing Audio & Burning Subtitles ===")
    out_mp4 = audio_mix.mix_and_mux()
    print(f"=== Done: {out_mp4} ===")


if __name__ == "__main__":
    main()
