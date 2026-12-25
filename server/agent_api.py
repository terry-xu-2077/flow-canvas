"""High-level Agent REST API (/api/agent/*) and Streamable HTTP MCP endpoint (/mcp)."""
from __future__ import annotations

import asyncio
import base64
import json
import re
import time
import uuid
from typing import Any, Awaitable, Callable, Literal, Optional
from urllib.parse import unquote

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from .agent_canvas import (
    FINAL_STATUSES,
    attach_placeholders_mutation,
    build_cards_mutation,
    mutate_board,
    prepare_refs,
    summarize_board,
)
from .assets import AssetError, save_image_bytes
from .audio_client import AudioServiceClient
from .comfy import ComfyError
from .config import Settings
from .db import BoardConflict, Store
from .errors import GenError
from .gateway import GatewayClient
from .jobs import FLOW_IMAGE_TOOLS, JobRunner, job_percent
from .rules import CLOUD_PROVIDERS, REF_LIMITS, SOURCE_NAMES, combo_is_free, mentions_to_ordinals, resolve_size, upscale_backend

MCP_PROTOCOL_VERSION = "2025-03-26"
SUPPORTED_MCP_VERSIONS = {"2025-03-26", "2024-11-05"}


# ---- Pydantic schemas for /api/agent/*
class CardSpec(BaseModel):
    id: Optional[str] = None
    type: Literal["gen", "vgen", "agen", "image", "refset"] = "gen"
    x: Optional[float] = None
    y: Optional[float] = None
    # gen / vgen
    prompt: str = Field(default="", max_length=20000)
    model: str = ""
    ratio: str = "16:9"
    size: str = "1K"
    quality: str = ""
    resolution: str = ""
    duration: int = Field(default=0, ge=0, le=300)
    sound: bool = True
    mode: Literal["auto", "reference"] = "auto"
    count: int = Field(default=1, ge=1, le=8)
    ref_node_ids: list[str] = Field(default_factory=list)
    ref_assets: list[str] = Field(default_factory=list)
    only_refs: bool = False
    # agen
    text: str = Field(default="", max_length=50000)
    voice_desc: str = Field(default="", max_length=10000)
    seed: int = -1
    options: dict[str, Any] = Field(default_factory=dict)
    # image / refset
    asset_id: str = ""
    assets: list[str] = Field(default_factory=list)
    label: str = ""
    width: Optional[int] = None
    # per-card auto_run override
    auto_run: Optional[bool] = None


class EdgeSpec(BaseModel):
    source: str
    target: str


class AgentCreateBoardBody(BaseModel):
    name: str = Field(default="未命名画板", max_length=80)
    cards: list[CardSpec] = Field(default_factory=list)
    edges: list[EdgeSpec] = Field(default_factory=list)
    auto_run: bool = False


class AgentAddCardsBody(BaseModel):
    cards: list[CardSpec] = Field(default_factory=list)
    edges: list[EdgeSpec] = Field(default_factory=list)
    auto_run: bool = False


class AgentUpdateNodeBody(BaseModel):
    prompt: Optional[str] = None
    model: Optional[str] = None
    ratio: Optional[str] = None
    size: Optional[str] = None
    quality: Optional[str] = None
    resolution: Optional[str] = None
    duration: Optional[int] = None
    sound: Optional[bool] = None
    mode: Optional[Literal["auto", "reference"]] = None
    count: Optional[int] = Field(default=None, ge=1, le=8)
    text: Optional[str] = None
    voice_desc: Optional[str] = None
    x: Optional[float] = None
    y: Optional[float] = None
    only_refs: Optional[bool] = None


class AgentDeleteNodesBody(BaseModel):
    node_ids: list[str] = Field(default_factory=list, max_length=200)


class AgentRunCardsBody(BaseModel):
    node_ids: list[str] = Field(default_factory=list, max_length=50)


class AgentUploadBase64Body(BaseModel):
    data_base64: str


