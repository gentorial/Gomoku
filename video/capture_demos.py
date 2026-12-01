from __future__ import annotations

import argparse
import json
import os
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Any

from playwright.sync_api import Browser, BrowserContext, Page, sync_playwright

ROOT_DIR = Path(__file__).resolve().parent.parent
VIDEO_DIR = Path(__file__).resolve().parent
CACHE_DIR = VIDEO_DIR / ".cache"
CLIPS_DIR = CACHE_DIR / "clips"

WEB_URL = "http://127.0.0.1:5173/"
HEALTH_URL = "http://127.0.0.1:3001/api/health"

INIT_SCRIPT = r"""
(() => {
  const style = document.createElement('style');
  style.textContent = `
    .play-page { padding: 14px 12px 76px !important; }
    #__rec-cursor {
      position: fixed;
      left: -40px;
      top: -40px;
      width: 16px;
      height: 16px;
      margin-left: -8px;
      margin-top: -8px;
      border-radius: 50%;
      border: 1.5px solid rgba(28, 28, 28, 0.85);
      background: rgba(255, 255, 255, 0.55);
      box-shadow: 0 2px 6px rgba(0, 0, 0, 0.12);
      pointer-events: none;
      z-index: 99999;
      transition: transform 0.12s ease-out, opacity 0.2s ease-out;
      opacity: 0;
    }
    #__rec-cursor.visible { opacity: 1; }
    #__rec-cursor.clicking {
      transform: scale(0.68);
      background: rgba(28, 28, 28, 0.2);
    }
  `;
  const mount = () => {
    (document.head || document.documentElement).appendChild(style);
    if (!document.getElementById('__rec-cursor')) {
      const c = document.createElement('div');
      c.id = '__rec-cursor';
      (document.body || document.documentElement).appendChild(c);
    }
  };
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', mount, { once: true });
  } else {
    mount();
  }

  window.__recStartPerf = performance.now() / 1000;
  window.__stoneOriginPerf = window.__recStartPerf;
  window.__stoneTimestamps = [];
  let lastStoneCount = 0;

  const observer = new MutationObserver(() => {
    const count = document.querySelectorAll('.intersection .stone').length;
    if (count > lastStoneCount) {
      const now = performance.now() / 1000;
      for (let i = lastStoneCount; i < count; i++) {
        window.__stoneTimestamps.push(now);
      }
    }
    lastStoneCount = count;
  });

  const startObserver = () => {
    const target = document.body || document.documentElement;
    if (target) {
      observer.observe(target, { childList: true, subtree: true });
    }
  };
  if (document.body) startObserver();
  else document.addEventListener('DOMContentLoaded', startObserver, { once: true });

  window.__moveCursor = (x, y, clicking = false) => {
    const c = document.getElementById('__rec-cursor');
    if (!c) return;
    c.classList.add('visible');
    c.style.left = x + 'px';
    c.style.top = y + 'px';
    if (clicking) c.classList.add('clicking');
    else c.classList.remove('clicking');
  };

  window.__hideCursor = () => {
    const c = document.getElementById('__rec-cursor');
    if (c) c.classList.remove('visible');
  };
})();
"""


def _wait_http(url: str, timeout: float = 60.0) -> None:
    deadline = time.time() + timeout
    last_err: Exception | None = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=5.0) as resp:
                if resp.status == 200:
                    return
        except Exception as exc:
            last_err = exc
        time.sleep(0.4)
    raise RuntimeError(f"Timed out waiting for {url}: {last_err}")


def _kill_tree(proc: subprocess.Popen[Any] | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            capture_output=True,
            check=False,
        )
    else:
        proc.terminate()


def _launch_browser(pw: Any) -> Browser:
    for channel in ("chrome", "msedge", None):
        try:
            if channel:
                return pw.chromium.launch(channel=channel, headless=True)
            return pw.chromium.launch(headless=True)
        except Exception:
            continue
    raise RuntimeError("No Chromium browser available for Playwright.")


