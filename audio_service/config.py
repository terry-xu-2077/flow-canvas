"""Configuration and model registry for the standalone audio service."""
from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

SERVICE_ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = SERVICE_ROOT.parent

DEFAULT_MODELS_DIR = Path(r"C:\Users\ORICO\.yovoice\models")
DEFAULT_ENGINE_CANDIDATES = (
    SERVICE_ROOT / "engine" / "audiocpp_server.exe",
    Path(r"C:\AIGC\yovoice\engine\audiocpp_server.exe"),
)

MODEL_SPECS: list[dict[str, Any]] = [
    {
        "key": "breeze-tts-2-q8",
        "name": "Breeze TTS 2",
        "family": "breeze_tts",
        "precision": "Q8",
        "engine_task": "tts",
        "glob": "*breeze-tts-2-q8*.gguf",
        "session_options": {"breeze_tts.bf16_activations": "on"},
        "defaults": {
            "text_chunk_size": 160,
            "text_chunk_mode": "default",
            "max_tokens": 900,
            "guidance_scale": 1.0,
            "temperature": 0.9,
            "depth_temperature": 0.9,
            "top_k": 50,
            "top_p": 1.0,
        },
        "params_schema": [
            {"key": "text_chunk_size", "label": "长文分段字数（0 为模型默认）", "type": "number", "default": 160, "min": 0, "max": 600, "step": 1},
            {
                "key": "text_chunk_mode",
                "label": "分段方式",
                "type": "select",
                "default": "default",
                "values": ["default", "tag_aware", "japanese", "endline"],
                "valueLabels": {"default": "按句分段", "tag_aware": "保留标签", "japanese": "日语分段", "endline": "按行分段"},
            },
            {"key": "max_tokens", "label": "最大生成长度", "type": "number", "default": 900, "min": 50, "max": 1500, "step": 1},
            {"key": "guidance_scale", "label": "引导强度", "type": "number", "default": 1.0, "min": 1.0, "max": 5.0, "step": 0.1},
            {"key": "temperature", "label": "温度", "type": "number", "default": 0.9, "min": 0.05, "max": 2.0, "step": 0.05},
            {"key": "depth_temperature", "label": "细节解码温度", "type": "number", "default": 0.9, "min": 0.05, "max": 2.0, "step": 0.05},
            {"key": "top_k", "label": "Top K", "type": "number", "default": 50, "min": 0, "max": 200, "step": 1},
            {"key": "top_p", "label": "Top P", "type": "number", "default": 1.0, "min": 0.01, "max": 1.0, "step": 0.01},
        ],
    },
    {
        "key": "qwen3-tts-voicedesign-q8",
        "name": "Qwen3-TTS 1.7B VoiceDesign",
        "family": "qwen3_tts",
        "precision": "Q8",
        "engine_task": "vdes",
        "glob": "*qwen3-tts*voicedesign*q8*.gguf",
        "session_options": {},
        "defaults": {
            "text_chunk_size": 8192,
            "text_chunk_mode": "endline",
            "max_tokens": 8192,
            "do_sample": True,
            "temperature": 0.9,
            "top_k": 50,
            "top_p": 1.0,
            "repetition_penalty": 1.05,
            "subtalker_do_sample": True,
            "subtalker_temperature": 0.9,
            "subtalker_top_k": 50,
            "subtalker_top_p": 1.0,
        },
        "params_schema": [
            {"key": "text_chunk_size", "label": "长文分段字数（0 为模型默认）", "type": "number", "default": 8192, "min": 0, "max": 12000, "step": 1},
            {
                "key": "text_chunk_mode",
                "label": "分段方式",
                "type": "select",
                "default": "endline",
                "values": ["default", "tag_aware", "japanese", "endline"],
                "valueLabels": {"default": "按句分段", "tag_aware": "保留标签", "japanese": "日语分段", "endline": "按行分段"},
            },
            {"key": "max_tokens", "label": "最大生成长度", "type": "number", "default": 8192, "min": 50, "max": 16384, "step": 1},
            {"key": "do_sample", "label": "随机采样", "type": "boolean", "default": True},
            {"key": "temperature", "label": "温度", "type": "number", "default": 0.9, "min": 0.05, "max": 2.0, "step": 0.05},
            {"key": "top_k", "label": "Top K", "type": "number", "default": 50, "min": 0, "max": 200, "step": 1},
            {"key": "top_p", "label": "Top P", "type": "number", "default": 1.0, "min": 0.01, "max": 1.0, "step": 0.01},
            {"key": "repetition_penalty", "label": "重复惩罚", "type": "number", "default": 1.05, "min": 0.1, "max": 20.0, "step": 0.05},
            {"key": "subtalker_do_sample", "label": "子解码器随机采样", "type": "boolean", "default": True},
            {"key": "subtalker_temperature", "label": "子解码器温度", "type": "number", "default": 0.9, "min": 0.05, "max": 2.0, "step": 0.05},
            {"key": "subtalker_top_k", "label": "子解码器 Top K", "type": "number", "default": 50, "min": 0, "max": 200, "step": 1},
            {"key": "subtalker_top_p", "label": "子解码器 Top P", "type": "number", "default": 1.0, "min": 0.01, "max": 1.0, "step": 0.01},
        ],
    },
]


