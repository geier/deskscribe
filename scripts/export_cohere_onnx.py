#!/usr/bin/env python3
"""Export Cohere Transcribe 2 (cohere_asr_v2) to the ONNX graphs DeskScribe runs natively.

Two graphs are written:

- encoder-model.onnx: features [1, 128, T] -> cross-attention keys/values for every decoder
  layer, [L, 1, H, S, D] each. The encoder, the projector to the decoder width, and each
  layer's cross-attention K/V projection (with its QK norm) run once per audio chunk.
- decoder-model.onnx: one autoregressive step. Takes new token ids, their positions, the
  self-attention cache [L, 1, KV, P, D] and the cross K/V; returns the logits of the last
  token and the self-attention cache extended by the new tokens.

The decoder is re-implemented with plain tensor ops on top of the Hugging Face modules,
so the graphs carry no Hugging Face cache objects. Requires transformers>=5.27.
"""
import argparse
import json
import shutil
from pathlib import Path

import numpy as np
import torch
from torch import nn


DEFAULT_MODEL_REPO = "CohereLabs/cohere-transcribe-2.0-nano"
APACHE_2_URL = "https://www.apache.org/licenses/LICENSE-2.0"
MEL_FILTERBANK_FILE = "mel_fbanks_cohere128.bin"
ENCODER_FILE = "encoder-model.onnx"
DECODER_FILE = "decoder-model.onnx"
TOKENS_FILE = "tokens.json"
OPSET = 17
QUANT_BLOCK_SIZE = 32


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Export Cohere Transcribe 2 to DeskScribe ONNX graphs.")
    parser.add_argument("--model-repo", default=DEFAULT_MODEL_REPO, help="Hugging Face repo id or local directory.")
    parser.add_argument("--source-repo", default=None, help="Hugging Face repo id recorded in metadata when --model-repo is a local directory.")
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--quantize", choices=("none", "int8"), default="int8")
    parser.add_argument("--keep-float", action="store_true", help="Keep the float32 graphs next to the quantized ones.")
    return parser.parse_args()


def rotate_half(x: torch.Tensor) -> torch.Tensor:
    half = x.shape[-1] // 2
    return torch.cat((-x[..., half:], x[..., :half]), dim=-1)


class PointwiseConvAsLinear(nn.Module):
    """A kernel-size-1 Conv1d expressed as a MatMul, so int8 weight-only quantization covers it."""

    def __init__(self, conv: nn.Conv1d):
        super().__init__()
        assert conv.kernel_size == (1,) and conv.groups == 1, conv
        self.weight = nn.Parameter(conv.weight.detach().squeeze(-1).clone(), requires_grad=False)
        self.bias = None if conv.bias is None else nn.Parameter(conv.bias.detach().clone(), requires_grad=False)

    def forward(self, hidden_states: torch.Tensor) -> torch.Tensor:
        # [batch, channels, time] -> [batch, out_channels, time]
        return nn.functional.linear(hidden_states.transpose(1, 2), self.weight, self.bias).transpose(1, 2)


class EncoderExport(nn.Module):
    def __init__(self, model):
        super().__init__()
        for block in model.model.encoder.layers:
            block.conv.pointwise_conv1 = PointwiseConvAsLinear(block.conv.pointwise_conv1)
            block.conv.pointwise_conv2 = PointwiseConvAsLinear(block.conv.pointwise_conv2)
        self.encoder = model.model.encoder
        self.projector = model.model.multi_modal_projector
        self.layers = model.model.decoder.layers
        config = model.config.decoder_config
        self.num_heads = config.num_attention_heads
        self.head_dim = config.head_dim

    def forward(self, features: torch.Tensor):
        # DeskScribe's preprocessor produces [1, mels, frames]; the encoder expects [1, frames, mels].
        hidden = self.encoder(features.transpose(1, 2)).last_hidden_state
        encoder_states = self.projector(hidden)
        frames = encoder_states.shape[1]
        keys = []
        values = []
        for layer in self.layers:
            attention = layer.encoder_attn
            key = attention.k_proj(encoder_states).view(1, frames, self.num_heads, self.head_dim)
            keys.append(attention.k_norm(key).transpose(1, 2))
            values.append(attention.v_proj(encoder_states).view(1, frames, self.num_heads, self.head_dim).transpose(1, 2))
        return torch.stack(keys), torch.stack(values)


