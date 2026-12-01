from __future__ import annotations

import json
import shutil
import subprocess
import wave
from pathlib import Path

import numpy as np

ROOT_DIR = Path(__file__).resolve().parent.parent
VIDEO_DIR = Path(__file__).resolve().parent
CACHE_DIR = VIDEO_DIR / ".cache"
OUT_DIR = VIDEO_DIR / "out"
ARTIFACTS_VIDEO_DIR = ROOT_DIR / "artifacts" / "video"

SAMPLE_RATE = 48000


def _read_wav_mono(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as wf:
        assert wf.getframerate() == SAMPLE_RATE
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        frames = wf.readframes(wf.getnframes())
    data = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    return data


def _write_wav_stereo(path: Path, stereo: np.ndarray) -> None:
    clipped = np.clip(stereo, -0.98, 0.98)
    pcm = (clipped * 32767.0).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm.tobytes())


def _synth_stone_click(pitch_scale: float = 1.0, seed: int = 0) -> np.ndarray:
    dur = 0.06
    n = int(SAMPLE_RATE * dur)
    t = np.arange(n, dtype=np.float32) / SAMPLE_RATE
    rng = np.random.default_rng(seed)

    # Wood board resonance + slate stone contact transient
    body = np.sin(2.0 * np.pi * (820.0 * pitch_scale) * t) * np.exp(-t / 0.011)
    snap = np.sin(2.0 * np.pi * (2350.0 * pitch_scale) * t) * np.exp(-t / 0.004)
    noise = rng.normal(0.0, 1.0, n).astype(np.float32) * np.exp(-t / 0.0025)

    sig = 0.52 * body + 0.34 * snap + 0.22 * noise
    # Soft attack over 0.4ms to prevent digital pop
    att = max(1, int(SAMPLE_RATE * 0.0004))
    sig[:att] *= np.linspace(0.0, 1.0, att, dtype=np.float32)
    peak = float(np.max(np.abs(sig))) or 1.0
    return (sig / peak) * 0.19  # ~ -14.4 dBFS subtle click


def mix_and_mux() -> Path:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    ARTIFACTS_VIDEO_DIR.mkdir(parents=True, exist_ok=True)

    timeline = json.loads((CACHE_DIR / "timeline.json").read_text(encoding="utf-8"))
    manifest = json.loads((CACHE_DIR / "rendered_manifest.json").read_text(encoding="utf-8"))

    total_dur = float(timeline["total_duration_sec"])
    total_samples = int(round(total_dur * SAMPLE_RATE))
    master_mono = np.zeros(total_samples, dtype=np.float32)

    # Place narration segments sample-accurately
    for scene in timeline["scenes"]:
        for seg in scene["segments"]:
            wav = _read_wav_mono(Path(seg["wav"]))
            # Normalize speech segment RMS slightly for uniform presence
            rms = float(np.sqrt(np.mean(wav * wav)))
            if rms > 1e-4:
                gain = min(2.4, 0.21 / rms)
                wav = wav * gain
            start_idx = int(round(float(seg["start_sec"]) * SAMPLE_RATE))
            end_idx = min(total_samples, start_idx + len(wav))
            if end_idx > start_idx:
                master_mono[start_idx:end_idx] += wav[: end_idx - start_idx]

    # Place tactile stone clicks at exact visual drop times
    clicks = [
        _synth_stone_click(0.96, 11),
        _synth_stone_click(1.00, 22),
        _synth_stone_click(1.04, 33),
    ]
    for idx, st in enumerate(manifest["stone_times"]):
        click = clicks[idx % len(clicks)]
        s_idx = int(round(float(st) * SAMPLE_RATE))
        e_idx = min(total_samples, s_idx + len(click))
        if 0 <= s_idx < e_idx:
            master_mono[s_idx:e_idx] += click[: e_idx - s_idx]

    # Soft limiter guard at -1 dBFS (~0.89)
    peak = float(np.max(np.abs(master_mono)))
    if peak > 0.89:
        master_mono *= 0.89 / peak

    stereo = np.stack([master_mono, master_mono], axis=1)
    master_wav = CACHE_DIR / "master_audio.wav"
    _write_wav_stereo(master_wav, stereo)

    # Write ffmpeg concat list relative to CACHE_DIR (ffmpeg resolves relative to list file)
    concat_file = CACHE_DIR / "concat.txt"
    concat_lines = []
    for chunk in manifest["chunks"]:
        rel = Path(chunk["path"]).relative_to(CACHE_DIR).as_posix()
        concat_lines.append(f"file '{rel}'")
    concat_file.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")

    # Concatenate video chunks lossless-fast first, then burn relative ASS subtitles & mux audio
    raw_concat_mp4 = CACHE_DIR / "concat_raw.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            ".cache/concat.txt",
            "-c",
            "copy",
            ".cache/concat_raw.mp4",
        ],
        cwd=str(VIDEO_DIR),
        check=True,
    )

    out_mp4 = OUT_DIR / "gomoku-intro.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-i",
            ".cache/concat_raw.mp4",
            "-i",
            ".cache/master_audio.wav",
            "-vf",
            "ass=.cache/subtitles.ass",
            "-c:v",
            "libx264",
            "-crf",
            "14",
            "-preset",
            "medium",
            "-tune",
            "stillimage",
            "-profile:v",
            "high",
            "-level:v",
            "5.1",
            "-pix_fmt",
            "yuv420p",
            "-r",
            str(timeline["meta"]["fps"]),
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ar",
            str(SAMPLE_RATE),
            "-shortest",
            "-movflags",
            "+faststart",
            "out/gomoku-intro.mp4",
        ],
        cwd=str(VIDEO_DIR),
        check=True,
    )

    shutil.copy2(out_mp4, ARTIFACTS_VIDEO_DIR / "gomoku-intro.mp4")
    shutil.copy2(OUT_DIR / "gomoku-intro.srt", ARTIFACTS_VIDEO_DIR / "gomoku-intro.srt")
    raw_concat_mp4.unlink(missing_ok=True)
    print(f"[audio] Master MP4 built: {out_mp4}")
    return out_mp4


if __name__ == "__main__":
    mix_and_mux()
