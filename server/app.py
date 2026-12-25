"""FastAPI app: boards, assets, jobs, models; also serves the built web UI."""
from __future__ import annotations

from pathlib import Path
import re
import sqlite3
import asyncio
import json
import threading
import time
import uuid
from urllib.parse import quote
from contextlib import asynccontextmanager
from typing import Any, Literal, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import boards_io, cleanup
from .agent_api import AgentService, register_agent_api
from .agent_canvas import AGENT_CHANGE_LOG, apply_job_to_board
from .assets import AUDIO_MIME, AssetError, asset_path, save_audio_bytes, save_image_bytes, thumbnail_path
from .audio_client import AudioServiceClient
from .comfy import ComfyError
from .config import SIZE_ORDER, ROOT, Settings, load_settings
from .db import BoardConflict, Store
from .errors import GenError
from .gateway import GatewayClient
from .jobs import FLOW_IMAGE_TOOLS, JobRunner, job_percent
from .rules import (CLOUD_PROVIDERS, DEFAULT_RATIOS, FREE_PROVIDERS, REF_LIMITS, SOURCE_NAMES, combo_is_free,  # noqa: F401
                    mentions_to_ordinals, resolve_size, upscale_backend, upscale_info, upscale_options)
from .upscale_client import UpscaleServiceClient


USER_RE = re.compile(r"^[\w一-鿿\- ]{1,32}$")
ID_RE = re.compile(r"^[0-9a-f]{32}$")
AVATAR_RE = re.compile(r"^(emoji:.{1,16}|asset:[0-9a-f]{40})?$")


class UserBody(BaseModel):
    name: Optional[str] = None
    avatar: Optional[str] = None


class JobRequest(BaseModel):
    board: Optional[str] = None
    node: Optional[str] = None
    model: str                      # the aggregation API's model id, e.g. flow:Nano Banana 2.1 (a card saved earlier may still hold the old key)
    ratio: str = "16:9"
    size: str = "1K"
    prompt: str = Field(default="", max_length=20000)
    refs: list[str] = Field(default_factory=list, max_length=14)
    count: int = Field(default=1, ge=1, le=8)
    quality: str = ""               # quality tier of the models that have one (low / medium / high ...); empty = the platform's default


class VideoJobRequest(BaseModel):
    board: Optional[str] = None
    node: Optional[str] = None
    model: str                      # "provider:name", the id terry2api lists (e.g. xyq:Seedance 2.0)
    prompt: str = Field(default="", max_length=20000)
    ratio: str = ""
    resolution: str = ""
    duration: int = Field(default=0, ge=0, le=300)
    sound: bool = True
    mode: str = "auto"              # auto: 0 pictures = text, 1 = first frame, 2 = first + last frame, more = references; reference: all are references
    refs: list[str] = Field(default_factory=list, max_length=9)
    count: int = Field(default=1, ge=1, le=4)


class UpscaleBody(BaseModel):
    asset: str = Field(pattern=r"^[0-9a-f]{40}$")
    board: Optional[str] = None
    size: Optional[str] = None      # which resolution to enlarge to (4K / 6K ...); default the first one offered


class AudioJobRequest(BaseModel):
    board: Optional[str] = None
    node: Optional[str] = None
    model: str
    text: str = Field(default="", max_length=50000)
    voice_desc: str = Field(default="", max_length=10000)
    count: int = Field(default=1, ge=1, le=4)
    seed: int = -1
    stream_preview: bool = False
    options: dict[str, Any] = Field(default_factory=dict)


class AudioEditOpenBody(BaseModel):
    asset_id: str = Field(pattern=r"^[0-9a-f]{40}$")
    file_name: Optional[str] = None


class BoardBody(BaseModel):
    name: Optional[str] = Field(default=None, max_length=80)
    data: Optional[dict] = None
    base_rev: Optional[int] = None   # the revision this client loaded; a newer one saved elsewhere is not overwritten
    client_id: Optional[str] = Field(default=None, max_length=120)
    conflict_copy: bool = False      # allows a tab that lost the edit lock to save its unsaved edits into a brand-new copy board


class LibraryDeleteBody(BaseModel):
    assets: list[str] = Field(default_factory=list, max_length=500)


class LockBody(BaseModel):
    client_id: str = Field(min_length=1, max_length=120)
    action: Literal["acquire", "heartbeat", "takeover", "release"] = "acquire"
    board_id: Optional[str] = Field(default=None, max_length=64)


def _normalize_ip(ip: str) -> str:
    s = (ip or "").strip()
    if s.startswith("::ffff:"):
        s = s[7:]
    if s in ("::1", "localhost"):
        return "127.0.0.1"
    return s


