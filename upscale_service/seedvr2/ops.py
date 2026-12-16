"""Standalone neural ops, INT8 ConvRot quantized Linear loader, and comfy_kitchen wrappers."""
from __future__ import annotations

import json
import math
from typing import Any, Optional

import comfy_kitchen as _ck
import torch
import torch.nn as nn
import torch.nn.functional as F


class _CKWrapper:
    """Thin wrapper over comfy_kitchen kernels with safe dtype/shape handling."""

    @staticmethod
    def apply_rope1(x: torch.Tensor, freqs_cis: torch.Tensor) -> torch.Tensor:
        return _ck.apply_rope1(x, freqs_cis)

    @staticmethod
    def apply_rope1_(x: torch.Tensor, freqs_cis: torch.Tensor) -> torch.Tensor:
        return _ck.apply_rope1_(x, freqs_cis)

    @staticmethod
    def rms_adaln(x: torch.Tensor, scale: torch.Tensor, shift: torch.Tensor, eps: float = 1e-6) -> torch.Tensor:
        return _ck.rms_adaln(x, scale, shift, eps)

    @staticmethod
    def int8_linear(
        x: torch.Tensor,
        qdata: torch.Tensor,
        scale: torch.Tensor,
        bias: Optional[torch.Tensor] = None,
        out_dtype: Optional[torch.dtype] = None,
        *,
        convrot: bool = False,
        convrot_groupsize: int = 256,
    ) -> torch.Tensor:
        return _ck.int8_linear(
            x,
            qdata,
            scale,
            bias,
            out_dtype or x.dtype,
            convrot=convrot,
            convrot_groupsize=convrot_groupsize,
        )

    @staticmethod
    def fp16_conv3d(
        x: torch.Tensor,
        weight: torch.Tensor,
        bias: Optional[torch.Tensor] = None,
        residual: Optional[torch.Tensor] = None,
        stride: int | tuple[int, int, int] = 1,
        out: Optional[torch.Tensor] = None,
    ) -> torch.Tensor:
        return _ck.fp16_conv3d(x, weight, bias, residual=residual, stride=stride, out=out)

    @staticmethod
    def group_norm_silu_pad3d(
        x: torch.Tensor,
        weight: Optional[torch.Tensor],
        bias: Optional[torch.Tensor],
        num_groups: int,
        eps: float,
        pad: tuple[int, int, int, int, int],
        silu: bool,
        *,
        zero_pad: bool = False,
        out: Optional[torch.Tensor] = None,
    ) -> torch.Tensor:
        return _ck.group_norm_silu_pad3d(
            x, weight, bias, num_groups, eps, pad, silu, zero_pad=zero_pad, out=out
        )


ck = _CKWrapper()


def cast_to_input(tensor: torch.Tensor, ref: torch.Tensor) -> torch.Tensor:
    if tensor.device == ref.device and tensor.dtype == ref.dtype:
        return tensor
    return tensor.to(device=ref.device, dtype=ref.dtype)


def cast_bias_weight(mod: nn.Module, ref: torch.Tensor) -> tuple[torch.Tensor, Optional[torch.Tensor]]:
    weight = getattr(mod, "weight", None)
    bias = getattr(mod, "bias", None)
    if weight is not None:
        weight = cast_to_input(weight, ref)
    if bias is not None:
        bias = cast_to_input(bias, ref)
    return weight, bias


def get_timestep_embedding(
    timesteps: torch.Tensor,
    embedding_dim: int,
    flip_sin_to_cos: bool = False,
    downscale_freq_shift: float = 1,
) -> torch.Tensor:
    assert len(timesteps.shape) == 1
    half_dim = embedding_dim // 2
    emb = math.log(10000) / (half_dim - downscale_freq_shift)
    emb = torch.exp(torch.arange(half_dim, dtype=torch.float32, device=timesteps.device) * -emb)
    emb = timesteps.float()[:, None] * emb[None, :]
    emb = torch.cat([torch.sin(emb), torch.cos(emb)], dim=1)
    if flip_sin_to_cos:
        emb = torch.cat([emb[:, half_dim:], emb[:, :half_dim]], dim=-1)
    if embedding_dim % 2 == 1:
        emb = F.pad(emb, (0, 1, 0, 0))
    return emb


class Linear(nn.Linear):
    """Linear layer that transparently loads & executes INT8 TensorWise/ConvRot safetensors weights."""

    def __init__(self, in_features: int, out_features: int, bias: bool = True, device=None, dtype=None):
        super().__init__(in_features, out_features, bias=bias, device=device, dtype=dtype)
        self.is_quantized: bool = False
        self.convrot: bool = False
        self.convrot_groupsize: int = 256
        self.weight_scale: Optional[torch.Tensor] = None

    def _load_from_state_dict(
        self,
        state_dict: dict[str, Any],
        prefix: str,
        local_metadata: dict[str, Any],
        strict: bool,
        missing_keys: list[str],
        unexpected_keys: list[str],
        error_msgs: list[str],
    ) -> None:
        quant_key = prefix + "comfy_quant"
        scale_key = prefix + "weight_scale"
        weight_key = prefix + "weight"
        bias_key = prefix + "bias"

        qinfo: Optional[dict[str, Any]] = None
        if quant_key in state_dict:
            qt = state_dict.pop(quant_key)
            try:
                qinfo = json.loads(bytes(qt.tolist()).decode("utf-8"))
            except Exception:
                qinfo = None

        w_scale = state_dict.pop(scale_key, None) if scale_key in state_dict else None

        if qinfo is not None and qinfo.get("format") == "int8_tensorwise" and weight_key in state_dict:
            w = state_dict.pop(weight_key)
            self.weight = nn.Parameter(w, requires_grad=False)
            if w_scale is not None:
                self.weight_scale = nn.Parameter(w_scale.float(), requires_grad=False)
            self.is_quantized = True
            self.convrot = bool(qinfo.get("convrot", False))
            self.convrot_groupsize = int(qinfo.get("convrot_groupsize", 256))
            if bias_key in state_dict:
                b = state_dict.pop(bias_key)
                self.bias = nn.Parameter(b, requires_grad=False)
            elif self.bias is not None and self.bias.is_meta:
                self.bias = None
            return

        super()._load_from_state_dict(
            state_dict, prefix, local_metadata, strict, missing_keys, unexpected_keys, error_msgs
        )

    def forward(self, input: torch.Tensor) -> torch.Tensor:
        if self.is_quantized and self.weight_scale is not None:
            w = self.weight if self.weight.device == input.device else self.weight.to(device=input.device)
            s = self.weight_scale
            if s.device != input.device or s.dtype != torch.float32:
                s = s.to(device=input.device, dtype=torch.float32)
            b = None
            if self.bias is not None:
                b = cast_to_input(self.bias, input)
            return ck.int8_linear(
                input,
                w,
                s,
                b,
                input.dtype,
                convrot=self.convrot,
                convrot_groupsize=self.convrot_groupsize,
            )

        w, b = cast_bias_weight(self, input)
        return F.linear(input, w, b)


