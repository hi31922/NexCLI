# NexCLI

NexCLI is a graphical Linux client for Codex, Claude Code, Gemini API, Grok Build, and Antigravity. It provides one GTK 4 window for chatting, attaching files and images, reopening recent chats, and choosing a provider, model, or thinking level. The **Usage** button shows the selected provider's available limits and reset times.

## Run on Arch Linux

1. Download the repository ZIP from GitHub using **Code → Download ZIP**, then extract it to a folder you want to keep.
2. Open a terminal in the extracted folder containing `main.py` and run:

   ```bash
   sudo pacman -S --needed python python-gobject gtk4 libadwaita
   python main.py
   ```

3. To add **NexCLI** to your desktop app menu, run this once from the same folder:

   ```bash
   python install-desktop.py
   ```

   The launcher points to the extracted folder. Run the installer again from the new location if you move it.

## Connect a provider

Choose a provider from the dropdown above the chat. Each provider uses your own account or API key. You only need to set up the providers you want to use.

### Codex

1. Install the Codex CLI on your machine.
2. Select **Codex** in NexCLI and click **Connect**.
3. If prompted, choose **Continue in browser** and sign in with ChatGPT. NexCLI reuses the CLI's existing sign-in and shares its local chat history for the same account and Codex home.

### Gemini API

1. Create an API key in Google AI Studio.
2. In NexCLI, select **Gemini API** and click **Connect**.
3. Paste the key and click **Verify and connect**. The model picker lists the models the key can access.

NexCLI saves the verified key in your system keyring when available. Otherwise, the key stays in memory until you close the app. To replace or remove it, open **Settings → Gemini API → Manage**.

### Claude Code

1. Install the Claude Code CLI (`claude`) and sign in through it.
2. Select **Claude Code** in NexCLI. Once the app shows **CLI installed**, choose a model and send a message.

Numbered model choices request that version. Automatic Opus, Sonnet, and Haiku choices follow your Claude Code configuration.

### Grok Build

1. Install the Grok Build CLI (`grok`) and run `grok login`.
2. Select **Grok Build** in NexCLI and start a chat. NexCLI detects the default executable at `~/.grok/bin/grok`.

### Antigravity

1. Install the Antigravity CLI (`agy`) and sign in with your Google account through the CLI.
2. Select **Antigravity** in NexCLI and choose a model. Usage quotas require a CLI version that supports `agy usage --json`.

If NexCLI can't find an installed CLI, open **Settings → Provider executables**, enter the full path to that executable, and apply the change. Leaving the field blank lets NexCLI search your `PATH` and any supported default install locations.

## Using NexCLI

- **Ctrl+N** opens a new chat. **Enter** sends a message and **Shift+Enter** inserts a new line.
- The interface follows the system language for English, Turkish, French, and Russian. Choose **Settings → General → Language** to override it, then reopen the app.
- New chats use your home folder (`~`) by default. You can choose a project folder separately for each provider. Saved chats keep their original working folder. Local CLI tools follow their own access rules, and Gemini API receives files you attach.
- Use the controls above the chat to change provider, model, and thinking level. The Codex choices are read from the backend.
- The attachment button accepts images and local files. Codex receives images directly and reads other attachments from the selected paths.
- Use the permissions menu below the message box to choose Ask for approval, Ask before commands, Approve for me, Read-only, or Full access for a Codex chat. Full access allows commands to use your account's filesystem and network access. Workspace modes have a separate switch for allowing internet access by shell commands.
- Select **Custom (config.toml)** before sending the first message to use your existing Codex configuration in that chat.
- **Usage** shows the selected provider's reported limits and reset times. Gemini API shows consumption measured in NexCLI when project quotas are unavailable.
- **Settings** controls default access for new chats, filtering recent chats by project, and CLI executable paths. On supported Hyprland sessions, turn on **Global new chat shortcut** to set **Super+Shift+N**.
- Gemini API follow-up requests use the saved text conversation and any files attached to the current message.
- Saved Grok Build and Antigravity chats can resume their CLI sessions. Grok Build uses read-only tools in NexCLI. Antigravity accepts UTF-8 text attachments.

## License

NexCLI is available under the [MIT License](LICENSE).
