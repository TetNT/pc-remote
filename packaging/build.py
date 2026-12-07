"""Build PC Remote for installing: a standalone app folder and an MSIX package (Microsoft Store format).

    python packaging\\build.py

Makes, in packaging\\dist:
    PCRemote_<version>_x64.msix   upload this to Partner Center (the Store signs it), or install for testing
    PCRemote-<version>-portable.zip   the app folder, runs without installing (PCRemote.exe)
and packaging\\build\\layout, the unpacked package. With Windows Developer Mode on, install that for testing:
    Add-AppxPackage -Register "packaging\\build\\layout\\AppxManifest.xml"

Needs: pip install pyinstaller winrt-runtime winrt-Windows.ApplicationModel winrt-Windows.Foundation
and the Windows SDK build tools in packaging\\tools\\sdk (makeappx.exe, makepri.exe).
"""

import json
import shutil
import subprocess
import sys
from pathlib import Path
from xml.sax.saxutils import escape

PKG = Path(__file__).resolve().parent
ROOT = PKG.parent
BUILD = PKG / "build"
DIST = PKG / "dist"
LAYOUT = BUILD / "layout"
sys.path.insert(0, str(ROOT))


def sdk_tool(name):
    found = sorted((PKG / "tools" / "sdk" / "bin").glob(f"*/x64/{name}"))
    if not found:
        sys.exit(f"{name} not found in packaging\\tools\\sdk (Microsoft.Windows.SDK.BuildTools from nuget.org)")
    return str(found[-1])


def run(*cmd):
    print(">", " ".join(str(c) for c in cmd))
    subprocess.run([str(c) for c in cmd], check=True)


def version_file(version):
    v = tuple(int(x) for x in version.split("."))
    (BUILD / "version.txt").write_text(f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={v}, prodvers={v}),
  kids=[StringFileInfo([StringTable('040904B0', [
    StringStruct('CompanyName', 'PC Remote'),
    StringStruct('FileDescription', 'PC Remote'),
    StringStruct('FileVersion', '{version}'),
    StringStruct('ProductName', 'PC Remote'),
    StringStruct('ProductVersion', '{version}'),
    StringStruct('OriginalFilename', 'PCRemote.exe')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])])
""", encoding="utf-8")


def assets(folder):
    """Start menu, taskbar and Store images, drawn from the same icon as the tray."""
    import icons
    from PIL import Image
    folder.mkdir(parents=True, exist_ok=True)
    icon = icons.bridge(icons.BLUE, 256)

    def padded(w, h, size):
        img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        ic = icon.resize((size, size), Image.LANCZOS)
        img.paste(ic, ((w - size) // 2, (h - size) // 2), ic)
        return img

    for scale in (100, 125, 150, 200, 400):
        f = scale / 100
        padded(round(150 * f), round(150 * f), round(96 * f)).save(folder / f"Square150x150Logo.scale-{scale}.png")
        padded(round(310 * f), round(150 * f), round(96 * f)).save(folder / f"Wide310x150Logo.scale-{scale}.png")
        padded(round(44 * f), round(44 * f), round(44 * f)).save(folder / f"Square44x44Logo.scale-{scale}.png")
        padded(round(50 * f), round(50 * f), round(50 * f)).save(folder / f"StoreLogo.scale-{scale}.png")
    for size in (16, 20, 24, 30, 32, 36, 40, 48, 60, 64, 72, 80, 96, 256):
        img = icons.bridge(icons.BLUE, size)
        img.save(folder / f"Square44x44Logo.targetsize-{size}.png")
        img.save(folder / f"Square44x44Logo.targetsize-{size}_altform-unplated.png")
        img.save(folder / f"Square44x44Logo.targetsize-{size}_altform-lightunplated.png")


def main():
    cfg = json.loads((PKG / "store.json").read_text(encoding="utf-8"))
    import appinfo
    import server
    version = cfg["version"]
    if not version.endswith(".0") or version.count(".") != 3:
        sys.exit("store.json version must look like 1.2.3.0 (the Store needs the last part to be 0)")
    if version.rsplit(".", 1)[0] != appinfo.VERSION:
        print(f"note: appinfo.VERSION is {appinfo.VERSION}, store.json says {version}")

    BUILD.mkdir(exist_ok=True)
    DIST.mkdir(exist_ok=True)
    version_file(version)
    run(sys.executable, ROOT / "lang" / "build.py")

    # 1. the app folder (PyInstaller)
    run(sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
        "--distpath", BUILD / "dist", "--workpath", BUILD / "work", PKG / "pc-remote.spec")
    app = BUILD / "dist" / "PCRemote"

    # 2. the package layout
    shutil.rmtree(LAYOUT, ignore_errors=True)
    shutil.copytree(app, LAYOUT / "PCRemote")
    assets(LAYOUT / "Assets")
    values = {k: escape(str(v), {'"': "&quot;"}) for k, v in cfg.items() if isinstance(v, str)}
    values["port_min"], values["port_max"] = min(appinfo.PORTS), max(appinfo.PORTS)
    values["resources"] = "\n".join(f'    <Resource Language="{lang}" />' for lang in cfg["languages"])
    manifest = (PKG / "AppxManifest.template.xml").read_text(encoding="utf-8").format(**values)
    (LAYOUT / "AppxManifest.xml").write_text(manifest, encoding="utf-8")

    # 3. resources.pri: picks the right icon size and theme for the Start menu and taskbar
    pri_cfg = BUILD / "priconfig.xml"
    run(sdk_tool("makepri.exe"), "createconfig", "/cf", pri_cfg, "/dq", "_".join(cfg["languages"]),
        "/pv", "10.0.0", "/o")
    run(sdk_tool("makepri.exe"), "new", "/pr", LAYOUT, "/cf", pri_cfg, "/mn", LAYOUT / "AppxManifest.xml",
        "/of", LAYOUT / "resources.pri", "/o")

    # 4. the .msix, and a portable zip of the app folder
    msix = DIST / f"PCRemote_{version}_x64.msix"
    run(sdk_tool("makeappx.exe"), "pack", "/d", LAYOUT, "/p", msix, "/o")
    zip_base = DIST / f"PCRemote-{version.rsplit('.', 1)[0]}-portable"
    shutil.make_archive(str(zip_base), "zip", app.parent, "PCRemote")

    print(f"\nDone:\n  {msix}\n  {zip_base}.zip\n  {LAYOUT}  (Add-AppxPackage -Register ...\\AppxManifest.xml)")


if __name__ == "__main__":
    main()