class UserLocks:
    """In-memory per-user write lock keyed by client IP: tabs from the same IP share ownership
    (and auto-sync board edits); tabs from another IP enter guest read-only mode until all tabs of
    the owning IP leave (release) or a guest explicitly takes over."""
    def __init__(self):
        self._lock = threading.Lock()
        self._entries: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _is_owner(cur: dict[str, Any], client_id: str, ip: str) -> bool:
        if ip and cur["ip"]:
            return cur["ip"] == ip
        return bool(client_id) and client_id in cur["clients"]

    def online_map(self) -> dict[str, str]:
        with self._lock:
            return {u: e["ip"] for u, e in self._entries.items()}

    def acquire(self, user: str, client_id: str, ip: str, force: bool = False) -> dict[str, Any]:
        ip = _normalize_ip(ip)
        with self._lock:
            cur = self._entries.get(user)
            if cur is None or force or (cur["ip"] != ip and force):
                clients = {client_id} if client_id else set()
                self._entries[user] = {"ip": ip, "clients": clients}
                return {"owner": True, "locked": False, "holder_ip": ip}
            if self._is_owner(cur, client_id, ip):
                if client_id:
                    cur["clients"].add(client_id)
                return {"owner": True, "locked": False, "holder_ip": cur["ip"]}
            return {"owner": False, "locked": True, "holder_ip": cur["ip"]}

    def heartbeat(self, user: str, client_id: str, ip: str) -> dict[str, Any]:
        ip = _normalize_ip(ip)
        with self._lock:
            cur = self._entries.get(user)
            if cur is None:
                return {"owner": False, "locked": False, "holder_ip": ""}
            if self._is_owner(cur, client_id, ip):
                if client_id:
                    cur["clients"].add(client_id)
                return {"owner": True, "locked": False, "holder_ip": cur["ip"]}
            return {"owner": False, "locked": True, "holder_ip": cur["ip"]}

    def release(self, user: str, client_id: str, ip: str = "") -> dict[str, Any]:
        ip = _normalize_ip(ip)
        with self._lock:
            cur = self._entries.get(user)
            if cur is None:
                return {"owner": False, "locked": False, "holder_ip": ""}
            if self._is_owner(cur, client_id, ip):
                if client_id:
                    cur["clients"].discard(client_id)
                if not cur["clients"]:
                    del self._entries[user]
                    return {"owner": False, "locked": False, "holder_ip": ""}
                return {"owner": True, "locked": False, "holder_ip": cur["ip"]}
            return {"owner": False, "locked": True, "holder_ip": cur["ip"]}

    def is_locked_by_other(self, user: str, client_id: str, ip: str = "") -> bool:
        ip = _normalize_ip(ip)
        with self._lock:
            cur = self._entries.get(user)
            return cur is not None and not self._is_owner(cur, client_id, ip)

    def touch(self, user: str, client_id: str, ip: str) -> None:
        ip = _normalize_ip(ip)
        with self._lock:
            cur = self._entries.get(user)
            if cur is None:
                self._entries[user] = {"ip": ip, "clients": {client_id} if client_id else set()}
            elif self._is_owner(cur, client_id, ip) and client_id:
                cur["clients"].add(client_id)


