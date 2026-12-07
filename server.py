"""PC Remote: a tiny LAN web server to control volume, media and power from a phone,
and to send text (to the clipboard) and files (to a folder) from the phone to the PC.

Normally started by tray.py (tray icon with start/stop/QR). For a headless run:
    python server.py
Then open the URL printed / written to remote-url.txt on your phone.
"""

import base64
import ctypes
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import struct
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import comtypes
import qrcode
import qrcode.image.svg
from comtypes import CLSCTX_ALL
from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

import i18n
from i18n import _ as _pc, _n as _pc_n   # the PC's language (notifications, /qr)

import appinfo                    # where the code is (HERE) and where our own files go (DATA)
HERE = appinfo.HERE
DATA = appinfo.DATA
CONFIG_PATH = DATA / "config.json"
PAGE_PATH = HERE / "index.html"
LOG_DIR = DATA / "logs"           # one file per run of PC Remote; the newest LOG_KEEP are kept
LOG_PATH = LOG_DIR / time.strftime("pc-remote %Y-%m-%d %H-%M-%S.log")
LOG_KEEP = 30
LOG_MAX_BYTES = 5_000_000         # a run stops logging past this, with a note saying so

# ---------------------------------------------------------------- config

DEFAULTS = {
    "port": 8765,
    "shutdown_delay_seconds": 10,
    "upload_dir": str(Path.home() / "Downloads" / "PC Remote"),
    "max_upload_mb": 2048,
    "idle_stop_minutes": 30,      # 0 = never stop automatically
    "transfer_network_id": "",    # "" = transfers allowed on any network
    "transfer_network_name": "",
    "devices": {},                # approved / blocked phones and what each may do
    "allow_public_networks": False,   # off: pause the server on public Wi-Fi
    "language": "",               # "" = the Windows display language
    "ask_before_receiving": True, # files from a phone wait until they're accepted on the PC
}


def load_config():
    cfg = {}
    if CONFIG_PATH.exists():
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    changed = False
    if cfg.pop("mouse_control", None) is not None:   # replaced by per-device permissions
        changed = True
    old = {k: d for k, d in cfg.get("devices", {}).items() if "key" not in d}
    if old:   # approvals from before signed requests: their keys were sent in the clear
        cfg["devices"] = {k: d for k, d in cfg["devices"].items() if "key" in d}
        changed = True
    if "token" not in cfg:
        cfg["token"] = secrets.token_urlsafe(12)
        changed = True
    for key, value in DEFAULTS.items():
        if key not in cfg:
            cfg[key] = value
            changed = True
    if changed:
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return cfg


CONFIG = load_config()
_config_lock = threading.Lock()


def save_config(**changes):
    with _config_lock:
        CONFIG.update(changes)
        CONFIG_PATH.write_text(json.dumps(CONFIG, indent=2), encoding="utf-8")


def scrub_old_logs():
    """Remove the token from logs written before it was redacted."""
    for p in [*LOG_DIR.glob("*.log"), HERE / "server.log", HERE / "server.log.old"]:
        try:
            text = p.read_text(encoding="utf-8")
            if CONFIG["token"] in text:
                p.write_text(text.replace(CONFIG["token"], "***"), encoding="utf-8")
        except OSError:
            pass

# ---------------------------------------------------------------- activity (for idle stop)

_last_activity = time.monotonic()


def touch():
    """Something was transferred or the phone did something."""
    global _last_activity
    _last_activity = time.monotonic()


def idle_seconds():
    return time.monotonic() - _last_activity


def upload_dir():
    return Path(os.path.expandvars(os.path.expanduser(CONFIG["upload_dir"])))


# The tray app sets this to show Windows notifications (e.g. "Text copied").
on_event = None


def notify(msg):
    if on_event:
        try:
            on_event(msg)
        except Exception:
            pass


# ---------------------------------------------------------------- devices and permissions
# Pairing: the phone link carries a secret after "#" (browsers never send that part), so it
# goes from the PC screen to the phone only through the QR code. The phone makes its own
# random device key and sends it once, encrypted and authenticated with the link secret
# (POST /api/pair). The PC then approves the device and chooses what it may do.
#
# After that every request is signed: X-Sig = HMAC-SHA256(device key, "METHOD\npath\nctr\n" + body).
# The counter is the time in ms ×1000; each one is accepted once and only within a minute of
# the PC's clock, so a request seen on the Wi-Fi can't be replayed or changed. Neither the
# device key nor the link secret travels in the clear. (The page and its data themselves are
# still plain http: this stops listening and replay, not someone who rewrites the traffic.)
#
# The device id (16 hex characters) is HMAC(device key, "id"): the phone and the PC each
# work it out on their own, so matching ids on both screens prove the request is this phone's.
PERMS = {                      # permission -> label shown on the PC
    "media": "Volume and media",
    "mouse": "Mouse (touchpad)",
    "transfer": "Send files and text",
    "power": "Sleep and shut down",
    "manage": "See other devices, block them, turn PC Remote off",
}
PERM_DENIED = {                # shown on the phone, translated there
    "media": "This device isn't allowed to change the volume or media. Change it on the PC: PC Remote > Devices.",
    "mouse": "This device isn't allowed to use the touchpad. Change it on the PC: PC Remote > Devices.",
    "transfer": "This device isn't allowed to send files or text. Change it on the PC: PC Remote > Devices.",
    "power": "This device isn't allowed to put the PC to sleep or shut it down. Change it on the PC: PC Remote > Devices.",
    "manage": "This device isn't allowed to manage devices. Change it on the PC: PC Remote > Devices.",
}


def say(template, **args):
    """A message for the phone: English text, plus the template and values so the phone
    can show it in its own language (lang/phone.json)."""
    return {"error": template.format(**args), "msg": template, "args": args}
DEFAULT_PERMS = ["media"]
ACTIVE_SECONDS = 12            # the page polls every 3 s, the touchpad pings every 5 s
MAX_PENDING = 5                # unanswered requests kept at once (stops prompt spam)

_dev_lock = threading.RLock()
_pending = {}                  # id -> {"key", "kind", "ip", "since", "last"}
_seen = {}                     # id -> {"ip", "kind", "last"}   devices with the page open
on_devices_changed = None      # the tray app refreshes its Devices page / banner


def device_kind(ua):
    ua = ua or ""
    for needle, name in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"),
                         ("Macintosh", "Mac"), ("Windows", "Windows PC"), ("Linux", "Linux")):
        if needle in ua:
            return name
    return "Browser"


def _changed():
    if on_devices_changed:
        try:
            on_devices_changed()
        except Exception:
            pass


def _save_devices():
    save_config(devices=CONFIG["devices"])


WINDOW_MS = 60_000             # a signed request must be this fresh
_replay = {}                   # id -> {counter: ms}   counters already used
START_MS = int(time.time() * 1000)