def discover_engine_bin(explicit: str = "") -> Optional[Path]:
    """Find audiocpp_server binary from env/config, local candidates, or PATH."""
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    env_bin = os.environ.get("AUDIOCPP_SERVER_PATH", "").strip()
    if env_bin:
        candidates.append(Path(env_bin))
    candidates.extend(DEFAULT_ENGINE_CANDIDATES)
    for c in candidates:
        if c.is_file():
            return c
    which = shutil.which("audiocpp_server")
    return Path(which) if which else None


@dataclass
class AudioSettings:
    host: str = "127.0.0.1"
    port: int = 8875
    engine_host: str = "127.0.0.1"
    engine_port: int = 2298
    backend: str = "cuda"
    device: int = 0
    threads: int = 8
    idle_unload_ms: int = 300_000
    models_dir: Path = DEFAULT_MODELS_DIR
    engine_bin: Optional[Path] = None
    ffmpeg_path: str = ""
    runtime_dir: Path = field(default_factory=lambda: SERVICE_ROOT / "runtime")
    workspace_dir: Path = field(default_factory=lambda: SERVICE_ROOT / "workspace_data")


def load_audio_settings(config_path: Optional[Path] = None) -> AudioSettings:
    raw: dict[str, Any] = {}
    proj_cfg = Path(os.environ.get("FLOW_CANVAS_CONFIG", PROJECT_ROOT / "config.json"))
    if proj_cfg.is_file():
        try:
            proj_raw = json.loads(proj_cfg.read_text(encoding="utf-8"))
            if isinstance(proj_raw.get("audio_service"), dict):
                raw.update(proj_raw["audio_service"])
        except Exception:
            pass

    cfg_file = config_path or (SERVICE_ROOT / "config.json")
    if cfg_file.exists():
        try:
            local_raw = json.loads(cfg_file.read_text(encoding="utf-8"))
            if isinstance(local_raw, dict):
                raw.update(local_raw)
        except Exception:
            pass

    s = AudioSettings()
    url = str(raw.get("url") or "").strip()
    if url:
        from urllib.parse import urlparse

        parsed = urlparse(url)
        if parsed.hostname:
            s.host = parsed.hostname
        if parsed.port:
            s.port = parsed.port
    s.host = str(os.environ.get("AUDIO_SERVICE_HOST") or raw.get("host") or s.host).strip()
    s.port = int(os.environ.get("AUDIO_SERVICE_PORT") or raw.get("port") or s.port)
    s.engine_host = str(os.environ.get("AUDIO_ENGINE_HOST") or raw.get("engine_host") or s.engine_host).strip()
    s.engine_port = int(os.environ.get("AUDIO_ENGINE_PORT") or raw.get("engine_port") or s.engine_port)
    s.backend = str(raw.get("backend") or s.backend).strip()
    s.device = int(raw.get("device") if raw.get("device") is not None else s.device)
    s.threads = int(raw.get("threads") or s.threads)
    if os.environ.get("IDLE_UNLOAD_MS"):
        s.idle_unload_ms = int(os.environ["IDLE_UNLOAD_MS"])
    elif raw.get("idle_unload_ms") is not None:
        s.idle_unload_ms = int(raw["idle_unload_ms"])
    elif raw.get("idle_unload_minutes") is not None:
        s.idle_unload_ms = max(10_000, int(float(raw["idle_unload_minutes"]) * 60_000))

    models_env = os.environ.get("YOVOICE_MODELS_DIR", "").strip()
    models_raw = models_env or str(raw.get("models_dir") or "").strip()
    if models_raw:
        s.models_dir = Path(models_raw)

    s.engine_bin = discover_engine_bin(str(raw.get("engine_bin") or "").strip())
    s.ffmpeg_path = str(os.environ.get("FFMPEG_PATH") or raw.get("ffmpeg_path") or "").strip()
    return s


def discover_models(models_dir: Path) -> list[dict[str, Any]]:
    """Return supported models with resolved local GGUF paths."""
    out: list[dict[str, Any]] = []
    for spec in MODEL_SPECS:
        found_path: Optional[Path] = None
        if models_dir.is_dir():
            matches = sorted(models_dir.rglob(spec["glob"]))
            if matches:
                found_path = matches[0]
        out.append({
            **spec,
            "path": str(found_path) if found_path else None,
            "installed": bool(found_path and found_path.is_file()),
        })
    return out