class DecoderStepExport(nn.Module):
    def __init__(self, model):
        super().__init__()
        decoder = model.model.decoder
        config = model.config.decoder_config
        self.embed_tokens = decoder.embed_tokens
        self.layers = decoder.layers
        self.norm = decoder.norm
        self.rotary_emb = decoder.rotary_emb
        self.proj_out = model.proj_out
        self.num_heads = config.num_attention_heads
        self.num_kv_heads = config.num_key_value_heads
        self.head_dim = config.head_dim
        self.scaling = self.head_dim ** -0.5

    def forward(self, input_ids, position_ids, past_keys, past_values, cross_keys, cross_values):
        hidden = self.embed_tokens(input_ids)
        new_tokens = input_ids.shape[1]
        past_length = past_keys.shape[3]
        cos, sin = self.rotary_emb(hidden, position_ids)
        cos = cos.unsqueeze(1)
        sin = sin.unsqueeze(1)

        query_index = torch.arange(new_tokens, device=hidden.device).unsqueeze(1) + past_length
        key_index = torch.arange(past_length + new_tokens, device=hidden.device).unsqueeze(0)
        causal_mask = torch.where(key_index <= query_index, 0.0, float("-inf")).to(hidden.dtype)
        groups = self.num_heads // self.num_kv_heads

        out_keys = []
        out_values = []
        for index, layer in enumerate(self.layers):
            residual = hidden
            normed = layer.input_layernorm(hidden)
            attention = layer.self_attn
            query = attention.q_norm(attention.q_proj(normed).view(1, new_tokens, self.num_heads, self.head_dim)).transpose(1, 2)
            key = attention.k_norm(attention.k_proj(normed).view(1, new_tokens, self.num_kv_heads, self.head_dim)).transpose(1, 2)
            value = attention.v_proj(normed).view(1, new_tokens, self.num_kv_heads, self.head_dim).transpose(1, 2)
            query = query * cos + rotate_half(query) * sin
            key = key * cos + rotate_half(key) * sin

            key = torch.cat([past_keys[index], key], dim=2)
            value = torch.cat([past_values[index], value], dim=2)
            out_keys.append(key)
            out_values.append(value)

            expanded_key = key.repeat_interleave(groups, dim=1)
            expanded_value = value.repeat_interleave(groups, dim=1)
            scores = torch.matmul(query, expanded_key.transpose(2, 3)) * self.scaling + causal_mask
            context = torch.matmul(torch.softmax(scores, dim=-1), expanded_value)
            hidden = residual + attention.o_proj(context.transpose(1, 2).reshape(1, new_tokens, -1))

            residual = hidden
            normed = layer.post_attention_layernorm(hidden)
            cross = layer.encoder_attn
            query = cross.q_norm(cross.q_proj(normed).view(1, new_tokens, self.num_heads, self.head_dim)).transpose(1, 2)
            scores = torch.matmul(query, cross_keys[index].transpose(2, 3)) * self.scaling
            context = torch.matmul(torch.softmax(scores, dim=-1), cross_values[index])
            hidden = residual + cross.o_proj(context.transpose(1, 2).reshape(1, new_tokens, -1))

            residual = hidden
            hidden = residual + layer.mlp(layer.final_layernorm(hidden))

        hidden = self.norm(hidden)
        logits = self.proj_out(hidden[:, -1, :])
        return logits, torch.stack(out_keys), torch.stack(out_values)


def export_graph(module, args, path: Path, input_names, output_names, dynamic_axes) -> None:
    existing = set(path.parent.iterdir())
    torch.onnx.export(
        module,
        args,
        str(path),
        input_names=input_names,
        output_names=output_names,
        dynamic_axes=dynamic_axes,
        opset_version=OPSET,
        dynamo=False,
        do_constant_folding=True,
    )
    consolidate_external_data(path)
    # Above 2 GB, torch writes one external file per tensor; the consolidated graph no longer needs them.
    keep = {path, path.parent / (path.name + ".data")}
    for leftover in set(path.parent.iterdir()) - existing - keep:
        if leftover.is_file():
            leftover.unlink()


def consolidate_external_data(path: Path) -> None:
    """Store weights in one `<name>.data` file next to the graph (needed above 2 GB, tidier below)."""
    import onnx

    model = onnx.load(str(path), load_external_data=True)
    data_name = path.name + ".data"
    (path.parent / data_name).unlink(missing_ok=True)
    onnx.save_model(model, str(path), save_as_external_data=True, all_tensors_to_one_file=True, location=data_name, size_threshold=1024)


