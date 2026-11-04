"""Whole-window captures: the browser's own frame, address bar included.

Playwright photographs the page viewport, so the tab strip, the URL bar and the window
buttons are outside what it can see. On Windows the browser is an ordinary top-level
window, so ``PrintWindow()`` with ``PW_RENDERFULLCONTENT`` asks that window to paint
itself - chrome and page together - into a memory bitmap, whatever is stacked over it.
A Chromium window that is not on screen paints an empty content area, so the window is
raised first and a flat page band is grabbed again.

Nothing here works on Linux or macOS, and nothing here is required: every entry point
answers ``None`` when the platform, the window or the paint is missing, and the caller
keeps its viewport capture.
"""

from __future__ import annotations

import ctypes
import sys
import time
from ctypes import POINTER, wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence

from bughunter.progress import get_logger

IS_WINDOWS = sys.platform == "win32"

#: Chrome draws its own frame, so the classic PrintWindow() answer is an empty window;
#: this flag is what makes the composited views paint into the device context.
PW_RENDERFULLCONTENT = 2
SW_RESTORE = 9
DIB_RGB_COLORS = 0
BI_RGB = 0
MIN_WINDOW_PX = 320
MIN_PAINT_HEIGHT_PX = 200
#: Sanity band for the browser's own UI: under this the geometry was not understood, and
#: over this the "toolbar" would be most of the window, so the page band would be a guess.
MIN_TOOLBAR_PX = 20
MAX_TOOLBAR_RATIO = 0.45
#: Chromium will not shrink a window below its own minimum, so a phone page sits inside a
#: wider window. This is the most of that window that may be empty letterboxing.
MAX_LETTERBOX_PX = 200
#: How close the measuring window's own width has to be to the probe viewport before its
#: strip is believed - the window is sized by Playwright, so it arrives exact or not at all.
PROBE_WIDTH_TOLERANCE_PX = 8
PAINT_RETRIES = 3
PAINT_SETTLE_S = 0.25
#: A profile change resizes the window, and the width the page asks for only settles a
#: moment later, so the first look can find no window of that size at all.
WINDOW_RETRIES = 4
WINDOW_SETTLE_S = 0.2
#: A content band with this few distinct colours was never painted.
FLAT_COLOURS = 4
TH32CS_SNAPPROCESS = 0x00000002
DPI_PER_MONITOR_AWARE_V2 = -4
#: What CreateToolhelp32Snapshot answers when it could not take the snapshot at all.
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

_physical_pixels = False
_apis_ready = False


