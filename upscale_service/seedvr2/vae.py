"""Standalone SeedVR2 causal video VAE (VideoAutoencoderKLWrapper + spatial tiling)."""
from __future__ import annotations

import collections
import math
from enum import Enum
from typing import Optional

import torch
import torch.nn as nn
import torch.nn.functional as F
from torch import Tensor

from . import ops
from .attention import vae_attention
from .constants import (
    BYTEDANCE_BLOCK_OUT_CHANNELS,
    BYTEDANCE_GN_CHUNKS_FP16,
    BYTEDANCE_GN_CHUNKS_FP32,
    BYTEDANCE_SLICING_SAMPLE_MIN,
    BYTEDANCE_VAE_CONV_MEM_GIB,
    BYTEDANCE_VAE_NORM_MEM_GIB,
    BYTEDANCE_VAE_SCALING_FACTOR,
    BYTEDANCE_VAE_SHIFTING_FACTOR,
    BYTEDANCE_VAE_SPATIAL_DOWNSAMPLE,
    BYTEDANCE_VAE_TEMPORAL_DOWNSAMPLE,
    SEEDVR2_LATENT_CHANNELS,
)

_CL = torch.channels_last_3d


def _ck_eligible(x: Tensor) -> bool:
    return x.is_cuda and x.dtype == torch.float16 and x.dim() == 5


def _match_layout(t: Tensor, ref: Tensor) -> Tensor:
    if ref.is_contiguous(memory_format=_CL) and not t.is_contiguous(memory_format=_CL):
        return t.contiguous(memory_format=_CL)
    return t


def _ndhwc_filter(conv: nn.Conv3d) -> None:
    if conv.weight.is_cuda and not conv.weight.is_contiguous(memory_format=_CL):
        conv.weight.data = conv.weight.data.contiguous(memory_format=_CL)


def _clamped_spatial_overlap(overlap: int, tile_size: int) -> int:
    return min(max(0, int(overlap)), max(1, int(tile_size)) - 1)


