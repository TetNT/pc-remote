"""Windows shell thumbnails (the same previews File Explorer shows): photos, videos,
PDFs, HEIC if Windows can preview it; other files get their file-type icon."""

import ctypes
from ctypes import POINTER, Structure, byref, c_int, c_long, c_void_p, sizeof, wintypes

import comtypes
from comtypes import COMMETHOD, GUID, HRESULT, IUnknown
from PySide6.QtGui import QImage


class SIZE(Structure):
    _fields_ = [("cx", c_long), ("cy", c_long)]


class IShellItemImageFactory(IUnknown):
    _iid_ = GUID("{bcc18b79-ba16-442f-80c4-8a59c30c463b}")
    _methods_ = [
        COMMETHOD([], HRESULT, "GetImage",
                  (["in"], SIZE, "size"),
                  (["in"], c_int, "flags"),
                  (["out"], POINTER(wintypes.HBITMAP), "phbm")),
    ]


class BITMAP(Structure):
    _fields_ = [("bmType", c_long), ("bmWidth", c_long), ("bmHeight", c_long),
                ("bmWidthBytes", c_long), ("bmPlanes", wintypes.WORD),
                ("bmBitsPixel", wintypes.WORD), ("bmBits", c_void_p)]


class BITMAPINFOHEADER(Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", c_long), ("biHeight", c_long),
                ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD),
                ("biCompression", wintypes.DWORD), ("biSizeImage", wintypes.DWORD),
                ("biXPelsPerMeter", c_long), ("biYPelsPerMeter", c_long),
                ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]


_shell32 = ctypes.windll.shell32
_gdi32 = ctypes.windll.gdi32
_user32 = ctypes.windll.user32
_shell32.SHCreateItemFromParsingName.argtypes = [wintypes.LPCWSTR, c_void_p, POINTER(GUID), POINTER(c_void_p)]
_gdi32.GetObjectW.argtypes = [wintypes.HANDLE, c_int, c_void_p]
_gdi32.GetDIBits.argtypes = [wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
                             c_void_p, c_void_p, wintypes.UINT]
_gdi32.DeleteObject.argtypes = [wintypes.HANDLE]
_user32.GetDC.restype = wintypes.HDC
_user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]

SIIGBF_ICONONLY = 0x4
SIIGBF_THUMBNAILONLY = 0x8


def _hbitmap_to_qimage(hbm):
    bm = BITMAP()
    _gdi32.GetObjectW(hbm, sizeof(bm), byref(bm))
    w, h = bm.bmWidth, bm.bmHeight
    bih = BITMAPINFOHEADER(biSize=sizeof(BITMAPINFOHEADER), biWidth=w, biHeight=-h,  # top-down
                           biPlanes=1, biBitCount=32, biCompression=0)
    buf = ctypes.create_string_buffer(w * h * 4)
    hdc = _user32.GetDC(None)
    try:
        _gdi32.GetDIBits(hdc, hbm, 0, h, buf, byref(bih), 0)
    finally:
        _user32.ReleaseDC(None, hdc)
    img = QImage(buf.raw, w, h, w * 4, QImage.Format_ARGB32).copy()  # shell icons use straight alpha
    # Some thumbnails come without an alpha channel (all zero): treat them as opaque.
    if not img.hasAlphaChannel() or _all_transparent(buf.raw):
        img = QImage(buf.raw, w, h, w * 4, QImage.Format_RGB32).copy()
    return img


def _all_transparent(raw):
    return not any(raw[3::4][::97])  # sample alpha bytes


_cache = {}


def _get(factory, px, flags):
    try:
        hbm = factory.GetImage(SIZE(px, px), flags)
    except (OSError, comtypes.COMError):
        return None
    try:
        return _hbitmap_to_qimage(hbm)
    finally:
        _gdi32.DeleteObject(hbm)


def thumbnail(path, px):
    """(QImage, kind) for the file at path, kind being "thumb" (a real preview) or "icon";
    (None, None) if Windows can't give either. Cached per (path, mtime, size)."""
    try:
        key = (str(path), path.stat().st_mtime_ns, px)
    except OSError:
        return None, None
    if key in _cache:
        return _cache[key]
    result = (None, None)
    ptr = c_void_p()
    hr = _shell32.SHCreateItemFromParsingName(str(path), None,
                                              byref(IShellItemImageFactory._iid_), byref(ptr))
    if hr == 0 and ptr.value:
        factory = ctypes.cast(ptr, POINTER(IShellItemImageFactory))
        img = _get(factory, px, SIIGBF_THUMBNAILONLY)
        if img is not None:
            result = (img, "thumb")
        else:
            img = _get(factory, px, SIIGBF_ICONONLY)
            if img is not None:
                result = (img, "icon")
    if len(_cache) > 200:
        _cache.clear()
    _cache[key] = result
    return result
