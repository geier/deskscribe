# DeskScribe

<p align="center">
  <img src="macos/DeskScribe/DeskScribe/Resources/DeskScribeIcon.png" alt="DeskScribe app icon" width="128" height="128">
</p>

DeskScribe is a macOS menu bar dictation app that runs local speech recognition through a native [ONNX Runtime](https://onnxruntime.ai/) path.

## Install

Homebrew is the primary install path:

```bash
brew tap geier/deskscribe https://github.com/geier/deskscribe
brew trust geier/deskscribe
brew install --cask deskscribe
```

Homebrew requires `brew trust` for third-party taps before installing casks from them.

Launch DeskScribe, then approve the macOS permission prompts:

- Microphone access for recording.
- Accessibility access for the global hotkey and automatic paste.

The selected speech model downloads automatically the first time it is needed. Models are stored locally under:

```text
~/Library/Application Support/DeskScribe/Models/
```

The app installs as:

```text
/Applications/DeskScribe.app
```

## Features

- Runs speech recognition locally in the macOS app process, without a Python worker.
- Downloads versioned [ONNX](https://onnx.ai/) model packages from Hugging Face on first use.
- Starts and stops dictation with `Option+Space` by default.
- Shows live partial transcription while recording.
- Pastes the final transcript into the previously active app.
- Supports custom hotkeys, trigger mode, model selection, vocabulary replacement rules, transcript history, and launch-at-login.
- Keeps recent recordings on disk for 24 hours, so a dictation cancelled by accident with `Escape` can be transcribed and pasted again from the menu under **Recent Recordings**.
- Optionally cleans up transcripts (filler words, punctuation) with an LLM through any OpenAI-compatible API before pasting (**Preferences > Cleanup**, off by default).

## Models

DeskScribe currently supports native-compatible NeMo Conformer TDT [ONNX](https://onnx.ai/) packages:

- NVIDIA Parakeet TDT 0.6B v3 Multilingual ONNX: `geier/deskscribe-nvidia-parakeet-tdt-0.6b-v3-onnx` (default)
- DeskScribe PrimeLine ONNX: `geier/deskscribe-parakeet-primeline-onnx`
- NVIDIA Parakeet TDT 0.6B v2 English ONNX: `geier/deskscribe-nvidia-parakeet-tdt-0.6b-v2-onnx`

Each model package is distributed as a ZIP plus manifest and SHA256 checksum. The app verifies the archive before installing it.

## Privacy

DeskScribe records audio only while dictation is active and runs speech recognition locally. Model packages are downloaded on demand from Hugging Face and reused from local storage.

The last 10 recordings from the past 24 hours are kept in `~/Library/Application Support/DeskScribe/Recordings/` for recovery and are deleted automatically after that.

Transcript cleanup is disabled by default. When you enable it, each transcript is sent to the server you configure; the API key is stored in your macOS Keychain.

## Documentation

- [Development](docs/DEVELOPMENT.md)
- [Speech Runtime](docs/SPEECH_RUNTIME.md)
- [Model Evaluation](docs/MODEL_EVALUATION.md)
