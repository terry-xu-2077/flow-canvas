"""Standalone FastAPI app for local TTS generation and studio voiceover editing."""
from __future__ import annotations

import base64
import json
from contextlib import asynccontextmanager
from typing import Any, Optional
from urllib.parse import quote, unquote

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from .config import AudioSettings, load_audio_settings
from .editor_dsp import EditorDSP
from .engine import EngineError, EngineManager


class TTSGenerateBody(BaseModel):
    model: str
    text: str = Field(default="", max_length=50000)
    voice_desc: str = Field(default="", max_length=10000)
    seed: int = -1
    options: dict[str, Any] = Field(default_factory=dict)


def create_audio_app(settings: Optional[AudioSettings] = None) -> FastAPI:
    settings = settings or load_audio_settings()
    engine = EngineManager(settings)
    dsp = EditorDSP(settings.workspace_dir, settings.ffmpeg_path)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        engine.start_watchdog()
        yield
        await engine.shutdown()

    app = FastAPI(title="Flow Canvas Audio Service", lifespan=lifespan)
    app.state.settings = settings
    app.state.engine = engine
    app.state.dsp = dsp

    @app.get("/health")
    async def health():
        st = await engine.status()
        installed = [m["key"] for m in engine.list_models() if m["installed"]]
        return {
            "ok": True,
            **st,
            "models_installed": installed,
            "ffmpeg": dsp.ff.to_dict(),
        }

    @app.get("/v1/models")
    async def list_models():
        models = [
            {
                "key": m["key"],
                "name": m["name"],
                "family": m["family"],
                "precision": m["precision"],
                "installed": m["installed"],
                "defaults": m["defaults"],
                "params_schema": m["params_schema"],
            }
            for m in engine.list_models()
        ]
        return {"models": models, "ffmpeg": dsp.ff.to_dict()}

    @app.post("/v1/models/unload")
    async def unload_models():
        return await engine.unload()

    @app.post("/v1/config/reload")
    async def reload_config():
        new_settings = load_audio_settings()
        old = engine.settings
        changed = (
            str(new_settings.models_dir) != str(old.models_dir)
            or new_settings.idle_unload_ms != old.idle_unload_ms
        )
        engine.settings = new_settings
        app.state.settings = new_settings
        if changed:
            await engine.unload()
        st = await engine.status()
        return {"ok": True, **st}

    @app.post("/v1/tts/generate")
    async def tts_generate(body: TTSGenerateBody, format: str = "wav"):
        try:
            wav_bytes, meta = await engine.generate(
                model_id=body.model,
                text=body.text,
                voice_desc=body.voice_desc,
                seed=body.seed,
                options=body.options,
            )
        except EngineError as exc:
            raise HTTPException(400, str(exc))
        if format == "json":
            return {
                **meta,
                "audio_b64": base64.b64encode(wav_bytes).decode("ascii"),
            }
        headers = {
            "X-Audio-Seed": str(meta["seed"]),
            "X-Audio-Duration": str(meta["duration"]),
            "X-Audio-Sample-Rate": str(meta["sample_rate"]),
            "X-Audio-Channels": str(meta["channels"]),
            "X-Audio-Model": meta["model"],
            "X-Audio-Model-Name": quote(str(meta["model_name"])),
        }
        return Response(content=wav_bytes, media_type="audio/wav", headers=headers)

    @app.post("/v1/tts/stream")
    async def tts_stream(body: TTSGenerateBody):
        async def event_iter():
            try:
                async for ev in engine.stream_generate(
                    model_id=body.model,
                    text=body.text,
                    voice_desc=body.voice_desc,
                    seed=body.seed,
                    options=body.options,
                ):
                    yield f"event: {ev['event']}\ndata: {json.dumps(ev['data'], ensure_ascii=False)}\n\n"
            except EngineError as exc:
                yield f"event: error\ndata: {json.dumps({'error': str(exc)}, ensure_ascii=False)}\n\n"

        return StreamingResponse(
            event_iter(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/v1/edit/session")
    async def edit_create_session(request: Request, x_file_name: Optional[str] = Header(default=None)):
        raw = await request.body()
        fname = unquote((x_file_name or "audio.wav").strip()) or "audio.wav"
        try:
            return await dsp.create_session(raw, fname)
        except Exception as exc:
            raise HTTPException(400, str(exc))

    @app.post("/v1/edit/probe")
    async def edit_probe(request: Request, x_file_name: Optional[str] = Header(default=None)):
        raw = await request.body()
        fname = unquote((x_file_name or "audio.wav").strip()) or "audio.wav"
        try:
            info = await dsp.create_session(raw, fname)
            return {
                "duration": info["duration"],
                "sampleRate": info["sampleRate"],
                "channels": info["channels"],
                "codec": info["originalCodec"],
            }
        except Exception as exc:
            raise HTTPException(400, str(exc))

    @app.post("/v1/edit/render")
    async def edit_render(body: dict[str, Any]):
        try:
            return await dsp.render(body)
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc))
        except Exception as exc:
            raise HTTPException(500, str(exc))

    @app.get("/v1/edit/audio/{file_id}/{file_name}")
    async def edit_audio_file(file_id: str, file_name: str, download: int = 0, name: Optional[str] = None):
        target = dsp.resolve_audio_file(file_id, file_name)
        if not target:
            raise HTTPException(404, "音频文件不存在")
        mime = "audio/flac" if target.suffix.lower() == ".flac" else "audio/wav"
        headers = {"Cache-Control": "no-store"}
        if download == 1:
            dl_name = quote((name or file_name).strip() or file_name)
            headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{dl_name}"
        return FileResponse(target, media_type=mime, headers=headers)

    @app.exception_handler(HTTPException)
    async def http_error(_request: Request, exc: HTTPException):
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code)

    return app
