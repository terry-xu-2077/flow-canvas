"""Background generation jobs: each job is one task on the aggregation API (plus a ComfyUI enlarge step for big Flow sizes)."""
from __future__ import annotations

import asyncio
import base64
import io
import json
import statistics
import time
import uuid
import weakref
from contextlib import asynccontextmanager
from typing import Callable, Optional

from PIL import Image

from .assets import FLOW_FILE_MIME, AssetError, asset_path, gateway_reference_bytes, save_audio_bytes, save_flow_file, save_image_bytes, save_video_bytes
from .audio_client import AudioServiceClient
from .comfy import ComfyClient, ComfyError
from .comfy_workflows import UPSCALERS
from .config import SIZE_ORDER, SIZE_TARGET, Settings
from .db import Store
from .errors import GenError
from .gateway import GatewayClient
from .rules import upscale_backend
from .upscale_client import UpscaleServiceClient

FINAL = {"done", "failed", "cancelled"}
GATEWAY_REFERENCE_VERSION = "optimized-v1:"
FLOW_IMAGE_TOOLS = {
    "gemini-flow-svg": "svg",
    "gemini-flow-layers": "layers",
    "gemini-flow-segments": "segments",
    "flow-image-upsample": "upsample",
}


def job_percent(job: dict, now: float) -> int:
    """Progress guess for a running job: elapsed time against how long the Flow step and the ComfyUI enlarge step took
    for earlier jobs (the real step times are not reported by either service)."""
    ex = job.get("extra") or {}
    if ex.get("audio"):
        return 0
    if job.get("status") != "running" or not job.get("started") or (ex.get("cloud") and ex["cloud"].get("provider") != "flow"):
        return 0   # aggregation-API jobs report their own progress text (Flow jobs keep the timed two-step estimate)
    est_f, est_u = float(ex.get("est_flow") or 45), float(ex.get("est_up") or 90)

    def frac(elapsed: float, est: float) -> float:
        return min(0.97, max(0.0, elapsed / est))

    if ex.get("standalone"):
        return int(frac(now - ex["up_start"], est_u) * 99) if ex.get("up_start") else 0
    if not ex.get("upscale_to"):
        return int(frac(now - job["started"], est_f) * 99)
    w1 = est_f / (est_f + est_u) * 100
    if "flow_done" not in ex:
        return int(frac(now - job["started"], est_f) * w1)
    if not ex.get("up_start"):
        return int(w1)
    return min(99, int(w1 + frac(now - ex["up_start"], est_u) * (100 - w1)))