def _declare_apis() -> None:
    """Give every call its real signature.

    Handles and device contexts are 64-bit on Windows; left to ctypes' defaults they are
    truncated to ``int``, which either overflows on the way in or returns a wrong handle
    on the way out.
    """
    global _apis_ready
    if _apis_ready or not IS_WINDOWS:
        return
    _apis_ready = True
    user32, gdi32, kernel32 = ctypes.windll.user32, ctypes.windll.gdi32, ctypes.windll.kernel32
    hwnd, hdc, hgdib = wintypes.HWND, wintypes.HDC, wintypes.HGDIOBJ
    void, dword = ctypes.c_void_p, wintypes.DWORD
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.GetWindowRect.argtypes = [hwnd, POINTER(wintypes.RECT)]
    user32.GetClientRect.argtypes = [hwnd, POINTER(wintypes.RECT)]
    user32.ClientToScreen.argtypes = [hwnd, POINTER(wintypes.POINT)]
    user32.GetWindowThreadProcessId.restype = dword
    user32.GetWindowThreadProcessId.argtypes = [hwnd, POINTER(dword)]
    user32.GetWindowTextLengthW.argtypes = [hwnd]
    user32.GetWindowTextW.argtypes = [hwnd, wintypes.LPWSTR, void]
    user32.IsWindowVisible.argtypes = [hwnd]
    user32.IsIconic.argtypes = [hwnd]
    user32.ShowWindow.argtypes = [hwnd, void]
    user32.BringWindowToTop.argtypes = [hwnd]
    user32.SetForegroundWindow.argtypes = [hwnd]
    user32.SetActiveWindow.argtypes = [hwnd]
    user32.GetForegroundWindow.restype = hwnd
    user32.AttachThreadInput.restype = wintypes.BOOL
    user32.AttachThreadInput.argtypes = [dword, dword, wintypes.BOOL]
    user32.EnumWindows.argtypes = [
        ctypes.WINFUNCTYPE(ctypes.c_bool, hwnd, wintypes.LPARAM),
        wintypes.LPARAM,
    ]
    user32.GetWindowDC.restype = hdc
    user32.GetWindowDC.argtypes = [hwnd]
    user32.ReleaseDC.argtypes = [hwnd, hdc]
    user32.GetDC.restype = hdc
    user32.GetDC.argtypes = [hwnd]
    user32.PrintWindow.restype = wintypes.BOOL
    user32.PrintWindow.argtypes = [hwnd, hdc, wintypes.UINT]
    user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
    user32.SetProcessDpiAwarenessContext.argtypes = [void]
    user32.GetDpiForWindow.restype = wintypes.UINT
    user32.GetDpiForWindow.argtypes = [hwnd]
    gdi32.CreateCompatibleDC.restype = hdc
    gdi32.CreateCompatibleDC.argtypes = [hdc]
    gdi32.CreateCompatibleBitmap.restype = hgdib
    gdi32.CreateCompatibleBitmap.argtypes = [hdc, void, void]
    gdi32.SelectObject.restype = hgdib
    gdi32.SelectObject.argtypes = [hdc, hgdib]
    gdi32.DeleteObject.argtypes = [hgdib]
    gdi32.DeleteDC.argtypes = [hdc]
    gdi32.BitBlt.restype = wintypes.BOOL
    gdi32.BitBlt.argtypes = [hdc, void, void, void, void, hdc, void, void, dword]
    gdi32.GetDIBits.restype = wintypes.UINT
    gdi32.GetDIBits.argtypes = [hdc, hgdib, wintypes.UINT, wintypes.UINT, void, POINTER(BitmapInfoHeader), wintypes.UINT]
    kernel32.CreateToolhelp32Snapshot.restype = void
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CloseHandle.argtypes = [void]
    kernel32.Process32FirstW.argtypes = [void, POINTER(ProcessEntry)]
    kernel32.Process32NextW.argtypes = [void, POINTER(ProcessEntry)]


