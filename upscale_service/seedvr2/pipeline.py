"""Standalone SeedVR2 inference pipeline (zero ComfyUI imports)."""
from __future__ import annotations

import gc
import io
import random
from pathlib import Path
from typing import Optional

import numpy as np
import torch
import torch.nn.functional as F
from PIL import Image
from safetensors.torch import load_file as load_safetensors

from . import ops
from .color_fix import adain_color_transfer, lab_color_transfer, wavelet_color_transfer
from .constants import BYTEDANCE_VAE_SCALING_FACTOR, SEEDVR2_OOM_BACKOFF_DIVISOR
from .model import NaDiT
from .vae import VideoAutoencoderKLWrapper


def _cuda_empty_cache() -> None:
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()
        try:
            torch.cuda.ipc_collect()
        except Exception:
            pass


def _div_pad_16(x: torch.Tensor) -> torch.Tensor:
    _, _, _, h, w = x.shape
    pad_h = (16 - (h % 16)) % 16
    pad_w = (16 - (w % 16)) % 16
    if pad_h == 0 and pad_w == 0:
        return x
    # pad last 2 spatial dims (W_left, W_right, H_top, H_bottom) on 5D tensor via reshape
    b, c, t, _, _ = x.shape
    x4 = x.permute(0, 2, 1, 3, 4).reshape(b * t, c, h, w)
    x4 = F.pad(x4, (0, pad_w, 0, pad_h), mode="constant", value=0.0)
    return x4.reshape(b, t, c, h + pad_h, w + pad_w).permute(0, 2, 1, 3, 4).contiguous()


