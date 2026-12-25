"""High-level canvas manipulation & auto-layout service for Agent REST API and MCP."""
from __future__ import annotations

import copy
import re
import threading
import uuid
from typing import Any, Callable, Optional

from .db import BoardConflict, Store
from .rules import SOURCE_NAMES

# Dimensions mirrored from web/src/types.ts & web/src/board/geometry.ts
GEN_WIDTH = 480
GEN_HEIGHT = 280
GEN_EST_HEIGHT = 290
AGEN_WIDTH = 480
AGEN_HEIGHT = 340
IMAGE_WIDTH = 280
RESULT_WIDTH = 540
MAX_CARD_WIDTH = 720
REFSET_WIDTH = 420
REFSET_EST_HEIGHT = 220
VIDEO_WIDTH = 480
AUDIO_WIDTH = 420
AUDIO_HEIGHT = 175

SIZE_LONG = {"1K": 1376, "2K": 2752, "4K": 4096, "6K": 6144}
FINAL_STATUSES = {"done", "failed", "cancelled"}
EDGE_STYLE = {"strokeWidth": 2}
PICTURE_RE = re.compile(r"<Picture\s+(\d+)>", re.IGNORECASE)


def uid(prefix: str) -> str:
    return f"{prefix}{uuid.uuid4().hex[:10]}"


def img_height(w: int, h: int, width: int = IMAGE_WIDTH) -> int:
    w = max(1, int(w or 1024))
    h = max(1, int(h or 1024))
    return max(1, round((width * h) / w))


def result_width(w: int, h: int) -> int:
    long_side = max(int(w or 0), int(h or 0))
    return min(MAX_CARD_WIDTH, round(RESULT_WIDTH * max(1.0, long_side / 2752.0)))


def result_height(w: int, h: int, width: int = RESULT_WIDTH) -> int:
    return img_height(w, h, width)


def ratio_size(ratio: str) -> tuple[int, int]:
    parts = (ratio or "").split(":")
    if len(parts) == 2:
        try:
            w, h = float(parts[0]), float(parts[1])
            if w > 0 and h > 0:
                return max(1, round(w * 100)), max(1, round(h * 100))
        except ValueError:
            pass
    return 1, 1


def video_ratio(ratio: str) -> tuple[int, int]:
    parts = (ratio or "").split(":")
    if len(parts) == 2:
        try:
            w, h = float(parts[0]), float(parts[1])
            if w > 0 and h > 0:
                return max(1, round(w * 100)), max(1, round(h * 100))
        except ValueError:
            pass
    return 16, 9


def node_box(node: dict[str, Any]) -> tuple[float, float]:
    ntype = node.get("type")
    data = node.get("data") if isinstance(node.get("data"), dict) else {}
    w = node.get("width")
    h = node.get("height")
    if ntype == "image":
        bw = float(w or IMAGE_WIDTH)
        bh = float(h or img_height(int(data.get("w") or 1024), int(data.get("h") or 1024), int(bw)))
        return bw, bh
    if ntype == "video":
        bw = float(w or VIDEO_WIDTH)
        bh = float(h or img_height(int(data.get("w") or 16), int(data.get("h") or 9), int(bw)))
        return bw, bh
    if ntype == "audio":
        return float(w or AUDIO_WIDTH), float(h or AUDIO_HEIGHT)
    if ntype == "agen":
        return float(w or AGEN_WIDTH), float(h or AGEN_HEIGHT)
    if ntype == "refset":
        return float(w or REFSET_WIDTH), float(h or REFSET_EST_HEIGHT)
    return float(w or GEN_WIDTH), float(h or GEN_EST_HEIGHT)


def find_free(nodes: list[dict[str, Any]], x: float, y: float, w: float, h: float, gap: float = 24.0) -> dict[str, float]:
    """Nudge a box downward until it no longer overlaps any existing node (matches web/src/board/geometry.ts)."""
    cx, cy = float(x), float(y)
    for _ in range(120):
        hit = None
        for n in nodes:
            pos = n.get("position") or {}
            nx, ny = float(pos.get("x") or 0), float(pos.get("y") or 0)
            nw, nh = node_box(n)
            if cx < nx + nw + gap and cx + w + gap > nx and cy < ny + nh + gap and cy + h + gap > ny:
                hit = (ny, nh)
                break
        if hit is None:
            return {"x": round(cx, 1), "y": round(cy, 1)}
        cy = hit[0] + hit[1] + gap
    return {"x": round(cx, 1), "y": round(cy, 1)}


def _ensure_board_data(raw: Any) -> dict[str, Any]:
    data = dict(raw) if isinstance(raw, dict) else {}
    nodes = list(data.get("nodes") or [])
    edges = list(data.get("edges") or [])
    viewport = data.get("viewport") if isinstance(data.get("viewport"), dict) else {"x": 0, "y": 0, "zoom": 1}
    return {"nodes": nodes, "edges": edges, "viewport": viewport}