class AgentService:
    """Shared service layer backing both /api/agent/* REST endpoints and /mcp tools."""

    def __init__(
        self,
        *,
        settings: Settings,
        store: Store,
        runner: JobRunner,
        gateway: GatewayClient,
        audio: AudioServiceClient,
        raw_models_fn: Callable[[], Awaitable[list[dict]]],
        image_models_fn: Callable[[], Awaitable[list[dict]]],
        for_user_fn: Callable[[list[dict], bool], list[dict]],
        usable_providers_fn: Callable[[], Awaitable[set[str]]],
    ):
        self.settings = settings
        self.store = store
        self.runner = runner
        self.gateway = gateway
        self.audio = audio
        self._raw_models = raw_models_fn
        self._image_models = image_models_fn
        self._for_user = for_user_fn
        self._usable_providers = usable_providers_fn

    def list_users(self) -> dict[str, Any]:
        return {"users": self.store.list_users()}

    async def list_models(self, user: str) -> dict[str, Any]:
        paid = bool((self.store.get_user(user) or {}).get("paid"))
        image_list: list[dict[str, Any]] = []
        image_error: Optional[str] = None
        try:
            image_list = self._for_user(await self._image_models(), paid)
        except GenError as exc:
            image_error = str(exc)

        video_list: list[dict[str, Any]] = []
        video_error: Optional[str] = None
        if self.gateway.enabled:
            try:
                data = await self.gateway.models("video")
                active = {p for p in await self._usable_providers() if p in CLOUD_PROVIDERS}
                vmodels = [
                    {
                        "key": m["id"],
                        "name": m["name"],
                        "provider": m["provider"],
                        "tag": SOURCE_NAMES.get(m["provider"], m["provider"]),
                        "info": m.get("info"),
                        "free": m.get("free"),
                    }
                    for m in data.get("models", [])
                    if m.get("provider") in active
                ]
                if not paid:
                    vmodels = [m for m in vmodels if (m.get("free") or {}).get("zero") == ["*"]]
                video_list = vmodels
            except GenError as exc:
                video_error = str(exc)

        audio_list: list[dict[str, Any]] = []
        if self.audio.enabled:
            try:
                adata = await self.audio.models()
                audio_list = [
                    {"key": m["key"], "name": m.get("name") or m["key"], "installed": bool(m.get("installed"))}
                    for m in (adata.get("models") or [])
                    if m.get("installed")
                ]
            except GenError:
                pass

        out: dict[str, Any] = {
            "paid": paid,
            "max_count": self.settings.max_count,
            "image": image_list,
            "video": video_list,
            "audio": audio_list,
        }
        if image_error:
            out["image_error"] = image_error
        if video_error:
            out["video_error"] = video_error
        return out

    async def overview(self, user: str) -> dict[str, Any]:
        return {
            "user": self.store.get_user(user),
            "boards": self.store.list_boards(user),
            "models": await self.list_models(user),
        }

    def list_boards(self, user: str) -> dict[str, Any]:
        return {"boards": self.store.list_boards(user)}

    def get_board(self, user: str, board_id: str) -> dict[str, Any]:
        board = self.store.get_board(user, board_id)
        if not board:
            raise HTTPException(404, "画板不存在")
        return summarize_board(board)

    async def _default_models(self, user: str, cards: list[dict[str, Any]]) -> tuple[str, str, str]:
        need_img = any(c.get("type", "gen") == "gen" and not c.get("model") for c in cards)
        need_vid = any(c.get("type") == "vgen" and not c.get("model") for c in cards)
        need_aud = any(c.get("type") == "agen" and not c.get("model") for c in cards)
        img_m = vid_m = aud_m = ""
        if need_img or need_vid or need_aud:
            models = await self.list_models(user)
            if need_img and models["image"]:
                img_m = models["image"][0]["key"]
            if need_vid and models["video"]:
                vid_m = models["video"][0]["key"]
            if need_aud and models["audio"]:
                aud_m = models["audio"][0]["key"]
        return img_m, vid_m, aud_m

    async def create_board(
        self,
        user: str,
        name: str,
        cards: Optional[list[dict[str, Any]]] = None,
        edges: Optional[list[dict[str, Any]]] = None,
        auto_run: bool = False,
    ) -> dict[str, Any]:
        board = self.store.create_board(user, uuid.uuid4().hex[:12], (name or "未命名画板").strip() or "未命名画板")
        res: dict[str, Any] = {"board": board}
        if cards or edges:
            added = await self.add_cards(user, board["id"], cards or [], edges or [], auto_run=auto_run)
            res.update({
                "rev": added["rev"],
                "created_nodes": added["created_nodes"],
                "created_edges": added["created_edges"],
                "runs": added.get("runs", []),
            })
        else:
            res["rev"] = 0
        return res

    async def add_cards(
        self,
        user: str,
        board_id: str,
        cards: list[dict[str, Any]],
        edges: Optional[list[dict[str, Any]]] = None,
        auto_run: bool = False,
    ) -> dict[str, Any]:
        if not self.store.get_board(user, board_id):
            raise HTTPException(404, "画板不存在")
        default_img, default_vid, default_aud = await self._default_models(user, cards)
        mutator = build_cards_mutation(
            self.store,
            cards,
            edges or [],
            default_image_model=default_img,
            default_video_model=default_vid,
            default_audio_model=default_aud,
        )
        try:
            new_rev, created = mutate_board(self.store, user, board_id, mutator)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        except BoardConflict as exc:
            raise HTTPException(409, str(exc))
        if new_rev is None:
            raise HTTPException(404, "画板不存在")

        # Determine which newly created generation cards should be auto-run
        alias_map = created["alias_map"]
        to_run: list[str] = []
        created_gen_ids = [n["id"] for n in created["nodes"] if n.get("type") in ("gen", "vgen", "agen")]
        if auto_run:
            to_run = [nid for nid in created_gen_ids]
        # Respect per-card auto_run flags
        gen_cursor = 0
        for spec in cards:
            ctype = str(spec.get("type") or "gen").lower()
            if ctype not in ("gen", "vgen", "agen"):
                continue
            nid = alias_map.get(spec["id"]) if spec.get("id") and spec["id"] in alias_map else (
                created_gen_ids[gen_cursor] if gen_cursor < len(created_gen_ids) else None
            )
            gen_cursor += 1
            if not nid:
                continue
            card_auto = spec.get("auto_run")
            if card_auto is True and nid not in to_run:
                to_run.append(nid)
            elif card_auto is False and nid in to_run:
                to_run.remove(nid)

        runs: list[dict[str, Any]] = []
        if to_run:
            run_res = await self.run_cards(user, board_id, to_run)
            runs = run_res["runs"]
            new_rev = run_res["rev"]

        return {
            "board_id": board_id,
            "rev": new_rev,
            "created_nodes": [{"id": n["id"], "type": n["type"], "position": n["position"]} for n in created["nodes"]],
            "created_edges": [{"id": e["id"], "source": e["source"], "target": e["target"]} for e in created["edges"]],
            "runs": runs,
        }

    def update_node(self, user: str, board_id: str, node_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        field_map = {
            "prompt": "prompt",
            "model": "model",
            "ratio": "ratio",
            "size": "size",
            "quality": "quality",
            "resolution": "resolution",
            "duration": "duration",
            "sound": "sound",
            "mode": "mode",
            "count": "count",
            "text": "text",
            "voice_desc": "voiceDesc",
            "only_refs": "onlyRefs",
        }

        def _mutate(data: dict[str, Any]) -> dict[str, Any]:
            node = next((n for n in data["nodes"] if n.get("id") == node_id), None)
            if not node:
                raise KeyError(node_id)
            if patch.get("x") is not None or patch.get("y") is not None:
                pos = dict(node.get("position") or {"x": 0, "y": 0})
                if patch.get("x") is not None:
                    pos["x"] = float(patch["x"])
                if patch.get("y") is not None:
                    pos["y"] = float(patch["y"])
                node["position"] = pos
            nd = node.setdefault("data", {})
            for src_key, dst_key in field_map.items():
                if src_key in patch and patch[src_key] is not None:
                    nd[dst_key] = patch[src_key]
            return node

        try:
            new_rev, updated = mutate_board(self.store, user, board_id, _mutate)
        except KeyError:
            raise HTTPException(404, f"节点不存在：{node_id}")
        except BoardConflict as exc:
            raise HTTPException(409, str(exc))
        if new_rev is None:
            raise HTTPException(404, "画板不存在")
        return {"ok": True, "board_id": board_id, "rev": new_rev, "node_id": updated["id"]}

    def delete_nodes(self, user: str, board_id: str, node_ids: list[str]) -> dict[str, Any]:
        wanted = set(node_ids)
        if not wanted:
            raise HTTPException(400, "请提供要删除的 node_ids")

        def _mutate(data: dict[str, Any]) -> int:
            before = len(data["nodes"])
            data["nodes"] = [n for n in data["nodes"] if n.get("id") not in wanted]
            data["edges"] = [e for e in data["edges"] if e.get("source") not in wanted and e.get("target") not in wanted]
            return before - len(data["nodes"])

        try:
            new_rev, deleted = mutate_board(self.store, user, board_id, _mutate)
        except BoardConflict as exc:
            raise HTTPException(409, str(exc))
        if new_rev is None:
            raise HTTPException(404, "画板不存在")
        return {"ok": True, "board_id": board_id, "rev": new_rev, "deleted": deleted}

    async def _submit_image_card(self, user: str, board_id: str, node: dict[str, Any], nodes: list[dict], edges: list[dict]) -> dict[str, Any]:
        d = node.get("data") or {}
        count = max(1, min(int(d.get("count") or 1), self.settings.max_count))
        try:
            listed = await self._raw_models()
        except GenError as exc:
            raise HTTPException(502, f"无法连接聚合API：{exc}")

        model_key = str(d.get("model") or "")
        if not model_key:
            paid = bool((self.store.get_user(user) or {}).get("paid"))
            avail = self._for_user(await self._image_models(), paid)
            if not avail:
                raise HTTPException(400, "没有可用的图片模型")
            model_key = avail[0]["key"]
        if ":" not in model_key:
            hit = next((m for m in listed if m.get("key") == model_key or (model_key == "gpt-image" and m.get("provider") == "chatgpt")), None)
            if hit:
                model_key = hit["id"]

        provider, _, name = model_key.partition(":")
        model = next((m for m in listed if m["id"] == model_key), None)
        if not name or not model:
            raise HTTPException(400, f"模型不可用：{model_key}")

        ratio = str(d.get("ratio") or "16:9")
        size = str(d.get("size") or "1K")
        quality = str(d.get("quality") or "")
        if not (self.store.get_user(user) or {}).get("paid"):
            gw = next((m["_gw"] for m in await self._image_models() if m["key"] == model_key), None) or model
            if not combo_is_free(gw, size, quality):
                raise HTTPException(403, "这个模型 / 选项会消耗积分，需要管理员开通「积分模型」")

        tool = FLOW_IMAGE_TOOLS.get(model.get("key")) if provider == "flow" else None
        prep = prepare_refs(node, nodes, edges, only_refs=False if tool else d.get("onlyRefs"))
        prompt = "" if tool in ("upsample", "segments") else prep["prompt"]
        refs = prep["refs"]
        if (not tool or tool == "svg") and not prompt:
            raise HTTPException(422, f"卡片 {node['id']} 缺少提示词")
        if tool and tool != "svg" and not refs:
            raise HTTPException(400, f"卡片 {node['id']} 需要连接一张参考图")
        if tool:
            count = 1
        limit = 1 if tool else REF_LIMITS.get(provider, 9)
        if len(refs) > limit:
            raise HTTPException(400, f"最多带 {limit} 张参考图")
        for rid in refs:
            if not self.store.get_asset(rid):
                raise HTTPException(400, f"参考图不存在：{rid}")

        resolution, extra_up = size, {}
        if tool:
            resolution = size.upper() if tool == "upsample" else ""
        elif provider == "flow":
            shown = next((m for m in await self._image_models() if m["key"] == model_key), None)
            if shown is None:
                raise HTTPException(400, "该模型已被管理员关闭")
            route = resolve_size(self.settings, shown["_raw_sizes"], size)
            if not route:
                raise HTTPException(400, f"{size} 分辨率已被管理员关闭或暂不可用")
            resolution, upscale_to, engine = route
            if upscale_to:
                backend = upscale_backend(self.settings, size, engine)
                try:
                    if backend == "upscale":
                        await self.runner.upscale_client().ping()
                    else:
                        await self.runner.comfy_client().ping()
                except ComfyError as exc:
                    raise HTTPException(503, f"{size.upper()} 放大服务不可用：{exc}")
                extra_up = {"upscale_to": upscale_to, "engine": engine, "size": size.upper(), "upscale_backend": backend}

        job_ids = self.runner.submit(
            user=user,
            board=board_id,
            node=node["id"],
            model=f"cloud:{model_key}",
            prompt=prompt,
            refs=refs,
            count=count,
            extra={
                "cloud": {
                    "kind": "image",
                    "provider": provider,
                    "model": name,
                    "ratio": ratio,
                    "resolution": resolution,
                    "quality": quality,
                    "refs": refs,
                    "tool": tool,
                },
                "server_writeback": True,
                **extra_up,
            },
        )
        gen_spec = {
            "kind": "image",
            "model": model_key,
            "prompt": prompt,
            "ratio": ratio,
            "size": size,
            "quality": quality,
            "refs": refs,
            "refMetas": prep["ref_metas"],
            "onlyRefs": bool(d.get("onlyRefs", False)),
        }
        notice = f"提示词里有 {prep['dropped']} 处引用的参考图已不存在，提交时已忽略" if prep["dropped"] else ""
        return {
            "kind": "image",
            "job_ids": job_ids,
            "gen_spec": gen_spec,
            "prompt_display": str(d.get("prompt") or ""),
            "ratio": ratio,
            "size": size,
            "notice": notice,
        }

    async def _submit_video_card(self, user: str, board_id: str, node: dict[str, Any], nodes: list[dict], edges: list[dict]) -> dict[str, Any]:
        d = node.get("data") or {}
        model_key = str(d.get("model") or "")
        provider, _, name = model_key.partition(":")
        if provider not in CLOUD_PROVIDERS or not name:
            raise HTTPException(400, f"视频模型不对：{model_key}")
        if provider not in await self._usable_providers():
            raise HTTPException(400, "这个视频平台没有启用或未授权")
        if not (self.store.get_user(user) or {}).get("paid"):
            raise HTTPException(403, "视频生成会消耗积分，需要管理员开通「积分模型」")

        prep = prepare_refs(node, nodes, edges)
        refs = list(dict.fromkeys(prep["refs"]))
        for rid in refs:
            if not self.store.get_asset(rid):
                raise HTTPException(400, f"参考图不存在：{rid}")
        prompt = prep["prompt"]
        ratio = str(d.get("ratio") or "16:9")
        resolution = str(d.get("resolution") or "")
        duration = int(d.get("duration") or 0)
        sound = bool(d.get("sound", True))
        mode = "reference" if d.get("mode") == "reference" else "auto"
        count = max(1, min(4, int(d.get("count") or 1)))

        cloud_args: dict[str, Any] = {
            "provider": provider,
            "model": name,
            "ratio": ratio,
            "resolution": resolution,
            "duration": duration,
            "sound": sound,
        }
        if refs and mode != "reference" and len(refs) <= 2:
            cloud_args["first"] = refs[0]
            if len(refs) == 2:
                cloud_args["last"] = refs[1]
            prompt = mentions_to_ordinals(prompt, len(refs))
        elif refs:
            cloud_args["refs"] = refs
        if not prompt and not cloud_args.get("first"):
            raise HTTPException(400, f"视频卡片 {node['id']} 需要提示词或首帧参考图")

        job_ids = self.runner.submit(
            user=user,
            board=board_id,
            node=node["id"],
            model=f"cloud:{model_key}",
            prompt=prompt,
            refs=refs,
            count=count,
            extra={"cloud": cloud_args, "server_writeback": True},
        )
        gen_spec = {
            "kind": "video",
            "model": model_key,
            "prompt": prompt,
            "ratio": ratio,
            "resolution": resolution,
            "duration": duration,
            "sound": sound,
            "mode": mode,
            "refs": refs,
            "refMetas": prep["ref_metas"],
            "onlyRefs": bool(d.get("onlyRefs", False)),
        }
        notice = f"提示词里有 {prep['dropped']} 处引用的参考图已不存在，提交时已忽略" if prep["dropped"] else ""
        return {
            "kind": "video",
            "job_ids": job_ids,
            "gen_spec": gen_spec,
            "prompt_display": str(d.get("prompt") or ""),
            "ratio": ratio,
            "size": resolution,
            "notice": notice,
        }

    async def _submit_audio_card(self, user: str, board_id: str, node: dict[str, Any]) -> dict[str, Any]:
        if not self.audio.enabled:
            raise HTTPException(503, "音频服务未配置")
        d = node.get("data") or {}
        text = str(d.get("text") or "").strip()
        if not text:
            raise HTTPException(422, f"语音卡片 {node['id']} 缺少语音文本")
        model_key = str(d.get("model") or "")
        try:
            listed = (await self.audio.models()).get("models") or []
        except GenError as exc:
            raise HTTPException(502, str(exc))
        model_info = next((m for m in listed if m["key"] == model_key), None) if model_key else next((m for m in listed if m.get("installed")), None)
        if not model_info or not model_info.get("installed"):
            raise HTTPException(400, f"音频模型不可用：{model_key}")
        model_key = model_info["key"]
        voice_desc = str(d.get("voiceDesc") or "").strip()
        seed = int(d.get("seed", -1))
        count = max(1, min(4, int(d.get("count") or 1)))
        options = dict((d.get("modelOptions") or {}).get(model_key) or {})
        job_ids = self.runner.submit(
            user=user,
            board=board_id,
            node=node["id"],
            model=f"audio:{model_key}",
            prompt=text,
            refs=[],
            count=count,
            extra={
                "audio": {
                    "model": model_key,
                    "model_name": model_info.get("name") or model_key,
                    "voice_desc": voice_desc,
                    "seed": seed,
                    "stream_preview": False,
                    "options": options,
                },
                "server_writeback": True,
            },
        )
        gen_spec = {
            "kind": "audio",
            "model": model_key,
            "text": text,
            "voiceDesc": voice_desc,
            "seed": seed,
            "streamPreview": False,
            "options": options,
        }
        return {
            "kind": "audio",
            "job_ids": job_ids,
            "gen_spec": gen_spec,
            "prompt_display": text,
            "ratio": "16:9",
            "size": "",
            "notice": "",
        }

    async def run_cards(self, user: str, board_id: str, node_ids: list[str]) -> dict[str, Any]:
        board = self.store.get_board(user, board_id)
        if not board:
            raise HTTPException(404, "画板不存在")
        data = board.get("data") if isinstance(board.get("data"), dict) else {}
        nodes = list(data.get("nodes") or [])
        edges = list(data.get("edges") or [])
        if not node_ids:
            raise HTTPException(400, "请提供要运行的 node_ids")

        runs: list[dict[str, Any]] = []
        latest_rev = int(board.get("rev") or 0)
        for nid in node_ids:
            card = next((n for n in nodes if n.get("id") == nid), None)
            if not card:
                raise HTTPException(404, f"节点不存在：{nid}")
            ntype = card.get("type")
            if ntype == "gen":
                sub = await self._submit_image_card(user, board_id, card, nodes, edges)
            elif ntype == "vgen":
                sub = await self._submit_video_card(user, board_id, card, nodes, edges)
            elif ntype == "agen":
                sub = await self._submit_audio_card(user, board_id, card)
            else:
                raise HTTPException(400, f"节点 {nid}（类型 {ntype}）不是可生成的卡片")

            mut = attach_placeholders_mutation(
                card_id=nid,
                job_ids=sub["job_ids"],
                kind=sub["kind"],
                gen_spec=sub["gen_spec"],
                prompt_display=sub["prompt_display"],
                ratio=sub["ratio"],
                size=sub["size"],
                notice=sub["notice"],
            )
            new_rev, placeholders = mutate_board(self.store, user, board_id, mut)
            if new_rev is not None:
                latest_rev = new_rev
            runs.append({
                "node_id": nid,
                "kind": sub["kind"],
                "jobs": sub["job_ids"],
                "placeholders": placeholders or [],
            })
            # Refresh local snapshot for next card's layout calculations
            refreshed = self.store.get_board(user, board_id)
            if refreshed and isinstance(refreshed.get("data"), dict):
                nodes = list(refreshed["data"].get("nodes") or [])
                edges = list(refreshed["data"].get("edges") or [])

        return {"board_id": board_id, "rev": latest_rev, "runs": runs}

    def upload_image_base64(self, user: str, data_base64: str) -> dict[str, Any]:
        raw_str = (data_base64 or "").strip()
        if raw_str.startswith("data:") and "," in raw_str:
            raw_str = raw_str.split(",", 1)[1]
        try:
            raw = base64.b64decode(raw_str, validate=True)
        except Exception:
            raise HTTPException(400, "无效的 base64 图片数据")
        try:
            info = save_image_bytes(self.settings, self.store, raw)
            self.store.record_user_asset(user, info["id"])
            return info
        except AssetError as exc:
            raise HTTPException(400, str(exc))

    def _format_jobs(self, user: str, wanted: list[str]) -> list[dict[str, Any]]:
        rows = [j for j in self.store.get_jobs(wanted) if j["user"] == user]
        out: list[dict[str, Any]] = []
        now = time.time()
        for j in rows:
            item = {k: j[k] for k in ("id", "board", "node", "status", "progress", "error", "result_asset", "model")}
            ex = j["extra"]
            if ex.get("audio"):
                item["kind"] = "audio"
            else:
                item["kind"] = (ex.get("cloud") or {}).get("kind", "video") if ex.get("cloud") else "image"
            pct = job_percent(j, now)
            if pct > 0:
                item["progress"] = f"{pct}%"
            asset = self.store.get_asset(j["result_asset"]) if j["result_asset"] else None
            item["result_w"], item["result_h"] = (asset["w"], asset["h"]) if asset else (None, None)
            if item["result_asset"]:
                item["asset_url"] = f"/api/assets/{item['result_asset']}"
            out.append(item)
        return out

    async def get_jobs(self, user: str, job_ids: list[str], wait_seconds: float = 0.0) -> dict[str, Any]:
        wanted = [i.strip() for i in job_ids if re.fullmatch(r"[0-9a-f]{16}", (i or "").strip())][:64]
        wait = max(0.0, min(30.0, float(wait_seconds or 0.0)))
        deadline = time.monotonic() + wait
        while True:
            items = self._format_jobs(user, wanted)
            if not wait or not items or all(j["status"] in FINAL_STATUSES for j in items) or time.monotonic() >= deadline:
                return {"jobs": items, "all_finished": all(j["status"] in FINAL_STATUSES for j in items)}
            await asyncio.sleep(0.3)


# ---- MCP Tool Definitions
MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "list_users",
        "description": "List all users on Flow Canvas. Use this first if no user is configured.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "list_models",
        "description": "List available image, video, and audio generation models for a user.",
        "inputSchema": {
            "type": "object",
            "properties": {"user": {"type": "string", "description": "Optional user name or UUID (overrides header/query)."}},
            "additionalProperties": False,
        },
    },
    {
        "name": "list_boards",
        "description": "List all canvas boards belonging to the user.",
        "inputSchema": {
            "type": "object",
            "properties": {"user": {"type": "string", "description": "Optional user name or UUID."}},
            "additionalProperties": False,
        },
    },
    {
        "name": "create_board",
        "description": "Create a new canvas board, optionally populating it with cards/edges and running generation in one call.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user": {"type": "string", "description": "Optional user name or UUID."},
                "name": {"type": "string", "description": "Board title."},
                "cards": {
                    "type": "array",
                    "description": "Optional initial cards (type: gen | vgen | agen | image | refset).",
                    "items": {"type": "object"},
                },
                "edges": {
                    "type": "array",
                    "description": "Optional edges [{source, target}] connecting nodes.",
                    "items": {
                        "type": "object",
                        "properties": {"source": {"type": "string"}, "target": {"type": "string"}},
                        "required": ["source", "target"],
                    },
                },
                "auto_run": {"type": "boolean", "description": "If true, immediately trigger generation for created gen/vgen/agen cards and auto-write results back to the board."},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_board",
        "description": "Get a compact summary of a board's nodes, edges, and job statuses.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user": {"type": "string"},
                "board_id": {"type": "string", "description": "Target board ID."},
            },
            "required": ["board_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "add_cards",
        "description": "Batch add generation cards (gen/vgen/agen), image nodes, refsets, and edges to an existing board with automatic non-overlapping layout. Optionally auto_run generation.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user": {"type": "string"},
                "board_id": {"type": "string"},
                "cards": {
                    "type": "array",
                    "description": "List of card specs. Each card supports: id (optional alias), type (gen|vgen|agen|image|refset), prompt, model, ratio, size, quality, count, ref_node_ids, ref_assets, x, y, auto_run.",
                    "items": {"type": "object"},
                },
                "edges": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"source": {"type": "string"}, "target": {"type": "string"}},
                        "required": ["source", "target"],
                    },
                },
                "auto_run": {"type": "boolean", "description": "Immediately run all newly added generation cards."},
            },
            "required": ["board_id", "cards"],
            "additionalProperties": False,
        },
    },
    {
        "name": "update_card",
        "description": "Update properties (prompt, model, ratio, size, count, x, y, etc.) of an existing card on a board.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user": {"type": "string"},
                "board_id": {"type": "string"},
                "node_id": {"type": "string"},
                "patch": {"type": "object", "description": "Fields to update: prompt, model, ratio, size, quality, count, text, voice_desc, x, y."},
            },
            "required": ["board_id", "node_id", "patch"],
            "additionalProperties": False,
        },
    },
    {
        "name": "delete_nodes",
        "description": "Delete one or more nodes (and their connected edges) from a board.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user": {"type": "string"},
                "board_id": {"type": "string"},
                "node_ids": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["board_id", "node_ids"],
            "additionalProperties": False,
        },
    },
    {
        "name": "run_cards",
        "description": "Trigger generation for one or more existing gen/vgen/agen cards on a board. Results are automatically written back to the board when complete.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user": {"type": "string"},
                "board_id": {"type": "string"},
                "node_ids": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["board_id", "node_ids"],
            "additionalProperties": False,
        },
    },
    {
        "name": "upload_image_base64",
        "description": "Upload a base64-encoded image (or data URI) to Flow Canvas and return its asset id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user": {"type": "string"},
                "data_base64": {"type": "string", "description": "Base64-encoded image bytes or data:image/... URI."},
            },
            "required": ["data_base64"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_jobs",
        "description": "Check status and result asset IDs of jobs. Supports optional wait_seconds (up to 30s) to wait until jobs finish.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user": {"type": "string"},
                "job_ids": {"type": "array", "items": {"type": "string"}},
                "wait_seconds": {"type": "number", "description": "Optional seconds to long-poll (0-30)."},
            },
            "required": ["job_ids"],
            "additionalProperties": False,
        },
    },
]


