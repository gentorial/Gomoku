from __future__ import annotations

import argparse
import json
import os
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Any

from playwright.sync_api import Browser, Page, sync_playwright

ROOT_DIR = Path(__file__).resolve().parent.parent
VIDEO_DIR = Path(__file__).resolve().parent
CACHE_DIR = VIDEO_DIR / ".cache"
CLIPS_DIR = CACHE_DIR / "clips"

WEB_URL = "http://127.0.0.1:5173/"
HEALTH_URL = "http://127.0.0.1:3001/api/health"
FPS = 30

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
      opacity: 0;
    }
    #__rec-cursor.visible { opacity: 1; }
    #__rec-cursor.clicking {
      transform: scale(0.68);
      background: rgba(28, 28, 28, 0.22);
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


def _spawn_png_encoder(dst_mp4: Path, fps: int = FPS) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [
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
            str(dst_mp4),
        ],
        stdin=subprocess.PIPE,
    )


class LiveRecorder:
    """Lossless 4K PNG frame-pipe recorder with exact stone-event tracking."""

    def __init__(self, page: Page, dst_mp4: Path, fps: int = FPS) -> None:
        self.page = page
        self.dst_mp4 = dst_mp4
        self.fps = fps
        self.proc = _spawn_png_encoder(dst_mp4, fps=fps)
        assert self.proc.stdin is not None
        self.frame_count = 0
        self.prev_stones = page.locator(".intersection .stone").count()
        self.stone_times: list[float] = []

    def _record_stone_if_added(self) -> None:
        cur = self.page.locator(".intersection .stone").count()
        if cur > self.prev_stones:
            t = round(self.frame_count / self.fps, 3)
            for _ in range(cur - self.prev_stones):
                self.stone_times.append(t)
        self.prev_stones = cur

    def snap(self, repeat: int = 1) -> None:
        self._record_stone_if_added()
        png = self.page.screenshot(type="png")
        assert self.proc.stdin is not None
        for _ in range(max(1, repeat)):
            self.proc.stdin.write(png)
            self.frame_count += 1

    def hold(self, sec: float) -> None:
        self.snap(repeat=max(1, round(sec * self.fps)))

    def smooth_click(self, selector: str, duration_sec: float = 0.30) -> None:
        loc = self.page.locator(selector).first
        loc.wait_for(state="visible", timeout=15000)
        box = loc.bounding_box()
        if box is None:
            loc.click()
            self.snap(2)
            return

        tx = box["x"] + box["width"] / 2
        ty = box["y"] + box["height"] / 2
        cur = self.page.evaluate(
            """() => {
              const c = document.getElementById('__rec-cursor');
              if (!c || !c.classList.contains('visible')) {
                return {x: window.innerWidth / 2, y: window.innerHeight / 2};
              }
              return {
                x: parseFloat(c.style.left) || (window.innerWidth / 2),
                y: parseFloat(c.style.top) || (window.innerHeight / 2),
              };
            }"""
        )
        sx, sy = float(cur["x"]), float(cur["y"])
        steps = max(5, round(duration_sec * self.fps))
        for i in range(1, steps + 1):
            t = i / steps
            eased = 1 - (1 - t) ** 3
            nx = sx + (tx - sx) * eased
            ny = sy + (ty - sy) * eased
            self.page.evaluate("([x, y]) => window.__moveCursor(x, y, false)", [nx, ny])
            self.snap(1)

        self.page.evaluate("([x, y]) => window.__moveCursor(x, y, true)", [tx, ty])
        self.snap(1)
        loc.click()
        self.page.evaluate("([x, y]) => window.__moveCursor(x, y, false)", [tx, ty])
        self.snap(2)

    def wait_until(self, js_fn: str, timeout: float = 20.0, arg: Any = None) -> None:
        deadline = time.perf_counter() + timeout
        last_t = time.perf_counter()
        while True:
            self._record_stone_if_added()
            if self.page.evaluate(js_fn, arg):
                self.snap(1)
                return
            if time.perf_counter() > deadline:
                raise TimeoutError(f"Timed out waiting for condition: {js_fn}")
            now = time.perf_counter()
            dt = now - last_t
            last_t = now
            self.snap(repeat=max(1, min(6, round(dt * self.fps))))

    def close(self) -> tuple[float, list[float]]:
        assert self.proc.stdin is not None
        self.proc.stdin.close()
        ret = self.proc.wait()
        if ret != 0:
            raise RuntimeError(f"ffmpeg failed encoding {self.dst_mp4} (code {ret})")
        return self.frame_count / self.fps, self.stone_times