def _b64d(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _mac(key, *parts):
    h = hmac.new(key, digestmod=hashlib.sha256)
    for p in parts:
        h.update(p if isinstance(p, bytes) else str(p).encode())
    return h.digest()


def device_id_for(key):
    return _mac(key, "id").hex()[:16]


def pair(body, ip, ua):
    """A phone hands over its device key, encrypted with the link secret. -> (http status, json)"""
    try:
        did, nonce, enc, mac = (str(body[k]) for k in ("id", "nonce", "enc", "mac"))
    except (KeyError, TypeError):
        return 400, {"error": "bad pairing request"}
    tok = CONFIG["token"].encode()
    if not hmac.compare_digest(_mac(tok, f"pair-mac\n{did}\n{nonce}\n{enc}").hex(), mac):
        return 401, {"state": "badlink",
                     **say("This phone link is out of date. Scan the QR code on the PC again.")}
    try:
        sealed = _b64d(enc)
    except ValueError:
        sealed = b""
    if len(sealed) != 32:
        return 400, {"error": "bad pairing request"}
    pad = _mac(tok, f"pair-key\n{nonce}\n{did}")
    key = bytes(a ^ b for a, b in zip(sealed, pad))
    if device_id_for(key) != did:
        return 400, {"error": "bad pairing request"}
    kind = device_kind(ua)
    now = time.monotonic()
    with _dev_lock:
        rec = CONFIG["devices"].get(did)
        if rec:
            return 200, {"state": rec["state"]}
        for k in [k for k, p in _pending.items() if now - p["last"] > 120]:
            del _pending[k]                          # that page was closed long ago
        if did in _pending:
            _pending[did].update(last=now, ip=ip)
            return 200, {"state": "pending"}
        if len(_pending) >= MAX_PENDING:
            return 429, {"state": "pending", **say("Too many devices are waiting. Try again soon.")}
        _pending[did] = {"key": key, "kind": kind, "ip": ip, "since": time.time(), "last": now}
    log(f"{ip}  new device asks for access ({kind}, id {did})")
    notify(_pc("{kind} at {ip} wants to use PC Remote. Click to choose what it may do.", kind=_pc(kind), ip=ip))
    _changed()
    return 200, {"state": "pending"}


def verify(did, ctr, sig, message, ip):
    """Check a signed request. message = everything after the counter (body etc).
    -> (state, record). state: unpaired | badsig | stale | pending | blocked | approved."""
    did, sig = str(did or ""), str(sig or "")
    with _dev_lock:
        rec = CONFIG["devices"].get(did)
        p = _pending.get(did)
        key = _b64d(rec["key"]) if rec else (p["key"] if p else None)
    if key is None:
        return "unpaired", None
    try:
        c = int(ctr)
    except (TypeError, ValueError):
        return "badsig", None
    if not hmac.compare_digest(_mac(key, *message[:1], f"{c}\n", *message[1:]).hex(), sig):
        return "badsig", None
    now_ms = time.time() * 1000
    ts = c // 1000
    if abs(ts - now_ms) > WINDOW_MS or ts < START_MS:
        return "stale", None                         # too old, too new, or from before a restart
    with _dev_lock:
        used = _replay.setdefault(did, {})
        for k in [k for k, t in used.items() if now_ms - t > 2 * WINDOW_MS]:
            del used[k]
        if c in used:
            return "stale", None                     # replayed
        used[c] = now_ms
        if not rec:
            p["last"], p["ip"] = time.monotonic(), ip
            return "pending", None
        if rec["state"] == "approved":
            _mark_seen(did, ip, rec["name"], time.monotonic())
            if rec.get("last_ip") != ip:
                rec["last_ip"] = ip
                _save_devices()
        return rec["state"], rec

def _mark_seen(did, ip, name, now):
    """Called with _dev_lock held. Warns once when a device joins while another is on."""
    prev = _seen.get(did)
    new = prev is None or now - prev["last"] > ACTIVE_SECONDS
    _seen[did] = {"ip": ip, "name": name, "last": now}
    if new:
        others = [d for k, d in _seen.items() if k != did and now - d["last"] <= ACTIVE_SECONDS]
        log(f"{ip}  opened the page ({name})")
        if others:
            notify(_pc_n("PC Remote is open on {n} device. Just joined: {name} at {ip}",
                         "PC Remote is open on {n} devices. Just joined: {name} at {ip}",
                         len(others) + 1, name=name, ip=ip))


def is_online(did):
    d = _seen.get(did)
    return bool(d) and time.monotonic() - d["last"] <= ACTIVE_SECONDS


def device_allows(did, perm):
    with _dev_lock:
        rec = CONFIG["devices"].get(did)
        return bool(rec) and rec["state"] == "approved" and perm in rec["perms"]


def active_devices(you=None):
    """Approved devices with the page open now (for the phone's device list and the flyout)."""
    with _dev_lock:
        out = []
        for did, d in sorted(_seen.items(), key=lambda kv: kv[1]["name"].lower()):
            rec = CONFIG["devices"].get(did)
            if is_online(did) and rec and rec["state"] == "approved":
                out.append({"id": did, "name": rec["name"], "ip": d["ip"], "you": did == you})
        return out


def device_list():
    """Everything the tray's Devices page shows: waiting, approved and blocked."""
    with _dev_lock:
        now = time.monotonic()
        pending = [{"id": k, "name": p["kind"], "kind": p["kind"], "ip": p["ip"], "state": "pending",
                    "perms": list(DEFAULT_PERMS), "online": now - p["last"] <= ACTIVE_SECONDS}
                   for k, p in sorted(_pending.items(), key=lambda kv: kv[1]["since"])]
        known = [{"id": k, **{f: r.get(f) for f in ("name", "kind", "state", "perms", "last_ip", "added")},
                  "ip": (_seen.get(k) or {}).get("ip") or r.get("last_ip", ""), "online": is_online(k)}
                 for k, r in CONFIG["devices"].items()]
        known.sort(key=lambda d: (d["state"] != "approved", d["name"].lower()))
        return pending + known


def pending_count():
    with _dev_lock:
        now = time.monotonic()
        return sum(1 for p in _pending.values() if now - p["last"] <= 120)


def approve_device(did, name, perms, blocked=False):
    """Answer a waiting device: approve it with these permissions, or block (deny) it."""
    with _dev_lock:
        p = _pending.pop(did, None)
        if not p:
            return False
        CONFIG["devices"][did] = {
            "key": base64.urlsafe_b64encode(p["key"]).decode(), "name": (name or p["kind"]).strip()[:40], "kind": p["kind"],
            "state": "blocked" if blocked else "approved",
            "perms": [x for x in perms if x in PERMS], "added": time.strftime("%Y-%m-%d %H:%M"),
            "last_ip": p["ip"]}
        _save_devices()
    log(f"device {did} ({name}) {'blocked' if blocked else 'approved: ' + ', '.join(perms) or 'nothing'}")
    _changed()
    return True


def update_device(did, name=None, perms=None, state=None):
    with _dev_lock:
        rec = CONFIG["devices"].get(did)
        if not rec:
            return False
        if name is not None and name.strip():
            rec["name"] = name.strip()[:40]
        if perms is not None:
            rec["perms"] = [x for x in perms if x in PERMS]
        if state in ("approved", "blocked"):
            rec["state"] = state
        _save_devices()
        lost_mouse = rec["state"] != "approved" or "mouse" not in rec["perms"]
    if lost_mouse:
        close_websockets(did)        # an open touchpad stops at once
    log(f"device {did} ({rec['name']}): {rec['state']}, {', '.join(rec['perms']) or 'no permissions'}")
    _changed()
    return True


def remove_device(did):
    """Forget a device (approved, blocked or waiting). If it comes back it has to ask again."""
    with _dev_lock:
        rec = CONFIG["devices"].pop(did, None)
        _pending.pop(did, None)
        _seen.pop(did, None)
        if rec:
            _save_devices()
    close_websockets(did)
    log(f"device {did} removed")
    _changed()

ACTION_PERMS = {
    "volume": "media", "volume/up": "media", "volume/down": "media", "mute": "media",
    "playpause": "media", "next": "media", "prev": "media", "stop": "media",
    "clipboard": "transfer", "upload": "transfer", "offer": "transfer", "offer/status": "transfer",
    "sleep": "power", "shutdown": "power", "shutdown/cancel": "power",
    "server/stop": "manage", "device/block": "manage",
}

# Turning the server off from the phone. The tray app replaces this hook so it can
# update its icon; on its own (python server.py) the server just stops.
on_remote_stop = None
_current_server = None


def remote_stop(ip, kind):
    log(f"{ip}  turned the server off from the phone ({kind})")
    if on_remote_stop:
        on_remote_stop(f"{kind} at {ip}")
    elif _current_server:
        _current_server.stop()

# ---------------------------------------------------------------- logging
# pythonw has no console, so keep a small log file instead.

_log_lock = threading.Lock()


_old_tokens = []   # replaced links: a phone still using one must not leak it into the log


def redact(text):
    """Never write the secret token to disk."""
    for tok in [CONFIG.get("token"), *_old_tokens]:
        if tok:
            text = text.replace(tok, "***")
    return re.sub(r"([?&]d=)[^&\s\"]+", r"\1***", text)   # device keys too


def new_token():
    """Make a new phone link. The old link (and every QR code of it) stops working at once."""
    _old_tokens.append(CONFIG["token"])
    save_config(token=secrets.token_urlsafe(12))
    close_websockets()      # approved devices stay approved; they just need the new link
    if _current_server and _current_server.running:
        (DATA / "remote-url.txt").write_text(remote_url() + "\n", encoding="utf-8")
    log("made a new phone link; the old one no longer works")


def log(msg):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {redact(str(msg))}"
    with _log_lock:
        if sys.stdout:
            try:
                print(line, flush=True)
            except Exception:
                pass
        try:
            if not LOG_PATH.exists():
                _start_log_file()
            size = LOG_PATH.stat().st_size
            if size < LOG_MAX_BYTES:
                with LOG_PATH.open("a", encoding="utf-8") as f:
                    f.write(line + "\n" if size + len(line) < LOG_MAX_BYTES else
                            "... log full: the rest of this run isn't logged\n")
        except Exception:
            pass


def _start_log_file():
    """First line of a run: make the folder, move the old single log in, drop the oldest runs."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    for old, new in ((HERE / "server.log.old", "pc-remote (older).log"),
                     (HERE / "server.log", "pc-remote (before logs folder).log")):
        if old.exists() and not (LOG_DIR / new).exists():
            old.replace(LOG_DIR / new)
    LOG_PATH.touch()
    runs = sorted(LOG_DIR.glob("pc-remote *.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    for p in runs[LOG_KEEP:]:
        try:
            p.unlink()
        except OSError:
            pass

# ---------------------------------------------------------------- media keys

VK = {
    "playpause": 0xB3,
    "next": 0xB0,
    "prev": 0xB1,
    "stop": 0xB2,
}
KEYEVENTF_EXTENDEDKEY = 0x1
KEYEVENTF_KEYUP = 0x2


def press_key(vk):
    user32 = ctypes.windll.user32
    user32.keybd_event(vk, 0, KEYEVENTF_EXTENDEDKEY, 0)
    user32.keybd_event(vk, 0, KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP, 0)

# ---------------------------------------------------------------- mouse (touchpad page)

class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long), ("mouseData", ctypes.c_ulong),
                ("dwFlags", ctypes.c_ulong), ("time", ctypes.c_ulong), ("dwExtraInfo", ctypes.c_size_t)]


class _INPUT(ctypes.Structure):
    # MOUSEINPUT is the largest member of the INPUT union on 64-bit, so this has the right size
    _fields_ = [("type", ctypes.c_ulong), ("mi", _MOUSEINPUT)]


MOUSEEVENTF = {"move": 0x1, "ldown": 0x2, "lup": 0x4, "rdown": 0x8, "rup": 0x10,
               "mdown": 0x20, "mup": 0x40, "wheel": 0x800, "hwheel": 0x1000, "absolute": 0x8000}
_BUTTONS = {"l": ("ldown", "lup"), "r": ("rdown", "rup"), "m": ("mdown", "mup")}


def _send_mouse(flags, dx=0, dy=0, data=0):
    inp = _INPUT(0, _MOUSEINPUT(int(dx), int(dy), ctypes.c_ulong(int(data) & 0xFFFFFFFF).value,
                                flags, 0, 0))
    ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(inp))


def mouse_move_rel(dx, dy):
    _send_mouse(MOUSEEVENTF["move"], dx, dy)


def mouse_move_abs(x, y):
    """x, y from 0 to 1 across the main screen."""
    x = min(max(float(x), 0.0), 1.0)
    y = min(max(float(y), 0.0), 1.0)
    _send_mouse(MOUSEEVENTF["move"] | MOUSEEVENTF["absolute"], round(x * 65535), round(y * 65535))


def mouse_button(button, down):
    flag = _BUTTONS[button][0 if down else 1]
    _send_mouse(MOUSEEVENTF[flag])


def mouse_scroll(dx, dy):
    """Wheel units: 120 = one notch. Positive dy scrolls up, positive dx scrolls right."""
    if dy:
        _send_mouse(MOUSEEVENTF["wheel"], data=int(dy))
    if dx:
        _send_mouse(MOUSEEVENTF["hwheel"], data=int(dx))


def screen_size():
    """Main screen size in pixels (used for the 16:10-style area on the phone)."""
    user32 = ctypes.windll.user32
    try:
        user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))  # per-monitor v2, this thread only
    except Exception:
        pass
    return user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)


def mouse_allowed():
    allowed, _ = transfers_allowed()
    if not allowed:
        name = CONFIG.get("transfer_network_name") or "your home network"
        return False, say("Mouse control only works on {name}.", name=name)
    return True, None

# ---------------------------------------------------------------- volume
# Requests are handled on many threads, but COM audio objects are happiest on one:
# every audio call runs on this single worker thread.

_audio = ThreadPoolExecutor(max_workers=1, thread_name_prefix="audio",
                            initializer=comtypes.CoInitialize)


def on_audio_thread(fn):
    def wrapper(*args, **kwargs):
        return _audio.submit(fn, *args, **kwargs).result(timeout=10)
    return wrapper


def _endpoint():
    """Endpoint volume of the *current* default output device (re-read each time,
    so switching to headphones etc. just works)."""
    speakers = AudioUtilities.GetSpeakers()
    ev = getattr(speakers, "EndpointVolume", None)  # newer pycaw
    if ev is not None:
        return ev
    iface = speakers.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
    return iface.QueryInterface(IAudioEndpointVolume)


def _status():
    ev = _endpoint()
    return {
        "volume": round(ev.GetMasterVolumeLevelScalar() * 100),
        "muted": bool(ev.GetMute()),
    }


def _set_volume(pct):
    pct = max(0, min(100, int(pct)))
    ev = _endpoint()
    ev.SetMasterVolumeLevelScalar(pct / 100.0, None)
    if pct > 0 and ev.GetMute():
        ev.SetMute(0, None)


def _change_volume(delta):
    _set_volume(_status()["volume"] + int(delta))


def _toggle_mute():
    ev = _endpoint()
    ev.SetMute(0 if ev.GetMute() else 1, None)


get_status = on_audio_thread(_status)
set_volume = on_audio_thread(_set_volume)
change_volume = on_audio_thread(_change_volume)
toggle_mute = on_audio_thread(_toggle_mute)

# ---------------------------------------------------------------- network lock
# Windows identifies each network (Wi-Fi or wired) with a GUID based on its gateway,
# so a different Wi-Fi with the same name doesn't count as the same network.

_nlm = None
_net_cache = {"at": -1e9, "nets": []}


def _connected_networks():
    global _nlm
    import comtypes.client
    if _nlm is None:
        _nlm = comtypes.client.CreateObject("{DCB00C01-570F-4A9B-8D69-199FDBA5723B}")  # NetworkListManager
    nets = []
    for n in _nlm.GetNetworks(1):  # NLM_ENUM_NETWORK_CONNECTED
        nets.append({"id": str(n.GetNetworkId()), "name": n.GetName()})
    return nets


_connected_networks_com = on_audio_thread(_connected_networks)


def connected_networks(max_age=5.0):
    """[{'id': '{GUID}', 'name': 'HomeWiFi'}, ...] for the networks this PC is on now."""
    if time.monotonic() - _net_cache["at"] > max_age:
        try:
            _net_cache["nets"] = _connected_networks_com()
        except Exception as e:
            log(f"could not read networks: {e!r}")
            _net_cache["nets"] = []
        _net_cache["at"] = time.monotonic()
    return _net_cache["nets"]


def transfers_allowed():
    """(allowed, reason). Transfers = files and text, both directions."""
    want = CONFIG.get("transfer_network_id")
    if not want:
        return True, ""
    if any(n["id"].lower() == want.lower() for n in connected_networks()):
        return True, ""
    name = CONFIG.get("transfer_network_name") or "your home network"
    return False, say("File and text transfers are only allowed on {name}.", name=name)


# ---------------------------------------------------------------- public network pause
# Windows marks each network Public, Private or Domain. On a public one (café, hotel,
# airport) the tray app pauses the server unless "Allow on public networks" is on.
# What counts is the network of the adapter the phone would reach the PC through:
# the one carrying lan_ip(), so a public virtual adapter (VPN, Hyper-V) doesn't matter.

CATEGORIES = {0: "public", 1: "private", 2: "domain"}
_iphlp = ctypes.WinDLL("iphlpapi")
_lan_net_cache = {"at": -1e9, "net": None}


def _lan_if_index():
    idx = wintypes.DWORD()
    dest = struct.unpack("<I", socket.inet_aton("192.168.0.1"))[0]   # same route as lan_ip()
    return idx.value if _iphlp.GetBestInterface(dest, ctypes.byref(idx)) == 0 else None


def _lan_network():
    global _nlm
    import comtypes.client
    if _nlm is None:
        _nlm = comtypes.client.CreateObject("{DCB00C01-570F-4A9B-8D69-199FDBA5723B}")
    import comtypes.gen.NETWORKLIST as NL
    want = _lan_if_index()
    if want is None:
        return None
    for c in _nlm.GetNetworkConnections():
        c = c.QueryInterface(NL.INetworkConnection)
        luid, idx = ctypes.c_uint64(), ctypes.c_ulong()
        guid = c.GetAdapterId()
        if (_iphlp.ConvertInterfaceGuidToLuid(ctypes.byref(guid), ctypes.byref(luid)) == 0 and
                _iphlp.ConvertInterfaceLuidToIndex(ctypes.byref(luid), ctypes.byref(idx)) == 0 and
                idx.value == want):
            n = c.GetNetwork()
            return {"name": n.GetName(), "category": CATEGORIES.get(n.GetCategory(), "public")}
    return None


_lan_network_com = on_audio_thread(_lan_network)


def lan_network(max_age=3.0):
    """{'name': 'HomeWiFi', 'category': 'private'} for the network phones reach this PC on,
    or None when offline / unknown."""
    if time.monotonic() - _lan_net_cache["at"] > max_age:
        try:
            _lan_net_cache["net"] = _lan_network_com()
        except Exception as e:
            log(f"could not read the network type: {e!r}")
            _lan_net_cache["net"] = None
        _lan_net_cache["at"] = time.monotonic()
    return _lan_net_cache["net"]


def public_pause_reason():
    """The public network's name when the server must not run here, or "" when it may."""
    if CONFIG.get("allow_public_networks"):
        return ""
    net = lan_network()
    if net and net["category"] == "public":
        return net["name"] or "?"
    return ""

# ---------------------------------------------------------------- clipboard

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_u32 = ctypes.WinDLL("user32", use_last_error=True)
_k32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
_k32.GlobalAlloc.restype = wintypes.HGLOBAL
_k32.GlobalLock.argtypes = [wintypes.HGLOBAL]
_k32.GlobalLock.restype = ctypes.c_void_p
_k32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
_k32.GlobalFree.argtypes = [wintypes.HGLOBAL]
_u32.OpenClipboard.argtypes = [wintypes.HWND]
_u32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
_u32.SetClipboardData.restype = wintypes.HANDLE
CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
_clip_lock = threading.Lock()


def set_clipboard(text):
    text = text.replace("\r\n", "\n").replace("\n", "\r\n")  # Windows line endings
    data = text.encode("utf-16-le") + b"\x00\x00"
    with _clip_lock:
        for _ in range(20):  # another app may hold the clipboard for a moment
            if _u32.OpenClipboard(None):
                break
            time.sleep(0.05)
        else:
            raise RuntimeError("the clipboard is busy")
        try:
            _u32.EmptyClipboard()
            h = _k32.GlobalAlloc(GMEM_MOVEABLE, len(data))
            if not h:
                raise MemoryError("GlobalAlloc failed")
            ctypes.memmove(_k32.GlobalLock(h), data, len(data))
            _k32.GlobalUnlock(h)
            if not _u32.SetClipboardData(CF_UNICODETEXT, h):
                _k32.GlobalFree(h)
                raise RuntimeError("SetClipboardData failed")
        finally:
            _u32.CloseClipboard()

# ---------------------------------------------------------------- uploads

_name_lock = threading.Lock()
RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def safe_filename(name):
    name = Path(name.replace("\\", "/")).name                 # no folders
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    stem = Path(name).stem
    if not name or stem.upper() in RESERVED:
        name = f"upload-{time.strftime('%Y%m%d-%H%M%S')}{Path(name).suffix}"
    return name[:150]


def reserve_path(folder, name):
    """Pick a name that doesn't exist yet ('photo (1).jpg' ...) and claim it."""
    stem, suffix = Path(name).stem, Path(name).suffix
    with _name_lock:
        for i in range(0, 10_000):
            candidate = folder / (name if i == 0 else f"{stem} ({i}){suffix}")
            try:
                candidate.open("xb").close()  # create exclusively = claimed
                return candidate
            except FileExistsError:
                continue
    raise RuntimeError("could not find a free file name")

# ---------------------------------------------------------------- PC -> phone text
# The phone page polls /api/status; when pc_text_id changes it fetches the text.

_pc_text = {"id": 0, "text": "", "time": 0.0}
_pc_text_lock = threading.Lock()
on_pc_text_seen = None  # the tray app sets this to show "Delivered" in the flyout


def send_to_phone(text):
    touch()
    with _pc_text_lock:
        _pc_text["id"] += 1
        _pc_text["text"] = text
        _pc_text["time"] = time.time()
        log(f"text for phone queued ({len(text)} chars)")
        return _pc_text["id"]


def pc_text_id():
    if not transfers_allowed()[0]:
        return 0
    with _pc_text_lock:
        return _pc_text["id"] if _pc_text["text"] else 0


def take_pc_text():
    if not transfers_allowed()[0]:
        return {"id": 0, "text": "", "time": 0.0}
    touch()
    with _pc_text_lock:
        msg = dict(_pc_text)
    if msg["text"] and on_pc_text_seen:
        try:
            on_pc_text_seen(msg["id"])
        except Exception:
            pass
    return msg

# ---------------------------------------------------------------- phone -> PC: asking first
# Before a phone sends files it lists them (names and sizes) in an "offer". Unless the user
# turned asking off, the PC shows the offer and nothing is written until it is accepted.
# The phone then uploads exactly those files, each tied to the offer by its signature.

OFFER_WAIT = 120               # seconds an offer waits for an answer on the PC
OFFER_USE = 30 * 60            # seconds an accepted offer may be used to upload
MAX_OFFERS = 10                # unanswered offers kept at once
MAX_OFFER_FILES = 500

_offers = {}
_offers_lock = threading.Lock()
on_offers_changed = None       # the tray app shows the waiting offers


def _offers_changed():
    if on_offers_changed:
        try:
            on_offers_changed()
        except Exception:
            pass


def _expire_offers(now=None):
    now = now or time.time()
    for o in list(_offers.values()):
        if o["state"] == "pending" and now - o["time"] > OFFER_WAIT:
            o["state"] = "expired"
            log(f"offer {o['id']} from {o['name']}: no answer, expired")
        if now - o["time"] > OFFER_USE + OFFER_WAIT:
            _offers.pop(o["id"], None)


def make_offer(did, name, files):
    """files: [{"name", "size"}]. -> (http status, reply)."""
    clean = []
    limit = int(CONFIG["max_upload_mb"]) * 1024 * 1024
    for f in files[:MAX_OFFER_FILES]:
        try:
            size = int(f.get("size", -1))
        except (TypeError, ValueError, AttributeError):
            return 400, {"error": "bad file list"}
        fname = safe_filename(str(f.get("name") or "upload"))
        if size < 0:
            return 400, {"error": "bad file list"}
        if size > limit:
            return 413, say("The file is larger than {mb} MB.", mb=CONFIG['max_upload_mb'])
        clean.append({"name": fname, "size": size, "sent": False})
    if not clean:
        return 400, {"error": "no files"}
    ask = bool(CONFIG.get("ask_before_receiving", True))
    with _offers_lock:
        _expire_offers()
        # one waiting offer per device: a new one replaces it
        for o in _offers.values():
            if o["did"] == did and o["state"] == "pending":
                o["state"] = "replaced"
        if ask and sum(o["state"] == "pending" for o in _offers.values()) >= MAX_OFFERS:
            return 429, say("Too many requests are waiting on the PC. Try again later.")
        oid = secrets.token_hex(8)
        _offers[oid] = {"id": oid, "did": did, "name": name, "files": clean, "time": time.time(),
                        "state": "pending" if ask else "accepted",
                        "total": sum(f["size"] for f in clean)}
    log(f"offer {oid} from {name}: {len(clean)} file(s), {sum(f['size'] for f in clean):,} bytes"
        + ("" if ask else " (accepted: asking is off)"))
    if ask:
        notify(_pc_n("{name} wants to send you {n} file. Click to review.",
                     "{name} wants to send you {n} files. Click to review.", len(clean), name=name))
        _offers_changed()
    return 200, {"offer": oid, "state": _offers[oid]["state"]}


def offer_state(did, oid):
    with _offers_lock:
        _expire_offers()
        o = _offers.get(oid)
        if not o or o["did"] != did:
            return "gone"
        return o["state"]


def pending_offers():
    with _offers_lock:
        _expire_offers()
        return [dict(o, files=[dict(f) for f in o["files"]])
                for o in sorted(_offers.values(), key=lambda o: o["time"]) if o["state"] == "pending"]


def answer_offer(oid, accept):
    with _offers_lock:
        o = _offers.get(oid)
        if not o or o["state"] != "pending":
            return False
        o["state"] = "accepted" if accept else "declined"
        o["time"] = time.time()         # the upload window starts now
    log(f"offer {oid} from {o['name']}: {o['state']}")
    _offers_changed()
    return True


def claim_offer_file(did, oid, name, size):
    """An upload arrives: it must match a not-yet-sent file of an accepted offer."""
    with _offers_lock:
        _expire_offers()
        o = _offers.get(oid)
        if not o or o["did"] != did or o["state"] != "accepted":
            return False
        for f in o["files"]:
            if not f["sent"] and f["name"] == name and f["size"] == size:
                f["sent"] = True
                return True
    return False


# ---------------------------------------------------------------- PC -> phone files
# Files chosen, dropped or pasted on the PC wait in an outbox; the phone page sees a new
# pc_files_id in /api/status, lists them and downloads each (or all as one .zip).

OUTBOX_KEEP = 24 * 3600        # files stay offered this long
OUTBOX_MAX = 100
PASTE_DIR = DATA / "outbox"    # pasted images are saved here first

_outbox = []                   # {"id", "batch", "path", "name", "size", "time", "taken"}
_outbox_lock = threading.Lock()
_outbox_seq = 0
on_pc_file_taken = None        # the tray app shows "Downloaded on phone"


def _prune_outbox():
    now = time.time()
    _outbox[:] = [f for f in _outbox if now - f["time"] < OUTBOX_KEEP][-OUTBOX_MAX:]


def send_files_to_phone(paths):
    """-> batch id (0 if none of the paths is a readable file)."""
    global _outbox_seq
    touch()
    files = []
    for p in paths:
        p = Path(p)
        try:
            if p.is_file():
                files.append((p, p.stat().st_size))
        except OSError:
            pass
    if not files:
        return 0
    with _outbox_lock:
        _prune_outbox()
        batch = _outbox_seq + 1
        for p, size in files:
            _outbox_seq += 1
            _outbox.append({"id": _outbox_seq, "batch": batch, "path": p, "name": p.name,
                            "size": size, "time": time.time(), "taken": False})
        _outbox[:] = _outbox[-OUTBOX_MAX:]
    log(f"{len(files)} file(s) for phone queued ({sum(s for _, s in files):,} bytes)")
    return batch


def save_pasted_image(png_bytes):
    """A pasted picture becomes a file in PASTE_DIR (older ones are cleaned up)."""
    PASTE_DIR.mkdir(parents=True, exist_ok=True)
    now = time.time()
    for old in PASTE_DIR.glob("*.png"):
        try:
            if now - old.stat().st_mtime > OUTBOX_KEEP:
                old.unlink()
        except OSError:
            pass
    target = reserve_path(PASTE_DIR, time.strftime("Pasted image %Y-%m-%d %H-%M-%S.png"))
    target.write_bytes(png_bytes)
    return target


def pc_files_id():
    if not transfers_allowed()[0]:
        return 0
    with _outbox_lock:
        _prune_outbox()
        return _outbox[-1]["id"] if _outbox else 0


def pc_files():
    with _outbox_lock:
        _prune_outbox()
        return [{"id": f["id"], "batch": f["batch"], "name": f["name"], "size": f["size"],
                 "time": f["time"], "image": f["path"].suffix.lower() in IMAGE_TYPES}
                for f in _outbox]


def outbox_file(fid):
    with _outbox_lock:
        return next((dict(f) for f in _outbox if f["id"] == fid), None)


def batch_progress(batch):
    """-> (downloaded, total) for the tray's status line."""
    with _outbox_lock:
        items = [f for f in _outbox if f["batch"] == batch]
        return sum(f["taken"] for f in items), len(items)


def _mark_taken(fids):
    batches = set()
    with _outbox_lock:
        for f in _outbox:
            if f["id"] in fids and not f["taken"]:
                f["taken"] = True
                batches.add(f["batch"])
    for b in batches:
        if on_pc_file_taken:
            try:
                on_pc_file_taken(b)
            except Exception:
                pass


IMAGE_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif",
               ".webp": "image/webp", ".heic": "image/heic", ".bmp": "image/bmp"}


