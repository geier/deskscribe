# Speech Runtime

DeskScribe now uses a native ONNX Runtime path for local transcription. Python is retained only for model export, packaging, upload, and validation tooling.

## Current Status

- `DeskScribe` builds the native speech app.
- The NeMo checkpoint exports successfully to ONNX.
- The exported ONNX artifacts validate successfully.
- `onnx-asr` can load the exported artifacts and transcribe a WAV file successfully.
- `DeskScribe` loads the exported ONNX sessions in-process through ONNX Runtime.
- `DeskScribe` validates the ONNX model package directly and no longer needs `.venv/bin/python` or an ASR worker at startup.
- `DeskScribe` now loads `vocab.txt` natively and runs a first native transcription path from PCM16 WAV input through preprocessing, ONNX encoder inference, TDT greedy decoding, and text reconstruction.
- The export package now includes `mel_fbanks_nemo128.bin`, the `onnx-asr` Nemo 128-bin mel filterbank matrix required for native preprocessing.
- The native runtime checks the selected package under `~/Library/Application Support/DeskScribe/Models/<model-id>-<version>` first, then falls back to the matching development export under `models/<model-id>`.
- If no valid local model package exists, `DeskScribe` fetches the model manifest from Hugging Face, downloads the ZIP archive, verifies SHA256, and installs it under `~/Library/Application Support/DeskScribe/Models/`.
- The native Preferences model popup now offers PrimeLine ONNX plus NVIDIA Parakeet TDT v3 and NVIDIA Parakeet TDT v2 English packages.

`DeskScribe` starts through `NativeONNXRuntime` and loads ONNX Runtime sessions in-process.

## Export Model

```bash
.venv/bin/python scripts/export_nemo_onnx.py --output-dir models/parakeet-primeline-onnx
```

The export produces:

```text
encoder-model.onnx
decoder_joint-model.onnx
vocab.txt
config.json
MODEL_LICENSE.md
mel_fbanks_nemo128.bin
```

The encoder uses ONNX external data, so many additional weight files are expected next to `encoder-model.onnx`. `mel_fbanks_nemo128.bin` is a raw little-endian float32 matrix with shape `257 x 128`. The export directory is intentionally ignored by git.

## Redistribution License

Both the fine-tuned model and the NVIDIA base model declare `cc-by-4.0` on Hugging Face. The ONNX export can be redistributed if the package keeps attribution, marks the `.nemo` to ONNX conversion, links the CC BY 4.0 license, and avoids implying primeLine or NVIDIA endorsement.

The export script writes `MODEL_LICENSE.md` into the model package with attribution for:

- `primeline/parakeet-primeline`
- `nvidia/parakeet-tdt-0.6b-v3`
- CC BY 4.0: https://creativecommons.org/licenses/by/4.0/

## Validate Export

```bash
.venv/bin/python -m pip install -r requirements-onnx.txt
.venv/bin/python scripts/validate_onnx_export.py models/parakeet-primeline-onnx
```

Optional transcription smoke test:

```bash
.venv/bin/python scripts/validate_onnx_export.py models/parakeet-primeline-onnx --audio /path/to/audio.wav
```

Shared WAV fixture baseline:

```bash
.venv/bin/python scripts/validate_onnx_export.py \
  models/parakeet-primeline-onnx \
  --fixtures docs/onnx-fixtures.example.json
```

To generate a baseline manifest from one or more audio files:

```bash
.venv/bin/python scripts/validate_onnx_export.py \
  models/parakeet-primeline-onnx \
  --audio /path/to/audio.wav \
  --write-results /tmp/deskscribe-onnx-fixtures.json
```

The fixture manifest stores `onnx-asr` output as the expected text. The native runtime should use the same WAV fixtures for accuracy comparisons once a native CLI/smoke-test entry point exists.

Native ONNX smoke test from the built app executable:

```bash
/path/to/DeskScribe.app/Contents/MacOS/DeskScribe \
  --repo-root /path/to/deskscribe \
  --native-onnx-smoke-test /path/to/audio.wav
```