class DualLiveRecorder:
    """Synchronized dual-pane lossless 4K PNG recorder with identical frame counts."""

    def __init__(self, page_a: Page, page_b: Page, mp4_a: Path, mp4_b: Path, fps: int = FPS) -> None:
        self.pages = {"a": page_a, "b": page_b}
        self.mp4_a = mp4_a
        self.mp4_b = mp4_b
        self.fps = fps
        self.proc_a = _spawn_png_encoder(mp4_a, fps=fps)
        self.proc_b = _spawn_png_encoder(mp4_b, fps=fps)
        self.frame_count = 0
        self.prev_stones = page_a.locator(".intersection .stone").count()
        self.stone_times: list[float] = []
        self.last_png_a: bytes = page_a.screenshot(type="png")
        self.last_png_b: bytes = page_b.screenshot(type="png")

    def _record_stone_if_added(self) -> None:
        cur = self.pages["a"].locator(".intersection .stone").count()
        if cur > self.prev_stones:
            t = round(self.frame_count / self.fps, 3)
            for _ in range(cur - self.prev_stones):
                self.stone_times.append(t)
        self.prev_stones = cur

    def _emit(self, repeat: int = 1) -> None:
        assert self.proc_a.stdin is not None and self.proc_b.stdin is not None
        for _ in range(max(1, repeat)):
            self.proc_a.stdin.write(self.last_png_a)
            self.proc_b.stdin.write(self.last_png_b)
            self.frame_count += 1

    def snap(self, refresh: str = "both", repeat: int = 1) -> None:
        self._record_stone_if_added()
        if refresh in ("a", "both"):
            self.last_png_a = self.pages["a"].screenshot(type="png")
        if refresh in ("b", "both"):
            self.last_png_b = self.pages["b"].screenshot(type="png")
        self._emit(repeat=repeat)

    def hold(self, sec: float, refresh: str = "both") -> None:
        self.snap(refresh=refresh, repeat=max(1, round(sec * self.fps)))

    def smooth_click(self, which: str, selector: str, duration_sec: float = 0.25) -> None:
        page = self.pages[which]
        loc = page.locator(selector).first
        loc.wait_for(state="visible", timeout=15000)
        box = loc.bounding_box()
        if box is None:
            loc.click()
            self.snap("both", 2)
            return

        tx = box["x"] + box["width"] / 2
        ty = box["y"] + box["height"] / 2
        cur = page.evaluate(
            """() => {
              const c = document.getElementById('__rec-cursor');
              if (!c || !c.classList.contains('visible')) {
                return {x: window.innerWidth / 2, y: window.innerHeight / 2};
              }
              return {
                x: parseFloat(c.style.left) || (window.innerWidth / 2),
                y: parseFloat(c.style.top) || (window.innerHeight / 2),
              };
            }"""
        )
        sx, sy = float(cur["x"]), float(cur["y"])
        steps = max(4, round(duration_sec * self.fps))
        for i in range(1, steps + 1):
            t = i / steps
            eased = 1 - (1 - t) ** 3
            nx = sx + (tx - sx) * eased
            ny = sy + (ty - sy) * eased
            page.evaluate("([x, y]) => window.__moveCursor(x, y, false)", [nx, ny])
            self.snap(which, 1)

        page.evaluate("([x, y]) => window.__moveCursor(x, y, true)", [tx, ty])
        self.snap(which, 1)
        loc.click()
        page.evaluate("([x, y]) => window.__moveCursor(x, y, false)", [tx, ty])
        self.snap("both", 2)

    def wait_until(self, which: str, js_fn: str, timeout: float = 15.0) -> None:
        deadline = time.perf_counter() + timeout
        last_t = time.perf_counter()
        while True:
            self._record_stone_if_added()
            if self.pages[which].evaluate(js_fn):
                self.snap("both", 1)
                return
            if time.perf_counter() > deadline:
                raise TimeoutError(f"Timed out waiting on {which}: {js_fn}")
            now = time.perf_counter()
            dt = now - last_t
            last_t = now
            self.snap("both", repeat=max(1, min(4, round(dt * self.fps))))

    def close(self) -> tuple[float, list[float]]:
        assert self.proc_a.stdin is not None and self.proc_b.stdin is not None
        self.proc_a.stdin.close()
        self.proc_b.stdin.close()
        ra = self.proc_a.wait()
        rb = self.proc_b.wait()
        if ra != 0 or rb != 0:
            raise RuntimeError(f"ffmpeg failed encoding dual clips ({ra}, {rb})")
        return self.frame_count / self.fps, self.stone_times