class AgentChangeLog:
    """In-memory ring buffer of Agent/server-originated board revisions so an active browser
    writer can seamlessly merge with concurrent Agent edits instead of hitting a false 409 lock-lost."""

    def __init__(self, max_per_board: int = 50):
        self._lock = threading.Lock()
        self._max = max_per_board
        self._by_board: dict[tuple[str, str], list[dict[str, Any]]] = {}

    def record(self, user: str, board_id: str, prev_rev: int, new_rev: int, before: dict[str, Any], after: dict[str, Any]) -> None:
        b_nodes = {n["id"]: n for n in (before.get("nodes") or []) if isinstance(n, dict) and n.get("id")}
        a_nodes = {n["id"]: n for n in (after.get("nodes") or []) if isinstance(n, dict) and n.get("id")}
        b_edges = {e["id"]: e for e in (before.get("edges") or []) if isinstance(e, dict) and e.get("id")}
        a_edges = {e["id"]: e for e in (after.get("edges") or []) if isinstance(e, dict) and e.get("id")}

        added_nodes = [copy.deepcopy(n) for nid, n in a_nodes.items() if nid not in b_nodes]
        deleted_node_ids = [nid for nid in b_nodes if nid not in a_nodes]
        updated_nodes = []
        for nid, n in a_nodes.items():
            if nid in b_nodes and n != b_nodes[nid]:
                pos_changed = n.get("position") != b_nodes[nid].get("position")
                updated_nodes.append({"node": copy.deepcopy(n), "pos_changed": pos_changed})

        added_edges = [copy.deepcopy(e) for eid, e in a_edges.items() if eid not in b_edges]
        deleted_edge_ids = [eid for eid in b_edges if eid not in a_edges]

        entry = {
            "prev_rev": prev_rev,
            "rev": new_rev,
            "added_nodes": added_nodes,
            "updated_nodes": updated_nodes,
            "deleted_node_ids": deleted_node_ids,
            "added_edges": added_edges,
            "deleted_edge_ids": deleted_edge_ids,
        }
        key = (user, board_id)
        with self._lock:
            buf = self._by_board.setdefault(key, [])
            buf.append(entry)
            if len(buf) > self._max:
                del buf[:-self._max]

    def merge_onto(
        self,
        user: str,
        board_id: str,
        base_rev: int,
        current_rev: int,
        client_data: dict[str, Any],
    ) -> Optional[dict[str, Any]]:
        """If every revision between base_rev and current_rev came from the Agent/server,
        replay those deltas onto client_data and return the merged board; otherwise return None."""
        if base_rev >= current_rev:
            return None
        with self._lock:
            buf = list(self._by_board.get((user, board_id)) or [])
        by_prev = {e["prev_rev"]: e for e in buf}
        chain: list[dict[str, Any]] = []
        cur = base_rev
        while cur < current_rev:
            step = by_prev.get(cur)
            if not step or step["rev"] <= cur:
                return None
            chain.append(step)
            cur = step["rev"]
        if cur != current_rev:
            return None

        merged = _ensure_board_data(copy.deepcopy(client_data))
        nodes: list[dict[str, Any]] = merged["nodes"]
        edges: list[dict[str, Any]] = merged["edges"]

        for step in chain:
            del_n = set(step["deleted_node_ids"])
            del_e = set(step["deleted_edge_ids"])
            if del_n:
                nodes = [n for n in nodes if n.get("id") not in del_n]
                edges = [e for e in edges if e.get("source") not in del_n and e.get("target") not in del_n]
            if del_e:
                edges = [e for e in edges if e.get("id") not in del_e]

            existing_nids = {n.get("id") for n in nodes}
            for an in step["added_nodes"]:
                if an.get("id") not in existing_nids:
                    nodes.append(copy.deepcopy(an))
                    existing_nids.add(an.get("id"))

            for upd in step["updated_nodes"]:
                un = upd["node"]
                uid_ = un.get("id")
                for idx, cur_n in enumerate(nodes):
                    if cur_n.get("id") == uid_:
                        patched = copy.deepcopy(un)
                        if not upd["pos_changed"] and cur_n.get("position") is not None:
                            patched["position"] = copy.deepcopy(cur_n["position"])
                        nodes[idx] = patched
                        break

            for ae in step["added_edges"]:
                if not any(
                    e.get("id") == ae.get("id")
                    or (e.get("source") == ae.get("source") and e.get("target") == ae.get("target") and e.get("className") == ae.get("className"))
                    for e in edges
                ):
                    edges.append(copy.deepcopy(ae))

        merged["nodes"] = nodes
        merged["edges"] = edges
        return merged


AGENT_CHANGE_LOG = AgentChangeLog()


