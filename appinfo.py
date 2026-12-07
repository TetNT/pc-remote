"""Where PC Remote is running from, and where it keeps its own files.

Three ways to run it:
  * from source (python tray.py): files stay next to the code, as before;
  * as a built .exe (PyInstaller): files go to %LOCALAPPDATA%\\PC Remote;
  * installed from the MSIX package / Microsoft Store: the install folder is read-only, so files go
    to the package's own LocalState folder (removed when the app is uninstalled).
"""

import ctypes
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent          # the code and its pages (inside the bundle when built)
FROZEN = bool(getattr(sys, "frozen", False))
VERSION = "1.0.0"
STARTUP_TASK_ID = "PCRemoteStartup"            # must match AppxManifest.xml
PORTS = range(8765, 8775)                     # the choices in Settings; the package firewall rule covers them


def package_family_name():
    """The MSIX package family name, or "" when not running from a package."""
    try:
        n = ctypes.c_uint32(0)
        fn = ctypes.windll.kernel32.GetCurrentPackageFamilyName
        if fn(ctypes.byref(n), None) != 122:     # ERROR_INSUFFICIENT_BUFFER: there is a package
            return ""
        buf = ctypes.create_unicode_buffer(n.value)
        return buf.value if fn(ctypes.byref(n), buf) == 0 else ""
    except (AttributeError, OSError):
        return ""


PACKAGE = package_family_name()
local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
if PACKAGE:
    DATA = local / "Packages" / PACKAGE / "LocalState"
elif FROZEN:
    DATA = local / "PC Remote"
else:
    DATA = HERE
DATA.mkdir(parents=True, exist_ok=True)


def launch_command(*args):
    """(program, [arguments]) that starts PC Remote again the way it is running now."""
    if FROZEN:
        return sys.executable, list(args)
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    return str(pythonw if pythonw.exists() else sys.executable), [str(HERE / "tray.py"), *args]
