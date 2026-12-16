"""HTTP client and lazy subprocess launcher for the standalone upscale_service."""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from typing import Any, Optional
from urllib.parse import urlparse

import httpx

from .comfy import ComfyError
from .config import ROOT


class UpscaleServiceClient:
    """Talks to the standalone SeedVR2 upscale_service over HTTP and launches it lazily when local."""

    def __init__(self, base_url: str, *, auto_start: bool = True, timeout: float = 1800.0):
        self.base_url = (base_url or "").strip().rstrip("/")
        self.auto_start = auto_start
        self.timeout = timeout
        self._client = httpx.AsyncClient(
            base_url=self.base_url or "http://127.0.0.1:8876",
            timeout=httpx.Timeout(connect=5.0, read=timeout, write=120.0, pool=10.0),
            trust_env=False,
        )
        self._start_lock = asyncio.Lock()
        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._log_handle = None

    @property
    def enabled(self) -> bool:
        return bool(self.base_url)

    def _is_local(self) -> bool:
        parsed = urlparse(self.base_url)
        return (parsed.hostname or "").lower() in ("127.0.0.1", "localhost", "::1")

    def _host_port(self) -> tuple[str, int]:
        parsed = urlparse(self.base_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 8876
        return host, port

    async def _is_healthy(self) -> bool:
        if not self.enabled:
            return False
        try:
            r = await self._client.get("/health", timeout=2.0)
            return r.status_code == 200
        except Exception:
            return False

    async def ensure_running(self) -> None:
        if not self.enabled:
            raise ComfyError("没有配置本地放大服务地址（upscale_service.url）")
        if await self._is_healthy():
            return
        if not self.auto_start or not self._is_local():
            raise ComfyError(f"本地放大服务未响应（{self.base_url}），请先启动 upscale_service")

        async with self._start_lock:
            if await self._is_healthy():
                return
            if self._proc is not None and self._proc.poll() is not None:
                self._proc = None
                if self._log_handle is not None:
                    try:
                        self._log_handle.close()
                    except Exception:
                        pass
                    self._log_handle = None

            if self._proc is None:
                host, port = self._host_port()
                logs_dir = ROOT / "logs"
                logs_dir.mkdir(parents=True, exist_ok=True)
                self._log_handle = open(logs_dir / "upscale_service.log", "ab")
                kwargs: dict[str, Any] = {
                    "cwd": str(ROOT),
                    "stdout": self._log_handle,
                    "stderr": subprocess.STDOUT,
                }
                if os.name == "nt":
                    kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
                self._proc = subprocess.Popen(
                    [sys.executable, "-m", "upscale_service.main", "--host", host, "--port", str(port)],
                    **kwargs,
                )

            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                if self._proc is not None and self._proc.poll() is not None:
                    raise ComfyError(f"放大服务启动失败（退出码 {self._proc.returncode}），详见 logs/upscale_service.log")
                if await self._is_healthy():
                    return
                await asyncio.sleep(0.25)
            raise ComfyError("放大服务启动超时（30s）")

    def _raise_http(self, r: httpx.Response, prefix: str) -> None:
        detail = r.text.strip()
        try:
            detail = r.json().get("detail") or r.json().get("error") or detail
        except Exception:
            pass
        raise ComfyError(f"{prefix}：{detail[:300] or f'HTTP {r.status_code}'}")

    async def ping(self) -> dict[str, Any]:
        await self.ensure_running()
        r = await self._client.get("/health", timeout=5.0)
        if r.status_code != 200:
            self._raise_http(r, "放大服务状态异常")
        return r.json()

    async def unload(self) -> dict[str, Any]:
        if not await self._is_healthy():
            return {"ok": True, "loaded": False}
        r = await self._client.post("/v1/models/unload", timeout=15.0)
        if r.status_code != 200:
            self._raise_http(r, "卸载放大模型失败")
        return r.json()

    async def reload_config(self) -> dict[str, Any]:
        if not await self._is_healthy():
            return {"ok": True, "reloaded": False}
        r = await self._client.post("/v1/config/reload", timeout=10.0)
        if r.status_code != 200:
            self._raise_http(r, "重载放大配置失败")
        return r.json()

    async def upscale(
        self,
        image_bytes: bytes,
        target_long: int,
        *,
        color_correction: str = "lab",
        tile: int = 512,
        steps: int = 1,
        seed: int = -1,
        unet_path: str = "",
        vae_path: str = "",
    ) -> bytes:
        await self.ensure_running()
        data: dict[str, str] = {
            "target_long": str(int(target_long)),
            "color_correction": str(color_correction or "lab"),
            "tile": str(int(tile)),
            "steps": str(int(steps)),
            "seed": str(int(seed)),
        }
        if unet_path:
            data["unet_path"] = unet_path
        if vae_path:
            data["vae_path"] = vae_path
        try:
            r = await self._client.post(
                "/v1/upscale",
                data=data,
                files={"image": ("input.png", image_bytes, "image/png")},
                timeout=httpx.Timeout(connect=10.0, read=self.timeout, write=120.0, pool=10.0),
            )
        except httpx.HTTPError as exc:
            raise ComfyError(f"放大请求失败（{self.base_url}）：{type(exc).__name__}: {exc}") from exc
        if r.status_code != 200:
            self._raise_http(r, "本地 SeedVR2 放大失败")
        return r.content

    async def close(self) -> None:
        if not self._client.is_closed:
            await self._client.aclose()
        if self._proc is not None and self._proc.poll() is None:
            try:
                self._proc.terminate()
                await asyncio.to_thread(self._proc.wait, 5)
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