def _record_hook_clip(browser: Browser) -> tuple[Path, list[float]]:
    print("[capture] Recording Clip 1 (4K PNG: 15x15 human-vs-NNUE + analysis panel)...")
    ctx = browser.new_context(viewport={"width": 1920, "height": 1080}, device_scale_factor=2)
    ctx.add_init_script(INIT_SCRIPT)
    page = ctx.new_page()
    page.goto(WEB_URL, wait_until="networkidle")
    page.locator(".board").wait_for(state="visible", timeout=15000)

    # Warmup: load/verify 97 MiB NNUE weights & warm Web Worker before recording starts
    page.locator('button[aria-label="对局设置"]').click()
    _set_range(page, "AI 思考时间", 400)
    page.locator('button.primary-button:has-text("开始对局")').click()
    page.locator('button.intersection[aria-label="H8，空位"]').click()
    page.locator('.game-status .turn:has-text("黑棋行棋")').wait_for(timeout=45000)
    page.locator('button[aria-label="重新开始"]').click()
    page.locator('.game-status .turn:has-text("黑棋行棋")').wait_for(timeout=10000)
    time.sleep(0.3)

    dst = CLIPS_DIR / "raw_hook.mp4"
    rec = LiveRecorder(page, dst)
    rec.hold(0.4)

    candidates = ["H8", "J9", "G7", "J8", "F6", "K9", "H10", "G8", "K7"]
    played = 0
    for pt in candidates:
        if played >= 4:
            break
        sel = f'button.intersection[aria-label="{pt}，空位"]'
        if page.locator(sel).count() == 0:
            continue
        rec.smooth_click(sel, duration_sec=0.33)
        played += 1
        rec.wait_until(
            """() => {
              const t = document.querySelector('.game-status .turn')?.textContent || '';
              return t.includes('黑棋行棋') || t.includes('获胜') || t.includes('和棋');
            }""",
            timeout=15.0,
        )
        rec.hold(0.30)

    rec.smooth_click('button[aria-label="分析"]', duration_sec=0.36)
    rec.wait_until("() => document.querySelector('dialog.panel .analysis-move') !== null", timeout=5.0)
    page.evaluate("() => window.__hideCursor()")
    rec.hold(4.2)

    dur, stones = rec.close()
    ctx.close()
    print(f"[capture] 4K Hook clip saved ({dur:.2f}s, {len(stones)} stones)")
    return dst, stones