The command prints JSON results to stdout and runtime progress to stderr. `--native-onnx-smoke-test` can be passed more than once to transcribe multiple shared WAV fixtures.

Native-vs-`onnx-asr` comparison harness:

```bash
scripts/compare_native_onnx.py \
  models/parakeet-primeline-onnx \
  --fixtures docs/onnx-fixtures.example.json \
  --native-app /path/to/DeskScribe.app \
  --repo-root /path/to/deskscribe
```

The comparison script runs `onnx-asr` and the native smoke-test CLI on the same WAV files, prints per-fixture output, and exits non-zero on transcript differences or native errors.

## Package Model For Download

If the original `.nemo` checkpoint needs to be mirrored first, use:

```bash
.venv/bin/python scripts/hf_model_transfer.py \
  --preset primeline-parakeet \
  --target-repo geier/deskscribe-parakeet-primeline-onnx \
  --create-repo
```

For other Parakeet checkpoints, either use another preset such as `nvidia-parakeet-tdt-0.6b-v3` or pass `--source-repo` and `--filename` explicitly. The script downloads exactly one file and uploads that same file to the target repo.

```bash
.venv/bin/python scripts/package_onnx_model.py \
  --version v1 \
  --repo geier/deskscribe-parakeet-primeline-onnx
```

The packaging script writes a versioned zip archive, a `.sha256` file, and a manifest under `dist/models/`. The archive keeps all ONNX external-data weight files next to `encoder-model.onnx`, so it can be downloaded and extracted as one complete model package. The manifest shape is documented in `docs/model-package-manifest.schema.json` and includes runtime type, model type, preprocessing metadata, decoding metadata, file list, size, SHA256, and license fields.

The app expects the `v1` manifest at:

```text
https://huggingface.co/geier/deskscribe-parakeet-primeline-onnx/resolve/main/parakeet-primeline-onnx-v1.manifest.json
```

Additional uploaded native-compatible TDT packages:

```text
https://huggingface.co/geier/deskscribe-nvidia-parakeet-tdt-0.6b-v3-onnx/resolve/main/nvidia-parakeet-tdt-0.6b-v3-onnx-v1.manifest.json
https://huggingface.co/geier/deskscribe-nvidia-parakeet-tdt-0.6b-v2-onnx/resolve/main/nvidia-parakeet-tdt-0.6b-v2-onnx-v1.manifest.json
```

## Cohere Transcribe 2 Packages