def _disposition(kind, name):
    ascii_name = re.sub(r'[^\x20-\x7e]|["\\]', "_", name)
    from urllib.parse import quote
    return f'{kind}; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(name)}'


class _ZipOut:
    """Write-only stream for zipfile: it goes straight to the phone, counting bytes."""
    def __init__(self, w):
        self.w, self.n = w, 0

    def write(self, b):
        self.w.write(b)
        self.n += len(b)
        return len(b)

    def tell(self):
        return self.n

    def flush(self):
        self.w.flush()


# ---------------------------------------------------------------- power

NO_WINDOW = 0x08000000


def run_quiet(args):
    subprocess.run(args, creationflags=NO_WINDOW, check=False)


def shutdown():
    delay = int(CONFIG.get("shutdown_delay_seconds", 10))
    run_quiet(["shutdown", "/s", "/t", str(delay)])
    return delay


def cancel_shutdown():
    run_quiet(["shutdown", "/a"])


def sleep_pc():
    # Suspend (sleep, not hibernate). Args: hibernate=False, force=True, disableWake=False
    ctypes.windll.powrprof.SetSuspendState(False, True, False)

# ---------------------------------------------------------------- websocket (touchpad)
# A minimal WebSocket (RFC 6455) on the same port, so the firewall rule and token cover it.
# The phone streams small JSON arrays: ["m",dx,dy] ["a",x,y] ["c","l"] ["d","l"] ["u","l"] ["s",dx,dy]

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_ws_sockets = {}               # socket -> device id
_ws_lock = threading.Lock()


