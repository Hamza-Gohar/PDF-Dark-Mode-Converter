# Beginner Installation & Automatic Git Update Guide

This guide walks through installing **`darkpdf` (`PDF-Dark-Mode-Converter`)** from scratch on a brand-new **Windows**, **macOS**, or **Linux** computer—even if you have never installed Python or Git—and setting up an automatic background updater that pulls new GitHub updates on its own.

> **Read This First (How Auto-Update Works & Limits):**
> - No tool downloads GitHub changes by itself unless an automatic check runs on a schedule. In the setup below, **`uv`** automatically installs Python (`>=3.10`), installs `darkpdf`, and later updates both code and dependencies whenever the scheduled task runs `uv tool upgrade pdf-dark-mode-converter`.
> - When no new commit exists on GitHub, the update check finishes in under a second (`Nothing to upgrade`) with no heavy downloads.
> - **Limitations**: Auto-updates require an internet connection when the task runs. On Windows, if `darkpdf.exe` happens to be actively converting a file at the exact second an update runs, Windows may block overwriting the `.exe` until the next scheduled run. Pulling `main` automatically also executes the latest upstream commits on your next `darkpdf` run.

---

## Step 0: Optional Tool (Only If You Need `.docx` -> `.pdf`)

- Converting **PDF -> PDF** (`darkpdf book.pdf`) and **Word -> editable Word** (`darkpdf notes.docx`) requires **no external apps**.
- Only install **LibreOffice** (`https://www.libreoffice.org/download/`) if you want to convert Word `.docx` files directly into dark-mode `.pdf` (`darkpdf notes.docx --to pdf`).

---

## Windows 10 & Windows 11

### 1. Open PowerShell
1. Press the **Windows Key** on your keyboard.
2. Type **`PowerShell`** and press **Enter** to open **Windows PowerShell** (normal user mode is enough; you do not need Administrator unless Windows prompts for Git).

### 2. Install Git and `uv` (First-Time Prerequisites)
Copy and paste these two commands into PowerShell and press **Enter**:

```powershell
winget install --id Git.Git -e --accept-source-agreements --accept-package-agreements
winget install --id astral-sh.uv -e --accept-source-agreements --accept-package-agreements
```

> **If `winget` is not recognized** (some older Windows 10 systems):
> 1. Download and run the Git installer from `https://git-scm.com/download/win` (click Next through the defaults).
> 2. Run this single line in PowerShell to install `uv`:
>    ```powershell
>    powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
>    ```

**Important**: Close PowerShell completely and open a **brand-new** PowerShell window so Windows picks up `git` and `uv`.

### 3. Install DarkPDF
In the new PowerShell window, run:

```powershell
uv tool install git+https://github.com/Hamza-Gohar/PDF-Dark-Mode-Converter.git
uv tool update-shell
```

Close PowerShell and open a **new** PowerShell window one more time, then verify:

```powershell
darkpdf --version
```

You should see `pdf-dark-mode-converter 0.3.0` (or newer).

### 4. Enable 100% Automatic Git Updates (One Copy-Paste Command)
Paste this block into PowerShell to create a silent Windows background task (`DarkPDFAutoUpdate`) that checks GitHub every time you sign in and once every hour (including on laptop battery):