def _smooth_click(page: Page, selector: str, steps: int = 10, pause: float = 0.08) -> None:
    loc = page.locator(selector).first
    loc.wait_for(state="visible", timeout=15000)
    box = loc.bounding_box()
    if box is None:
        loc.click()
        return
    tx = box["x"] + box["width"] / 2
    ty = box["y"] + box["height"] / 2
    cur = page.evaluate(
        """() => {
          const c = document.getElementById('__rec-cursor');
          if (!c || !c.classList.contains('visible')) return {x: window.innerWidth / 2, y: window.innerHeight / 2};
          return {x: parseFloat(c.style.left) || (window.innerWidth / 2), y: parseFloat(c.style.top) || (window.innerHeight / 2)};
        }"""
    )
    sx, sy = float(cur["x"]), float(cur["y"])
    for i in range(1, steps + 1):
        t = i / steps
        eased = 1 - (1 - t) ** 3
        nx = sx + (tx - sx) * eased
        ny = sy + (ty - sy) * eased
        page.evaluate("([x, y]) => window.__moveCursor(x, y, false)", [nx, ny])
        time.sleep(0.014)
    page.evaluate("([x, y]) => window.__moveCursor(x, y, true)", [tx, ty])
    time.sleep(0.06)
    loc.click()
    page.evaluate("([x, y]) => window.__moveCursor(x, y, false)", [tx, ty])
    time.sleep(pause)


def _set_range(page: Page, aria_label: str, value: int) -> None:
    loc = page.locator(f'input[type="range"][aria-label="{aria_label}"]')
    loc.evaluate(
        """(el, val) => {
          const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
          setter.call(el, String(val));
          el.dispatchEvent(new Event('input', { bubbles: true }));
          el.dispatchEvent(new Event('change', { bubbles: true }));
        }""",
        value,
    )


def _trim_to_mp4(
    src_video: Path,
    dst_mp4: Path,
    start_sec: float,
    duration_sec: float,
) -> None:
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-ss",
            f"{max(0.0, start_sec):.4f}",
            "-t",
            f"{duration_sec:.4f}",
            "-i",
            str(src_video),
            "-vf",
            "fps=30,format=yuv420p",
            "-c:v",
            "libx264",
            "-crf",
            "16",
            "-preset",
            "fast",
            "-an",
            str(dst_mp4),
        ],
        check=True,
    )


def _record_hook_clip(browser: Browser) -> tuple[Path, list[float]]:
    print("[capture] Recording Clip 1 (hook: 15x15 human-vs-NNUE + analysis panel)...")
    raw_dir = CLIPS_DIR / "tmp_hook"
    raw_dir.mkdir(parents=True, exist_ok=True)
    ctx = browser.new_context(
        viewport={"width": 1920, "height": 1080},
        record_video_dir=str(raw_dir),
        record_video_size={"width": 1920, "height": 1080},
    )
    ctx.add_init_script(INIT_SCRIPT)
    ctx_t0 = time.perf_counter()
    page = ctx.new_page()
    page.goto(WEB_URL, wait_until="networkidle")
    page.locator(".board").wait_for(state="visible", timeout=15000)

    # Warmup: set AI think time 400ms, play 1 move to preload/verify 97 MiB NNUE weights, then restart
    page.locator('button[aria-label="对局设置"]').click()
    _set_range(page, "AI 思考时间", 400)
    page.locator('button.primary-button:has-text("开始对局")').click()
    page.locator('button.intersection[aria-label="H8，空位"]').click()
    page.locator('.game-status .turn:has-text("黑棋行棋")').wait_for(timeout=45000)
    page.locator('button[aria-label="重新开始"]').click()
    page.locator('.game-status .turn:has-text("黑棋行棋")').wait_for(timeout=10000)
    time.sleep(0.4)

    # Clear warmup stone timestamps and mark clip start
    page.evaluate("() => { window.__stoneOriginPerf = performance.now() / 1000; window.__stoneTimestamps = []; }")
    clip_start = time.perf_counter() - ctx_t0
    time.sleep(0.5)

    # Play 4 realistic human moves against NNUE
    candidates = ["H8", "J9", "G7", "J8", "F6", "K9", "H10", "G8", "K7"]
    played = 0
    for pt in candidates:
        if played >= 4:
            break
        sel = f'button.intersection[aria-label="{pt}，空位"]'
        if page.locator(sel).count() == 0:
            continue
        _smooth_click(page, sel, steps=12, pause=0.05)
        played += 1
        # Wait for AI reply (or game end)
        page.wait_for_function(
            """() => {
              const t = document.querySelector('.game-status .turn')?.textContent || '';
              return t.includes('黑棋行棋') || t.includes('获胜') || t.includes('和棋');
            }""",
            timeout=15000,
        )
        time.sleep(0.35)

    # Open analysis panel and hold to show depth/score/PV
    _smooth_click(page, 'button[aria-label="分析"]', steps=14, pause=0.1)
    page.locator("dialog.panel .analysis-move").wait_for(state="visible", timeout=5000)
    page.evaluate("() => window.__hideCursor()")
    time.sleep(4.2)
    clip_end = time.perf_counter() - ctx_t0

    rel_stones: list[float] = page.evaluate(
        "() => window.__stoneTimestamps.map(t => +(t - window.__stoneOriginPerf).toFixed(3))"
    )
    video_path = Path(page.video.path())  # type: ignore[union-attr]
    ctx.close()

    dst = CLIPS_DIR / "raw_hook.mp4"
    _trim_to_mp4(video_path, dst, clip_start, clip_end - clip_start)
    rel_stones = [t for t in rel_stones if 0.0 <= t <= (clip_end - clip_start)]
    print(f"[capture] Hook clip saved ({clip_end - clip_start:.2f}s, {len(rel_stones)} stones)")
    return dst, rel_stones


