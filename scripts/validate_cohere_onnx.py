#!/usr/bin/env python3
"""Validate a DeskScribe Cohere Transcribe 2 ONNX package.

Runs the exported graphs the way the app does (a NumPy port of DeskScribe's Swift
preprocessor, a greedy decoding loop with an explicit self-attention cache, and the
app's detokenizer) and compares the transcripts with the reference outputs the model
repository ships in `tests/samples.json`.
"""
import argparse
import json
import time
import unicodedata
import wave
from pathlib import Path

import numpy as np
import onnxruntime as ort


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Validate a Cohere Transcribe 2 ONNX package against reference transcripts.")
    parser.add_argument("--model-dir", required=True, help="Exported DeskScribe package directory.")
    parser.add_argument("--samples", required=True, help="Path to the model repository's tests/samples.json.")
    parser.add_argument("--languages", default="de,en", help="Comma-separated languages to test, or 'all'.")
    parser.add_argument("--modes", default="verbatim,clean")
    parser.add_argument("--auto-language", action="store_true", help="Also decode with <|unklang|>.")
    parser.add_argument("--wav", action="append", default=[], help="Extra 16 kHz mono WAV to transcribe (no reference).")
    parser.add_argument("--max-cer", type=float, default=0.02, help="Fail when the character error rate exceeds this.")
    return parser.parse_args()