class ProcessEntry(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


class BitmapInfoHeader(ctypes.Structure):
    """A top-down 32-bit DIB: negative height so the image is not upside down."""

    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", ctypes.c_long),
        ("biHeight", ctypes.c_long),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", ctypes.c_long),
        ("biYPelsPerMeter", ctypes.c_long),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


@dataclass(frozen=True)
class WindowShot:
    """A grabbed window, the page band inside it and the CSS size that band shows."""

    path: Path
    band: tuple[int, int, int, int]
    css_width: float
    css_height: float


def supported() -> bool:
    """Whether a real browser window can be grabbed from this process at all."""
    return IS_WINDOWS


def child_pids(parent_pid: Optional[int]) -> set[int]:
    """Direct children of a process - how the browser the driver launched is identified."""
    if not IS_WINDOWS or not parent_pid:
        return set()
    _declare_apis()
    kernel32 = ctypes.windll.kernel32
    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == INVALID_HANDLE_VALUE:
        return set()
    entry = ProcessEntry()
    entry.dwSize = ctypes.sizeof(ProcessEntry)
    found: set[int] = set()
    try:
        if kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            while True:
                if entry.th32ParentProcessID == parent_pid:
                    found.add(int(entry.th32ProcessID))
                if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(snapshot)
    return found


def driver_pid(playwright: object) -> Optional[int]:
    """Process id of the Playwright driver, the parent of every browser it launches."""
    try:
        pid = playwright._impl_obj._connection._transport._proc.pid  # type: ignore[attr-defined]
    except AttributeError:
        return None
    return int(pid) if pid else None


def client_size(hwnd: int) -> tuple[int, int]:
    """Size of a window's client area - the strip plus the page - in screen pixels."""
    if not IS_WINDOWS:
        return (0, 0)
    _declare_apis()
    rect = wintypes.RECT()
    if not ctypes.windll.user32.GetClientRect(hwnd, ctypes.byref(rect)):
        return (0, 0)
    return rect.right - rect.left, rect.bottom - rect.top


def _width_matches(client_css_w: float, css_width: float) -> bool:
    """Whether a window is wide enough to be showing that page, and not much wider.

    A window narrower than the viewport simply clips the page, which the band reports.
    A window much wider is showing some other page next to letterboxing, and photographing
    it would put one profile's boxes on another profile's screen.
    """
    return client_css_w - css_width <= MAX_LETTERBOX_PX


def window_for(
    pids: Sequence[int], title_hint: str = "", client_width: float = 0.0
) -> Optional[int]:
    """The visible top-level window owned by one of ``pids`` that is being looked for.

    ``client_width`` - the page's CSS width - picks the window showing that viewport, in
    CSS pixels whatever the display's own scale is, and refuses a window that is much
    wider than the page it is asked about. That is the only reliable way to tell two
    profiles of the same browser apart: they share a process and a page title. With no
    width asked for, a title hint picks the window showing that page and, failing that,
    the largest frame wins.
    """
    if not IS_WINDOWS or not pids:
        return None
    _declare_apis()
    user32 = ctypes.windll.user32
    wanted = {int(pid) for pid in pids}
    callback = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    matched: Optional[tuple[int, int]] = None
    widest: Optional[tuple[int, int]] = None
    nearest: Optional[tuple[int, float]] = None
    seen: list[tuple[int, int, int]] = []

    def visit(hwnd: int, _lparam: int) -> bool:
        nonlocal matched, widest, nearest
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value not in wanted:
            return True
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        width, height = rect.right - rect.left, rect.bottom - rect.top
        if width < MIN_WINDOW_PX or height < MIN_PAINT_HEIGHT_PX:
            return True
        inner = wintypes.RECT()
        user32.GetClientRect(hwnd, ctypes.byref(inner))
        css_w = (inner.right - inner.left) / dpi_scale(hwnd)
        seen.append((int(hwnd), round(css_w), width))
        if client_width:
            if not _width_matches(css_w, client_width):
                return True
            distance = abs(css_w - client_width)
            if nearest is None or distance < nearest[1]:
                nearest = (int(hwnd), distance)
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buffer, length + 1)
        pair = (int(hwnd), width * height)
        if title_hint and title_hint[:40].lower() in (buffer.value or "").lower():
            if matched is None or pair[1] > matched[1]:
                matched = pair
        elif widest is None or pair[1] > widest[1]:
            widest = pair
        return True

    user32.EnumWindows(callback(visit), 0)
    if client_width:
        if nearest is None:
            get_logger().debug(
                "asked for a %sx page, this browser shows %s", client_width, seen or "nothing"
            )
        return nearest[0] if nearest else None
    return matched[0] if matched else (widest[0] if widest else None)


def raise_window(hwnd: int) -> bool:
    """Put the window on top so its page paints; says whether it also took focus.

    Windows refuses ``SetForegroundWindow`` from a background process, so the call is
    made while briefly attached to the foreground thread's input queue.
    """
    if not IS_WINDOWS:
        return False
    _declare_apis()
    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    mine = kernel32.GetCurrentThreadId()
    theirs = user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), None)
    attached = bool(theirs and user32.AttachThreadInput(mine, int(theirs), True))
    try:
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        user32.SetActiveWindow(hwnd)
    finally:
        if attached:
            user32.AttachThreadInput(mine, int(theirs), False)
    return bool(user32.GetForegroundWindow() == hwnd)


def window_rect(hwnd: int) -> tuple[int, int, int, int]:
    """Screen rectangle of a window as ``left, top, width, height``."""
    if not IS_WINDOWS:
        return (0, 0, 0, 0)
    _declare_apis()
    rect = wintypes.RECT()
    if not ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return (0, 0, 0, 0)
    return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top


def client_origin(hwnd: int) -> tuple[int, int]:
    """Screen position of a window's client area, where the browser's own UI starts."""
    if not IS_WINDOWS:
        return (0, 0)
    _declare_apis()
    point = wintypes.POINT(0, 0)
    if not ctypes.windll.user32.ClientToScreen(hwnd, ctypes.byref(point)):
        return (0, 0)
    return point.x, point.y