class RMSNorm(nn.Module):
    def __init__(
        self,
        normalized_shape: int | tuple[int, ...],
        eps: float = 1e-6,
        elementwise_affine: bool = True,
        device=None,
        dtype=None,
    ):
        super().__init__()
        if isinstance(normalized_shape, int):
            normalized_shape = (normalized_shape,)
        self.normalized_shape = tuple(normalized_shape)
        self.eps = eps
        self.elementwise_affine = elementwise_affine
        if self.elementwise_affine:
            self.weight = nn.Parameter(torch.ones(self.normalized_shape, device=device, dtype=dtype))
        else:
            self.register_parameter("weight", None)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        w = cast_to_input(self.weight, x) if self.weight is not None else None
        return F.rms_norm(x, self.normalized_shape, w, self.eps)


class GroupNorm(nn.GroupNorm):
    def forward(self, input: torch.Tensor) -> torch.Tensor:
        w, b = cast_bias_weight(self, input)
        return F.group_norm(input, self.num_groups, w, b, self.eps)


class Conv2d(nn.Conv2d):
    def forward(self, input: torch.Tensor) -> torch.Tensor:
        w, b = cast_bias_weight(self, input)
        return self._conv_forward(input, w, b)


class Conv3d(nn.Conv3d):
    def forward(self, input: torch.Tensor) -> torch.Tensor:
        w, b = cast_bias_weight(self, input)
        return self._conv_forward(input, w, b)


def move_seedvr2_model(model: nn.Module, device: torch.device | str, compute_dtype: torch.dtype) -> nn.Module:
    """Move a loaded SeedVR2 DiT onto device without casting INT8 weights or FP32 scales."""
    target_device = torch.device(device)
    for mod in model.modules():
        if isinstance(mod, Linear) and mod.is_quantized:
            mod.weight = nn.Parameter(mod.weight.data.to(device=target_device), requires_grad=False)
            if mod.weight_scale is not None:
                mod.weight_scale = nn.Parameter(
                    mod.weight_scale.data.to(device=target_device, dtype=torch.float32),
                    requires_grad=False,
                )
            if mod.bias is not None:
                mod.bias = nn.Parameter(
                    mod.bias.data.to(device=target_device, dtype=compute_dtype),
                    requires_grad=False,
                )
        else:
            for pname, p in list(mod._parameters.items()):
                if p is not None:
                    dt = compute_dtype if p.is_floating_point() else p.dtype
                    mod._parameters[pname] = nn.Parameter(
                        p.data.to(device=target_device, dtype=dt),
                        requires_grad=False,
                    )
            for bname, buf in list(mod._buffers.items()):
                if buf is not None:
                    dt = compute_dtype if buf.is_floating_point() else buf.dtype
                    mod._buffers[bname] = buf.data.to(device=target_device, dtype=dt)
    return model


def detect_seedvr2_dit_config(state_dict: dict[str, torch.Tensor]) -> dict[str, Any]:
    """Detect SeedVR2 DiT architecture (7B separate, 7B swiglu, or 3B swiglu) from checkpoint keys."""
    if "blocks.35.mlp.vid.proj_out.weight" in state_dict and state_dict["blocks.35.mlp.vid.proj_out.weight"].shape[0] == 3072:
        return {
            "image_model": "seedvr2",
            "vid_dim": 3072,
            "heads": 24,
            "num_layers": 36,
            "mm_layers": 36,
            "norm_eps": 1e-5,
            "rope_type": "rope3d",
            "rope_dim": 64,
            "mlp_type": "normal",
        }
    if "blocks.35.mlp.all.proj_in_gate.weight" in state_dict:
        return {
            "image_model": "seedvr2",
            "vid_dim": 3072,
            "heads": 24,
            "num_layers": 36,
            "mm_layers": 10,
            "norm_eps": 1e-5,
            "rope_type": "rope3d",
            "rope_dim": 64,
            "mlp_type": "swiglu",
        }
    if "blocks.31.mlp.all.proj_in_gate.weight" in state_dict:
        return {
            "image_model": "seedvr2",
            "vid_dim": 2560,
            "heads": 20,
            "num_layers": 32,
            "norm_eps": 1e-5,
            "mlp_type": "swiglu",
            "vid_out_norm": True,
        }
    raise ValueError("Unrecognized SeedVR2 DiT checkpoint structure")
