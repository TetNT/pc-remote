"""'Start with Windows'.

Installed from the MSIX package / Store: the package's startup task (declared in AppxManifest.xml,
switched on and off through the Windows API; the user can also change it in Task Manager).
Otherwise: the current user's Run key (no admin rights needed).
"""

import subprocess
import winreg

import appinfo

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE = "PC Remote"
OLD_TASK = "PC Remote"  # the scheduled task the first version of setup.ps1 created


# ---------------------------------------------------------------- package startup task
def _startup_task():
    import asyncio
    from winrt.windows.applicationmodel import StartupTask

    async def get():
        return await StartupTask.get_async(appinfo.STARTUP_TASK_ID)
    return asyncio.run(get())


def _task_state():
    from winrt.windows.applicationmodel import StartupTaskState
    state = _startup_task().state
    return state, StartupTaskState


def blocked_by_user():
    """True when the startup task was turned off in Task Manager (only the user can turn it back on there)."""
    if not appinfo.PACKAGE:
        return False
    try:
        state, S = _task_state()
        return state in (S.DISABLED_BY_USER, S.DISABLED_BY_POLICY)
    except Exception:
        return False


# ---------------------------------------------------------------- Run key
def command():
    prog, args = appinfo.launch_command("--autostart")
    return " ".join(f'"{a}"' for a in [prog, *args])


def is_enabled():
    if appinfo.PACKAGE:
        try:
            state, S = _task_state()
            return state in (S.ENABLED, S.ENABLED_BY_POLICY)
        except Exception:
            return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, VALUE)
            return True
    except OSError:
        return False


def set_enabled(on):
    if appinfo.PACKAGE:
        import asyncio
        task = _startup_task()
        if on:
            asyncio.run(_await(task.request_enable_async()))
        else:
            task.disable()
        return
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, VALUE, 0, winreg.REG_SZ, command())
        else:
            try:
                winreg.DeleteValue(k, VALUE)
            except FileNotFoundError:
                pass


async def _await(op):
    return await op


def old_task_exists():
    """The old admin-created logon task also starts PC Remote; it can only be removed as admin."""
    if appinfo.FROZEN:
        return False
    r = subprocess.run(["schtasks", "/query", "/tn", OLD_TASK], capture_output=True,
                       creationflags=0x08000000)
    return r.returncode == 0