def dpi_scale(hwnd: int) -> float:
    """Screen pixels per CSS pixel for this window - 1.0 at 100%, 1.5 at 150%.

    The page is laid out in CSS pixels and photographed in screen pixels, so the grab
    and the annotation boxes only agree through this factor. A window that answers 0
    (older Windows, or a handle that just died) is treated as unscaled.
    """
    if not IS_WINDOWS:
        return 1.0
    _declare_apis()
    dpi = ctypes.windll.user32.GetDpiForWindow(hwnd)
    return dpi / 96.0 if dpi else 1.0


def measure_strip(hwnd: int, css_height: float, css_width: float = 0.0) -> Optional[int]:
    """Height of the browser's own strip - tabs, address bar - in screen pixels.

    Measured on a window that is small enough to show its whole viewport, because that
    is the only window whose strip can be read off the geometry: the client area is the
    strip plus the page. A desktop profile as tall as the screen cannot fit both, and
    there the strip has to be borrowed from a window that can.

    ``css_width`` is what that measuring window was asked to be: a strip read off some
    other window would be a wrong number that looks plausible, so the width is checked.
    """
    if not IS_WINDOWS or css_height <= 0:
        return None
    client_w, client_h = client_size(hwnd)
    if client_w <= 0 or client_h <= 0:
        return None
    if css_width and abs(client_w / dpi_scale(hwnd) - css_width) > PROBE_WIDTH_TOLERANCE_PX:
        return None
    strip = client_h - css_height * dpi_scale(hwnd)
    if strip < MIN_TOOLBAR_PX or strip > client_h * MAX_TOOLBAR_RATIO:
        return None
    return round(strip)


def content_band(
    hwnd: int, css_width: float, css_height: float, strip_px: Optional[int] = None
) -> Optional[tuple[int, int, int, int]]:
    """Where the visible page sits inside the grabbed window, in image pixels.

    The page is the layout viewport scaled by the window's DPI, and it starts at the
    client area's top-left once the browser's own strip is skipped. It is clipped to the
    client area, which covers both cases where the two disagree: a profile taller than
    the screen is cropped at the bottom, and a narrow emulated phone page inside a wider
    window is cropped at the right, where Chromium paints only letterboxing.
    """
    if not IS_WINDOWS or css_width <= 0 or css_height <= 0:
        return None
    left, top, outer_w, outer_h = window_rect(hwnd)
    client_w, client_h = client_size(hwnd)
    if outer_w <= 0 or outer_h <= 0 or client_w <= 0 or client_h <= 0:
        return None
    origin_x, origin_y = client_origin(hwnd)
    scale = dpi_scale(hwnd)
    page_w, page_h = css_width * scale, css_height * scale
    strip = strip_px if strip_px is not None else client_h - page_h
    if strip < MIN_TOOLBAR_PX or strip > client_h * MAX_TOOLBAR_RATIO:
        return None
    width = min(client_w, page_w)
    height = min(client_h - strip, page_h)
    if width < MIN_WINDOW_PX or height < MIN_PAINT_HEIGHT_PX:
        return None
    return (
        max(0, origin_x - left),
        max(0, origin_y - top + round(strip)),
        round(width),
        round(height),
    )


def _paint(hwnd: int) -> Optional[object]:
    """Render the window into a bitmap and hand back a PIL image."""
    from PIL import Image

    _declare_apis()
    user32, gdi32 = ctypes.windll.user32, ctypes.windll.gdi32
    rect = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return None
    width, height = rect.right - rect.left, rect.bottom - rect.top
    if width < MIN_WINDOW_PX or height < MIN_PAINT_HEIGHT_PX:
        return None
    screen = user32.GetWindowDC(hwnd)
    memory = gdi32.CreateCompatibleDC(screen)
    bitmap = gdi32.CreateCompatibleBitmap(screen, width, height)
    previous = gdi32.SelectObject(memory, bitmap)
    try:
        if not user32.PrintWindow(hwnd, memory, PW_RENDERFULLCONTENT):
            _blit_screen(memory, rect, width, height)
        info = BitmapInfoHeader()
        info.biSize = ctypes.sizeof(BitmapInfoHeader)
        info.biWidth = width
        info.biHeight = -height
        info.biPlanes = 1
        info.biBitCount = 32
        info.biCompression = BI_RGB
        buffer = ctypes.create_string_buffer(width * height * 4)
        rows = gdi32.GetDIBits(memory, bitmap, 0, height, buffer, ctypes.byref(info), DIB_RGB_COLORS)
        if not rows:
            return None
        return Image.frombuffer("RGBA", (width, height), buffer.raw, "raw", "RGBA", 0, 1)
    finally:
        gdi32.SelectObject(memory, previous)
        gdi32.DeleteObject(bitmap)
        gdi32.DeleteDC(memory)
        user32.ReleaseDC(hwnd, screen)