class JobRunner:
    def __init__(
        self,
        settings: Settings,
        store: Store,
        gateway: GatewayClient,
        audio: Optional[AudioServiceClient] = None,
        upscale: Optional[UpscaleServiceClient] = None,
        on_job_finish: Optional[Callable[[str], None]] = None,
    ):
        self.settings = settings
        self.store = store
        self.gateway = gateway
        self.audio = audio
        self._upscale_client = upscale
        self.on_job_finish = on_job_finish
        self.poll_interval = 3.0   # seconds between status checks of a gateway task
        self._user_sems: dict[str, asyncio.Semaphore] = {}   # per-user gate for Flow images
        self._tasks: dict[str, asyncio.Task] = {}
        self._comfy_sem = asyncio.Semaphore(1)   # one GPU job at a time
        self._audio_sem = asyncio.Semaphore(1)
        self._audio_streams: dict[str, dict] = {}
        self._reference_encode_sem = asyncio.Semaphore(2)
        self._comfy: Optional[ComfyClient] = None
        self._closing = False   # set while the service shuts down: running jobs are left to be resumed on the next start
        self._upload_locks: "weakref.WeakValueDictionary[str, asyncio.Lock]" = weakref.WeakValueDictionary()

    def _upload_lock(self, asset_id: str) -> asyncio.Lock:
        lock = self._upload_locks.get(asset_id)
        if lock is None:
            lock = asyncio.Lock()
            self._upload_locks[asset_id] = lock
        return lock

    def resume_unfinished(self) -> tuple[int, int]:
        """After a restart: jobs whose gateway task was already submitted keep polling it (the platform kept working and
        may have finished); the others never reached the gateway and are marked failed. Returns (resumed, failed)."""
        resumed = failed = 0
        for job in self.store.unfinished_jobs():
            if (job["extra"].get("cloud") or {}).get("provider") and job["extra"].get("cloud_task"):
                task = asyncio.create_task(self._run(job["id"]))
                self._tasks[job["id"]] = task
                task.add_done_callback(lambda _t, j=job["id"]: self._tasks.pop(j, None))
                resumed += 1
            else:
                self.store.update_job(job["id"], status="failed", error="服务重启，任务已中断", finished=time.time())
                failed += 1
        return resumed, failed

    def _user_sem(self, user: str) -> asyncio.Semaphore:
        sem = self._user_sems.get(user)
        if sem is None:
            sem = self._user_sems[user] = asyncio.Semaphore(max(1, self.settings.user_concurrency))
        return sem

    def _estimates(self, target: Optional[int]) -> tuple[float, float]:
        """Typical seconds of the Flow step and of the enlarge step to `target`, from the latest finished jobs."""
        flow: list[float] = []
        up: list[float] = []
        for r in self.store.recent_done(80):
            m = r.get("model") or ""
            if m.startswith("gpt:") or (m.startswith("cloud:") and not m.startswith("cloud:flow:")):
                continue   # ChatGPT pictures take a different time; they would skew the Flow estimate
            ex = json.loads(r["extra"] or "{}")
            if "t_flow" in ex:
                flow.append(float(ex["t_flow"]))
            elif not ex.get("upscale_to") and not ex.get("standalone") and r["finished"] and r["started"]:
                flow.append(r["finished"] - r["started"])
            if ex.get("t_up") and ex.get("upscale_to") == target:
                up.append(float(ex["t_up"]))
        med = lambda xs, d: statistics.median(xs[:20]) if xs else d
        return med(flow, 45.0), med(up, 90.0)

    def comfy_client(self) -> ComfyClient:
        if not self.settings.comfy_url:
            raise ComfyError("没有配置 ComfyUI，请在服务器控制台的设置里填写地址")
        if self._comfy is None or self._comfy.base != self.settings.comfy_url:
            self._comfy = ComfyClient(self.settings.comfy_url)
        return self._comfy

    def upscale_client(self) -> UpscaleServiceClient:
        if not self.settings.upscale_url:
            raise ComfyError("没有配置本地放大服务，请在控制台「子服务」页配置")
        if self._upscale_client is None or self._upscale_client.base_url != self.settings.upscale_url:
            self._upscale_client = UpscaleServiceClient(
                self.settings.upscale_url,
                auto_start=self.settings.upscale_auto_start,
                timeout=self.settings.upscale_timeout,
            )
        return self._upscale_client

    def submit(self, *, user: str, board: Optional[str], node: Optional[str], model: str,
               prompt: str, refs: list[str], count: int = 1, extra: Optional[dict] = None) -> list[str]:
        ids = []
        for _ in range(max(1, min(int(count), 8))):
            job_id = uuid.uuid4().hex[:16]
            self.store.create_job({"id": job_id, "user": user, "board": board, "node": node,
                                   "model": model, "prompt": prompt, "refs": refs, "extra": extra or {}})
            task = asyncio.create_task(self._run(job_id))
            self._tasks[job_id] = task
            task.add_done_callback(lambda _t, j=job_id: self._tasks.pop(j, None))
            ids.append(job_id)
        return ids

    def cancel(self, job_id: str) -> bool:
        task = self._tasks.get(job_id)
        if task and not task.done():
            task.cancel()
            return True
        return False

    async def shutdown(self) -> None:
        self._closing = True
        for task in list(self._tasks.values()):
            task.cancel()
        await asyncio.gather(*self._tasks.values(), return_exceptions=True)

    async def _progress(self, job_id: str, text: str) -> None:
        self.store.update_job(job_id, progress=text[:200])

    @asynccontextmanager
    async def _user_gate(self, job: dict):
        """Each user may have `user_concurrency` generations running at once, whatever model they use (image or video, any source);
        the rest wait here. Stand-alone enlarges of an existing picture are not generations and never wait."""
        if job["extra"].get("standalone"):
            yield
            return
        async with self._user_sem(job["user"]):
            yield

    async def _run(self, job_id: str) -> None:
        job = self.store.get_job(job_id)
        if not job:
            return
        try:
            async with self._user_gate(job):
                self.store.update_job(job_id, status="running", started=time.time(), progress="准备中…")
                est_f, est_u = self._estimates(job["extra"].get("upscale_to"))
                job["extra"].update(est_flow=est_f, est_up=est_u)
                self.store.merge_extra(job_id, {"est_flow": est_f, "est_up": est_u})
                limit = self.settings.gateway_timeout + (max(self.settings.comfy_timeout, self.settings.upscale_timeout) if job["extra"].get("upscale_to") else 0)
                await asyncio.wait_for(self._execute(job), timeout=limit)
        except asyncio.CancelledError:
            if not self._closing:   # a service shutdown leaves the job as it is, so the next start can pick it up again
                self.store.update_job(job_id, status="cancelled", finished=time.time(), progress="已取消")
            raise
        except asyncio.TimeoutError:
            self.store.update_job(job_id, status="failed", finished=time.time(), error="生成超时")
        except (GenError, AssetError, ComfyError) as exc:
            self.store.update_job(job_id, status="failed", finished=time.time(), error=str(exc)[:400])
        except Exception as exc:  # keep one bad job from killing the runner
            self.store.update_job(job_id, status="failed", finished=time.time(),
                                  error=f"{type(exc).__name__}: {exc}"[:400])
        finally:
            if not self._closing and self.on_job_finish is not None:
                try:
                    self.on_job_finish(job_id)
                except Exception:
                    pass

    async def _upscale(self, job: dict, data: bytes, strict: bool) -> bytes:
        """Enlarge image bytes via local upscale_service (SeedVR2) or ComfyUI so the long edge reaches job.extra.upscale_to."""
        job_id, target = job["id"], int(job["extra"]["upscale_to"])
        with Image.open(io.BytesIO(data)) as im:
            w, h = im.size
        if max(w, h) >= target * 0.98:
            if strict:
                raise ComfyError(f"这张图已经有 {max(w, h)} 像素，不需要放大到 {target}")
            return data
        name = job["extra"].get("engine") or self.settings.comfy_engine
        size = job["extra"].get("size") or next((z for z in SIZE_ORDER if SIZE_TARGET[z] == target), f"{target}px")
        tag = f"放大到 {size}" if job["extra"].get("standalone") else f"第 2 步 · 放大到 {size}"
        backend = job["extra"].get("upscale_backend") or upscale_backend(self.settings, size, name)

        if backend == "upscale":
            client = self.upscale_client()
            scfg = self.settings.upscale_seedvr2 or {}
            await self._progress(job_id, f"{tag} · 等待本地放大服务…")
            async with self._comfy_sem:
                await self._progress(job_id, f"{tag} · 本地 SeedVR2 处理中…")
                t_up = time.time()
                self.store.merge_extra(job_id, {"up_start": t_up})
                job["extra"]["up_start"] = t_up
                result = await client.upscale(
                    data,
                    target,
                    color_correction=str(scfg.get("color_correction") or "lab"),
                    tile=int(scfg.get("tile") or 512),
                    steps=int(scfg.get("steps") or 1),
                    unet_path=str(scfg.get("unet_path") or scfg.get("unet") or ""),
                    vae_path=str(scfg.get("vae_path") or scfg.get("vae") or ""),
                )
                self.store.merge_extra(job_id, {"t_up": time.time() - t_up})
                return result

        engine = UPSCALERS.get(name)
        if not engine:
            raise ComfyError(f"未知的放大方案：{name}")
        cfg = self.settings.comfy_pid if name == "pid" else self.settings.comfy_seedvr2
        client = self.comfy_client()

        async def on_progress(text: str) -> None:
            await self._progress(job_id, f"{tag} · {text}")

        await self._progress(job_id, f"{tag} · 等待 ComfyUI…")
        async with self._comfy_sem:
            await self._progress(job_id, f"{tag} · 处理中…")
            t_up = time.time()
            self.store.merge_extra(job_id, {"up_start": t_up})
            job["extra"]["up_start"] = t_up
            name = await client.upload_image(data, f"terryflow_{job_id}.png")
            prompt, out = engine[1](name, w, h, target, cfg, job["prompt"] if not strict else "")
            result = await client.run_image(prompt, out, on_progress, self.settings.comfy_timeout)
            self.store.merge_extra(job_id, {"t_up": time.time() - t_up})
            return result

    async def _execute(self, job: dict) -> None:
        job_id = job["id"]
        extra = job["extra"]
        if extra.get("audio"):
            await self._execute_audio(job)
            return
        if extra.get("standalone"):
            src = asset_path(self.settings, job["refs"][0]) if job["refs"] else None
            if not src or not src.exists():
                raise GenError("原图已不存在")
            out = await self._upscale(job, src.read_bytes(), True)
            saved = save_image_bytes(self.settings, self.store, out, limit=False)
            self.store.update_job(job_id, status="done", finished=time.time(), progress="完成",
                                  result_asset=saved["id"], error=None)
            return
        await self._execute_gateway(job)

    async def _execute_gateway(self, job: dict) -> None:
        """One image or video from the aggregation API: send the prompt and pictures, poll the task, store the result file
        (and enlarge it with ComfyUI when the card asked for a bigger Flow size)."""
        job_id, c = job["id"], job["extra"]["cloud"]
        if not self.gateway.enabled:
            raise GenError("没有配置聚合API（设置 → 聚合API）")

        async def load(asset_id: str) -> str:
            """The gateway's media id of this picture: uploaded once, then re-used while the gateway still has it."""
            path = asset_path(self.settings, asset_id)
            async with self._upload_lock(asset_id):   # cards with several images share their references: upload each picture once
                asset = self.store.get_asset(asset_id)
                if not asset or not path.exists():
                    raise GenError("参考图已不存在，请重新添加")
                cached = asset.get("gw_ref") or ""
                if cached.startswith(GATEWAY_REFERENCE_VERSION):
                    mid = cached.removeprefix(GATEWAY_REFERENCE_VERSION)
                    if mid and await self.gateway.media_exists(mid):
                        return mid
                async with self._reference_encode_sem:
                    data = await asyncio.to_thread(gateway_reference_bytes, path)
                mid = await self.gateway.media_upload(data)
                self.store.set_gw_ref(asset_id, GATEWAY_REFERENCE_VERSION + mid)
                return mid

        kind = c.get("kind", "video")
        resume_id = job["extra"].get("cloud_task")   # set when the service restarted while the gateway was still working on it
        if resume_id:
            await self._progress(job_id, "服务已重启，恢复任务…")
            task_id, started = resume_id, job.get("started") or time.time()
        else:
            await self._progress(job_id, "上传参考图…" if job["refs"] else "提交任务…")
            body = {"provider": c["provider"], "model": c["model"], "prompt": job["prompt"], "ratio": c.get("ratio") or "",
                    "resolution": c.get("resolution") or "", "duration": int(c.get("duration") or 0),
                    "sound": bool(c.get("sound", True)), "seed": int(c.get("seed", -1)), "quality": c.get("quality") or "",
                    "meta": {"app": "flow-canvas", "job": job_id}}
            if kind == "image":
                body["count"] = 1
            if c.get("first"):
                body["first_frame"] = await load(c["first"])
            if c.get("last"):
                body["last_frame"] = await load(c["last"])
            if c.get("refs"):
                body["ref_images"] = list(await asyncio.gather(*[load(a) for a in c["refs"]]))
            if c.get("tool"):
                body = {"provider": c["provider"], "model": c["model"], "prompt": job["prompt"],
                        "params": {"ratio": c["ratio"], "resolution": c["resolution"], "count": 1},
                        "inputs": {"ref_images": body.get("ref_images", [])}, "meta": body["meta"],
                        "idempotency_key": job_id}
            started = time.time()
            task = await self.gateway.submit(body, kind)
            task_id = task["id"]
            self.store.merge_extra(job_id, {"cloud_task": task_id})
        failures = 0
        try:
            while True:
                await asyncio.sleep(self.poll_interval)
                try:
                    task = await self.gateway.task(task_id)
                    failures = 0
                except GenError:
                    failures += 1       # the service may be restarting; give up only after a minute of errors
                    if failures >= 20:
                        raise
                    continue
                status = task.get("status")
                if status == "done":
                    break
                if status in ("failed", "cancelled"):
                    raise GenError(task.get("error") or ("云端任务已取消" if status == "cancelled" else "云端任务失败"))
                pct = task.get("percent")
                text = task.get("progress") or ("排队中" if status == "queued" else "生成中")
                await self._progress(job_id, f"{text} · {int(pct)}%" if isinstance(pct, (int, float)) and 0 < pct < 100 else text)
        except asyncio.CancelledError:
            if self._closing:
                raise
            try:   # stop the remote task too (best effort; the shield lets this finish while we are being cancelled)
                await asyncio.shield(self.gateway.cancel(task_id))
            except Exception:
                pass
            raise
        outputs = task.get("outputs") or []
        if c.get("tool") in ("svg", "layers", "segments"):
            await self._save_flow_outputs(job_id, outputs, c["tool"])
            return
        out = next((o for o in outputs if o.get("type") == kind), None)
        if not out:
            raise GenError(f"云端任务完成了，但没有{'图片' if kind == 'image' else '视频'}结果")
        await self._progress(job_id, "下载结果…")
        data = await self.gateway.download(out["url"])
        done_progress = "完成"
        if kind == "image":
            extra = job["extra"]
            if extra.get("upscale_to"):   # Flow 4K / 6K: the gateway made the smaller size, ComfyUI enlarges it
                now = time.time()
                job["extra"]["flow_done"] = now
                self.store.merge_extra(job_id, {"flow_done": now, "t_flow": now - started})
                try:
                    data = await self._upscale(job, data, False)
                except ComfyError as exc:
                    self.store.merge_extra(job_id, {"upscale_failed": str(exc)[:200]})
                    done_progress = "已完成（放大失败，已保留原图，请检查放大服务）"
            elif job["extra"].get("cloud", {}).get("provider") == "flow":
                self.store.merge_extra(job_id, {"t_flow": time.time() - started})
            saved = save_image_bytes(self.settings, self.store, data, limit=False)
        else:
            ext = "." + out["file"].rsplit(".", 1)[-1] if "." in (out.get("file") or "") else ".mp4"
            saved = save_video_bytes(self.settings, self.store, data, ext)
        self.store.merge_extra(job_id, {"cost": (task.get("info") or {}).get("cost")})
        self.store.update_job(job_id, status="done", finished=time.time(), progress=done_progress,
                              result_asset=saved["id"], error=None)

    def get_audio_stream(self, job_id: str) -> Optional[dict]:
        return self._audio_streams.get(job_id)

    async def _execute_audio(self, job: dict) -> None:
        job_id = job["id"]
        acfg = job["extra"]["audio"]
        if not self.audio or not self.audio.enabled:
            raise GenError("音频生成服务未配置")

        stream_buf: Optional[dict] = None
        if acfg.get("stream_preview"):
            stream_buf = {
                "chunks": [],
                "meta": None,
                "done": False,
                "error": None,
                "cond": asyncio.Condition(),
            }
            self._audio_streams[job_id] = stream_buf

        try:
            await self._progress(job_id, "启动音频服务…")
            await self.audio.ensure_running()
            await self._progress(job_id, "排队中…")
            async with self._audio_sem:
                payload = {
                    "model": acfg["model"],
                    "text": job["prompt"],
                    "voice_desc": acfg.get("voice_desc") or "",
                    "seed": int(acfg.get("seed", -1)),
                    "options": acfg.get("options") or {},
                }
                if stream_buf is not None:
                    await self._progress(job_id, "试听中…")
                    wav_bytes = b""
                    meta: dict = {}
                    async for ev in self.audio.stream_generate(payload):
                        etype = ev.get("event")
                        edata = ev.get("data") or {}
                        if etype == "meta":
                            stream_buf["meta"] = edata
                            async with stream_buf["cond"]:
                                stream_buf["cond"].notify_all()
                        elif etype == "chunk":
                            stream_buf["chunks"].append(edata)
                            async with stream_buf["cond"]:
                                stream_buf["cond"].notify_all()
                        elif etype == "done":
                            wav_b64 = edata.get("wav_b64") or ""
                            wav_bytes = base64.b64decode(wav_b64) if wav_b64 else b""
                            meta = {
                                "seed": edata.get("seed", -1),
                                "duration": edata.get("duration", 0.0),
                                "sample_rate": edata.get("sample_rate", 24000),
                                "channels": edata.get("channels", 1),
                                "model": edata.get("model") or acfg["model"],
                                "model_name": edata.get("model_name") or "",
                            }
                        elif etype == "error":
                            raise GenError(edata.get("error") or "流式语音生成失败")
                    if not wav_bytes:
                        raise GenError("语音生成完成但未返回音频数据")
                else:
                    await self._progress(job_id, "音频生成中…")
                    wav_bytes, meta = await self.audio.generate(payload)

            saved = save_audio_bytes(self.settings, self.store, wav_bytes, ".wav")
            self.store.merge_extra(job_id, {"audio_meta": meta})
            self.store.update_job(
                job_id,
                status="done",
                finished=time.time(),
                progress="完成",
                result_asset=saved["id"],
                error=None,
            )
            if stream_buf is not None:
                stream_buf["done"] = True
                async with stream_buf["cond"]:
                    stream_buf["cond"].notify_all()
        except Exception as exc:
            if stream_buf is not None:
                stream_buf["error"] = str(exc)
                stream_buf["done"] = True
                async with stream_buf["cond"]:
                    stream_buf["cond"].notify_all()
            raise
        finally:
            if stream_buf is not None:
                async def _expire_stream(jid: str) -> None:
                    await asyncio.sleep(30)
                    self._audio_streams.pop(jid, None)

                asyncio.create_task(_expire_stream(job_id))

    async def _save_flow_outputs(self, job_id: str, outputs: list[dict], tool: str) -> None:
        await self._progress(job_id, "下载结果…")
        files = []
        primary = None
        layers = []
        layer_indexes = {}
        for output_index, out in enumerate(outputs):
            ext = "." + (out.get("file") or "").rsplit(".", 1)[-1].lower()
            if ext in FLOW_FILE_MIME:
                data = await self.gateway.download(out["url"])
                saved = save_flow_file(self.settings, self.store, data, ext)
                label = "分层 SVG" if ext == ".svg" else "分割结果 JSON" if tool == "segments" else "图层数据 JSON"
                if tool == "layers" and ext == ".json":
                    layer_indexes = {
                        layer["output_index"]: layer["index"]
                        for layer in json.loads(data).get("layers", [])
                        if isinstance(layer.get("output_index"), int) and isinstance(layer.get("index"), int)
                    }
            elif out.get("type") == "image":
                saved = save_image_bytes(self.settings, self.store, await self.gateway.download(out["url"]), limit=False)
                primary = primary or saved["id"]
                label = f"图层 {len(layers) + 1}"
            else:
                continue
            file = {"id": saved["id"], "mime": saved["mime"], "label": label}
            files.append(file)
            if tool == "layers" and out.get("type") == "image" and ext not in FLOW_FILE_MIME:
                file.update(w=saved["w"], h=saved["h"])
                layers.append((output_index, file))
        if not files:
            raise GenError("Flow 没有返回可用的结果文件")
        if layers:
            for output_index, file in layers:
                if output_index in layer_indexes:
                    file["label"] = f"图层 {layer_indexes[output_index] + 1}"
            composite = await asyncio.to_thread(self._composite_flow_layers, [file for _, file in layers])
            primary = save_image_bytes(self.settings, self.store, composite, limit=False)["id"]
        self.store.merge_extra(job_id, {"result_files": files})
        self.store.update_job(job_id, status="done", finished=time.time(), progress="完成", result_asset=primary, error=None)

    def _composite_flow_layers(self, layers: list[dict]) -> bytes:
        # The API returns the background first, followed by full-canvas transparent layers.
        width, height = max(layer["w"] for layer in layers), max(layer["h"] for layer in layers)
        with Image.new("RGBA", (width, height)) as composite, io.BytesIO() as output:
            for layer in layers:
                with Image.open(asset_path(self.settings, layer["id"])) as source, source.convert("RGBA") as rgba:
                    composite.alpha_composite(rgba)
            composite.save(output, format="PNG")
            return output.getvalue()