def _ws_send(sock, obj):
    data = json.dumps(obj).encode()
    n = len(data)
    head = bytes([0x81, n]) if n < 126 else bytes([0x81, 126]) + n.to_bytes(2, "big")
    sock.sendall(head + data)


def _ws_recv(rfile):
    """Returns (opcode, payload) or (None, None) when the connection is gone."""
    head = rfile.read(2)
    if len(head) < 2:
        return None, None
    opcode, masked, n = head[0] & 0x0F, head[1] & 0x80, head[1] & 0x7F
    if n == 126:
        n = int.from_bytes(rfile.read(2), "big")
    elif n == 127:
        n = int.from_bytes(rfile.read(8), "big")
    if n > 65536:
        return None, None  # far bigger than any touchpad message
    mask = rfile.read(4) if masked else b"\0\0\0\0"
    payload = bytearray(rfile.read(n))
    for i in range(len(payload)):
        payload[i] ^= mask[i % 4]
    return opcode, bytes(payload)


def close_websockets(device_id=None):
    """Close open touchpad connections: all of them, or just one device's."""
    with _ws_lock:
        socks = [s for s, d in _ws_sockets.items() if device_id is None or d == device_id]
    for s in socks:
        try:
            s.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

# ---------------------------------------------------------------- http

MAX_JSON_BYTES = 2_000_000  # enough for a lot of clipboard text


