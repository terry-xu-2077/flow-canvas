"""Configuration and model discovery for the standalone SeedVR2 upscale service."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

SERVICE_ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = SERVICE_ROOT.parent

DEFAULT_UNET_CANDIDATES = (
    PROJECT_ROOT / "models" / "seedvr2_7b_int8_convrot.safetensors",
    Path(r"C:\ComfyUI_Codex\ComfyUI\models\diffusion_models\seedvr2_7b_int8_convrot.safetensors"),
    Path(r"C:\ComfyUI_Codex\ComfyUI\models\SEEDVR2\seedvr2_ema_7b_sharp_fp16.safetensors"),
)
DEFAULT_VAE_CANDIDATES = (
    PROJECT_ROOT / "models" / "seedvr2_ema_vae_fp16.safetensors",
    Path(r"C:\ComfyUI_Codex\ComfyUI\models\vae\seedvr2_ema_vae_fp16.safetensors"),
)


def _discover_file(explicit: str, candidates: tuple[Path, ...]) -> str:
    raw = (explicit or "").strip()
    if raw:
        return raw
    for c in candidates:
        if c.is_file():
            return str(c)
    return ""


@dataclass
class UpscaleSettings:
    host: str = "127.0.0.1"
    port: int = 8876
    device: str = "cuda:0"
    idle_unload_seconds: int = 1800
    unet_path: str = ""
    vae_path: str = ""
    color_correction: str = "lab"
    tile: int = 512
    steps: int = 1
    runtime_dir: Path = field(default_factory=lambda: SERVICE_ROOT / "runtime")

    def resolved_unet_path(self) -> str:
        return _discover_file(self.unet_path, DEFAULT_UNET_CANDIDATES)

    def resolved_vae_path(self) -> str:
        return _discover_file(self.vae_path, DEFAULT_VAE_CANDIDATES)


def load_upscale_settings(config_path: Optional[Path] = None) -> UpscaleSettings:
    """Load settings from project config.json ('upscale_service'), optional upscale_service/config.json, and env vars."""
    s = UpscaleSettings()

    proj_cfg_file = Path(os.environ.get("FLOW_CANVAS_CONFIG", PROJECT_ROOT / "config.json"))
    raw_up: dict[str, Any] = {}
    if proj_cfg_file.is_file():
        try:
            root_raw = json.loads(proj_cfg_file.read_text(encoding="utf-8"))
            if isinstance(root_raw.get("upscale_service"), dict):
                raw_up.update(root_raw["upscale_service"])
        except Exception:
            pass

    local_cfg_file = config_path or (SERVICE_ROOT / "config.json")
    if local_cfg_file.is_file():
        try:
            local_raw = json.loads(local_cfg_file.read_text(encoding="utf-8"))
            if isinstance(local_raw, dict):
                raw_up.update(local_raw)
        except Exception:
            pass

    url = str(raw_up.get("url") or "").strip()
    if url:
        from urllib.parse import urlparse

        parsed = urlparse(url)
        if parsed.hostname:
            s.host = parsed.hostname
        if parsed.port:
            s.port = parsed.port

    if raw_up.get("host"):
        s.host = str(raw_up["host"]).strip()
    if raw_up.get("port") is not None:
        s.port = int(raw_up["port"])
    if raw_up.get("device"):
        s.device = str(raw_up["device"]).strip()

    if raw_up.get("idle_unload_seconds") is not None:
        s.idle_unload_seconds = max(10, int(raw_up["idle_unload_seconds"]))
    elif raw_up.get("idle_unload_minutes") is not None:
        s.idle_unload_seconds = max(10, int(float(raw_up["idle_unload_minutes"]) * 60))

    s2 = raw_up.get("seedvr2") if isinstance(raw_up.get("seedvr2"), dict) else {}
    s.unet_path = str(raw_up.get("unet_path") or s2.get("unet_path") or s2.get("unet") or s.unet_path).strip()
    s.vae_path = str(raw_up.get("vae_path") or s2.get("vae_path") or s2.get("vae") or s.vae_path).strip()
    if raw_up.get("color_correction") or s2.get("color_correction"):
        s.color_correction = str(raw_up.get("color_correction") or s2.get("color_correction")).strip().lower()
    if raw_up.get("tile") is not None or s2.get("tile") is not None:
        s.tile = int(raw_up.get("tile") if raw_up.get("tile") is not None else s2["tile"])
    if raw_up.get("steps") is not None or s2.get("steps") is not None:
        s.steps = max(1, int(raw_up.get("steps") if raw_up.get("steps") is not None else s2["steps"]))

    # Env overrides
    if os.environ.get("UPSCALE_SERVICE_HOST"):
        s.host = os.environ["UPSCALE_SERVICE_HOST"].strip()
    if os.environ.get("UPSCALE_SERVICE_PORT"):
        s.port = int(os.environ["UPSCALE_SERVICE_PORT"])
    if os.environ.get("UPSCALE_DEVICE"):
        s.device = os.environ["UPSCALE_DEVICE"].strip()
    if os.environ.get("UPSCALE_IDLE_UNLOAD_SECONDS"):
        s.idle_unload_seconds = max(1, int(os.environ["UPSCALE_IDLE_UNLOAD_SECONDS"]))
    if os.environ.get("UPSCALE_UNET_PATH"):
        s.unet_path = os.environ["UPSCALE_UNET_PATH"].strip()
    if os.environ.get("UPSCALE_VAE_PATH"):
        s.vae_path = os.environ["UPSCALE_VAE_PATH"].strip()

    s.unet_path = _discover_file(s.unet_path, DEFAULT_UNET_CANDIDATES)
    s.vae_path = _discover_file(s.vae_path, DEFAULT_VAE_CANDIDATES)
    return s
