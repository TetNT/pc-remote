# Packaging PC Remote

## Build

```powershell
python packaging\build.py
```

Makes, in `packaging\dist`:

| File | What it is |
|---|---|
| `PCRemote_<version>_x64.msix` | The installer package. Upload this to the Microsoft Store (Microsoft signs it). |
| `PCRemote-<version>-portable.zip` | The app folder; unzip and run `PCRemote.exe`, no install. |

`packaging\build\layout` is the unpacked package, used for test installs.

Needs: `pip install pyinstaller winrt-runtime winrt-Windows.ApplicationModel winrt-Windows.Foundation`, and Microsoft's SDK BuildTools unzipped into `packaging\tools\sdk` (download the `Microsoft.Windows.SDK.BuildTools` package from nuget.org; a .nupkg is a zip file).

## Test install on this PC

1. Turn on **Developer Mode**: Settings > System > For developers.
2. Stop the copy that runs from source (its tray menu > Quit). Both use port 8765.
3. Install from the layout folder (no signing needed in Developer Mode):

```powershell
Add-AppxPackage -Register packaging\build\layout\AppxManifest.xml
```

4. Start **PC Remote** from the Start menu.

To uninstall: Settings > Apps, or

```powershell
Get-AppxPackage PCRemote.Dev | Remove-AppxPackage
```

To check the parts that talk to Windows (network, volume, startup) without opening anything, run `PCRemote.exe --selftest`. It writes the results to the newest log.

## How the installed app differs from running from source

- **Its own files** (settings, approved phones, phone link, logs) are kept in the package's own folder:
  `%LOCALAPPDATA%\Packages\PCRemote.Dev_<id>\LocalState`. Uninstalling removes them.
  The installed app starts fresh: it makes a new phone link, so scan its QR code and approve your phone again.
  The portable zip keeps its files in `%LOCALAPPDATA%\PC Remote`.
- **Start with Windows** uses the package's startup task. It is on after the first start; the switch in Settings and Task Manager > Startup apps both control it. If you install the package, turn off "Start with Windows" in the copy that runs from source, or both will try to start.
- **Firewall:** the package adds its own inbound rule for TCP port 8765, so there is no firewall prompt.
  The rule covers all network types; PC Remote itself still pauses on public networks unless you allow them in Settings.
  If you change `port` in the config, the rule no longer matches.
- Received files still go to `Downloads\PC Remote`.

## Publishing in the Microsoft Store

1. Make a Partner Center developer account: <https://partner.microsoft.com/dashboard> (Apps and games).
2. **Reserve the app name.** "PC Remote" may already be taken; pick another if so.
3. In the app's **Product identity** page, copy these three values into `packaging\store.json`:
   - `Package/Identity/Name` → `identity_name`
   - `Package/Identity/Publisher` → `publisher` (starts with `CN=`)
   - `Package/Properties/PublisherDisplayName` → `publisher_display_name`
   If the reserved name differs, also change `display_name`.
4. Rebuild, then upload `packaging\dist\PCRemote_<version>_x64.msix` under **Packages**.
5. Each new upload needs a higher `version` in `store.json` (keep the last part `0`, e.g. `1.0.1.0`),
   and `VERSION` in `appinfo.py`.
6. Fill in the submission:
   - **Restricted capability `runFullTrust`**: Partner Center asks why. Suggested answer:
     "PC Remote is a desktop app (Python/Qt) packaged with MSIX. It needs full trust to run its tray icon, a local web server for the user's own phone, and to control volume, media keys and the mouse."
   - **Privacy policy URL**: required, since the app opens a network server. Main points: everything stays on the user's PC and local network; no data is sent to the developer or third parties; files and text the user sends from their phone are saved on the PC.
   - **Store listing**: the package declares 7 languages (English, German, French, Spanish, Dutch, Russian, Ukrainian), so Partner Center expects a listing (description and screenshots) for each. To list fewer, remove them from `languages` in `store.json`; the app itself still shows all 7.
   - **Age rating** questionnaire, **pricing**, **category** (Utilities & tools).
7. Microsoft tests the app before it goes live (usually a few days).

Optional before uploading: run the **Windows App Certification Kit** (part of the full Windows SDK) on the .msix. It runs the same basic checks the Store does.