class Handler(BaseHTTPRequestHandler):
    server_version = "PCRemote/1.1"

    def log_message(self, fmt, *args):
        log(f"{self.client_address[0]}  {fmt % args}")

    # -- helpers
    def send_body(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, code, obj):
        self.send_body(code, json.dumps(obj).encode(), "application/json")

    def gate(self, perm=None, message=None):
        """Check the request's signature and the device's permissions. Returns (id, record),
        or answers the request with the reason and returns None.
        message: what was signed after the counter, as [prefix, *rest]; by default
        "METHOD\npath\n" and the body (empty for GET)."""
        q = parse_qs(urlparse(self.path).query)
        h = lambda name, qs: self.headers.get(name) or q.get(qs, [""])[0]
        did = h("X-Device-Id", "id")
        if message is None:
            message = [f"{self.command}\n{urlparse(self.path).path}\n", getattr(self, "body", b"")]
        state, rec = verify(did, h("X-Ctr", "ctr"), h("X-Sig", "sig"), message, self.client_address[0])
        if state != "approved":
            reply = {
                "unpaired": (403, say("This device isn't paired yet.")),
                "badsig": (401, say("The request's signature didn't match.")),
                "stale": (401, say("The request was too old or already used.")),
                "pending": (403, say("Waiting for approval on the PC.")),
                "blocked": (403, say("This device is blocked on the PC.")),
            }[state]
            extra = {"now": int(time.time() * 1000)} if state == "stale" else {}
            if state == "badsig":
                log(f"{self.client_address[0]}  bad signature for device {did[:16]}")
            self.send_json(reply[0], {"state": state, **reply[1], **extra})
            return None
        if perm and perm not in rec["perms"]:
            self.send_json(403, {"state": "approved", **say(PERM_DENIED[perm])})
            return None
        return did, rec

    def read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_JSON_BYTES:
            self.send_json(413, {"error": "too large"})
            return None
        self.body = self.rfile.read(length) if length else b""
        return self.body
    def host_ok(self):
        """Only answer requests addressed to this PC by IP or as localhost. This blocks
        'DNS rebinding', where a web page uses its own domain name to reach the server."""
        host = (self.headers.get("Host") or "").strip().lower()
        if host.startswith("["):                       # [::1]:8765
            host = host[: host.find("]") + 1]
        else:
            host = host.rsplit(":", 1)[0]
        if host in ("127.0.0.1", "localhost", "[::1]", lan_ip()):
            return True
        self.send_json(421, {"error": "wrong host"})
        return False

    # -- routes
    def do_GET(self):
        self.body = b""          # a kept-alive connection must not reuse the last request's body
        if not self.host_ok():
            return
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self.send_body(200, PAGE_PATH.read_bytes(), "text/html; charset=utf-8")
        if path == "/touchpad":
            return self.send_body(200, (HERE / "touchpad.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/pcr.js":
            return self.send_body(200, (HERE / "pcr.js").read_bytes(), "text/javascript; charset=utf-8")
        if path == "/i18n.js":       # the phone's translations, filled in from lang/phone.json
            try:
                tables = (HERE / "lang" / "phone.json").read_text(encoding="utf-8")
            except OSError:
                tables = "{}"
            js = (HERE / "i18n.js").read_text(encoding="utf-8").replace("/*TABLES*/{}", tables, 1)
            return self.send_body(200, js.encode(), "text/javascript; charset=utf-8")
        if path == "/api/time":       # lets the phone line its counter up with the PC's clock
            return self.send_json(200, {"now": int(time.time() * 1000)})
        if path == "/ws":
            return self.handle_ws()
        if path == "/qr":
            # The QR holds the secret token, so only show it on the PC itself.
            if self.client_address[0] not in ("127.0.0.1", "::1"):
                return self.send_json(403, {"error": "open /qr on the PC itself"})
            return self.send_body(200, qr_page().encode(), "text/html; charset=utf-8")
        if path == "/api/status":
            g = self.gate()
            if not g:
                return
            did, rec = g
            perms = rec["perms"]
            out = {"state": "approved", "id": did, "name": rec["name"], "perms": perms}
            if "media" in perms:
                out.update(get_status())
            if "transfer" in perms:
                out["pc_text_id"] = pc_text_id()
                out["pc_files_id"] = pc_files_id()
            if "manage" in perms:
                out["devices"] = active_devices(did)
            return self.send_json(200, out)
        if path == "/api/pc-text":
            if self.gate("transfer"):
                self.send_json(200, take_pc_text())
            return
        if path == "/api/pc-files":
            if self.gate("transfer"):
                allowed, reason = transfers_allowed()
                self.send_json(200, {"files": pc_files()} if allowed else reason)
            return
        m = re.fullmatch(r"/api/pc-file/(\d+)", path)
        if m:
            return self.send_pc_file(int(m.group(1)))
        m = re.fullmatch(r"/api/pc-zip/([\d,]+)", path)
        if m:
            return self.send_pc_zip([int(x) for x in m.group(1).split(",") if x][:OUTBOX_MAX])
        self.send_json(404, {"error": "not found"})

    def do_POST(self):
        self.body = b""
        if not self.host_ok():
            return
        path = urlparse(self.path).path
        if not path.startswith("/api/"):
            return self.send_json(404, {"error": "not found"})
        action = path[len("/api/"):]
        if action == "pair":
            if self.read_body() is None:
                return
            try:
                status, reply = pair(json.loads(self.body or b"{}"), self.client_address[0],
                                     self.headers.get("User-Agent"))
            except ValueError:
                status, reply = 400, {"error": "bad json"}
            return self.send_json(status, reply)
        if action not in ACTION_PERMS:
            return self.send_json(404, {"error": "unknown action"})
        if action == "upload":
            # the file itself isn't signed (too big to hash in a phone's JavaScript); its offer,
            # name and size are, and someone who only listens can't change them on the way
            message = ["POST\n/api/upload\n",
                       f"{self.headers.get('X-Offer', '')}\n{self.headers.get('X-Filename', '')}\n"
                       f"{self.headers.get('Content-Length', '')}"]
        else:
            if self.read_body() is None:
                return
            message = None
        g = self.gate(ACTION_PERMS[action], message)
        if not g:
            return
        did, rec = g
        touch()  # the phone did something: resets the idle-stop timer

        if action == "server/stop":
            # Works off the transfer network too: it only ever closes things.
            self.send_json(200, {"ok": True})
            threading.Thread(target=remote_stop, name="remote-stop", daemon=True,
                             args=(self.client_address[0], rec["name"])).start()
            return
        if action in ("upload", "clipboard", "offer"):
            allowed, reason = transfers_allowed()
            if not allowed:
                log(f"refused {action}: not on the allowed network")
                return self.send_json(403, reason)
        if action == "upload":
            return self.handle_upload(did)

        data = {}
        if self.body:
            try:
                data = json.loads(self.body)
            except Exception:
                return self.send_json(400, {"error": "bad json"})

        try:
            extra = {}
            if action in VK:
                press_key(VK[action])
            elif action == "volume":
                set_volume(data["value"])
            elif action == "volume/up":
                change_volume(data.get("step", 5))
            elif action == "volume/down":
                change_volume(-int(data.get("step", 5)))
            elif action == "mute":
                toggle_mute()
            elif action == "offer":
                files = data.get("files")
                if not isinstance(files, list):
                    return self.send_json(400, {"error": "bad file list"})
                return self.send_json(*make_offer(did, rec["name"], files))
            elif action == "offer/status":
                return self.send_json(200, {"state": offer_state(did, str(data.get("offer", "")))})
            elif action == "clipboard":
                text = str(data.get("text", ""))
                if not text:
                    return self.send_json(400, {"error": "no text"})
                set_clipboard(text)
                log(f"action: clipboard ({len(text)} chars)")
                notify(_pc_n("Text copied to clipboard ({n} character)", "Text copied to clipboard ({n} characters)", len(text)))
                return self.send_json(200, {"ok": True, "chars": len(text)})
            elif action == "shutdown":
                extra["delay"] = shutdown()
            elif action == "shutdown/cancel":
                cancel_shutdown()
            elif action == "device/block":
                target = str(data.get("id", ""))
                if target == did:
                    return self.send_json(400, say("That's this device."))
                victim = CONFIG["devices"].get(target)
                if not victim or not update_device(target, state="blocked"):
                    return self.send_json(404, say("No such device."))
                notify(_pc("{a} blocked {b}. Unblock it in PC Remote > Devices.", a=rec['name'], b=victim['name']))
                return self.send_json(200, {"ok": True, "devices": active_devices(did)})
            elif action == "sleep":
                # respond first, then sleep, so the phone gets an answer
                self.send_json(200, {"ok": True})
                time.sleep(0.5)
                sleep_pc()
                return
            else:
                return self.send_json(404, {"error": "unknown action"})
            log(f"action: {action} {data or ''} ({rec['name']})")
            self.send_json(200, {"ok": True, **extra, **(get_status() if "media" in rec["perms"] else {})})
        except Exception as e:
            log(f"error in {action}: {e!r}")
            self.send_json(500, {"error": str(e)})

    def handle_ws(self):
        """Touchpad connection: authenticate, then turn messages into mouse input."""
        # A page on another site must not be able to open this connection.
        origin = self.headers.get("Origin", "")
        if origin and urlparse(origin).netloc.lower() != (self.headers.get("Host") or "").lower():
            return self.send_json(403, {"error": "wrong origin"})
        key = self.headers.get("Sec-WebSocket-Key")
        if self.headers.get("Upgrade", "").lower() != "websocket" or not key:
            return self.send_json(400, {"error": "websocket expected"})

        # Signed once, when the connection opens (browsers can't add headers to a WebSocket,
        # so id, ctr and sig come in the query). Someone who only listens can't inject
        # messages into an open connection, so the movements themselves aren't signed.
        q = parse_qs(urlparse(self.path).query)
        did = q.get("id", [""])[0]
        state, rec = verify(did, q.get("ctr", [""])[0], q.get("sig", [""])[0], ["WS\n/ws\n", ""],
                            self.client_address[0])
        if state in ("unpaired", "badsig", "stale"):
            return self.send_json(401, {"state": state})
        accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        self.wfile.flush()
        self.close_connection = True

        sock = self.connection
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)  # no batching delay
        with _ws_lock:
            _ws_sockets[sock] = did
        held = set()
        log(f"{self.client_address[0]}  touchpad connected")

        def check():
            if state != "approved":
                return False, (say("Waiting for approval on the PC. Open the PC Remote page first.")
                               if state == "pending" else say("This device is blocked on the PC."))
            if not device_allows(did, "mouse"):
                return False, say(PERM_DENIED["mouse"])
            return mouse_allowed()

        try:
            ok, reason = check()
            if not ok:
                _ws_send(sock, ["err", reason["msg"], reason["args"]])
                return
            _ws_send(sock, ["hello", *screen_size()])
            last_check = time.monotonic()
            while True:
                opcode, payload = _ws_recv(self.rfile)
                if opcode is None or opcode == 0x8:      # gone / close
                    break
                if opcode == 0x9:                        # ping -> pong
                    sock.sendall(bytes([0x8A, len(payload)]) + payload)
                    continue
                if opcode != 0x1:
                    continue
                now = time.monotonic()
                if now - last_check > 2:                 # permission taken away meanwhile?
                    last_check = now
                    ok, reason = check()
                    if not ok:
                        _ws_send(sock, ["err", reason["msg"], reason["args"]])
                        break
                touch()
                with _dev_lock:                          # keeps it "online" in device lists
                    _mark_seen(did, self.client_address[0], rec["name"], now)
                try:
                    msg = json.loads(payload)
                    kind = msg[0]
                    if kind == "m":
                        mouse_move_rel(msg[1], msg[2])
                    elif kind == "a":
                        mouse_move_abs(msg[1], msg[2])
                    elif kind == "s":
                        mouse_scroll(msg[1], msg[2])
                    elif kind in ("c", "d", "u") and msg[1] in _BUTTONS:
                        if kind in ("c", "d"):
                            mouse_button(msg[1], True)
                            held.add(msg[1])
                        if kind in ("c", "u"):
                            mouse_button(msg[1], False)
                            held.discard(msg[1])
                    elif kind == "p":
                        _ws_send(sock, ["p"])           # app-level ping, for the connection dot
                except (ValueError, TypeError, IndexError, KeyError):
                    continue
        except OSError:
            pass
        finally:
            for b in held:                               # never leave a button stuck down
                mouse_button(b, False)
            with _ws_lock:
                _ws_sockets.pop(sock, None)
            log(f"{self.client_address[0]}  touchpad disconnected")

    def handle_upload(self, did):
        """Raw file body; the original name comes URL-encoded in X-Filename, and the accepted
        offer it belongs to in X-Offer."""
        try:
            length = int(self.headers.get("Content-Length") or -1)
        except ValueError:
            length = -1
        if length < 0:
            return self.send_json(411, {"error": "Content-Length required"})
        if length > int(CONFIG["max_upload_mb"]) * 1024 * 1024:
            return self.send_json(413, say("The file is larger than {mb} MB.", mb=CONFIG['max_upload_mb']))

        name = safe_filename(unquote(self.headers.get("X-Filename", "")) or "upload")
        if not claim_offer_file(did, self.headers.get("X-Offer", ""), name, length):
            log(f"refused upload of {name}: not part of an accepted offer")
            return self.send_json(403, say("The PC didn't accept this file."))
        folder = upload_dir()
        folder.mkdir(parents=True, exist_ok=True)
        target = reserve_path(folder, name)
        part = target.with_name(target.name + ".part")
        remaining = length
        try:
            with part.open("wb") as f:
                while remaining > 0:
                    chunk = self.rfile.read(min(1024 * 1024, remaining))
                    if not chunk:
                        raise ConnectionError("upload interrupted")
                    f.write(chunk)
                    remaining -= len(chunk)
                    touch()  # a long upload counts as activity the whole time
            os.replace(part, target)
        except Exception as e:
            part.unlink(missing_ok=True)
            target.unlink(missing_ok=True)
            log(f"upload failed ({name}): {e!r}")
            try:
                return self.send_json(500, {"error": str(e)})
            except Exception:
                return  # phone already gone
        log(f"received file: {target} ({length:,} bytes)")
        notify(_pc("Received {name}", name=target.name))
        self.send_json(200, {"ok": True, "name": target.name, "bytes": length})

    def download_gate(self):
        """Downloads are plain links (signed in the query string), so the phone can save them."""
        if not self.gate("transfer"):
            return False
        allowed, reason = transfers_allowed()
        if not allowed:
            self.send_json(403, reason)
            return False
        touch()
        return True

    def send_pc_file(self, fid):
        if not self.download_gate():
            return
        f = outbox_file(fid)
        if not f:
            return self.send_json(404, say("This file is no longer offered by the PC."))
        inline = parse_qs(urlparse(self.path).query).get("view", [""])[0] == "1"
        try:
            fh = f["path"].open("rb")
        except OSError as e:
            log(f"cannot send {f['name']} to phone: {e!r}")
            return self.send_json(404, say("This file is no longer on the PC."))
        with fh:
            size = os.fstat(fh.fileno()).st_size
            self.send_response(200)
            ctype = IMAGE_TYPES.get(f["path"].suffix.lower(), "application/octet-stream") if inline \
                else "application/octet-stream"
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Disposition", _disposition("inline" if inline else "attachment", f["name"]))
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            sent = 0
            try:
                while chunk := fh.read(1024 * 1024):
                    self.wfile.write(chunk)
                    sent += len(chunk)
                    touch()
            except (ConnectionError, OSError):
                log(f"phone stopped downloading {f['name']} after {sent:,} bytes")
                return
        log(f"phone {'showed' if inline else 'downloaded'} {f['name']} ({sent:,} bytes)")
        _mark_taken({fid})          # a picture shown on the phone counts as delivered too

    def send_pc_zip(self, fids):
        import zipfile
        if not self.download_gate():
            return
        items = [f for f in (outbox_file(i) for i in fids) if f]
        if not items:
            return self.send_json(404, say("This file is no longer offered by the PC."))
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition",
                         _disposition("attachment", time.strftime("PC Remote %Y-%m-%d %H-%M.zip")))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()           # no length: HTTP/1.0, the end of the connection ends the file
        self.close_connection = True
        used = set()
        try:
            with zipfile.ZipFile(_ZipOut(self.wfile), "w", zipfile.ZIP_STORED, allowZip64=True) as z:
                for f in items:
                    name, i = f["name"], 1
                    while name.lower() in used:       # two files with the same name
                        name = f"{Path(f['name']).stem} ({i}){Path(f['name']).suffix}"
                        i += 1
                    used.add(name.lower())
                    try:
                        with f["path"].open("rb") as src, z.open(name, "w", force_zip64=True) as dst:
                            while chunk := src.read(1024 * 1024):
                                dst.write(chunk)
                                touch()
                    except OSError as e:
                        if isinstance(e, ConnectionError):
                            raise
                        log(f"zip for phone: skipped {f['name']}: {e!r}")
        except (ConnectionError, OSError) as e:
            log(f"phone stopped downloading the zip: {e!r}")
            return
        log(f"phone downloaded {len(items)} file(s) as a zip")
        _mark_taken({f["id"] for f in items})


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.168.0.1", 1))  # no packets are sent; just picks the LAN interface
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def remote_url():
    # Re-read the IP each time, so the QR stays right if the router hands out a new one.
    # The secret goes after "#": browsers never send that part, so it isn't on the Wi-Fi.
    return f"http://{lan_ip()}:{int(CONFIG['port'])}/#k={CONFIG['token']}"


