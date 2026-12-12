# Vault Bot

A local-first assistant for an Obsidian vault. It captures notes and audio, searches your vault, and replies through Element X using the Matrix Client-Server API. LLM inference runs locally with llama.cpp.

## Conversational model

The default model is **Qwen3.6-35B-A3B, Q4_K_M GGUF**. It is a much larger instruction model than the previous Qwen2.5 3B model, with a reasoning mode suited to follow-up intent and multi-step questions. CPU inference is intentionally supported; answers can take minutes. The quantized file is about 20.5 GB, so allow at least 30 GB free for model and runtime files. The first request waits up to four minutes for a cold model load. The `local_llm.gpu_layers` setting controls llama.cpp Vulkan offload (`0` keeps it CPU-only; raise it only when the system GPU and shared memory support the model).

## Install on Windows

1. Install Python 3.12 (64-bit) and Git.
2. Download or clone this repository.
3. Run `powershell -NoProfile -ExecutionPolicy Bypass -File .\Install-VaultBot.ps1` from PowerShell. Select the Obsidian vault folder when prompted. The installer copies app files, installs Python packages, downloads llama.cpp and the model, and adds/updates only the `local_llm` section of `vault_config.json`. It preserves existing vault configuration.
4. Add a Matrix access token, your Element X room ID, and your Matrix user ID to `matrix_config.json`. Keep that file private. `allowed_user_id` restricts which Matrix account can control the bot.
5. If the installer detects a complete Matrix configuration, it offers to register the inbox watcher and listener to start at sign-in. Otherwise, complete the private config and run `python matrix_listener.py`.

The installer requires an internet connection and downloads a roughly 20.5 GB model once. Tesseract OCR is optional; install it separately if you need OCR for images. Audio transcription uses faster-whisper and downloads its small Whisper model the first time it runs.

## What gets installed

The installer copies the app scripts into the selected vault and stores llama.cpp/model files under `%LOCALAPPDATA%\VaultBot`. Obsidian notes, indexes, Matrix credentials, and runtime logs are local data and are excluded from Git. Existing `matrix_config.json` and vault settings are preserved.

## Messaging

Element X is a Matrix client; this app uses the Matrix Client-Server `/sync` endpoint and room message events. Set `allowed_user` to your own Matrix user ID. Messages from other senders are ignored. Use a private room with the bot.
The local model interprets messages using the recent exchange, including the bot’s own questions and confirmations. The bot asks when intent is unclear, and an ambiguous message does not trigger a vault write. Short replies are understood in context instead of being routed by fixed phrases.

## Model license

The Qwen model is published under Apache-2.0. See the [Qwen model card](https://huggingface.co/Qwen/Qwen3.6-35B-A3B) and [GGUF files](https://huggingface.co/ggml-org/Qwen3.6-35B-A3B-GGUF). llama.cpp is distributed under its upstream license.

## Limitations

- CPU-only operation is slow by design. Model throughput depends on your CPU and memory bandwidth.
- OCR requires the external Tesseract executable for the standard OCR path.
- Matrix access tokens grant account access; do not commit `matrix_config.json`.
