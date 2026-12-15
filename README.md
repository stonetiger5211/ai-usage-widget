# AI Usage Widget

AI Usage Widget is a Windows desktop widget that shows how much of your AI plans' 5-hour and weekly limits you've used and when they reset.

![AI Usage Widget screenshot](docs/screenshot.png)

## Download

Download `AI-Usage-Widget.exe` from the [latest Release](../../releases/latest) and double-click it to run. It requires 64-bit Windows 10 or 11 and runs without Python.

Windows SmartScreen may warn because the exe is unsigned. Choose **More info**, then **Run anyway**. Some antivirus tools falsely flag executables built with PyInstaller.

To verify the download, run this in PowerShell from the folder containing the exe. Compare the `Hash` value with the first field in `AI-Usage-Widget.exe.sha256` from the same Release. Letter case doesn't matter.

```powershell
Get-FileHash -Algorithm SHA256 -LiteralPath '.\AI-Usage-Widget.exe'
```

## What it shows

| Service | What it shows | What you need |
| --- | --- | --- |
| Claude | 5-hour and weekly usage and reset times with older versions of the Claude app. Newer versions keep these figures where other programs can't read them, so the row's **Open usage page** button opens Claude's usage page in your browser instead. | Older app versions: the Claude desktop app, signed in. The app checks your usage only now and then, so the row shows when its reading is from; opening Settings, Usage in the Claude app updates it. Newer versions: a browser signed in to Claude. |
| Codex | Usage and reset times. Automatic checks can include usage from other devices. | Sign in to the Codex app or CLI. With the CLI alone, readings update as you use Codex on this PC. Install the packaged Windows app for automatic checks. |
| Antigravity | Usage and reset times for Gemini models and, when active, Claude and GPT models. | Install and sign in to the Antigravity CLI (`agy`). |
| Cursor | The **Open usage page** button opens the Cursor dashboard in your browser. | A browser and a Cursor sign-in to see your usage. |

## Privacy

The widget stores no login information and makes no network requests itself. Codex and Antigravity contact their own services using their own sign-ins when the widget runs their programs.

- For **Claude**, the widget uses the newest cached usage reply from `%APPDATA%\Claude\Cache\Cache_Data` or `%LOCALAPPDATA%\Packages\Claude_*\LocalCache\Roaming\Claude\Cache\Cache_Data`. From `~/.claude.json` it uses only the plan type (`oauthAccount.organizationType`). Newer versions of the Claude app keep this cache in a SQLite database (`sqldb*` files) that the app locks while running and the widget doesn't read. When the widget finds those files and has no recent reading, it shows **Open usage page**, which opens `https://claude.ai/settings/usage` in your browser.
- For **Codex**, it reads rate-limit entries at the ends of the newest logs in `~/.codex/sessions` (or `sessions` under `CODEX_HOME`). It looks in folders from the past seven days through tomorrow to account for time zone differences. It looks up the `OpenAI.Codex` package with PowerShell and waits an hour before looking again if the app is missing. With the app installed, it runs `codex app-server` and asks for `account/rateLimits/read` about every 45 minutes, with at most one extra check per reset.
- For **Antigravity**, it looks for `agy.exe` in `%LOCALAPPDATA%\agy\bin` or for `agy` on PATH and runs `agy usage --json` about every 15 minutes with `AGY_CLI_DISABLE_AUTO_UPDATE=true`, so agy skips its own update check, which would open a console window. agy still updates itself when you use it.
- For **Cursor**, clicking **Open usage page** opens the dashboard in your browser.

The widget uses Windows `taskkill` to close the Codex server and stop commands that time out. It saves `settings.json`, `widget.log` and, while Start with Windows is on, `autostart-target.txt` in `%LOCALAPPDATA%\usage-widget`. The log can include excerpts from Codex and Antigravity diagnostics.

The widget reads the Windows light or dark app setting. Turning on **Start with Windows** uses PowerShell and Windows Script Host to create a shortcut in your Startup folder.

## Using it

Open the menu with the small **⋯** button in the card's header, or right-click the card or tray icon. **Hide card** or **Show card** toggles the card, as does clicking the tray icon. **Keep on top** keeps the card above other windows. **Refresh now** requests a fresh reading for the selected services. The menu also shows the widget version above **Quit**.

Use **Show services** to select which services the widget reads and displays. On first run it selects services it detects on your PC. Enable Cursor here if you use it only in a browser. The widget looks for new readings every 30 seconds and sends a tray notification once per limit window when a fresh reading reaches 90% or more.

## Start with Windows and uninstalling

Turn on **Start with Windows** to add a shortcut to your Windows Startup folder and launch the widget when you sign in. To uninstall, turn the option off to remove the shortcut, choose **Quit**, and delete the exe. To remove the shortcut manually, press **Win+R**, enter `shell:startup`, and delete `AI usage widget.lnk`. You can also delete `%LOCALAPPDATA%\usage-widget` to remove its settings and logs.

## Unofficial

AI Usage Widget is an independent project. Anthropic, OpenAI, Google, and Anysphere (Cursor) did not make it and are not affiliated with it. The service names are trademarks of their respective companies. Claude's numbers come from the Claude app's internal cache, which may change without notice and break the Claude row.

## Building from source

Install PyQt5, zstandard, Pillow, and PyInstaller in 64-bit Python 3.13, then run this from the repository root in PowerShell.

```powershell
.\build.ps1
```

The script looks for `python` on PATH, skipping the Windows Store alias in `WindowsApps`, and falls back to the `py -3` launcher. To select a specific interpreter, run `.\build.ps1 -Python 'C:\path\to\python.exe'`. The script prints the interpreter it chose and reports any required imports that fail before the build starts.

The script generates the icon and Windows version metadata in `build\`, then writes `dist\AI-Usage-Widget.exe` and `dist\AI-Usage-Widget.exe.sha256`.

## Credits

Made by [stonetiger5211](https://github.com/stonetiger5211) with three AI coding agents working as a team:

- **Claude Code** (Anthropic, Claude Opus 5.5) led the work. It found where each service keeps its usage numbers, wrote the readers, assigned and checked the other agents' work, fixed bugs, tested, and built and published the release.
- **Antigravity** (Google, Gemini 4 Neon) built the card and tray icon, the **Show services** menu, the card's menu button and the Start with Windows handling, and reviewed the code.
- **Codex** (OpenAI, GPT-6.2 Sol) wrote the detection of installed apps, the reading of only the chosen services, the build script, the icon and this README, and reviewed the code.

## License

[MIT](LICENSE)