```powershell
$uvExe = (Get-Command uv).Source
$uvEsc = $uvExe.Replace("'", "''")
$psScript = "`$env:Path = [Environment]::GetEnvironmentVariable('Path','Machine') + ';' + [Environment]::GetEnvironmentVariable('Path','User'); & '$uvEsc' tool upgrade pdf-dark-mode-converter -q"
$enc = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($psScript))
$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -WindowStyle Hidden -EncodedCommand $enc"
$tLogon = New-ScheduledTaskTrigger -AtLogOn
$tRepeat = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(5) -RepetitionInterval (New-TimeSpan -Hours 1)
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
Register-ScheduledTask -TaskName "DarkPDFAutoUpdate" -Action $action -Trigger @($tLogon, $tRepeat) -Settings $settings -Force
```

Test it once manually if you want to confirm it runs cleanly without errors:

```powershell
Start-ScheduledTask -TaskName "DarkPDFAutoUpdate"
```

---

## macOS (Apple Silicon & Intel)

### 1. Open Terminal
1. Press **`Command + Space`**.
2. Type **`Terminal`** and press **Enter**.

### 2. Install Git and `uv`
Paste these commands into Terminal:

```bash
xcode-select --install 2>/dev/null || true
curl -LsSf https://astral.sh/uv/install.sh | sh
```

- **Important macOS popup**: If macOS opens a window asking *"Install Command Line Developer Tools?"*, click **Install** and wait until the download finishes (usually 2–5 minutes).
- **Close Terminal** (`Command + Q`) and open a **fresh Terminal** window so `git` and `uv` are on your `PATH`.

### 3. Install DarkPDF
Run in the fresh Terminal:

```bash
uv tool install git+https://github.com/Hamza-Gohar/PDF-Dark-Mode-Converter.git
uv tool update-shell
```

Reopen Terminal once more and verify:

```bash
darkpdf --version
```

### 4. Enable 100% Automatic Git Updates (One Copy-Paste Block)
Paste this whole block into Terminal to set up a lightweight macOS `launchd` background job that checks for GitHub updates on login and every hour:

```bash
mkdir -p "$HOME/Library/LaunchAgents"
UV_PATH="$(command -v uv)"
cat <<EOF > "$HOME/Library/LaunchAgents/com.darkpdf.autoupdate.plist"
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.darkpdf.autoupdate</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$HOME/.local/bin</string>
  </dict>
  <key>ProgramArguments</key>
  <array>
    <string>$UV_PATH</string>
    <string>tool</string>
    <string>upgrade</string>
    <string>pdf-dark-mode-converter</string>
    <string>-q</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>StartInterval</key>
  <integer>3600</integer>
</dict>
</plist>
EOF
launchctl bootout "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.darkpdf.autoupdate.plist" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.darkpdf.autoupdate.plist"
```

---

## Linux (Ubuntu, Debian, Mint, Fedora, Arch, WSL, etc.)

### 1. Open Terminal
Press **`Ctrl + Alt + T`** (or open **Terminal** from your application menu).

### 2. Install `git`, `curl`, and `uv`
Run **one** command below matching your Linux distribution:

- **Ubuntu / Debian / Linux Mint / Pop!_OS / WSL Ubuntu**:
  ```bash
  sudo apt-get update && sudo apt-get install -y git curl
  ```
- **Fedora / RHEL**:
  ```bash
  sudo dnf install -y git curl
  ```
- **Arch / Manjaro**:
  ```bash
  sudo pacman -S --needed git curl
  ```

Next, install `uv` (works identically across all Linux distros):

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
export PATH="$HOME/.local/bin:$PATH"
```

### 3. Install DarkPDF
Run:

```bash
uv tool install git+https://github.com/Hamza-Gohar/PDF-Dark-Mode-Converter.git
uv tool update-shell
```

Close and reopen your Terminal once, then verify:

```bash
darkpdf --version
```

### 4. Enable 100% Automatic Git Updates

#### Option A: `systemd` User Timer (Recommended for Ubuntu, Fedora, Arch Desktops)
This runs automatically on startup and every hour, and catches up missed checks if your laptop was asleep:

```bash
mkdir -p "$HOME/.config/systemd/user"
UV_PATH="$(command -v uv)"

cat <<EOF > "$HOME/.config/systemd/user/darkpdf-autoupdate.service"
[Unit]
Description=Auto-update pdf-dark-mode-converter from GitHub
After=network-online.target

[Service]
Type=oneshot
Environment=PATH=/usr/local/bin:/usr/bin:/bin:$HOME/.local/bin
ExecStart=$UV_PATH tool upgrade pdf-dark-mode-converter -q
EOF

cat <<EOF > "$HOME/.config/systemd/user/darkpdf-autoupdate.timer"
[Unit]
Description=Hourly check for pdf-dark-mode-converter Git updates

[Timer]
OnStartupSec=2m
OnUnitActiveSec=1h
Persistent=true

[Install]
WantedBy=timers.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now darkpdf-autoupdate.timer
```

Check timer status anytime with:
```bash
systemctl --user list-timers darkpdf-autoupdate.timer
```

