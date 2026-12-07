"""PC Remote tray app: runs the server and shows a Windows 11-style flyout
(Fluent design, acrylic background) when the tray icon is clicked.

The flyout has: server on/off switch, the QR code for your phone, copy link,
and buttons for received files, logs, devices, settings and quit.

Run:  pythonw tray.py
"""

import ctypes
import io
import os
import subprocess
import sys
import time
from pathlib import Path

from PySide6.QtCore import QBuffer, QByteArray, QEvent, QIODevice, QObject, QProcess, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QGuiApplication, QIcon, QPainter, QPainterPath, QPixmap
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (QApplication, QFileDialog, QSizePolicy, QFrame, QHBoxLayout, QLabel, QStackedWidget,
                               QSystemTrayIcon, QVBoxLayout, QWidget)

import qrcode
from qfluentwidgets import (BodyLabel, CaptionLabel, CardWidget, CheckBox, ComboBox, FluentIcon, ToolButton,
                            HorizontalSeparator, IconWidget, LineEdit, PlainTextEdit,
                            PrimaryPushButton, PrimaryToolButton, PushButton, ScrollArea, StrongBodyLabel, SwitchButton, Theme,
                            ToolTipFilter, TransparentPushButton, TransparentToolButton, isDarkTheme,
                            setTheme, setThemeColor)
from qframelesswindow import FramelessWindow
from qframelesswindow.utils import getSystemAccentColor

import appinfo
import autostart
from i18n import _, _n
import i18n
import icons
import server
import thumbs

APP = "PC Remote"
INSTANCE_KEY = f"PCRemoteTray-{os.environ.get('USERNAME', 'user')}"
WIDTH = 380
MARGIN = 12  # gap between flyout and screen edge / taskbar


# ---------------------------------------------------------------- helpers

def pil_to_pixmap(img):
    buf = io.BytesIO()
    img.save(buf, "PNG")
    pm = QPixmap()
    pm.loadFromData(buf.getvalue(), "PNG")
    return pm


def app_icon(color, moon=False):
    ic = QIcon()
    for s in (16, 20, 24, 32, 40, 48, 64, 256):
        ic.addPixmap(pil_to_pixmap(icons.bridge(color, s, moon=moon)))
    return ic


