# PyInstaller spec: builds dist\PC Remote\PC Remote.exe (one folder, no console window).
# Run through packaging\build.py, which also makes the MSIX package.
from pathlib import Path

ROOT = Path(SPECPATH).parent

datas = [(str(ROOT / f), ".") for f in ("index.html", "touchpad.html", "pcr.js", "i18n.js")]
datas += [(str(ROOT / "lang" / f), "lang") for f in ("pc.json", "phone.json")]

a = Analysis(
    [str(ROOT / "tray.py")],
    pathex=[str(ROOT)],
    datas=datas,
    hiddenimports=["winrt.windows.applicationmodel", "winrt.windows.foundation",
                   "comtypes.stream", "pycaw.pycaw"],
    excludes=["tkinter", "unittest", "pydoc", "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets",
              "PySide6.QtWebEngineQuick", "PySide6.QtPdf", "PySide6.QtPdfWidgets", "PySide6.QtQuick",
              "PySide6.QtQml", "PySide6.Qt3DCore", "PySide6.QtMultimedia", "PySide6.QtCharts",
              "PySide6.QtDataVisualization", "PySide6.QtBluetooth", "PySide6.QtSql", "PySide6.QtTest",
              "numpy", "scipy", "matplotlib"],
    noarchive=False,
)
# Qt parts PC Remote never uses (software OpenGL, QML/Quick, PDF, Qt's own translations): ~45 MB.
DROP = ("opengl32sw.dll", "qt6quick", "qt6qml", "qt6pdf", "qpdf.dll", "qt6virtualkeyboard",
        "qtvirtualkeyboard", "pyside6\\translations\\", "pyside6/translations/")
keep = lambda entries: [e for e in entries if not any(d in e[0].lower().replace("/", "\\") or d in e[0].lower()
                                                     for d in DROP)]
a.binaries = keep(a.binaries)
a.datas = keep(a.datas)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="PCRemote",
    icon=str(ROOT / "icon.ico"),
    console=False,
    version=str(Path(SPECPATH) / "build" / "version.txt"),
)
coll = COLLECT(exe, a.binaries, a.datas, name="PCRemote")
