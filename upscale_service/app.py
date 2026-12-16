"""Standalone FastAPI app for local SeedVR2 image upscaling."""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import Response

from .config import UpscaleSettings, load_upscale_settings
from .engine import UpscaleEngineError, UpscaleEngineManager


def create_upscale_app(
    settings: Optional[UpscaleSettings] = None,
    engine: Optional[UpscaleEngineManager] = None,
) -> FastAPI:
    settings = settings or load_upscale_settings()
    mgr = engine or UpscaleEngineManager(settings)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        mgr.start_watchdog()
        yield
        await mgr.shutdown()

    app = FastAPI(title="Flow Canvas Upscale Service", lifespan=lifespan)
    app.state.settings = settings
    app.state.engine = mgr

    @app.get("/health")
    async def health():
        return {"ok": True, **mgr.status()}

    @app.post("/v1/models/unload")
    async def unload_models():
        return await mgr.unload()

    @app.post("/v1/config/reload")
    async def reload_config():
        new_settings = load_upscale_settings()
        app.state.settings = new_settings
        st = mgr.reload_settings(new_settings)
        return {"ok": True, **st}

    @app.post("/v1/upscale")
    async def upscale_image(
        image: UploadFile = File(...),
        target_long: int = Form(4096),
        color_correction: Optional[str] = Form(default=None),
        tile: Optional[int] = Form(default=None),
        steps: Optional[int] = Form(default=None),
        seed: int = Form(default=-1),
        unet_path: Optional[str] = Form(default=None),
        vae_path: Optional[str] = Form(default=None),
    ):
        raw = await image.read()
        if not raw:
            raise HTTPException(400, "空图片数据")
        try:
            out_bytes, w, h, elapsed = await mgr.upscale(
                raw,
                target_long=target_long,
                color_correction=color_correction,
                tile=tile,
                steps=steps,
                seed=seed,
                unet_path=unet_path,
                vae_path=vae_path,
            )
        except UpscaleEngineError as exc:
            raise HTTPException(400, str(exc))
        return Response(
            content=out_bytes,
            media_type="image/png",
            headers={
                "X-Upscale-Width": str(w),
                "X-Upscale-Height": str(h),
                "X-Upscale-Elapsed": str(elapsed),
            },
        )

    return app