def quantize_int8(path: Path) -> None:
    """Weight-only int8 (block-wise MatMulNBits) with int8 compute.

    Dynamic int8 quantization (activations quantized per tensor) visibly degrades the encoder;
    block-wise weight-only int8 matches the float transcripts on the reference samples while
    staying about as fast. Needs ONNX Runtime 1.21 or newer at inference.
    """
    import onnx
    from onnxruntime.quantization.matmul_nbits_quantizer import DefaultWeightOnlyQuantConfig, MatMulNBitsQuantizer

    float_path = path.with_name(path.stem + ".float.onnx")
    path.rename(float_path)
    (path.parent / (path.name + ".data")).rename(path.parent / (float_path.name + ".data"))
    _relink_external_data(float_path, float_path.name + ".data")

    model = onnx.load(str(float_path), load_external_data=True)
    config = DefaultWeightOnlyQuantConfig(block_size=QUANT_BLOCK_SIZE, is_symmetric=True, bits=8, accuracy_level=4)
    quantizer = MatMulNBitsQuantizer(model, bits=8, block_size=QUANT_BLOCK_SIZE, is_symmetric=True, accuracy_level=4, algo_config=config)
    quantizer.process()
    onnx.save_model(quantizer.model.model, str(path), save_as_external_data=True, all_tensors_to_one_file=True, location=path.name + ".data", size_threshold=1024)


def _relink_external_data(path: Path, location: str) -> None:
    import onnx

    model = onnx.load(str(path), load_external_data=False)
    for tensor in model.graph.initializer:
        for entry in tensor.external_data:
            if entry.key == "location":
                entry.value = location
    onnx.save_model(model, str(path))