def _record_modes_clip(browser: Browser) -> tuple[Path, list[float]]:
    print("[capture] Recording Clip 2 (modes: 20x20 AI-AI, pause, step, undo)...")
    raw_dir = CLIPS_DIR / "tmp_modes"
    raw_dir.mkdir(parents=True, exist_ok=True)
    ctx = browser.new_context(
        viewport={"width": 1920, "height": 1080},
        record_video_dir=str(raw_dir),
        record_video_size={"width": 1920, "height": 1080},
    )
    ctx.add_init_script(INIT_SCRIPT)
    ctx_t0 = time.perf_counter()
    page = ctx.new_page()
    page.goto(WEB_URL, wait_until="networkidle")
    page.locator(".board").wait_for(state="visible", timeout=15000)

    # Warm up NNUE worker cache before switching to 20x20 AI-AI
    page.locator('button.intersection[aria-label="H8，空位"]').click()
    page.locator('.game-status .turn:has-text("黑棋行棋")').wait_for(timeout=45000)
    page.locator('button[aria-label="重新开始"]').click()
    time.sleep(0.3)

    page.evaluate("() => { window.__stoneOriginPerf = performance.now() / 1000; window.__stoneTimestamps = []; }")
    clip_start = time.perf_counter() - ctx_t0
    time.sleep(0.3)

    _smooth_click(page, 'button[aria-label="对局设置"]', steps=10)
    _smooth_click(page, '[role="group"][aria-label="模式"] button:has-text("机机")', steps=8)
    _smooth_click(page, '[role="group"][aria-label="棋盘"] button:has-text("20")', steps=8)
    _set_range(page, "黑棋思考时间", 200)
    _set_range(page, "白棋思考时间", 200)
    _smooth_click(page, 'button.primary-button:has-text("开始对局")', steps=10)

    # Let AI-AI play until at least 8 stones are placed
    page.wait_for_function(
        "() => document.querySelectorAll('.intersection .stone').length >= 8",
        timeout=25000,
    )
    time.sleep(0.5)

    # Pause
    _smooth_click(page, 'button[aria-label="暂停对弈"]', steps=10)
    page.locator('.game-status .turn:has-text("已暂停")').wait_for(timeout=10000)
    time.sleep(0.5)

    # Step twice
    for _ in range(2):
        before = page.locator(".intersection .stone").count()
        _smooth_click(page, 'button[aria-label="单步落子"]', steps=8)
        page.wait_for_function(
            "(prev) => document.querySelectorAll('.intersection .stone').length > prev",
            arg=before,
            timeout=10000,
        )
        time.sleep(0.6)

    # Undo once
    _smooth_click(page, 'button[aria-label="悔棋"]', steps=8)
    page.evaluate("() => window.__hideCursor()")
    time.sleep(1.3)
    clip_end = time.perf_counter() - ctx_t0

    rel_stones: list[float] = page.evaluate(
        "() => window.__stoneTimestamps.map(t => +(t - window.__stoneOriginPerf).toFixed(3))"
    )
    video_path = Path(page.video.path())  # type: ignore[union-attr]
    ctx.close()

    dst = CLIPS_DIR / "raw_modes.mp4"
    _trim_to_mp4(video_path, dst, clip_start, clip_end - clip_start)
    rel_stones = [t for t in rel_stones if 0.0 <= t <= (clip_end - clip_start)]
    print(f"[capture] Modes clip saved ({clip_end - clip_start:.2f}s, {len(rel_stones)} stones)")
    return dst, rel_stones