def _blit_screen(memory: int, rect: wintypes.RECT, width: int, height: int) -> None:
    """Fallback for a build that refuses PrintWindow: copy what the screen shows."""
    _declare_apis()
    user32, gdi32 = ctypes.windll.user32, ctypes.windll.gdi32
    screen = user32.GetDC(None)
    gdi32.BitBlt(
        memory, 0, 0, width, height, screen, rect.left, rect.top, 0x00CC0020  # SRCCOPY
    )
    user32.ReleaseDC(None, screen)


def _band_is_flat(image: object, band: tuple[int, int, int, int]) -> bool:
    """True when the page area holds almost no colour, i.e. was never painted."""
    left, top, width, height = band
    crop = image.convert("RGB").crop((left, top, left + width, top + height))  # type: ignore[union-attr]
    crop.thumbnail((160, 160))
    colours = crop.getcolors(maxcolors=FLAT_COLOURS + 1)
    # None means "more colours than asked for", which is a page, not an empty band
    return colours is not None and len(colours) <= FLAT_COLOURS


def _use_physical_pixels() -> None:
    """Ask for real screen pixels once, so the window and its page band agree.

    Ignored when the process already declared an awareness, which Windows then keeps.
    """
    global _physical_pixels
    if _physical_pixels or not IS_WINDOWS:
        return
    _physical_pixels = True
    _declare_apis()
    user32 = ctypes.windll.user32
    if not user32.SetProcessDpiAwarenessContext(DPI_PER_MONITOR_AWARE_V2):
        user32.SetProcessDPIAware()


def capture(
    pids: Sequence[int],
    path: Path,
    title_hint: str = "",
    css_width: float = 0.0,
    css_height: float = 0.0,
    strip_px: Optional[int] = None,
) -> Optional[WindowShot]:
    """Grab the browser window into ``path`` and report where the page sits inside it.

    ``None`` means no live window could be photographed - headless, another platform, a
    window that would not paint - and the caller keeps its viewport capture.
    """
    if not IS_WINDOWS:
        return None
    _use_physical_pixels()
    log = get_logger()
    hwnd = None
    for attempt in range(WINDOW_RETRIES):
        hwnd = window_for(pids, title_hint, css_width)
        if hwnd is not None:
            break
        time.sleep(WINDOW_SETTLE_S)
    if hwnd is None:
        log.debug("no %sx window in this browser to photograph for %s", css_width, path.name)
        return None
    band = content_band(hwnd, css_width, css_height, strip_px)
    if band is None:
        log.debug("page band unreadable in window %s for %s", hwnd, path.name)
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(PAINT_RETRIES):
        raise_window(hwnd)
        time.sleep(0.05 if attempt == 0 else PAINT_SETTLE_S)
        image = _paint(hwnd)
        if image is not None and not _band_is_flat(image, band):
            image.convert("RGB").save(path, "PNG", optimize=True)
            # the band is all the photograph really shows: a profile taller than the
            # screen is cropped at the bottom, and the report should say so by its size
            return WindowShot(path, band, css_width, band[3] * css_width / band[2])
    log.debug("window %s would not paint its page for %s", hwnd, path.name)
    return None


__all__ = [
    "WindowShot",
    "capture",
    "child_pids",
    "client_origin",
    "client_size",
    "content_band",
    "dpi_scale",
    "driver_pid",
    "measure_strip",
    "raise_window",
    "supported",
    "window_for",
    "window_rect",
]
