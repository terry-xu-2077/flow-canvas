#!/usr/bin/env python3
"""
Studio-grade Formant-Preserving Voiceover Pitch Shifter using Praat C++ TD-PSOLA (parselmouth).
Shifts fundamental pitch (F0 / musical scale) WITHOUT altering vocal timbre / formants.
Supports continuous time-varying PR keyframe curves and 100% non-destructive 0st segment bypass.
"""
import sys
import json
import math
import numpy as np
import soundfile as sf
import parselmouth
from parselmouth.praat import call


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


def eval_track(track: dict, t: float) -> float:
    segs = track.get("segments") or [0.0]
    kfs = track.get("keyframes") or []
    if not kfs:
        return float(segs[0])
    for i, kf in enumerate(kfs):
        t_kf = float(kf["t"])
        r_start = t_kf - float(kf.get("rampLeft", 0.0))
        r_end = t_kf + float(kf.get("rampRight", 0.0))
        if t < r_start:
            return float(segs[i])
        if t <= r_end:
            span = r_end - r_start
            if span <= 1e-6:
                return float(segs[i + 1])
            u = eval_easing((t - r_start) / span, kf.get("ease", "smooth"))
            return float(segs[i]) + (float(segs[i + 1]) - float(segs[i])) * u
    return float(segs[-1])


def process_channel_psola(samples: np.ndarray, sr: int, pitch_at_t_out):
    """Apply Praat TD-PSOLA to a single mono Float64 channel."""
    snd = parselmouth.Sound(samples.astype(np.float64), sampling_frequency=float(sr))
    # 65 Hz floor covers deep male voices; 600 Hz ceiling covers high female/singing voices
    manip = call(snd, "To Manipulation", 0.01, 65.0, 600.0)
    pt = call(manip, "Extract pitch tier")
    n_pts = call(pt, "Get number of points")

    new_pt = call("Create PitchTier", "shifted", 0.0, float(snd.duration))
    for i in range(1, n_pts + 1):
        t_pt = call(pt, "Get time from index", i)
        f0 = call(pt, "Get value at index", i)
        st = pitch_at_t_out(t_pt)
        factor = math.pow(2.0, st / 12.0)
        new_f0 = max(40.0, min(1200.0, f0 * factor))
        call(new_pt, "Add point", t_pt, new_f0)

    call([manip, new_pt], "Replace pitch tier")
    resynth = call(manip, "Get resynthesis (overlap-add)")
    out = resynth.values[0].astype(np.float32)

    # Match exact length to input
    n_in = len(samples)
    if len(out) > n_in:
        out = out[:n_in]
    elif len(out) < n_in:
        out = np.pad(out, (0, n_in - len(out)))

    # Non-destructive 0st bypass mask: keep 100% untouched original samples wherever pitch == 0st
    t_axis = np.arange(n_in, dtype=np.float64) / float(sr)
    # Sample mask every 5ms for speed then interpolate
    step_ms = 0.005
    n_grid = max(2, int(math.ceil((n_in / float(sr)) / step_ms)) + 1)
    t_grid = np.linspace(0.0, n_in / float(sr), n_grid)
    wet_grid = np.array([1.0 if abs(pitch_at_t_out(float(t))) > 0.01 else 0.0 for t in t_grid], dtype=np.float32)

    if np.all(wet_grid < 0.001):
        return samples.astype(np.float32)

    if np.any(wet_grid < 0.001):
        # Smooth 15ms crossfade transition between dry (0st original) and wet (PSOLA shifted)
        k_rad = 3  # 3 * 5ms = 15ms
        kernel = np.hanning(k_rad * 2 + 1).astype(np.float32)
        kernel /= np.sum(kernel)
        wet_smooth = np.convolve(np.pad(wet_grid, k_rad, mode="edge"), kernel, mode="valid")
        wet_full = np.interp(t_axis, t_grid, wet_smooth).astype(np.float32)
        return (samples.astype(np.float32) * (1.0 - wet_full) + out * wet_full).astype(np.float32)

    return out


def main():
    if len(sys.argv) < 4:
        sys.stderr.write("Usage: psola_pitch.py <in.wav> <out.wav> <params.json>\n")
        sys.exit(2)

    in_path, out_path, params_path = sys.argv[1], sys.argv[2], sys.argv[3]
    with open(params_path, "r", encoding="utf-8") as f:
        params = json.load(f)

    data, sr = sf.read(in_path, dtype="float32", always_2d=True)
    n_samples, n_ch = data.shape
    out_dur = n_samples / float(sr)

    pitch_track = params.get("pitchTrack") or {"segments": [0.0], "keyframes": []}
    global_pitch = float(params.get("globalPitch", 0.0))

    # Optional src-time mapping table (when speed was already applied before pitch)
    src_dur = float(params.get("srcDuration", out_dur))
    t_out_table = params.get("tOutTable")  # list of floats mapping uniform src grid -> out time

    if t_out_table and len(t_out_table) >= 2:
        t_out_arr = np.array(t_out_table, dtype=np.float64)
        t_src_arr = np.linspace(0.0, src_dur, len(t_out_arr))
        def out_to_src(t_out: float) -> float:
            return float(np.interp(t_out, t_out_arr, t_src_arr))
    else:
        def out_to_src(t_out: float) -> float:
            return t_out

    def pitch_at_t_out(t_out: float) -> float:
        t_src = out_to_src(t_out)
        return eval_track(pitch_track, t_src) + global_pitch

    out_data = np.zeros_like(data, dtype=np.float32)
    for c in range(n_ch):
        out_data[:, c] = process_channel_psola(data[:, c], sr, pitch_at_t_out)

    # Write 32-bit float WAV (lossless intermediate for FFmpeg or direct output)
    sf.write(out_path, out_data, sr, subtype="FLOAT")


if __name__ == "__main__":
    main()