def create_app(
    settings: Optional[Settings] = None,
    gateway: Optional[GatewayClient] = None,
    audio: Optional[AudioServiceClient] = None,
    upscale: Optional[UpscaleServiceClient] = None,
) -> FastAPI:
    settings = settings or load_settings()
    store = Store(settings.db_path)
    settings.assets_dir.mkdir(parents=True, exist_ok=True)
    gateway = gateway or GatewayClient(settings.gateway_url, settings.gateway_key)
    audio = audio or AudioServiceClient(settings.audio_url, auto_start=settings.audio_auto_start, timeout=settings.audio_timeout)
    upscale_svc = upscale or UpscaleServiceClient(
        settings.upscale_url,
        auto_start=settings.upscale_auto_start,
        timeout=settings.upscale_timeout,
    )
    runner = JobRunner(
        settings,
        store,
        gateway,
        audio=audio,
        upscale=upscale_svc,
        on_job_finish=lambda jid: apply_job_to_board(store, jid),
    )
    user_locks = UserLocks()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        resumed, failed = runner.resume_unfinished()
        if resumed or failed:
            print(f"[jobs] after restart: {resumed} resumed, {failed} marked failed", flush=True)
        yield
        await runner.shutdown()
        await gateway.close()
        await audio.close()
        if runner._upscale_client is not None:
            await runner._upscale_client.close()

    app = FastAPI(title="Flow Canvas", lifespan=lifespan)
    app.state.settings, app.state.store, app.state.runner, app.state.gateway, app.state.audio, app.state.upscale = (
        settings, store, runner, gateway, audio, upscale_svc
    )
    app.state.user_locks = user_locks

    def require_write(user: str, request: Request, client_id: Optional[str] = None) -> Optional[str]:
        cid = client_id or request.headers.get("x-client-id")
        ip = _normalize_ip(request.client.host if request.client else "")
        if cid and user_locks.is_locked_by_other(user, cid, ip):
            raise HTTPException(409, "当前为访客只读模式，该用户正在另一处编辑中")
        return cid

    def resolve_user_value(raw_value: Optional[str]) -> Optional[str]:
        value = (raw_value or "").strip()
        if ID_RE.match(value) and store.get_user(value):
            return value
        found = store.get_user_by_name(value) if value else None
        return found["id"] if found else None

    def decode_user(x_user: Optional[str] = Header(default=None)) -> str:
        """The X-User header carries the user's uuid; a plain name still works for clients from before ids existed."""
        from urllib.parse import unquote
        uid = resolve_user_value(unquote((x_user or "").strip()))
        if not uid:
            raise HTTPException(401, "请先选择用户")
        return uid

    user_dep = Depends(decode_user)

    # ---- misc
    @app.get("/api/health")
    async def health():
        info: dict = {"ok": True, "jobs": store.count_active_jobs()}
        try:
            info["gateway"] = {p["id"]: p.get("usable") for p in (await gateway.providers()).get("providers", [])}
        except Exception as exc:
            info["gateway"] = {"error": f"{type(exc).__name__}"}
        return info

    usable_cache: dict = {"at": 0.0, "set": set()}

    quote_cache: dict = {}
    quote_locks: dict = {}
    QUOTE_TTL = 600

    async def usable_providers() -> set:
        """Sources that are switched on in the aggregation API and set up there (the rest never show on the canvas)."""
        if not gateway.enabled:
            return set()
        if time.time() - usable_cache["at"] < 20:
            return usable_cache["set"]
        try:
            data = await gateway.providers()
            usable_cache.update(at=time.time(), set={p["id"] for p in data.get("providers", []) if p.get("usable", p.get("configured"))})
        except GenError:
            usable_cache["at"] = time.time() - 10   # try again soon, keep the last answer meanwhile
        return usable_cache["set"]

    model_cache: dict = {"at": 0.0, "models": [], "task": None}

    async def _reload_models() -> None:
        try:
            data = await gateway.models("image")
            model_cache.update(at=time.time(), models=data.get("models", []))
        except GenError:
            model_cache["at"] = time.time() - 50      # keep the last good list, try again in ~10 s
        finally:
            model_cache["task"] = None

    async def raw_models() -> list[dict]:
        """Image models of every source the aggregation API offers (it lists only sources that are on and set up). The list is
        cached for a minute; once it is older, the last list is still served at once while a refresh runs in the background
        (a cold refresh can take ten seconds and must never hold up a click on 生成). Only the very first load waits."""
        fresh = time.time() - model_cache["at"] < 60
        if not fresh and model_cache["task"] is None:
            model_cache["task"] = asyncio.ensure_future(_reload_models())
        if not model_cache["models"]:
            task = model_cache["task"]
            if task is not None:
                await task
            if not model_cache["models"]:
                raise GenError("无法读取模型列表（聚合API没有返回任何模型）")
        return model_cache["models"]

    async def image_models() -> list[dict]:
        out = []
        for m in await raw_models():
            pid = m["provider"]
            caps = ((m.get("capabilities") or {}).get("params")) or {}
            info = m.get("info") or {}
            ratios = [r for r in (info.get("ratios") or (caps.get("ratio") or {}).get("enum") or [])
                      if ":" in str(r) and str(r).replace(":", "").replace(".", "").isdigit()] or DEFAULT_RATIOS
            declared = [str(r).upper() for r in (info.get("resolutions") or (caps.get("resolution") or {}).get("enum") or [])]
            raw_sizes = declared or (["1K", "2K", "4K"] if pid in CLOUD_PROVIDERS else ["1K"])
            sizes = raw_sizes
            tool = FLOW_IMAGE_TOOLS.get(m.get("key")) if pid == "flow" else None
            if tool:
                sizes = (declared or ["2K", "4K", "8K"]) if tool == "upsample" else []
            elif pid == "flow":
                sizes = [z for z in SIZE_ORDER if resolve_size(settings, raw_sizes, z)]
                if not sizes:
                    continue
            out.append({"key": m["id"], "legacy": m.get("key"), "name": m["name"], "ratios": ratios, "sizes": sizes, "provider": pid,
                        "tag": SOURCE_NAMES.get(pid, pid), "refs": True, "kind": "image", "free": m.get("free"),
                        "qualities": m.get("qualities") or [], "tool": tool, "_raw_sizes": raw_sizes, "_gw": m})
        return out

    def for_user(models: list[dict], paid: bool) -> list[dict]:
        """What a user may see: everything for users with credit-model access, else only the free models, and of those only the free
        sizes / qualities (`combos` lists the allowed [size, quality] pairs so the card can keep them consistent)."""
        out = []
        for m in models:
            item = {k: v for k, v in m.items() if k not in ("_raw_sizes", "_gw")}
            if not paid:
                gw = m.get("_gw") or {}
                qs = [""] + list(m.get("qualities") or [])
                combos = [[z, q] for z in (m["sizes"] or [""]) for q in qs if combo_is_free(gw, z, q)]
                if not combos:
                    continue
                item["sizes"] = list(dict.fromkeys(c[0] for c in combos if c[0]))
                item["qualities"] = [q for q in (m.get("qualities") or []) if any(c[1] == q for c in combos)]
                item["combos"] = combos if m["provider"] not in FREE_PROVIDERS else None
            out.append(item)
        return out

    @app.get("/api/models")
    async def models(refresh: bool = False, user: str = user_dep):
        if refresh:
            model_cache["at"] = 0.0
        paid = bool((store.get_user(user) or {}).get("paid"))
        try:
            listed = for_user(await image_models(), paid)
        except GenError as exc:
            raise HTTPException(502, f"无法读取模型列表：{exc}")
        return {"models": listed, "max_count": settings.max_count, "upscale": upscale_info(settings), "paid": paid}

    @app.get("/api/usage")
    async def usage(user: str = user_dep):
        try:
            items = {i["provider"]: i for i in (await gateway.credits(live=False)).get("items", [])}
        except GenError as exc:
            raise HTTPException(502, f"无法读取额度：{exc}")
        fl, gp = items.get("flow"), items.get("chatgpt")
        # one shared Flow account; the aggregation API reports its credits and today's counters
        return {"credits": (fl or {}).get("balance"), "image_daily": (fl or {}).get("image_daily") or [], "date": None,
                "scope": "total", "gpt": (gp or {}).get("quota")}

    # ---- boards
    @app.get("/api/users")
    async def list_users(request: Request):
        # LAN tool: the login page offers the existing users (id, name, avatar) and whether someone is actively editing as them
        active = user_locks.online_map()
        my_ip = _normalize_ip(request.client.host if request.client else "")
        users = store.list_users()
        for u in users:
            holder_ip = active.get(u["id"], "")
            u["online"] = u["id"] in active
            u["holder_ip"] = holder_ip
            u["holder_is_self"] = bool(u["online"] and my_ip and holder_ip == my_ip)
        return {"users": users}

    @app.post("/api/user/lock")
    async def user_lock(body: LockBody, request: Request, user: str = user_dep):
        ip = _normalize_ip(request.client.host if request.client else "")
        if body.action == "acquire":
            state = user_locks.acquire(user, body.client_id, ip, force=False)
        elif body.action == "takeover":
            state = user_locks.acquire(user, body.client_id, ip, force=True)
        elif body.action == "heartbeat":
            state = user_locks.heartbeat(user, body.client_id, ip)
        else:
            state = user_locks.release(user, body.client_id, ip)
        if body.board_id:
            rev = store.get_board_rev(user, body.board_id)
            if rev is not None:
                state["rev"] = rev
        return state

    @app.post("/api/users")
    async def create_user(body: UserBody):
        name = (body.name or "").strip()
        if not USER_RE.match(name):
            raise HTTPException(400, "名字需要 1–32 个字符")
        try:
            return store.create_user(name)
        except sqlite3.IntegrityError:
            raise HTTPException(409, "这个名字已经有人用了")

    @app.get("/api/me")
    async def me(user: str = user_dep):
        return store.get_user(user)

    @app.put("/api/me")
    async def update_me(body: UserBody, request: Request, user: str = user_dep):
        require_write(user, request)
        name = body.name.strip() if body.name is not None else None
        if name is not None and not USER_RE.match(name):
            raise HTTPException(400, "名字需要 1–32 个字符")
        if body.avatar is not None:
            if not AVATAR_RE.match(body.avatar):
                raise HTTPException(400, "头像格式不正确")
            if body.avatar.startswith("asset:") and not store.get_asset(body.avatar[6:]):
                raise HTTPException(400, "头像图片不存在")
        try:
            store.update_user(user, name=name, avatar=body.avatar)
        except sqlite3.IntegrityError:
            raise HTTPException(409, "这个名字已经有人用了")
        return store.get_user(user)

    @app.get("/api/boards")
    async def list_boards(user: str = user_dep):
        return {"boards": store.list_boards(user)}

    @app.post("/api/boards")
    async def create_board(body: BoardBody, request: Request, user: str = user_dep):
        if not body.conflict_copy:
            require_write(user, request, body.client_id)
        board = store.create_board(user, uuid.uuid4().hex[:12], (body.name or "未命名画板").strip() or "未命名画板")
        return board

    @app.get("/api/boards/{board_id}")
    async def get_board(board_id: str, user: str = user_dep):
        board = store.get_board(user, board_id)
        if not board:
            raise HTTPException(404, "画板不存在")
        return board

    async def read_body(request: Request, limit: int, what: str = "文件") -> bytes:
        """The request body, refused as soon as it is known / found to be bigger than `limit` (never buffers more than that)."""
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > limit:
            raise HTTPException(400, f"{what}太大")
        buf = bytearray()
        async for chunk in request.stream():
            buf += chunk
            if len(buf) > limit:
                raise HTTPException(400, f"{what}太大")
        return bytes(buf)

    @app.post("/api/boards/import")
    async def import_board(request: Request, name: str = "", user: str = user_dep):
        """Create a board from a zip: one exported by the zip download, or just a zip of pictures (laid out in a grid)."""
        require_write(user, request)
        raw = await read_body(request, 2 * 1024 ** 3, "zip 文件")
        try:
            return boards_io.import_zip(settings, store, raw, name, user)
        except boards_io.ImportError_ as exc:
            raise HTTPException(400, str(exc))

    @app.get("/api/boards/{board_id}/zip")
    async def board_zip(board_id: str, user: str = user_dep):
        """The whole board as a zip: board.json (nodes, edges, viewport, name) and every image under assets/."""
        board = store.get_board(user, board_id)
        if not board:
            raise HTTPException(404, "画板不存在")
        fname = quote(re.sub(r'[\\/:*?"<>|]', "_", board["name"] or "board") + ".zip")
        return Response(boards_io.export_zip(settings, store, board), media_type="application/zip",
                        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{fname}"})
    @app.put("/api/boards/{board_id}")
    async def save_board(board_id: str, body: BoardBody, request: Request, user: str = user_dep):
        if body.data is None and body.name is None:
            raise HTTPException(400, "没有要保存的内容")
        is_new_copy = body.conflict_copy and body.base_rev == 0
        cid = None if is_new_copy else require_write(user, request, body.client_id)
        if body.data is not None:
            merged = False
            try:
                rev = store.save_board(user, board_id, body.data, body.name, body.base_rev)
            except BoardConflict:
                # If the revision only advanced because of Agent/server edits (not another browser tab),
                # merge the Agent deltas onto this writer's payload instead of failing with a false lock-lost 409.
                rev = None
                if body.base_rev is not None:
                    cur_rev = store.get_board_rev(user, board_id)
                    if cur_rev is not None:
                        merged_data = AGENT_CHANGE_LOG.merge_onto(user, board_id, body.base_rev, cur_rev, body.data)
                        if merged_data is not None:
                            try:
                                rev = store.save_board(user, board_id, merged_data, body.name, cur_rev)
                                merged = rev is not None
                            except BoardConflict:
                                rev = None
                if rev is None:
                    raise HTTPException(409, "这块画板已在别处被修改，请刷新页面后再编辑（你这里的改动没有保存）")
            if rev is None:
                raise HTTPException(404, "画板不存在")
            if cid:
                user_locks.touch(user, cid, request.client.host if request.client else "")
            return {"ok": True, "rev": rev, **({"merged": True} if merged else {})}
        if not store.rename_board(user, board_id, body.name or ""):
            raise HTTPException(404, "画板不存在")
        return {"ok": True}

    @app.delete("/api/boards/{board_id}")
    async def delete_board(board_id: str, request: Request, user: str = user_dep):
        require_write(user, request)
        if not store.delete_board(user, board_id):
            raise HTTPException(404, "画板不存在")
        return {"ok": True}

    # ---- assets
    @app.post("/api/assets")
    async def upload_asset(request: Request, user: str = user_dep):
        data = await read_body(request, settings.max_upload_bytes, "图片")
        try:
            info = save_image_bytes(settings, store, data)
            store.record_user_asset(user, info["id"])
            return info
        except AssetError as exc:
            raise HTTPException(400, str(exc))

    @app.get("/api/library")
    async def library(user: str = user_dep):
        return store.library(user)

    @app.post("/api/library/delete")
    async def delete_library_items(body: LibraryDeleteBody, request: Request, user: str = user_dep):
        require_write(user, request)
        removed, skipped, unref = store.delete_library_items(user, body.assets)
        freed_bytes = 0
        if unref:
            _, freed_bytes = cleanup.delete(settings, unref)
        return {"deleted": len(removed), "skipped": len(skipped), "skipped_ids": skipped, "freed_bytes": freed_bytes}

    def _download_filename(meta: dict[str, Any], asset_id: str, ext: str, name: Optional[str]) -> tuple[str, str]:
        """Build (utf8_filename, ascii_fallback) as '<snippet>_<YYYYMMDD_HHMMSS>.<ext>'."""
        ts = time.strftime("%Y%m%d_%H%M%S", time.localtime(float(meta.get("created") or time.time())))
        ascii_name = f"{ts}_{asset_id[:6]}.{ext}"
        raw = (name or "").strip()
        if raw:
            raw = re.sub(r"\.(wav|flac|mp3|ogg|m4a|png|jpe?g|webp|gif|mp4|webm|mov|svg|json)$", "", raw, flags=re.I)
            raw = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", raw)
            raw = " ".join(raw.split()).strip(" ._-，。、；：！？\"'‘’“”")
            if len(raw) > 32:
                cut = raw[:32].rstrip(" ._-，。、；：！？\"'‘’“”")
                if " " in cut and cut.rfind(" ") >= 14:
                    cut = cut[:cut.rfind(" ")].rstrip(" ._-")
                raw = cut
        if raw:
            return f"{raw}_{ts}.{ext}", ascii_name
        return ascii_name, ascii_name

    @app.get("/api/assets/{asset_id}")
    async def get_asset(asset_id: str, w: Optional[int] = None, download: bool = False, name: Optional[str] = None):
        meta = store.get_asset(asset_id) if re.fullmatch(r"[0-9a-f]{40}", asset_id) else None
        path = asset_path(settings, asset_id) if meta else None
        if not meta or not path or not path.exists():
            raise HTTPException(404, "图片不存在")
        headers = {"Cache-Control": "public, max-age=31536000, immutable"}
        if meta["mime"] in ("image/svg+xml", "application/json"):
            headers["X-Content-Type-Options"] = "nosniff"
            headers["Content-Security-Policy"] = "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:"
        if download:
            ext = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif",
                   "video/mp4": "mp4", "video/webm": "webm", "video/quicktime": "mov",
                   "audio/wav": "wav", "audio/flac": "flac", "audio/mpeg": "mp3", "audio/ogg": "ogg", "audio/mp4": "m4a",
                   "image/svg+xml": "svg", "application/json": "json"}.get(meta["mime"], "img")
            dl_name, ascii_name = _download_filename(meta, asset_id, ext, name)
            headers["Content-Disposition"] = f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(dl_name)}'
            headers["Cache-Control"] = "no-store"
            return FileResponse(path, media_type=meta["mime"], headers=headers)
        if w and meta["mime"].startswith("image/") and meta["mime"] != "image/svg+xml":
            thumb = thumbnail_path(settings, asset_id, w)
            mime = meta["mime"] if thumb == path else "image/webp"
            return FileResponse(thumb, media_type=mime, headers=headers)
        return FileResponse(path, media_type=meta["mime"], headers=headers)

    # ---- jobs
    @app.post("/api/jobs")
    async def create_jobs(body: JobRequest, user: str = user_dep):
        if body.count > settings.max_count:
            raise HTTPException(400, f"一次最多生成 {settings.max_count} 张")
        try:
            listed = await raw_models()
        except GenError as exc:
            raise HTTPException(502, f"无法连接聚合API：{exc}")
        if ":" not in body.model:   # a card saved before the aggregation API still names the old key (gemini-… / gpt-image)
            hit = next((m for m in listed if m.get("key") == body.model or (body.model == "gpt-image" and m.get("provider") == "chatgpt")), None)
            if hit:
                body.model = hit["id"]
        provider, _, name = body.model.partition(":")
        if not name or not any(m["id"] == body.model for m in listed):
            raise HTTPException(400, "这个模型所在的平台没有启用，或还没有在聚合API里授权")
        if not (store.get_user(user) or {}).get("paid"):
            gw = next((m["_gw"] for m in await image_models() if m["key"] == body.model), None) or next(m for m in listed if m["id"] == body.model)
            if not combo_is_free(gw, body.size, body.quality):
                raise HTTPException(403, "这个模型 / 选项会消耗积分，需要管理员在控制台给你开通「积分模型」")
        model = next(m for m in listed if m["id"] == body.model)
        tool = FLOW_IMAGE_TOOLS.get(model.get("key")) if provider == "flow" else None
        if (not tool or tool == "svg") and not body.prompt.strip():
            raise HTTPException(422, "请输入提示词")
        if tool and tool != "svg" and not body.refs:
            raise HTTPException(400, "请连接一张参考图")
        if tool and body.count != 1:
            raise HTTPException(400, "Flow 图像工具每次处理一项")
        limit = 1 if tool else REF_LIMITS.get(provider, 9)
        if len(body.refs) > limit:
            raise HTTPException(400, f"最多带 {limit} 张参考图")
        for rid in body.refs:
            if not store.get_asset(rid):
                raise HTTPException(400, "参考图已不存在，请重新添加")
        resolution, extra_up = body.size, {}
        if tool:
            resolution = body.size.upper() if tool == "upsample" else ""
            if tool == "upsample":
                sizes = (model.get("info") or {}).get("resolutions") or ["2K", "4K", "8K"]
                if resolution not in {s.upper() for s in sizes}:
                    raise HTTPException(400, "请选择此 Flow 放大工具支持的分辨率")
        elif provider == "flow":   # Flow's own 1K / 2K, or a smaller size that ComfyUI then enlarges (4K / 6K)
            shown = next((m for m in await image_models() if m["key"] == body.model), None)
            if shown is None:
                raise HTTPException(400, "该模型已被管理员关闭")
            route = resolve_size(settings, shown["_raw_sizes"], body.size)
            if not route:
                raise HTTPException(400, f"{body.size} 分辨率已被管理员关闭或暂不可用")
            resolution, upscale_to, engine = route
            if upscale_to:
                backend = upscale_backend(settings, body.size, engine)
                try:
                    if backend == "upscale":
                        await runner.upscale_client().ping()
                    else:
                        await runner.comfy_client().ping()
                except ComfyError as exc:
                    raise HTTPException(503, f"{body.size.upper()} 放大服务不可用：{exc}（或改选 1K / 2K）")
                extra_up = {"upscale_to": upscale_to, "engine": engine, "size": body.size.upper(), "upscale_backend": backend}
        ids = runner.submit(user=user, board=body.board, node=body.node, model=f"cloud:{body.model}",
                            prompt=body.prompt.strip(), refs=body.refs, count=body.count,
                            extra={"cloud": {"kind": "image", "provider": provider, "model": name, "ratio": body.ratio,
                                             "resolution": resolution, "quality": body.quality, "refs": body.refs,
                                             "tool": tool}, **extra_up})
        return {"jobs": ids}

    @app.post("/api/upscale")
    async def upscale(body: UpscaleBody, user: str = user_dep):
        options = upscale_options(settings)
        if not options:
            raise HTTPException(400, "服务器没有配置放大功能")
        asset = store.get_asset(body.asset)
        if not asset:
            raise HTTPException(400, "图片不存在")
        # the asked size when it really is bigger than the picture, otherwise the next step above it
        long_edge = max(asset.get("w") or 0, asset.get("h") or 0)
        bigger = [o for o in options if o["target"] > long_edge * 1.02]
        if not bigger:
            raise HTTPException(400, f"这张图已经有 {long_edge} 像素，没有更大的放大档位了")
        opt = next((o for o in bigger if o["size"] == (body.size or "").upper()), bigger[0])
        backend = upscale_backend(settings, opt["size"], opt["engine"])
        try:
            if backend == "upscale":
                await runner.upscale_client().ping()
            else:
                await runner.comfy_client().ping()
        except ComfyError as exc:
            raise HTTPException(503, f"放大服务不可用：{exc}")
        ids = runner.submit(user=user, board=body.board, node=None, model=f"{backend}:upscale", prompt="", refs=[body.asset],
                            extra={"standalone": True, "upscale_to": opt["target"], "engine": opt["engine"], "size": opt["size"], "upscale_backend": backend})
        return {"jobs": ids, "label": opt["size"]}

    @app.get("/api/jobs")
    async def get_jobs(ids: str, user: str = user_dep):
        wanted = [i for i in ids.split(",") if re.fullmatch(r"[0-9a-f]{16}", i)][:64]
        rows = [j for j in store.get_jobs(wanted) if j["user"] == user]
        out = []
        for j in rows:
            item = {k: j[k] for k in ("id", "node", "status", "progress", "error", "result_asset", "model")}
            ex = j["extra"]
            if ex.get("audio"):
                item["kind"] = "audio"
                ameta = ex.get("audio_meta") or {}
                item["label"] = ameta.get("model_name") or ex["audio"].get("model_name") or ex["audio"].get("model") or "本地语音"
                if ameta:
                    item["audio_meta"] = ameta
            else:
                item["kind"] = (ex.get("cloud") or {}).get("kind", "video") if ex.get("cloud") else "image"
                cloud = ex.get("cloud") or {}   # who made it: shown at the bottom-left of the result card
                item["label"] = f"{SOURCE_NAMES.get(cloud.get('provider'), cloud.get('provider'))} · {cloud.get('model')}" if cloud.get("provider") and cloud.get("model") else ""
            pct = job_percent(j, time.time())
            if pct > 0:
                item["progress"] = f"{pct}%"
            asset = store.get_asset(j["result_asset"]) if j["result_asset"] else None
            item["result_w"], item["result_h"] = (asset["w"], asset["h"]) if asset else (None, None)
            if ex.get("result_files"):
                item["result_files"] = ex["result_files"]
            out.append(item)
        return {"jobs": out}

    # ---- video generation through terry2api (小云雀 / LibTV / Lovart)
    @app.get("/api/video/models")
    async def video_models(user: str = user_dep):
        if not gateway.enabled:
            return {"enabled": False, "models": [], "errors": {}}
        paid = bool((store.get_user(user) or {}).get("paid"))
        try:
            data = await gateway.models("video")
        except GenError as exc:
            raise HTTPException(502, f"无法读取视频模型：{exc}")
        active = {p for p in await usable_providers() if p in CLOUD_PROVIDERS}
        models = [{"key": m["id"], "name": m["name"], "provider": m["provider"], "tag": SOURCE_NAMES.get(m["provider"], m["provider"]),
                   "vip": bool(m.get("vip")), "info": m.get("info"), "free": m.get("free")} for m in data.get("models", []) if m.get("provider") in active]
        if not paid:   # video models cost credits (a model stays only when the price table says every setting is free)
            models = [m for m in models if (m.get("free") or {}).get("zero") == ["*"]]
        return {"enabled": True, "models": models, "errors": data.get("errors") or {}, "locked": not paid}

    @app.get("/api/video/model_info")
    async def video_model_info(model: str, kind: str = "video"):
        provider, _, name = model.partition(":")
        if not gateway.enabled or not name:
            raise HTTPException(400, "模型不对")
        try:
            return await gateway.model_info(provider, "image" if kind == "image" else "video", name)
        except GenError as exc:
            raise HTTPException(502, str(exc))

    @app.get("/api/video/quote")
    async def video_quote(model: str, resolution: str = "", duration: int = 0, sound: bool = True, ratio: str = "",
                          refer_image: bool = False, kind: str = "video", quality: str = ""):
        """Estimated credits of one video with these settings (needs terry2api and its browser extension)."""
        provider, _, name = model.partition(":")
        if not name or provider not in await usable_providers():
            raise HTTPException(400, "模型不对，或这个平台没有启用")
        params = {"platform": provider, "kind": "image" if kind == "image" else "video", "model": name, "resolution": resolution,
                  "duration": duration, "sound": sound, "ratio": ratio, "refer_image": refer_image, "quality": quality}
        key = tuple(sorted(params.items()))
        hit = quote_cache.get(key)
        if hit and time.time() - hit[0] < QUOTE_TTL:
            return hit[1]                    # the same settings cost the same: no need to ask the platform again
        async with quote_locks.setdefault(key, asyncio.Lock()):      # many nodes asking the same thing at once share one query
            hit = quote_cache.get(key)
            if hit and time.time() - hit[0] < QUOTE_TTL:
                return hit[1]
            try:
                res = await gateway.quote(params)
            except GenError as exc:
                raise HTTPException(502, str(exc))
            quote_cache[key] = (time.time(), res)
            return res

    @app.get("/api/video/balances")
    async def video_balances():
        """Credits of the three platforms (terry2api: API where it can, the browser extension otherwise)."""
        if not gateway.enabled:
            return {"enabled": False, "items": []}
        try:
            data = await gateway.credits(live=False)
        except GenError as exc:
            raise HTTPException(502, str(exc))
        active = {p for p in await usable_providers() if p in CLOUD_PROVIDERS}
        items = [{"provider": i.get("provider"), "name": i.get("name"), "ok": bool(i.get("ok")), "balance": i.get("balance"),
                  "expire": i.get("expire") or "", "error": i.get("error") or "", "unlimited": i.get("unlimited") or [],
                  "detail": i.get("detail") or {}} for i in data.get("items", []) if i.get("provider") in active]
        return {"enabled": True, "items": items, "extension": bool((data.get("extension") or {}).get("connected"))}

    @app.post("/api/video/jobs")
    async def create_video_jobs(body: VideoJobRequest, user: str = user_dep):
        provider, _, name = body.model.partition(":")
        if provider not in CLOUD_PROVIDERS or not name:
            raise HTTPException(400, "视频模型不对")
        if provider not in await usable_providers():
            raise HTTPException(400, "这个平台没有启用，或还没有在聚合API里授权")
        if not (store.get_user(user) or {}).get("paid"):
            raise HTTPException(403, "视频生成会消耗积分，需要管理员在控制台给你开通「积分模型」")
        for rid in body.refs:
            if not store.get_asset(rid):
                raise HTTPException(400, "参考图已不存在，请重新添加")
        prompt = body.prompt.strip()
        refs = list(dict.fromkeys(body.refs))
        cloud_args: dict = {"provider": provider, "model": name, "ratio": body.ratio, "resolution": body.resolution,
                            "duration": body.duration, "sound": body.sound}
        if refs and body.mode != "reference" and len(refs) <= 2:
            cloud_args["first"] = refs[0]
            if len(refs) == 2:
                cloud_args["last"] = refs[1]
            prompt = mentions_to_ordinals(prompt, len(refs))   # the <Picture N> tags only make sense for reference pictures
        elif refs:
            cloud_args["refs"] = refs
        if not prompt and not cloud_args.get("first"):
            raise HTTPException(400, "请输入提示词，或连一张图作为首帧")
        ids = runner.submit(user=user, board=body.board, node=body.node, model=f"cloud:{body.model}",
                            prompt=prompt, refs=refs, count=body.count, extra={"cloud": cloud_args})
        return {"jobs": ids}

    @app.post("/api/jobs/{job_id}/cancel")
    async def cancel_job(job_id: str, user: str = user_dep):
        job = store.get_job(job_id)
        if not job or job["user"] != user:
            raise HTTPException(404, "任务不存在")
        return {"cancelled": runner.cancel(job_id)}

    # ---- standalone local audio generation & studio editor (proxied to audio_service)
    @app.get("/api/audio/models")
    async def audio_models(user: str = user_dep):
        if not audio.enabled:
            return {"enabled": False, "models": [], "ffmpeg": None}
        try:
            data = await audio.models()
            return {"enabled": True, "models": data.get("models") or [], "ffmpeg": data.get("ffmpeg")}
        except GenError as exc:
            raise HTTPException(502, str(exc))

    @app.post("/api/audio/jobs")
    async def create_audio_jobs(body: AudioJobRequest, user: str = user_dep):
        if not audio.enabled:
            raise HTTPException(503, "音频服务未配置")
        text = body.text.strip()
        if not text:
            raise HTTPException(422, "请输入语音文本")
        try:
            listed = (await audio.models()).get("models") or []
        except GenError as exc:
            raise HTTPException(502, str(exc))
        model_info = next((m for m in listed if m["key"] == body.model), None)
        if not model_info:
            raise HTTPException(400, f"未知音频模型：{body.model}")
        if not model_info.get("installed"):
            raise HTTPException(400, f"音频模型未安装：{model_info.get('name') or body.model}")
        ids = runner.submit(
            user=user,
            board=body.board,
            node=body.node,
            model=f"audio:{body.model}",
            prompt=text,
            refs=[],
            count=body.count,
            extra={
                "audio": {
                    "model": body.model,
                    "model_name": model_info.get("name") or body.model,
                    "voice_desc": body.voice_desc.strip(),
                    "seed": int(body.seed),
                    "stream_preview": bool(body.stream_preview),
                    "options": body.options or {},
                }
            },
        )
        return {"jobs": ids}

    @app.get("/api/audio/jobs/{job_id}/stream")
    async def audio_job_stream(job_id: str):
        if not re.fullmatch(r"[0-9a-f]{16}", job_id):
            raise HTTPException(404, "任务不存在")

        async def event_iter():
            # Wait briefly for stream buffer registration
            buf = None
            for _ in range(40):
                buf = runner.get_audio_stream(job_id)
                if buf is not None:
                    break
                job = store.get_job(job_id)
                if not job or job["status"] in ("done", "failed", "cancelled"):
                    yield f"event: done\ndata: {json.dumps({'status': job['status'] if job else 'missing'})}\n\n"
                    return
                await asyncio.sleep(0.15)
            if buf is None:
                yield "event: done\ndata: {}\n\n"
                return
            sent_meta = False
            sent_idx = 0
            while True:
                if not sent_meta and buf.get("meta"):
                    sent_meta = True
                    yield f"event: meta\ndata: {json.dumps(buf['meta'], ensure_ascii=False)}\n\n"
                chunks = buf["chunks"]
                while sent_idx < len(chunks):
                    yield f"event: chunk\ndata: {json.dumps(chunks[sent_idx], ensure_ascii=False)}\n\n"
                    sent_idx += 1
                if buf.get("done"):
                    if buf.get("error"):
                        yield f"event: error\ndata: {json.dumps({'error': buf['error']}, ensure_ascii=False)}\n\n"
                    else:
                        yield "event: done\ndata: {}\n\n"
                    return
                async with buf["cond"]:
                    try:
                        await asyncio.wait_for(buf["cond"].wait(), timeout=5.0)
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"

        return StreamingResponse(
            event_iter(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/audio/upload")
    async def upload_audio(request: Request, x_file_name: Optional[str] = Header(default=None), user: str = user_dep):
        from urllib.parse import unquote

        limit = max(settings.max_upload_bytes, 100 * 1024 * 1024)
        data = await read_body(request, limit, "音频")
        fname = unquote((x_file_name or "audio.wav").strip()) or "audio.wav"
        ext = Path(fname).suffix.lower()
        if ext not in AUDIO_MIME:
            raise HTTPException(400, f"不支持的音频格式：{ext or '未知'}")
        saved = save_audio_bytes(settings, store, data, ext)
        store.record_user_asset(user, saved["id"])
        duration = 0.0
        sample_rate = 24000
        channels = 1
        if audio.enabled:
            try:
                probed = await audio.edit_probe(data, fname)
                duration = float(probed.get("duration") or 0.0)
                sample_rate = int(probed.get("sampleRate") or 24000)
                channels = int(probed.get("channels") or 1)
            except Exception:
                pass
        return {**saved, "file_name": fname, "duration": duration, "sample_rate": sample_rate, "channels": channels}

    @app.post("/api/audio/edit/open")
    async def audio_edit_open(body: AudioEditOpenBody, user: str = user_dep):
        meta = store.get_asset(body.asset_id)
        p = asset_path(settings, body.asset_id)
        if not meta or not p.exists():
            raise HTTPException(404, "音频素材不存在")
        ext = {"audio/wav": ".wav", "audio/flac": ".flac", "audio/mpeg": ".mp3", "audio/ogg": ".ogg", "audio/mp4": ".m4a"}.get(meta["mime"], ".wav")
        fname = (body.file_name or f"{body.asset_id[:12]}{ext}").strip()
        try:
            sess = await audio.edit_create_session(p.read_bytes(), fname)
        except GenError as exc:
            raise HTTPException(502, str(exc))
        sess["sourceUrl"] = f"/api/audio/edit/file/{sess['fileId']}/source.wav"
        return sess

    @app.post("/api/audio/edit/render")
    async def audio_edit_render(body: dict[str, Any], user: str = user_dep):
        try:
            res = await audio.edit_render(body)
        except GenError as exc:
            raise HTTPException(502, str(exc))
        fid = body.get("fileId")
        fn = res.get("filename") or "source.wav"
        res["audioUrl"] = f"/api/audio/edit/file/{fid}/{fn}"
        return res

    @app.get("/api/audio/edit/file/{file_id}/{file_name}")
    async def audio_edit_file(file_id: str, file_name: str, request: Request, download: int = 0, name: Optional[str] = None):
        if not re.fullmatch(r"[0-9a-fA-F]{6,40}", file_id) or not re.fullmatch(r"[A-Za-z0-9_.\-]+", file_name) or ".." in file_name:
            raise HTTPException(404, "音频文件不存在")
        try:
            r = await audio.edit_fetch_audio(file_id, file_name, range_header=request.headers.get("range"))
        except GenError as exc:
            raise HTTPException(502, str(exc))
        headers = {"Accept-Ranges": "bytes", "Cache-Control": "no-store"}
        for hk in ("content-range", "content-length"):
            if hk in r.headers:
                headers[hk.title()] = r.headers[hk]
        if download == 1:
            dl_name = quote((name or file_name).strip() or file_name)
            headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{dl_name}"
        mime = r.headers.get("content-type") or ("audio/flac" if file_name.endswith(".flac") else "audio/wav")
        return Response(content=r.content, status_code=r.status_code, media_type=mime, headers=headers)

    @app.post("/api/audio/edit/commit")
    async def audio_edit_commit(body: dict[str, Any], user: str = user_dep):
        payload = {**body, "isExport": True, "format": body.get("format") or "wav", "bitDepth": int(body.get("bitDepth") or 24)}
        try:
            res = await audio.edit_render(payload)
            fid = str(body.get("fileId") or "")
            fn = str(res.get("filename") or "")
            if not fid or not fn:
                raise GenError("渲染结果文件缺失")
            fetched = await audio.edit_fetch_audio(fid, fn)
        except GenError as exc:
            raise HTTPException(502, str(exc))
        ext = ".flac" if payload["format"] == "flac" else ".wav"
        saved = save_audio_bytes(settings, store, fetched.content, ext)
        store.record_user_asset(user, saved["id"])
        return {
            **saved,
            "duration": float(res.get("duration") or 0.0),
            "sampleRate": int(res.get("sampleRate") or 24000),
            "channels": int(res.get("channels") or 1),
            "engineLabel": res.get("engineLabel") or "",
        }

    # ---- agent REST API + Streamable HTTP MCP (/api/agent/* and /mcp)
    agent_service = AgentService(
        settings=settings,
        store=store,
        runner=runner,
        gateway=gateway,
        audio=audio,
        raw_models_fn=raw_models,
        image_models_fn=image_models,
        for_user_fn=for_user,
        usable_providers_fn=usable_providers,
    )
    register_agent_api(
        app,
        service=agent_service,
        user_dep=user_dep,
        resolve_user_value=resolve_user_value,
    )

    @app.exception_handler(HTTPException)
    async def http_error(_request: Request, exc: HTTPException):
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code)

    # ---- web UI
    dist = ROOT / "web" / "dist"
    if dist.exists():
        app.mount("/", StaticFiles(directory=dist, html=True), name="web")
    return app
