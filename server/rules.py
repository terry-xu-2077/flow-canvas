"""Pure rules of the canvas: which resolutions / models / options a user may pick and how prompts are rewritten (no I/O)."""
from __future__ import annotations

import re
from typing import Optional

from .config import SIZE_ORDER, SIZE_TARGET, Settings

PICTURE_TAG_RE = re.compile(r"<Picture\s+(\d+)>", re.I)


def upscale_backend(settings: Settings, size: str = "", engine: str = "seedvr2") -> str:
    """Resolve which enlarge backend handles `size`/`engine`: 'upscale' | 'comfy' | ''."""
    spec = settings.resolutions.get((size or "").upper()) or {}
    route = spec.get("route")
    eng = str(engine or spec.get("engine") or settings.comfy_engine or "seedvr2").lower()
    if route == "upscale":
        return "upscale" if settings.upscale_url else ("comfy" if settings.comfy_url else "")
    if route == "comfy":
        if settings.comfy_url:
            return "comfy"
        if settings.upscale_url and eng == "seedvr2":
            return "upscale"
        return ""
    if settings.upscale_url and eng == "seedvr2":
        return "upscale"
    if settings.comfy_url:
        return "comfy"
    return ""


def resolve_size(settings: Settings, supported: list[str], size: str) -> Optional[tuple[str, Optional[int], str]]:
    """Where a resolution comes from: (size Flow generates, long edge to enlarge to with local upscale/ComfyUI or None, enlarge
    engine), or None when this resolution is switched off / impossible for the model."""
    size = (size or "1K").upper()
    spec = settings.resolutions.get(size) or ({"route": "flow"} if size in supported else {"route": "off"})
    if size in settings.disabled_sizes or spec.get("route") == "off":
        return None
    route = spec.get("route")
    if route in ("comfy", "upscale"):
        eng = str(spec.get("engine") or ("seedvr2" if route == "upscale" else settings.comfy_engine))
        if not supported or not upscale_backend(settings, size, eng):
            return None
        target = int(spec.get("target") or SIZE_TARGET.get(size, 4096))
        base = str(spec.get("base") or "").upper()
        if base not in supported:
            # only a size Flow itself makes (its 2K stage already enlarges once, so a 2K that upscaling takes over is no base) and never native 4K
            smaller = [z for z in ("1K", "2K") if z in supported and SIZE_TARGET[z] < target
                       and (settings.resolutions.get(z) or {"route": "flow"}).get("route", "flow") == "flow"]
            base = smaller[-1] if smaller else supported[0]
        return base, target, eng
    return (size, None, "") if size in supported else None


def upscale_options(settings: Settings) -> list[dict]:
    """The enlarge steps the canvas button can offer: every resolution whose source is a local/ComfyUI enlarge."""
    has_any = bool(settings.upscale_url or settings.comfy_url)
    if not has_any:
        return []
    out = []
    for size in SIZE_ORDER:
        spec = settings.resolutions.get(size) or {}
        route = spec.get("route")
        if route in ("comfy", "upscale") and size not in settings.disabled_sizes:
            eng = str(spec.get("engine") or ("seedvr2" if route == "upscale" else settings.comfy_engine))
            if upscale_backend(settings, size, eng):
                out.append({"size": size, "target": int(spec.get("target") or SIZE_TARGET[size]), "engine": eng})
    return out or [{"size": "4K", "target": SIZE_TARGET["4K"], "engine": "seedvr2" if settings.upscale_url else settings.comfy_engine}]


def upscale_info(settings: Settings) -> dict:
    opts = upscale_options(settings)
    return {"enabled": bool(opts), "options": opts}


CLOUD_PROVIDERS = ("xyq", "libtv", "lovart")      # sources that make video too (and whose credits the top bar shows)
SOURCE_NAMES = {"flow": "Flow", "chatgpt": "ChatGPT", "xyq": "小云雀", "libtv": "LibTV", "lovart": "Lovart"}
DEFAULT_RATIOS = ["1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "21:9"]
REF_LIMITS = {"flow": 14, "chatgpt": 8}   # most reference pictures a source takes (the rest take 9)


def mentions_to_ordinals(prompt: str, n_refs: int) -> str:
    """<Picture N> -> "第N张图"; a tag outside the list is dropped."""
    return PICTURE_TAG_RE.sub(lambda m: f"第{m.group(1)}张图" if 1 <= int(m.group(1)) <= n_refs else "", prompt)


FREE_PROVIDERS = ("flow", "chatgpt")   # no credits are spent on these (Flow: the shared flow2api account; ChatGPT: its own quota)


def combo_is_free(m: dict, size: str, quality: str = "") -> bool:
    """May a user without credit-model access pick this size + quality on this gateway model?
    Free = 0 credits: the model is a free source, or the price table says 0 (zero), or the unlimited-slow mode covers it (slow; a
    condition beyond the size, e.g. "low" quality, has to be matched by the chosen quality)."""
    if m.get("provider") in FREE_PROVIDERS:
        return True
    free, s, q = m.get("free") or {}, str(size).lower(), (quality or "").lower()
    zero = free.get("zero") or []
    if q == "" and any(z == "*" or str(z).lower() == s for z in zero):
        return True
    slow = free.get("slow")
    if slow and any(z == "*" or str(z).lower() == s for z in slow.get("res") or []):
        extra = [str(x).lower() for x in slow.get("extra") or []]
        return all(x == q for x in extra) if extra else q == ""
    return False
