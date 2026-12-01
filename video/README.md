# Gomoku 视频生成管线

纯代码渲染与 Playwright 自动录屏结合的 3 分钟技术介绍视频流水线，输出 `3840×2160 (4K) @ 30fps` MP4 与同步 SRT 字幕。

## 目录结构

- `script.toml`：全部旁白短句 `clauses`、`[pronunciation]` 多音字/符号读音映射表、语速音色与各幕公式配置（独立文件，可直接修改）
- `tts_and_timeline.py`：基于 `edge-tts` 的 `WordBoundary` 逐词时间戳合成配音、精确对齐语义短句与字幕轨
- `capture_demos.py`：启动本地 Vite 与联机 WebSocket 服务，由 Playwright 录制真实网页对弈、机机推演与双人联机画面
- `stage.html` & `render_scenes.py`：基于同款极简视觉语言与本地缓存的 MathJax SVG 公式逐帧渲染架构、`line11` 增量评估、VCF 对比与 SPRT 动效
- `audio_mix.py`：合成棋子落子声效、精准对齐混音并封装最终成片
- `build.py`：一键串联全流程的入口脚本

## 运行命令

在仓库根目录执行完整构建（首次会自动录制浏览器实机画面）：

```powershell
uv run --no-project --with edge-tts --with playwright --with numpy python video/build.py
```

仅修改 `video/script.toml` 中的文案或标题后，可跳过浏览器重新录屏，快速重建成片：

```powershell
uv run --no-project --with edge-tts --with playwright --with numpy python video/build.py --skip-capture
```

如需强制重新录制 Playwright 实机素材，添加 `--force-capture`。

## 输出产物

- `video/out/gomoku-intro.mp4`（同时同步至 `artifacts/video/gomoku-intro.mp4`）
- `video/out/gomoku-intro.srt`（同时同步至 `artifacts/video/gomoku-intro.srt`）