def _color_transfer(decoded_raw: torch.Tensor, ref_raw: torch.Tensor, method: str, color_device: torch.device) -> torch.Tensor:
    method = (method or "lab").lower()
    if method == "none":
        return decoded_raw
    # Shapes are (1, 3, H, W)
    b_t = decoded_raw.shape[0]
    if method == "lab":
        fn = lab_color_transfer
    elif method == "wavelet":
        fn = wavelet_color_transfer
    elif method == "adain":
        fn = adain_color_transfer
    else:
        raise ValueError(f"Unknown color_correction method: {method!r}")

    out_chunks = []
    chunk_size = b_t
    while True:
        try:
            out_chunks.clear()
            for start in range(0, b_t, chunk_size):
                end = min(start + chunk_size, b_t)
                dc = decoded_raw[start:end].to(device=color_device).clone()
                rc = ref_raw[start:end].to(device=color_device).clone()
                res = fn(dc, rc).to(device="cpu")
                out_chunks.append(res)
            break
        except RuntimeError as exc:
            if "out of memory" not in str(exc).lower() or color_device.type != "cuda":
                raise
            _cuda_empty_cache()
            if chunk_size <= 1:
                # Fallback cleanly to CPU float32
                color_device = torch.device("cpu")
            else:
                chunk_size = max(1, chunk_size // SEEDVR2_OOM_BACKOFF_DIVISOR)
    return torch.cat(out_chunks, dim=0)


class SeedVR2Pipeline:
    """Loads SeedVR2 NaDiT (INT8 ConvRot or FP16/BF16) + ByteDance Causal VAE and runs upscaling."""

    def __init__(self) -> None:
        self.dit: Optional[NaDiT] = None
        self.vae: Optional[VideoAutoencoderKLWrapper] = None
        self.device: torch.device = torch.device("cuda:0" if torch.cuda.is_available() else "cpu")
        self.dit_dtype: torch.dtype = torch.bfloat16
        self.vae_dtype: torch.dtype = torch.float16
        self.unet_path: str = ""
        self.vae_path: str = ""

    @property
    def is_loaded(self) -> bool:
        return self.dit is not None and self.vae is not None

    def load(self, unet_path: str, vae_path: str, device: str = "cuda:0") -> None:
        if not unet_path or not Path(unet_path).is_file():
            raise FileNotFoundError(f"SeedVR2 diffusion model not found: {unet_path!r}")
        if not vae_path or not Path(vae_path).is_file():
            raise FileNotFoundError(f"SeedVR2 VAE model not found: {vae_path!r}")

        self.unload()
        target_dev = torch.device(device if (device != "cpu" and torch.cuda.is_available()) else "cpu")
        self.device = target_dev
        if target_dev.type == "cuda":
            self.dit_dtype = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
            self.vae_dtype = torch.float16
        else:
            self.dit_dtype = torch.float32
            self.vae_dtype = torch.float32

        # 1. Load DiT directly on meta -> assign=True -> CUDA (prevents double RAM allocation)
        dit_sd = load_safetensors(unet_path, device="cpu")
        cfg = ops.detect_seedvr2_dit_config(dit_sd)
        with torch.device("meta"):
            dit = NaDiT(
                norm_eps=cfg["norm_eps"],
                num_layers=cfg["num_layers"],
                mlp_type=cfg["mlp_type"],
                vid_dim=cfg["vid_dim"],
                heads=cfg["heads"],
                mm_layers=cfg.get("mm_layers", 10),
                rope_dim=cfg.get("rope_dim", 128),
                rope_type=cfg.get("rope_type", "mmrope3d"),
                vid_out_norm=cfg.get("vid_out_norm"),
                image_model=cfg.get("image_model"),
                device="meta",
                dtype=self.dit_dtype,
                operations=ops,
            )
        dit.load_state_dict(dit_sd, strict=False, assign=True)
        del dit_sd
        dit.eval()
        ops.move_seedvr2_model(dit, target_dev, self.dit_dtype)

        # 2. Load VAE and keep parked on CPU until encode/decode to maximize VRAM headroom
        vae_sd = load_safetensors(vae_path, device="cpu")
        with torch.device("meta"):
            vae = VideoAutoencoderKLWrapper()
        vae.load_state_dict(vae_sd, strict=False, assign=True)
        del vae_sd
        vae.eval()
        vae.to(device="cpu", dtype=self.vae_dtype)

        self.dit = dit
        self.vae = vae
        self.unet_path = str(unet_path)
        self.vae_path = str(vae_path)
        _cuda_empty_cache()

    def unload(self) -> None:
        if self.dit is not None:
            del self.dit
            self.dit = None
        if self.vae is not None:
            del self.vae
            self.vae = None
        self.unet_path = ""
        self.vae_path = ""
        _cuda_empty_cache()

    def upscale(
        self,
        image_bytes: bytes,
        target_long: int,
        *,
        color_correction: str = "lab",
        tile: int = 512,
        steps: int = 1,
        seed: int = -1,
    ) -> tuple[bytes, int, int]:
        if not self.is_loaded:
            raise RuntimeError("SeedVR2 models are not loaded")

        assert self.dit is not None and self.vae is not None

        with Image.open(io.BytesIO(image_bytes)) as im:
            im.load()
            has_alpha = im.mode in ("RGBA", "LA") or ("transparency" in im.info)
            if has_alpha:
                rgba = im.convert("RGBA")
                src_w, src_h = rgba.size
                rgb_im = rgba.convert("RGB")
                alpha_im = rgba.getchannel("A")
            else:
                rgb_im = im.convert("RGB")
                src_w, src_h = rgb_im.size
                alpha_im = None

        mult = round(min(8.0, max(1.0, float(target_long) / max(src_w, src_h))), 3)
        ref_w = max(16, round(src_w * mult))
        ref_h = max(16, round(src_h * mult))

        resized_rgb = rgb_im.resize((ref_w, ref_h), Image.Resampling.LANCZOS)
        resized_alpha = alpha_im.resize((ref_w, ref_h), Image.Resampling.LANCZOS) if alpha_im is not None else None

        arr = np.asarray(resized_rgb, dtype=np.float32) / 255.0  # H, W, 3 in [0, 1]
        ref_01 = torch.from_numpy(arr).permute(2, 0, 1).unsqueeze(0).clamp_(0.0, 1.0)  # (1, 3, H, W)
        x_in = ref_01.unsqueeze(2)  # (1, 3, 1, H, W)
        x_pad = _div_pad_16(x_in)
        x_pad_raw = x_pad.mul(2.0).sub_(1.0)

        tile_px = max(128, int(tile))
        tile_latent = max(16, tile_px // 8)
        ov_latent = min(16, max(4, tile_latent // 4))

        with torch.inference_mode():
            # --- Stage 1: VAE Tiled Encode ---
            self.vae.to(device=self.device, dtype=self.vae_dtype)
            try:
                latent = self.vae.encode_tiled(
                    x_pad_raw.to(device=self.device, dtype=self.vae_dtype),
                    tile_x=tile_px,
                    tile_y=tile_px,
                    overlap=128,
                )
            finally:
                self.vae.to(device="cpu")
                _cuda_empty_cache()

            if latent.ndim == 4:
                latent = latent.unsqueeze(2)
            latent = (latent * BYTEDANCE_VAE_SCALING_FACTOR).to(device=self.device, dtype=self.dit_dtype)
            del x_pad, x_pad_raw

            # --- Stage 2: SeedVR2 Flow Sampling ---
            b, _, t, lh, lw = latent.shape
            mask = torch.ones((b, 1, t, lh, lw), device=self.device, dtype=self.dit_dtype)
            condition = torch.cat([latent, mask], dim=1)
            del mask

            used_seed = seed if seed >= 0 else random.randint(1, 2**31 - 1)
            gen = torch.Generator(device="cpu").manual_seed(used_seed)
            x = torch.randn(latent.shape, generator=gen, dtype=torch.float32).to(device=self.device, dtype=self.dit_dtype)

            n_steps = max(1, int(steps))
            sigmas = torch.linspace(1.0, 0.0, n_steps + 1, device=self.device, dtype=torch.float32)
            context = self.dit.positive_conditioning.unsqueeze(0).to(device=self.device, dtype=self.dit_dtype)

            for i in range(n_steps):
                t_val = torch.tensor([sigmas[i].item() * 1000.0], device=self.device, dtype=self.dit_dtype)
                pred = self.dit(x, t_val, context, condition=condition, cond_or_uncond=(0,))
                dt = (sigmas[i + 1] - sigmas[i]).to(x.dtype)
                x = x + dt * pred
                del pred

            del condition, context, latent, t_val
            _cuda_empty_cache()

            # --- Stage 3: VAE Tiled Decode ---
            self.vae.to(device=self.device, dtype=self.vae_dtype)
            try:
                decoded = self.vae.decode_tiled(
                    x.to(device=self.device, dtype=self.vae_dtype),
                    tile_x=tile_latent,
                    tile_y=tile_latent,
                    overlap=ov_latent,
                )
            finally:
                self.vae.to(device="cpu")
                del x
                _cuda_empty_cache()

            # Crop spatial padding back to (ref_h, ref_w)
            decoded_raw = decoded[:, :, 0, :ref_h, :ref_w].cpu().float()
            del decoded

            # --- Stage 4: Color Correction + Postprocess ---
            method = (color_correction or "lab").lower()
            if method != "none":
                ref_raw = ref_01.mul(2.0).sub_(1.0)
                color_dev = self.device if self.device.type == "cuda" else torch.device("cpu")
                corrected_raw = _color_transfer(decoded_raw, ref_raw, method, color_dev)
                out_01 = corrected_raw.add_(1.0).div_(2.0).clamp_(0.0, 1.0)
                del ref_raw, corrected_raw
            else:
                out_01 = decoded_raw.add_(1.0).div_(2.0).clamp_(0.0, 1.0)
            del decoded_raw
            _cuda_empty_cache()

        # Match SeedVR2PostProcessing even crop
        h2 = ref_h - (ref_h % 2)
        w2 = ref_w - (ref_w % 2)
        out_01 = out_01[:, :, :h2, :w2]
        out_u8 = (out_01[0].permute(1, 2, 0).numpy() * 255.0).round().clip(0, 255).astype(np.uint8)
        out_img = Image.fromarray(out_u8, mode="RGB")

        if resized_alpha is not None:
            if (h2, w2) != (ref_h, ref_w):
                resized_alpha = resized_alpha.crop((0, 0, w2, h2))
            out_img = out_img.convert("RGBA")
            out_img.putalpha(resized_alpha)

        buf = io.BytesIO()
        out_img.save(buf, format="PNG")
        return buf.getvalue(), w2, h2