def _record_online_clip(browser: Browser) -> tuple[Path, list[float]]:
    print("[capture] Recording Clip 3 (online: dual-window room join, undo reply, reload reconnect)...")
    raw_dir_a = CLIPS_DIR / "tmp_online_a"
    raw_dir_b = CLIPS_DIR / "tmp_online_b"
    raw_dir_a.mkdir(parents=True, exist_ok=True)
    raw_dir_b.mkdir(parents=True, exist_ok=True)

    ctx_a = browser.new_context(
        viewport={"width": 960, "height": 1080},
        record_video_dir=str(raw_dir_a),
        record_video_size={"width": 960, "height": 1080},
    )
    ctx_b = browser.new_context(
        viewport={"width": 960, "height": 1080},
        record_video_dir=str(raw_dir_b),
        record_video_size={"width": 960, "height": 1080},
    )
    ctx_a.add_init_script(INIT_SCRIPT)
    ctx_b.add_init_script(INIT_SCRIPT)

    t0_a = time.perf_counter()
    page_a = ctx_a.new_page()
    t0_b = time.perf_counter()
    page_b = ctx_b.new_page()

    page_a.goto(WEB_URL, wait_until="networkidle")
    page_b.goto(WEB_URL, wait_until="networkidle")
    page_a.locator(".board").wait_for(state="visible", timeout=15000)
    page_b.locator(".board").wait_for(state="visible", timeout=15000)
    time.sleep(0.3)

    page_a.evaluate("() => { window.__stoneOriginPerf = performance.now() / 1000; window.__stoneTimestamps = []; }")
    page_b.evaluate("() => { window.__stoneOriginPerf = performance.now() / 1000; window.__stoneTimestamps = []; }")
    start_wall = time.perf_counter()
    start_a = start_wall - t0_a
    start_b = start_wall - t0_b

    # Left: create room
    _smooth_click(page_a, 'button[aria-label="对局设置"]', steps=8)
    _smooth_click(page_a, '[role="group"][aria-label="模式"] button:has-text("联机")', steps=8)
    page_a.locator('label.setting-row:has-text("昵称") input.text-input').fill("甲")
    _smooth_click(page_a, 'button.primary-button:has-text("创建房间")', steps=8)
    page_a.locator("button.room-code strong").wait_for(state="visible", timeout=10000)
    code = page_a.locator("button.room-code strong").inner_text().strip()
    _smooth_click(page_a, "button.room-code", steps=6)

    # Right: join room
    _smooth_click(page_b, 'button[aria-label="对局设置"]', steps=8)
    _smooth_click(page_b, '[role="group"][aria-label="模式"] button:has-text("联机")', steps=8)
    page_b.locator('label.setting-row:has-text("昵称") input.text-input').fill("乙")
    page_b.locator('input[aria-label="房间号"]').fill(code)
    _smooth_click(page_b, 'button.secondary-button:has-text("加入")', steps=8)

    # Wait until either page shows "轮到你"
    page_a.wait_for_function(
        "() => document.querySelector('.online-players') !== null",
        timeout=10000,
    )
    page_b.wait_for_function(
        "() => document.querySelector('.online-players') !== null",
        timeout=10000,
    )
    time.sleep(0.4)

    def active_and_passive() -> tuple[Page, Page]:
        turn_a = page_a.locator(".game-status .turn").inner_text()
        if "轮到你" in turn_a:
            return page_a, page_b
        return page_b, page_a

    # Play 4 alternating moves
    for pt in ["H8", "J9", "G7", "H9"]:
        act, _pas = active_and_passive()
        _smooth_click(act, f'button.intersection[aria-label="{pt}，空位"]', steps=9, pause=0.05)
        time.sleep(0.45)

    # Active player now has 2 own moves; request undo
    act, pas = active_and_passive()
    _smooth_click(act, 'button[aria-label="请求悔棋"]', steps=8)
    pas.locator('.online-prompt:has-text("对手请求悔棋") button:has-text("同意")').wait_for(
        state="visible", timeout=8000
    )
    time.sleep(0.45)
    _smooth_click(pas, '.online-prompt:has-text("对手请求悔棋") button:has-text("同意")', steps=8)
    time.sleep(0.55)

    # Reload page_b to demonstrate token auto-reconnect back to exact seat
    page_b.reload(wait_until="networkidle")
    page_b.locator(".online-players").wait_for(state="visible", timeout=10000)
    time.sleep(0.55)

    # Play 1 more move
    act, _pas = active_and_passive()
    _smooth_click(act, 'button.intersection[aria-label="J8，空位"]', steps=8)
    page_a.evaluate("() => window.__hideCursor()")
    page_b.evaluate("() => window.__hideCursor()")
    time.sleep(1.1)

    end_wall = time.perf_counter()
    dur = end_wall - start_wall

    # Read stone events from page_a (authoritative shared board)
    rel_stones: list[float] = page_a.evaluate(
        "() => window.__stoneTimestamps.map(t => +(t - window.__stoneOriginPerf).toFixed(3))"
    )
    vid_a = Path(page_a.video.path())  # type: ignore[union-attr]
    vid_b = Path(page_b.video.path())  # type: ignore[union-attr]
    ctx_a.close()
    ctx_b.close()

    part_a = CLIPS_DIR / "online_a.mp4"
    part_b = CLIPS_DIR / "online_b.mp4"
    _trim_to_mp4(vid_a, part_a, start_a, dur)
    _trim_to_mp4(vid_b, part_b, start_b, dur)

    dst = CLIPS_DIR / "raw_online.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-i",
            str(part_a),
            "-i",
            str(part_b),
            "-filter_complex",
            "[0:v][1:v]hstack=inputs=2,drawbox=x=959:y=0:w=2:h=1080:color=#e5e5e5@1:t=fill,format=yuv420p[v]",
            "-map",
            "[v]",
            "-c:v",
            "libx264",
            "-crf",
            "16",
            "-preset",
            "fast",
            "-an",
            str(dst),
        ],
        check=True,
    )
    rel_stones = [t for t in rel_stones if 0.0 <= t <= dur]
    print(f"[capture] Online dual clip saved ({dur:.2f}s, {len(rel_stones)} stones)")
    return dst, rel_stones


