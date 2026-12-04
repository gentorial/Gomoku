from __future__ import annotations

import array
import asyncio
import hashlib
import json
import re
import subprocess
import tomllib
import wave
from pathlib import Path
from typing import Any

import edge_tts

VIDEO_DIR = Path(__file__).resolve().parent
CACHE_DIR = VIDEO_DIR / ".cache"
TTS_DIR = CACHE_DIR / "tts"
OUT_DIR = VIDEO_DIR / "out"
SCRIPT_PATH = VIDEO_DIR / "script.toml"

SAMPLE_RATE = 48000


def _run(cmd: list[str]) -> str:
    proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def probe_duration(path: Path) -> float:
    out = _run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ]
    )
    return float(out)


def _apply_pronunciation(text: str, rules: list[tuple[str, str]]) -> str:
    out = text
    for src, dst in rules:
        out = out.replace(src, dst)
    return out


def _clean_subtitle(text: str) -> str:
    cleaned = text.strip().rstrip("。，；：、！？")
    return cleaned


def _normalize_clauses(
    seg: dict[str, Any], pron_rules: list[tuple[str, str]]
) -> list[dict[str, str]]:
    raw_clauses = seg.get("clauses")
    if raw_clauses is None:
        raw_text = str(seg["text"]).strip()
        parts = re.split(r"(?<=[，；：。！？])|——", raw_text)
        raw_clauses = [p.strip() for p in parts if p and p.strip()]

    out: list[dict[str, str]] = []
    for item in raw_clauses:
        if isinstance(item, str):
            sub_raw = item
            say_raw = item
        else:
            sub_raw = str(item["sub"])
            say_raw = str(item.get("say", sub_raw))
        out.append(
            {
                "sub": _clean_subtitle(sub_raw),
                "say": _apply_pronunciation(say_raw.strip(), pron_rules),
            }
        )
    return out


def _tts_cache_key(voice: str, rate: str, volume: str, pitch: str, text: str) -> str:
    payload = f"v2|{voice}|{rate}|{volume}|{pitch}|{text}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:20]


