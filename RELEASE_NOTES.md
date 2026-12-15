# AI Usage Widget v1.0.2

Newer versions of the Claude desktop app keep their usage figures in a cache that other programs can't read, so the Claude row stopped showing numbers. With those versions the row now shows an **Open usage page** button that opens Claude's usage page in your browser. On PCs where the Claude app still uses its older cache, the row shows usage as before.

Version 1.0.1 fixed a console window that flashed on screen when the widget read Antigravity's usage. The flash came from Antigravity's own update check, which the widget now skips; Antigravity still updates itself when you use it.

AI Usage Widget shows AI plan usage and reset times for Codex, Antigravity and, with older versions of the Claude desktop app, Claude, plus shortcuts to the usage pages of Cursor and newer Claude app versions.

Claude readings come from the desktop app's cache, including the Microsoft Store version's cache. Codex readings update as you use the CLI, and the packaged Windows app enables automatic checks. Open the widget menu with the **⋯** button in the card's header or by right-clicking the card or tray icon.

Download `AI-Usage-Widget.exe` from the assets below and double-click it on 64-bit Windows 10 or 11. The exe is unsigned. If Windows SmartScreen shows a warning, choose **More info**, then **Run anyway**.

To verify the download, run this in PowerShell from the folder containing the exe. Compare the `Hash` value with the first field in the `AI-Usage-Widget.exe.sha256` asset. Letter case doesn't matter.

```powershell
Get-FileHash -Algorithm SHA256 -LiteralPath '.\AI-Usage-Widget.exe'
```