def register_agent_api(
    app: FastAPI,
    *,
    service: AgentService,
    user_dep: Any,
    resolve_user_value: Callable[[Optional[str]], Optional[str]],
) -> None:
    """Mount /api/agent/* REST routes and the Streamable HTTP /mcp endpoint onto `app`."""
    app.state.agent_service = service

    # ---- Agent REST API
    @app.get("/api/agent/overview")
    async def agent_overview(user: str = user_dep):
        return await service.overview(user)

    @app.get("/api/agent/models")
    async def agent_models(user: str = user_dep):
        return await service.list_models(user)

    @app.get("/api/agent/boards")
    async def agent_list_boards(user: str = user_dep):
        return service.list_boards(user)

    @app.post("/api/agent/boards")
    async def agent_create_board(body: AgentCreateBoardBody, user: str = user_dep):
        return await service.create_board(
            user,
            body.name,
            cards=[c.model_dump(exclude_none=True) for c in body.cards],
            edges=[e.model_dump() for e in body.edges],
            auto_run=body.auto_run,
        )

    @app.get("/api/agent/boards/{board_id}")
    async def agent_get_board(board_id: str, user: str = user_dep):
        return service.get_board(user, board_id)

    @app.post("/api/agent/boards/{board_id}/cards")
    async def agent_add_cards(board_id: str, body: AgentAddCardsBody, user: str = user_dep):
        return await service.add_cards(
            user,
            board_id,
            cards=[c.model_dump(exclude_none=True) for c in body.cards],
            edges=[e.model_dump() for e in body.edges],
            auto_run=body.auto_run,
        )

    @app.patch("/api/agent/boards/{board_id}/nodes/{node_id}")
    async def agent_update_node(board_id: str, node_id: str, body: AgentUpdateNodeBody, user: str = user_dep):
        return service.update_node(user, board_id, node_id, body.model_dump(exclude_none=True))

    @app.delete("/api/agent/boards/{board_id}/nodes")
    async def agent_delete_nodes(board_id: str, body: AgentDeleteNodesBody, user: str = user_dep):
        return service.delete_nodes(user, board_id, body.node_ids)

    @app.post("/api/agent/boards/{board_id}/run")
    async def agent_run_cards(board_id: str, body: AgentRunCardsBody, user: str = user_dep):
        return await service.run_cards(user, board_id, body.node_ids)

    @app.post("/api/agent/assets/from_base64")
    async def agent_upload_base64(body: AgentUploadBase64Body, user: str = user_dep):
        return service.upload_image_base64(user, body.data_base64)

    @app.get("/api/agent/jobs")
    async def agent_get_jobs(ids: str, wait_seconds: float = 0.0, user: str = user_dep):
        return await service.get_jobs(user, ids.split(","), wait_seconds=wait_seconds)

    # ---- Streamable HTTP MCP Endpoint (/mcp)
    def _resolve_mcp_user(request: Request, args: dict[str, Any]) -> str:
        raw = args.get("user") or request.headers.get("x-user") or request.query_params.get("user")
        if raw:
            uid = resolve_user_value(unquote(str(raw)))
            if uid:
                return uid
            raise HTTPException(401, f"找不到用户：{raw}")
        users = service.store.list_users()
        if len(users) == 1:
            return users[0]["id"]
        raise HTTPException(401, "请通过 X-User 请求头、?user= 参数或工具参数 user 指定用户（可先调用 list_users 查看）")

    async def _call_mcp_tool(name: str, args: dict[str, Any], request: Request) -> Any:
        if name == "list_users":
            return service.list_users()
        user = _resolve_mcp_user(request, args)
        if name == "list_models":
            return await service.list_models(user)
        if name == "list_boards":
            return service.list_boards(user)
        if name == "create_board":
            return await service.create_board(
                user,
                str(args.get("name") or "未命名画板"),
                cards=list(args.get("cards") or []),
                edges=list(args.get("edges") or []),
                auto_run=bool(args.get("auto_run", False)),
            )
        if name == "get_board":
            return service.get_board(user, str(args.get("board_id") or ""))
        if name == "add_cards":
            return await service.add_cards(
                user,
                str(args.get("board_id") or ""),
                cards=list(args.get("cards") or []),
                edges=list(args.get("edges") or []),
                auto_run=bool(args.get("auto_run", False)),
            )
        if name == "update_card":
            return service.update_node(
                user,
                str(args.get("board_id") or ""),
                str(args.get("node_id") or ""),
                dict(args.get("patch") or {}),
            )
        if name == "delete_nodes":
            return service.delete_nodes(user, str(args.get("board_id") or ""), list(args.get("node_ids") or []))
        if name == "run_cards":
            return await service.run_cards(user, str(args.get("board_id") or ""), list(args.get("node_ids") or []))
        if name == "upload_image_base64":
            return service.upload_image_base64(user, str(args.get("data_base64") or ""))
        if name == "get_jobs":
            return await service.get_jobs(
                user,
                list(args.get("job_ids") or []),
                wait_seconds=float(args.get("wait_seconds") or 0.0),
            )
        raise KeyError(name)

    def _rpc_result(req_id: Any, result: Any) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def _rpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    async def _handle_rpc_message(msg: dict[str, Any], request: Request) -> tuple[Optional[dict[str, Any]], dict[str, str]]:
        headers: dict[str, str] = {}
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        if method == "notifications/initialized" or (req_id is None and isinstance(method, str) and method.startswith("notifications/")):
            return None, headers
        if method == "initialize":
            req_ver = str(params.get("protocolVersion") or MCP_PROTOCOL_VERSION)
            ver = req_ver if req_ver in SUPPORTED_MCP_VERSIONS else MCP_PROTOCOL_VERSION
            headers["Mcp-Session-Id"] = uuid.uuid4().hex
            return _rpc_result(req_id, {
                "protocolVersion": ver,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "flow-canvas", "version": "1.0.0"},
            }), headers
        if method == "ping":
            return _rpc_result(req_id, {}), headers
        if method == "tools/list":
            return _rpc_result(req_id, {"tools": MCP_TOOLS}), headers
        if method == "tools/call":
            tname = str(params.get("name") or "")
            targs = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            try:
                data = await _call_mcp_tool(tname, targs, request)
                return _rpc_result(req_id, {
                    "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
                    "structuredContent": data,
                    "isError": False,
                }), headers
            except KeyError:
                return _rpc_error(req_id, -32601, f"Unknown tool: {tname}"), headers
            except HTTPException as exc:
                return _rpc_result(req_id, {
                    "content": [{"type": "text", "text": str(exc.detail)}],
                    "isError": True,
                }), headers
            except Exception as exc:
                return _rpc_result(req_id, {
                    "content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}],
                    "isError": True,
                }), headers
        return _rpc_error(req_id, -32601, f"Method not found: {method}"), headers

    @app.post("/mcp")
    async def mcp_post(request: Request):
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse(_rpc_error(None, -32700, "Parse error"), status_code=400)

        if isinstance(payload, list):
            responses = []
            headers: dict[str, str] = {}
            for item in payload:
                if not isinstance(item, dict):
                    responses.append(_rpc_error(None, -32600, "Invalid Request"))
                    continue
                resp, h = await _handle_rpc_message(item, request)
                headers.update(h)
                if resp is not None:
                    responses.append(resp)
            if not responses:
                return Response(status_code=202, headers=headers)
            return JSONResponse(responses, headers=headers)

        if not isinstance(payload, dict):
            return JSONResponse(_rpc_error(None, -32600, "Invalid Request"), status_code=400)
        resp, headers = await _handle_rpc_message(payload, request)
        if resp is None:
            return Response(status_code=202, headers=headers)
        return JSONResponse(resp, headers=headers)

    @app.get("/mcp")
    async def mcp_get(request: Request):
        if "text/event-stream" in (request.headers.get("accept") or ""):
            return Response(status_code=405, headers={"Allow": "POST, DELETE"})
        return {
            "name": "flow-canvas",
            "transport": "streamable-http",
            "endpoint": "/mcp",
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "tools": [t["name"] for t in MCP_TOOLS],
        }

    @app.delete("/mcp")
    async def mcp_delete():
        return Response(status_code=204)
