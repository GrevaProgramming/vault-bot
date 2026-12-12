# Vault Bot 🤖

### Your Obsidian vault, one chat away.

Toss Vault Bot a thought in **Element X** and it can save it. Ask what you were thinking about last week and it can search your notes. Follow up naturally; it uses the conversation to understand what you mean.

Your AI runs on your computer. Your notes stay in your vault, and your messages travel through the Matrix homeserver you choose.

## What it can do

- **Catch ideas:** Send a thought or task and Vault Bot files it in Obsidian.
- **Find what you remember:** Ask a question, then refine it with follow-ups.
- **Have a real exchange:** It can reply without saving when you are testing, chatting, or asking something unclear.
- **Handle voice notes:** Send audio in Element X and Vault Bot can transcribe it.
- **Keep running:** Let it start with Windows so it is ready when you need it.

## Get it running

1. Download the [latest ZIP](https://github.com/GrevaProgramming/vault-bot/archive/refs/heads/main.zip) and unzip it.
2. Double-click **Install Vault Bot.bat**.
3. Choose your Obsidian vault and follow the prompts. The installer takes care of Python, app dependencies, and the local AI model. The first model download is about 21 GB and can take a while.
4. Connect Element X in the installer, or choose **Set up later** and fill in `matrix_config.json` when you are ready.
5. Open Element X and message Vault Bot in a private room.

If Python is missing, the installer can add it for your Windows account. You need internet for setup and about 30 GB of free space for the first install. Later runs reuse the downloaded model.

## What you need for Element X

To connect the bot, have its Matrix account ID and access token, your own Matrix account ID, and the private room ID. The setup window saves these only in `matrix_config.json` inside your vault. Keep that file private. Messages are accepted only from the account you list as yours.

If you do not have the bot account details yet, finish the app setup first and come back to this file later. You can start Vault Bot automatically at sign-in after the connection is ready.

## A couple of useful notes

- The first reply can take a few minutes while the local AI loads. Later replies depend on your computer and can still take some time.
- Voice transcription downloads its small speech model the first time you send audio.
- Image OCR is optional and needs Tesseract installed separately.
- Your notes, Matrix settings, indexes, and local AI model are not part of this GitHub project.

## Want to peek under the hood?

Vault Bot uses [Qwen3.6](https://huggingface.co/Qwen/Qwen3.6-35B-A3B) for local reasoning and [llama.cpp](https://github.com/ggml-org/llama.cpp) to run it. The model is published under Apache-2.0. The optional `local_llm.gpu_layers` setting controls Vulkan GPU offload; it stays at `0` by default for compatibility.