def _record_modes_clip(browser: Browser) -> tuple[Path, list[float]]:
    print("[capture] Recording Clip 2 (4K PNG: 20x20 AI-AI, pause, step, undo)...")
    ctx = browser.new_context(viewport={"width": 1920, "height": 1080}, device_scale_factor=2)
    ctx.add_init_script(INIT_SCRIPT)
    page = ctx.new_page()
    page.goto(WEB_URL, wait_until="networkidle")
    page.locator(".board").wait_for(state="visible", timeout=15000)

    # Warmup NNUE cache
    page.locator('button.intersection[aria-label="H8，空位"]').click()
    page.locator('.game-status .turn:has-text("黑棋行棋")').wait_for(timeout=45000)
    page.locator('button[aria-label="重新开始"]').click()
    page.locator('.game-status .turn:has-text("黑棋行棋")').wait_for(timeout=10000)
    time.sleep(0.25)

    dst = CLIPS_DIR / "raw_modes.mp4"
    rec = LiveRecorder(page, dst)
    rec.hold(0.3)

    rec.smooth_click('button[aria-label="对局设置"]', duration_sec=0.28)
    rec.smooth_click('[role="group"][aria-label="模式"] button:has-text("机机")', duration_sec=0.22)
    rec.smooth_click('[role="group"][aria-label="棋盘"] button:has-text("20")', duration_sec=0.22)
    _set_range(page, "黑棋思考时间", 200)
    _set_range(page, "白棋思考时间", 200)
    rec.snap(2)
    rec.smooth_click('button.primary-button:has-text("开始对局")', duration_sec=0.26)

    rec.wait_until("() => document.querySelectorAll('.intersection .stone').length >= 8", timeout=25.0)
    rec.hold(0.4)

    rec.smooth_click('button[aria-label="暂停对弈"]', duration_sec=0.26)
    rec.wait_until(
        "() => (document.querySelector('.game-status .turn')?.textContent || '').includes('已暂停')",
        timeout=10.0,
    )
    rec.hold(0.45)

    for _ in range(2):
        before = page.locator(".intersection .stone").count()
        rec.smooth_click('button[aria-label="单步落子"]', duration_sec=0.22)
        rec.wait_until(
            "(prev) => document.querySelectorAll('.intersection .stone').length > prev",
            timeout=10.0,
            arg=before,
        )
        rec.hold(0.55)

    rec.smooth_click('button[aria-label="悔棋"]', duration_sec=0.22)
    page.evaluate("() => window.__hideCursor()")
    rec.hold(1.3)

    dur, stones = rec.close()
    ctx.close()
    print(f"[capture] 4K Modes clip saved ({dur:.2f}s, {len(stones)} stones)")
    return dst, stones