def _trim_pcm_with_boundaries(
    raw_wav: Path,
    dst_wav: Path,
    words: list[tuple[float, float, str]],
) -> list[dict[str, Any]]:
    with wave.open(str(raw_wav), "rb") as wf:
        assert wf.getframerate() == SAMPLE_RATE
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        n_frames = wf.getnframes()
        samples = array.array("h")
        samples.frombytes(wf.readframes(n_frames))

    raw_dur = n_frames / SAMPLE_RATE
    if words:
        head_trim = max(0.0, words[0][0] - 0.035)
        tail_end = min(raw_dur, words[-1][1] + 0.075)
    else:
        head_trim = 0.0
        tail_end = raw_dur

    s0 = max(0, min(n_frames - 1, int(round(head_trim * SAMPLE_RATE))))
    s1 = max(s0 + 1, min(n_frames, int(round(tail_end * SAMPLE_RATE))))
    sliced = samples[s0:s1]

    # 4ms linear fade-in/out to prevent boundary clicks
    fade_n = min(len(sliced) // 4, int(SAMPLE_RATE * 0.004))
    for i in range(fade_n):
        gain = i / max(1, fade_n)
        sliced[i] = int(sliced[i] * gain)
        sliced[-1 - i] = int(sliced[-1 - i] * gain)

    with wave.open(str(dst_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(sliced.tobytes())

    trimmed_dur = len(sliced) / SAMPLE_RATE
    shifted: list[dict[str, Any]] = []
    for st, en, txt in words:
        shifted.append(
            {
                "start": round(max(0.0, st - head_trim), 4),
                "end": round(min(trimmed_dur, max(0.0, en - head_trim)), 4),
                "text": txt,
            }
        )
    return shifted


async def _synthesize_one(
    sem: asyncio.Semaphore,
    full_say: str,
    voice: str,
    rate: str,
    volume: str,
    pitch: str,
    wav_path: Path,
    words_path: Path,
) -> None:
    if (
        wav_path.exists()
        and wav_path.stat().st_size > 1000
        and words_path.exists()
        and words_path.stat().st_size > 10
    ):
        return

    mp3_path = wav_path.with_suffix(".raw.mp3")
    raw_wav = wav_path.with_suffix(".raw.wav")
    raw_words: list[tuple[float, float, str]] = []

    async with sem:
        last_err: Exception | None = None
        for attempt in range(4):
            raw_words.clear()
            audio_chunks: list[bytes] = []
            try:
                comm = edge_tts.Communicate(
                    full_say,
                    voice=voice,
                    rate=rate,
                    volume=volume,
                    pitch=pitch,
                    boundary="WordBoundary",
                )
                async for chunk in comm.stream():
                    ctype = chunk["type"]
                    if ctype == "audio":
                        audio_chunks.append(chunk["data"])
                    elif ctype == "WordBoundary":
                        st = chunk["offset"] / 1e7
                        en = (chunk["offset"] + chunk["duration"]) / 1e7
                        raw_words.append((st, en, chunk["text"]))
                if not audio_chunks:
                    raise RuntimeError("Empty audio stream returned by edge-tts")
                mp3_path.write_bytes(b"".join(audio_chunks))
                break
            except Exception as exc:  # pragma: no cover - network retry
                last_err = exc
                await asyncio.sleep(1.2 * (attempt + 1))
        else:
            raise RuntimeError(f"edge-tts failed after retries for: {full_say}") from last_err

    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-i",
            str(mp3_path),
            "-ar",
            str(SAMPLE_RATE),
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
            str(raw_wav),
        ],
        check=True,
    )
    shifted_words = _trim_pcm_with_boundaries(raw_wav, wav_path, raw_words)
    words_path.write_text(
        json.dumps(shifted_words, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    mp3_path.unlink(missing_ok=True)
    raw_wav.unlink(missing_ok=True)


async def synthesize_all(
    segments: list[dict[str, Any]],
    voice: str,
    rate: str,
    volume: str,
    pitch: str,
) -> dict[str, tuple[Path, Path]]:
    TTS_DIR.mkdir(parents=True, exist_ok=True)
    sem = asyncio.Semaphore(4)
    tasks = []
    paths: dict[str, tuple[Path, Path]] = {}
    for seg in segments:
        key = _tts_cache_key(voice, rate, volume, pitch, seg["full_say"])
        wav_path = TTS_DIR / f"{key}.wav"
        words_path = TTS_DIR / f"{key}.words.json"
        paths[seg["uid"]] = (wav_path, words_path)
        tasks.append(
            _synthesize_one(
                sem,
                seg["full_say"],
                voice,
                rate,
                volume,
                pitch,
                wav_path,
                words_path,
            )
        )
    await asyncio.gather(*tasks)
    return paths


def _align_clauses(
    clauses: list[dict[str, str]],
    words: list[dict[str, Any]],
    seg_start: float,
    seg_dur: float,
    scene_id: str,
) -> list[dict[str, Any]]:
    full_say = ""
    spans: list[tuple[int, int]] = []
    for cl in clauses:
        s = len(full_say)
        full_say += cl["say"]
        spans.append((s, len(full_say)))

    clause_words: list[list[dict[str, Any]]] = [[] for _ in clauses]
    cur = 0
    lower_say = full_say.lower()
    for w in words:
        txt = str(w["text"])
        idx = full_say.find(txt, cur)
        if idx == -1:
            idx = lower_say.find(txt.lower(), cur)
        if idx == -1:
            # Fallback for punctuation/whitespace differences
            stripped = re.sub(r"[\s_\W]+", "", txt.lower())
            if stripped:
                pos = cur
                while pos < len(lower_say) and not lower_say[pos].isalnum():
                    pos += 1
                idx = pos if pos < len(lower_say) else cur
            else:
                idx = cur
        cur = min(len(full_say), idx + max(1, len(txt)))
        assigned = False
        for ci, (cs, ce) in enumerate(spans):
            if cs <= idx < ce:
                clause_words[ci].append(w)
                assigned = True
                break
        if not assigned and clause_words:
            clause_words[-1].append(w)

    cues: list[dict[str, Any]] = []
    for ci, cl in enumerate(clauses):
        cw = clause_words[ci]
        if cw:
            st = seg_start + float(cw[0]["start"])
            en = seg_start + float(cw[-1]["end"])
        else:
            # Fallback proportional span if a clause had no emitted WordBoundary
            prev_en = cues[-1]["end_sec"] if cues else seg_start
            rem = max(0.2, (seg_start + seg_dur - prev_en) / max(1, len(clauses) - ci))
            st = prev_en
            en = st + rem
        cues.append(
            {
                "scene_id": scene_id,
                "start_sec": round(st, 4),
                "end_sec": round(en, 4),
                "text": cl["sub"],
            }
        )

    # Smooth small intra-segment gaps so subtitles don't flicker between comma pauses
    for ci in range(len(cues) - 1):
        gap = cues[ci + 1]["start_sec"] - cues[ci]["end_sec"]
        if 0.0 < gap < 0.38:
            cues[ci]["end_sec"] = round(cues[ci + 1]["start_sec"] - 0.03, 4)
        elif cues[ci]["end_sec"] > cues[ci + 1]["start_sec"]:
            cues[ci]["end_sec"] = round(cues[ci + 1]["start_sec"], 4)
    return cues


def _format_srt_ts(sec: float) -> str:
    ms = max(0, round(sec * 1000))
    h, rem = divmod(ms, 3600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _format_ass_ts(sec: float) -> str:
    cs = max(0, round(sec * 100))
    h, rem = divmod(cs, 360_000)
    m, rem = divmod(rem, 6000)
    s, cs = divmod(rem, 100)
    return f"{h:d}:{m:02d}:{s:02d}.{cs:02d}"


def _build_subtitles(
    cues: list[dict[str, Any]],
    font_name: str,
    font_size: int,
    width: int = 3840,
    height: int = 2160,
) -> tuple[str, str]:
    scale = width / 1920.0
    outline = round(10 * scale)
    margin_lr = round(80 * scale)
    margin_v = round(28 * scale)
    spacing = round(0.4 * scale, 2)
    srt_lines: list[str] = []
    ass_header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 1
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{font_name},{font_size},&H001C1C1C,&H001C1C1C,&H14F4F4F4,&H14F4F4F4,0,0,0,0,100,100,{spacing},0,3,{outline},0,2,{margin_lr},{margin_lr},{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    ass_lines = [ass_header.rstrip("\n")]
    for idx, cue in enumerate(cues, start=1):
        start = cue["start_sec"]
        end = cue["end_sec"]
        text = cue["text"]
        srt_lines.append(f"{idx}\n{_format_srt_ts(start)} --> {_format_srt_ts(end)}\n{text}\n")
        ass_text = text.replace("{", "(").replace("}", ")")
        ass_lines.append(
            f"Dialogue: 0,{_format_ass_ts(start)},{_format_ass_ts(end)},Default,,0,0,0,,{ass_text}"
        )
    return "\n".join(srt_lines), "\n".join(ass_lines) + "\n"


def _compute_timeline(
    data: dict[str, Any],
    pron_rules: list[tuple[str, str]],
    media_map: dict[str, tuple[Path, Path]],
) -> dict[str, Any]:
    meta = data["meta"]
    fps = int(meta["fps"])
    cursor = 0.0
    scenes_out: list[dict[str, Any]] = []
    cues: list[dict[str, Any]] = []

    for s_idx, scene in enumerate(data["scenes"]):
        pre_pad = float(scene.get("pre_pad", 0.4))
        seg_gap = float(scene.get("segment_gap", 0.35))
        part_gap = float(scene.get("part_gap", 0.45))
        post_pad = float(scene.get("post_pad", 0.7))

        scene_start = cursor
        cursor += pre_pad

        segs_out: list[dict[str, Any]] = []
        raw_segs = scene["segments"]
        parts_order: list[str] = []
        for idx, seg in enumerate(raw_segs):
            part = seg.get("part", "default")
            if part not in parts_order:
                parts_order.append(part)
            uid = f"{scene['id']}__seg_{idx:02d}"
            wav_path, words_path = media_map[uid]
            dur = probe_duration(wav_path)
            words = json.loads(words_path.read_text(encoding="utf-8"))
            clauses = _normalize_clauses(seg, pron_rules)
            full_say = "".join(c["say"] for c in clauses)

            seg_start = cursor
            seg_end = seg_start + dur
            segs_out.append(
                {
                    "uid": uid,
                    "part": part,
                    "text": " ".join(c["sub"] for c in clauses),
                    "say": full_say,
                    "wav": str(wav_path),
                    "words_json": str(words_path),
                    "start_sec": round(seg_start, 4),
                    "end_sec": round(seg_end, 4),
                    "duration_sec": round(dur, 4),
                }
            )

            cues.extend(_align_clauses(clauses, words, seg_start, dur, scene["id"]))

            cursor = seg_end
            if idx < len(raw_segs) - 1:
                next_part = raw_segs[idx + 1].get("part", "default")
                cursor += part_gap if next_part != part else seg_gap

        cursor += post_pad
        raw_scene_dur = cursor - scene_start
        frames = max(1, round(raw_scene_dur * fps))
        scene_dur = frames / fps
        scene_end = scene_start + scene_dur
        cursor = scene_end

        parts_cfg = {p["name"]: p for p in scene.get("parts", [])}
        parts_out: list[dict[str, Any]] = []
        if len(parts_order) > 1 or parts_cfg:
            for p_idx, pname in enumerate(parts_order):
                p_segs = [s for s in segs_out if s["part"] == pname]
                p_start = scene_start if p_idx == 0 else parts_out[-1]["end_sec"]
                if p_idx < len(parts_order) - 1:
                    raw_p_end = p_segs[-1]["end_sec"] + part_gap * 0.5
                    p_frames = max(1, round((raw_p_end - p_start) * fps))
                    p_end = p_start + p_frames / fps
                else:
                    p_end = scene_end
                pcfg = parts_cfg.get(pname, {})
                parts_out.append(
                    {
                        "name": pname,
                        "kind": pcfg.get("kind"),
                        "clip": pcfg.get("clip"),
                        "stage_mode": pcfg.get("stage_mode"),
                        "title": pcfg.get("title", ""),
                        "start_sec": round(p_start, 4),
                        "end_sec": round(p_end, 4),
                        "duration_sec": round(p_end - p_start, 4),
                        "frames": round((p_end - p_start) * fps),
                    }
                )

        scenes_out.append(
            {
                "index": s_idx,
                "id": scene["id"],
                "kind": scene["kind"],
                "clip": scene.get("clip"),
                "stage_mode": scene.get("stage_mode"),
                "closing_mode": scene.get("closing_mode"),
                "title": scene.get("title", ""),
                "ui": scene.get("ui", {}),
                "start_sec": round(scene_start, 4),
                "end_sec": round(scene_end, 4),
                "duration_sec": round(scene_dur, 4),
                "frames": frames,
                "parts": parts_out,
                "segments": segs_out,
            }
        )

    total_frames = sum(s["frames"] for s in scenes_out)
    total_duration = total_frames / fps
    return {
        "meta": meta,
        "total_duration_sec": round(total_duration, 4),
        "total_frames": total_frames,
        "scenes": scenes_out,
        "cues": cues,
    }


def build_timeline() -> dict[str, Any]:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    with SCRIPT_PATH.open("rb") as fh:
        data = tomllib.load(fh)

    meta = data["meta"]
    raw_pron: dict[str, str] = data.get("pronunciation", {})
    pron_rules = sorted(raw_pron.items(), key=lambda kv: len(kv[0]), reverse=True)

    flat_segments: list[dict[str, Any]] = []
    for scene in data["scenes"]:
        for idx, seg in enumerate(scene["segments"]):
            clauses = _normalize_clauses(seg, pron_rules)
            flat_segments.append(
                {
                    "uid": f"{scene['id']}__seg_{idx:02d}",
                    "full_say": "".join(c["say"] for c in clauses),
                }
            )

    rate = str(meta.get("rate", "+0%"))
    voice = str(meta["voice"])
    volume = str(meta.get("volume", "+0%"))
    pitch = str(meta.get("pitch", "+0Hz"))

    media_map = asyncio.run(synthesize_all(flat_segments, voice, rate, volume, pitch))
    timeline = _compute_timeline(data, pron_rules, media_map)

    max_dur = meta.get("max_duration_sec")
    if max_dur is not None and timeline["total_duration_sec"] > float(max_dur):
        for _ in range(3):
            if timeline["total_duration_sec"] <= float(max_dur):
                break
            m = re.fullmatch(r"([+-]?\d+)%", rate.strip())
            cur_pct = int(m.group(1)) if m else 0
            ratio = timeline["total_duration_sec"] / max(30.0, float(max_dur) - 3.0)
            new_pct = min(60, max(cur_pct + 4, round((100 + cur_pct) * ratio - 100)))
            new_rate = f"{new_pct:+d}%"
            print(
                f"[tts] Duration {timeline['total_duration_sec']:.2f}s > {float(max_dur):.1f}s; "
                f"speeding up {rate} -> {new_rate}"
            )
            rate = new_rate
            meta["rate"] = rate
            media_map = asyncio.run(synthesize_all(flat_segments, voice, rate, volume, pitch))
            timeline = _compute_timeline(data, pron_rules, media_map)
        if timeline["total_duration_sec"] > 180.0:
            raise RuntimeError(
                f"Total duration {timeline['total_duration_sec']:.2f}s still exceeds 180s cap!"
            )

    srt_text, ass_text = _build_subtitles(
        timeline["cues"],
        str(meta.get("subtitle_font", "Microsoft YaHei UI")),
        int(meta.get("subtitle_size", 52)),
        int(meta.get("width", 3840)),
        int(meta.get("height", 2160)),
    )
    (CACHE_DIR / "subtitles.srt").write_text(srt_text, encoding="utf-8")
    (CACHE_DIR / "subtitles.ass").write_text(ass_text, encoding="utf-8")
    (OUT_DIR / "gomoku-intro.srt").write_text(srt_text, encoding="utf-8")
    (CACHE_DIR / "timeline.json").write_text(
        json.dumps(timeline, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return timeline


if __name__ == "__main__":
    tl = build_timeline()
    print(
        f"[tts] Total timeline: {tl['total_duration_sec']:.2f}s ({tl['total_frames']} frames), rate={tl['meta']['rate']}"
    )
    for s in tl["scenes"]:
        print(f"  - {s['id']}: {s['start_sec']:.2f}s .. {s['end_sec']:.2f}s ({s['duration_sec']:.2f}s)")
