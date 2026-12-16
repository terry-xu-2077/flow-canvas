"""Tests for standalone upscale_service and flow-canvas upscale integration."""
from __future__ import annotations

import asyncio
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from server.app import create_app
from server.config import Settings, load_settings
from server.gateway import GatewayClient
from server.rules import resolve_size, upscale_backend, upscale_info, upscale_options
from server.upscale_client import UpscaleServiceClient
from upscale_service.app import create_upscale_app
from upscale_service.config import UpscaleSettings, load_upscale_settings
from upscale_service.engine import UpscaleEngineManager


def make_png_bytes(w: int = 128, h: int = 128, color=(80, 140, 200)) -> bytes:
    img = Image.new("RGB", (w, h), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class _FakePipeline:
    def __init__(self) -> None:
        self.is_loaded = False
        self.unet_path = ""
        self.vae_path = ""
        self.load_calls = 0
        self.unload_calls = 0
        self.upscale_calls = 0

    def load(self, unet_path: str, vae_path: str, device: str = "cuda:0") -> None:
        self.load_calls += 1
        self.unet_path = str(unet_path)
        self.vae_path = str(vae_path)
        self.is_loaded = True

    def unload(self) -> None:
        if self.is_loaded:
            self.unload_calls += 1
        self.is_loaded = False
        self.unet_path = ""
        self.vae_path = ""

    def upscale(self, image_bytes: bytes, target_long: int, **_kwargs) -> tuple[bytes, int, int]:
        self.upscale_calls += 1
        with Image.open(io.BytesIO(image_bytes)) as im:
            sw, sh = im.size
            scale = float(target_long) / max(sw, sh)
            nw, nh = max(2, round(sw * scale)), max(2, round(sh * scale))
            out = im.resize((nw, nh), Image.Resampling.BICUBIC)
            buf = io.BytesIO()
            out.save(buf, format="PNG")
            return buf.getvalue(), nw, nh


class _InProcessUpscaleClient(UpscaleServiceClient):
    """Test double delegating UpscaleServiceClient calls straight to an in-process FastAPI upscale app."""

    def __init__(self, up_app):
        super().__init__("http://upscale.local", auto_start=False)
        self._tc = TestClient(up_app)
        self._tc.__enter__()

    async def ensure_running(self) -> None:
        return None

    async def ping(self) -> dict:
        r = self._tc.get("/health")
        if r.status_code != 200:
            raise RuntimeError(r.text)
        return r.json()

    async def unload(self) -> dict:
        return self._tc.post("/v1/models/unload").json()

    async def reload_config(self) -> dict:
        return self._tc.post("/v1/config/reload").json()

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
        data = {
            "target_long": str(int(target_long)),
            "color_correction": color_correction,
            "tile": str(int(tile)),
            "steps": str(int(steps)),
            "seed": str(int(seed)),
        }
        if unet_path:
            data["unet_path"] = unet_path
        if vae_path:
            data["vae_path"] = vae_path
        r = self._tc.post("/v1/upscale", data=data, files={"image": ("in.png", image_bytes, "image/png")})
        if r.status_code != 200:
            self._raise_http(r, "本地放大失败")
        return r.content

    async def close(self) -> None:
        self._tc.__exit__(None, None, None)
        await super().close()


class UpscaleServiceTests(unittest.TestCase):
    def test_config_loading_and_rules_routing(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            root = Path(td)
            unet = root / "seedvr2_test.safetensors"
            vae = root / "vae_test.safetensors"
            unet.write_bytes(b"U")
            vae.write_bytes(b"V")
            cfg = root / "config.json"
            cfg.write_text(json.dumps({
                "upscale_service": {
                    "url": "http://127.0.0.1:8899",
                    "idle_unload_minutes": 30,
                    "seedvr2": {"unet_path": str(unet), "vae_path": str(vae), "color_correction": "wavelet", "tile": 640},
                },
                "resolutions": {
                    "1K": {"route": "flow"},
                    "2K": {"route": "flow"},
                    "4K": {"route": "upscale", "engine": "seedvr2"},
                    "6K": {"route": "upscale", "engine": "seedvr2"},
                },
            }), encoding="utf-8")

            old_env = os.environ.get("FLOW_CANVAS_CONFIG")
            os.environ["FLOW_CANVAS_CONFIG"] = str(cfg)
            try:
                fc_s = load_settings(cfg)
                self.assertEqual(fc_s.upscale_url, "http://127.0.0.1:8899")
                self.assertEqual(fc_s.upscale_idle_unload_minutes, 30.0)
                self.assertEqual(fc_s.comfy_url, "")
                self.assertEqual(resolve_size(fc_s, ["1K", "2K"], "4K"), ("2K", 4096, "seedvr2"))
                self.assertEqual(resolve_size(fc_s, ["1K", "2K"], "6K"), ("2K", 6144, "seedvr2"))
                self.assertEqual(upscale_backend(fc_s, "4K", "seedvr2"), "upscale")
                self.assertEqual(upscale_info(fc_s), {
                    "enabled": True,
                    "options": [
                        {"size": "4K", "target": 4096, "engine": "seedvr2"},
                        {"size": "6K", "target": 6144, "engine": "seedvr2"},
                    ],
                })
                # Keep keys exact (size, target, engine) for test_comfy.py compatibility
                for opt in upscale_options(fc_s):
                    self.assertEqual(set(opt.keys()), {"size", "target", "engine"})

                up_s = load_upscale_settings(root / "no_local.json")
                self.assertEqual(up_s.port, 8899)
                self.assertEqual(up_s.idle_unload_seconds, 1800)
                self.assertEqual(up_s.unet_path, str(unet))
                self.assertEqual(up_s.vae_path, str(vae))
                self.assertEqual(up_s.color_correction, "wavelet")
                self.assertEqual(up_s.tile, 640)
            finally:
                if old_env is None:
                    os.environ.pop("FLOW_CANVAS_CONFIG", None)
                else:
                    os.environ["FLOW_CANVAS_CONFIG"] = old_env

    def test_idle_auto_unload_and_manual_unload(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            root = Path(td)
            unet = root / "u.safetensors"
            vae = root / "v.safetensors"
            unet.write_bytes(b"U")
            vae.write_bytes(b"V")

            pipe = _FakePipeline()
            up_s = UpscaleSettings(
                idle_unload_seconds=1,
                unet_path=str(unet),
                vae_path=str(vae),
            )
            mgr = UpscaleEngineManager(up_s, pipeline=pipe)
            mgr._watchdog_interval = 0.05

            async def run_lifecycle():
                mgr.start_watchdog()
                try:
                    out, w, h, _ = await mgr.upscale(make_png_bytes(64, 64), 256)
                    self.assertEqual((w, h), (256, 256))
                    self.assertGreater(len(out), 10)
                    self.assertTrue(pipe.is_loaded)
                    self.assertEqual(pipe.load_calls, 1)

                    # Force idle threshold elapsed cleanly without waiting 1s wall-clock
                    mgr._last_used_at = time.monotonic() - 2.0
                    for _ in range(30):
                        if not pipe.is_loaded:
                            break
                        await asyncio.sleep(0.05)
                    self.assertFalse(pipe.is_loaded)
                    self.assertEqual(pipe.unload_calls, 1)

                    # Reload on next request, then test explicit unload()
                    await mgr.upscale(make_png_bytes(64, 64), 256)
                    self.assertEqual(pipe.load_calls, 2)
                    self.assertTrue(pipe.is_loaded)
                    res = await mgr.unload()
                    self.assertTrue(res["ok"])
                    self.assertTrue(res["was_loaded"])
                    self.assertFalse(pipe.is_loaded)
                finally:
                    await mgr.shutdown()

            asyncio.run(run_lifecycle())

    def test_flow_canvas_upscale_endpoint_uses_standalone_service(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            root = Path(td)
            unet = root / "seedvr2_7b_int8_convrot.safetensors"
            vae = root / "seedvr2_ema_vae_fp16.safetensors"
            unet.write_bytes(b"U")
            vae.write_bytes(b"V")

            pipe = _FakePipeline()
            up_s = UpscaleSettings(unet_path=str(unet), vae_path=str(vae), idle_unload_seconds=1800)
            mgr = UpscaleEngineManager(up_s, pipeline=pipe)
            up_app = create_upscale_app(up_s, engine=mgr)
            up_client = _InProcessUpscaleClient(up_app)

            fc_s = Settings(
                data_dir=root / "fc_data",
                gateway_url="",
                comfy_url="",
                upscale_url="http://upscale.local",
                upscale_seedvr2={"unet_path": str(unet), "vae_path": str(vae), "color_correction": "lab", "tile": 512},
                resolutions={
                    "1K": {"route": "flow"},
                    "2K": {"route": "flow"},
                    "4K": {"route": "upscale", "engine": "seedvr2"},
                    "6K": {"route": "upscale", "engine": "seedvr2"},
                },
            )
            app = create_app(fc_s, GatewayClient("", ""), upscale=up_client)

            with TestClient(app) as client:
                uid = client.post("/api/users", json={"name": "放大测试"}).json()["id"]
                client.headers["X-User"] = uid
                board = client.post("/api/boards", json={"name": "放大画板"}).json()

                # Upload 512x512 asset
                up_resp = client.post("/api/assets", content=make_png_bytes(512, 512), headers={"Content-Type": "image/png"})
                self.assertEqual(up_resp.status_code, 200, up_resp.text)
                asset_id = up_resp.json()["id"]

                # Trigger standalone 4K upscale without ComfyUI
                jres = client.post("/api/upscale", json={"asset": asset_id, "board": board["id"], "size": "4K"})
                self.assertEqual(jres.status_code, 200, jres.text)
                job_id = jres.json()["jobs"][0]

                deadline = time.time() + 10
                done_job = None
                while time.time() < deadline:
                    polled = client.get("/api/jobs", params={"ids": job_id}).json()["jobs"]
                    if polled and polled[0]["status"] == "done":
                        done_job = polled[0]
                        break
                    time.sleep(0.05)
                self.assertIsNotNone(done_job)
                out_bytes = client.get(f"/api/assets/{done_job['result_asset']}").content
                with Image.open(io.BytesIO(out_bytes)) as out_im:
                    self.assertEqual(out_im.size, (4096, 4096))
                self.assertEqual(pipe.upscale_calls, 1)

    def test_flow_4k_two_stage_gateway_then_standalone_upscale(self):
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import httpx
        from fake_gateway import FakeGateway, GATEWAY

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            root = Path(td)
            unet = root / "u.safetensors"
            vae = root / "v.safetensors"
            unet.write_bytes(b"U")
            vae.write_bytes(b"V")

            pipe = _FakePipeline()
            up_s = UpscaleSettings(unet_path=str(unet), vae_path=str(vae))
            mgr = UpscaleEngineManager(up_s, pipeline=pipe)
            up_app = create_upscale_app(up_s, engine=mgr)
            up_client = _InProcessUpscaleClient(up_app)

            fake_gw = FakeGateway()
            fc_s = Settings(
                data_dir=root / "fc_data",
                gateway_url=GATEWAY,
                comfy_url="",
                upscale_url="http://upscale.local",
                resolutions={
                    "1K": {"route": "flow"},
                    "2K": {"route": "flow"},
                    "4K": {"route": "upscale", "engine": "seedvr2"},
                    "6K": {"route": "upscale", "engine": "seedvr2"},
                },
            )
            app = create_app(
                fc_s,
                GatewayClient(GATEWAY, "", transport=httpx.MockTransport(fake_gw.handle)),
                upscale=up_client,
            )
            app.state.runner.poll_interval = 0.05

            with TestClient(app) as client:
                uid = client.post("/api/users", json={"name": "两段测试"}).json()["id"]
                client.headers["X-User"] = uid
                board = client.post("/api/boards", json={"name": "4K画板"}).json()
                jres = client.post("/api/jobs", json={
                    "board": board["id"],
                    "model": "flow:Nano Banana 2.1",
                    "size": "4K",
                    "ratio": "16:9",
                    "prompt": "sunlit mountain lake",
                    "count": 1,
                })
                self.assertEqual(jres.status_code, 200, jres.text)
                job_id = jres.json()["jobs"][0]

                deadline = time.time() + 10
                done_job = None
                while time.time() < deadline:
                    polled = client.get("/api/jobs", params={"ids": job_id}).json()["jobs"]
                    if polled and polled[0]["status"] == "done":
                        done_job = polled[0]
                        break
                    time.sleep(0.05)
                self.assertIsNotNone(done_job)
                self.assertEqual(fake_gw.submitted[0]["resolution"], "2K")
                self.assertEqual(pipe.upscale_calls, 1)
                out_bytes = client.get(f"/api/assets/{done_job['result_asset']}").content
                with Image.open(io.BytesIO(out_bytes)) as out_im:
                    self.assertEqual(out_im.size, (4096, 3072))


if __name__ == "__main__":
    unittest.main()