def qr_page():
    url = remote_url()
    svg = qrcode.make(url, image_factory=qrcode.image.svg.SvgPathImage, border=2).to_string().decode()
    return f"""<!DOCTYPE html>
<html lang="{i18n.current()}"><head><meta charset="utf-8"><title>PC Remote – {_pc("scan with your phone")}</title>
<style>
  body {{ margin: 0; min-height: 100vh; display: flex; flex-direction: column; align-items: center;
    justify-content: center; gap: 18px; background: #111214; color: #f2f3f5;
    font: 16px/1.4 -apple-system, "Segoe UI", sans-serif; text-align: center; }}
  .qr {{ background: #fff; padding: 18px; border-radius: 18px; }}
  .qr svg {{ width: 340px; height: 340px; display: block; }}
  h1 {{ margin: 0; font-size: 24px; }}
  p {{ margin: 0; color: #8b8f98; max-width: 440px; }}
  code {{ color: #f2f3f5; word-break: break-all; }}
</style></head><body>
  <h1>{_pc("Scan with your phone camera")}</h1>
  <div class="qr">{svg}</div>
  <p>{_pc("Open the link in Safari, then Share → Add to Home Screen.")}</p>
  <p><code>{url}</code></p>
  <p>{_pc("Your phone must be on the same Wi-Fi as this PC.")}</p>
</body></html>"""