def mutate_board(
    store: Store,
    user: str,
    board_id: str,
    mutator: Callable[[dict[str, Any]], Any],
    max_retries: int = 6,
    change_log: Optional[AgentChangeLog] = AGENT_CHANGE_LOG,
) -> tuple[Optional[int], Any]:
    """Read-modify-write a board with optimistic concurrency retry on BoardConflict."""
    for _ in range(max_retries):
        board = store.get_board(user, board_id)
        if not board:
            return None, None
        base_rev = int(board.get("rev") or 0)
        data = _ensure_board_data(board.get("data"))
        before = copy.deepcopy(data) if change_log is not None else None
        result = mutator(data)
        try:
            new_rev = store.save_board(user, board_id, data, base_rev=base_rev)
            if new_rev is not None and change_log is not None and before is not None:
                change_log.record(user, board_id, base_rev, new_rev, before, data)
            return new_rev, result
        except BoardConflict:
            continue
    raise BoardConflict("画板并发修改冲突，请重试")


def collect_refs(gen_id: str, nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """References wired into a generation card in edge order (matches web/src/board/refs.ts)."""
    by_id = {n["id"]: n for n in nodes if isinstance(n, dict) and n.get("id")}
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for e in edges:
        if e.get("target") != gen_id:
            continue
        src = by_id.get(e.get("source"))
        if not src:
            continue
        d = src.get("data") if isinstance(src.get("data"), dict) else {}
        if src.get("type") == "image" and d.get("assetId"):
            key = f"n:{src['id']}"
            if key not in seen:
                seen.add(key)
                out.append({
                    "key": key,
                    "assetId": d["assetId"],
                    "w": int(d.get("w") or 1024),
                    "h": int(d.get("h") or 1024),
                    "note": (d.get("prompt") or "")[:24] or None,
                })
        elif src.get("type") == "refset":
            for s in d.get("slots") or []:
                if s.get("assetId") and s.get("id"):
                    key = f"s:{s['id']}"
                    if key not in seen:
                        seen.add(key)
                        out.append({
                            "key": key,
                            "assetId": s["assetId"],
                            "w": int(s.get("w") or 1024),
                            "h": int(s.get("h") or 1024),
                            "note": s.get("name"),
                        })
    return out


def prepare_refs(
    node: dict[str, Any],
    nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    only_refs: Optional[bool] = None,
) -> dict[str, Any]:
    """Order reference pictures and renumber <Picture N> tags to match submitted refs."""
    data = node.get("data") if isinstance(node.get("data"), dict) else {}
    connected = collect_refs(node["id"], nodes, edges)
    known = list(data.get("refIds") or [])
    all_keys = known + [r["key"] for r in connected if r["key"] not in known]
    by_key = {r["key"]: r for r in connected}
    numbered = [by_key.get(k) for k in all_keys]

    raw_prompt = str(data.get("prompt") or "")
    mentioned = {int(m.group(1)) for m in PICTURE_RE.finditer(raw_prompt)}
    use_only = bool(data.get("onlyRefs")) if only_refs is None else bool(only_refs)

    refs: list[str] = []
    ref_metas: list[dict[str, Any]] = []
    position: dict[int, int] = {}
    for idx, r in enumerate(numbered):
        if not r:
            continue
        if use_only and (idx + 1) not in mentioned:
            continue
        aid = r["assetId"]
        if aid not in refs:
            refs.append(aid)
            meta: dict[str, Any] = {"assetId": aid, "w": r["w"] or 1024, "h": r["h"] or 1024}
            if r.get("note"):
                meta["name"] = r["note"]
            ref_metas.append(meta)
            pos = len(refs)
        else:
            pos = refs.index(aid) + 1
        position[idx + 1] = pos

    dropped = 0

    def _replace(match: re.Match[str]) -> str:
        nonlocal dropped
        p = position.get(int(match.group(1)))
        if not p:
            dropped += 1
            return ""
        return f"<Picture {p}>"

    prompt = PICTURE_RE.sub(_replace, raw_prompt.strip())
    return {"refs": refs, "ref_metas": ref_metas, "prompt": prompt, "dropped": dropped, "ref_ids": all_keys}


def summarize_board(board: dict[str, Any]) -> dict[str, Any]:
    """Return a concise, token-efficient summary of a board for an Agent."""
    data = _ensure_board_data(board.get("data"))
    nodes_out: list[dict[str, Any]] = []
    for n in data["nodes"]:
        if not isinstance(n, dict):
            continue
        ntype = n.get("type")
        d = n.get("data") if isinstance(n.get("data"), dict) else {}
        item: dict[str, Any] = {
            "id": n.get("id"),
            "type": ntype,
            "position": n.get("position") or {"x": 0, "y": 0},
        }
        if ntype == "gen":
            item.update({
                "model": d.get("model") or "",
                "prompt": d.get("prompt") or "",
                "ratio": d.get("ratio") or "16:9",
                "size": d.get("size") or "1K",
                "quality": d.get("quality") or "",
                "count": int(d.get("count") or 1),
                "jobs": d.get("jobs") or [],
            })
        elif ntype == "vgen":
            item.update({
                "model": d.get("model") or "",
                "prompt": d.get("prompt") or "",
                "ratio": d.get("ratio") or "",
                "resolution": d.get("resolution") or "",
                "duration": int(d.get("duration") or 0),
                "sound": bool(d.get("sound", True)),
                "mode": d.get("mode") or "auto",
                "count": int(d.get("count") or 1),
                "jobs": d.get("jobs") or [],
            })
        elif ntype == "agen":
            item.update({
                "model": d.get("model") or "",
                "text": d.get("text") or "",
                "voice_desc": d.get("voiceDesc") or "",
                "count": int(d.get("count") or 1),
                "jobs": d.get("jobs") or [],
            })
        elif ntype == "image":
            item.update({
                "asset_id": d.get("assetId") or "",
                "w": d.get("w"),
                "h": d.get("h"),
                "label": d.get("label") or "",
                "pending": bool(d.get("pending")),
                "job_id": d.get("jobId"),
                "status": d.get("status"),
                "error": d.get("error"),
            })
        elif ntype == "video":
            item.update({
                "asset_id": d.get("assetId") or "",
                "w": d.get("w"),
                "h": d.get("h"),
                "label": d.get("label") or "",
                "pending": bool(d.get("pending")),
                "job_id": d.get("jobId"),
                "status": d.get("status"),
                "error": d.get("error"),
            })
        elif ntype == "audio":
            item.update({
                "asset_id": d.get("assetId") or "",
                "duration": d.get("duration"),
                "label": d.get("label") or "",
                "pending": bool(d.get("pending")),
                "job_id": d.get("jobId"),
                "status": d.get("status"),
                "error": d.get("error"),
            })
        elif ntype == "refset":
            item["slots"] = [
                {"id": s.get("id"), "asset_id": s.get("assetId") or "", "name": s.get("name") or ""}
                for s in (d.get("slots") or [])
                if isinstance(s, dict)
            ]
        nodes_out.append(item)

    edges_out = [
        {
            "id": e.get("id"),
            "source": e.get("source"),
            "target": e.get("target"),
            **({"kind": "output"} if e.get("className") == "out" else {"kind": "ref"}),
        }
        for e in data["edges"]
        if isinstance(e, dict)
    ]
    return {
        "id": board["id"],
        "name": board["name"],
        "rev": int(board.get("rev") or 0),
        "updated": board.get("updated"),
        "node_count": len(nodes_out),
        "edge_count": len(edges_out),
        "nodes": nodes_out,
        "edges": edges_out,
    }


def make_edge(source: str, target: str, edge_id: Optional[str] = None, out: bool = False) -> dict[str, Any]:
    e: dict[str, Any] = {"id": edge_id or uid("e"), "source": source, "target": target, "style": dict(EDGE_STYLE)}
    if out:
        e["className"] = "out"
    return e


def _default_anchor(nodes: list[dict[str, Any]]) -> tuple[float, float]:
    if not nodes:
        return 120.0, 120.0
    max_y = max((float((n.get("position") or {}).get("y") or 0) + node_box(n)[1]) for n in nodes)
    min_x = min(float((n.get("position") or {}).get("x") or 0) for n in nodes)
    return min_x, max_y + 80.0


def build_cards_mutation(
    store: Store,
    cards: list[dict[str, Any]],
    edges_spec: list[dict[str, Any]],
    default_image_model: str = "",
    default_video_model: str = "",
    default_audio_model: str = "",
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """Build a board mutator that inserts a batch of cards & edges with automatic non-overlapping layout."""

    def _mutate(data: dict[str, Any]) -> dict[str, Any]:
        nodes: list[dict[str, Any]] = data["nodes"]
        edges: list[dict[str, Any]] = data["edges"]
        created_nodes: list[dict[str, Any]] = []
        created_edges: list[dict[str, Any]] = []
        alias_map: dict[str, str] = {}

        base_x, cur_y = _default_anchor(nodes)
        existing_ids = {n.get("id") for n in nodes}

        def _alloc_id(prefix: str, requested: Optional[str]) -> str:
            if requested and requested not in existing_ids:
                existing_ids.add(requested)
                return requested
            nid = uid(prefix)
            while nid in existing_ids:
                nid = uid(prefix)
            existing_ids.add(nid)
            return nid

        def _add_edge_unique(src: str, tgt: str) -> None:
            if any(e.get("source") == src and e.get("target") == tgt for e in edges):
                return
            edge = make_edge(src, tgt)
            edges.append(edge)
            created_edges.append(edge)

        for spec in cards:
            ctype = str(spec.get("type") or "gen").lower()
            req_id = spec.get("id")
            has_pos = spec.get("x") is not None or spec.get("y") is not None

            if ctype == "image":
                aid = str(spec.get("asset_id") or "")
                asset = store.get_asset(aid) if aid else None
                if not asset:
                    raise ValueError(f"图片素材不存在：{aid}")
                w, h = int(asset.get("w") or 1024), int(asset.get("h") or 1024)
                cw = int(spec.get("width") or IMAGE_WIDTH)
                ch = img_height(w, h, cw)
                nid = _alloc_id("i", req_id)
                if req_id:
                    alias_map[req_id] = nid
                pos = (
                    {"x": float(spec.get("x") or 0), "y": float(spec.get("y") or 0)}
                    if has_pos
                    else find_free(nodes, base_x, cur_y, cw, ch)
                )
                node = {
                    "id": nid,
                    "type": "image",
                    "position": pos,
                    "width": cw,
                    "height": ch,
                    "data": {
                        "assetId": aid,
                        "w": w,
                        "h": h,
                        **({"label": spec["label"]} if spec.get("label") else {}),
                        **({"prompt": spec["prompt"]} if spec.get("prompt") else {}),
                    },
                }
                nodes.append(node)
                created_nodes.append(node)
                if not has_pos:
                    cur_y = pos["y"] + ch + 40
                continue

            if ctype == "refset":
                asset_ids = list(spec.get("assets") or [])
                slots = []
                for aid in asset_ids:
                    asset = store.get_asset(str(aid))
                    if not asset:
                        raise ValueError(f"参考图素材不存在：{aid}")
                    slots.append({
                        "id": uid("s"),
                        "assetId": str(aid),
                        "w": int(asset.get("w") or 1024),
                        "h": int(asset.get("h") or 1024),
                    })
                nid = _alloc_id("r", req_id)
                if req_id:
                    alias_map[req_id] = nid
                pos = (
                    {"x": float(spec.get("x") or 0), "y": float(spec.get("y") or 0)}
                    if has_pos
                    else find_free(nodes, base_x, cur_y, REFSET_WIDTH, REFSET_EST_HEIGHT)
                )
                node = {
                    "id": nid,
                    "type": "refset",
                    "position": pos,
                    "width": REFSET_WIDTH,
                    "height": REFSET_EST_HEIGHT,
                    "data": {"slots": slots},
                }
                nodes.append(node)
                created_nodes.append(node)
                if not has_pos:
                    cur_y = pos["y"] + REFSET_EST_HEIGHT + 40
                continue

            if ctype in ("gen", "vgen", "agen"):
                prefix = "g" if ctype == "gen" else "vg" if ctype == "vgen" else "ag"
                cw = AGEN_WIDTH if ctype == "agen" else GEN_WIDTH
                ch = AGEN_HEIGHT if ctype == "agen" else GEN_HEIGHT
                nid = _alloc_id(prefix, req_id)
                if req_id:
                    alias_map[req_id] = nid

                # If inline ref_assets are supplied, materialize an image or refset node to the left and wire it
                ref_assets = [str(a) for a in (spec.get("ref_assets") or []) if a]
                ref_node_ids = [alias_map.get(str(r), str(r)) for r in (spec.get("ref_node_ids") or []) if r]

                card_x = float(spec["x"]) if spec.get("x") is not None else (base_x + (IMAGE_WIDTH + 120 if ref_assets else 0))
                card_y = float(spec["y"]) if spec.get("y") is not None else cur_y
                pos = {"x": card_x, "y": card_y} if has_pos else find_free(nodes, card_x, card_y, cw, max(ch, GEN_EST_HEIGHT))

                if ref_assets and ctype in ("gen", "vgen"):
                    if len(ref_assets) == 1:
                        asset = store.get_asset(ref_assets[0])
                        if not asset:
                            raise ValueError(f"参考图素材不存在：{ref_assets[0]}")
                        aw, ah = int(asset.get("w") or 1024), int(asset.get("h") or 1024)
                        ih = img_height(aw, ah, IMAGE_WIDTH)
                        img_id = _alloc_id("i", None)
                        img_pos = find_free(nodes, pos["x"] - IMAGE_WIDTH - 100, pos["y"], IMAGE_WIDTH, ih)
                        img_node = {
                            "id": img_id,
                            "type": "image",
                            "position": img_pos,
                            "width": IMAGE_WIDTH,
                            "height": ih,
                            "data": {"assetId": ref_assets[0], "w": aw, "h": ah},
                        }
                        nodes.append(img_node)
                        created_nodes.append(img_node)
                        ref_node_ids.append(img_id)
                    else:
                        slots = []
                        for aid in ref_assets:
                            asset = store.get_asset(aid)
                            if not asset:
                                raise ValueError(f"参考图素材不存在：{aid}")
                            slots.append({
                                "id": uid("s"),
                                "assetId": aid,
                                "w": int(asset.get("w") or 1024),
                                "h": int(asset.get("h") or 1024),
                            })
                        rs_id = _alloc_id("r", None)
                        rs_pos = find_free(nodes, pos["x"] - REFSET_WIDTH - 100, pos["y"], REFSET_WIDTH, REFSET_EST_HEIGHT)
                        rs_node = {
                            "id": rs_id,
                            "type": "refset",
                            "position": rs_pos,
                            "width": REFSET_WIDTH,
                            "height": REFSET_EST_HEIGHT,
                            "data": {"slots": slots},
                        }
                        nodes.append(rs_node)
                        created_nodes.append(rs_node)
                        ref_node_ids.append(rs_id)

                if ctype == "gen":
                    node_data: dict[str, Any] = {
                        "prompt": str(spec.get("prompt") or ""),
                        "model": str(spec.get("model") or default_image_model),
                        "ratio": str(spec.get("ratio") or "16:9"),
                        "size": str(spec.get("size") or "1K"),
                        "quality": str(spec.get("quality") or ""),
                        "count": max(1, min(8, int(spec.get("count") or 1))),
                        "jobs": [],
                        "handled": [],
                        "onlyRefs": bool(spec.get("only_refs", False)),
                    }
                elif ctype == "vgen":
                    node_data = {
                        "prompt": str(spec.get("prompt") or ""),
                        "model": str(spec.get("model") or default_video_model),
                        "ratio": str(spec.get("ratio") or "16:9"),
                        "resolution": str(spec.get("resolution") or ""),
                        "duration": max(0, int(spec.get("duration") or 0)),
                        "sound": bool(spec.get("sound", True)),
                        "mode": "reference" if spec.get("mode") == "reference" else "auto",
                        "count": max(1, min(4, int(spec.get("count") or 1))),
                        "jobs": [],
                        "handled": [],
                        "onlyRefs": bool(spec.get("only_refs", False)),
                    }
                else:
                    node_data = {
                        "text": str(spec.get("text") or spec.get("prompt") or ""),
                        "voiceDesc": str(spec.get("voice_desc") or ""),
                        "model": str(spec.get("model") or default_audio_model),
                        "seed": int(spec.get("seed", -1)),
                        "streamPreview": False,
                        "count": max(1, min(4, int(spec.get("count") or 1))),
                        "modelOptions": {str(spec.get("model") or default_audio_model): dict(spec.get("options") or {})}
                        if spec.get("options")
                        else {},
                        "jobs": [],
                        "handled": [],
                    }

                node = {
                    "id": nid,
                    "type": ctype,
                    "position": pos,
                    "width": cw,
                    "height": ch,
                    "data": node_data,
                }
                nodes.append(node)
                created_nodes.append(node)

                if ctype in ("gen", "vgen"):
                    for r_id in ref_node_ids:
                        if any(n.get("id") == r_id for n in nodes):
                            _add_edge_unique(r_id, nid)
                    # Record stable refIds matching frontend numbering
                    refs_now = collect_refs(nid, nodes, edges)
                    if refs_now:
                        node["data"]["refIds"] = [r["key"] for r in refs_now]

                if not has_pos:
                    cur_y = pos["y"] + max(ch, GEN_EST_HEIGHT) + 60
                continue

            raise ValueError(f"不支持的节点类型：{ctype}")

        # Explicit edges
        node_ids_now = {n.get("id") for n in nodes}
        for es in edges_spec:
            src = alias_map.get(str(es.get("source") or ""), str(es.get("source") or ""))
            tgt = alias_map.get(str(es.get("target") or ""), str(es.get("target") or ""))
            if src not in node_ids_now or tgt not in node_ids_now:
                raise ValueError(f"连线端点不存在：{src} -> {tgt}")
            _add_edge_unique(src, tgt)
            # Refresh refIds on target generation card if applicable
            tgt_node = next((n for n in nodes if n.get("id") == tgt), None)
            if tgt_node and tgt_node.get("type") in ("gen", "vgen"):
                refs_now = collect_refs(tgt, nodes, edges)
                known = list((tgt_node.get("data") or {}).get("refIds") or [])
                for r in refs_now:
                    if r["key"] not in known:
                        known.append(r["key"])
                if known:
                    tgt_node["data"]["refIds"] = known

        return {
            "nodes": created_nodes,
            "edges": created_edges,
            "alias_map": alias_map,
        }

    return _mutate


def attach_placeholders_mutation(
    card_id: str,
    job_ids: list[str],
    kind: str,
    gen_spec: dict[str, Any],
    prompt_display: str = "",
    ratio: str = "16:9",
    size: str = "1K",
    notice: str = "",
) -> Callable[[dict[str, Any]], list[str]]:
    """Attach queued job entries to a card and create pending result placeholder nodes to its right."""

    def _mutate(data: dict[str, Any]) -> list[str]:
        nodes: list[dict[str, Any]] = data["nodes"]
        edges: list[dict[str, Any]] = data["edges"]
        card = next((n for n in nodes if n.get("id") == card_id), None)
        if not card:
            return []
        cd = card.setdefault("data", {})
        keep_jobs = [j for j in (cd.get("jobs") or []) if j.get("status") not in FINAL_STATUSES]
        cd["jobs"] = keep_jobs + [{"id": jid, "status": "queued", "progress": ""} for jid in job_ids]
        handled = list(cd.get("handled") or [])
        for jid in job_ids:
            if jid not in handled:
                handled.append(jid)
        cd["handled"] = handled
        if notice:
            cd["notice"] = notice

        cpos = card.get("position") or {"x": 0, "y": 0}
        cw, _ = node_box(card)
        placeholder_ids: list[str] = []

        for jid in job_ids:
            if kind == "image":
                pid = f"img_{jid}"
                rw, rh = ratio_size(ratio)
                pw = result_width(SIZE_LONG.get(size, 2752), 0)
                ph = result_height(rw, rh, pw)
                spot = find_free(nodes, float(cpos.get("x") or 0) + cw + 110, float(cpos.get("y") or 0), pw, ph + 40)
                pnode = {
                    "id": pid,
                    "type": "image",
                    "position": spot,
                    "width": pw,
                    "height": ph,
                    "data": {
                        "assetId": "",
                        "w": rw,
                        "h": rh,
                        "prompt": prompt_display,
                        "genSpec": gen_spec,
                        "pending": True,
                        "jobId": jid,
                        "status": "queued",
                        "progress": "",
                    },
                }
            elif kind == "video":
                pid = f"vid_{jid}"
                rw, rh = video_ratio(ratio)
                pw = VIDEO_WIDTH
                ph = img_height(rw, rh, pw)
                spot = find_free(nodes, float(cpos.get("x") or 0) + cw + 110, float(cpos.get("y") or 0), pw, ph + 40)
                pnode = {
                    "id": pid,
                    "type": "video",
                    "position": spot,
                    "width": pw,
                    "height": ph,
                    "data": {
                        "assetId": "",
                        "w": rw,
                        "h": rh,
                        "prompt": prompt_display,
                        "genSpec": gen_spec,
                        "pending": True,
                        "jobId": jid,
                        "status": "queued",
                        "progress": "",
                    },
                }
            else:
                pid = f"aud_{jid}"
                pw, ph = AUDIO_WIDTH, AUDIO_HEIGHT
                spot = find_free(nodes, float(cpos.get("x") or 0) + cw + 110, float(cpos.get("y") or 0), pw, ph + 40)
                pnode = {
                    "id": pid,
                    "type": "audio",
                    "position": spot,
                    "width": pw,
                    "height": ph,
                    "data": {
                        "assetId": "",
                        "text": prompt_display,
                        "voiceDesc": gen_spec.get("voiceDesc") or "",
                        "genSpec": gen_spec,
                        "pending": True,
                        "jobId": jid,
                        "status": "queued",
                        "progress": "",
                    },
                }
            nodes.append(pnode)
            edges.append(make_edge(card_id, pid, edge_id=f"out_{jid}", out=True))
            placeholder_ids.append(pid)
        return placeholder_ids

    return _mutate


def apply_job_to_board(store: Store, job_id: str) -> bool:
    """Write a finished/failed/cancelled server_writeback job's result directly back into its board."""
    job = store.get_job(job_id)
    if not job:
        return False
    extra = job.get("extra") or {}
    if not extra.get("server_writeback"):
        return False
    board_id = job.get("board")
    card_id = job.get("node")
    user = job.get("user")
    if not board_id or not card_id or not user:
        return False

    status = job.get("status")
    progress = job.get("progress") or ""
    error = job.get("error")
    result_asset = job.get("result_asset")
    result_files = extra.get("result_files")

    if extra.get("audio"):
        kind = "audio"
        ameta = extra.get("audio_meta") or {}
        label = ameta.get("model_name") or extra["audio"].get("model_name") or extra["audio"].get("model") or "本地语音"
    else:
        cloud = extra.get("cloud") or {}
        kind = cloud.get("kind", "video") if cloud else "image"
        label = (
            f"{SOURCE_NAMES.get(cloud.get('provider'), cloud.get('provider'))} · {cloud.get('model')}"
            if cloud.get("provider") and cloud.get("model")
            else ""
        )

    asset = store.get_asset(result_asset) if result_asset else None
    result_w = int(asset["w"]) if asset and asset.get("w") else None
    result_h = int(asset["h"]) if asset and asset.get("h") else None

    def _mutate(data: dict[str, Any]) -> bool:
        nodes: list[dict[str, Any]] = data["nodes"]
        edges: list[dict[str, Any]] = data["edges"]
        card = next((n for n in nodes if n.get("id") == card_id), None)
        if not card:
            return False

        cd = card.setdefault("data", {})
        jobs_list = list(cd.get("jobs") or [])
        found_job = False
        for j in jobs_list:
            if j.get("id") == job_id:
                j["status"] = status
                j["progress"] = progress
                j["error"] = error
                found_job = True
                break
        if not found_job:
            jobs_list.append({"id": job_id, "status": status, "progress": progress, "error": error})
        cd["jobs"] = jobs_list

        handled = list(cd.get("handled") or [])
        if status == "done" and job_id not in handled:
            handled.append(job_id)
            cd["handled"] = handled

        prefix = "img_" if kind == "image" else "vid_" if kind == "video" else "aud_"
        pid = f"{prefix}{job_id}"
        pnode = next((n for n in nodes if n.get("id") == pid), None)

        if status == "cancelled":
            if pnode is not None:
                data["nodes"] = [n for n in nodes if n.get("id") != pid]
                data["edges"] = [e for e in edges if e.get("target") != pid]
            return True

        if kind == "image":
            if status == "done" and (result_asset or result_files):
                w = result_w or 1024
                h = result_h or 1024
                if pnode is not None:
                    d = pnode.get("data") or {}
                    width = max(int(pnode.get("width") or RESULT_WIDTH), result_width(w, h))
                    pnode["width"] = width
                    pnode["height"] = img_height(w, h, width)
                    new_data: dict[str, Any] = {
                        "assetId": result_asset or "",
                        "w": w,
                        "h": h,
                        "prompt": d.get("prompt") or cd.get("prompt") or "",
                    }
                    if result_files:
                        new_data["resultFiles"] = result_files
                    if d.get("genSpec"):
                        new_data["genSpec"] = d["genSpec"]
                    if label:
                        new_data["label"] = label
                    pnode["data"] = new_data
                else:
                    cpos = card.get("position") or {"x": 0, "y": 0}
                    cw, _ = node_box(card)
                    width = result_width(w, h)
                    height = result_height(w, h, width)
                    spot = find_free(nodes, float(cpos.get("x") or 0) + cw + 110, float(cpos.get("y") or 0), width, height + 40)
                    new_node: dict[str, Any] = {
                        "id": pid,
                        "type": "image",
                        "position": spot,
                        "width": width,
                        "height": height,
                        "data": {
                            "assetId": result_asset or "",
                            "w": w,
                            "h": h,
                            "prompt": cd.get("prompt") or "",
                            **({"resultFiles": result_files} if result_files else {}),
                            **({"label": label} if label else {}),
                        },
                    }
                    nodes.append(new_node)
                    edges.append(make_edge(card_id, pid, edge_id=f"out_{job_id}", out=True))
            elif pnode is not None:
                pnode.setdefault("data", {}).update({"status": status, "progress": progress, "error": error})
            return True

        if kind == "video":
            if status == "done" and result_asset:
                if pnode is not None:
                    d = pnode.get("data") or {}
                    new_data = {
                        "assetId": result_asset,
                        "w": d.get("w") or 16,
                        "h": d.get("h") or 9,
                        "prompt": d.get("prompt") or cd.get("prompt") or "",
                    }
                    if d.get("genSpec"):
                        new_data["genSpec"] = d["genSpec"]
                    if label:
                        new_data["label"] = label
                    pnode["data"] = new_data
                else:
                    cpos = card.get("position") or {"x": 0, "y": 0}
                    cw, _ = node_box(card)
                    rw, rh = video_ratio(str(cd.get("ratio") or "16:9"))
                    pw, ph = VIDEO_WIDTH, img_height(rw, rh, VIDEO_WIDTH)
                    spot = find_free(nodes, float(cpos.get("x") or 0) + cw + 110, float(cpos.get("y") or 0), pw, ph + 40)
                    nodes.append({
                        "id": pid,
                        "type": "video",
                        "position": spot,
                        "width": pw,
                        "height": ph,
                        "data": {
                            "assetId": result_asset,
                            "w": rw,
                            "h": rh,
                            "prompt": cd.get("prompt") or "",
                            **({"label": label} if label else {}),
                        },
                    })
                    edges.append(make_edge(card_id, pid, edge_id=f"out_{job_id}", out=True))
            elif pnode is not None:
                pnode.setdefault("data", {}).update({"status": status, "progress": progress, "error": error})
            return True

        # audio
        if status == "done" and result_asset:
            ameta = extra.get("audio_meta") or {}
            if pnode is not None:
                d = pnode.get("data") or {}
                new_data = {
                    "assetId": result_asset,
                    "duration": ameta.get("duration"),
                    "sampleRate": ameta.get("sample_rate"),
                    "channels": ameta.get("channels"),
                    "seed": ameta.get("seed"),
                    "text": d.get("text") or cd.get("text") or "",
                    "voiceDesc": d.get("voiceDesc") or cd.get("voiceDesc") or "",
                    **({"genSpec": d["genSpec"]} if d.get("genSpec") else {}),
                    **({"label": label} if label else {}),
                }
                pnode["data"] = new_data
            else:
                cpos = card.get("position") or {"x": 0, "y": 0}
                cw, _ = node_box(card)
                spot = find_free(nodes, float(cpos.get("x") or 0) + cw + 110, float(cpos.get("y") or 0), AUDIO_WIDTH, AUDIO_HEIGHT + 40)
                nodes.append({
                    "id": pid,
                    "type": "audio",
                    "position": spot,
                    "width": AUDIO_WIDTH,
                    "height": AUDIO_HEIGHT,
                    "data": {
                        "assetId": result_asset,
                        "duration": ameta.get("duration"),
                        "sampleRate": ameta.get("sample_rate"),
                        "channels": ameta.get("channels"),
                        "seed": ameta.get("seed"),
                        "text": cd.get("text") or "",
                        "voiceDesc": cd.get("voiceDesc") or "",
                        **({"label": label} if label else {}),
                    },
                })
                edges.append(make_edge(card_id, pid, edge_id=f"out_{job_id}", out=True))
        elif pnode is not None:
            pnode.setdefault("data", {}).update({"status": status, "progress": progress, "error": error})
        return True

    try:
        new_rev, updated = mutate_board(store, user, board_id, _mutate)
        return new_rev is not None and bool(updated)
    except Exception:
        return False
