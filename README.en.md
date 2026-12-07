# WinSessionCourier

**for Claude Code** — a small web app that lets you clear, reconfigure, and start well-named Claude Code sessions running on your Windows PC, from a browser.

[日本語の README](README.md)

Three main features:

- **Clear conversations to save tokens**: clear a long conversation with `/clear` and send the next instruction. A session can also book its own clear for when it finishes a task, and continue from its hand-off file.
- **Change many settings**: choose administrator or normal rights, permission mode, model, effort, and where it runs (desktop or background). A session started by this app can later be restarted with new settings while keeping the same conversation.
- **Start sessions with a fitting name**: the working folder's name becomes the session name; for a new project, the app can suggest a name from your first instruction (you can edit it).

**Connect your PC and phone with [Tailscale](https://tailscale.com/) (or a similar private network) and set it up as described in "Using it from your phone" below, and you can do all this safely and easily from your phone while you are away.**
You can also watch the session list, read the conversation and reply, and edit files in the working folder, so the work keeps going without sitting at the PC.
It is not designed to be exposed to the internet; the setup limits who can connect, sets a passphrase, and configures the firewall.
By default, it can only be opened from a browser on the same PC.

WinSessionCourier launches Claude Code (the `claude` CLI) as child processes and lists them by reading `~/.claude/sessions/` and the conversation logs.
By default it uses your usual `claude` login (a claude.ai subscription). It can also be switched to **API key, Amazon Bedrock, or Google Vertex AI**; features that a mode cannot use (re-login, quota percentages, etc.) are hidden from the UI.

<p>
  <img src="docs/images/list-mobile.png" alt="Session list on a phone. A session waiting for permission is shown first with a red border; each row has a context-usage bar and action buttons" width="300">
  <img src="docs/images/chat-mobile.png" alt="Chat view on a phone. Replies and tool uses (with collapsible results) are listed with timestamps, and a message box is at the bottom" width="300">
</p>

(The screenshots were taken with dummy data.)

**The user interface is in Japanese only.** This English page covers the overview and installation. For everything else — features, all settings, and the full security notes — see the [Japanese README](README.md).

WinSessionCourier is a personal project and is not an official Anthropic product. "Claude" and "Claude Code" are trademarks of Anthropic.

## What it does

- **Clear and continue (saves tokens)**: the longer a conversation gets, the more Claude Code re-reads on every turn, using more tokens and quota. Send `/clear` and the next instruction to a running session without stopping the process. It reports success only after it has confirmed that a new conversation started and the text reached the conversation log, and it refuses if the session is busy or if someone is in the middle of typing at the PC in a session this app did not start. A session can also book its own `/clear` when it finishes a task: tell it (in your instructions or CLAUDE.md) to write a hand-off file and run `request_self_clear.py`; the message sent after the clear is self-contained. Long sessions can be cleared automatically (by default this is in `dry_run` mode, which only records what it would do).
- **Choose and change settings**: where it runs (Windows session 0 = background, 1 = the logged-on user's desktop), administrator or normal rights, permission mode, model and effort. A session started by this app can be restarted later with new settings while keeping the same conversation. No console window is shown.
- **Start sessions with a fitting name**: the working folder's name becomes the session name (`claude -n`), shown in the list and in `/resume`. For a new project, the app suggests a name from your first instruction. You can also continue a past conversation (`--resume`).
- **Watch** all sessions in one list: the time of your last message and of the last reply, a context-usage bar, sessions waiting for permission shown first, and (for subscriptions) the 5-hour and weekly quota of each account. The quota is shown only after you set up your own source for it (see 「アカウントと使用枠」 in the Japanese README); it does not appear right after installation.
- **Talk** in the browser (`/chat/<pid>`): follows the conversation log every second, lets you send messages, and answers simple permission prompts with "Yes (1)" / "No (Esc)" after checking that the prompt on screen is the one shown.
- **Edit files** with a file browser and notepad (`/files/<pid>`) for the session's working folder. It can create and edit files (keeping the encoding and line endings), but it cannot delete or rename them.

## Getting started

### 1. Requirements

- Windows 10/11 (it uses ConPTY, Task Scheduler and console APIs; it does not run on Linux or macOS)
- **64-bit** Python 3.12 or later (3.11 and older stop at startup with a message; on 32-bit Python, `psutil` has no prebuilt package and installation fails)
- Claude Code (`claude` CLI) on your PATH, already logged in or configured for the mode you use (log in for a subscription; set the environment variables for API key, Bedrock or Vertex)
- Git (only if you use `git clone`; not needed if you use "Code → Download ZIP" on GitHub)
- To use it from your phone: a private network such as [Tailscale](https://tailscale.com/) (**never expose it to the internet**)

### 2. Install

In PowerShell, go to the folder where you want to put it, then run:

```powershell
git clone https://github.com/AgemameSutachi/WinSessionCourier.git WinSessionCourier
cd WinSessionCourier
py -3 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

If you downloaded the ZIP instead, extract it in place of the `git clone` line and `cd` into the extracted folder (`WinSessionCourier-main`).

`py -3` uses the newest Python 3 installed. If `py` is missing or too old, install 64-bit Python 3.12 or later from [python.org](https://www.python.org/downloads/windows/).

`py -3` **may pick a 32-bit Python** (for example, when only the 32-bit build of that version is installed). Check the venv before running pip:

```powershell
.venv\Scripts\python.exe -c "import sys, struct; print(sys.version, struct.calcsize('P') * 8)"
```

If it ends with `64`, you are fine. If it shows `32` (or pip stops at `psutil` with `UnicodeDecodeError: 'cp932' codec can't decode ...`, which also means 32-bit),
delete the `.venv` folder, pick a 3.12+ tag without `-32` from the `py -0p` list (for example `-V:3.13`), and start again with `py -V:3.13 -m venv .venv`.

### 3. First start

```powershell
.venv\Scripts\python.exe claude-web-app.py
```

On the first start, `config/settings.json` is created with default values, and the startup banner shows lines like these:

```
================================================================================
 [WinSessionCourier for Claude Code] Server Started!
 Settings File: ...\WinSessionCourier\config\settings.json
 ...
 Access URL: http://localhost:5002/
 ...
 [警告] developing_dir が未設定です（...）
 [警告] working_dir が未設定です（...）
================================================================================
```

`[警告]` means "warning"; it does not stop the server. Here it says that the project folders are not set yet, so the list stays empty.
Other warnings cover a missing project folder, a `project_root` that points nowhere, and `claude` not being found (they go away once fixed and restarted).
To stop the server, press Ctrl+C in its window.

### 4. Write the settings

Open `config/settings.json` and set the **parent folders that hold your projects** (the working folders in which `claude` is started). `config/settings.example.json` shows every key.
The file created on the first start already lists every key with its default value. Replace the `""` in `"developing_dir": ""` and `"working_dir": ""`:

```json
    "developing_dir": "C:\\work\\developing",
    "working_dir": "C:\\work\\working",
```

You may also replace the whole file with just these two keys (everything else keeps its default: subscription, opened only from a browser on the same PC):

```json
{
    "developing_dir": "C:\\work\\developing",
    "working_dir": "C:\\work\\working"
}
```

- In JSON, write `\` in paths as `\\`, or use `/` (`"C:/work/developing"`). `~` and environment variables (`%USERPROFILE%`) also work.
- Create these folders first. Each folder directly under them is one project, listed under "📁 既存プロジェクトで開始 / 整理" (start in an existing project).

Restart the server and check that the `[警告]` lines are gone.

### 5. Open it

Open `http://127.0.0.1:5002/` in a browser on the same PC. Choose a project with "📁 既存プロジェクトで開始 / 整理", or create a new working folder with "＋ 新規プロジェクトを作成して開始" (create a new project and start). The session then appears in the list.

### Using it from your phone

By default the server listens on `127.0.0.1` only, so nothing outside the PC can reach it. Anyone who can open this app can run Claude Code with your account, so before opening it to your phone, do **all** of the following (details are in section 「安全のための注意」 of the [Japanese README](README.md)):

- In `config/settings.json`, set `host` to `0.0.0.0`, list the names and IPs you will use from the phone in `allowed_hosts`, limit clients with `allowed_networks` (for Tailscale, `["100.64.0.0/10"]`), and set a passphrase of 16+ characters in `auth_token` (for example from `python -c "import secrets; print(secrets.token_urlsafe(24))"`).
- In Windows Firewall, open only that port, only for your private network (run in an administrator PowerShell):
  ```powershell
  New-NetFirewallRule -Name "WinSessionCourier" -DisplayName "WinSessionCourier" -Direction Inbound `
    -LocalPort 5002 -Protocol TCP -RemoteAddress 100.64.0.0/10 -Action Allow
  ```
  If Windows asks whether to allow python.exe the first time it listens on `0.0.0.0`, click **Cancel**; allowing it there creates a rule for every address and port.
- Do not forward the port on your router.

Also keep in mind:

- Sessions started with `bypassPermissions` run commands without asking. Use it only for work you trust.
- The file browser lets anyone who can open this app read and write files in the sessions' working folders, including secrets such as `.env`. Do not add broad folders (a whole drive, your home folder) to `filer_extra_roots`.
- Leave `machine_send.senders` and `liaison.tool` empty unless you have read the Japanese README about them.

Example for Tailscale, where the PC's tailnet name is `my-pc` and its Tailscale IP is `100.101.102.103` (change `host`, `allowed_hosts`, `allowed_networks` and `auth_token`; or replace the whole file with this):

```json
{
    "developing_dir": "C:\\work\\developing",
    "working_dir": "C:\\work\\working",
    "host": "0.0.0.0",
    "allowed_hosts": ["my-pc", "my-pc.example-tailnet.ts.net", "100.101.102.103"],
    "allowed_networks": ["100.64.0.0/10"],
    "auth_token": "your-passphrase-here"
}
```

Restart, open `http://my-pc:5002/` in the phone's browser, and enter the passphrase.

## Tests

```powershell
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.venv\Scripts\python.exe -m pytest tests
```

Run them with pytest (`tests/conftest.py` redirects the app's state folder to a temporary folder). The tests use real Windows features: they register and remove throwaway scheduled tasks, start and clean up short-lived Python processes, and write hand-off files under `~/.claude-web-app-test`. Tests that load the app use this folder's `config/settings.json` (created with defaults if missing) and `config/projects.db`, so a mistake in your settings can make some of them fail.

On GitHub, `.github/workflows/tests.yml` runs the same tests on a Windows runner (64-bit Python 3.12 and 3.13) for every push and pull request.

## License

MIT License ([LICENSE](LICENSE)).