def write_tokens(tokenizer, output_dir: Path) -> dict:
    vocab = tokenizer.get_vocab()
    tokens = [""] * len(vocab)
    for piece, index in vocab.items():
        if index < len(tokens):
            tokens[index] = piece
    special_ids = sorted(set(tokenizer.all_special_ids) | {
        index for piece, index in vocab.items() if piece.startswith("<|") and piece.endswith("|>")
    })
    (output_dir / TOKENS_FILE).write_text(json.dumps({"tokens": tokens, "special_ids": special_ids}, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Wrote {output_dir / TOKENS_FILE} ({len(tokens)} tokens, {len(special_ids)} special)")
    return vocab


def write_mel_filterbank(output_dir: Path) -> None:
    from transformers.audio_utils import mel_filter_bank

    filters = mel_filter_bank(
        num_frequency_bins=257,
        num_mel_filters=128,
        min_frequency=0.0,
        max_frequency=8000.0,
        sampling_rate=16000,
        norm="slaney",
        mel_scale="slaney",
        dtype=np.float32,
    )
    assert filters.shape == (257, 128), filters.shape
    filters.astype("<f4", copy=False).tofile(output_dir / MEL_FILTERBANK_FILE)
    print(f"Wrote {output_dir / MEL_FILTERBANK_FILE} shape={filters.shape}")


def write_license(output_dir: Path, model_repo: str) -> None:
    text = f"""# DeskScribe ONNX Model Attribution

This ONNX model package was converted for DeskScribe from the original Hugging Face checkpoint without retraining.

## Original Model

- Model: `{model_repo}`
- Source: https://huggingface.co/{model_repo}
- License: Apache License 2.0
- License text: {APACHE_2_URL}
- Published by: Cohere Labs

## Changes

- Converted from the Hugging Face `transformers` checkpoint to ONNX.
- Exported as an encoder graph (including the decoder's cross-attention key/value projections) and a single-step decoder graph with an explicit self-attention cache.
- Linear layer weights were quantized to int8 (block-wise, weight-only). No training or fine-tuning was performed.

## Notice

This converted package is not an official Cohere release. Use of the original model and this converted package is governed by the Apache License 2.0.
"""
    (output_dir / "MODEL_LICENSE.md").write_text(text, encoding="utf-8")


def main() -> None:
    args = parse_args()
    output_dir = Path(args.output_dir).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    from transformers import AutoProcessor, CohereAsrV2ForConditionalGeneration

    print(f"Loading {args.model_repo}")
    processor = AutoProcessor.from_pretrained(args.model_repo)
    model = CohereAsrV2ForConditionalGeneration.from_pretrained(args.model_repo, dtype=torch.float32)
    model.eval()
    decoder_config = model.config.decoder_config
    layers = decoder_config.num_hidden_layers

    with torch.no_grad():
        features = torch.randn(1, 128, 400)
        encoder = EncoderExport(model)
        cross_keys, cross_values = encoder(features)
        print(f"Exporting encoder: cross K/V {tuple(cross_keys.shape)}")
        export_graph(
            encoder,
            (features,),
            output_dir / ENCODER_FILE,
            ["features"],
            ["cross_keys", "cross_values"],
            {"features": {2: "frames"}, "cross_keys": {3: "encoder_frames"}, "cross_values": {3: "encoder_frames"}},
        )

        step = DecoderStepExport(model)
        input_ids = torch.tensor([[13764, 4, 5]], dtype=torch.int64)
        position_ids = torch.tensor([[3, 4, 5]], dtype=torch.int64)
        past = torch.zeros(layers, 1, decoder_config.num_key_value_heads, 3, decoder_config.head_dim)
        print("Exporting decoder step")
        export_graph(
            step,
            (input_ids, position_ids, past, past.clone(), cross_keys, cross_values),
            output_dir / DECODER_FILE,
            ["input_ids", "position_ids", "past_keys", "past_values", "cross_keys", "cross_values"],
            ["logits", "present_keys", "present_values"],
            {
                "input_ids": {1: "new_tokens"},
                "position_ids": {1: "new_tokens"},
                "past_keys": {3: "past_tokens"},
                "past_values": {3: "past_tokens"},
                "cross_keys": {3: "encoder_frames"},
                "cross_values": {3: "encoder_frames"},
                "present_keys": {3: "total_tokens"},
                "present_values": {3: "total_tokens"},
            },
        )

    if args.quantize == "int8":
        for name in (ENCODER_FILE, DECODER_FILE):
            print(f"Quantizing {name} to int8")
            quantize_int8(output_dir / name)
            if not args.keep_float:
                float_path = output_dir / (Path(name).stem + ".float.onnx")
                float_path.unlink(missing_ok=True)
                (output_dir / (float_path.name + ".data")).unlink(missing_ok=True)

    tokenizer = processor.tokenizer
    vocab = write_tokens(tokenizer, output_dir)
    write_mel_filterbank(output_dir)
    source_repo = args.source_repo or args.model_repo
    write_license(output_dir, source_repo)

    feature_config = processor.feature_extractor
    languages = ["ar", "de", "el", "en", "es", "fr", "it", "ja", "ko", "nl", "pl", "pt", "vi", "zh"]

    def token_id(piece: str) -> int:
        if piece not in vocab:
            raise SystemExit(f"Token {piece!r} missing from vocabulary")
        return vocab[piece]

    config = {
        "model_type": "cohere-asr-v2",
        "model_repo": source_repo,
        "license": "apache-2.0",
        "license_url": APACHE_2_URL,
        "conversion": "transformers-to-onnx",
        "quantization": "int8-weight-only-block32" if args.quantize == "int8" else "none",
        "sample_rate": 16000,
        "features_size": 128,
        "mel_filterbank": {"file": MEL_FILTERBANK_FILE, "rows": 257, "columns": 128, "dtype": "float32_le"},
        "subsampling_factor": 8,
        "max_audio_clip_s": feature_config.max_audio_clip_s,
        "overlap_chunk_second": feature_config.overlap_chunk_second,
        "decoder": {
            "layers": layers,
            "attention_heads": decoder_config.num_attention_heads,
            "kv_heads": decoder_config.num_key_value_heads,
            "head_dim": decoder_config.head_dim,
            "vocab_size": decoder_config.vocab_size,
            "max_positions": decoder_config.max_position_embeddings,
            "max_new_tokens": 448,
        },
        "tokens": {
            "eos": model.config.eos_token_id,
            "pad": model.config.pad_token_id,
            "decoder_start": token_id("▁"),
            "start_of_context": token_id("<|startofcontext|>"),
            "start_of_transcript": token_id("<|startoftranscript|>"),
            "pnc": token_id("<|pnc|>"),
            "transcript_modes": {mode: token_id(f"<|{mode}|>") for mode in ("verbatim", "clean")},
            "languages": {language: token_id(f"<|{language}|>") for language in languages},
            "auto_language": token_id("<|unklang|>"),
        },
    }
    (output_dir / "config.json").write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {output_dir / 'config.json'}")

    for leftover in output_dir.glob("*.float.onnx*"):
        if not args.keep_float:
            leftover.unlink()
    shutil.rmtree(output_dir / "__pycache__", ignore_errors=True)
    print("Cohere ONNX export complete")


if __name__ == "__main__":
    main()
