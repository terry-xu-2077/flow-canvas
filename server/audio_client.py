"""HTTP client and lazy subprocess launcher for the standalone audio_service."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, AsyncIterator, Optional
from urllib.parse import urlparse

import httpx

from .config import ROOT
from .errors import GenError


class AudioServiceClient:
    """Talks to the standalone audio_service over HTTP and launches it lazily when local."""

    def __init__(self, base_url: str, *, auto_start: bool = True, timeout: float = 600.0):
        self.base_url = (base_url or "").strip().rstrip("/")
        self.auto_start = auto_start
        self.timeout = timeout
        self._client = httpx.AsyncClient(
            base_url=self.base_url or "http://127.0.0.1:8875",
            timeout=httpx.Timeout(connect=5.0, read=timeout, write=60.0, pool=10.0),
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
        port = parsed.port or 8875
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
            raise GenError("没有配置音频服务地址（audio_service.url）")
        if await self._is_healthy():
            return
        if not self.auto_start or not self._is_local():
            raise GenError(f"音频服务未响应（{self.base_url}），请先启动 audio_service")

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
                self._log_handle = open(logs_dir / "audio_service.log", "ab")
                kwargs: dict[str, Any] = {
                    "cwd": str(ROOT),
                    "stdout": self._log_handle,
                    "stderr": subprocess.STDOUT,
                }
                if os.name == "nt":
                    kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
                self._proc = subprocess.Popen(
                    [sys.executable, "-m", "audio_service.main", "--host", host, "--port", str(port)],
                    **kwargs,
                )

            deadline = time.monotonic() + 25.0
            while time.monotonic() < deadline:
                if self._proc is not None and self._proc.poll() is not None:
                    raise GenError(f"音频服务启动失败（退出码 {self._proc.returncode}），详见 logs/audio_service.log")
                if await self._is_healthy():
                    return
                await asyncio.sleep(0.25)
            raise GenError("音频服务启动超时（25s）")

    def _raise_http(self, r: httpx.Response, prefix: str) -> None:
        detail = r.text.strip()
        try:
            detail = r.json().get("error") or detail
        except Exception:
            pass
        raise GenError(f"{prefix}：{detail[:300] or f'HTTP {r.status_code}'}")

    async def health(self) -> dict[str, Any]:
        await self.ensure_running()
        r = await self._client.get("/health", timeout=5.0)
        if r.status_code != 200:
            self._raise_http(r, "音频服务状态异常")
        return r.json()

    async def unload(self) -> dict[str, Any]:
        if not await self._is_healthy():
            return {"ok": True, "unloaded": False}
        r = await self._client.post("/v1/models/unload", timeout=15.0)
        if r.status_code != 200:
            self._raise_http(r, "卸载音频模型失败")
        return r.json()

    async def reload_config(self) -> dict[str, Any]:
        if not await self._is_healthy():
            return {"ok": True, "reloaded": False}
        r = await self._client.post("/v1/config/reload", timeout=10.0)
        if r.status_code != 200:
            self._raise_http(r, "重载音频配置失败")
        return r.json()

    async def models(self) -> dict[str, Any]:
        await self.ensure_running()
        r = await self._client.get("/v1/models", timeout=10.0)
        if r.status_code != 200:
            self._raise_http(r, "读取音频模型失败")
        return r.json()

    async def generate(self, payload: dict[str, Any]) -> tuple[bytes, dict[str, Any]]:
        await self.ensure_running()
        try:
            r = await self._client.post("/v1/tts/generate", json=payload)
        except httpx.HTTPError as exc:
            raise GenError(f"音频生成请求失败：{exc}") from exc
        if r.status_code != 200:
            self._raise_http(r, "音频生成失败")
        from urllib.parse import unquote

        meta = {
            "seed": int(r.headers.get("X-Audio-Seed") or -1),
            "duration": float(r.headers.get("X-Audio-Duration") or 0.0),
            "sample_rate": int(r.headers.get("X-Audio-Sample-Rate") or 24000),
            "channels": int(r.headers.get("X-Audio-Channels") or 1),
            "model": r.headers.get("X-Audio-Model") or payload.get("model") or "",
            "model_name": unquote(r.headers.get("X-Audio-Model-Name") or ""),
        }
        return r.content, meta

    async def stream_generate(self, payload: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        await self.ensure_running()
        try:
            async with self._client.stream("POST", "/v1/tts/stream", json=payload) as resp:
                if resp.status_code != 200:
                    text = (await resp.aread()).decode("utf-8", errors="replace")
                    raise GenError(f"流式音频生成失败：{text[:300]}")
                cur_event = ""
                data_lines: list[str] = []
                async for line in resp.aiter_lines():
                    if line == "":
                        if data_lines:
                            raw_data = "\n".join(data_lines)
                            data_lines.clear()
                            try:
                                parsed = json.loads(raw_data)
                            except Exception:
                                parsed = {"raw": raw_data}
                            yield {"event": cur_event or "message", "data": parsed}
                        cur_event = ""
                        continue
                    if line.startswith("event:"):
                        cur_event = line[6:].strip()
                    elif line.startswith("data:"):
                        data_lines.append(line[5:].strip())
        except httpx.HTTPError as exc:
            raise GenError(f"流式音频请求失败：{exc}") from exc

    async def edit_create_session(self, raw_bytes: bytes, file_name: str) -> dict[str, Any]:
        await self.ensure_running()
        from urllib.parse import quote

        try:
            r = await self._client.post(
                "/v1/edit/session",
                content=raw_bytes,
                headers={"X-File-Name": quote(file_name)},
                timeout=60.0,
            )
        except httpx.HTTPError as exc:
            raise GenError(f"打开音频编辑器失败：{exc}") from exc
        if r.status_code != 200:
            self._raise_http(r, "打开音频编辑器失败")
        return r.json()

    async def edit_probe(self, raw_bytes: bytes, file_name: str) -> dict[str, Any]:
        await self.ensure_running()
        from urllib.parse import quote

        r = await self._client.post(
            "/v1/edit/probe",
            content=raw_bytes,
            headers={"X-File-Name": quote(file_name)},
            timeout=30.0,
        )
        if r.status_code != 200:
            self._raise_http(r, "探测音频失败")
        return r.json()

    async def edit_render(self, payload: dict[str, Any]) -> dict[str, Any]:
        await self.ensure_running()
        try:
            r = await self._client.post("/v1/edit/render", json=payload, timeout=180.0)
        except httpx.HTTPError as exc:
            raise GenError(f"音频渲染失败：{exc}") from exc
        if r.status_code != 200:
            self._raise_http(r, "音频渲染失败")
        return r.json()

    async def edit_fetch_audio(
        self, file_id: str, file_name: str, *, range_header: Optional[str] = None
    ) -> httpx.Response:
        await self.ensure_running()
        headers = {"Range": range_header} if range_header else {}
        r = await self._client.get(f"/v1/edit/audio/{file_id}/{file_name}", headers=headers, timeout=60.0)
        if r.status_code not in (200, 206):
            self._raise_http(r, "读取编辑音频失败")
        return r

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
