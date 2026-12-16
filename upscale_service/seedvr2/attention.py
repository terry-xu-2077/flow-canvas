"""Standalone variable-length SDPA and VAE spatial attention for SeedVR2."""
from __future__ import annotations

import torch
import torch.nn.functional as F


def _var_attention_qkv(q, k, v, heads, skip_reshape):
    if skip_reshape:
        return q, k, v, q.shape[-1]
    total_tokens, embed_dim = q.shape
    head_dim = embed_dim // heads
    return (
        q.view(total_tokens, heads, head_dim),
        k.view(k.shape[0], heads, head_dim),
        v.view(v.shape[0], heads, head_dim),
        head_dim,
    )


def _var_attention_output(out, heads, head_dim, skip_output_reshape):
    if skip_output_reshape:
        return out
    return out.reshape(-1, heads * head_dim)


def _equal_length_runs(lengths):
    """(start, stop) sequence spans over which the sequence length is constant."""
    runs = []
    start = 0
    for i in range(1, len(lengths) + 1):
        if i == len(lengths) or lengths[i] != lengths[start]:
            runs.append((start, i))
            start = i
    return runs


def var_attention_optimized_split(
    q,
    k,
    v,
    heads,
    cu_seqlens_q,
    cu_seqlens_k,
    *args,
    skip_reshape: bool = False,
    skip_output_reshape: bool = False,
    **kwargs,
):
    q, k, v, head_dim = _var_attention_qkv(q, k, v, heads, skip_reshape)
    if k.shape[0] != v.shape[0]:
        raise ValueError("cu_seqlens_k does not match v token count")
    if len(cu_seqlens_q) != len(cu_seqlens_k):
        raise ValueError("cu_seqlens_q and cu_seqlens_k must describe the same sequence count")

    q_lens = [end - start for start, end in zip(cu_seqlens_q, cu_seqlens_q[1:])]
    k_lens = [end - start for start, end in zip(cu_seqlens_k, cu_seqlens_k[1:])]

    out = torch.empty((cu_seqlens_q[-1], heads, head_dim), device=q.device, dtype=q.dtype)
    for first, last in _equal_length_runs(list(zip(q_lens, k_lens))):
        n = last - first
        len_q, len_k = q_lens[first], k_lens[first]
        q_slice = slice(cu_seqlens_q[first], cu_seqlens_q[last])
        k_slice = slice(cu_seqlens_k[first], cu_seqlens_k[last])
        q_i = q[q_slice].reshape(n, len_q, heads, head_dim).transpose(1, 2)
        k_i = k[k_slice].reshape(n, len_k, heads, head_dim).transpose(1, 2)
        v_i = v[k_slice].reshape(n, len_k, heads, head_dim).transpose(1, 2)
        out_i = F.scaled_dot_product_attention(q_i, k_i, v_i, attn_mask=None, dropout_p=0.0, is_causal=False)
        out[q_slice] = out_i.transpose(1, 2).reshape(n * len_q, heads, head_dim)

    return _var_attention_output(out, heads, head_dim, skip_output_reshape)


optimized_var_attention = var_attention_optimized_split


def pytorch_attention(q: torch.Tensor, k: torch.Tensor, v: torch.Tensor) -> torch.Tensor:
    """Single-head spatial attention over (B, C, H, W) used inside the SeedVR2 VAE mid-block."""
    orig_shape = q.shape
    B, C = orig_shape[0], orig_shape[1]
    q_s = q.view(B, 1, C, -1).transpose(2, 3).contiguous()
    k_s = k.view(B, 1, C, -1).transpose(2, 3).contiguous()
    v_s = v.view(B, 1, C, -1).transpose(2, 3).contiguous()
    out = F.scaled_dot_product_attention(q_s, k_s, v_s, attn_mask=None, dropout_p=0.0, is_causal=False)
    return out.transpose(2, 3).reshape(orig_shape)


def vae_attention():
    return pytorch_attention
