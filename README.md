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

1. Download the [latest ZIP](https://github.com/GrevaProgramming/vault-bot/archive/refs/heads/main.zip), right-click it, and choose **Extract All...** first (do not run it from inside the ZIP preview).
2. Double-click **Install Vault Bot.bat** inside the extracted folder.
3. If Obsidian is not installed, choose **Install**. Its official Windows setup opens so you can choose its available install options and location.
4. If Obsidian already has a vault, setup uses it automatically when there is only one. If it finds several, it offers the most recently opened one first. If you have no vault yet, setup offers the default `Documents\Obsidian` location, with an option to choose another folder. Vault Bot keeps its app files in that vault; the AI model lives separately under your Windows app data.
5. Connect Element X in the setup, or choose **Set up later**. When the setup finishes, invite the bot to a private room.

Setup adds a Vault Bot shortcut to your Desktop and Start Menu. It opens the animated companion for the vault you chose.

The installer handles Python, the app dependencies, and the local AI model. The model download is about 21 GB and can take a while.

If Python is missing, the installer can add it for your Windows account. Setup checks free space on the model and vault drives, lets you pick another drive/folder for the ~21 GB model if your main drive is low, and warns before continuing if space is tight. You need internet and about 30 GB of free space for the first install. Later runs reuse your downloaded model.

## What you need for Element X

To connect the bot, first create a separate Matrix account for it in Element X. The setup walks you through signing in to that account. It asks for the bot’s homeserver, Matrix ID, and password, plus your own Matrix ID (find yours in your Element X profile). It uses the password to sign the bot in, then saves the resulting access token in `matrix_config.json` inside your vault. The password itself is not saved. Keep `matrix_config.json` private. Messages are accepted only from the account you list as yours.

After setup, invite the bot account to a private Element X room. Once running, Vault Bot joins automatically and remembers that room. If your homeserver uses single sign-on instead of password sign-in, choose **Set up later** and enter an access token in `matrix_config.json`. You can start Vault Bot automatically at sign-in after the connection is ready; the installer starts it right away too.

## A couple of useful notes

- The first reply can take a few minutes while the local AI loads. Later replies depend on your computer and can still take some time.
- Voice transcription downloads its small speech model the first time you send audio.
- Image OCR is optional and needs Tesseract installed separately.
- Your notes, Matrix settings, indexes, and local AI model are not part of this GitHub project.

## Want to peek under the hood?

Vault Bot uses [Qwen3.6](https://huggingface.co/Qwen/Qwen3.6-35B-A3B) for local reasoning and the Vulkan build of [llama.cpp](https://github.com/ggml-org/llama.cpp) to run it. The model is published under Apache-2.0. The optional `local_llm.gpu_layers` setting controls GPU offload; it stays at `0` (CPU) by default for compatibility and can be raised for GPU acceleration.