def _record_online_clip(browser: Browser) -> tuple[Path, list[float]]:
    print("[capture] Recording Clip 3 (4K PNG: dual-window room join, undo reply, reload reconnect)...")
    ctx_a = browser.new_context(viewport={"width": 960, "height": 1080}, device_scale_factor=2)
    ctx_b = browser.new_context(viewport={"width": 960, "height": 1080}, device_scale_factor=2)
    ctx_a.add_init_script(INIT_SCRIPT)
    ctx_b.add_init_script(INIT_SCRIPT)

    page_a = ctx_a.new_page()
    page_b = ctx_b.new_page()
    page_a.goto(WEB_URL, wait_until="networkidle")
    page_b.goto(WEB_URL, wait_until="networkidle")
    page_a.locator(".board").wait_for(state="visible", timeout=15000)
    page_b.locator(".board").wait_for(state="visible", timeout=15000)
    time.sleep(0.25)

    part_a = CLIPS_DIR / "online_a.mp4"
    part_b = CLIPS_DIR / "online_b.mp4"
    rec = DualLiveRecorder(page_a, page_b, part_a, part_b)
    rec.hold(0.3)

    # Left: create room
    rec.smooth_click("a", 'button[aria-label="对局设置"]', duration_sec=0.22)
    rec.smooth_click("a", '[role="group"][aria-label="模式"] button:has-text("联机")', duration_sec=0.20)
    page_a.locator('label.setting-row:has-text("昵称") input.text-input').fill("甲")
    rec.snap("a", 2)
    rec.smooth_click("a", 'button.primary-button:has-text("创建房间")', duration_sec=0.22)
    rec.wait_until("a", "() => document.querySelector('button.room-code strong') !== null", timeout=10.0)
    code = page_a.locator("button.room-code strong").inner_text().strip()
    rec.smooth_click("a", "button.room-code", duration_sec=0.18)

    # Right: join room
    rec.smooth_click("b", 'button[aria-label="对局设置"]', duration_sec=0.22)
    rec.smooth_click("b", '[role="group"][aria-label="模式"] button:has-text("联机")', duration_sec=0.20)
    page_b.locator('label.setting-row:has-text("昵称") input.text-input').fill("乙")
    page_b.locator('input[aria-label="房间号"]').fill(code)
    rec.snap("b", 2)
    rec.smooth_click("b", 'button.secondary-button:has-text("加入")', duration_sec=0.22)

    rec.wait_until("a", "() => document.querySelector('.online-players') !== null", timeout=10.0)
    rec.wait_until("b", "() => document.querySelector('.online-players') !== null", timeout=10.0)
    rec.hold(0.35)

    def active_and_passive() -> tuple[str, str]:
        turn_a = page_a.locator(".game-status .turn").inner_text()
        if "轮到你" in turn_a:
            return "a", "b"
        return "b", "a"

    for pt in ["H8", "J9", "G7", "H9"]:
        act, _pas = active_and_passive()
        rec.smooth_click(act, f'button.intersection[aria-label="{pt}，空位"]', duration_sec=0.24)
        rec.hold(0.35)

    act, pas = active_and_passive()
    rec.smooth_click(act, 'button[aria-label="请求悔棋"]', duration_sec=0.22)
    rec.wait_until(
        pas,
        "() => document.querySelector('.online-prompt') !== null",
        timeout=8.0,
    )
    rec.hold(0.4)
    rec.smooth_click(pas, '.online-prompt:has-text("对手请求悔棋") button:has-text("同意")', duration_sec=0.22)
    rec.hold(0.45)

    # Reload page_b to demonstrate token auto-reconnect back to exact seat
    page_b.reload(wait_until="networkidle")
    rec.wait_until("b", "() => document.querySelector('.online-players') !== null", timeout=10.0)
    rec.hold(0.45)

    act, _pas = active_and_passive()
    rec.smooth_click(act, 'button.intersection[aria-label="J8，空位"]', duration_sec=0.22)
    page_a.evaluate("() => window.__hideCursor()")
    page_b.evaluate("() => window.__hideCursor()")
    rec.hold(1.1)

    dur, stones = rec.close()
    ctx_a.close()
    ctx_b.close()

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
            "[0:v][1:v]hstack=inputs=2,drawbox=x=1918:y=0:w=4:h=2160:color=#e5e5e5@1:t=fill,format=yuv420p[v]",
            "-map",
            "[v]",
            "-c:v",
            "libx264",
            "-crf",
            "10",
            "-preset",
            "ultrafast",
            "-tune",
            "stillimage",
            "-an",
            str(dst),
        ],
        check=True,
    )
    print(f"[capture] 4K Online dual clip saved ({dur:.2f}s, {len(stones)} stones)")
    return dst, stones


def capture_all(force: bool = False) -> dict[str, Any]:
    CLIPS_DIR.mkdir(parents=True, exist_ok=True)
    events_path = CLIPS_DIR / "stone_events.json"
    required = [CLIPS_DIR / "raw_hook.mp4", CLIPS_DIR / "raw_modes.mp4", CLIPS_DIR / "raw_online.mp4"]
    if not force and events_path.exists() and all(p.exists() for p in required):
        print("[capture] Using cached Playwright clips.")
        return json.loads(events_path.read_text(encoding="utf-8"))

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