def tiled_vae(x: Tensor, vae_model: "VideoAutoencoderKLWrapper", tile_size=(512, 512), tile_overlap=(64, 64), encode: bool = True) -> Tensor:
    """Spatial tiled encode/decode with cosine-ramp blending on CPU float32 buffer."""
    _, _, d, h, w = x.shape
    sf_s, sf_t = vae_model.spatial_downsample_factor, vae_model.temporal_downsample_factor
    if encode:
        ti_h, ti_w = tile_size
        ov_h = _clamped_spatial_overlap(tile_overlap[0], ti_h)
        ov_w = _clamped_spatial_overlap(tile_overlap[1], ti_w)
        blend_ov_h, blend_ov_w = ov_h // sf_s, ov_w // sf_s
        target_d = (d + sf_t - 1) // sf_t
        target_h, target_w = (h + sf_s - 1) // sf_s, (w + sf_s - 1) // sf_s
    else:
        ti_h, ti_w = max(1, tile_size[0] // sf_s), max(1, tile_size[1] // sf_s)
        ov_h = _clamped_spatial_overlap(tile_overlap[0] // sf_s, ti_h)
        ov_w = _clamped_spatial_overlap(tile_overlap[1] // sf_s, ti_w)
        blend_ov_h, blend_ov_w = ov_h * sf_s, ov_w * sf_s
        target_d = max(1, d * sf_t - (sf_t - 1))
        target_h, target_w = h * sf_s, w * sf_s

    stride_h, stride_w = max(1, ti_h - ov_h), max(1, ti_w - ov_w)
    storage_device = torch.device("cpu")

    def run(tile: Tensor) -> Tensor:
        tile = tile.contiguous()
        out = vae_model.encode(tile) if encode else vae_model.slicing_decode(tile)
        if out.ndim == 4:
            out = out.unsqueeze(2)
        return out.to(storage_device).float()

    ramp_cache: dict[int, Tensor] = {}

    def get_ramp(steps: int) -> Tensor:
        if steps not in ramp_cache:
            t = torch.linspace(0, 1, steps=steps, device=storage_device, dtype=torch.float32)
            ramp_cache[steps] = 0.5 - 0.5 * torch.cos(t * torch.pi)
        return ramp_cache[steps]

    tile_ranges = []
    for y_idx in range(0, h, stride_h):
        y_end = min(y_idx + ti_h, h)
        if y_idx > 0 and (y_end - y_idx) <= ov_h:
            continue
        for x_idx in range(0, w, stride_w):
            x_end = min(x_idx + ti_w, w)
            if x_idx > 0 and (x_end - x_idx) <= ov_w:
                continue
            tile_ranges.append((y_idx, y_end, x_idx, x_end))

    if h <= ti_h and w <= ti_w:
        result = run(x)[:, :, :target_d, :target_h, :target_w]
        return result.to(dtype=x.dtype)

    result = None
    count = None
    for y_idx, y_end, x_idx, x_end in tile_ranges:
        tile_out = run(x[:, :, :, y_idx:y_end, x_idx:x_end])
        if result is None:
            result = torch.zeros((tile_out.shape[0], tile_out.shape[1], target_d, target_h, target_w), device=storage_device, dtype=torch.float32)
            count = torch.zeros((1, 1, 1, target_h, target_w), device=storage_device, dtype=torch.float32)

        ys = y_idx // sf_s if encode else y_idx * sf_s
        xs = x_idx // sf_s if encode else x_idx * sf_s
        ye, xe = ys + tile_out.shape[3], xs + tile_out.shape[4]
        cur_ov_h = min(blend_ov_h, tile_out.shape[3] // 2)
        cur_ov_w = min(blend_ov_w, tile_out.shape[4] // 2)

        w_h = torch.ones((tile_out.shape[3],), device=storage_device)
        w_w = torch.ones((tile_out.shape[4],), device=storage_device)
        if cur_ov_h > 0:
            r = get_ramp(cur_ov_h)
            if y_idx > 0:
                w_h[:cur_ov_h] = r
            if y_end < h:
                w_h[-cur_ov_h:] = 1.0 - r
        if cur_ov_w > 0:
            r = get_ramp(cur_ov_w)
            if x_idx > 0:
                w_w[:cur_ov_w] = r
            if x_end < w:
                w_w[-cur_ov_w:] = 1.0 - r
        final_weight = w_h.view(1, 1, 1, -1, 1) * w_w.view(1, 1, 1, 1, -1)

        valid_d = min(tile_out.shape[2], result.shape[2])
        tile_out = tile_out[:, :, :valid_d]
        tile_out.mul_(final_weight)
        result[:, :, :valid_d, ys:ye, xs:xe] += tile_out
        count[:, :, :, ys:ye, xs:xe] += final_weight
        del tile_out, final_weight, w_h, w_w

    result.div_(count.clamp(min=1e-6))
    return result.to(dtype=x.dtype)


_NORM_LIMIT = float("inf")


def get_norm_limit() -> float:
    return _NORM_LIMIT


def set_norm_limit(value: Optional[float] = None) -> None:
    global _NORM_LIMIT
    _NORM_LIMIT = float("inf") if value is None else value


class CausalMemoryCache:
    """Minimal temporal tail cache for causal 3D convolutions."""

    def __init__(self, offload: bool = False):
        self.offload = offload
        self.plain: dict = {}
        self._rings: dict = {}
        self._ring_serial = 0

    def push_frames(self, key, frames: Tensor, keep: int) -> None:
        ring = self._rings.setdefault(key, collections.deque())
        for j in range(frames.size(2)):
            self._ring_serial += 1
            sub = (key, self._ring_serial)
            frame = frames[:, :, j : j + 1].clone(memory_format=_CL if frames.is_contiguous(memory_format=_CL) else torch.contiguous_format)
            self[sub] = frame.cpu() if self.offload else frame
            ring.append(sub)
        self.keep_last(key, keep)

    def keep_last(self, key, keep: int) -> None:
        ring = self._rings.get(key, ())
        while len(ring) > keep:
            self.discard(ring.popleft())

    def __setitem__(self, key, value: Tensor) -> None:
        self.discard(key)
        self.plain[key] = value.cpu() if (self.offload and value.is_cuda) else value

    def get(self, key, default=None):
        return self.plain.get(key, default)

    def for_each_frame(self, key, fn, count: Optional[int] = None) -> None:
        for i, sub in enumerate(list(self._rings.get(key, ()))[:count]):
            fn(i, self.plain[sub])

    def pop(self, key, default=None):
        val = self.plain.get(key, default)
        self.discard(key)
        return val

    def discard(self, key) -> None:
        for sub in self._rings.pop(key, ()):
            self.discard(sub)
        self.plain.pop(key, None)

    def free(self) -> None:
        self.plain.clear()
        self._rings.clear()

    def __contains__(self, key) -> bool:
        return key in self.plain or key in self._rings


class MemoryState(Enum):
    DISABLED = 0
    INITIALIZING = 1
    ACTIVE = 2
    UNSET = 3


def _frame_chunked(owner, run, source, chunk, memory_state, memory_cache):
    if not chunk or source[0].size(2) <= chunk:
        return run(source, memory_state, memory_cache)
    local_cache = memory_state == MemoryState.DISABLED or memory_cache is None
    if local_cache:
        memory_cache = CausalMemoryCache(offload=False)
        memory_state = MemoryState.INITIALIZING
    outs = []
    try:
        pieces = list(source.pop().split(chunk, dim=2))
        for i in range(len(pieces)):
            piece, pieces[i] = pieces[i], None
            outs.append(run([piece], memory_state if i == 0 else MemoryState.ACTIVE, memory_cache))
    finally:
        if local_cache:
            memory_cache.free()
    return torch.cat(outs, dim=2)


def get_cache_size(conv_module, input_len: int, pad_len: int, dim: int = 0) -> int:
    dilated_kernel_size = conv_module.dilation[dim] * (conv_module.kernel_size[dim] - 1) + 1
    output_len = (input_len + pad_len - dilated_kernel_size) // conv_module.stride[dim] + 1
    remain_len = input_len + pad_len - ((output_len - 1) * conv_module.stride[dim] + dilated_kernel_size)
    overlap_len = dilated_kernel_size - conv_module.stride[dim]
    return overlap_len + remain_len


class Attention(nn.Module):
    def __init__(self, query_dim: int, norm_num_groups: int, eps: float):
        super().__init__()
        self.group_norm = ops.GroupNorm(num_channels=query_dim, num_groups=norm_num_groups, eps=eps, affine=True)
        self.to_q = ops.Linear(query_dim, query_dim)
        self.to_k = ops.Linear(query_dim, query_dim)
        self.to_v = ops.Linear(query_dim, query_dim)
        self.to_out = nn.ModuleList([ops.Linear(query_dim, query_dim)])
        self.optimized_vae_attention = vae_attention()

    def forward(self, hidden_states: Tensor) -> Tensor:
        b, c, h, w = hidden_states.shape
        x = self.group_norm(hidden_states.view(b, c, h * w)).transpose(1, 2)
        q, k, v = (proj(x).transpose(1, 2).reshape(b, c, h, w) for proj in (self.to_q, self.to_k, self.to_v))
        x = self.optimized_vae_attention(q, k, v).reshape(b, c, h * w).transpose(1, 2)
        return self.to_out[0](x).transpose(1, 2).reshape(b, c, h, w) + hidden_states


def causal_norm_wrapper(norm_layer: nn.GroupNorm, x: Tensor, silu: bool = False) -> Tensor:
    if _ck_eligible(x) and norm_layer.affine:
        weight, bias = ops.cast_bias_weight(norm_layer, x)
        return ops.ck.group_norm_silu_pad3d(
            x, weight, bias, norm_layer.num_groups, norm_layer.eps, (0, 0, 0, 0, 0), silu
        )
    b, c, t, h, w = x.shape
    x = x.transpose(1, 2).reshape(b * t, c, h, w)
    if x.numel() * x.element_size() / 1024**3 > get_norm_limit():
        num_chunks = min(BYTEDANCE_GN_CHUNKS_FP16 if x.element_size() == 2 else BYTEDANCE_GN_CHUNKS_FP32, norm_layer.num_groups)
        num_groups_per_chunk = norm_layer.num_groups // num_chunks
        weights = ops.cast_to_input(norm_layer.weight, x).chunk(num_chunks, dim=0)
        biases = ops.cast_to_input(norm_layer.bias, x).chunk(num_chunks, dim=0)
        xs = list(x.chunk(num_chunks, dim=1))
        for i, (w, bias) in enumerate(zip(weights, biases)):
            xs[i] = F.group_norm(xs[i], num_groups_per_chunk, w, bias, norm_layer.eps)
        x = torch.cat(xs, dim=1)
    else:
        x = norm_layer(x)
    x = x.reshape((b, t, x.size(1), x.size(2), x.size(3))).transpose(1, 2)
    if silu:
        x = F.silu(x)
    return x


class InflatedCausalConv3d(ops.Conv3d):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.temporal_padding = self.padding[0]
        self.padding = (0, *self.padding[1:])
        self.memory_limit = float("inf")

    def _conv_padded(self, x: Tensor, padding) -> Tensor:
        orig_padding, self.padding = self.padding, padding
        try:
            return ops.Conv3d.forward(self, x)
        finally:
            self.padding = orig_padding

    def _conv_without_padding_copy(self, x: Tensor, prev_cache, padding):
        if prev_cache is not None or any(st != 1 for st in self.stride):
            return None
        pads = ((padding[4], padding[5]), (padding[2], padding[3]), (padding[0], padding[1]))
        native = tuple(max(lo, hi) for lo, hi in pads)
        out = self._conv_padded(x, native)
        for i, (dim, (lo, hi)) in enumerate(zip((2, 3, 4), pads)):
            width = self.dilation[i] * (self.kernel_size[i] - 1)
            length = x.size(dim) + lo + hi - width
            start = native[i] - lo
            if start or out.size(dim) != length:
                out = out.narrow(dim, start, length)
        return out

    @staticmethod
    def _padded_input(x: Tensor, prev_cache, padding, concat_dim: int, channels_last: Optional[bool] = None) -> Tensor:
        pads = ((padding[4], padding[5]), (padding[2], padding[3]), (padding[0], padding[1]))
        cache_len = 0 if prev_cache is None else prev_cache.size(concat_dim)
        if cache_len == 0 and not any(lo or hi for lo, hi in pads):
            return x.contiguous(memory_format=_CL) if channels_last else x

        shape = list(x.shape)
        for dim, (lo, hi) in zip((2, 3, 4), pads):
            shape[dim] += lo + hi
        shape[concat_dim] += cache_len
        if channels_last is None:
            channels_last = x.is_contiguous(memory_format=_CL)
        buf = torch.empty(
            shape,
            dtype=x.dtype,
            device=x.device,
            memory_format=_CL if channels_last else torch.contiguous_format,
        )
        for dim, (lo, hi) in zip((2, 3, 4), pads):
            if lo:
                buf.narrow(dim, 0, lo).zero_()
            if hi:
                buf.narrow(dim, shape[dim] - hi, hi).zero_()
        core = buf
        for dim, (lo, hi) in zip((2, 3, 4), pads):
            core = core.narrow(dim, lo, shape[dim] - lo - hi)
        if cache_len:
            core.narrow(concat_dim, 0, cache_len).copy_(prev_cache)
            core.narrow(concat_dim, cache_len, x.size(concat_dim)).copy_(x)
        else:
            core.copy_(x)
        return buf

    def _ck_applies(self, x: Tensor) -> bool:
        return _ck_eligible(x) and self.padding_mode == "zeros" and self.groups == 1 and all(d == 1 for d in self.dilation)

    def _ck_conv(self, padded: Tensor) -> Tensor:
        _ndhwc_filter(self)
        weight, bias = ops.cast_bias_weight(self, padded)
        weight_cl = weight.contiguous(memory_format=_CL)
        return F.conv3d(padded, weight_cl, bias, stride=tuple(self.stride))

    def _symmetric_padding(self):
        return tuple(p for p in reversed(self.padding) for _ in range(2))

    def memory_limit_conv(self, x: Tensor, *, split_dim: int = 3, padding=(0, 0, 0, 0, 0, 0), prev_cache=None) -> Tensor:
        shape = list(x.size())
        if prev_cache is not None:
            shape[split_dim - 1] += prev_cache.size(split_dim - 1)
        for i, pad_sum in enumerate((padding[4] + padding[5], padding[2] + padding[3], padding[0] + padding[1])):
            shape[-3 + i] += pad_sum
        memory_occupy = math.prod(shape) * x.element_size() / 1024**3
        if memory_occupy < self.memory_limit or split_dim == x.ndim:
            if self._ck_applies(x):
                return self._ck_conv(self._padded_input(x, prev_cache, padding, split_dim - 1, channels_last=True))
            out = self._conv_without_padding_copy(x, prev_cache, padding)
            if out is not None:
                return out
            padded = self._padded_input(x, prev_cache, padding, split_dim - 1)
            return self._conv_padded(padded, (0, 0, 0))

        num_splits = math.ceil(memory_occupy / self.memory_limit)
        size_per_split = x.size(split_dim) // num_splits
        split_sizes = [size_per_split] * (num_splits - 1)
        split_sizes += [x.size(split_dim) - sum(split_sizes)]

        xs = list(x.split(split_sizes, dim=split_dim))
        prev_splits = list(prev_cache.split(split_sizes, dim=split_dim)) if prev_cache is not None else None
        cache = None
        for idx in range(len(xs)):
            if prev_splits is not None:
                xs[idx] = torch.cat([prev_splits[idx], xs[idx]], dim=split_dim - 1)
            lpad_dim = (xs[idx].ndim - split_dim - 1) * 2
            rpad_dim = lpad_dim + 1
            pad_list = list(padding)
            pad_list[lpad_dim] = self.padding[split_dim - 2] if idx == 0 else 0
            pad_list[rpad_dim] = self.padding[split_dim - 2] if idx == len(xs) - 1 else 0
            pad_len = pad_list[lpad_dim] + pad_list[rpad_dim]
            pad_t = tuple(pad_list)

            next_cache = None
            cache_len = cache.size(split_dim) if cache is not None else 0
            next_cache_size = get_cache_size(
                conv_module=self,
                input_len=xs[idx].size(split_dim) + cache_len,
                pad_len=pad_len,
                dim=split_dim - 2,
            )
            if next_cache_size != 0:
                next_cache = xs[idx].transpose(0, split_dim)[-next_cache_size:].transpose(0, split_dim)
            xs[idx] = self.memory_limit_conv(xs[idx], split_dim=split_dim + 1, padding=pad_t, prev_cache=cache)
            cache = next_cache

        return torch.cat(xs, dim=split_dim)

    def forward(self, input: Tensor, memory_state: MemoryState = MemoryState.UNSET, memory_cache=None) -> Tensor:
        if memory_state == MemoryState.UNSET:
            raise ValueError("SeedVR2 VAE convolution requires an explicit MemoryState.")
        if memory_cache is None:
            memory_cache = {}
        if memory_state != MemoryState.ACTIVE:
            memory_cache.pop(self, None)
        if (math.isinf(self.memory_limit) or tuple(self.kernel_size) == (1, 1, 1)) and torch.is_tensor(input):
            return self.basic_forward(input, memory_state, memory_cache)
        return self.slicing_forward(input, memory_state, memory_cache)

    def basic_forward(self, input: Tensor, memory_state: MemoryState, memory_cache) -> Tensor:
        mem_size = self.stride[0] - self.kernel_size[0]
        memory = memory_cache.get(self) if memory_cache is not None else None
        if memory is not None and memory_state == MemoryState.ACTIVE:
            head = memory.to(input)
        elif self.temporal_padding:
            head = torch.tile(input[:, :, :1], [1, 1, self.temporal_padding * 2, 1, 1])
        else:
            head = None
        if self._ck_applies(input):
            padded = self._padded_input(input, head, self._symmetric_padding(), 2, channels_last=True)
            if mem_size != 0 and memory_state != MemoryState.DISABLED and memory_cache is not None:
                _, ph, pw = self.padding
                tail = padded[:, :, mem_size:, ph : padded.size(3) - ph or None, pw : padded.size(4) - pw or None]
                memory_cache[self] = tail.detach().clone(memory_format=_CL)
            elif memory_cache is not None and memory_state != MemoryState.DISABLED:
                memory_cache.pop(self, None)
            return self._ck_conv(padded)
        input = input if head is None else torch.cat((_match_layout(head, input), input), dim=2)
        next_memory = input[:, :, mem_size:].detach() if (mem_size != 0 and memory_state != MemoryState.DISABLED) else None
        if memory_cache is not None and memory_state != MemoryState.DISABLED:
            if next_memory is None:
                memory_cache.pop(self, None)
            else:
                memory_cache[self] = next_memory
        return super().forward(input)

    def slicing_forward(self, input: Tensor, memory_state: MemoryState, memory_cache) -> Tensor:
        cache_size = self.kernel_size[0] - self.stride[0]
        memory = memory_cache.get(self)
        if memory is not None:
            cache = _match_layout(memory.to(input), input)
        elif self.temporal_padding:
            cache = _match_layout(torch.tile(input[:, :, :1], [1, 1, self.temporal_padding * 2, 1, 1]), input)
        else:
            cache = None
        if memory_state in (MemoryState.INITIALIZING, MemoryState.ACTIVE) and cache_size != 0:
            if cache_size > input.size(2) and cache is not None:
                input = torch.cat([cache, input], dim=2)
                cache = None
            if cache_size <= input.size(2):
                tail = input[:, :, -cache_size:].detach()
                memory_cache[self] = tail.clone(
                    memory_format=_CL if input.is_contiguous(memory_format=_CL) else torch.contiguous_format
                )
        return self.memory_limit_conv(input, padding=self._symmetric_padding(), prev_cache=cache)


class Upsample3D(nn.Module):
    def __init__(self, channels: int, temporal_up: bool = False):
        super().__init__()
        self.temporal_up = temporal_up
        self.temporal_ratio = 2 if temporal_up else 1
        self.spatial_ratio = 2
        self.upscale_conv = ops.Conv3d(channels, channels * self.spatial_ratio**2 * self.temporal_ratio, kernel_size=1, padding=0)
        self.conv = InflatedCausalConv3d(channels, channels, 3, padding=1)

    def run(self, source, memory_state, memory_cache):
        sr, tr = self.spatial_ratio, self.temporal_ratio
        drop_head = self.temporal_up and memory_state != MemoryState.ACTIVE
        hidden_states = self.upscale_conv(source.pop())
        b, channels, f, h, w = hidden_states.shape
        c = channels // (sr * sr * tr)
        hidden_states = hidden_states.view(b, sr, sr, tr, c, f, h, w).permute(0, 4, 5, 3, 6, 1, 7, 2).reshape(
            b, c, f * tr, h * sr, w * sr
        )
        if drop_head:
            hidden_states = torch.cat((hidden_states[:, :, :1], hidden_states[:, :, 2:]), dim=2)
        return self.conv(hidden_states, memory_state=memory_state, memory_cache=memory_cache)


class Downsample3D(nn.Module):
    def __init__(self, channels: int, temporal_down: bool = False):
        super().__init__()
        self.conv = InflatedCausalConv3d(
            channels,
            channels,
            kernel_size=(3 if temporal_down else 1, 3, 3),
            stride=(2 if temporal_down else 1, 2, 2),
            padding=(1 if temporal_down else 0, 0, 0),
        )

    def run(self, source, memory_state, memory_cache):
        hidden_states = F.pad(source.pop(), (0, 1, 0, 1), mode="constant", value=0)
        return self.conv(hidden_states, memory_state=memory_state, memory_cache=memory_cache)


class ResnetBlock3D(nn.Module):
    def __init__(self, in_channels: int, out_channels: int, groups: int = 32, eps: float = 1e-6):
        super().__init__()
        self.norm1 = ops.GroupNorm(num_groups=groups, num_channels=in_channels, eps=eps, affine=True)
        self.norm2 = ops.GroupNorm(num_groups=groups, num_channels=out_channels, eps=eps, affine=True)
        self.conv1 = InflatedCausalConv3d(in_channels, out_channels, kernel_size=3, stride=1, padding=1)
        self.conv2 = InflatedCausalConv3d(out_channels, out_channels, kernel_size=3, stride=1, padding=1)
        self.conv_shortcut = (
            InflatedCausalConv3d(in_channels, out_channels, kernel_size=1, stride=1, padding=0, bias=True)
            if in_channels != out_channels
            else None
        )

    def forward(self, input_tensor: Tensor, memory_state, memory_cache) -> Tensor:
        hidden_states = causal_norm_wrapper(self.norm1, input_tensor, silu=True)
        hidden_states = self.conv1(hidden_states, memory_state=memory_state, memory_cache=memory_cache)
        hidden_states = causal_norm_wrapper(self.norm2, hidden_states, silu=True)
        hidden_states = self.conv2(hidden_states, memory_state=memory_state, memory_cache=memory_cache)
        if self.conv_shortcut is not None:
            input_tensor = self.conv_shortcut(input_tensor, memory_state=memory_state, memory_cache=memory_cache)
        return hidden_states.add_(input_tensor)


def _run_block(resnets, samplers, source, memory_state, memory_cache):
    sample = source.pop()
    for resnet in resnets:
        sample = resnet(sample, memory_state, memory_cache)
    for sampler in samplers or ():
        box = [sample]
        del sample
        sample = sampler.run(box, memory_state, memory_cache)
    return sample


class DownEncoderBlock3D(nn.Module):
    def __init__(self, in_channels: int, out_channels: int, num_layers: int, resnet_groups: int, add_downsample: bool, temporal_down: bool):
        super().__init__()
        self.resnets = nn.ModuleList(
            [ResnetBlock3D(in_channels if i == 0 else out_channels, out_channels, groups=resnet_groups) for i in range(num_layers)]
        )
        self.downsamplers = nn.ModuleList([Downsample3D(out_channels, temporal_down=temporal_down)]) if add_downsample else None

    def run(self, source, memory_state, memory_cache):
        return _run_block(self.resnets, self.downsamplers, source, memory_state, memory_cache)


class UpDecoderBlock3D(nn.Module):
    def __init__(self, in_channels: int, out_channels: int, num_layers: int, resnet_groups: int, add_upsample: bool, temporal_up: bool):
        super().__init__()
        self.resnets = nn.ModuleList(
            [ResnetBlock3D(in_channels if i == 0 else out_channels, out_channels, groups=resnet_groups) for i in range(num_layers)]
        )
        self.upsamplers = nn.ModuleList([Upsample3D(out_channels, temporal_up=temporal_up)]) if add_upsample else None

    def run(self, source, memory_state, memory_cache):
        return _run_block(self.resnets, self.upsamplers, source, memory_state, memory_cache)


class UNetMidBlock3D(nn.Module):
    def __init__(self, channels: int, resnet_groups: int):
        super().__init__()
        self.attentions = nn.ModuleList([Attention(channels, norm_num_groups=resnet_groups, eps=1e-6)])
        self.resnets = nn.ModuleList([ResnetBlock3D(channels, channels, groups=resnet_groups) for _ in range(2)])

    def forward(self, hidden_states: Tensor, memory_state, memory_cache) -> Tensor:
        hidden_states = self.resnets[0](hidden_states, memory_state, memory_cache)
        b, c, f, h, w = hidden_states.shape
        hidden_states = self.attentions[0](hidden_states.transpose(1, 2).reshape(b * f, c, h, w))
        hidden_states = hidden_states.reshape(b, f, c, h, w).transpose(1, 2)
        return self.resnets[1](hidden_states, memory_state, memory_cache)


class Encoder3D(nn.Module):
    def __init__(self, in_channels: int, out_channels: int, block_out_channels, layers_per_block: int, norm_num_groups: int, temporal_down_num: int):
        super().__init__()
        self.head_blocks = max(0, len(block_out_channels) - temporal_down_num - 1)
        self.conv_in = InflatedCausalConv3d(in_channels, block_out_channels[0], kernel_size=3, stride=1, padding=1)
        self.down_blocks = nn.ModuleList([])
        output_channel = block_out_channels[0]
        for i in range(len(block_out_channels)):
            input_channel = output_channel
            output_channel = block_out_channels[i]
            self.down_blocks.append(
                DownEncoderBlock3D(
                    input_channel,
                    output_channel,
                    num_layers=layers_per_block,
                    resnet_groups=norm_num_groups,
                    add_downsample=i < len(block_out_channels) - 1,
                    temporal_down=i >= len(block_out_channels) - temporal_down_num - 1,
                )
            )
        self.mid_block = UNetMidBlock3D(block_out_channels[-1], resnet_groups=norm_num_groups)
        self.conv_norm_out = ops.GroupNorm(num_channels=block_out_channels[-1], num_groups=norm_num_groups, eps=1e-6)
        self.conv_out = InflatedCausalConv3d(block_out_channels[-1], 2 * out_channels, 3, padding=1)

    head_frames = 1

    def _head(self, source, memory_state, memory_cache):
        box = [self.conv_in(source.pop(), memory_state=memory_state, memory_cache=memory_cache)]
        for down_block in self.down_blocks[: self.head_blocks]:
            box = [down_block.run(box, memory_state, memory_cache)]
        return box.pop()

    def forward(self, sample: Tensor, memory_state, memory_cache) -> Tensor:
        source = [sample]
        del sample
        box = [_frame_chunked(self, self._head, source, self.head_frames, memory_state, memory_cache)]
        for down_block in self.down_blocks[self.head_blocks :]:
            box = [down_block.run(box, memory_state, memory_cache)]
        sample = self.mid_block(box.pop(), memory_state, memory_cache)
        sample = causal_norm_wrapper(self.conv_norm_out, sample, silu=True)
        return self.conv_out(sample, memory_state=memory_state, memory_cache=memory_cache)


class Decoder3D(nn.Module):
    def __init__(self, in_channels: int, out_channels: int, block_out_channels, layers_per_block: int, norm_num_groups: int, temporal_up_num: int):
        super().__init__()
        self.temporal_up_num = temporal_up_num
        self.conv_in = InflatedCausalConv3d(in_channels, block_out_channels[-1], kernel_size=3, stride=1, padding=1)
        self.mid_block = UNetMidBlock3D(block_out_channels[-1], resnet_groups=norm_num_groups)
        self.up_blocks = nn.ModuleList([])
        reversed_block_out_channels = list(reversed(block_out_channels))
        output_channel = reversed_block_out_channels[0]
        for i in range(len(block_out_channels)):
            prev_output_channel = output_channel
            output_channel = reversed_block_out_channels[i]
            self.up_blocks.append(
                UpDecoderBlock3D(
                    prev_output_channel,
                    output_channel,
                    num_layers=layers_per_block + 1,
                    resnet_groups=norm_num_groups,
                    add_upsample=i < len(block_out_channels) - 1,
                    temporal_up=i < temporal_up_num,
                )
            )
        self.conv_norm_out = ops.GroupNorm(num_channels=block_out_channels[0], num_groups=norm_num_groups, eps=1e-6)
        self.conv_out = InflatedCausalConv3d(block_out_channels[0], out_channels, 3, padding=1)

    tail_frames = 1

    def _tail(self, source, memory_state, memory_cache):
        for up_block in self.up_blocks[self.temporal_up_num :]:
            source = [up_block.run(source, memory_state, memory_cache)]
        sample = causal_norm_wrapper(self.conv_norm_out, source.pop(), silu=True)
        return self.conv_out(sample, memory_state=memory_state, memory_cache=memory_cache)

    def forward(self, sample: Tensor, memory_state, memory_cache) -> Tensor:
        sample = self.conv_in(sample, memory_state=memory_state, memory_cache=memory_cache)
        sample = self.mid_block(sample, memory_state, memory_cache)

        *head, last = self.up_blocks[: self.temporal_up_num]
        box = [sample]
        del sample
        for up_block in head:
            box = [up_block.run(box, memory_state, memory_cache)]
        sample = box.pop()
        for resnet in last.resnets:
            sample = resnet(sample, memory_state, memory_cache)

        up = last.upsamplers[0]

        def upsample_and_tail(source, state, cache):
            box_inner = [up.run(source, state, cache)]
            return _frame_chunked(self, self._tail, box_inner, self.tail_frames, state, cache)

        return _frame_chunked(
            last,
            upsample_and_tail,
            [sample],
            max(1, self.tail_frames // up.temporal_ratio),
            memory_state,
            memory_cache,
        )


class VideoAutoencoderKLWrapper(nn.Module):
    spatial_downsample_factor = BYTEDANCE_VAE_SPATIAL_DOWNSAMPLE
    temporal_downsample_factor = BYTEDANCE_VAE_TEMPORAL_DOWNSAMPLE
    slicing_sample_min_size = BYTEDANCE_SLICING_SAMPLE_MIN
    slicing_latent_min_size = BYTEDANCE_SLICING_SAMPLE_MIN // BYTEDANCE_VAE_TEMPORAL_DOWNSAMPLE

    def __init__(self):
        super().__init__()
        self.device = torch.device("cpu")
        self.encoder = Encoder3D(
            3, SEEDVR2_LATENT_CHANNELS, BYTEDANCE_BLOCK_OUT_CHANNELS, layers_per_block=2, norm_num_groups=32, temporal_down_num=2
        )
        self.decoder = Decoder3D(
            SEEDVR2_LATENT_CHANNELS, 3, BYTEDANCE_BLOCK_OUT_CHANNELS, layers_per_block=2, norm_num_groups=32, temporal_up_num=2
        )
        set_norm_limit(BYTEDANCE_VAE_NORM_MEM_GIB)
        for m in self.modules():
            if isinstance(m, InflatedCausalConv3d):
                m.memory_limit = BYTEDANCE_VAE_CONV_MEM_GIB

    def _encode(self, x: Tensor, memory_state=MemoryState.DISABLED, memory_cache=None) -> Tensor:
        h = self.encoder(x.to(self.device), memory_state=memory_state, memory_cache=memory_cache)
        return h.to(x.device)

    def _decode(self, z: Tensor, memory_state=MemoryState.DISABLED, memory_cache=None) -> Tensor:
        out = self.decoder(z.to(self.device), memory_state=memory_state, memory_cache=memory_cache)
        return out.to(z.device)

    def slicing_encode(self, x: Tensor) -> Tensor:
        if x.size(0) > 1:
            return torch.cat([self.slicing_encode(x[i : i + 1]) for i in range(x.size(0))])
        if (x.shape[2] - 1) <= self.slicing_sample_min_size:
            return self._encode(x.to(self.device))
        memory_cache = CausalMemoryCache(offload=False)
        split_size = max(self.slicing_sample_min_size, self.temporal_downsample_factor)
        x_slices = list(x[:, :, 1:].split(split_size=split_size, dim=2))
        if len(x_slices) > 1 and x_slices[-1].shape[2] < self.temporal_downsample_factor:
            x_slices[-2] = torch.cat((x_slices[-2], x_slices[-1]), dim=2)
            x_slices.pop()
        try:
            encoded_slices = [
                self._encode(torch.cat((x[:, :, :1], x_slices[0]), dim=2), memory_state=MemoryState.INITIALIZING, memory_cache=memory_cache)
            ]
            for x_slice in x_slices[1:]:
                encoded_slices.append(self._encode(x_slice, memory_state=MemoryState.ACTIVE, memory_cache=memory_cache))
        finally:
            memory_cache.free()
        return torch.cat(encoded_slices, dim=2)

    def slicing_decode(self, z: Tensor, output_buffer=None) -> Tensor:
        if z.size(0) > 1:
            outs = [
                self.slicing_decode(z[i : i + 1], None if output_buffer is None else output_buffer[i : i + 1])
                for i in range(z.size(0))
            ]
            return output_buffer if output_buffer is not None else torch.cat(outs)
        if (z.shape[2] - 1) <= self.slicing_latent_min_size:
            decoded = self._decode(z)
            return decoded if output_buffer is None else output_buffer.copy_(decoded)
        memory_cache = CausalMemoryCache(offload=False)
        z_slices = z[:, :, 1:].split(split_size=self.slicing_latent_min_size, dim=2)
        decoded_slices = []
        write_pos = 0

        def emit(decoded):
            nonlocal write_pos
            if output_buffer is None:
                decoded_slices.append(decoded)
                return
            output_buffer[:, :, write_pos : write_pos + decoded.size(2)].copy_(decoded)
            write_pos += decoded.size(2)

        try:
            emit(self._decode(torch.cat((z[:, :, :1], z_slices[0]), dim=2), memory_state=MemoryState.INITIALIZING, memory_cache=memory_cache))
            for z_slice in z_slices[1:]:
                emit(self._decode(z_slice, memory_state=MemoryState.ACTIVE, memory_cache=memory_cache))
        finally:
            memory_cache.free()
        return output_buffer if output_buffer is not None else torch.cat(decoded_slices, dim=2)

    def encode(self, x: Tensor, device=None) -> Tensor:
        if x.ndim == 4:
            x = x.unsqueeze(2)
        if device is not None:
            self.device = torch.device(device)
        else:
            self.device = next(self.parameters()).device
        return self.slicing_encode(x).chunk(2, dim=1)[0].squeeze(2)

    def decode(self, z: Tensor, device=None) -> Tensor:
        latent = z / BYTEDANCE_VAE_SCALING_FACTOR + BYTEDANCE_VAE_SHIFTING_FACTOR
        self.device = torch.device(device) if device is not None else next(self.parameters()).device
        return self.slicing_decode(latent)

    def encode_tiled(self, x: Tensor, tile_x: int = 512, tile_y: int = 512, overlap: int = 128) -> Tensor:
        self.device = next(self.parameters()).device
        return tiled_vae(x, self, tile_size=(tile_y, tile_x), tile_overlap=(overlap, overlap), encode=True)

    def decode_tiled(self, z: Tensor, tile_x: int = 64, tile_y: int = 64, overlap: int = 16) -> Tensor:
        self.device = next(self.parameters()).device
        latent = z.reshape(z.shape[0], SEEDVR2_LATENT_CHANNELS, -1, z.shape[-2], z.shape[-1])
        latent = latent / BYTEDANCE_VAE_SCALING_FACTOR + BYTEDANCE_VAE_SHIFTING_FACTOR
        sf = self.spatial_downsample_factor
        tile_h, tile_w, ov = tile_y * sf, tile_x * sf, overlap * sf
        return tiled_vae(
            latent,
            self,
            tile_size=(tile_h, tile_w),
            tile_overlap=(min(ov, max(0, tile_h - 8)), min(ov, max(0, tile_w - 8))),
            encode=False,
        )
