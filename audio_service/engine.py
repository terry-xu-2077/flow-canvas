"""Manages the local audiocpp_server subprocess, lazy model loading, and 5-minute idle unloading."""
from __future__ import annotations

import array
import asyncio
import base64
import io
import json
import os
import random
import re
import subprocess
import time
import uuid
import wave
from pathlib import Path
from typing import Any, AsyncIterator, Optional

import httpx

from .config import AudioSettings, discover_models


class EngineError(RuntimeError):
    """Error raised when the local TTS engine fails or is unavailable."""


def _parse_wav_info(wav_bytes: bytes) -> tuple[float, int, int]:
    """Return (duration_sec, sample_rate, channels) from WAV bytes."""
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        frames = wf.getnframes()
        rate = wf.getframerate() or 24000
        channels = wf.getnchannels() or 1
        duration = frames / float(rate) if rate > 0 else 0.0
        return round(duration, 3), int(rate), int(channels)


def _wrap_pcm_as_wav(pcm_bytes: bytes, sample_rate: int, channels: int = 1, sampwidth: int = 2) -> bytes:
    """Wrap raw PCM bytes into a standard WAV container."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sampwidth)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


def target_breath_gap_ms(prev_chunk_text: str) -> int:
    """Return natural breath-pause duration (ms) after a TTS text chunk based on punctuation."""
    raw = prev_chunk_text or ""
    stripped = raw.rstrip().rstrip("”’\"')】》>」』")
    if not stripped:
        return 140
    if raw.endswith("\n") or stripped[-1] in "。！？!?；;":
        return 300
    if stripped[-1] in "，、,;：:":
        return 180
    return 130


def _measure_edge_silence_ms(
    pcm_bytes: bytes,
    sample_rate: int,
    channels: int,
    *,
    from_end: bool,
    threshold: int = 96,
    max_scan_ms: int = 400,
) -> float:
    """Measure leading or trailing near-silence duration (ms) in 16-bit PCM bytes."""
    if not pcm_bytes or sample_rate <= 0 or channels <= 0:
        return 0.0
    frame_bytes = channels * 2
    usable = (len(pcm_bytes) // frame_bytes) * frame_bytes
    if usable <= 0:
        return 0.0
    samples = array.array("h")
    samples.frombytes(pcm_bytes[:usable])
    total_frames = len(samples) // channels
    limit = min(total_frames, max(1, int(sample_rate * max_scan_ms / 1000.0)))
    silent = 0
    if from_end:
        for step in range(limit):
            base = (total_frames - 1 - step) * channels
            if max(abs(samples[base + c]) for c in range(channels)) > threshold:
                break
            silent += 1
    else:
        for step in range(limit):
            base = step * channels
            if max(abs(samples[base + c]) for c in range(channels)) > threshold:
                break
            silent += 1
    return silent * 1000.0 / float(sample_rate)


def _compute_breath_pad_bytes(
    prev_text: str,
    prev_tail_silence_ms: float,
    next_head_silence_ms: float,
    sample_rate: int,
    channels: int,
    sampwidth: int = 2,
) -> bytes:
    """Return zero-PCM breath-pause bytes needed to reach target_breath_gap_ms."""
    target_ms = target_breath_gap_ms(prev_text)
    pad_ms = max(0.0, float(target_ms) - (prev_tail_silence_ms + next_head_silence_ms))
    pad_frames = int(round(sample_rate * pad_ms / 1000.0))
    if pad_frames <= 0:
        return b""
    return b"\x00" * (pad_frames * channels * sampwidth)


def _fade_pcm_edge(
    pcm_bytes: bytes,
    sample_rate: int,
    channels: int,
    sampwidth: int,
    *,
    fade_in: bool = False,
    fade_out: bool = False,
    fade_ms: float = 6.0,
) -> bytes:
    """Apply a short 6 ms linear ramp at the start/end of 16-bit PCM to avoid splice clicks."""
    if sampwidth != 2 or (not fade_in and not fade_out) or not pcm_bytes or sample_rate <= 0:
        return pcm_bytes
    frame_bytes = channels * 2
    usable = (len(pcm_bytes) // frame_bytes) * frame_bytes
    if usable <= 0:
        return pcm_bytes
    samples = array.array("h")
    samples.frombytes(pcm_bytes[:usable])
    total_frames = len(samples) // channels
    fade_frames = min(total_frames // 2 if (fade_in and fade_out) else total_frames, max(1, int(sample_rate * fade_ms / 1000.0)))
    if fade_frames <= 1:
        return pcm_bytes
    if fade_in:
        for i in range(fade_frames):
            gain = i / float(fade_frames)
            base = i * channels
            for c in range(channels):
                samples[base + c] = int(samples[base + c] * gain)
    if fade_out:
        for i in range(fade_frames):
            gain = i / float(fade_frames)
            base = (total_frames - 1 - i) * channels
            for c in range(channels):
                samples[base + c] = int(samples[base + c] * gain)
    return samples.tobytes() + pcm_bytes[usable:]


def _concat_wav_chunks(wav_list: list[bytes], chunk_texts: Optional[list[str]] = None) -> bytes:
    """Concatenate multiple compatible WAV buffers with natural breath pauses and anti-click fades."""
    if len(wav_list) == 1:
        return wav_list[0]
    buf = io.BytesIO()
    params = None
    pcm_parts: list[bytes] = []
    for raw in wav_list:
        with wave.open(io.BytesIO(raw), "rb") as wf:
            p = (wf.getnchannels(), wf.getsampwidth(), wf.getframerate())
            if params is None:
                params = p
            pcm_parts.append(wf.readframes(wf.getnframes()))
    if params is None:
        return b""
    channels, sampwidth, sample_rate = params
    stitched: list[bytes] = []
    for idx, part in enumerate(pcm_parts):
        if idx > 0 and stitched:
            prev_part = stitched[-1]
            prev_tail_ms = _measure_edge_silence_ms(prev_part, sample_rate, channels, from_end=True) if sampwidth == 2 else 0.0
            next_head_ms = _measure_edge_silence_ms(part, sample_rate, channels, from_end=False) if sampwidth == 2 else 0.0
            prev_text = chunk_texts[idx - 1] if (chunk_texts and idx - 1 < len(chunk_texts)) else ""
            gap = _compute_breath_pad_bytes(prev_text, prev_tail_ms, next_head_ms, sample_rate, channels, sampwidth)
            stitched[-1] = _fade_pcm_edge(prev_part, sample_rate, channels, sampwidth, fade_out=True)
            if gap:
                stitched.append(gap)
            part = _fade_pcm_edge(part, sample_rate, channels, sampwidth, fade_in=True)
        stitched.append(part)
    with wave.open(buf, "wb") as out:
        out.setnchannels(channels)
        out.setsampwidth(sampwidth)
        out.setframerate(sample_rate)
        out.writeframes(b"".join(stitched))
    return buf.getvalue()


_SENTENCE_SPLIT_RE = re.compile(r"[^。！？!?；;\n]+[。！？!?；;\n]*|\n+")
_CLAUSE_SPLIT_RE = re.compile(r"[^，、,;：:]+[，、,;：:]*")


def _split_long_piece(piece: str, limit: int) -> list[str]:
    if len(piece) <= limit:
        return [piece]
    clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.findall(piece) if c.strip()] or [piece]
    out: list[str] = []
    cur = ""
    for cl in clauses:
        if len(cl) > limit:
            if cur:
                out.append(cur)
                cur = ""
            for i in range(0, len(cl), limit):
                out.append(cl[i : i + limit])
            continue
        if cur and len(cur) + len(cl) > limit:
            out.append(cur)
            cur = cl
        else:
            cur = f"{cur}{cl}" if cur else cl
    if cur:
        out.append(cur)
    return out or [piece]


def split_text_for_voice_lock(text: str, *, anchor_max: int = 85, chunk_max: int = 160) -> list[str]:
    """Split long TTS text into an initial ~4-12s voice-anchor chunk followed by uniform chunks."""
    clean = re.sub(r"[ \t]+", " ", (text or "").strip())
    clean = re.sub(r"\n{2,}", "\n", clean)
    if not clean:
        return []
    if chunk_max <= 0 or len(clean) <= chunk_max:
        return [clean]

    raw_sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.findall(clean) if s.strip()]
    units: list[str] = []
    for sent in raw_sentences:
        units.extend(_split_long_piece(sent, anchor_max if not units else chunk_max))
    if not units:
        return [clean]

    chunks: list[str] = []
    anchor = ""
    idx = 0
    while idx < len(units):
        u = units[idx]
        if not anchor:
            if len(u) > anchor_max:
                sub = _split_long_piece(u, anchor_max)
                anchor = sub[0]
                units = sub[1:] + units[idx + 1 :]
                idx = 0
                break
            anchor = u
            idx += 1
        elif len(anchor) + len(u) <= anchor_max:
            anchor += (" " if anchor[-1].isascii() and u[0].isascii() else "") + u
            idx += 1
        else:
            break
    chunks.append(anchor)

    cur = ""
    for u in units[idx:]:
        if len(u) > chunk_max:
            for sub in _split_long_piece(u, chunk_max):
                if cur and len(cur) + len(sub) > chunk_max:
                    chunks.append(cur)
                    cur = sub
                else:
                    cur = (f"{cur} {sub}" if (cur and cur[-1].isascii() and sub[0].isascii()) else f"{cur}{sub}") if cur else sub
            continue
        sep = " " if (cur and cur[-1].isascii() and u[0].isascii()) else ""
        if cur and len(cur) + len(sep) + len(u) > chunk_max:
            chunks.append(cur)
            cur = u
        else:
            cur = f"{cur}{sep}{u}" if cur else u
    if cur:
        chunks.append(cur)
    return chunks or [clean]


class EngineManager:
    """Controls audiocpp_server.exe lifecycle, request serialization, and 5-minute idle unload."""

    def __init__(self, settings: AudioSettings):
        self.settings = settings
        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._log_handle = None
        self._lock = asyncio.Lock()
        self._proc_lock = asyncio.Lock()
        self._in_flight = 0
        self._last_activity = time.monotonic()
        self._watchdog_interval = 15.0
        self._watchdog_task: Optional[asyncio.Task[None]] = None
        self._client: Optional[httpx.AsyncClient] = None
        self._stopping = False

    @property
    def base_url(self) -> str:
        return f"http://{self.settings.engine_host}:{self.settings.engine_port}"

    def _http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                timeout=httpx.Timeout(connect=10.0, read=600.0, write=30.0, pool=10.0),
                trust_env=False,
            )
        return self._client

    def list_models(self) -> list[dict[str, Any]]:
        return discover_models(self.settings.models_dir)

    def get_model(self, model_id: str) -> Optional[dict[str, Any]]:
        return next((m for m in self.list_models() if m["key"] == model_id), None)

    def _write_server_config(self) -> Path:
        self.settings.runtime_dir.mkdir(parents=True, exist_ok=True)
        models_cfg = []
        for m in self.list_models():
            if not m["installed"]:
                continue
            entry: dict[str, Any] = {
                "id": m["key"],
                "family": m["family"],
                "mode": "streaming",
                "task": m["engine_task"],
                "device": self.settings.device,
                "path": m["path"],
            }
            if m.get("session_options"):
                entry["session_options"] = m["session_options"]
            models_cfg.append(entry)

        cfg = {
            "backend": self.settings.backend,
            "device": self.settings.device,
            "host": self.settings.engine_host,
            "port": self.settings.engine_port,
            "threads": self.settings.threads,
            "lazy_load": True,
            "max_loaded_models": 1,
            "idle_unload_ms": self.settings.idle_unload_ms,
            "log_request_body": False,
            "max_request_body_bytes": 2 * 1024 * 1024,
            "models": models_cfg,
        }
        cfg_path = self.settings.runtime_dir / "server.json"
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        return cfg_path

    def start_watchdog(self) -> None:
        if self._watchdog_task is None or self._watchdog_task.done():
            self._watchdog_task = asyncio.create_task(self._idle_watchdog())

    async def _idle_watchdog(self) -> None:
        """Stop the audiocpp_server subprocess after idle_unload_ms of inactivity."""
        while not self._stopping:
            await asyncio.sleep(self._watchdog_interval)
            if self._stopping or self._proc is None or self._proc.poll() is not None:
                continue
            if self._in_flight > 0:
                continue
            idle_sec = time.monotonic() - self._last_activity
            threshold = max(0.0, self.settings.idle_unload_ms / 1000.0)
            if idle_sec < threshold:
                continue
            async with self._proc_lock:
                if (
                    self._proc is not None
                    and self._proc.poll() is None
                    and self._in_flight == 0
                    and (time.monotonic() - self._last_activity) >= threshold
                ):
                    self._stop_engine_sync()

    def _stop_engine_sync(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=5)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
        self._proc = None
        if self._log_handle is not None:
            try:
                self._log_handle.close()
            except Exception:
                pass
            self._log_handle = None

    async def ensure_engine(self) -> None:
        async with self._proc_lock:
            if self._proc is not None and self._proc.poll() is None:
                try:
                    r = await self._http().get("/health", timeout=2.0)
                    if r.status_code == 200:
                        return
                except Exception:
                    self._stop_engine_sync()

            engine_bin = self.settings.engine_bin
            if not engine_bin or not engine_bin.is_file():
                raise EngineError("未找到 audio.cpp 推理引擎 (audiocpp_server.exe)，请从 https://github.com/0xShug0/audio.cpp/releases 下载并解压到 audio_service/engine/，或在配置中指定 engine_bin")
            if not any(m["installed"] for m in self.list_models()):
                raise EngineError(f"在 {self.settings.models_dir} 未找到可用的语音模型文件")

            cfg_path = self._write_server_config()
            log_path = self.settings.runtime_dir / "engine.log"
            self._log_handle = open(log_path, "ab")
            kwargs: dict[str, Any] = {
                "cwd": str(engine_bin.parent),
                "stdout": self._log_handle,
                "stderr": subprocess.STDOUT,
            }
            if os.name == "nt":
                kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
            self._last_activity = time.monotonic()
            self._proc = subprocess.Popen(
                [str(engine_bin), "--config", str(cfg_path), "--no-ui"],
                **kwargs,
            )

            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                if self._proc.poll() is not None:
                    raise EngineError(f"audiocpp_server 启动失败（退出码 {self._proc.returncode}），详见 {log_path}")
                try:
                    r = await self._http().get("/health", timeout=1.5)
                    if r.status_code == 200:
                        return
                except Exception:
                    pass
                await asyncio.sleep(0.25)
            raise EngineError("audiocpp_server 启动超时")

    async def status(self) -> dict[str, Any]:
        running = self._proc is not None and self._proc.poll() is None
        loaded_models: list[str] = []
        if running:
            try:
                r = await self._http().get("/v1/models", timeout=2.0)
                if r.status_code == 200:
                    loaded_models = [m["id"] for m in (r.json().get("data") or []) if m.get("loaded")]
            except Exception:
                running = False
        return {
            "engine_running": running,
            "loaded_models": loaded_models,
            "idle_unload_ms": self.settings.idle_unload_ms,
            "last_activity_ago_s": round(max(0.0, time.monotonic() - self._last_activity), 1),
        }

    async def unload(self) -> dict[str, Any]:
        async with self._proc_lock:
            was_running = self._proc is not None and self._proc.poll() is None
            self._stop_engine_sync()
        return {"unloaded": was_running}

    async def shutdown(self) -> None:
        self._stopping = True
        if self._watchdog_task and not self._watchdog_task.done():
            self._watchdog_task.cancel()
        async with self._proc_lock:
            self._stop_engine_sync()
        if self._client and not self._client.is_closed:
            await self._client.aclose()

    def _build_payload(
        self,
        model: dict[str, Any],
        text: str,
        voice_desc: str,
        seed: Optional[int],
        options: Optional[dict[str, Any]],
        *,
        stream: bool = False,
        voice_ref_path: Optional[str] = None,
        reference_text: Optional[str] = None,
    ) -> tuple[dict[str, Any], int, bool]:
        """Build audiocpp_server /v1/audio/speech payload.

        Returns (payload, used_seed, split_endline_in_python).
        """
        used_seed = random.randint(1, 2_147_483_647) if (seed is None or int(seed) < 0) else int(seed)
        merged = {**model["defaults"], **(options or {})}

        req_opts: dict[str, Any] = {"seed": used_seed}
        if voice_desc.strip():
            req_opts["instruct"] = voice_desc.strip()

        family = model["family"]
        chunk_size = merged.get("text_chunk_size")
        if chunk_size is not None and int(chunk_size) > 0:
            req_opts["text_chunk_size"] = int(chunk_size)

        split_endline = False
        chunk_mode = str(merged.get("text_chunk_mode") or "").strip()
        if family == "breeze_tts":
            if chunk_mode in ("default", "tag_aware", "japanese", "endline"):
                req_opts["text_chunk_mode"] = chunk_mode
            for k in ("max_tokens", "top_k"):
                if merged.get(k) is not None:
                    req_opts[k] = int(merged[k])
            for k in ("guidance_scale", "temperature", "depth_temperature", "top_p"):
                if merged.get(k) is not None:
                    req_opts[k] = float(merged[k])
        elif family == "qwen3_tts":
            req_opts["language"] = str(merged.get("language") or "auto")
            if chunk_mode == "endline":
                split_endline = True
            if merged.get("max_tokens") is not None:
                req_opts["max_tokens"] = int(merged["max_tokens"])
            for k in ("do_sample", "subtalker_do_sample"):
                if merged.get(k) is not None:
                    req_opts[k] = bool(merged[k])
            for k in ("top_k", "subtalker_top_k"):
                if merged.get(k) is not None:
                    req_opts[k] = int(merged[k])
            for k in ("temperature", "top_p", "repetition_penalty", "subtalker_temperature", "subtalker_top_p"):
                if merged.get(k) is not None:
                    req_opts[k] = float(merged[k])

        if voice_ref_path and reference_text:
            req_opts["reference_text"] = reference_text

        payload: dict[str, Any] = {
            "model": model["key"],
            "input": text,
            "response_format": "pcm" if stream else "wav",
            "options": req_opts,
        }
        if voice_ref_path:
            payload["voice_ref"] = voice_ref_path
        if stream:
            payload["stream"] = True
            payload["stream_format"] = "sse"
        return payload, used_seed, split_endline

    def _prepare_chunks(
        self,
        model: dict[str, Any],
        clean_text: str,
        options: Optional[dict[str, Any]],
        split_endline: bool,
    ) -> list[str]:
        merged = {**model["defaults"], **(options or {})}
        if model["family"] == "breeze_tts":
            chunk_mode = str(merged.get("text_chunk_mode") or "").strip()
            if chunk_mode == "endline":
                return [ln.strip() for ln in clean_text.splitlines() if ln.strip()] or [clean_text]
            eff_size = int(merged.get("text_chunk_size") or 0)
            if eff_size > 0 and len(clean_text) > eff_size:
                return split_text_for_voice_lock(clean_text, anchor_max=85, chunk_max=eff_size)
            return [clean_text]
        if split_endline:
            return [ln.strip() for ln in clean_text.splitlines() if ln.strip()] or [clean_text]
        return [clean_text]

    @staticmethod
    def _chunk_payload(
        base_payload: dict[str, Any],
        model: dict[str, Any],
        chunk_text: str,
        idx: int,
        chunks: list[str],
        used_seed: int,
        anchor_wav_path: Optional[Path] = None,
    ) -> dict[str, Any]:
        opts = {**base_payload["options"], "seed": used_seed}
        sub = {**base_payload, "input": chunk_text, "options": opts}
        if model["family"] == "breeze_tts" and len(chunks) > 1:
            # Prevent audiocpp_server from internally re-splitting any voice-locked chunk
            opts["text_chunk_size"] = max(600, len(chunk_text) + 64)
            if idx > 0 and anchor_wav_path is not None:
                sub["voice_ref"] = str(anchor_wav_path)
                opts["reference_text"] = chunks[0]
        return sub

    async def generate(
        self,
        *,
        model_id: str,
        text: str,
        voice_desc: str = "",
        seed: int = -1,
        options: Optional[dict[str, Any]] = None,
    ) -> tuple[bytes, dict[str, Any]]:
        model = self.get_model(model_id)
        if not model:
            raise EngineError(f"不支持的音频模型：{model_id}")
        if not model["installed"]:
            raise EngineError(f"模型 {model['name']} 未在 {self.settings.models_dir} 中找到")
        clean_text = (text or "").strip()
        if not clean_text:
            raise EngineError("请输入语音文本")

        async with self._lock:
            self._in_flight += 1
            self._last_activity = time.monotonic()
            anchor_path: Optional[Path] = None
            try:
                await self.ensure_engine()
                payload, used_seed, split_endline = self._build_payload(
                    model, clean_text, voice_desc, seed, options, stream=False
                )
                chunks = self._prepare_chunks(model, clean_text, options, split_endline)

                wav_parts: list[bytes] = []
                for idx, chunk_text in enumerate(chunks):
                    sub_payload = self._chunk_payload(payload, model, chunk_text, idx, chunks, used_seed, anchor_path)
                    r = await self._http().post("/v1/audio/speech", json=sub_payload)
                    if r.status_code != 200:
                        detail = r.text.strip()
                        try:
                            err_json = r.json()
                            detail = err_json.get("error", {}).get("message") or err_json.get("error") or detail
                        except Exception:
                            pass
                        raise EngineError(f"语音生成失败（HTTP {r.status_code}）：{detail[:300]}")
                    wav_parts.append(r.content)
                    if idx == 0 and len(chunks) > 1 and model["family"] == "breeze_tts":
                        self.settings.runtime_dir.mkdir(parents=True, exist_ok=True)
                        anchor_path = self.settings.runtime_dir / f"voice_anchor_{uuid.uuid4().hex[:12]}.wav"
                        anchor_path.write_bytes(r.content)

                wav_bytes = _concat_wav_chunks(wav_parts, chunks)
                duration, sr, ch = _parse_wav_info(wav_bytes)
                return wav_bytes, {
                    "model": model["key"],
                    "model_name": model["name"],
                    "seed": used_seed,
                    "duration": duration,
                    "sample_rate": sr,
                    "channels": ch,
                }
            finally:
                if anchor_path is not None:
                    try:
                        anchor_path.unlink(missing_ok=True)
                    except Exception:
                        pass
                self._in_flight -= 1
                self._last_activity = time.monotonic()

    async def stream_generate(
        self,
        *,
        model_id: str,
        text: str,
        voice_desc: str = "",
        seed: int = -1,
        options: Optional[dict[str, Any]] = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield SSE-ready events: meta, chunk (pcm16 base64), done (wav base64 + meta)."""
        model = self.get_model(model_id)
        if not model:
            raise EngineError(f"不支持的音频模型：{model_id}")
        if not model["installed"]:
            raise EngineError(f"模型 {model['name']} 未在 {self.settings.models_dir} 中找到")
        clean_text = (text or "").strip()
        if not clean_text:
            raise EngineError("请输入语音文本")

        async with self._lock:
            self._in_flight += 1
            self._last_activity = time.monotonic()
            anchor_path: Optional[Path] = None
            try:
                await self.ensure_engine()
                payload, used_seed, split_endline = self._build_payload(
                    model, clean_text, voice_desc, seed, options, stream=True
                )
                chunks = self._prepare_chunks(model, clean_text, options, split_endline)
                sample_rate = 24000
                channels = 1
                pcm_chunks: list[bytes] = []
                prev_chunk_pcm_tail = b""
                meta_sent = False
                stream_ok = False

                try:
                    for idx, chunk_text in enumerate(chunks):
                        sub_payload = self._chunk_payload(payload, model, chunk_text, idx, chunks, used_seed, anchor_path)
                        chunk_pcm: list[bytes] = []
                        chunk_tail = b""
                        first_pkt_in_chunk = True
                        async with self._http().stream("POST", "/v1/audio/speech", json=sub_payload) as resp:
                            if resp.status_code == 200 and "text/event-stream" in (resp.headers.get("content-type") or ""):
                                stream_ok = True
                                data_lines: list[str] = []
                                async for line in resp.aiter_lines():
                                    if line == "":
                                        if data_lines:
                                            raw_data = "\n".join(data_lines)
                                            data_lines.clear()
                                            try:
                                                obj = json.loads(raw_data)
                                            except Exception:
                                                obj = None
                                            if isinstance(obj, dict):
                                                if obj.get("type") == "speech.audio.done":
                                                    continue
                                                if isinstance(obj.get("sample_rate"), int):
                                                    sample_rate = obj["sample_rate"]
                                                if isinstance(obj.get("channels"), int):
                                                    channels = obj["channels"]
                                                audio_b64 = obj.get("audio") or obj.get("delta") or obj.get("data")
                                                if not meta_sent:
                                                    meta_sent = True
                                                    yield {
                                                        "event": "meta",
                                                        "data": {
                                                            "seed": used_seed,
                                                            "sample_rate": sample_rate,
                                                            "channels": channels,
                                                            "model": model["key"],
                                                            "model_name": model["name"],
                                                        },
                                                    }
                                                if isinstance(audio_b64, str) and audio_b64:
                                                    pcm_raw = base64.b64decode(audio_b64)
                                                    if first_pkt_in_chunk:
                                                        first_pkt_in_chunk = False
                                                        if idx > 0:
                                                            prev_tail_ms = _measure_edge_silence_ms(
                                                                prev_chunk_pcm_tail, sample_rate, channels, from_end=True
                                                            )
                                                            next_head_ms = _measure_edge_silence_ms(
                                                                pcm_raw, sample_rate, channels, from_end=False
                                                            )
                                                            gap_bytes = _compute_breath_pad_bytes(
                                                                chunks[idx - 1],
                                                                prev_tail_ms,
                                                                next_head_ms,
                                                                sample_rate,
                                                                channels,
                                                                2,
                                                            )
                                                            if gap_bytes:
                                                                pcm_chunks.append(gap_bytes)
                                                                yield {
                                                                    "event": "chunk",
                                                                    "data": {
                                                                        "pcm_b64": base64.b64encode(gap_bytes).decode("ascii"),
                                                                        "sample_rate": sample_rate,
                                                                        "channels": channels,
                                                                    },
                                                                }
                                                            pcm_raw = _fade_pcm_edge(pcm_raw, sample_rate, channels, 2, fade_in=True)
                                                            audio_b64 = base64.b64encode(pcm_raw).decode("ascii")
                                                    pcm_chunks.append(pcm_raw)
                                                    tail_cap = max(2, sample_rate * channels)
                                                    chunk_tail = (chunk_tail + pcm_raw)[-tail_cap:]
                                                    if idx == 0:
                                                        chunk_pcm.append(pcm_raw)
                                                    yield {
                                                        "event": "chunk",
                                                        "data": {
                                                            "pcm_b64": audio_b64,
                                                            "sample_rate": sample_rate,
                                                            "channels": channels,
                                                        },
                                                    }
                                        continue
                                    if line.startswith("data:"):
                                        data_lines.append(line[5:].strip())
                                prev_chunk_pcm_tail = chunk_tail
                                if idx == 0 and len(chunks) > 1 and model["family"] == "breeze_tts" and chunk_pcm:
                                    self.settings.runtime_dir.mkdir(parents=True, exist_ok=True)
                                    anchor_path = self.settings.runtime_dir / f"voice_anchor_{uuid.uuid4().hex[:12]}.wav"
                                    anchor_path.write_bytes(
                                        _wrap_pcm_as_wav(b"".join(chunk_pcm), sample_rate=sample_rate, channels=channels)
                                    )
                            elif resp.status_code == 200 and len(chunks) == 1:
                                wav_bytes = await resp.aread()
                                dur, sr, ch = _parse_wav_info(wav_bytes)
                                yield {
                                    "event": "meta",
                                    "data": {
                                        "seed": used_seed,
                                        "sample_rate": sr,
                                        "channels": ch,
                                        "model": model["key"],
                                        "model_name": model["name"],
                                    },
                                }
                                yield {
                                    "event": "done",
                                    "data": {
                                        "seed": used_seed,
                                        "duration": dur,
                                        "sample_rate": sr,
                                        "channels": ch,
                                        "model": model["key"],
                                        "model_name": model["name"],
                                        "wav_b64": base64.b64encode(wav_bytes).decode("ascii"),
                                    },
                                }
                                return
                            else:
                                stream_ok = False
                                break
                except Exception:
                    stream_ok = False

                if stream_ok and pcm_chunks:
                    wav_bytes = _wrap_pcm_as_wav(b"".join(pcm_chunks), sample_rate=sample_rate, channels=channels)
                    dur, sr, ch = _parse_wav_info(wav_bytes)
                    yield {
                        "event": "done",
                        "data": {
                            "seed": used_seed,
                            "duration": dur,
                            "sample_rate": sr,
                            "channels": ch,
                            "model": model["key"],
                            "model_name": model["name"],
                            "wav_b64": base64.b64encode(wav_bytes).decode("ascii"),
                        },
                    }
                    return

                # Fallback to standard offline generation if SSE streaming isn't enabled on this model mode
                off_payload, _, _ = self._build_payload(
                    model, clean_text, voice_desc, used_seed, options, stream=False
                )
                wav_parts: list[bytes] = []
                for idx, chunk_text in enumerate(chunks):
                    sub_payload = self._chunk_payload(off_payload, model, chunk_text, idx, chunks, used_seed, anchor_path)
                    r = await self._http().post("/v1/audio/speech", json=sub_payload)
                    if r.status_code != 200:
                        raise EngineError(f"语音生成失败（HTTP {r.status_code}）：{r.text[:300]}")
                    wav_parts.append(r.content)
                    if idx == 0 and len(chunks) > 1 and model["family"] == "breeze_tts":
                        self.settings.runtime_dir.mkdir(parents=True, exist_ok=True)
                        anchor_path = self.settings.runtime_dir / f"voice_anchor_{uuid.uuid4().hex[:12]}.wav"
                        anchor_path.write_bytes(r.content)
                wav_bytes = _concat_wav_chunks(wav_parts, chunks)
                dur, sr, ch = _parse_wav_info(wav_bytes)
                yield {
                    "event": "meta",
                    "data": {
                        "seed": used_seed,
                        "sample_rate": sr,
                        "channels": ch,
                        "model": model["key"],
                        "model_name": model["name"],
                    },
                }
                yield {
                    "event": "done",
                    "data": {
                        "seed": used_seed,
                        "duration": dur,
                        "sample_rate": sr,
                        "channels": ch,
                        "model": model["key"],
                        "model_name": model["name"],
                        "wav_b64": base64.b64encode(wav_bytes).decode("ascii"),
                    },
                }
            finally:
                if anchor_path is not None:
                    try:
                        anchor_path.unlink(missing_ok=True)
                    except Exception:
                        pass
                self._in_flight -= 1
                self._last_activity = time.monotonic()