def qr_pixmap(text, size, dpr):
    qr = qrcode.QRCode(border=0, box_size=1, error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(text)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white").get_image().convert("RGB")
    px = int(size * dpr)
    pm = pil_to_pixmap(img).scaled(px, px, Qt.KeepAspectRatio, Qt.FastTransformation)  # crisp modules
    pm.setDevicePixelRatio(dpr)
    return pm


# Windows 11 DWM: acrylic backdrop, rounded corners, dark title colours
_dwm = ctypes.windll.dwmapi
DWMWA_USE_IMMERSIVE_DARK_MODE = 20
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWA_SYSTEMBACKDROP_TYPE = 38
DWMWCP_ROUND = 2
DWMSBT_TRANSIENTWINDOW = 3  # the acrylic used by Windows 11 flyouts


class MARGINS(ctypes.Structure):
    _fields_ = [("l", ctypes.c_int), ("r", ctypes.c_int), ("t", ctypes.c_int), ("b", ctypes.c_int)]


def dwm_attr(hwnd, attr, value):
    v = ctypes.c_int(value)
    _dwm.DwmSetWindowAttribute(int(hwnd), attr, ctypes.byref(v), ctypes.sizeof(v))


def apply_backdrop(widget):
    """Let Windows draw the flyout acrylic behind the window."""
    hwnd = int(widget.winId())
    # The library's Mica setup (frame margins + host-backdrop composition), then switch
    # the material from Mica to the acrylic Windows 11 uses for flyouts.
    widget.windowEffect.setMicaEffect(hwnd, isDarkTheme())
    dwm_attr(hwnd, DWMWA_SYSTEMBACKDROP_TYPE, DWMSBT_TRANSIENTWINDOW)
    dwm_attr(hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, DWMWCP_ROUND)
    dwm_attr(hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE, 1 if isDarkTheme() else 0)


# ---------------------------------------------------------------- server events -> GUI thread

class Bridge(QObject):
    event = Signal(str)
    pc_text_seen = Signal(int)
    remote_stop = Signal(str)
    devices_changed = Signal()
    offers_changed = Signal()
    pc_file_taken = Signal(int)


class SendBox(PlainTextEdit):
    """The 'Send to phone' box: text as usual, but files and pictures that are pasted or
    dropped in go to the phone as files."""
    files_given = Signal(list)

    @staticmethod
    def local_files(mime):
        return [u.toLocalFile() for u in mime.urls() if u.isLocalFile() and os.path.isfile(u.toLocalFile())]

    def canInsertFromMimeData(self, mime):
        return bool(self.local_files(mime)) or mime.hasImage() or super().canInsertFromMimeData(mime)

    def insertFromMimeData(self, mime):
        files = self.local_files(mime)
        if files:
            self.files_given.emit(files)
        elif mime.hasImage() and not mime.hasText():
            data = QByteArray()
            buf = QBuffer(data)
            buf.open(QIODevice.WriteOnly)
            img = mime.imageData()
            if img is not None and not img.isNull() and img.save(buf, "PNG"):
                self.files_given.emit([str(server.save_pasted_image(bytes(data)))])
        else:
            super().insertFromMimeData(mime)


# ---------------------------------------------------------------- recent files row

RECENT_COUNT = 4
TILE_W, THUMB = 76, 60


def recent_files(n=RECENT_COUNT):
    folder = server.upload_dir()
    if not folder.is_dir():
        return []
    files = []
    for p in folder.iterdir():
        try:
            st = p.stat()
        except OSError:
            continue
        # skip folders, uploads still in progress (.part) and their empty placeholders
        if p.is_file() and not p.name.endswith(".part") and st.st_size > 0:
            files.append((st.st_mtime, p))
    files.sort(reverse=True)
    return [p for _, p in files[:n]]


def rounded_thumb(path, size, dpr):
    """Square thumbnail: photos are centre-cropped to fill it, icons are centred."""
    px = int(size * dpr)
    img, kind = thumbs.thumbnail(path, px * 2)
    out = QPixmap(px, px)
    out.fill(Qt.transparent)
    p = QPainter(out)
    p.setRenderHint(QPainter.Antialiasing)
    p.setRenderHint(QPainter.SmoothPixmapTransform)
    clip = QPainterPath()
    clip.addRoundedRect(0, 0, px, px, 6 * dpr, 6 * dpr)
    p.setClipPath(clip)
    if img is None:
        p.fillRect(0, 0, px, px, QColor(128, 128, 128, 40))
    elif kind == "thumb":
        # a real preview (photo, video frame, PDF page): crop to fill the square
        scaled = img.scaled(px, px, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
        p.drawImage((px - scaled.width()) // 2, (px - scaled.height()) // 2, scaled)
    else:
        # an icon: keep it whole, on a subtle background
        p.fillRect(0, 0, px, px, QColor(128, 128, 128, 30))
        icon = img.scaled(int(px * 0.6), int(px * 0.6), Qt.KeepAspectRatio, Qt.SmoothTransformation)
        p.drawImage((px - icon.width()) // 2, (px - icon.height()) // 2, icon)
    p.end()
    out.setDevicePixelRatio(dpr)
    return out


class FileTile(CardWidget):
    def __init__(self, path, dpr, parent=None):
        super().__init__(parent)
        self.path = path
        self.setFixedSize(TILE_W, THUMB + 34)
        v = QVBoxLayout(self)
        v.setContentsMargins(8, 8, 8, 6)
        v.setSpacing(4)
        pic = QLabel(self)
        pic.setFixedSize(THUMB, THUMB)
        pic.setPixmap(rounded_thumb(path, THUMB, dpr))
        v.addWidget(pic, 0, Qt.AlignHCenter)
        name = CaptionLabel(self)
        name.setText(name.fontMetrics().elidedText(path.name, Qt.ElideMiddle, TILE_W - 12))
        name.setAlignment(Qt.AlignCenter)
        v.addWidget(name)
        self.setToolTip(f"{path.name}\n{fmt_size(path.stat().st_size)} · received {fmt_when(path.stat().st_mtime)}")
        self.installEventFilter(ToolTipFilter(self, showDelay=400))


def fmt_size(n):
    for unit in ("bytes", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {_(unit)}" if unit == "bytes" else f"{n:.1f} {_(unit)}"
        n /= 1024


def fmt_when(ts):
    secs = time.time() - ts
    if secs < 60:
        return _("just now")
    if secs < 3600:
        return _("{n} min ago", n=int(secs // 60))
    if secs < 86400:
        return _("{n} h ago", n=int(secs // 3600))
    return time.strftime("%d %b %Y", time.localtime(ts))


class RecentRow(QWidget):
    opened = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(8)
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.addWidget(CaptionLabel(_("Recent files"), self), 0, Qt.AlignVCenter)
        head.addStretch(1)
        v.addLayout(head)
        self.tiles = QHBoxLayout()
        self.tiles.setSpacing(12)
        self.tiles.setContentsMargins(0, 0, 0, 0)
        v.addLayout(self.tiles)
        self.empty = CaptionLabel(_("Files you send from your phone show up here."), self)
        v.addWidget(self.empty)

    def refresh(self, dpr):
        while self.tiles.count():
            w = self.tiles.takeAt(0).widget()
            if w:
                w.deleteLater()
        files = recent_files()
        for f in files:
            tile = FileTile(f, dpr, self)
            tile.clicked.connect(lambda f=f: self.open_file(f))
            self.tiles.addWidget(tile)
        self.tiles.addStretch(1)
        self.empty.setVisible(not files)

    def open_file(self, path):
        if path.exists():
            os.startfile(path)
        self.opened.emit()


# ---------------------------------------------------------------- settings page

IDLE_CHOICES = [(0, "Never"), (15, "After 15 minutes of no activity"), (30, "After 30 minutes of no activity"),
                (60, "After 1 hour of no activity"), (120, "After 2 hours of no activity")]


class SettingsPage(QWidget):
    back = Signal()
    changed = Signal()
    language_changed = Signal()
    port_changed = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 12, 4, 0)
        outer.setSpacing(8)

        head = QHBoxLayout()
        head.setSpacing(6)
        back = TransparentToolButton(FluentIcon.RETURN, self)
        back.setToolTip(_("Back"))
        back.installEventFilter(ToolTipFilter(back))
        back.clicked.connect(self.back.emit)
        head.addWidget(back)
        head.addWidget(StrongBodyLabel(_("Settings"), self))
        head.addStretch(1)
        outer.addLayout(head)

        # the settings scroll when the screen is too short for all of them
        self.scroll = ScrollArea(self)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll.enableTransparentBackground()
        self.body = QWidget()
        self.body.setStyleSheet("background: transparent")
        self.scroll.setWidget(self.body)
        outer.addWidget(self.scroll, 1)
        v = QVBoxLayout(self.body)
        v.setContentsMargins(0, 0, 16, 18)
        v.setSpacing(6)

        def section(title, desc):
            box = QVBoxLayout()
            box.setContentsMargins(6, 0, 0, 0)
            box.setSpacing(2)
            box.addWidget(BodyLabel(_(title), self))
            d = CaptionLabel(_(desc), self)
            d.setWordWrap(True)
            d.setTextColor(QColor(96, 96, 96), QColor(200, 200, 200))
            box.addWidget(d)
            return box

        # Language (the app restarts to switch)
        v.addLayout(section("Language", "The phone page follows the phone's own language."))
        self.lang = ComboBox(self)
        self.lang_codes = [""] + list(i18n.LANGS)
        self.lang.addItem(_("Automatic ({name})", name=i18n.LANGS[i18n.windows_language()]))
        for code in i18n.LANGS:
            self.lang.addItem(i18n.LANGS[code])
        self.lang.currentIndexChanged.connect(self.set_language)
        v.addSpacing(4)
        v.addWidget(self.lang)
        v.addSpacing(14)

        # Start with Windows
        row = QHBoxLayout()
        row.addLayout(section("Start with Windows", "Open PC Remote in the tray when you sign in."), 1)
        self.autostart = SwitchButton(self)
        self.autostart.setOnText(_("On"))
        self.autostart.setOffText(_("Off"))
        self.autostart.checkedChanged.connect(self.set_autostart)
        row.addWidget(self.autostart, 0, Qt.AlignTop)
        v.addLayout(row)
        self.old_task_note = CaptionLabel(_(
            "An older startup task from setup.ps1 also starts PC Remote. Remove it once in an "
            "Administrator PowerShell:") + '  schtasks /delete /tn "PC Remote" /f', self)
        self.old_task_note.setWordWrap(True)
        self.old_task_note.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.old_task_note.setTextColor(QColor(157, 93, 0), QColor(252, 225, 0))
        self.old_task_note.setContentsMargins(6, 2, 0, 0)
        v.addWidget(self.old_task_note)
        self.task_mgr_note = CaptionLabel(_(
            "Turned off in Task Manager. Turn PC Remote back on there: Task Manager > Startup apps."), self)
        self.task_mgr_note.setWordWrap(True)
        self.task_mgr_note.setTextColor(QColor(157, 93, 0), QColor(252, 225, 0))
        self.task_mgr_note.setContentsMargins(6, 2, 0, 0)
        v.addWidget(self.task_mgr_note)
        v.addSpacing(14)


        # Idle stop
        v.addLayout(section("Stop the server automatically",
                            "Counts file and text transfers and anything you do on the phone page."))
        self.idle = ComboBox(self)
        for _m, label in IDLE_CHOICES:
            self.idle.addItem(_(label))
        self.idle.currentIndexChanged.connect(self.set_idle)
        v.addSpacing(4)
        v.addWidget(self.idle)
        v.addSpacing(14)

        # Network lock
        v.addLayout(section("Allow transfers and mouse control on",
                            "Files, text and the touchpad are refused on other networks. Volume, media "
                            "and power controls still work."))
        self.net = ComboBox(self)
        self.net.currentIndexChanged.connect(self.set_network)
        self.net_values = []
        v.addSpacing(4)
        v.addWidget(self.net)
        v.addSpacing(14)

        # Ask before receiving files
        row = QHBoxLayout()
        row.addLayout(section("Ask before receiving files",
                              "On: files from a phone wait until you accept them here. Off: they're "
                              "saved right away."), 1)
        self.ask_files = SwitchButton(self)
        self.ask_files.setOnText(_("On"))
        self.ask_files.setOffText(_("Off"))
        self.ask_files.checkedChanged.connect(self.set_ask_files)
        row.addWidget(self.ask_files, 0, Qt.AlignTop)
        v.addLayout(row)
        v.addSpacing(14)

        # Public networks
        row = QHBoxLayout()
        pub = section("Allow on public networks",
                      "Off: PC Remote pauses on public Wi-Fi (cafés, hotels, airports) and starts "
                      "again on a private network. Windows decides which networks are public.")
        self.public_now = CaptionLabel("", self)
        self.public_now.setContentsMargins(0, 2, 0, 0)
        pub.addWidget(self.public_now)
        row.addLayout(pub, 1)
        self.public = SwitchButton(self)
        self.public.setOnText(_("On"))
        self.public.setOffText(_("Off"))
        self.public.checkedChanged.connect(self.set_public)
        row.addWidget(self.public, 0, Qt.AlignTop)
        v.addLayout(row)
        v.addSpacing(14)

        # New phone link (if someone else got hold of it)
        v.addLayout(section("Phone link",
                            "Make a new link if someone else has it. The old link and QR code stop "
                            "working; scan the new QR code on your phone. Approved devices stay approved."))
        self.relink = PushButton(FluentIcon.SYNC, _("Make a new phone link"), self)
        self.relink.clicked.connect(self.make_new_link)
        self.relink_reset = QTimer(self, singleShot=True, interval=4000, timeout=self.reset_relink)
        v.addSpacing(4)
        v.addWidget(self.relink)
        v.addSpacing(14)

        # Port (if another app already uses it)
        v.addLayout(section("Port",
                            "Change it if another app already uses this port. Phones then need to scan "
                            "the new QR code and be approved again."))
        self.port = ComboBox(self)
        self.port.currentIndexChanged.connect(self.set_port)
        v.addSpacing(4)
        v.addWidget(self.port)
        v.addStretch(1)

    def load(self):
        """Read the current values (called each time the page is opened)."""
        for w in (self.autostart, self.idle, self.net, self.public, self.lang, self.port, self.ask_files):
            w.blockSignals(True)
        self.ask_files.setChecked(bool(server.CONFIG.get("ask_before_receiving", True)))
        saved = server.CONFIG.get("language", "")
        self.lang.setCurrentIndex(self.lang_codes.index(saved) if saved in self.lang_codes else 0)
        self.autostart.setChecked(autostart.is_enabled())
        self.public.setChecked(bool(server.CONFIG.get("allow_public_networks")))
        net = server.lan_network(max_age=0)
        self.public_now.setText(_("Now on: {name} ({kind})", name=net['name'], kind=_(net['category'])) if net else _("Now on: no network"))
        self.old_task_note.setVisible(autostart.old_task_exists())
        self.task_mgr_note.setVisible(autostart.blocked_by_user())

        minutes = int(server.CONFIG.get("idle_stop_minutes", 30))
        values = [m for m, _ in IDLE_CHOICES]
        self.idle.setCurrentIndex(values.index(minutes) if minutes in values else 0)

        self.net.clear()
        self.net_values = [("", "")]
        self.net.addItem(_("Any network"))
        saved_id = server.CONFIG.get("transfer_network_id", "")
        connected = server.connected_networks(max_age=0)
        for n in connected:
            self.net_values.append((n["id"], n["name"]))
            self.net.addItem(_("{name}  (connected now)", name=n['name']))
        if saved_id and not any(n["id"].lower() == saved_id.lower() for n in connected):
            name = server.CONFIG.get("transfer_network_name") or _("Saved network")
            self.net_values.append((saved_id, name))
            self.net.addItem(_("{name}  (not connected)", name=name))
        ids = [i.lower() for i, _ in self.net_values]
        self.net.setCurrentIndex(ids.index(saved_id.lower()) if saved_id.lower() in ids else 0)

        current = int(server.CONFIG["port"])
        self.port_values = sorted(set(appinfo.PORTS) | {current})
        self.port.clear()
        for p in self.port_values:
            ours = p == current and self.server_running()
            self.port.addItem(str(p) if ours or server.port_free(p) else _("{port}  (used by another app)", port=p))
        self.port.setCurrentIndex(self.port_values.index(current))

        for w in (self.autostart, self.idle, self.net, self.public, self.lang, self.port, self.ask_files):
            w.blockSignals(False)

    server_running = staticmethod(lambda: False)   # set by the flyout

    def sizeHint(self):
        """As tall as all the settings, but no taller than the screen (the rest scrolls)."""
        hint = super().sizeHint()
        want = self.body.sizeHint().height() + 12 + 40 + 8
        screen = QGuiApplication.screenAt(self.cursor().pos()) or QGuiApplication.primaryScreen()
        room = screen.availableGeometry().height() - 2 * MARGIN - 8
        hint.setHeight(min(want, room))
        return hint

    def set_port(self, index):
        if 0 <= index < len(self.port_values) and self.port_values[index] != int(server.CONFIG["port"]):
            self.port_changed.emit(self.port_values[index])

    def set_autostart(self, on):
        try:
            autostart.set_enabled(on)
        except Exception as e:
            server.log(f"could not change autostart: {e!r}")
        self.autostart.blockSignals(True)
        self.autostart.setChecked(autostart.is_enabled())
        self.task_mgr_note.setVisible(autostart.blocked_by_user())
        self.autostart.blockSignals(False)


    def set_language(self, index):
        code = self.lang_codes[index] if 0 <= index < len(self.lang_codes) else ""
        if code != server.CONFIG.get("language", ""):
            server.save_config(language=code)
            server.log(f"language: {code or 'automatic'}")
            self.language_changed.emit()

    def set_ask_files(self, on):
        server.save_config(ask_before_receiving=bool(on))
        server.log(f"ask before receiving files: {'on' if on else 'off'}")

    def set_public(self, on):
        server.save_config(allow_public_networks=bool(on))
        server.log(f"public networks {'allowed' if on else 'not allowed'}")
        self.changed.emit()

    def make_new_link(self):
        # two clicks, so a stray click can't log your phone out
        if not self.relink_reset.isActive():
            self.relink.setText(_("Click again to confirm"))
            self.relink_reset.start()
            return
        self.relink_reset.stop()
        server.new_token()
        self.relink.setText(_("New link made: scan the QR code"))
        QTimer.singleShot(4000, self.reset_relink)
        self.changed.emit()

    def reset_relink(self):
        self.relink.setText(_("Make a new phone link"))

    def set_idle(self, index):
        server.save_config(idle_stop_minutes=IDLE_CHOICES[index][0])
        server.touch()  # start counting from now
        self.changed.emit()

    def set_network(self, index):
        if 0 <= index < len(self.net_values):
            nid, name = self.net_values[index]
            server.save_config(transfer_network_id=nid, transfer_network_name=name)
            server.log(f"transfers allowed on: {name or 'any network'}")
            self.changed.emit()


# ---------------------------------------------------------------- devices (approval and permissions)

PERM_SHORT = {"media": "Media", "mouse": "Mouse", "transfer": "Files", "power": "Power", "manage": "Manage"}


def page_header(page, title_widget, back_signal):
    head = QHBoxLayout()
    head.setSpacing(6)
    back = TransparentToolButton(FluentIcon.RETURN, page)
    back.setToolTip("Back")
    back.installEventFilter(ToolTipFilter(back))
    back.clicked.connect(back_signal.emit)
    head.addWidget(back)
    head.addWidget(title_widget, 1)
    return head


def muted_caption(text, parent):
    c = CaptionLabel(text, parent)
    c.setWordWrap(True)
    c.setTextColor(QColor(96, 96, 96), QColor(200, 200, 200))
    return c


class DeviceRow(CardWidget):
    def __init__(self, dev, parent=None):
        super().__init__(parent)
        h = QHBoxLayout(self)
        h.setContentsMargins(12, 8, 10, 8)
        h.setSpacing(10)
        icon = IconWidget(FluentIcon.PHONE, self)
        icon.setFixedSize(20, 20)
        h.addWidget(icon)
        text = QVBoxLayout()
        text.setSpacing(0)
        name = BodyLabel(dev["name"], self)
        where = f"{_(dev['kind'])} · {dev['ip']}" + (" · " + _("online") if dev["online"] else "")
        if dev["state"] == "approved":
            sub = ", ".join(_(PERM_SHORT[p]) for p in dev["perms"] if p in PERM_SHORT) or _("No permissions")
            sub = f"{where}\n{sub}"
        else:
            sub = where
        text.addWidget(name)
        text.addWidget(muted_caption(sub, self))
        h.addLayout(text, 1)
        if dev["state"] == "pending":
            h.addWidget(CaptionLabel(_("Review"), self))
        chevron = IconWidget(FluentIcon.CHEVRON_RIGHT_MED, self)
        chevron.setFixedSize(12, 12)
        h.addWidget(chevron)


class DevicesPage(QWidget):
    back = Signal()
    open_device = Signal(dict)

    def __init__(self, parent=None):
        super().__init__(parent)
        v = QVBoxLayout(self)
        v.setContentsMargins(14, 12, 20, 18)
        v.setSpacing(6)
        v.addLayout(page_header(self, StrongBodyLabel(_("Devices"), self), self.back))
        v.addSpacing(4)
        intro = muted_caption(_("Phones that can use PC Remote. Click one to choose what it may do. "
                                "Approvals stay when the Wi-Fi restarts or the IP changes."), self)
        intro.setContentsMargins(6, 0, 0, 0)
        v.addWidget(intro)
        v.addSpacing(8)
        self.rows = QVBoxLayout()
        self.rows.setSpacing(6)
        v.addLayout(self.rows)
        v.addStretch(1)

    def load(self):
        while self.rows.count():
            w = self.rows.takeAt(0).widget()
            if w:
                w.deleteLater()
        devs = server.device_list()
        if not devs:
            empty = muted_caption(_("No devices yet. Open the phone link on your phone: "
                                    "it shows up here to approve."), self)
            empty.setContentsMargins(6, 0, 0, 0)
            self.rows.addWidget(empty)
            return
        for state, title in (("pending", "Waiting for approval"), ("approved", "Approved"),
                             ("blocked", "Blocked")):
            group = [d for d in devs if d["state"] == state]
            if not group:
                continue
            label = CaptionLabel(_(title), self)
            label.setContentsMargins(6, 6, 0, 0)
            self.rows.addWidget(label)
            for d in group:
                row = DeviceRow(d, self)
                row.clicked.connect(lambda d=d: self.open_device.emit(d))
                self.rows.addWidget(row)


class DeviceEditor(QWidget):
    """Approve a waiting device, or change what an approved/blocked one may do."""
    back = Signal()
    done = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.dev = None
        v = QVBoxLayout(self)
        v.setContentsMargins(14, 12, 20, 18)
        v.setSpacing(6)
        self.title = StrongBodyLabel("", self)
        v.addLayout(page_header(self, self.title, self.back))
        body = QVBoxLayout()
        body.setContentsMargins(6, 0, 0, 0)
        body.setSpacing(6)
        self.info = muted_caption("", self)
        body.addWidget(self.info)
        body.addSpacing(6)
        body.addWidget(CaptionLabel(_("Name"), self))
        self.name = LineEdit(self)
        self.name.setMaxLength(40)
        body.addWidget(self.name)
        body.addSpacing(8)
        body.addWidget(CaptionLabel(_("Allowed to use"), self))
        self.checks = {}
        for perm, label in server.PERMS.items():
            cb = CheckBox(_(label), self)
            self.checks[perm] = cb
            body.addWidget(cb)
        body.addSpacing(2)
        body.addWidget(muted_caption(_("Files, text and the touchpad also follow the network setting "
                                       "in Settings."), self))
        v.addLayout(body)
        v.addSpacing(12)
        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self.remove_btn = PushButton(_("Remove"), self)
        self.block_btn = PushButton(_("Block"), self)
        self.ok_btn = PrimaryPushButton(_("Save"), self)
        for b in (self.remove_btn, self.block_btn, self.ok_btn):
            buttons.addWidget(b)
        v.addLayout(buttons)
        self.note = muted_caption("", self)
        v.addWidget(self.note)
        v.addStretch(1)
        self.remove_btn.clicked.connect(self.on_remove)
        self.block_btn.clicked.connect(self.on_block)
        self.ok_btn.clicked.connect(self.on_ok)
        self.confirm = QTimer(self, singleShot=True, interval=4000, timeout=self.reset_remove)

    def load(self, dev):
        self.dev = dev
        state = dev["state"]
        self.title.setText({"pending": _("Allow this device?"), "approved": dev["name"],
                            "blocked": _("{name} (blocked)", name=dev['name'])}[state])
        when = _("Asked just now from {ip}", ip=dev['ip']) if state == "pending" else \
            _("Added {when} · last seen at {ip}", when=dev.get('added') or '?', ip=dev['ip'] or '?')
        self.info.setText(f"{_(dev['kind'])} · id {dev['id']}\n{when}" +
                          ("\n" + _("Only allow it if it's yours: check the id matches the phone's screen.")
                           if state == "pending" else ""))
        self.name.setText(dev["name"])
        for perm, cb in self.checks.items():
            cb.setChecked(perm in dev["perms"])
        self.reset_remove()
        self.note.setText("")
        if state == "pending":
            self.remove_btn.hide()
            self.block_btn.setText(_("Deny"))
            self.ok_btn.setText(_("Allow"))
            self.ok_btn.show()
        else:
            self.remove_btn.show()
            self.block_btn.setText(_("Unblock") if state == "blocked" else _("Block"))
            self.ok_btn.setText(_("Save"))
            self.ok_btn.setVisible(state == "approved")

    def perms(self):
        return [p for p, cb in self.checks.items() if cb.isChecked()]

    def finish(self, ok):
        if ok:
            self.done.emit()
        else:
            self.note.setText(_("That request expired. Reload the page on the phone, then try again."))

    def on_ok(self):
        d = self.dev
        if d["state"] == "pending":
            self.finish(server.approve_device(d["id"], self.name.text(), self.perms()))
        else:
            self.finish(server.update_device(d["id"], self.name.text(), self.perms()))

    def on_block(self):
        d = self.dev
        if d["state"] == "pending":
            self.finish(server.approve_device(d["id"], self.name.text(), [], blocked=True))
        else:
            self.finish(server.update_device(d["id"], self.name.text(), self.perms(),
                                             state="approved" if d["state"] == "blocked" else "blocked"))

    def on_remove(self):
        if not self.confirm.isActive():          # two clicks, like "Make a new phone link"
            self.remove_btn.setText(_("Sure?"))
            self.confirm.start()
            return
        self.confirm.stop()
        server.remove_device(self.dev["id"])
        self.done.emit()

    def reset_remove(self):
        self.remove_btn.setText(_("Remove"))


# ---------------------------------------------------------------- flyout window

class Flyout(FramelessWindow):
    """A borderless (but not 'layered') window, so Windows can draw the acrylic
    backdrop, rounded corners and shadow behind it."""
    quit_requested = Signal()
    restart_requested = Signal()

    def __init__(self, srv):
        super().__init__()
        self.srv = srv
        self.hidden_at = 0.0
        self.idle_note = ""  # why the server stopped (inactivity, or turned off from a phone)
        self.note_moon = False  # stopped for inactivity: the tray icon gets a moon
        self.note_tip = ""      # tray tooltip while stopped for that reason
        self.paused_public = False  # paused because we're on a public network
        self.port_busy = None       # the port another app was using when we tried to start
        self.titleBar.hide()
        self.setResizeEnabled(False)
        self.setStyleSheet("Flyout{background: transparent}")
        self.setFixedWidth(WIDTH)
        self.setWindowTitle(APP)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        # two pages: the main flyout and Settings
        self.pages = QStackedWidget(self)
        root.addWidget(self.pages)
        main_page = QWidget()
        main_lay = QVBoxLayout(main_page)
        main_lay.setContentsMargins(0, 0, 0, 0)
        main_lay.setSpacing(0)

        # --- body
        body = QWidget(main_page)
        lay = QVBoxLayout(body)
        lay.setContentsMargins(20, 18, 20, 16)
        lay.setSpacing(14)

        # header: icon, name + status, on/off switch (start/stop at the top)
        head = QHBoxLayout()
        head.setSpacing(12)
        self.logo = QLabel(body)
        self.logo.setFixedSize(36, 36)
        titles = QVBoxLayout()
        titles.setSpacing(0)
        self.title = StrongBodyLabel(APP, body)
        self.status = CaptionLabel("", body)
        self.devices = CaptionLabel("", body)
        titles.addWidget(self.title)
        titles.addWidget(self.status)
        titles.addWidget(self.devices)
        self.switch = SwitchButton(body)
        self.switch.setOnText(_("On"))
        self.switch.setOffText(_("Off"))
        self.switch.checkedChanged.connect(self.on_switch)
        head.addWidget(self.logo)
        head.addLayout(titles, 1)
        head.addWidget(self.switch)
        lay.addLayout(head)

        # a device is waiting for approval
        self.ask = CardWidget(body)
        ah = QHBoxLayout(self.ask)
        ah.setContentsMargins(12, 8, 8, 8)
        self.ask_text = BodyLabel("", self.ask)
        self.ask_text.setWordWrap(True)
        ask_btn = PrimaryPushButton(_("Review"), self.ask)
        ask_btn.clicked.connect(self.review_pending)
        ah.addWidget(self.ask_text, 1)
        ah.addWidget(ask_btn)
        self.ask.hide()
        lay.addWidget(self.ask)

        # a phone wants to send files (when asking first is on)
        self.offer = CardWidget(body)
        ov_ = QVBoxLayout(self.offer)
        ov_.setContentsMargins(12, 10, 10, 10)
        ov_.setSpacing(8)
        self.offer_text = BodyLabel("", self.offer)
        self.offer_text.setWordWrap(True)
        self.offer_names = CaptionLabel("", self.offer)
        self.offer_names.setWordWrap(True)
        self.offer_names.setTextColor(QColor(96, 96, 96), QColor(200, 200, 200))
        orow = QHBoxLayout()
        orow.addStretch(1)
        self.offer_no = PushButton(_("Decline"), self.offer)
        self.offer_yes = PrimaryPushButton(_("Accept"), self.offer)
        self.offer_no.clicked.connect(lambda: self.answer_offer(False))
        self.offer_yes.clicked.connect(lambda: self.answer_offer(True))
        orow.addWidget(self.offer_no)
        orow.addWidget(self.offer_yes)
        ov_.addWidget(self.offer_text)
        ov_.addWidget(self.offer_names)
        ov_.addLayout(orow)
        self.offer.hide()
        self.offer_id = None
        lay.addWidget(self.offer)

        # QR card (or a "stopped" placeholder)
        self.stack = QStackedWidget(body)
        self.stack.setFixedHeight(268)

        qr_page = QWidget()
        qv = QVBoxLayout(qr_page)
        qv.setContentsMargins(0, 0, 0, 0)
        qv.setSpacing(8)
        self.qr = QLabel(qr_page)
        self.qr.setAlignment(Qt.AlignCenter)
        self.qr.setFixedSize(232, 232)
        self.qr.setStyleSheet("background: white; border-radius: 12px;")
        qv.addWidget(self.qr, 0, Qt.AlignHCenter)
        self.qr_hint = CaptionLabel(_("Scan with your phone camera"), qr_page)
        self.qr_hint.setAlignment(Qt.AlignCenter)
        qv.addWidget(self.qr_hint)

        off_page = QWidget()
        ov = QVBoxLayout(off_page)
        ov.setAlignment(Qt.AlignCenter)
        ov.setSpacing(10)
        off_icon = IconWidget(FluentIcon.QRCODE, off_page)
        off_icon.setFixedSize(48, 48)
        ov.addWidget(off_icon, 0, Qt.AlignHCenter)
        self.off_text = BodyLabel(_("Server is off"), off_page)
        self.off_text.setAlignment(Qt.AlignCenter)
        self.off_sub = CaptionLabel(_("Turn it on to connect your phone."), off_page)
        self.off_sub.setAlignment(Qt.AlignCenter)
        self.off_sub.setWordWrap(True)
        self.off_sub.setFixedWidth(300)
        ov.addWidget(self.off_text, 0, Qt.AlignHCenter)
        ov.addWidget(self.off_sub, 0, Qt.AlignHCenter)
        self.port_btn = PrimaryPushButton("", off_page)   # "Use port 8766" when ours is taken
        self.port_btn.clicked.connect(lambda: self.change_port(self.port_btn.property("port")))
        ov.addSpacing(4)
        ov.addWidget(self.port_btn, 0, Qt.AlignHCenter)

        self.stack.addWidget(qr_page)
        self.stack.addWidget(off_page)
        lay.addWidget(self.stack)

        self.copy_btn = PushButton(FluentIcon.COPY, _("Copy phone link"), body)
        self.copy_btn.clicked.connect(self.copy_link)
        lay.addWidget(self.copy_btn)

        # text from the PC to the phone
        lay.addWidget(HorizontalSeparator(body))
        send_head = QHBoxLayout()
        send_head.addWidget(CaptionLabel(_("Send to phone"), body))
        send_head.addStretch(1)
        self.send_status = CaptionLabel("", body)
        send_head.addWidget(self.send_status)
        send_group = QVBoxLayout()           # the caption sits close to its box
        send_group.setSpacing(6)
        send_group.addLayout(send_head)
        send_row = QHBoxLayout()
        send_row.setSpacing(8)
        self.send_box = SendBox(body)
        self.send_box.setPlaceholderText(_("Text, or paste or drop files. Enter sends."))
        self.send_box.files_given.connect(self.send_files)
        self.send_box.setFixedHeight(64)
        self.send_box.installEventFilter(self)
        self.send_btn = PrimaryToolButton(FluentIcon.SEND, body)
        self.send_btn.setFixedSize(40, 64)
        self.send_btn.setToolTip(_("Send to phone"))
        self.send_btn.installEventFilter(ToolTipFilter(self.send_btn))
        self.send_btn.clicked.connect(self.send_text)
        self.files_btn = ToolButton(FluentIcon.FOLDER_ADD, body)
        self.files_btn.setFixedSize(40, 64)
        self.files_btn.setToolTip(_("Send files to phone (you can also paste or drop them here)"))
        self.files_btn.installEventFilter(ToolTipFilter(self.files_btn))
        self.files_btn.clicked.connect(self.choose_files)
        send_row.addWidget(self.send_box, 1)
        send_row.addWidget(self.files_btn)
        send_row.addWidget(self.send_btn)
        send_group.addLayout(send_row)
        lay.addLayout(send_group)
        self.sent_id = 0
        self.sent_batch = 0
        self.dialog_open = False
        self.setAcceptDrops(True)            # files dropped anywhere on the flyout go to the phone

        # most recent files received from the phone
        lay.addWidget(HorizontalSeparator(body))
        self.recent = RecentRow(body)
        self.recent.opened.connect(self.hide)
        lay.addWidget(self.recent)
        lay.addStretch(1)                    # any spare height goes below, not between sections
        main_lay.addWidget(body)

        # --- footer (slightly different shade, like Windows 11 quick settings)
        self.footer = QFrame(main_page)
        self.footer.setObjectName("footer")
        fl = QHBoxLayout(self.footer)
        fl.setContentsMargins(10, 8, 10, 8)
        fl.setSpacing(2)
        for icon, text, tip, slot in (
            (FluentIcon.DOWNLOAD, "Received", "Open received files", self.open_received),
        ):
            b = TransparentPushButton(icon, _(text), self.footer)
            b.setToolTip(_(tip))
            b.installEventFilter(ToolTipFilter(b))
            b.clicked.connect(slot)
            fl.addWidget(b)
        fl.addStretch(1)
        for icon, tip, slot in (
            (FluentIcon.DOCUMENT, "Open the logs folder", self.open_log),
            (FluentIcon.PEOPLE, "Devices: approve phones and choose what they may do",
             lambda: self.pages.setCurrentIndex(2)),
            (FluentIcon.SETTING, "Settings", lambda: self.pages.setCurrentIndex(1)),
            (FluentIcon.POWER_BUTTON, "Quit: stop the server and close PC Remote", self.quit_requested.emit),
        ):
            b = TransparentToolButton(icon, self.footer)
            b.setToolTip(_(tip))
            b.installEventFilter(ToolTipFilter(b))
            b.clicked.connect(slot)
            fl.addWidget(b)
        main_lay.addWidget(self.footer)
        self.pages.addWidget(main_page)

        # --- settings page
        self.settings = SettingsPage(self)
        self.settings.back.connect(lambda: self.pages.setCurrentIndex(0))
        self.settings.changed.connect(self.refresh)
        self.settings.changed.connect(lambda: self.network_check())
        self.settings.language_changed.connect(self.restart_requested.emit)
        self.settings.server_running = lambda: self.srv.running
        self.settings.port_changed.connect(self.change_port)
        self.pages.addWidget(self.settings)
        # --- devices page and the per-device editor
        self.devices_page = DevicesPage(self)
        self.devices_page.back.connect(lambda: self.pages.setCurrentIndex(0))
        self.devices_page.open_device.connect(self.edit_device)
        self.pages.addWidget(self.devices_page)
        self.editor = DeviceEditor(self)
        self.editor.back.connect(lambda: self.pages.setCurrentIndex(2))
        self.editor.done.connect(lambda: (self.pages.setCurrentIndex(2), self.devices_page.load()))
        self.pages.addWidget(self.editor)

        self.pages.currentChanged.connect(self.page_changed)

        self.copy_reset = QTimer(self, singleShot=True, interval=1500,
                                 timeout=lambda: self.copy_btn.setText(_("Copy phone link")))
        # who has the phone page open, refreshed while the flyout is showing
        self.devices_timer = QTimer(self, interval=3000, timeout=lambda: (self.refresh_devices(), self.refresh_offers()))

    def updateFrameless(self):
        # Like the library's version, plus Qt.Tool: no taskbar button, no Alt+Tab entry.
        super().updateFrameless()
        self.setWindowFlags(self.windowFlags() | Qt.Tool)

    # ---- look
    def restyle(self):
        dark = isDarkTheme()
        self.footer.setStyleSheet(
            "#footer { background: %s; border-top: 1px solid %s; }" %
            (("rgba(255,255,255,0.04)", "rgba(255,255,255,0.08)") if dark
             else ("rgba(0,0,0,0.03)", "rgba(0,0,0,0.07)")))
        self.logo.setPixmap(pil_to_pixmap(icons.bridge(
            icons.BLUE if self.srv.running else icons.GREY, 36 * 3,
            moon=self.note_moon and not self.srv.running)).scaled(
            36, 36, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        apply_backdrop(self)
        self.update()

    def paintEvent(self, e):
        # Windows 11 flyout tint over the acrylic (mostly opaque, like the system flyouts),
        # so text stays readable on any background.
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(44, 44, 44, 205) if isDarkTheme() else QColor(249, 249, 249, 205))

    # ---- state
    def refresh(self):
        running = self.srv.running
        self.switch.blockSignals(True)
        self.switch.setChecked(running)
        self.switch.blockSignals(False)
        if running:
            self.idle_note = ""
            self.note_moon = False
        self.refresh_devices()
        self.refresh_pending()
        self.refresh_offers()
        self.status.setText(_("Running on {addr}", addr=f"{server.lan_ip()}:{server.CONFIG['port']}") if running
                            else self.idle_note or _("Server stopped"))
        self.copy_btn.setEnabled(running)
        allowed = running and server.transfers_allowed()[0]
        self.send_box.setEnabled(allowed)
        self.send_btn.setEnabled(allowed)
        if not running:
            self.send_status.setText("")
        elif not allowed:
            name = server.CONFIG.get("transfer_network_name") or _("another network")
            self.send_status.setText(_("Only on {name}", name=name))
            self.send_status.setToolTip(_("Transfers are limited to that network (see Settings)."))
            self.send_locked = True
        elif getattr(self, "send_locked", False):
            self.send_locked = False
            self.send_status.setText("")
        if running:
            self.qr.setPixmap(qr_pixmap(server.remote_url(), 208, self.devicePixelRatioF()))
        self.stack.setCurrentIndex(0 if running else 1)
        self.port_btn.setVisible(False)
        if not running and self.port_busy:
            free = server.next_free_port(after=self.port_busy)
            self.off_text.setText(_("Port {port} is used by another app", port=self.port_busy))
            if free:
                self.off_sub.setText(_("Switch to another port to start PC Remote. Phones then need to scan "
                                       "the new QR code and be approved again."))
                self.port_btn.setText(_("Use port {port}", port=free))
                self.port_btn.setProperty("port", free)
                self.port_btn.setVisible(True)
            else:
                self.off_sub.setText(_("All of PC Remote's ports are in use. Close the other app, then turn "
                                       "PC Remote on again."))
        elif not running and self.paused_public:
            self.off_text.setText(_("{name} is a public network", name=getattr(self, "pause_net", "?")))
            self.off_sub.setText(_("PC Remote starts again by itself on a private network. "
                                   "To use it here, allow public networks in Settings."))
        else:
            self.off_text.setText(_("Server is off"))
            self.off_sub.setText(_("Turn it on to connect your phone."))
        self.recent.refresh(self.devicePixelRatioF())
        self.restyle()

    def refresh_devices(self):
        if not self.srv.running:
            self.devices.setVisible(False)
            return
        devs = server.active_devices()
        if not devs:
            text = _("No phone has the page open")
        elif len(devs) == 1:
            text = _("Open on {name} ({ip})", name=devs[0]['name'], ip=devs[0]['ip'])
        else:
            text = (_("Open on 2 devices: {a} and {b}", a=devs[0]['name'], b=devs[1]['name']) if len(devs) == 2
                    else _n("Open on {n} device (hover for details)", "Open on {n} devices (hover for details)", len(devs)))
        self.devices.setText(text)
        self.devices.setToolTip("\n".join(f"{d['name']}  {d['ip']}" for d in devs))
        if len(devs) > 1:
            self.devices.setTextColor(QColor(157, 93, 0), QColor(252, 225, 0))
        else:
            self.devices.setTextColor(QColor(96, 96, 96), QColor(200, 200, 200))
        self.devices.setVisible(True)
        if self.isVisible():
            self.adjustSize()       # the line may now wrap or have just appeared

    def fit_page(self):
        """Size the flyout to the page on show: QStackedWidget would make every page as tall as the
        tallest one (Settings), which spreads the main page out."""
        for k in range(self.pages.count()):
            w = self.pages.widget(k)
            here = k == self.pages.currentIndex()
            w.setSizePolicy(QSizePolicy.Preferred if here else QSizePolicy.Ignored,
                            QSizePolicy.Preferred if here else QSizePolicy.Ignored)
        self.pages.updateGeometry()

    def page_changed(self, i):
        self.fit_page()
        if self.isVisible():
            self.adjustSize()
            self.place()
        if i == 1:
            self.settings.load()
        elif i == 2:
            self.devices_page.load()
        elif i == 0:
            self.refresh_pending()

    def edit_device(self, dev):
        self.editor.load(dev)
        self.pages.setCurrentIndex(3)

    def review_pending(self):
        waiting = [d for d in server.device_list() if d["state"] == "pending"]
        if len(waiting) == 1:
            self.edit_device(waiting[0])
        else:
            self.pages.setCurrentIndex(2)

    def refresh_pending(self):
        waiting = [d for d in server.device_list() if d["state"] == "pending"]
        if waiting:
            d = waiting[0]
            self.ask_text.setText(_("{kind} at {ip} wants to use PC Remote", kind=_(d['kind']), ip=d['ip']) if len(waiting) == 1
                                  else _n("{n} device wants to use PC Remote", "{n} devices want to use PC Remote", len(waiting)))
        self.ask.setVisible(bool(waiting))

    def on_devices_changed(self):
        """A device asked for access, or one was approved/blocked/removed."""
        self.refresh_pending()
        if self.pages.currentIndex() == 2:
            self.devices_page.load()
        if self.isVisible():
            self.adjustSize()
            self.place()

    def showEvent(self, e):
        self.devices_timer.start()
        super().showEvent(e)

    def refresh_recent(self):
        """A file arrived: update the row (and the flyout size) if it is open."""
        if self.isVisible():
            self.recent.refresh(self.devicePixelRatioF())
            self.adjustSize()
            self.place()

    def on_switch(self, checked):
        if checked:
            reason = server.public_pause_reason()
            if reason:
                self.pause_for_public(reason)   # the switch stays off; the status says why
                return
            self.try_start()
        else:
            self.paused_public = False          # turned off by hand: don't start again by itself
            self.srv.stop()
        self.refresh()
        self.window_state_changed()

    def try_start(self):
        """Start the server; if the port is taken, remember it (the flyout then offers another one)."""
        try:
            self.srv.start()
            self.port_busy = None
            return True
        except OSError:
            self.port_busy = int(server.CONFIG["port"])
            return False

    def change_port(self, port):
        if not port:
            return
        was_running = self.srv.running
        self.srv.stop()
        server.save_config(port=int(port))
        server.log(f"port changed to {port}")
        if was_running or self.port_busy:
            self.try_start()
        self.refresh()
        self.window_state_changed()
        if self.pages.currentIndex() == 1:
            self.settings.load()

    def pause_for_public(self, reason):
        self.srv.stop()
        self.paused_public = True
        self.idle_note = _("Paused: public network")
        self.pause_net = reason          # the public network's name
        self.note_moon = False
        self.note_tip = (APP + " – " + _("paused") + "\n" + _("{name} is a public network", name=reason) + ".\n"
                         + _("Starts again on a private network."))[:127]
        if reason not in getattr(self, "_logged_pause", ""):
            server.log(f"paused: {reason}")
            self._logged_pause = reason
        self.refresh()
        self.window_state_changed()

    window_state_changed = lambda self: None  # replaced by the app to update the tray icon
    network_check = lambda self: None         # replaced by the app: check the network now

    # ---- actions
    def eventFilter(self, obj, e):
        # Enter sends; Shift+Enter inserts a new line (the default behaviour, so let it through)
        if obj is self.send_box and e.type() == QEvent.KeyPress and \
                e.key() in (Qt.Key_Return, Qt.Key_Enter) and not e.modifiers() & Qt.ShiftModifier:
            self.send_text()
            return True
        return super().eventFilter(obj, e)

    def send_text(self):
        text = self.send_box.toPlainText()
        if not text.strip():
            self.send_status.setText(_("Nothing to send"))
            return
        self.sent_id = server.send_to_phone(text)
        self.send_status.setText(_("Waiting for phone…"))
        self.send_status.setToolTip(_("It arrives when the PC Remote page is open on your phone."))

    def mark_delivered(self, msg_id):
        if msg_id == self.sent_id:
            self.sent_batch = 0
            self.send_status.setText(_("Delivered to phone ✓"))

    def choose_files(self):
        self.dialog_open = True     # the dialog takes focus; don't close the flyout for it
        try:
            files, _f = QFileDialog.getOpenFileNames(self, _("Send files to phone"), str(Path.home()))
        finally:
            self.dialog_open = False
        self.show()
        self.activateWindow()
        if files:
            self.send_files(files)

    def send_files(self, files):
        batch = server.send_files_to_phone(files)
        if not batch:
            self.send_status.setText(_("Nothing to send"))
            return
        self.sent_batch, self.sent_id = batch, 0
        n = server.batch_progress(batch)[1]
        self.send_status.setText(_n("Waiting for phone… ({n} file)", "Waiting for phone… ({n} files)", n))
        self.send_status.setToolTip(_("It arrives when the PC Remote page is open on your phone."))

    def mark_file_taken(self, batch):
        if batch != self.sent_batch:
            return
        done, total = server.batch_progress(batch)
        self.send_status.setText(_("Delivered to phone ✓") if done >= total
                                 else _("{done} of {total} on the phone", done=done, total=total))

    def dragEnterEvent(self, e):
        if SendBox.local_files(e.mimeData()):
            e.acceptProposedAction()

    def dropEvent(self, e):
        files = SendBox.local_files(e.mimeData())
        if files:
            e.acceptProposedAction()
            self.send_files(files)

    def refresh_offers(self):
        offers = server.pending_offers()
        if offers:
            o = offers[0]
            self.offer_id = o["id"]
            text = _n("{name} wants to send you {n} file ({size})", "{name} wants to send you {n} files ({size})",
                      len(o["files"]), name=o["name"], size=fmt_size(o["total"]))
            if len(offers) > 1:
                text += "  " + _("(+{n} more)", n=len(offers) - 1)
            self.offer_text.setText(text)
            names = [f["name"] for f in o["files"]]
            shown = ", ".join(names[:3]) + (" " + _("and {n} more", n=len(names) - 3) if len(names) > 3 else "")
            self.offer_names.setText(self.offer_names.fontMetrics().elidedText(shown, Qt.ElideRight, 2 * 300))
            self.offer_names.setToolTip("\n".join(f"{f['name']}  ({fmt_size(f['size'])})" for f in o["files"][:40]))
        else:
            self.offer_id = None
        if self.offer.isVisible() != bool(offers) or offers:
            self.offer.setVisible(bool(offers))
            if self.isVisible():
                self.adjustSize()

    def answer_offer(self, accept):
        if self.offer_id:
            server.answer_offer(self.offer_id, accept)
        self.refresh_offers()

    def copy_link(self):
        QGuiApplication.clipboard().setText(server.remote_url())
        self.copy_btn.setText(_("Copied!"))
        self.copy_reset.start()

    def open_received(self):
        folder = server.upload_dir()
        folder.mkdir(parents=True, exist_ok=True)
        os.startfile(folder)
        self.hide()

    def open_log(self):
        """Open the logs folder, with this session's log selected."""
        server.LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        if server.LOG_PATH.exists():
            subprocess.Popen(["explorer", "/select,", str(server.LOG_PATH)])
        else:
            os.startfile(server.LOG_PATH.parent)
        self.hide()

    # ---- show / hide like a Windows flyout
    def toggle(self):
        if self.isVisible():
            self.hide()
        elif time.monotonic() - self.hidden_at > 0.3:  # the tray click itself just closed it
            self.popup()

    def popup(self):
        setTheme(Theme.AUTO)
        self.pages.setCurrentIndex(0)
        self.fit_page()
        self.refresh()
        self.adjustSize()
        self.place()
        self.show()
        self.raise_()
        self.activateWindow()

    def place(self):
        """Bottom-right corner above the taskbar (or next to it if it's at the top/left)."""
        if not self.isVisible() or getattr(self, "place_screen", None) not in QGuiApplication.screens():
            # Pick the screen when it opens; later re-placing (it grew) must not follow the mouse.
            self.place_screen = QGuiApplication.screenAt(self.cursor().pos()) or QGuiApplication.primaryScreen()
        screen = self.place_screen
        avail = screen.availableGeometry()
        full = screen.geometry()
        x = avail.right() - self.width() - MARGIN + 1
        y = avail.bottom() - self.height() - MARGIN + 1
        if avail.top() > full.top():        # taskbar at the top
            y = avail.top() + MARGIN
        if avail.left() > full.left():      # taskbar on the left
            x = avail.left() + MARGIN
        y = max(y, avail.top() + MARGIN)   # never above the screen top either
        self.move(x, y)

    def event(self, e):
        if e.type() == QEvent.WindowDeactivate and self.isVisible():
            # Check a moment later: opening one of our own dropdowns also "deactivates" us.
            QTimer.singleShot(60, self.hide_if_focus_left)
        return super().event(e)

    def hide_if_focus_left(self):
        if not self.isVisible() or self.isActiveWindow():
            return
        if QApplication.activePopupWidget() is not None or QApplication.activeWindow() is not None:
            return  # a dropdown/menu of ours has focus
        if self.dialog_open:
            return  # the "send files" dialog
        self.hide()

    def resizeEvent(self, e):
        # Lines and tiles can appear after the flyout is placed (a phone opens the page, a file
        # arrives); the window then grows downward, behind the taskbar. Put it back in place.
        super().resizeEvent(e)
        if self.isVisible():
            self.place()

    def hideEvent(self, e):
        self.hidden_at = time.monotonic()
        self.devices_timer.stop()
        super().hideEvent(e)

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Escape:
            self.hide()
        else:
            super().keyPressEvent(e)


# ---------------------------------------------------------------- app

def selftest():
    """PCRemote.exe --selftest: checks the parts that talk to Windows and writes the results to the
    log (handy after installing the package; reads only, changes nothing)."""
    checks = {
        "data folder": lambda: str(appinfo.DATA),
        "package": lambda: appinfo.PACKAGE or "(not packaged)",
        "network": lambda: server.lan_network(max_age=0),
        "lan ip": server.lan_ip,
        "volume": server.get_status,
        "start with Windows": autostart.is_enabled,
        "language": lambda: i18n.current(),
    }
    for name, fn in checks.items():
        try:
            server.log(f"selftest  {name}: {fn()}")
        except Exception as e:
            server.log(f"selftest  {name}: FAILED {e!r}")
    return 0


def main():
    if "--selftest" in sys.argv:
        return selftest()
    QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName(APP)

    i18n.set_language(server.CONFIG.get("language", ""))

    # After a language change the old copy is still closing: wait for it to be gone.
    if "--restart" in sys.argv:
        for _try in range(50):
            probe = QLocalSocket()
            probe.connectToServer(INSTANCE_KEY)
            if not probe.waitForConnected(100):
                break
            probe.abort()
            time.sleep(0.2)

    # Single instance: a second launch just opens the existing flyout.
    sock = QLocalSocket()
    sock.connectToServer(INSTANCE_KEY)
    if sock.waitForConnected(300):
        if "--autostart" not in sys.argv:  # at sign-in, just leave the running copy alone
            sock.write(b"show")
            sock.flush()
            sock.waitForBytesWritten(300)
        return 0
    QLocalServer.removeServer(INSTANCE_KEY)
    instance = QLocalServer()
    instance.listen(INSTANCE_KEY)

    setTheme(Theme.AUTO)
    try:
        setThemeColor(getSystemAccentColor())  # match the Windows accent colour
    except Exception:
        pass

    srv = server.RemoteServer()
    icon_on, icon_off = app_icon(icons.BLUE), app_icon(icons.GREY)
    icon_idle = app_icon(icons.GREY, moon=True)  # stopped after inactivity
    app.setWindowIcon(icon_on)

    tray = QSystemTrayIcon(icon_off)
    flyout = Flyout(srv)

    def update_tray():
        if srv.running:
            flyout.idle_note = flyout.note_tip = ""    # turned back on: forget why it stopped
            tray.setIcon(icon_on)
            tray.setToolTip(f"{APP} – " + _("running on {addr}", addr=f"{server.lan_ip()}:{server.CONFIG['port']}"))
        elif flyout.idle_note:
            tray.setIcon(icon_idle if flyout.note_moon else icon_off)
            tray.setToolTip(flyout.note_tip or f"{APP} – {flyout.idle_note}")
        else:
            tray.setIcon(icon_off)
            tray.setToolTip(f"{APP} – " + _("stopped"))

    flyout.window_state_changed = update_tray
    flyout.quit_requested.connect(lambda: (srv.stop(), tray.hide(), app.quit()))

    def restart():
        # start a fresh copy (it waits for this one to close), then close this one
        QProcess.startDetached(*appinfo.launch_command("--restart", "--show"))
        srv.stop()
        tray.hide()
        instance.close()
        app.quit()

    flyout.restart_requested.connect(restart)

    tray.activated.connect(lambda reason: flyout.toggle() if reason in (
        QSystemTrayIcon.Trigger, QSystemTrayIcon.Context) else None)

    # Notifications from the server threads ("Received photo.jpg", ...)
    bridge = Bridge()
    bridge.event.connect(lambda msg: tray.showMessage(APP, msg, icon_on, 5000))
    bridge.event.connect(lambda msg: flyout.refresh_recent())
    server.on_event = bridge.event.emit
    bridge.pc_text_seen.connect(flyout.mark_delivered)
    server.on_pc_text_seen = bridge.pc_text_seen.emit
    bridge.pc_file_taken.connect(flyout.mark_file_taken)
    server.on_pc_file_taken = bridge.pc_file_taken.emit
    bridge.offers_changed.connect(flyout.refresh_offers)
    server.on_offers_changed = bridge.offers_changed.emit   # called on server threads

    def on_remote_stop(who):
        srv.stop()
        at = time.strftime("%H:%M")
        flyout.idle_note = _("Turned off from a phone at {at}", at=at)
        flyout.note_moon = False
        flyout.paused_public = False
        flyout.note_tip = (f"{APP} – " + _("turned off at {at}\nby {who}.", at=at, who=who) + "\n"
                           + _("Click to turn it back on."))[:127]
        update_tray()
        if flyout.isVisible():
            flyout.refresh()
        tray.showMessage(APP, _("Turned off from {who}. Click the tray icon to turn it back on.", who=who),
                         icon_off, 6000)

    bridge.remote_stop.connect(on_remote_stop)
    bridge.devices_changed.connect(flyout.on_devices_changed)
    server.on_devices_changed = bridge.devices_changed.emit   # called on server threads

    def on_message_clicked():
        # the notification most worth acting on: a device asking for access
        flyout.popup()
        if server.pending_count():
            flyout.review_pending()

    tray.messageClicked.connect(on_message_clicked)
    server.on_remote_stop = bridge.remote_stop.emit   # called on a server thread

    def on_second_launch():
        conn = instance.nextPendingConnection()
        conn.readyRead.connect(lambda: (conn.readAll(), flyout.popup()))

    instance.newConnection.connect(on_second_launch)

    # Idle stop: turn the server off after N minutes without transfers or phone actions.
    def check_idle():
        minutes = int(server.CONFIG.get("idle_stop_minutes", 0) or 0)
        if srv.running and minutes and server.idle_seconds() > minutes * 60:
            srv.stop()
            server.log(f"server stopped after {minutes} minutes without activity")
            label = (_n("{n} minute", "{n} minutes", minutes) if minutes < 60
                     else _n("{n} hour", "{n} hours", minutes // 60))
            at = time.strftime("%H:%M")
            flyout.idle_note = _("Sleeping since {at}", at=at)
            flyout.note_moon = True
            # Windows tray tooltips are limited to 127 characters
            flyout.note_tip = (f"{APP} – " + _("sleeping since {at}", at=at) + "\n"
                               + _("Stopped after {time} without activity.", time=label) + "\n"
                               + _("Click to turn it back on."))[:127]
            update_tray()
            if flyout.isVisible():
                flyout.refresh()
            tray.showMessage(APP, _("Server stopped after {time} without activity. "
                                    "Click the tray icon to turn it back on.", time=label), icon_idle, 6000)

    idle_timer = QTimer(app, interval=20_000, timeout=check_idle)
    idle_timer.start()

    # Public network pause: checked every few seconds, so joining café Wi-Fi pauses the
    # server almost at once, and coming home starts it again (only if it was paused for that).
    def check_network():
        reason = server.public_pause_reason()
        if reason and srv.running:
            flyout.pause_for_public(reason)
            tray.showMessage(APP, _("Paused: {name} is a public network. PC Remote starts again when you're "
                                    "back on a private network.", name=reason), icon_off, 6000)
        elif not reason and flyout.paused_public and not srv.running:
            flyout.paused_public = False
            flyout._logged_pause = ""
            if not flyout.try_start():
                update_tray()
                return
            server.log("resumed: no longer on a public network")
            update_tray()
            if flyout.isVisible():
                flyout.refresh()
            tray.showMessage(APP, _("Back on a private network: PC Remote is on again."), icon_on, 4000)

    flyout.network_check = check_network
    net_timer = QTimer(app, interval=5_000, timeout=check_network)
    net_timer.start()

    server.scrub_old_logs()

    reason = server.public_pause_reason()
    if reason:
        flyout.pause_for_public(reason)
    else:
        if not flyout.try_start():
            QTimer.singleShot(1000, lambda: tray.showMessage(
                APP, _("Port {port} is used by another app. Click to choose another port.",
                       port=server.CONFIG['port']), icon_off, 5000))
    update_tray()
    tray.show()

    if "--show" in sys.argv:
        QTimer.singleShot(300, flyout.popup)

    code = app.exec()
    srv.stop()
    return code


if __name__ == "__main__":
    sys.exit(main())