def capture_all(force: bool = False) -> dict[str, Any]:
    CLIPS_DIR.mkdir(parents=True, exist_ok=True)
    events_path = CLIPS_DIR / "stone_events.json"
    required = [CLIPS_DIR / "raw_hook.mp4", CLIPS_DIR / "raw_modes.mp4", CLIPS_DIR / "raw_online.mp4"]
    if not force and events_path.exists() and all(p.exists() for p in required):
        print("[capture] Using cached Playwright clips.")
        return json.loads(events_path.read_text(encoding="utf-8"))

    # Stage model manifest before starting Vite
    subprocess.run(["node", "scripts/model.mjs"], cwd=str(ROOT_DIR), check=True)

    env_srv = os.environ.copy()
    env_srv["GOMOKU_AI"] = "0"
    env_srv["HOST"] = "127.0.0.1"
    env_srv["PORT"] = "3001"

    env_web = os.environ.copy()
    env_web["GOMOKU_ONLINE_URL"] = "ws://127.0.0.1:3001/ws"

    srv_proc: subprocess.Popen[Any] | None = None
    web_proc: subprocess.Popen[Any] | None = None
    try:
        srv_cmd = ["pnpm.cmd" if os.name == "nt" else "pnpm", "--filter", "@gomoku/server", "dev"]
        web_cmd = ["pnpm.cmd" if os.name == "nt" else "pnpm", "--filter", "@gomoku/web", "dev"]
        srv_proc = subprocess.Popen(srv_cmd, cwd=str(ROOT_DIR), env=env_srv, stdin=subprocess.DEVNULL)
        _wait_http(HEALTH_URL, timeout=60.0)
        web_proc = subprocess.Popen(web_cmd, cwd=str(ROOT_DIR), env=env_web, stdin=subprocess.DEVNULL)
        _wait_http(WEB_URL, timeout=60.0)

        with sync_playwright() as pw:
            browser = _launch_browser(pw)
            try:
                hook_path, hook_stones = _record_hook_clip(browser)
                modes_path, modes_stones = _record_modes_clip(browser)
                online_path, online_stones = _record_online_clip(browser)
            finally:
                browser.close()

        meta = {
            "hook": {"path": str(hook_path), "stones": hook_stones},
            "modes": {"path": str(modes_path), "stones": modes_stones},
            "online": {"path": str(online_path), "stones": online_stones},
        }
        events_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
        return meta
    finally:
        _kill_tree(web_proc)
        _kill_tree(srv_proc)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    capture_all(force=args.force)
