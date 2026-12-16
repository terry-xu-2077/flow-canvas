"""Studio voiceover time-remapping & pitch DSP engine (FFmpeg WSOLA + SoXR + RubberBand + Praat TD-PSOLA)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

PSOLA_SCRIPT = Path(__file__).resolve().parent / "psola_pitch.py"

FFMPEG_CANDIDATES = (
    r"D:\Applications\ffmpeg\bin\ffmpeg.exe",
    r"C:\ffmpeg\bin\ffmpeg.exe",
    r"C:\Program Files\ffmpeg\bin\ffmpeg.exe",
    r"D:\ffmpeg\bin\ffmpeg.exe",
)

PYTHON_PSOLA_CANDIDATES = (
    r"C:\Users\ORICO\AppData\Local\Programs\Python\Python312\python.exe",
    r"C:\Users\ORICO\AppData\Local\Programs\Python\Python311\python.exe",
)


@dataclass
class FfmpegInfo:
    available: bool = False
    path: str = ""
    ffprobe_path: str = "ffprobe"
    version: str = ""
    has_rubberband: bool = False
    has_soxr: bool = False
    has_alimiter: bool = False
    has_loudnorm: bool = False
    has_psola: bool = False
    psola_python: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "path": self.path,
            "version": self.version,
            "hasRubberband": self.has_rubberband,
            "hasSoxr": self.has_soxr,
            "hasAlimiter": self.has_alimiter,
            "hasLoudnorm": self.has_loudnorm,
            "hasPsola": self.has_psola,
        }


@dataclass
class EditSession:
    file_id: str
    file_name: str
    dir: Path
    src_wav_path: Path
    sample_rate: int
    channels: int
    duration: float
    original_codec: str
    created_at: float = field(default_factory=time.time)


def _run_subprocess_sync(args: list[str], timeout: float = 30.0) -> tuple[int, str, str]:
    kwargs: dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    proc = subprocess.run(args, timeout=timeout, **kwargs)
    return (
        proc.returncode,
        proc.stdout.decode("utf-8", errors="replace"),
        proc.stderr.decode("utf-8", errors="replace"),
    )


def _detect_psola_python() -> str:
    if not PSOLA_SCRIPT.is_file():
        return ""
    import sys

    candidates = [sys.executable]
    which_py = shutil.which("python")
    if which_py:
        candidates.append(which_py)
    candidates.extend(PYTHON_PSOLA_CANDIDATES)
    seen: set[str] = set()
    for py in candidates:
        if not py or py in seen:
            continue
        seen.add(py)
        if py != sys.executable and not Path(py).is_file():
            continue
        try:
            code, _, _ = _run_subprocess_sync([py, "-c", "import parselmouth, soundfile, numpy"], timeout=8.0)
            if code == 0:
                return py
        except Exception:
            continue
    return ""


def detect_ffmpeg_sync(custom_path: str = "") -> FfmpegInfo:
    cands: list[str] = []
    if custom_path:
        cands.append(custom_path)
    env_ff = os.environ.get("FFMPEG_PATH", "").strip()
    if env_ff:
        cands.append(env_ff)
    cands.extend(FFMPEG_CANDIDATES)
    which_ff = shutil.which("ffmpeg")
    if which_ff:
        cands.append(which_ff)
    cands.append("ffmpeg")

    psola_py = _detect_psola_python()

    for cand in cands:
        if not cand:
            continue
        if cand != "ffmpeg" and not Path(cand).is_file():
            continue
        try:
            code, out, _ = _run_subprocess_sync([cand, "-version"], timeout=6.0)
            if code != 0:
                continue
            first_line = (out.splitlines()[0] if out else "").strip()
            has_soxr = "--enable-libsoxr" in out
            _, filt_out, _ = _run_subprocess_sync([cand, "-hide_banner", "-filters"], timeout=6.0)
            probe_cand = "ffprobe"
            if cand != "ffmpeg":
                p_exe = Path(cand).with_name("ffprobe.exe" if os.name == "nt" else "ffprobe")
                if p_exe.is_file():
                    probe_cand = str(p_exe)
            return FfmpegInfo(
                available=True,
                path=cand,
                ffprobe_path=probe_cand,
                version=first_line,
                has_rubberband=bool(re.search(r"\brubberband\b", filt_out)),
                has_soxr=has_soxr,
                has_alimiter=bool(re.search(r"\balimiter\b", filt_out)),
                has_loudnorm=bool(re.search(r"\bloudnorm\b", filt_out)),
                has_psola=bool(psola_py),
                psola_python=psola_py,
            )
        except Exception:
            continue

    return FfmpegInfo(available=False, has_psola=bool(psola_py), psola_python=psola_py)


def normalize_clips(raw_clips: Any, duration: float) -> tuple[list[tuple[float, float]], bool]:
    """Validate and normalize clip ranges in source seconds."""
    if duration <= 0.0:
        return [], True
    spans: list[tuple[float, float]] = []
    if isinstance(raw_clips, list):
        for item in raw_clips:
            if not isinstance(item, dict):
                continue
            try:
                s = max(0.0, min(duration, float(item.get("start", 0.0))))
                e = max(0.0, min(duration, float(item.get("end", duration))))
            except (TypeError, ValueError):
                continue
            if e - s > 0.015:
                spans.append((s, e))
    if not spans:
        return [(0.0, duration)], True
    is_full = len(spans) == 1 and spans[0][0] <= 0.002 and spans[0][1] >= duration - 0.002
    return spans, is_full


def project_track_to_clips(track: dict[str, Any], clips: list[tuple[float, float]], default_val: float) -> dict[str, Any]:
    """Project a source-time speed/pitch curve onto the concatenated trimmed timeline."""
    segs = [float(x) for x in (track.get("segments") or [default_val])]
    kfs = track.get("keyframes") or []
    if not kfs or not clips:
        return {"segments": [segs[0] if segs else default_val], "keyframes": []}

    out_segs: list[float] = []
    out_kfs: list[dict[str, Any]] = []
    offset = 0.0

    for ci, (c_start, c_end) in enumerate(clips):
        start_val = eval_track(track, c_start)
        if ci == 0:
            out_segs.append(start_val)
        elif abs(start_val - out_segs[-1]) > 1e-4:
            out_kfs.append({"t": offset, "rampLeft": 0.0, "rampRight": 0.0, "ease": "linear"})
            out_segs.append(start_val)

        for ki, kf in enumerate(kfs):
            t_kf = float(kf["t"])
            rl = float(kf.get("rampLeft", 0.0) or 0.0)
            rr = float(kf.get("rampRight", 0.0) or 0.0)
            r_start = t_kf - rl
            r_end = t_kf + rr
            if r_end <= c_start + 1e-4 or r_start >= c_end - 1e-4:
                continue
            rs = max(c_start, r_start)
            re_clamped = min(c_end, r_end)
            t_new = offset + ((rs + re_clamped) * 0.5 - c_start)
            half = max(0.0, (re_clamped - rs) * 0.5)
            end_val = float(segs[ki + 1]) if re_clamped >= r_end - 1e-6 else eval_track(track, min(c_end, re_clamped + 1e-5))
            out_kfs.append({
                "t": t_new,
                "rampLeft": half,
                "rampRight": half,
                "ease": str(kf.get("ease") or "smooth"),
            })
            out_segs.append(end_val)

        offset += c_end - c_start

    return {"segments": out_segs or [default_val], "keyframes": out_kfs}


def eval_easing(u: float, ease: str) -> float:
    if u <= 0.0:
        return 0.0
    if u >= 1.0:
        return 1.0
    if ease == "linear":
        return u
    if ease == "easeIn":
        return u * u * (2.0 - u) * 0.5 + u * u * 0.5
    if ease == "easeOut":
        inv = 1.0 - u
        return 1.0 - (inv * inv * (2.0 - inv) * 0.5 + inv * inv * 0.5)
    return u * u * (3.0 - 2.0 * u)


def eval_track(track: dict[str, Any], t_src: float) -> float:
    segs = track.get("segments") or [100.0]
    kfs = track.get("keyframes") or []
    if not kfs:
        return float(segs[0])
    for i, kf in enumerate(kfs):
        t_kf = float(kf["t"])
        r_start = t_kf - float(kf.get("rampLeft", 0.0) or 0.0)
        r_end = t_kf + float(kf.get("rampRight", 0.0) or 0.0)
        if t_src < r_start:
            return float(segs[i])
        if t_src <= r_end:
            span = r_end - r_start
            if span <= 1e-6:
                return float(segs[i + 1])
            u = eval_easing((t_src - r_start) / span, str(kf.get("ease") or "smooth"))
            return float(segs[i]) + (float(segs[i + 1]) - float(segs[i])) * u
    return float(segs[-1])


def collect_critical_timestamps(track: dict[str, Any], duration: float) -> list[float]:
    ts: list[float] = []
    for kf in track.get("keyframes") or []:
        t_kf = float(kf["t"])
        r_start = max(0.001, t_kf - float(kf.get("rampLeft", 0.0) or 0.0))
        r_end = min(duration - 0.001, t_kf + float(kf.get("rampRight", 0.0) or 0.0))
        span = r_end - r_start
        if span <= 0.004:
            ts.append(max(0.001, min(duration - 0.001, t_kf)))
        else:
            steps = max(4, min(300, math.ceil(span / 0.015)))
            for i in range(steps + 1):
                ts.append(r_start + (i / steps) * span)
    return ts


def escape_ffmpeg_path(p: Path) -> str:
    return str(p).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")


def get_tone_detail_filter(tone_detail: float = 0.0) -> Optional[str]:
    v = max(-100.0, min(100.0, float(tone_detail or 0.0)))
    if abs(v) < 1.0:
        return None
    if v > 0:
        k = v / 100.0
        mud = f"{-1.8 * k:.2f}"
        pres = f"{5.0 * k:.2f}"
        air = f"{4.5 * k:.2f}"
        return (
            f"equalizer=f=280:t=q:w=1.2:g={mud},"
            f"equalizer=f=3200:t=q:w=1.1:g={pres},"
            f"highshelf=f=8500:t=q:w=0.7:g={air},"
            f"alimiter=limit=0.966:attack=3:release=40:level=disabled"
        )
    k = abs(v) / 100.0
    warm = f"{2.8 * k:.2f}"
    deharsh = f"{-5.5 * k:.2f}"
    soft = f"{-6.5 * k:.2f}"
    return (
        f"equalizer=f=220:t=q:w=0.9:g={warm},"
        f"equalizer=f=4500:t=q:w=1.0:g={deharsh},"
        f"highshelf=f=7500:t=q:w=0.7:g={soft}"
    )


def get_auto_gain_filter(enabled: bool, mode: str = "standard") -> Optional[str]:
    if not enabled:
        return None
    if mode == "gentle":
        return "dynaudnorm=f=220:g=9:p=0.89:m=4:r=0.20:t=0.018:n=1:b=1:o=0.5"
    if mode == "strong":
        return (
            "dynaudnorm=f=100:g=5:p=0.91:m=9:r=0.28:t=0.015:n=1:b=1:o=0.5,"
            "alimiter=limit=0.94:attack=3:release=40:level=disabled"
        )
    return "dynaudnorm=f=140:g=7:p=0.89:m=6:r=0.24:t=0.015:n=1:b=1:o=0.5"


def build_filter_graph(params: dict[str, Any], sess: EditSession, ff: FfmpegInfo) -> dict[str, Any]:
    speed_track = params.get("speedTrack") or {"segments": [100], "keyframes": []}
    pitch_track = params.get("pitchTrack") or {"segments": [0], "keyframes": []}
    global_speed = float(params.get("globalSpeed", 100) if params.get("globalSpeed") is not None else 100)
    global_pitch = float(params.get("globalPitch", 0) if params.get("globalPitch") is not None else 0)
    preserve_pitch = params.get("preservePitch", True) is not False
    engine = str(params.get("engine") or "wsola_soxr")
    formant_preserve = params.get("formantPreserve", True) is not False
    transients = str(params.get("transients") or "crisp")
    pitchq = str(params.get("pitchq") or "consistency")
    use_limiter = bool(params.get("useLimiter", False))
    use_loudnorm = bool(params.get("useLoudnorm", False))
    auto_gain = bool(params.get("autoGain", False))
    auto_gain_mode = str(params.get("autoGainMode") or "standard")
    tone_detail = float(params.get("toneDetail") or 0.0)

    auto_gain_filter = get_auto_gain_filter(auto_gain, auto_gain_mode)
    tone_filter = get_tone_detail_filter(tone_detail)

    duration = sess.duration
    sr = sess.sample_rate

    def get_speed(t: float) -> float:
        s = (eval_track(speed_track, t) / 100.0) * (global_speed / 100.0)
        return max(0.25, min(4.0, s))

    def get_pitch_factor(t: float, s_val: float) -> float:
        if not preserve_pitch:
            gp = math.pow(2.0, global_pitch / 12.0)
            return max(0.25, min(4.0, s_val * gp))
        st = eval_track(pitch_track, t) + global_pitch
        return max(0.25, min(4.0, math.pow(2.0, st / 12.0)))

    speed_segs = [float(x) for x in (speed_track.get("segments") or [100])]
    pitch_segs = [float(x) for x in (pitch_track.get("segments") or [0])]
    is_speed_all_100 = abs(global_speed - 100.0) < 0.05 and all(abs(v - 100.0) < 0.05 for v in speed_segs)
    is_pitch_all_0 = abs(global_pitch) < 0.005 and (not preserve_pitch or all(abs(v) < 0.005 for v in pitch_segs))

    if is_speed_all_100 and is_pitch_all_0 and not use_loudnorm and not use_limiter and not auto_gain_filter and not tone_filter:
        return {
            "isDirectBypass": True,
            "filterChain": None,
            "filterComplex": None,
            "engineLabel": "原音频直通 (100%无损还原)",
            "cmdLines": 0,
            "tempCmdFiles": [],
        }

    is_speed_dynamic = bool(speed_track.get("keyframes")) and any(abs(v - speed_segs[0]) > 0.01 for v in speed_segs)
    is_pitch_dynamic = preserve_pitch and bool(pitch_track.get("keyframes")) and any(abs(v - pitch_segs[0]) > 0.005 for v in pitch_segs)

    init_speed = get_speed(0.0)
    init_pitch = get_pitch_factor(0.0, init_speed)
    has_any_pitch_shift = is_pitch_dynamic or abs(init_pitch - 1.0) > 0.001

    filters: list[str] = []
    temp_cmd_files: list[Path] = []
    engine_label = ""
    cmd_lines = 0
    req_tag = f"{int(time.time() * 1000)}_{secrets.token_hex(3)}"

    # Non-destructive segment bypass for speed-only edits with mixed 100% and non-100% segments
    if preserve_pitch and not has_any_pitch_shift and (engine == "wsola_soxr" or not ff.has_rubberband) and is_speed_dynamic:
        kfs = speed_track.get("keyframes") or []
        has_100_seg = any(abs((v * global_speed / 100.0) - 100.0) < 0.05 for v in speed_segs)
        if has_100_seg:
            raw_pieces: list[dict[str, Any]] = []
            for i in range(len(speed_segs)):
                t0 = 0.0 if i == 0 else min(duration, float(kfs[i - 1]["t"]) + float(kfs[i - 1].get("rampRight", 0.0) or 0.0))
                t1 = duration if i == len(kfs) else max(0.0, float(kfs[i]["t"]) - float(kfs[i].get("rampLeft", 0.0) or 0.0))
                if t1 - t0 > 0.004:
                    eff = (speed_segs[i] / 100.0) * (global_speed / 100.0)
                    raw_pieces.append({"start": t0, "end": t1, "passthrough": abs(eff - 1.0) < 0.001})
                if i < len(kfs):
                    r0 = max(0.0, float(kfs[i]["t"]) - float(kfs[i].get("rampLeft", 0.0) or 0.0))
                    r1 = min(duration, float(kfs[i]["t"]) + float(kfs[i].get("rampRight", 0.0) or 0.0))
                    if r1 - r0 > 0.004:
                        e_l = (speed_segs[i] / 100.0) * (global_speed / 100.0)
                        e_r = (speed_segs[i + 1] / 100.0) * (global_speed / 100.0)
                        raw_pieces.append({"start": r0, "end": r1, "passthrough": abs(e_l - 1.0) < 0.001 and abs(e_r - 1.0) < 0.001})
            spans: list[dict[str, Any]] = []
            for p in raw_pieces:
                if spans and spans[-1]["passthrough"] == p["passthrough"]:
                    spans[-1]["end"] = p["end"]
                else:
                    spans.append(dict(p))

            if len(spans) >= 2:
                xfade_sec = 0.006
                fc_parts: list[str] = []
                all_speed_ts = collect_critical_timestamps(speed_track, duration)
                for idx, sp in enumerate(spans):
                    is_last = idx == len(spans) - 1
                    trim_end = sp["end"] if is_last else min(duration, sp["end"] + xfade_sec)
                    if sp["passthrough"]:
                        fc_parts.append(f"[0:a]atrim=start={sp['start']:.6f}:end={trim_end:.6f},asetpts=PTS-STARTPTS[s{idx}]")
                    else:
                        sub_ts = [t for t in all_speed_ts if sp["start"] + 0.001 < t < trim_end - 0.001]
                        min_t = get_speed(sp["start"])
                        for t in sub_ts:
                            min_t = min(min_t, get_speed(t))
                        need_dual = min_t < 0.5
                        t0_val = get_speed(sp["start"])
                        tag1 = f"at{idx}_1"
                        tag2 = f"at{idx}_2"
                        lines: list[str] = []
                        last_local_t = -1.0
                        last_v = t0_val
                        for t_src in sub_ts:
                            local_t = t_src - sp["start"]
                            if local_t - last_local_t < 0.001:
                                continue
                            v = get_speed(t_src)
                            if abs(v - last_v) < 0.0005:
                                continue
                            if need_dual:
                                sub = math.sqrt(v)
                                lines.append(f"{local_t:.4f} atempo@{tag1} tempo {sub:.5f}, atempo@{tag2} tempo {sub:.5f};")
                            else:
                                lines.append(f"{local_t:.4f} atempo@{tag1} tempo {v:.5f};")
                            last_local_t = local_t
                            last_v = v

                        chain = f"[0:a]atrim=start={sp['start']:.6f}:end={trim_end:.6f},asetpts=PTS-STARTPTS"
                        if lines:
                            cmd_file = sess.dir / f"cmd_seg{idx}_{req_tag}.txt"
                            cmd_file.write_text("\n".join(lines), encoding="ascii")
                            temp_cmd_files.append(cmd_file)
                            cmd_lines += len(lines)
                            chain += f",asendcmd=f='{escape_ffmpeg_path(cmd_file)}'"
                        if need_dual:
                            sub0 = math.sqrt(t0_val)
                            chain += f",atempo@{tag1}={sub0:.5f},atempo@{tag2}={sub0:.5f}[s{idx}]"
                        else:
                            chain += f",atempo@{tag1}={t0_val:.5f}[s{idx}]"
                        fc_parts.append(chain)

                cur_label = "s0"
                for idx in range(1, len(spans)):
                    next_label = "aout" if idx == len(spans) - 1 else f"m{idx}"
                    fc_parts.append(f"[{cur_label}][s{idx}]acrossfade=d={xfade_sec}:c1=tri:c2=tri[{next_label}]")
                    cur_label = next_label

                post_filters: list[str] = []
                if tone_filter:
                    post_filters.append(tone_filter)
                if auto_gain_filter:
                    post_filters.append(auto_gain_filter)
                if use_loudnorm and ff.has_loudnorm:
                    post_filters.append("loudnorm=I=-16:TP=-1.0:LRA=11")
                if use_limiter and ff.has_alimiter:
                    post_filters.append("alimiter=limit=0.966:attack=3:release=40:level=disabled")
                if post_filters:
                    fc_parts.append(f"[aout]{','.join(post_filters)}[final]")
                    cur_label = "final"

                fx_tags: list[str] = []
                if tone_filter:
                    fx_tags.append(f"锐利+{round(tone_detail)}" if tone_detail > 0 else f"柔化{round(tone_detail)}")
                if auto_gain_filter:
                    fx_tags.append("自动增益")

                return {
                    "isDirectBypass": False,
                    "filterChain": None,
                    "filterComplex": ";".join(fc_parts),
                    "mapLabel": f"[{cur_label}]",
                    "engineLabel": f"分段无损直通 + WSOLA{' + ' + ' + '.join(fx_tags) if fx_tags else ''}",
                    "cmdLines": cmd_lines,
                    "tempCmdFiles": temp_cmd_files,
                }

    def append_atempo_stage(tempo_fn, time_scale: float, timestamps: list[float]) -> None:
        nonlocal cmd_lines
        min_tempo = tempo_fn(0.0)
        for t in timestamps:
            min_tempo = min(min_tempo, tempo_fn(t))
        need_dual = min_tempo < 0.5
        t0 = max(0.25, min(4.0, tempo_fn(0.0)))

        lines: list[str] = []
        last_t = -1.0
        last_v = t0
        for t_src in sorted(set(timestamps)):
            t_cmd = t_src * time_scale
            if t_cmd - last_t < 0.001:
                continue
            v = max(0.25, min(4.0, tempo_fn(t_src)))
            if abs(v - last_v) < 0.0005:
                continue
            if need_dual:
                sub = math.sqrt(v)
                lines.append(f"{t_cmd:.4f} atempo@t1 tempo {sub:.5f}, atempo@t2 tempo {sub:.5f};")
            else:
                lines.append(f"{t_cmd:.4f} atempo@t1 tempo {v:.5f};")
            last_t = t_cmd
            last_v = v

        if lines:
            cmd_file = sess.dir / f"cmd_atempo_{req_tag}.txt"
            cmd_file.write_text("\n".join(lines), encoding="ascii")
            temp_cmd_files.append(cmd_file)
            filters.append(f"asendcmd=f='{escape_ffmpeg_path(cmd_file)}'")
            cmd_lines += len(lines)

        if need_dual:
            sub0 = math.sqrt(t0)
            filters.append(f"atempo@t1={sub0:.5f}")
            filters.append(f"atempo@t2={sub0:.5f}")
        else:
            filters.append(f"atempo@t1={t0:.5f}")

    if not preserve_pitch and not is_speed_dynamic:
        if abs(init_pitch - 1.0) > 0.0005:
            resamp = f"aresample={sr}:resampler=soxr:precision=33" if ff.has_soxr else f"aresample={sr}"
            filters.extend([f"asetrate={sr * init_pitch:.3f}", resamp])
        engine_label = "SoXR 33-bit 磁带无损重采样"
    elif engine == "wsola_soxr" or not ff.has_rubberband:
        speed_ts = collect_critical_timestamps(speed_track, duration) if is_speed_dynamic else []
        if not has_any_pitch_shift:
            if is_speed_dynamic or abs(init_speed - 1.0) > 0.0005:
                append_atempo_stage(get_speed, 1.0, speed_ts)
            engine_label = "FFmpeg WSOLA (atempo) 高保真人声"
        elif not is_pitch_dynamic:
            if is_speed_dynamic or abs(init_speed - 1.0) > 0.0005:
                append_atempo_stage(get_speed, 1.0, speed_ts)
            if ff.has_rubberband:
                fm = "preserved" if formant_preserve else "shifted"
                filters.append(
                    f"rubberband=tempo=1.0:pitch={init_pitch:.5f}:formant={fm}:pitchq=quality:transients=mixed:phase=laminar:channels=together"
                )
                engine_label = "WSOLA + 共振峰保音色变调"
            else:
                p_val = init_pitch
                resamp = f"aresample={sr}:resampler=soxr:precision=33" if ff.has_soxr else f"aresample={sr}"
                filters.extend([f"asetrate={sr * p_val:.3f}", resamp])
                append_atempo_stage(lambda _t, p=p_val: 1.0 / p, 1.0 / p_val, [])
                engine_label = "SoXR 33-bit + WSOLA"
        else:
            if is_speed_dynamic or abs(init_speed - 1.0) > 0.0005:
                append_atempo_stage(get_speed, 1.0, speed_ts)
            m_steps = 2000
            dt = duration / m_steps
            t_out_tbl = [0.0] * (m_steps + 1)
            prev_inv = 1.0 / get_speed(0.0)
            for i in range(1, m_steps + 1):
                cur_inv = 1.0 / get_speed(i * dt)
                t_out_tbl[i] = t_out_tbl[i - 1] + 0.5 * dt * (prev_inv + cur_inv)
                prev_inv = cur_inv

            def src_to_out(t_src: float) -> float:
                f = max(0.0, min(duration, t_src)) / duration * m_steps
                i = min(m_steps - 1, int(f))
                return t_out_tbl[i] * (1.0 - (f - i)) + t_out_tbl[i + 1] * (f - i)

            pitch_ts = sorted(collect_critical_timestamps(pitch_track, duration))
            p_lines: list[str] = []
            last_t = -1.0
            last_p = init_pitch
            for t_src in pitch_ts:
                t_out = src_to_out(t_src)
                if t_out - last_t < 0.001:
                    continue
                p_val = get_pitch_factor(t_src, get_speed(t_src))
                if abs(p_val - last_p) < 0.0005:
                    continue
                p_lines.append(f"{t_out:.4f} rubberband pitch {p_val:.5f};")
                last_t = t_out
                last_p = p_val
            if p_lines:
                cmd_file = sess.dir / f"cmd_pitch_{req_tag}.txt"
                cmd_file.write_text("\n".join(p_lines), encoding="ascii")
                temp_cmd_files.append(cmd_file)
                filters.append(f"asendcmd=f='{escape_ffmpeg_path(cmd_file)}'")
                cmd_lines += len(p_lines)
            fm = "preserved" if formant_preserve else "shifted"
            filters.append(
                f"rubberband=tempo=1.0:pitch={init_pitch:.5f}:formant={fm}:pitchq=consistency:transients=mixed:phase=laminar:channels=together"
            )
            engine_label = "WSOLA 变速 + 共振峰保音色变调"
    else:
        all_ts = set(collect_critical_timestamps(speed_track, duration))
        if preserve_pitch:
            all_ts.update(collect_critical_timestamps(pitch_track, duration))
        lines: list[str] = []
        last_t = -1.0
        last_s = init_speed
        last_p = init_pitch
        for t in sorted(all_ts):
            if t - last_t < 0.001:
                continue
            s_val = get_speed(t)
            p_val = get_pitch_factor(t, s_val)
            if abs(s_val - last_s) < 0.0005 and abs(p_val - last_p) < 0.0005:
                continue
            lines.append(f"{t:.4f} rubberband tempo {s_val:.5f}, rubberband pitch {p_val:.5f};")
            last_t = t
            last_s = s_val
            last_p = p_val
        if lines:
            cmd_file = sess.dir / f"cmd_rb_{req_tag}.txt"
            cmd_file.write_text("\n".join(lines), encoding="ascii")
            temp_cmd_files.append(cmd_file)
            filters.append(f"asendcmd=f='{escape_ffmpeg_path(cmd_file)}'")
            cmd_lines += len(lines)
        fm = "preserved" if (formant_preserve and has_any_pitch_shift) else "shifted"
        pq = "consistency" if is_pitch_dynamic else (pitchq if pitchq in ("quality", "consistency", "speed") else "quality")
        filters.append(
            f"rubberband=tempo={init_speed:.5f}:pitch={init_pitch:.5f}:formant={fm}:pitchq={pq}:transients={transients}:channels=together"
        )
        engine_label = f"RubberBand ({'共振峰保护' if fm == 'preserved' else '标准'})"

    if tone_filter:
        filters.append(tone_filter)
        t_lbl = f"锐利+{round(tone_detail)}" if tone_detail > 0 else f"柔化{round(tone_detail)}"
        engine_label = f"{engine_label} + {t_lbl}" if engine_label else f"音色细节 ({t_lbl})"
    if auto_gain_filter:
        filters.append(auto_gain_filter)
        engine_label = f"{engine_label} + 自动增益" if engine_label else "自动增益 (逐字电平均衡)"
    if use_loudnorm and ff.has_loudnorm:
        filters.append("loudnorm=I=-16:TP=-1.0:LRA=11")
    if use_limiter and ff.has_alimiter:
        filters.append("alimiter=limit=0.966:attack=3:release=40:level=disabled")

    return {
        "isDirectBypass": False,
        "filterChain": ",".join(filters) if filters else "anull",
        "filterComplex": None,
        "engineLabel": engine_label,
        "cmdLines": cmd_lines,
        "tempCmdFiles": temp_cmd_files,
    }


class EditorDSP:
    """Manages audio edit sessions and renders voiceover edits using FFmpeg & Praat TD-PSOLA."""

    def __init__(self, workspace_dir: Path, ffmpeg_custom: str = ""):
        self.sessions_dir = workspace_dir / "sessions"
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.ff = detect_ffmpeg_sync(ffmpeg_custom)
        self.sessions: dict[str, EditSession] = {}
        self._load_persisted_sessions()

    def _load_persisted_sessions(self) -> None:
        for d in self.sessions_dir.iterdir():
            if not d.is_dir():
                continue
            meta_path = d / "meta.json"
            src_wav = d / "source.wav"
            if not meta_path.is_file() or not src_wav.is_file():
                continue
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                fid = str(meta["fileId"])
                self.sessions[fid] = EditSession(
                    file_id=fid,
                    file_name=str(meta.get("fileName") or "audio.wav"),
                    dir=d,
                    src_wav_path=src_wav,
                    sample_rate=int(meta.get("sampleRate") or 24000),
                    channels=int(meta.get("channels") or 1),
                    duration=float(meta.get("duration") or 0.0),
                    original_codec=str(meta.get("originalCodec") or "pcm_f32le"),
                    created_at=float(meta.get("createdAt") or time.time()),
                )
            except Exception:
                continue

    def _save_meta(self, sess: EditSession) -> None:
        meta = {
            "fileId": sess.file_id,
            "fileName": sess.file_name,
            "sampleRate": sess.sample_rate,
            "channels": sess.channels,
            "duration": sess.duration,
            "originalCodec": sess.original_codec,
            "createdAt": sess.created_at,
        }
        (sess.dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    async def _run_exec(self, args: list[str], timeout: float = 120.0) -> tuple[str, str]:
        kwargs: dict[str, Any] = {"stdout": asyncio.subprocess.PIPE, "stderr": asyncio.subprocess.PIPE}
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        proc = await asyncio.create_subprocess_exec(*args, **kwargs)
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        out_s = stdout.decode("utf-8", errors="replace")
        err_s = stderr.decode("utf-8", errors="replace")
        if proc.returncode != 0:
            raise RuntimeError(f"命令失败 (退出码 {proc.returncode}):\n{err_s[-1000:]}")
        return out_s, err_s

    async def probe_audio(self, file_path: Path) -> dict[str, Any]:
        if not self.ff.available:
            raise RuntimeError("未检测到本地 FFmpeg")
        out_s, _ = await self._run_exec(
            [self.ff.ffprobe_path, "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", str(file_path)],
            timeout=20.0,
        )
        info = json.loads(out_s)
        a_stream = next((s for s in (info.get("streams") or []) if s.get("codec_type") == "audio"), None)
        if not a_stream:
            raise RuntimeError("未在文件中检测到音频轨")
        return {
            "duration": float(a_stream.get("duration") or (info.get("format") or {}).get("duration") or 0.0),
            "sampleRate": int(a_stream.get("sample_rate") or 48000),
            "channels": int(a_stream.get("channels") or 1),
            "codecName": str(a_stream.get("codec_name") or "unknown"),
        }

    async def create_session(self, raw_bytes: bytes, file_name: str = "audio.wav") -> dict[str, Any]:
        if not self.ff.available:
            raise RuntimeError("未检测到本地 FFmpeg")
        if not raw_bytes:
            raise RuntimeError("音频数据为空")

        file_id = hashlib.sha1(raw_bytes).hexdigest()[:16]
        existing = self.sessions.get(file_id)
        if existing and existing.src_wav_path.is_file():
            if file_name and existing.file_name != file_name:
                existing.file_name = file_name
                self._save_meta(existing)
            return {
                "fileId": existing.file_id,
                "fileName": existing.file_name,
                "sampleRate": existing.sample_rate,
                "channels": existing.channels,
                "duration": existing.duration,
                "originalCodec": existing.original_codec,
                "sourceUrl": f"/v1/edit/audio/{existing.file_id}/source.wav",
                "ffmpeg": self.ff.to_dict(),
            }

        sess_dir = self.sessions_dir / file_id
        sess_dir.mkdir(parents=True, exist_ok=True)
        ext = Path(file_name).suffix or ".wav"
        raw_path = sess_dir / f"input{ext}"
        src_wav_path = sess_dir / "source.wav"
        raw_path.write_bytes(raw_bytes)

        meta = await self.probe_audio(raw_path)
        await self._run_exec([
            self.ff.path, "-hide_banner", "-y", "-i", str(raw_path),
            "-vn", "-c:a", "pcm_f32le",
            "-ar", str(meta["sampleRate"]), "-ac", str(meta["channels"]),
            str(src_wav_path),
        ])
        clean = await self.probe_audio(src_wav_path)
        sess = EditSession(
            file_id=file_id,
            file_name=file_name,
            dir=sess_dir,
            src_wav_path=src_wav_path,
            sample_rate=clean["sampleRate"],
            channels=clean["channels"],
            duration=clean["duration"],
            original_codec=meta["codecName"],
        )
        self.sessions[file_id] = sess
        self._save_meta(sess)
        return {
            "fileId": sess.file_id,
            "fileName": sess.file_name,
            "sampleRate": sess.sample_rate,
            "channels": sess.channels,
            "duration": sess.duration,
            "originalCodec": sess.original_codec,
            "sourceUrl": f"/v1/edit/audio/{sess.file_id}/source.wav",
            "ffmpeg": self.ff.to_dict(),
        }

    def _cleanup_old_renders(self, sess: EditSession) -> None:
        try:
            renders = sorted(p for p in sess.dir.iterdir() if p.is_file() and p.name.startswith("render_"))
            for old in renders[:-10]:
                old.unlink(missing_ok=True)
        except Exception:
            pass

    async def render(self, body: dict[str, Any]) -> dict[str, Any]:
        if not self.ff.available:
            raise RuntimeError("未检测到本地 FFmpeg")
        file_id = str(body.get("fileId") or "")
        sess = self.sessions.get(file_id)
        if not sess or not sess.src_wav_path.is_file():
            raise FileNotFoundError("音频编辑会话不存在，请重新打开编辑器")

        t0 = time.monotonic()
        fmt = str(body.get("format") or "wav")
        bit_depth = int(body.get("bitDepth") or 24)
        is_export = bool(body.get("isExport"))

        speed_track = body.get("speedTrack") or {"segments": [100], "keyframes": []}
        pitch_track = body.get("pitchTrack") or {"segments": [0], "keyframes": []}
        global_speed = float(body.get("globalSpeed", 100) if body.get("globalSpeed") is not None else 100)
        global_pitch = float(body.get("globalPitch", 0) if body.get("globalPitch") is not None else 0)
        preserve_pitch = body.get("preservePitch", True) is not False

        is_speed_all_100 = abs(global_speed - 100.0) < 0.05 and all(abs(float(v) - 100.0) < 0.05 for v in (speed_track.get("segments") or [100]))
        is_pitch_all_0 = abs(global_pitch) < 0.005 and (not preserve_pitch or all(abs(float(v)) < 0.005 for v in (pitch_track.get("segments") or [0])))
        auto_gain_filter = get_auto_gain_filter(bool(body.get("autoGain")), str(body.get("autoGainMode") or "standard"))
        tone_detail_val = float(body.get("toneDetail") or 0.0)
        tone_filter = get_tone_detail_filter(tone_detail_val)

        codec = "pcm_s24le"
        ext = "wav"
        if fmt == "flac":
            codec, ext = "flac", "flac"
        elif bit_depth == 32:
            codec = "pcm_f32le"
        elif bit_depth == 16:
            codec = "pcm_s16le"

        req_tag = f"{int(time.time() * 1000)}_{secrets.token_hex(3)}"
        out_name = f"render_{req_tag}.{ext}"
        out_path = sess.dir / out_name

        clips, is_full_untouched = normalize_clips(body.get("clips"), sess.duration)
        tmp_trim_path: Optional[Path] = None
        work_sess = sess
        work_body = dict(body)

        try:
            if not is_full_untouched:
                tmp_trim_path = sess.dir / f"tmp_trim_{req_tag}.wav"
                fc_parts: list[str] = []
                for idx, (cs, ce) in enumerate(clips):
                    dur = ce - cs
                    chain = f"[0:a]atrim=start={cs:.6f}:end={ce:.6f},asetpts=PTS-STARTPTS"
                    if dur > 0.02:
                        if cs > 0.002:
                            chain += ",afade=t=in:st=0:d=0.003"
                        if ce < sess.duration - 0.002:
                            chain += f",afade=t=out:st={max(0.0, dur - 0.003):.6f}:d=0.003"
                    lbl = "cout" if len(clips) == 1 else f"c{idx}"
                    fc_parts.append(f"{chain}[{lbl}]")
                if len(clips) > 1:
                    inputs = "".join(f"[c{i}]" for i in range(len(clips)))
                    fc_parts.append(f"{inputs}concat=n={len(clips)}:v=0:a=1[cout]")
                await self._run_exec([
                    self.ff.path, "-hide_banner", "-y", "-i", str(sess.src_wav_path),
                    "-filter_complex", ";".join(fc_parts), "-map", "[cout]",
                    "-c:a", "pcm_f32le", "-ar", str(sess.sample_rate), "-ac", str(sess.channels),
                    str(tmp_trim_path),
                ])
                trim_meta = await self.probe_audio(tmp_trim_path)
                work_sess = EditSession(
                    file_id=sess.file_id,
                    file_name=sess.file_name,
                    dir=sess.dir,
                    src_wav_path=tmp_trim_path,
                    sample_rate=sess.sample_rate,
                    channels=sess.channels,
                    duration=trim_meta["duration"],
                    original_codec=sess.original_codec,
                )
                speed_track = project_track_to_clips(speed_track, clips, 100.0)
                pitch_track = project_track_to_clips(pitch_track, clips, 0.0)
                work_body["speedTrack"] = speed_track
                work_body["pitchTrack"] = pitch_track
                is_speed_all_100 = abs(global_speed - 100.0) < 0.05 and all(abs(float(v) - 100.0) < 0.05 for v in (speed_track.get("segments") or [100]))
                is_pitch_all_0 = abs(global_pitch) < 0.005 and (not preserve_pitch or all(abs(float(v)) < 0.005 for v in (pitch_track.get("segments") or [0])))

            trim_prefix = "" if is_full_untouched else "PR 剪辑 + "

            # 1) Direct lossless bypass (or pure trim-only lossless render)
            if is_speed_all_100 and is_pitch_all_0 and not work_body.get("useLoudnorm") and not work_body.get("useLimiter") and not auto_gain_filter and not tone_filter:
                if is_full_untouched and not is_export:
                    return {
                        "ok": True,
                        "audioUrl": f"/v1/edit/audio/{sess.file_id}/source.wav",
                        "filename": "source.wav",
                        "duration": sess.duration,
                        "sampleRate": sess.sample_rate,
                        "channels": sess.channels,
                        "elapsedMs": int((time.monotonic() - t0) * 1000),
                        "engineLabel": "原音频直通 (100%无损还原)",
                        "cmdLines": 0,
                    }
                await self._run_exec([
                    self.ff.path, "-hide_banner", "-y", "-i", str(work_sess.src_wav_path),
                    "-c:a", codec, "-ar", str(work_sess.sample_rate), "-ac", str(work_sess.channels), str(out_path),
                ])
                self._cleanup_old_renders(sess)
                out_meta = await self.probe_audio(out_path)
                return {
                    "ok": True,
                    "audioUrl": f"/v1/edit/audio/{sess.file_id}/{out_name}",
                    "filename": out_name,
                    "duration": out_meta["duration"],
                    "sampleRate": out_meta["sampleRate"],
                    "channels": out_meta["channels"],
                    "elapsedMs": int((time.monotonic() - t0) * 1000),
                    "engineLabel": "PR 无损剪辑修剪" if not is_full_untouched else "原音频无损导出",
                    "cmdLines": 0,
                }

            # 2) Praat TD-PSOLA pitch pipeline
            if preserve_pitch and not is_pitch_all_0 and self.ff.has_psola and self.ff.psola_python:
                temp_files: list[Path] = []
                try:
                    psola_input = work_sess.src_wav_path
                    t_out_table: Optional[list[float]] = None
                    speed_label = ""
                    if not is_speed_all_100:
                        speed_only = {
                            **work_body,
                            "pitchTrack": {"segments": [0], "keyframes": []},
                            "globalPitch": 0,
                            "autoGain": False,
                            "toneDetail": 0,
                        }
                        speed_graph = build_filter_graph(speed_only, work_sess, self.ff)
                        temp_files.extend(speed_graph["tempCmdFiles"])
                        speed_wav = sess.dir / f"tmp_spd_{req_tag}.wav"
                        temp_files.append(speed_wav)
                        ff_args = [self.ff.path, "-hide_banner", "-y", "-i", str(work_sess.src_wav_path)]
                        if speed_graph.get("filterComplex"):
                            ff_args.extend(["-filter_complex", speed_graph["filterComplex"], "-map", speed_graph["mapLabel"]])
                        elif speed_graph.get("filterChain") and speed_graph["filterChain"] != "anull":
                            ff_args.extend(["-af", speed_graph["filterChain"]])
                        ff_args.extend(["-c:a", "pcm_f32le", "-ar", str(work_sess.sample_rate), "-ac", str(work_sess.channels), str(speed_wav)])
                        await self._run_exec(ff_args)
                        psola_input = speed_wav
                        speed_label = "WSOLA变速 + "

                        m_steps = 1000
                        dt = work_sess.duration / m_steps
                        t_out_table = [0.0] * (m_steps + 1)

                        def eval_spd(t: float) -> float:
                            return max(0.25, min(4.0, (eval_track(speed_track, t) / 100.0) * (global_speed / 100.0)))

                        prev_inv = 1.0 / eval_spd(0.0)
                        for i in range(1, m_steps + 1):
                            cur_inv = 1.0 / eval_spd(i * dt)
                            t_out_table[i] = t_out_table[i - 1] + 0.5 * dt * (prev_inv + cur_inv)
                            prev_inv = cur_inv

                    psola_out = sess.dir / f"tmp_psola_{req_tag}.wav"
                    psola_params = sess.dir / f"tmp_psola_{req_tag}.json"
                    temp_files.extend([psola_out, psola_params])
                    psola_params.write_text(
                        json.dumps({
                            "pitchTrack": pitch_track,
                            "globalPitch": global_pitch,
                            "srcDuration": work_sess.duration,
                            "tOutTable": t_out_table,
                        }),
                        encoding="utf-8",
                    )
                    await self._run_exec([self.ff.psola_python, str(PSOLA_SCRIPT), str(psola_input), str(psola_out), str(psola_params)])

                    if fmt == "wav" and bit_depth == 32 and not work_body.get("useLoudnorm") and not work_body.get("useLimiter") and not auto_gain_filter and not tone_filter:
                        psola_out.replace(out_path)
                    else:
                        post_f: list[str] = []
                        if tone_filter:
                            post_f.append(tone_filter)
                        if auto_gain_filter:
                            post_f.append(auto_gain_filter)
                        if work_body.get("useLoudnorm") and self.ff.has_loudnorm:
                            post_f.append("loudnorm=I=-16:TP=-1.0:LRA=11")
                        if work_body.get("useLimiter") and self.ff.has_alimiter:
                            post_f.append("alimiter=limit=0.966:attack=3:release=40:level=disabled")
                        ff_final = [self.ff.path, "-hide_banner", "-y", "-i", str(psola_out)]
                        if post_f:
                            ff_final.extend(["-af", ",".join(post_f)])
                        ff_final.extend(["-c:a", codec, "-ar", str(work_sess.sample_rate), "-ac", str(work_sess.channels), str(out_path)])
                        await self._run_exec(ff_final)

                    self._cleanup_old_renders(sess)
                    fx_tags: list[str] = []
                    if tone_filter:
                        fx_tags.append(f"锐利+{round(tone_detail_val)}" if tone_detail_val > 0 else f"柔化{round(tone_detail_val)}")
                    if auto_gain_filter:
                        fx_tags.append("自动增益")
                    out_meta = await self.probe_audio(out_path)
                    return {
                        "ok": True,
                        "audioUrl": f"/v1/edit/audio/{sess.file_id}/{out_name}",
                        "filename": out_name,
                        "duration": out_meta["duration"],
                        "sampleRate": out_meta["sampleRate"],
                        "channels": out_meta["channels"],
                        "elapsedMs": int((time.monotonic() - t0) * 1000),
                        "engineLabel": f"{trim_prefix}{speed_label}Praat TD-PSOLA{' + ' + ' + '.join(fx_tags) if fx_tags else ''}",
                        "cmdLines": 0,
                    }
                finally:
                    for f in temp_files:
                        try:
                            f.unlink(missing_ok=True)
                        except Exception:
                            pass

            # 3) Pure speed / fallback FFmpeg graph
            graph = build_filter_graph(work_body, work_sess, self.ff)
            try:
                ff_args = [self.ff.path, "-hide_banner", "-y", "-i", str(work_sess.src_wav_path)]
                if graph.get("filterComplex"):
                    ff_args.extend(["-filter_complex", graph["filterComplex"], "-map", graph["mapLabel"]])
                elif graph.get("filterChain") and graph["filterChain"] != "anull":
                    ff_args.extend(["-af", graph["filterChain"]])
                ff_args.extend(["-c:a", codec, "-ar", str(work_sess.sample_rate), "-ac", str(work_sess.channels), str(out_path)])
                await self._run_exec(ff_args)
            finally:
                for f in graph["tempCmdFiles"]:
                    try:
                        f.unlink(missing_ok=True)
                    except Exception:
                        pass

            self._cleanup_old_renders(sess)
            out_meta = await self.probe_audio(out_path)
            return {
                "ok": True,
                "audioUrl": f"/v1/edit/audio/{sess.file_id}/{out_name}",
                "filename": out_name,
                "duration": out_meta["duration"],
                "sampleRate": out_meta["sampleRate"],
                "channels": out_meta["channels"],
                "elapsedMs": int((time.monotonic() - t0) * 1000),
                "engineLabel": f"{trim_prefix}{graph['engineLabel']}",
                "cmdLines": graph["cmdLines"],
            }
        finally:
            if tmp_trim_path is not None:
                try:
                    tmp_trim_path.unlink(missing_ok=True)
                except Exception:
                    pass

    def resolve_audio_file(self, file_id: str, file_name: str) -> Optional[Path]:
        if not re.fullmatch(r"[0-9a-fA-F]{6,40}", file_id):
            return None
        if not re.fullmatch(r"[A-Za-z0-9_.\-]+", file_name) or ".." in file_name:
            return None
        sess = self.sessions.get(file_id)
        if not sess:
            return None
        target = sess.dir / file_name
        return target if target.is_file() else None
