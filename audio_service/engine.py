"""Manages the local audiocpp_server subprocess, lazy model loading, and 5-minute idle unloading."""
from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import random
import subprocess
import time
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


def _concat_wav_chunks(wav_list: list[bytes]) -> bytes:
    """Concatenate multiple compatible WAV buffers into one WAV."""
    if len(wav_list) == 1:
        return wav_list[0]
    buf = io.BytesIO()
    params = None
    frames_out: list[bytes] = []
    for raw in wav_list:
        with wave.open(io.BytesIO(raw), "rb") as wf:
            p = (wf.getnchannels(), wf.getsampwidth(), wf.getframerate())
            if params is None:
                params = p
            frames_out.append(wf.readframes(wf.getnframes()))
    if params is None:
        return b""
    with wave.open(buf, "wb") as out:
        out.setnchannels(params[0])
        out.setsampwidth(params[1])
        out.setframerate(params[2])
        out.writeframes(b"".join(frames_out))
    return buf.getvalue()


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
        """Safety net: after idle_unload_ms + 15s, ensure no model stays loaded (and recycle engine if needed)."""
        while not self._stopping:
            await asyncio.sleep(30)
            if self._stopping or self._proc is None or self._proc.poll() is not None:
                continue
            if self._in_flight > 0:
                continue
            idle_sec = time.monotonic() - self._last_activity
            threshold = max(30.0, self.settings.idle_unload_ms / 1000.0 + 15.0)
            if idle_sec < threshold:
                continue
            try:
                r = await self._http().get("/v1/models", timeout=3.0)
                if r.status_code == 200:
                    loaded = [m for m in (r.json().get("data") or []) if m.get("loaded")]
                    if not loaded:
                        continue
            except Exception:
                pass
            async with self._proc_lock:
                if self._in_flight == 0 and (time.monotonic() - self._last_activity) >= threshold:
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
                raise EngineError("未找到 audiocpp_server.exe，请检查 YoVoice 引擎路径配置")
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

        payload: dict[str, Any] = {
            "model": model["key"],
            "input": text,
            "response_format": "pcm" if stream else "wav",
            "options": req_opts,
        }
        if stream:
            payload["stream"] = True
            payload["stream_format"] = "sse"
        return payload, used_seed, split_endline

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
            try:
                await self.ensure_engine()
                payload, used_seed, split_endline = self._build_payload(
                    model, clean_text, voice_desc, seed, options, stream=False
                )
                lines = [ln.strip() for ln in clean_text.splitlines() if ln.strip()] if split_endline else [clean_text]
                if not lines:
                    lines = [clean_text]

                wav_parts: list[bytes] = []
                for idx, chunk_text in enumerate(lines):
                    sub_payload = {**payload, "input": chunk_text}
                    if idx > 0:
                        # Advance seed deterministically across split lines while keeping reproducibility
                        sub_payload["options"] = {**payload["options"], "seed": (used_seed + idx) & 0x7FFFFFFF}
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

                wav_bytes = _concat_wav_chunks(wav_parts)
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
            try:
                await self.ensure_engine()
                payload, used_seed, split_endline = self._build_payload(
                    model, clean_text, voice_desc, seed, options, stream=True
                )
                lines = [ln.strip() for ln in clean_text.splitlines() if ln.strip()] if split_endline else [clean_text]
                if not lines:
                    lines = [clean_text]
                sample_rate = 24000
                channels = 1
                pcm_chunks: list[bytes] = []
                meta_sent = False
                stream_ok = False

                try:
                    for idx, chunk_text in enumerate(lines):
                        sub_payload = {**payload, "input": chunk_text}
                        if idx > 0:
                            sub_payload["options"] = {**payload["options"], "seed": (used_seed + idx) & 0x7FFFFFFF}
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
                                                    pcm_chunks.append(pcm_raw)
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
                            elif resp.status_code == 200 and len(lines) == 1:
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
                off_payload, _, split_endline = self._build_payload(
                    model, clean_text, voice_desc, used_seed, options, stream=False
                )
                lines = [ln.strip() for ln in clean_text.splitlines() if ln.strip()] if split_endline else [clean_text]
                if not lines:
                    lines = [clean_text]
                wav_parts: list[bytes] = []
                for idx, chunk_text in enumerate(lines):
                    sub_payload = {**off_payload, "input": chunk_text}
                    if idx > 0:
                        sub_payload["options"] = {**off_payload["options"], "seed": (used_seed + idx) & 0x7FFFFFFF}
                    r = await self._http().post("/v1/audio/speech", json=sub_payload)
                    if r.status_code != 200:
                        raise EngineError(f"语音生成失败（HTTP {r.status_code}）：{r.text[:300]}")
                    wav_parts.append(r.content)
                wav_bytes = _concat_wav_chunks(wav_parts)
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
                self._in_flight -= 1
                self._last_activity = time.monotonic()