def port_free(port):
    """True if nothing else listens on this port (checked the same way the server binds it)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("0.0.0.0", int(port)))
        return True
    except OSError:
        return False
    finally:
        s.close()


def next_free_port(after=None):
    """The first free port of appinfo.PORTS, trying the ones after `after` first; None if all are taken."""
    ports = list(appinfo.PORTS)
    if after in ports:
        i = ports.index(after) + 1
        ports = ports[i:] + ports[:i - 1]
    return next((p for p in ports if p != after and port_free(p)), None)


class _Server(ThreadingHTTPServer):
    # On Windows SO_REUSEADDR lets a second copy bind the same port silently;
    # turn it off so a duplicate instance fails instead of shadowing the first.
    allow_reuse_address = False
    daemon_threads = True
    block_on_close = False  # don't let a slow upload hold up "Stop server"


class RemoteServer:
    """The HTTP server on a background thread, so it can be started and stopped
    (used by the tray app)."""

    def __init__(self):
        self.httpd = None
        self.thread = None

    @property
    def running(self):
        return self.thread is not None and self.thread.is_alive()

    def start(self):
        """Start listening. Raises OSError if the port is taken."""
        if self.running:
            return
        port = int(CONFIG["port"])
        url = remote_url()
        (DATA / "remote-url.txt").write_text(url + "\n", encoding="utf-8")
        try:
            self.httpd = _Server(("0.0.0.0", port), Handler)
        except OSError as e:
            log(f"cannot listen on port {port} (used by another app): {e}")
            raise
        self.thread = threading.Thread(target=self.httpd.serve_forever, name="http", daemon=True)
        self.thread.start()
        global _current_server, START_MS
        START_MS = int(time.time() * 1000)   # requests signed before this can't be replayed
        _current_server = self
        touch()  # the idle timer starts now
        log(f"PC Remote listening on {url}")

    def stop(self):
        if not self.running:
            return
        self.httpd.shutdown()
        self.httpd.server_close()
        close_websockets()  # open touchpad connections would otherwise outlive the server
        with _dev_lock:
            _seen.clear()
            _pending.clear()
        with _offers_lock:
            _offers.clear()     # no phone can upload now; a waiting request would only confuse
        _changed()
        _offers_changed()
        self.thread.join(timeout=5)
        self.thread = None
        log("PC Remote stopped")


def main():
    """Headless mode (no tray icon): python server.py"""
    srv = RemoteServer()
    paused = bool(public_pause_reason())
    if paused:
        log(f"paused: {public_pause_reason()}")
    else:
        try:
            srv.start()
        except OSError:
            sys.exit(1)
    try:
        while srv.running or paused:
            time.sleep(5)
            reason = public_pause_reason()   # same public-network pause as the tray app
            if reason and srv.running:
                srv.stop()
                paused = True
                log(f"paused: {reason}")
            elif not reason and paused:
                srv.start()
                paused = False
                log("resumed: no longer on a public network")
    except KeyboardInterrupt:
        srv.stop()


if __name__ == "__main__":
    main()
