"""Standalone SeedVR2 NaDiT diffusion transformer (zero ComfyUI dependencies)."""
from __future__ import annotations

import math
from dataclasses import dataclass
from itertools import accumulate, chain
from math import ceil, pi
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

import torch
import torch.nn.functional as F
from torch import nn
from torch.nn.modules.utils import _triple

from . import ops
from .attention import optimized_var_attention
from .constants import (
    BYTEDANCE_720P_REF_AREA,
    BYTEDANCE_MAX_TEMPORAL_WINDOW,
    BYTEDANCE_ROPE_MAX_FREQ,
    BYTEDANCE_SINUSOIDAL_DIM,
    ROPE_THETA,
    SEEDVR2_7B_VID_DIM,
    SEEDVR2_LATENT_CHANNELS,
    SEEDVR2_MLP_CHUNK,
    SEEDVR2_ROPE_PARTIAL_CHUNK_TOKENS,
)


class Cache:
    def __init__(self, disable: bool = False, prefix: str = "", cache: Optional[dict] = None):
        self.cache = cache if cache is not None else {}
        self.disable = disable
        self.prefix = prefix

    def __call__(self, key: str, fn: Callable):
        if self.disable:
            return fn()
        full = self.prefix + key
        if full not in self.cache:
            self.cache[full] = fn()
        return self.cache[full]

    def namespace(self, namespace: str) -> "Cache":
        return Cache(disable=self.disable, prefix=self.prefix + namespace + ".", cache=self.cache)


def cumulative_lengths(lengths):
    return [0, *accumulate(lengths)]


def repeat_concat_idx(
    vid_len: torch.LongTensor,
    txt_len: torch.LongTensor,
    txt_repeat: torch.LongTensor,
):
    device = vid_len.device
    vid_idx = torch.arange(vid_len.sum(), device=device)
    txt_idx = torch.arange(len(vid_idx), len(vid_idx) + txt_len.sum(), device=device)
    txt_repeat_list = txt_repeat.tolist()
    vid_blocks = torch.split(vid_idx, vid_len.tolist())
    txt_blocks = list(chain(*([x] * n for x, n in zip(torch.split(txt_idx, txt_len.tolist()), txt_repeat_list))))
    seq_len = [vid.numel() + txt.numel() for vid, txt in zip(vid_blocks, txt_blocks)]
    order = sorted(range(len(seq_len)), key=seq_len.__getitem__)
    tgt_idx = torch.cat([block for i in order for block in (vid_blocks[i], txt_blocks[i])])
    src_idx = torch.argsort(tgt_idx)
    txt_idx_len = len(tgt_idx) - len(vid_idx)
    repeat_txt_len = (txt_len * txt_repeat).tolist()

    def unconcat_coalesce(all_toks):
        vid_out, txt_out = all_toks[src_idx].split([len(vid_idx), txt_idx_len])
        txt_out_coalesced = []
        for txt, repeat_time in zip(txt_out.split(repeat_txt_len), txt_repeat_list):
            txt = txt.reshape(-1, repeat_time, *txt.shape[1:]).mean(1)
            txt_out_coalesced.append(txt)
        return vid_out, torch.cat(txt_out_coalesced)

    return (
        lambda vid, txt: torch.cat([vid, txt])[tgt_idx],
        unconcat_coalesce,
        cumulative_lengths([seq_len[i] for i in order]),
    )


@dataclass
class MMArg:
    vid: Any
    txt: Any


def get_args(key: str, args: List[Any]) -> List[Any]:
    return [getattr(v, key) if isinstance(v, MMArg) else v for v in args]


def get_kwargs(key: str, kwargs: Dict[str, Any]) -> Dict[str, Any]:
    return {k: getattr(v, key) if isinstance(v, MMArg) else v for k, v in kwargs.items()}


def get_window_op(name: str):
    if name == "720pwin_by_size_bysize":
        return make_720Pwindows_bysize
    if name == "720pswin_by_size_bysize":
        return make_shifted_720Pwindows_bysize
    raise ValueError(f"Unknown windowing method: {name}")


def make_720Pwindows_bysize(size: Tuple[int, int, int], num_windows: Tuple[int, int, int]):
    t, h, w = size
    resized_nt, resized_nh, resized_nw = num_windows
    scale = math.sqrt(BYTEDANCE_720P_REF_AREA / (h * w))
    resized_h, resized_w = round(h * scale), round(w * scale)
    wh, ww = ceil(resized_h / resized_nh), ceil(resized_w / resized_nw)
    wt = ceil(min(t, BYTEDANCE_MAX_TEMPORAL_WINDOW) / resized_nt)
    nt, nh, nw = ceil(t / wt), ceil(h / wh), ceil(w / ww)
    return [
        (
            slice(it * wt, min((it + 1) * wt, t)),
            slice(ih * wh, min((ih + 1) * wh, h)),
            slice(iw * ww, min((iw + 1) * ww, w)),
        )
        for iw in range(nw)
        if min((iw + 1) * ww, w) > iw * ww
        for ih in range(nh)
        if min((ih + 1) * wh, h) > ih * wh
        for it in range(nt)
        if min((it + 1) * wt, t) > it * wt
    ]