#### Option B: `cron` (For WSL, Containers, or Minimal Linux Without `systemd`)
```bash
UV_PATH="$(command -v uv)"
ENV_BIN="/usr/bin/env PATH=/usr/local/bin:/usr/bin:/bin:$HOME/.local/bin"
JOB1="@reboot sleep 60 && $ENV_BIN $UV_PATH tool upgrade pdf-dark-mode-converter -q >/dev/null 2>&1"
JOB2="0 * * * * $ENV_BIN $UV_PATH tool upgrade pdf-dark-mode-converter -q >/dev/null 2>&1"
(crontab -l 2>/dev/null | grep -v 'pdf-dark-mode-converter' || true; echo "$JOB1"; echo "$JOB2") | crontab -
```

---

## How to Use DarkPDF (For Beginners)

- **Easiest Graphical Way (Desktop with GUI)**:
  Open Terminal or PowerShell, type **`darkpdf`**, and press **Enter**. A file picker window opens so you can select PDF or `.docx` files and choose a theme.
- **Drag-and-Drop Way**:
  1. Type `darkpdf ` (with a space at the end, do not press Enter yet).
  2. Drag any `.pdf` or `.docx` file from your file manager onto the Terminal / PowerShell window.
  3. Press **Enter**. Your dark-mode file is saved next to the original as `filename (Dark Mode).pdf` (or `.docx`).
- **Convert an entire folder (including nested subfolders)**:
  ```bash
  darkpdf "./My Books" --recursive --out-dir "./My Books Dark"
  ```

---

## Updating Manually at Any Time

Even with auto-update enabled, you can force an immediate check anytime with one command:

```bash
uv tool upgrade pdf-dark-mode-converter
```

---

## Developer Alternative (Visible Source Clone + Editable Sync)

If you prefer keeping a visible local folder to edit code directly:

```bash
git clone https://github.com/Hamza-Gohar/PDF-Dark-Mode-Converter.git
cd PDF-Dark-Mode-Converter
uv tool install --editable .
```

To auto-update an editable clone cleanly, schedule the following check instead of `uv tool upgrade` (only reinstalls dependencies if `pyproject.toml` changed; do not move the cloned folder or edit tracked files inside it):

```bash
REPO="$HOME/PDF-Dark-Mode-Converter"
PREV=$(git -C "$REPO" rev-parse HEAD)
git -C "$REPO" pull --ff-only -q
CURR=$(git -C "$REPO" rev-parse HEAD)
if [ "$PREV" != "$CURR" ] && git -C "$REPO" diff --name-only "$PREV" "$CURR" | grep -qx "pyproject.toml"; then
  uv tool install --editable "$REPO" --force -q
fi
```

---

## Troubleshooting & Complete Uninstall

### Common Issues
- **`darkpdf: command not found` / `'darkpdf' is not recognized`**:
  Run `uv tool update-shell`, then **close and reopen** your terminal window.
- **`Git executable not found` during install**:
  Install Git from Step 2 of your OS section, then open a new terminal before running `uv tool install`.
- **Corporate VPN / SSL proxy error**:
  If `uv` reports TLS/certificate errors inside a corporate network, pass `--allow-insecure-host github.com` only if your IT team requires custom SSL inspection, or set `UV_SYSTEM_CERTS=true`.

### Completely Remove DarkPDF & Auto-Updater

- **Windows (PowerShell)**:
  ```powershell
  Unregister-ScheduledTask -TaskName "DarkPDFAutoUpdate" -Confirm:$false -ErrorAction SilentlyContinue
  uv tool uninstall pdf-dark-mode-converter
  ```
- **macOS (Terminal)**:
  ```bash
  launchctl bootout "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.darkpdf.autoupdate.plist" 2>/dev/null || true
  rm -f "$HOME/Library/LaunchAgents/com.darkpdf.autoupdate.plist"
  uv tool uninstall pdf-dark-mode-converter
  ```
- **Linux (Terminal)**:
  ```bash
  systemctl --user disable --now darkpdf-autoupdate.timer 2>/dev/null || true
  rm -f "$HOME/.config/systemd/user/darkpdf-autoupdate.service" "$HOME/.config/systemd/user/darkpdf-autoupdate.timer"
  (crontab -l 2>/dev/null | grep -v 'pdf-dark-mode-converter' || true) | crontab - 2>/dev/null || true
  uv tool uninstall pdf-dark-mode-converter
  ```
