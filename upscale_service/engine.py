"""Lifecycle and idle-VRAM-unload manager for the standalone SeedVR2 upscale engine."""
from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any, Optional

from .config import UpscaleSettings
from .seedvr2.pipeline import SeedVR2Pipeline

logger = logging.getLogger("upscale_service.engine")


class UpscaleEngineError(RuntimeError):
    pass


def _vram_mb() -> tuple[float, float]:
    try:
        import torch

        if torch.cuda.is_available():
            alloc = torch.cuda.memory_allocated() / (1024 * 1024)
            reserved = torch.cuda.memory_reserved() / (1024 * 1024)
            return round(alloc, 1), round(reserved, 1)
    except Exception:
        pass
    return 0.0, 0.0


class UpscaleEngineManager:
    """Lazy-loads SeedVR2 on demand and automatically frees VRAM after idle_unload_seconds."""

    def __init__(self, settings: UpscaleSettings, *, pipeline: Optional[SeedVR2Pipeline] = None):
        self.settings = settings
        self.pipeline = pipeline or SeedVR2Pipeline()
        self._lock = asyncio.Lock()
        self._active_requests = 0
        self._last_used_at = 0.0
        self._dirty = False
        self._watchdog_interval = 15.0
        self._watchdog_task: Optional[asyncio.Task] = None

    def start_watchdog(self) -> None:
        if self._watchdog_task is None or self._watchdog_task.done():
            self._watchdog_task = asyncio.create_task(self._watchdog_loop())

    async def shutdown(self) -> None:
        if self._watchdog_task and not self._watchdog_task.done():
            self._watchdog_task.cancel()
            try:
                await self._watchdog_task
            except asyncio.CancelledError:
                pass
        async with self._lock:
            self.pipeline.unload()

    async def _watchdog_loop(self) -> None:
        while True:
            await asyncio.sleep(self._watchdog_interval)
            if not self.pipeline.is_loaded or self._active_requests > 0:
                continue
            idle = time.monotonic() - self._last_used_at
            if idle < float(self.settings.idle_unload_seconds):
                continue
            async with self._lock:
                if (
                    self.pipeline.is_loaded
                    and self._active_requests == 0
                    and (time.monotonic() - self._last_used_at) >= float(self.settings.idle_unload_seconds)
                ):
                    logger.info("Idle timeout (%.0fs) reached, unloading SeedVR2 weights from VRAM", idle)
                    await asyncio.to_thread(self.pipeline.unload)

    def reload_settings(self, new_settings: UpscaleSettings) -> dict[str, Any]:
        old_unet = self.settings.resolved_unet_path()
        old_vae = self.settings.resolved_vae_path()
        old_dev = self.settings.device
        self.settings = new_settings
        if (
            self.pipeline.is_loaded
            and (
                new_settings.resolved_unet_path() != old_unet
                or new_settings.resolved_vae_path() != old_vae
                or new_settings.device != old_dev
            )
        ):
            self._dirty = True
        return self.status()

    def status(self) -> dict[str, Any]:
        unet = self.settings.resolved_unet_path()
        vae = self.settings.resolved_vae_path()
        loaded = self.pipeline.is_loaded
        idle = max(0.0, time.monotonic() - self._last_used_at) if (loaded and self._last_used_at > 0) else 0.0
        alloc_mb, res_mb = _vram_mb()
        return {
            "loaded": loaded,
            "active_requests": self._active_requests,
            "idle_unload_seconds": int(self.settings.idle_unload_seconds),
            "idle_seconds": round(idle, 1),
            "unet_path": unet,
            "vae_path": vae,
            "unet_exists": bool(unet and Path(unet).is_file()),
            "vae_exists": bool(vae and Path(vae).is_file()),
            "color_correction": self.settings.color_correction,
            "tile": int(self.settings.tile),
            "steps": int(self.settings.steps),
            "device": self.settings.device,
            "vram_allocated_mb": alloc_mb,
            "vram_reserved_mb": res_mb,
        }

    async def unload(self) -> dict[str, Any]:
        async with self._lock:
            was_loaded = self.pipeline.is_loaded
            if was_loaded:
                await asyncio.to_thread(self.pipeline.unload)
            self._dirty = False
            st = self.status()
            return {"ok": True, "was_loaded": was_loaded, **st}

    async def upscale(
        self,
        image_bytes: bytes,
        target_long: int,
        *,
        color_correction: Optional[str] = None,
        tile: Optional[int] = None,
        steps: Optional[int] = None,
        seed: int = -1,
        unet_path: Optional[str] = None,
        vae_path: Optional[str] = None,
    ) -> tuple[bytes, int, int, float]:
        t0 = time.monotonic()
        self._active_requests += 1
        self._last_used_at = t0
        try:
            async with self._lock:
                eff_unet = (unet_path or "").strip() or self.settings.resolved_unet_path()
                eff_vae = (vae_path or "").strip() or self.settings.resolved_vae_path()
                eff_cc = (color_correction or self.settings.color_correction or "lab").strip().lower()
                eff_tile = int(tile if tile is not None else self.settings.tile)
                eff_steps = max(1, int(steps if steps is not None else self.settings.steps))

                if not eff_unet or not Path(eff_unet).is_file():
                    raise UpscaleEngineError(f"找不到 SeedVR2 扩散模型文件：{eff_unet or '未配置'}")
                if not eff_vae or not Path(eff_vae).is_file():
                    raise UpscaleEngineError(f"找不到 SeedVR2 VAE 文件：{eff_vae or '未配置'}")

                need_load = (
                    not self.pipeline.is_loaded
                    or self._dirty
                    or self.pipeline.unet_path != str(eff_unet)
                    or self.pipeline.vae_path != str(eff_vae)
                )
                if need_load:
                    logger.info("Loading SeedVR2 weights (unet=%s, vae=%s)", eff_unet, eff_vae)
                    await asyncio.to_thread(self.pipeline.load, eff_unet, eff_vae, self.settings.device)
                    self._dirty = False

                try:
                    out_bytes, w, h = await asyncio.to_thread(
                        self.pipeline.upscale,
                        image_bytes,
                        int(target_long),
                        color_correction=eff_cc,
                        tile=eff_tile,
                        steps=eff_steps,
                        seed=int(seed),
                    )
                except Exception as exc:
                    raise UpscaleEngineError(f"SeedVR2 放大失败：{exc}") from exc

                self._last_used_at = time.monotonic()
                return out_bytes, w, h, round(self._last_used_at - t0, 2)
        finally:
            self._active_requests = max(0, self._active_requests - 1)
            self._last_used_at = time.monotonic()