def make_shifted_720Pwindows_bysize(size: Tuple[int, int, int], num_windows: Tuple[int, int, int]):
    t, h, w = size
    resized_nt, resized_nh, resized_nw = num_windows
    scale = math.sqrt(BYTEDANCE_720P_REF_AREA / (h * w))
    resized_h, resized_w = round(h * scale), round(w * scale)
    wh, ww = ceil(resized_h / resized_nh), ceil(resized_w / resized_nw)
    wt = ceil(min(t, BYTEDANCE_MAX_TEMPORAL_WINDOW) / resized_nt)

    st = 0.5 if wt < t else 0
    sh = 0.5 if wh < h else 0
    sw = 0.5 if ww < w else 0
    nt, nh, nw = ceil((t - st) / wt), ceil((h - sh) / wh), ceil((w - sw) / ww)
    nt = nt + 1 if st > 0 else 1
    nh = nh + 1 if sh > 0 else 1
    nw = nw + 1 if sw > 0 else 1
    return [
        (
            slice(max(int((it - st) * wt), 0), min(int((it - st + 1) * wt), t)),
            slice(max(int((ih - sh) * wh), 0), min(int((ih - sh + 1) * wh), h)),
            slice(max(int((iw - sw) * ww), 0), min(int((iw - sw + 1) * ww), w)),
        )
        for iw in range(nw)
        if min(int((iw - sw + 1) * ww), w) > max(int((iw - sw) * ww), 0)
        for ih in range(nh)
        if min(int((ih - sh + 1) * wh), h) > max(int((ih - sh) * wh), 0)
        for it in range(nt)
        if min(int((it - st + 1) * wt), t) > max(int((it - st) * wt), 0)
    ]