DeskScribe also runs [Cohere Transcribe 2](https://huggingface.co/CohereLabs/cohere-transcribe-2.0) (`model_type=cohere-asr-v2`, Apache 2.0) in two sizes: `CohereLabs/cohere-transcribe-2.0-nano` (450M) and `CohereLabs/cohere-transcribe-2.0` (2B). Unlike Parakeet, it decodes autoregressively, so it uses its own engine (`CohereTranscribe.swift`) on top of the general `NativeONNXSession` bridge, while sharing download, preprocessing, and cancellation with the Parakeet path.

The export writes two graphs:

- `encoder-model.onnx`: features `[1, 128, frames]` → `cross_keys`/`cross_values` `[layers, 1, heads, encoder_frames, 128]`. It contains the encoder, the projection to the decoder width, and every decoder layer's cross-attention key/value projection.
- `decoder-model.onnx`: one greedy step. Inputs are `input_ids`, `position_ids`, the self-attention cache `past_keys`/`past_values` `[layers, 1, kv_heads, past_tokens, 128]` (empty at the start), and the cross K/V. Outputs are the last token's `logits` and the extended cache.

The decoder prompt is `▁ <|startofcontext|> <|startoftranscript|> <|pnc|> <|clean or verbatim|> <|language or unklang|>`; `config.json` stores all token ids. Audio longer than 35 s is split at the quietest point of the last 5 s before each boundary, like the Hugging Face feature extractor. Features are trimmed to the valid frame count because the encoder runs without an attention mask.

Weights are quantized to int8 weight-only (block-wise `MatMulNBits`, block 32, int8 compute). Dynamic int8 quantization degraded the encoder noticeably (11 of 28 reference clips exact); the weight-only variant reproduces the float transcripts on all reference clips at almost the same speed. This needs ONNX Runtime 1.21 or newer.

Export, validate, and package (the Python environment needs `transformers>=5.27`, `torch`, `onnx`, `onnxruntime`):

```bash
python scripts/export_cohere_onnx.py \
  --model-repo CohereLabs/cohere-transcribe-2.0-nano \
  --output-dir models/cohere-transcribe-2.0-nano-onnx

python scripts/validate_cohere_onnx.py \
  --model-dir models/cohere-transcribe-2.0-nano-onnx \
  --samples /path/to/cohere-transcribe-2.0-nano/tests/samples.json \
  --languages all

python scripts/package_onnx_model.py \
  --model-dir models/cohere-transcribe-2.0-nano-onnx \
  --model-id cohere-transcribe-2.0-nano-onnx \
  --version v1 \
  --repo geier/deskscribe-cohere-transcribe-2.0-nano-onnx
```

`validate_cohere_onnx.py` runs the graphs the way the app does (a NumPy port of the Swift preprocessor, the greedy loop, and the detokenizer) and compares against the reference transcripts shipped in the model repository's `tests/samples.json`. The native engine can be checked with the app binary:

```bash
DeskScribe.app/Contents/MacOS/DeskScribe --repo-root . \
  --model cohere-transcribe-2.0-nano-onnx --language de --transcript-mode verbatim \
  --native-onnx-smoke-test docs/fixtures/test-1-2-3.wav
```

In Preferences > Model, Cohere models add a language selection (Automatic or one of 14 languages; an explicit language helps short dictations) and a clean/verbatim switch. Clean mode is the default and removes fillers in the model itself.

`nvidia/parakeet-unified-en-0.6b` is not packaged here because it is a unified RNNT model, while the current native runtime supports the Nemo Conformer TDT package family only.

## Build App

```bash
scripts/build_debug.sh
```

## Run App

Install or export the model first, then launch the app. The preferred installed model directory is:

```text
~/Library/Application Support/DeskScribe/Models/parakeet-primeline-onnx-v1
```

For development, the app falls back to `models/parakeet-primeline-onnx` under the repo root:

```bash
.venv/bin/python scripts/export_nemo_onnx.py --output-dir models/parakeet-primeline-onnx
launchctl setenv DESKSCRIBE_WORKER_ROOT "/Users/cg/tmp/hosting"
open /var/folders/3x/dysmy0zs1tzcky924d23y5br0000gn/T/opencode/deskscribe-debug-build/Build/Products/Debug/DeskScribe.app
```

Check the app log for native session and vocabulary loading:

```bash
open ~/Library/Logs/DeskScribe/DeskScribe.log
```

Output:

```text
/var/folders/3x/dysmy0zs1tzcky924d23y5br0000gn/T/opencode/deskscribe-debug-build/Build/Products/Debug/DeskScribe.app
```

## Next Native Runtime Work

- `TranscriptionRuntime` now defines the app/runtime boundary used by `AppDelegate`.
- `NativeONNXRuntime` validates the exported model package and loads the encoder and decoder/joint ONNX sessions in-process through ONNX Runtime's C API.
- `NativeONNXRuntime` loads the vocabulary natively and identifies the blank token.
- `NativeONNXRuntime.transcribe(...)` loads the app's 16 kHz mono PCM16 WAV files and executes the native ONNX path end-to-end.
- The ONNX package now carries the fixed Nemo mel filterbank constants needed by the Swift preprocessor.
- Local development builds link against Homebrew's `onnxruntime` package by default, then `scripts/embed_onnxruntime.sh` copies `libonnxruntime.1.dylib` into `Contents/Frameworks` and rewrites bundle links to `@rpath/libonnxruntime.1.dylib`.
- Compare native preprocessing/decoding output against `onnx-asr` on shared WAV fixtures and continue encoder/decoder performance work.
