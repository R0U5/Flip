# Flip packaging (oneclick-installer)

Windows 1-click installer + launcher for **Flip** v1.0.0.

## Choices (5-line summary)

1. **Stack:** Python CLI, stdlib-only → PyInstaller **onedir** (`dist\app\FlipApp.exe`), console subsystem so chat-loop output is visible.
2. **Launcher:** Go native exe `Flip.exe` (single-instance mutex `Local\Flip_Launcher_Mutex`, logs to `%LOCALAPPDATA%\Flip\logs\launcher.log`, error dialog, `--selftest`, arg passthrough to the app).
3. **Installer:** Inno Setup 6.x, per-user `{localappdata}\Programs\Flip`, `PrivilegesRequired=lowest` (no UAC, no per-machine override), `UsePreviousAppDir=yes` for in-place upgrades, Start Menu entry + unchecked Desktop task, real uninstaller, `SetupLogging=yes`, silent `/VERYSILENT`.
4. **Writable data:** config → `%APPDATA%\Flip\config.json`, token cache → `%LOCALAPPDATA%\Flip\token_cache.json`, app harvest log → `%APPDATA%\Flip\harvest_log.csv`, launcher log → `%LOCALAPPDATA%\Flip\logs\launcher.log`. Install dir is read-only; first run migrates any `config.json` found in the install dir (or copies `config.example.json`). Uninstall never touches `%APPDATA%` / `%LOCALAPPDATA%`.
5. **CI:** `.github/workflows/release.yml` on `v*` tags → `build.ps1` (which runs the built launcher `--selftest` and static `validate.ps1`), then publish `Flip-Setup-<ver>.exe` + `SHA256SUMS.txt`. Actions pinned to commit SHAs; `permissions: contents: write` only.

## What Billy must supply

- **Icon:** none in repo → generated accent-colour wordmark (`#F59A23`). Drop a 512×512 PNG at `packaging/icon.png` and set `"icon_source": "packaging/icon.png"` in `project.json` to override.
- **Signing cert:** none → unsigned build; SmartScreen note in README. Signing hook is present (commented) in `installer.iss`.

## Files

| File | Purpose |
|---|---|
| `project.json` | App metadata + runtime paths (single source of truth) |
| `installer.iss` | Inno Setup script (per-user, modern wizard) |
| `launcher.go` | Native launcher (`Flip.exe`) |
| `app.spec` | PyInstaller onedir spec |
| `build.ps1` | One-command local build (`-Version <semver>`) |
| `make_assets.py` | Wizard images + multi-size `.ico` from icon/accent |
| `validate.ps1` | Acceptance checks (`-Installed` adds live-install checks) |
| `../.github/workflows/release.yml` | CI on tag `v*` |

## Runtime change in the app

`farm_bot.py` now resolves writable state from `%APPDATA%\Flip\config.json` and
`%LOCALAPPDATA%\Flip\token_cache.json` (with `FLIP_CONFIG_DIR` / `FLIP_LOCAL_DIR`
env overrides, plus `--config` / `--token-cache` CLI flags). Without `APPDATA`
(set by the launcher) it falls back to the script directory, so the source
checkout still works unchanged.

## Build

```powershell
pwsh ./packaging/build.ps1
```

Requires: Python 3.10+ with `pyinstaller` + `pillow`, Go 1.22+, Inno Setup 6.x
(`winget install JRSoftware.InnoSetup`). Output: `packaging/Output/Flip-Setup-1.0.0.exe`.

## Release

```bash
git tag v1.0.0 && git push origin v1.0.0
```