class RotaryEmbedding(nn.Module):
    def __init__(self, dim: int, freqs_for: str = "lang", theta: int = 10000, max_freq: int = 10):
        super().__init__()
        self.freqs_for = freqs_for
        if freqs_for == "lang":
            freqs = 1.0 / (theta ** (torch.arange(0, dim, 2)[: (dim // 2)].float() / dim))
        elif freqs_for == "pixel":
            freqs = torch.linspace(1.0, max_freq / 2, dim // 2) * pi
        else:
            raise ValueError(f"Unknown rotary frequency type: {freqs_for}")
        self.register_buffer("freqs", freqs)

    @property
    def device(self):
        return self.freqs.device

    def get_axial_freqs(self, *dims, offsets=None):
        all_freqs = []
        if offsets is not None and len(offsets) != len(dims):
            raise ValueError(f"SeedVR2 rotary offsets length mismatch: {len(offsets)} vs {len(dims)}")
        for ind, dim in enumerate(dims):
            offset = offsets[ind] if offsets is not None else 0
            pos = torch.linspace(-1, 1, steps=dim, device=self.device) if self.freqs_for == "pixel" else torch.arange(dim, device=self.device)
            freqs = self.forward(pos + offset)
            all_axis = [None] * len(dims)
            all_axis[ind] = slice(None)
            all_freqs.append(freqs[(Ellipsis, *all_axis, slice(None))])
        return torch.cat(torch.broadcast_tensors(*all_freqs), dim=-1)

    def forward(self, t: torch.Tensor) -> torch.Tensor:
        freqs = self.freqs
        freqs = torch.einsum("..., f -> ... f", t.type(freqs.dtype), freqs)
        return freqs.unsqueeze(-1).expand(*freqs.shape, 2).flatten(-2)


class RotaryEmbeddingBase(nn.Module):
    def __init__(self, dim: int, rope_dim: int):
        super().__init__()
        self.rope = RotaryEmbedding(dim=dim // rope_dim, freqs_for="pixel", max_freq=BYTEDANCE_ROPE_MAX_FREQ)

    def get_axial_freqs(self, *dims):
        return self.rope.get_axial_freqs(*dims)


class RotaryEmbedding3d(RotaryEmbeddingBase):
    def __init__(self, dim: int):
        super().__init__(dim, rope_dim=3)
        self.mm = False


def _to_flux_freqs_cis(freqs_interleaved: torch.Tensor) -> torch.Tensor:
    angles = freqs_interleaved[..., ::2].float()
    cos = torch.cos(angles)
    sin = torch.sin(angles)
    out = torch.stack([cos, -sin, sin, cos], dim=-1)
    return out.reshape(*out.shape[:-1], 2, 2)


def _apply_rope1_partial(t: torch.Tensor, freqs_cis: torch.Tensor) -> torch.Tensor:
    training = t.requires_grad
    out = t.clone() if training else t
    rot_d = 2 * freqs_cis.shape[-3]
    view = out.unsqueeze(0)
    if rot_d != view.shape[-1]:
        view = view[..., :rot_d]
    freqs_cis = freqs_cis[None, :, None]
    seq_len = out.shape[0]
    for start in range(0, seq_len, SEEDVR2_ROPE_PARTIAL_CHUNK_TOKENS):
        end = min(start + SEEDVR2_ROPE_PARTIAL_CHUNK_TOKENS, seq_len)
        chunk, freqs_chunk = view[:, start:end], freqs_cis[:, start:end]
        if training:
            chunk.copy_(ops.ck.apply_rope1(chunk, freqs_chunk))
        else:
            ops.ck.apply_rope1_(chunk, freqs_chunk)
    return out


class NaRotaryEmbedding3d(RotaryEmbedding3d):
    def forward(self, q: torch.Tensor, k: torch.Tensor, shape: torch.LongTensor, cache: Cache):
        freqs = cache("rope_freqs_3d", lambda: self.get_freqs(shape)).to(device=q.device)
        return _apply_rope1_partial(q, freqs), _apply_rope1_partial(k, freqs)

    @torch._dynamo.disable
    def get_freqs(self, shape: torch.LongTensor) -> torch.Tensor:
        plain_rope = RotaryEmbedding(
            dim=self.rope.freqs.numel() * 2,
            freqs_for="pixel",
            max_freq=BYTEDANCE_ROPE_MAX_FREQ,
        ).to(self.rope.device)
        freq_list = []
        for f, h, w in shape.tolist():
            freqs = plain_rope.get_axial_freqs(f, h, w)
            freq_list.append(freqs.view(-1, freqs.size(-1)))
        return _to_flux_freqs_cis(torch.cat(freq_list, dim=0))


class MMRotaryEmbeddingBase(RotaryEmbeddingBase):
    def __init__(self, dim: int, rope_dim: int):
        super().__init__(dim, rope_dim)
        self.rope = RotaryEmbedding(dim=dim // rope_dim, freqs_for="lang", theta=ROPE_THETA)
        self.mm = True


class NaMMRotaryEmbedding3d(MMRotaryEmbeddingBase):
    def __init__(self, dim: int):
        super().__init__(dim, rope_dim=3)

    def forward(self, vid_q, vid_k, vid_shape, txt_q, txt_k, txt_shape, vid_txt_shape, cache: Cache):
        vid_freqs, txt_freqs = cache(
            "mmrope_freqs_3d",
            lambda: self.get_freqs(vid_shape, txt_shape, vid_txt_shape),
        )
        target_device = vid_q.device
        if vid_freqs.device != target_device:
            vid_freqs = vid_freqs.to(target_device)
        if txt_freqs.device != target_device:
            txt_freqs = txt_freqs.to(target_device)
        return (
            _apply_rope1_partial(vid_q, vid_freqs),
            _apply_rope1_partial(vid_k, vid_freqs),
            _apply_rope1_partial(txt_q, txt_freqs),
            _apply_rope1_partial(txt_k, txt_freqs),
        )

    @torch._dynamo.disable
    def get_freqs(self, vid_shape, txt_shape, vid_txt_shape):
        max_temporal = max_height = max_width = 0
        max_txt_len = max(txt_shape[:, 0].tolist())
        for (f, h, w), l in zip(vid_shape.tolist(), vid_txt_shape[:, 0].tolist()):
            max_temporal = max(max_temporal, l + f)
            max_height = max(max_height, h)
            max_width = max(max_width, w)
            max_txt_len = max(max_txt_len, l)
        autocast_device = "cuda" if torch.cuda.is_available() else "cpu"
        with torch.amp.autocast(autocast_device, enabled=False):
            vid_freqs = self.get_axial_freqs(max_temporal + 16, max_height + 4, max_width + 4).float()
            txt_freqs = self.get_axial_freqs(max_txt_len + 16)
        vid_freq_list = [
            vid_freqs[l : l + f, :h, :w].reshape(-1, vid_freqs.size(-1))
            for (f, h, w), l in zip(vid_shape.tolist(), vid_txt_shape[:, 0].tolist())
        ]
        txt_freq_list = [
            txt_freqs[:l].repeat(1, 3).reshape(-1, vid_freqs.size(-1))
            for l in txt_shape[:, 0].tolist()
        ]
        return _to_flux_freqs_cis(torch.cat(vid_freq_list, dim=0)), _to_flux_freqs_cis(torch.cat(txt_freq_list, dim=0))


class MMModule(nn.Module):
    def __init__(self, module: Callable[..., nn.Module], *args, shared_weights: bool = False, vid_only: bool = False, **kwargs):
        super().__init__()
        self.shared_weights = shared_weights
        self.vid_only = vid_only
        if self.shared_weights:
            self.all = module(*get_args("vid", args), **get_kwargs("vid", kwargs))
        else:
            self.vid = module(*get_args("vid", args), **get_kwargs("vid", kwargs))
            self.txt = module(*get_args("txt", args), **get_kwargs("txt", kwargs)) if not vid_only else None

    def forward(self, vid: torch.Tensor, txt: torch.Tensor, *args, **kwargs):
        vid_module = self.vid if not self.shared_weights else self.all
        vid = vid_module(vid, *get_args("vid", args), **get_kwargs("vid", kwargs))
        if not self.vid_only:
            txt_module = self.txt if not self.shared_weights else self.all
            txt = txt.to(device=vid.device, dtype=vid.dtype)
            txt = txt_module(txt, *get_args("txt", args), **get_kwargs("txt", kwargs))
        return vid, txt


def get_na_rope(rope_type: Optional[str], dim: int):
    if rope_type is None:
        return None
    if rope_type == "rope3d":
        return NaRotaryEmbedding3d(dim=dim)
    if rope_type == "mmrope3d":
        return NaMMRotaryEmbedding3d(dim=dim)
    raise ValueError(f"Unknown SeedVR2 rope type: {rope_type}")


def flatten(hid: List[torch.Tensor]) -> Tuple[torch.Tensor, torch.LongTensor]:
    shape = torch.as_tensor([x.shape[:-1] for x in hid], device=hid[0].device)
    return torch.cat([x.flatten(0, -2) for x in hid]), shape


def unflatten(hid: torch.Tensor, hid_shape: torch.LongTensor) -> List[torch.Tensor]:
    hid_len = hid_shape.prod(-1)
    return [x.unflatten(0, s.tolist()) for x, s in zip(hid.split(hid_len.tolist()), hid_shape)]


def window(hid: torch.Tensor, hid_shape: torch.LongTensor, window_fn: Callable):
    hid_list = list(chain(*map(window_fn, unflatten(hid, hid_shape))))
    hid_windows = torch.as_tensor([len(x) for x in map(window_fn, unflatten(hid, hid_shape))], device=hid_shape.device)
    hid_cat, hid_shape_out = flatten(hid_list)
    return hid_cat, hid_shape_out, hid_windows


def window_idx(hid_shape: torch.LongTensor, window_fn: Callable):
    hid_idx = torch.arange(hid_shape.prod(-1).sum(), device=hid_shape.device).unsqueeze(-1)
    parts = [window_fn(x) for x in unflatten(hid_idx, hid_shape)]
    win_counts = torch.as_tensor([len(p) for p in parts], device=hid_shape.device)
    tgt_idx_flat, tgt_shape = flatten(list(chain(*parts)))
    tgt_idx = tgt_idx_flat.squeeze(-1)
    src_idx = torch.argsort(tgt_idx)
    return (
        lambda hid: torch.index_select(hid, 0, tgt_idx),
        lambda hid: torch.index_select(hid, 0, src_idx),
        tgt_shape,
        win_counts,
    )


class NaMMAttention(nn.Module):
    def __init__(
        self,
        vid_dim: int,
        txt_dim: int,
        heads: int,
        head_dim: int,
        qk_bias: bool,
        qk_norm,
        qk_norm_eps: float,
        rope_type: Optional[str],
        rope_dim: int,
        shared_weights: bool,
        device,
        dtype,
        operations,
    ):
        super().__init__()
        dim = MMArg(vid_dim, txt_dim)
        self.heads = heads
        inner_dim = heads * head_dim
        qkv_dim = inner_dim * 3
        self.head_dim = head_dim
        self.proj_qkv = MMModule(
            operations.Linear, dim, qkv_dim, bias=qk_bias, shared_weights=shared_weights, device=device, dtype=dtype
        )
        self.proj_out = MMModule(
            operations.Linear, inner_dim, dim, shared_weights=shared_weights, device=device, dtype=dtype
        )
        self.norm_q = MMModule(
            qk_norm,
            normalized_shape=head_dim,
            eps=qk_norm_eps,
            elementwise_affine=True,
            shared_weights=shared_weights,
            device=device,
            dtype=dtype,
        )
        self.norm_k = MMModule(
            qk_norm,
            normalized_shape=head_dim,
            eps=qk_norm_eps,
            elementwise_affine=True,
            shared_weights=shared_weights,
            device=device,
            dtype=dtype,
        )
        self.rope = get_na_rope(rope_type=rope_type, dim=rope_dim)


class NaSwinAttention(NaMMAttention):
    def __init__(self, *args, window: Union[int, Tuple[int, int, int]], window_method: str, version: bool = False, **kwargs):
        super().__init__(*args, **kwargs)
        self.version_7b = version
        self.window = _triple(window)
        self.window_method = window_method
        self.window_op = get_window_op(window_method)

    def forward(self, vid, txt, vid_shape, txt_shape, cache: Cache):
        vid_qkv, txt_qkv = self.proj_qkv(vid, txt)
        cache_win = cache.namespace(f"{self.window_method}_{self.window}_sd3")

        def make_window(x: torch.Tensor):
            t, h, w, _ = x.shape
            return [x[st, sh, sw] for (st, sh, sw) in self.window_op((t, h, w), self.window)]

        window_partition, window_reverse, window_shape, window_count = cache_win(
            "win_transform", lambda: window_idx(vid_shape, make_window)
        )
        vid_qkv_win = window_partition(vid_qkv)
        del vid_qkv

        vid_qkv_win = vid_qkv_win.reshape(vid_qkv_win.shape[0], 3, self.heads, self.head_dim)
        txt_qkv = txt_qkv.reshape(txt_qkv.shape[0], 3, self.heads, self.head_dim)
        vid_q, vid_k, vid_v = vid_qkv_win.unbind(1)
        txt_q, txt_k, txt_v = txt_qkv.unbind(1)

        vid_q, txt_q = self.norm_q(vid_q, txt_q)
        vid_k, txt_k = self.norm_k(vid_k, txt_k)

        txt_len = cache("txt_len", lambda: txt_shape.prod(-1))
        vid_len_win = cache_win("vid_len", lambda: window_shape.prod(-1))
        txt_len = txt_len.to(window_count.device)

        if self.rope:
            if self.version_7b:
                vid_q, vid_k = self.rope(vid_q, vid_k, window_shape, cache_win)
            elif self.rope.mm:
                txt_shape_win = cache_win(
                    "txt_shape_win",
                    lambda: torch.repeat_interleave(txt_shape, window_count.to(txt_shape.device), dim=0),
                )
                vid_q, vid_k, txt_q, txt_k = self.rope(
                    vid_q, vid_k, window_shape, txt_q, txt_k, txt_shape, txt_shape_win, cache_win
                )
            else:
                vid_q, vid_k = self.rope(vid_q, vid_k, window_shape, cache_win)

        concat_win, unconcat_win, cu_seqlens_win = cache_win(
            "mm_pnp", lambda: repeat_concat_idx(vid_len_win, txt_len, window_count)
        )
        q = concat_win(vid_q, txt_q)
        del vid_q, txt_q
        k = concat_win(vid_k, txt_k)
        del vid_k, txt_k
        v = concat_win(vid_v, txt_v)
        del vid_v, txt_v, vid_qkv_win, txt_qkv
        out = optimized_var_attention(
            q=q,
            k=k,
            v=v,
            heads=self.heads,
            skip_reshape=True,
            skip_output_reshape=True,
            cu_seqlens_q=cu_seqlens_win,
            cu_seqlens_k=cu_seqlens_win,
        )
        del q, k, v
        vid_out, txt_out = unconcat_win(out)
        del out

        vid_out = window_reverse(vid_out.flatten(1, 2))
        txt_out = txt_out.flatten(1, 2)
        return self.proj_out(vid_out, txt_out)


class MLP(nn.Module):
    def __init__(self, dim: int, expand_ratio: int, device, dtype, operations):
        super().__init__()
        self.proj_in = operations.Linear(dim, dim * expand_ratio, device=device, dtype=dtype)
        self.act = nn.GELU("tanh")
        self.proj_out = operations.Linear(dim * expand_ratio, dim, device=device, dtype=dtype)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.proj_out(self.act(self.proj_in(x)))


class SwiGLUMLP(nn.Module):
    def __init__(self, dim: int, expand_ratio: int, multiple_of: int = 256, device=None, dtype=None, operations=None):
        super().__init__()
        hidden_dim = int(2 * dim * expand_ratio / 3)
        hidden_dim = multiple_of * ((hidden_dim + multiple_of - 1) // multiple_of)
        self.proj_in_gate = operations.Linear(dim, hidden_dim, bias=False, device=device, dtype=dtype)
        self.proj_out = operations.Linear(hidden_dim, dim, bias=False, device=device, dtype=dtype)
        self.proj_in = operations.Linear(dim, hidden_dim, bias=False, device=device, dtype=dtype)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        gate = self.proj_in_gate(x)
        up = self.proj_in(x)
        if x.requires_grad:
            return self.proj_out(F.silu(gate) * up)
        return self.proj_out(F.silu(gate, inplace=True).mul_(up))


def get_mlp(mlp_type: Optional[str] = "normal"):
    if mlp_type == "normal":
        return MLP
    if mlp_type == "swiglu":
        return SwiGLUMLP
    raise ValueError(f"Unknown SeedVR2 MLP type: {mlp_type}")


def expand_dims(x: torch.Tensor, dim: int, ndim: int):
    shape = x.shape
    return x.reshape(shape[:dim] + (1,) * (ndim - len(shape)) + shape[dim:])


class AdaSingle(nn.Module):
    def __init__(
        self,
        dim: int,
        emb_dim: int,
        layers: List[str],
        modes: Tuple[str, ...] = ("in", "out"),
        device=None,
        dtype=None,
    ):
        super().__init__()
        self.dim = dim
        self.emb_dim = emb_dim
        self.layers = layers
        kw = {"device": device, "dtype": dtype}
        for l in layers:
            if "in" in modes:
                self.register_parameter(f"{l}_shift", nn.Parameter(torch.empty(dim, **kw)))
                self.register_parameter(f"{l}_scale", nn.Parameter(torch.empty(dim, **kw)))
            if "out" in modes:
                self.register_parameter(f"{l}_gate", nn.Parameter(torch.empty(dim, **kw)))

    def forward(
        self,
        hid: torch.Tensor,
        emb: torch.Tensor,
        layer: str,
        mode: str,
        cache: Optional[Cache] = None,
        branch_tag: str = "",
        hid_len: Optional[torch.LongTensor] = None,
        norm_eps: Optional[float] = None,
    ) -> torch.Tensor:
        if cache is None:
            cache = Cache(disable=True)
        idx = self.layers.index(layer)

        def sliced():
            e = emb.reshape(emb.shape[0], -1, len(self.layers), 3)[:, :, idx, :]
            return expand_dims(e, 1, hid.ndim + 1)

        mod = sliced() if hid_len is None else cache(f"emb_repeat_{idx}_{branch_tag}", sliced)
        shiftA, scaleA, gateA = mod.unbind(-1)
        if hid_len is None or mod.shape[0] == 1:
            return self._modulate(hid, layer, mode, shiftA, scaleA, gateA, norm_eps=norm_eps)

        out = torch.empty_like(hid) if norm_eps is not None else hid
        offset = 0
        for i, length in enumerate(cache(f"hid_len_list_{branch_tag}", hid_len.tolist)):
            modulated = self._modulate(
                hid[offset : offset + length], layer, mode, shiftA[i], scaleA[i], gateA[i], norm_eps=norm_eps
            )
            if norm_eps is not None:
                out[offset : offset + length] = modulated
            offset += length
        return out

    def _modulate(self, hid, layer, mode, shiftA, scaleA, gateA, norm_eps=None):
        if mode == "in":
            shiftB = ops.cast_to_input(getattr(self, f"{layer}_shift"), hid)
            scaleB = ops.cast_to_input(getattr(self, f"{layer}_scale"), hid)
            if norm_eps is not None:
                return ops.ck.rms_adaln(hid, scaleA + scaleB - 1.0, shiftA + shiftB, norm_eps)
            return hid.mul_(scaleA + scaleB).add_(shiftA + shiftB)
        if mode == "out":
            gateB = getattr(self, f"{layer}_gate", None)
            if gateB is not None:
                return hid.mul_(gateA + ops.cast_to_input(gateB, hid))
            return hid.mul_(gateA)
        raise ValueError(f"Unknown AdaSingle mode: {mode}")


class NaMMSRTransformerBlock(nn.Module):
    def __init__(
        self,
        *,
        vid_dim: int,
        txt_dim: int,
        emb_dim: int,
        heads: int,
        head_dim: int,
        expand_ratio: int,
        norm,
        norm_eps: float,
        ada,
        qk_bias: bool,
        qk_norm,
        mlp_type: str,
        shared_weights: bool,
        rope_type: str,
        rope_dim: int,
        is_last_layer: bool,
        window: Union[int, Tuple[int, int, int]],
        window_method: str,
        version: bool,
        device,
        dtype,
        operations,
    ):
        super().__init__()
        dim = MMArg(vid_dim, txt_dim)
        self.attn_norm = MMModule(
            norm,
            normalized_shape=dim,
            eps=norm_eps,
            elementwise_affine=False,
            shared_weights=shared_weights,
            device=device,
            dtype=dtype,
        )
        self.attn = NaSwinAttention(
            vid_dim=vid_dim,
            txt_dim=txt_dim,
            heads=heads,
            head_dim=head_dim,
            qk_bias=qk_bias,
            qk_norm=qk_norm,
            qk_norm_eps=norm_eps,
            rope_type=rope_type,
            rope_dim=rope_dim,
            shared_weights=shared_weights,
            window=window,
            window_method=window_method,
            version=version,
            device=device,
            dtype=dtype,
            operations=operations,
        )
        self.mlp_norm = MMModule(
            norm,
            normalized_shape=dim,
            eps=norm_eps,
            elementwise_affine=False,
            shared_weights=shared_weights,
            vid_only=is_last_layer,
            device=device,
            dtype=dtype,
        )
        self.mlp = MMModule(
            get_mlp(mlp_type),
            dim=dim,
            expand_ratio=expand_ratio,
            shared_weights=shared_weights,
            vid_only=is_last_layer,
            device=device,
            dtype=dtype,
            operations=operations,
        )
        self.ada = MMModule(
            ada,
            dim=dim,
            emb_dim=emb_dim,
            layers=["attn", "mlp"],
            shared_weights=shared_weights,
            vid_only=is_last_layer,
            device=device,
            dtype=dtype,
        )
        self.is_last_layer = is_last_layer
        self.version = version
        self.norm_eps = norm_eps

    def _norm_ada_in(self, norm, vid, txt, layer, ada_kwargs):
        fusable = (not vid.requires_grad) and (norm.vid_only == self.ada.vid_only)
        if not fusable:
            vid, txt = norm(vid, txt)
            return self.ada(vid, txt, layer=layer, mode="in", **ada_kwargs)
        return self.ada(vid, txt, layer=layer, mode="in", norm_eps=self.norm_eps, **ada_kwargs)

    def _chunked_mlp(self, vid: torch.Tensor, txt: torch.Tensor):
        vid_module = self.mlp.vid if not self.mlp.shared_weights else self.mlp.all
        if vid.shape[0] <= SEEDVR2_MLP_CHUNK:
            vid = vid_module(vid)
        elif vid.requires_grad:
            vid = torch.cat([vid_module(chunk) for chunk in vid.split(SEEDVR2_MLP_CHUNK, dim=0)], dim=0)
        else:
            vid_out = None
            offset = 0
            for chunk in vid.split(SEEDVR2_MLP_CHUNK, dim=0):
                chunk_out = vid_module(chunk)
                if vid_out is None:
                    vid_out = chunk_out.new_empty((vid.shape[0], *chunk_out.shape[1:]))
                vid_out[offset : offset + chunk_out.shape[0]] = chunk_out
                offset += chunk_out.shape[0]
            vid = vid_out
        if not self.mlp.vid_only:
            txt_module = self.mlp.txt if not self.mlp.shared_weights else self.mlp.all
            txt = txt_module(txt.to(device=vid.device, dtype=vid.dtype))
        return vid, txt

    def forward(self, vid, txt, vid_shape, txt_shape, emb, cache: Cache):
        hid_len = MMArg(cache("vid_len", lambda: vid_shape.prod(-1)), cache("txt_len", lambda: txt_shape.prod(-1)))
        ada_kwargs = {"emb": emb, "hid_len": hid_len, "cache": cache, "branch_tag": MMArg("vid", "txt")}

        vid_attn, txt_attn = self._norm_ada_in(self.attn_norm, vid, txt, "attn", ada_kwargs)
        vid_attn, txt_attn = self.attn(vid_attn, txt_attn, vid_shape, txt_shape, cache)
        vid_attn, txt_attn = self.ada(vid_attn, txt_attn, layer="attn", mode="out", **ada_kwargs)
        vid_attn, txt_attn = vid_attn + vid, txt_attn + txt

        vid_mlp, txt_mlp = self._norm_ada_in(self.mlp_norm, vid_attn, txt_attn, "mlp", ada_kwargs)
        vid_mlp, txt_mlp = self._chunked_mlp(vid_mlp, txt_mlp)
        vid_mlp, txt_mlp = self.ada(vid_mlp, txt_mlp, layer="mlp", mode="out", **ada_kwargs)
        return vid_mlp + vid_attn, txt_mlp + txt_attn, vid_shape, txt_shape


class PatchOut(nn.Module):
    def __init__(self, out_channels: int, patch_size, dim: int, device, dtype, operations):
        super().__init__()
        t, h, w = _triple(patch_size)
        self.patch_size = t, h, w
        self.proj = operations.Linear(dim, out_channels * t * h * w, device=device, dtype=dtype)


class NaPatchOut(PatchOut):
    def forward(self, vid, vid_shape, cache: Optional[Cache] = None, vid_shape_before_patchify=None):
        t, h, w = self.patch_size
        vid = self.proj(vid)
        if not (t == h == w == 1):
            vid_list = unflatten(vid, vid_shape)
            for i in range(len(vid_list)):
                T, H, W, channels = vid_list[i].shape
                c = channels // (t * h * w)
                vid_list[i] = (
                    vid_list[i].view(T, H, W, t, h, w, c).permute(0, 3, 1, 4, 2, 5, 6).reshape(T * t, H * h, W * w, c)
                )
                if t > 1 and vid_shape_before_patchify[i, 0] % t != 0:
                    vid_list[i] = vid_list[i][(t - vid_shape_before_patchify[i, 0] % t) :]
            vid, vid_shape = flatten(vid_list)
        return vid, vid_shape


class PatchIn(nn.Module):
    def __init__(self, in_channels: int, patch_size, dim: int, device, dtype, operations):
        super().__init__()
        t, h, w = _triple(patch_size)
        self.patch_size = t, h, w
        self.proj = operations.Linear(in_channels * t * h * w, dim, device=device, dtype=dtype)


class NaPatchIn(PatchIn):
    def forward(self, vid, vid_shape, cache: Optional[Cache] = None):
        if cache is None:
            cache = Cache(disable=True)
        cache = cache.namespace("patch")
        vid_shape_before_patchify = cache("vid_shape_before_patchify", lambda: vid_shape)
        t, h, w = self.patch_size
        if not (t == h == w == 1):
            vid_list = unflatten(vid, vid_shape)
            for i in range(len(vid_list)):
                if t > 1 and vid_shape_before_patchify[i, 0] % t != 0:
                    vid_list[i] = torch.cat([vid_list[i][:1]] * (t - vid_list[i].size(0) % t) + [vid_list[i]], dim=0)
                Tt, Hh, Ww, c = vid_list[i].shape
                vid_list[i] = (
                    vid_list[i]
                    .view(Tt // t, t, Hh // h, h, Ww // w, w, c)
                    .permute(0, 2, 4, 1, 3, 5, 6)
                    .reshape(Tt // t, Hh // h, Ww // w, t * h * w * c)
                )
            vid, vid_shape = flatten(vid_list)
        return self.proj(vid), vid_shape


class TimeEmbedding(nn.Module):
    def __init__(self, sinusoidal_dim: int, hidden_dim: int, output_dim: int, device, dtype, operations):
        super().__init__()
        self.sinusoidal_dim = sinusoidal_dim
        self.proj_in = operations.Linear(sinusoidal_dim, hidden_dim, device=device, dtype=dtype)
        self.proj_hid = operations.Linear(hidden_dim, hidden_dim, device=device, dtype=dtype)
        self.proj_out = operations.Linear(hidden_dim, output_dim, device=device, dtype=dtype)
        self.act = nn.SiLU()

    def forward(self, timestep, device: torch.device, dtype: torch.dtype) -> torch.Tensor:
        if not torch.is_tensor(timestep):
            timestep = torch.tensor([timestep], device=device, dtype=dtype)
        if timestep.ndim == 0:
            timestep = timestep[None]
        emb = ops.get_timestep_embedding(
            timesteps=timestep,
            embedding_dim=self.sinusoidal_dim,
            flip_sin_to_cos=False,
            downscale_freq_shift=0,
        ).to(dtype)
        return self.proj_out(self.act(self.proj_hid(self.act(self.proj_in(emb)))))


class NaDiT(nn.Module):
    def __init__(
        self,
        norm_eps,
        num_layers,
        mlp_type,
        vid_in_channels=33,
        vid_out_channels=SEEDVR2_LATENT_CHANNELS,
        vid_dim=2560,
        txt_in_dim=5120,
        heads=20,
        head_dim=128,
        mm_layers=10,
        expand_ratio=4,
        qk_bias=False,
        patch_size=(1, 2, 2),
        rope_dim=128,
        rope_type="mmrope3d",
        vid_out_norm: Optional[str] = None,
        image_model=None,
        device=None,
        dtype=None,
        operations=ops,
    ):
        super().__init__()
        self._7b_version = vid_dim == SEEDVR2_7B_VID_DIM
        if self._7b_version:
            rope_type = "rope3d"
        self.dtype = dtype
        factory_kwargs = {"device": device, "dtype": dtype}
        window_method = (num_layers // 2) * ["720pwin_by_size_bysize", "720pswin_by_size_bysize"]
        txt_dim = vid_dim
        emb_dim = vid_dim * 6
        window = num_layers * [(4, 3, 3)]

        self.register_buffer("positive_conditioning", torch.empty((58, 5120), device=device, dtype=dtype))
        self.register_buffer("negative_conditioning", torch.empty((64, 5120), device=device, dtype=dtype))

        self.vid_in = NaPatchIn(
            in_channels=vid_in_channels, patch_size=patch_size, dim=vid_dim, device=device, dtype=dtype, operations=operations
        )
        self.txt_in = (
            operations.Linear(txt_in_dim, txt_dim, **factory_kwargs)
            if txt_in_dim and txt_in_dim != txt_dim
            else nn.Identity()
        )
        self.emb_in = TimeEmbedding(
            sinusoidal_dim=BYTEDANCE_SINUSOIDAL_DIM,
            hidden_dim=max(vid_dim, txt_dim),
            output_dim=emb_dim,
            device=device,
            dtype=dtype,
            operations=operations,
        )
        rope_dim = rope_dim if rope_dim is not None else head_dim // 2
        self.blocks = nn.ModuleList(
            [
                NaMMSRTransformerBlock(
                    vid_dim=vid_dim,
                    txt_dim=txt_dim,
                    emb_dim=emb_dim,
                    heads=heads,
                    head_dim=head_dim,
                    expand_ratio=expand_ratio,
                    norm=operations.RMSNorm,
                    norm_eps=norm_eps,
                    ada=AdaSingle,
                    qk_bias=qk_bias,
                    qk_norm=operations.RMSNorm,
                    mlp_type=mlp_type,
                    rope_dim=rope_dim,
                    window=window[i],
                    window_method=window_method[i],
                    version=self._7b_version,
                    is_last_layer=(i == num_layers - 1) and not self._7b_version,
                    rope_type=rope_type,
                    shared_weights=not ((i < mm_layers) if isinstance(mm_layers, int) else mm_layers[i]),
                    operations=operations,
                    **factory_kwargs,
                )
                for i in range(num_layers)
            ]
        )
        self.vid_out = NaPatchOut(
            out_channels=vid_out_channels, patch_size=patch_size, dim=vid_dim, device=device, dtype=dtype, operations=operations
        )
        self.vid_out_norm = None
        if vid_out_norm is not None:
            self.vid_out_norm = operations.RMSNorm(
                normalized_shape=vid_dim, eps=norm_eps, elementwise_affine=True, device=device, dtype=dtype
            )
            self.vid_out_ada = AdaSingle(
                dim=vid_dim, emb_dim=emb_dim, layers=["out"], modes=["in"], device=device, dtype=dtype
            )

    def _resolve_text_conditioning(self, context, cond_or_uncond=None):
        if context is None or context.numel() == 0:
            return flatten([self.positive_conditioning])
        if cond_or_uncond is not None and len(cond_or_uncond) > 0 and all(e == cond_or_uncond[0] for e in cond_or_uncond):
            if context.shape[0] == 1:
                return flatten([context.squeeze(0)])
            return flatten(context.unbind(0))
        neg_cond, pos_cond = context.chunk(2, dim=0)
        if pos_cond.shape[0] == 1:
            return flatten([pos_cond.squeeze(0), neg_cond.squeeze(0)])
        return flatten((*pos_cond.unbind(0), *neg_cond.unbind(0)))

    def forward(self, x: torch.Tensor, timestep, context, *, condition: torch.Tensor, cond_or_uncond=(0,), disable_cache: bool = False):
        x = x.movedim(1, -1)
        cond_moved = condition.movedim(1, -1)
        cache = Cache(disable=disable_cache)

        txt, txt_shape = self._resolve_text_conditioning(context, cond_or_uncond)
        vid, vid_shape = flatten(x)
        cond_latent, _ = flatten(cond_moved)
        vid = torch.cat([vid, cond_latent], dim=-1)

        txt = self.txt_in(txt)
        vid_shape_before_patchify = vid_shape
        vid, vid_shape = self.vid_in(vid, vid_shape, cache=cache)
        emb = self.emb_in(timestep, device=vid.device, dtype=vid.dtype)

        for block in self.blocks:
            vid, txt, vid_shape, txt_shape = block(
                vid=vid, txt=txt, vid_shape=vid_shape, txt_shape=txt_shape, emb=emb, cache=cache
            )

        if self.vid_out_norm is not None:
            vid = self.vid_out_norm(vid)
            vid = self.vid_out_ada(
                vid,
                emb=emb,
                layer="out",
                mode="in",
                hid_len=cache("vid_len", lambda: vid_shape.prod(-1)),
                cache=cache,
                branch_tag="vid",
            )

        vid, vid_shape = self.vid_out(vid, vid_shape, cache, vid_shape_before_patchify=vid_shape_before_patchify)
        out = torch.stack(unflatten(vid, vid_shape)).movedim(-1, 1)
        if cond_or_uncond is not None and len(cond_or_uncond) > 0 and all(e == cond_or_uncond[0] for e in cond_or_uncond):
            return out
        pos, neg = out.chunk(2, dim=0)
        return torch.cat([neg, pos], dim=0)
