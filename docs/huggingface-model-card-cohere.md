---
license: apache-2.0
base_model:
- CohereLabs/cohere-transcribe-2.0-nano
library_name: onnxruntime
tags:
- automatic-speech-recognition
- onnx
- deskscribe
- cohere
---

# DeskScribe Cohere Transcribe 2 Nano ONNX

This repository hosts an unofficial ONNX export of [`CohereLabs/cohere-transcribe-2.0-nano`](https://huggingface.co/CohereLabs/cohere-transcribe-2.0-nano) for the native DeskScribe macOS app. (For the 2B package, replace the model name with `CohereLabs/cohere-transcribe-2.0` and the file prefix with `cohere-transcribe-2.0-onnx`.)

## Files

- `cohere-transcribe-2.0-nano-onnx-v1.zip`: ONNX Runtime model package for DeskScribe (encoder graph with cross-attention K/V, single-step decoder graph with an explicit cache, tokenizer pieces, mel filterbank).
- `cohere-transcribe-2.0-nano-onnx-v1.manifest.json`: package metadata used by the app downloader.
- `cohere-transcribe-2.0-nano-onnx-v1.zip.sha256`: archive checksum.

Linear layer and pointwise convolution weights are quantized to int8 (block-wise, weight-only, `MatMulNBits`), which needs ONNX Runtime 1.21 or newer. On the reference clips shipped with the original model (14 languages, verbatim and clean), the quantized package reproduces the original transcripts for 55 of 56 cases; the remaining one differs by one word or punctuation mark.

## Attribution

- Original model: [`CohereLabs/cohere-transcribe-2.0-nano`](https://huggingface.co/CohereLabs/cohere-transcribe-2.0-nano), published by Cohere Labs
- License: [Apache License 2.0](https://www.apache.org/licenses/LICENSE-2.0)

## Notes

This conversion is not an official Cohere release and does not imply endorsement by Cohere. No training or fine-tuning was performed. The export script is `scripts/export_cohere_onnx.py` in the DeskScribe repository.