def read_wav(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as handle:
        assert handle.getnchannels() == 1 and handle.getframerate() == 16000 and handle.getsampwidth() == 2, path
        data = np.frombuffer(handle.readframes(handle.getnframes()), dtype="<i2")
    return data.astype(np.float32) / 32768.0


class Preprocessor:
    """Mirror of NativeONNXPreprocessor.features(), trimmed to the valid frame count."""

    def __init__(self, filterbank_path: Path):
        self.filterbank = np.fromfile(filterbank_path, dtype="<f4").reshape(257, 128)
        hann = 0.5 - 0.5 * np.cos(2 * np.pi * np.arange(400) / 399)
        self.window = np.concatenate([np.zeros(56), hann, np.zeros(56)]).astype(np.float32)

    def __call__(self, samples: np.ndarray) -> np.ndarray:
        length = len(samples)
        feature_length = max(length // 160, 1)
        emphasized = np.empty_like(samples)
        emphasized[0] = samples[0]
        emphasized[1:] = samples[1:] - 0.97 * samples[:-1]
        waveform = np.concatenate([np.zeros(256, np.float32), emphasized, np.zeros(256, np.float32)])
        frame_count = (len(waveform) - 512) // 160 + 1
        frames = np.lib.stride_tricks.sliding_window_view(waveform, 512)[::160][:frame_count] * self.window
        power = np.abs(np.fft.rfft(frames, n=512)) ** 2
        log_mel = np.log(power.astype(np.float32) @ self.filterbank + 2.0 ** -24)
        valid = log_mel[:feature_length]
        mean = valid.mean(axis=0)
        std = np.sqrt(((valid - mean) ** 2).sum(axis=0) / max(feature_length - 1, 1))
        return ((valid - mean) / (std + 1e-5)).T[None].astype(np.float32)


class Detokenizer:
    def __init__(self, tokens_path: Path):
        data = json.loads(tokens_path.read_text(encoding="utf-8"))
        self.tokens = data["tokens"]
        self.special = set(data["special_ids"])

    def __call__(self, ids: list[int]) -> str:
        pieces = bytearray()
        for index in ids:
            if index in self.special or index >= len(self.tokens):
                continue
            piece = self.tokens[index]
            if len(piece) == 6 and piece.startswith("<0x") and piece.endswith(">"):
                pieces.append(int(piece[3:5], 16))
            else:
                pieces.extend(piece.replace("▁", " ").encode("utf-8"))
        return pieces.decode("utf-8", errors="replace").strip()


class CohereONNX:
    def __init__(self, model_dir: Path):
        self.config = json.loads((model_dir / "config.json").read_text(encoding="utf-8"))
        options = ort.SessionOptions()
        options.intra_op_num_threads = 4
        self.encoder = ort.InferenceSession(str(model_dir / "encoder-model.onnx"), options, providers=["CPUExecutionProvider"])
        self.decoder = ort.InferenceSession(str(model_dir / "decoder-model.onnx"), options, providers=["CPUExecutionProvider"])
        self.preprocessor = Preprocessor(model_dir / self.config["mel_filterbank"]["file"])
        self.detokenize = Detokenizer(model_dir / "tokens.json")

    def prompt(self, language: str | None, mode: str) -> list[int]:
        tokens = self.config["tokens"]
        language_id = tokens["languages"][language] if language else tokens["auto_language"]
        return [
            tokens["decoder_start"],
            tokens["start_of_context"],
            tokens["start_of_transcript"],
            tokens["pnc"],
            tokens["transcript_modes"][mode],
            language_id,
        ]

    def transcribe(self, samples: np.ndarray, language: str | None, mode: str) -> tuple[str, dict]:
        started = time.perf_counter()
        features = self.preprocessor(samples)
        cross_keys, cross_values = self.encoder.run(None, {"features": features})
        encoded = time.perf_counter()

        decoder = self.config["decoder"]
        past_shape = (decoder["layers"], 1, decoder["kv_heads"], 0, decoder["head_dim"])
        past_keys = np.zeros(past_shape, np.float32)
        past_values = np.zeros(past_shape, np.float32)
        new_ids = self.prompt(language, mode)
        position = 0
        generated: list[int] = []
        eos = self.config["tokens"]["eos"]
        for _ in range(decoder["max_new_tokens"]):
            positions = np.arange(position, position + len(new_ids), dtype=np.int64)[None]
            logits, past_keys, past_values = self.decoder.run(None, {
                "input_ids": np.array([new_ids], dtype=np.int64),
                "position_ids": positions,
                "past_keys": past_keys,
                "past_values": past_values,
                "cross_keys": cross_keys,
                "cross_values": cross_values,
            })
            position += len(new_ids)
            token = int(np.argmax(logits[0]))
            if token == eos:
                break
            generated.append(token)
            new_ids = [token]
        finished = time.perf_counter()
        timing = {"encoder": encoded - started, "decoder": finished - encoded, "tokens": len(generated)}
        return self.detokenize(generated), timing


def character_error_rate(reference: str, hypothesis: str) -> float:
    reference = unicodedata.normalize("NFC", reference)
    hypothesis = unicodedata.normalize("NFC", hypothesis)
    previous = list(range(len(hypothesis) + 1))
    for i, ref_char in enumerate(reference, 1):
        current = [i] + [0] * len(hypothesis)
        for j, hyp_char in enumerate(hypothesis, 1):
            current[j] = min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (ref_char != hyp_char))
        previous = current
    return previous[-1] / max(len(reference), 1)


def main() -> None:
    args = parse_args()
    model = CohereONNX(Path(args.model_dir))
    samples_path = Path(args.samples)
    samples = json.loads(samples_path.read_text(encoding="utf-8"))["samples"]
    languages = None if args.languages == "all" else set(args.languages.split(","))
    modes = args.modes.split(",")

    worst = 0.0
    for sample in samples:
        if languages is not None and sample["language"] not in languages:
            continue
        audio = read_wav(samples_path.parent / sample["audio"])
        for mode in modes:
            expected = sample["outputs"][mode]
            prompt = model.prompt(sample["language"], mode)
            if expected.get("decoder_prompt_ids") and expected["decoder_prompt_ids"] != prompt:
                raise SystemExit(f"Prompt mismatch for {sample['sample_id']} {mode}: {prompt} != {expected['decoder_prompt_ids']}")
            text, timing = model.transcribe(audio, sample["language"], mode)
            cer = character_error_rate(expected["transcript"], text)
            worst = max(worst, cer)
            status = "OK  " if cer == 0 else ("DIFF" if cer <= args.max_cer else "FAIL")
            print(f"{status} {sample['sample_id']} {mode} cer={cer:.4f} encoder={timing['encoder']:.2f}s decoder={timing['decoder']:.2f}s tokens={timing['tokens']} audio={sample['duration_s']}s")
            if cer:
                print(f"     expected: {expected['transcript']}")
                print(f"     got:      {text}")
            if args.auto_language:
                auto_text, _ = model.transcribe(audio, None, mode)
                print(f"     auto-language: cer={character_error_rate(expected['transcript'], auto_text):.4f}")

    for path in args.wav:
        for mode in modes:
            text, timing = model.transcribe(read_wav(Path(path)), None, mode)
            print(f"WAV  {path} {mode} auto-language: {text!r} encoder={timing['encoder']:.2f}s decoder={timing['decoder']:.2f}s")

    print(f"Worst CER: {worst:.4f}")
    if worst > args.max_cer:
        raise SystemExit(f"Worst CER {worst:.4f} exceeds {args.max_cer}")


if __name__ == "__main__":
    main()
