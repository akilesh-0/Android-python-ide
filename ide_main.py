"""Python IDE for Android, built with Kivy."""

import bisect
import builtins
import contextlib
import ctypes
import importlib.util
import json
import keyword
import linecache
import os
import queue
import re
import shutil
import sys
import threading
import time
import traceback
import io
import tokenize
import weakref
from functools import partial

from kivy.app import App
from kivy.clock import Clock
from kivy.core.text import Label as CoreLabel
from kivy.core.window import Window
from kivy.graphics import Color, Ellipse, Line, Rectangle, RoundedRectangle, Triangle
from kivy.graphics.instructions import InstructionGroup
from kivy.metrics import dp, sp
from kivy.resources import resource_find
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.button import Button
from kivy.uix.codeinput import CodeInput
from kivy.uix.floatlayout import FloatLayout
from kivy.uix.label import Label
from kivy.uix.popup import Popup
from kivy.uix.scrollview import ScrollView
from kivy.uix.splitter import Splitter
from kivy.uix.stencilview import StencilView
from kivy.uix.textinput import TextInput
from kivy.uix.widget import Widget
from kivy.utils import escape_markup, get_color_from_hex, platform
from pygments.lexers import PythonLexer
from pygments.styles import get_style_by_name

from themes import DEFAULT_THEME, THEMES, get_theme

# ----------------------------------------------------------------------
# Settings
# ----------------------------------------------------------------------
INDENT = "    "

# Output caps: keep only the tail so long-running prints can't freeze the UI
# or exceed Kivy's maximum label texture size.
MAX_CHARS = 12000
MAX_LINES = 300
FLUSH_INTERVAL = 0.1
TRUNCATED_NOTICE = "[... earlier output truncated ...]\n"

MAX_FILE_BYTES = 1024 * 1024  # refuse to open files larger than 1 MB
INVALID_NAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')

MONO_FONT = resource_find("data/fonts/RobotoMono-Regular.ttf") or "Roboto"

# ----------------------------------------------------------------------
# Theme (Dracula-inspired)
# ----------------------------------------------------------------------
def _c(hex_color):
    return get_color_from_hex(hex_color)


# Palette values are supplied by themes.py. The globals are retained because
# the existing widgets and custom canvas renderers use these shared colour names.
_ACTIVE_THEME_NAME = DEFAULT_THEME
_ACTIVE_THEME = get_theme(DEFAULT_THEME)
_ACTIVE_PAINT_WIDGETS = []


def _theme_color(role):
    return _c(_ACTIVE_THEME["colors"][role])


C_BG = _theme_color("bg")
C_BAR = _theme_color("bar")
C_PANEL = _theme_color("panel")
C_GUTTER = _theme_color("gutter")
C_BORDER = _theme_color("border")
C_TEXT = _theme_color("text")
C_MUTED = _theme_color("muted")
C_ACCENT = _theme_color("accent")
C_OUTPUT = _theme_color("output")
C_BTN = _theme_color("button")
C_RUN = _theme_color("run")
C_STOP = _theme_color("stop")
C_PRIMARY = _theme_color("primary")
C_STATUS = _theme_color("status")
DIRTY_DOT = "[color=ffb86c]\u2022[/color] "

_THEME_ROLE_CONSTANTS = {
    "bg": "C_BG", "bar": "C_BAR", "panel": "C_PANEL",
    "gutter": "C_GUTTER", "border": "C_BORDER", "text": "C_TEXT",
    "muted": "C_MUTED", "accent": "C_ACCENT", "output": "C_OUTPUT",
    "button": "C_BTN", "run": "C_RUN", "stop": "C_STOP",
    "primary": "C_PRIMARY", "status": "C_STATUS",
}


def _color_role(color):
    """Identify a shared palette colour so existing widgets can be rethemed."""
    try:
        value = tuple(round(float(part), 5) for part in color)
    except (TypeError, ValueError):
        return None
    for role, constant in _THEME_ROLE_CONSTANTS.items():
        current = globals().get(constant)
        if current is not None and value == tuple(
                round(float(part), 5) for part in current):
            return role
    return None


def _register_theme_widget(widget):
    try:
        _ACTIVE_PAINT_WIDGETS.append(weakref.ref(widget))
    except TypeError:
        pass


def pick_style():
    for name in ("dracula", "monokai"):
        try:
            get_style_by_name(name)
            return name
        except Exception:
            continue
    return "default"


# Sentinel pushed into the input queue to wake a program blocked in input().
_STOP = object()


class StopRun(BaseException):
    """Raised inside the user's program to stop it.

    Derives from BaseException so a user's `except Exception:` won't swallow it.
    """


def raise_in_thread(thread, exc_type):
    """Ask Python to raise exc_type inside another thread.

    Delivered the next time that thread executes Python bytecode, so it can't
    interrupt a long blocking call such as time.sleep(60) until it returns.
    """
    if thread is None or thread.ident is None or not thread.is_alive():
        return
    ctypes.pythonapi.PyThreadState_SetAsyncExc(
        ctypes.c_ulong(thread.ident), ctypes.py_object(exc_type)
    )


_JNI = {}


def read_ime_height():
    """Return the Android IME inset in physical pixels when available.

    Prefer WindowInsets.Type.ime() on Android 11+, and fall back to the
    visible-display-frame gap on older Android releases (including Android 10).
    A small navigation-bar inset is ignored by the caller's visibility threshold.
    Transient JNI failures are not cached as permanent failures.
    """
    if platform != "android":
        return None
    try:
        if "decor" not in _JNI:
            from jnius import autoclass
            activity = autoclass("org.kivy.android.PythonActivity").mActivity
            _JNI["decor"] = activity.getWindow().getDecorView()
            _JNI["Rect"] = autoclass("android.graphics.Rect")
            try:
                _JNI["type"] = autoclass("android.view.WindowInsets$Type")
            except Exception:
                _JNI["type"] = None

        decor = _JNI["decor"]
        ime_height = None
        if _JNI.get("type") is not None:
            try:
                insets = decor.getRootWindowInsets()
                if insets is not None:
                    ime_height = int(insets.getInsets(_JNI["type"].ime()).bottom)
            except Exception:
                ime_height = None

        # This API works on older Android versions where Type.ime() is absent.
        try:
            frame = _JNI["Rect"]()
            decor.getWindowVisibleDisplayFrame(frame)
            root_height = int(decor.getRootView().getHeight())
            frame_gap = max(0, root_height - int(frame.bottom))
            if frame_gap > dp(100):
                return frame_gap
        except Exception:
            pass

        return ime_height if ime_height is not None else None
    except Exception:
        # The Activity/decor can be temporarily unavailable during startup or
        # resume. Retry on the next poll instead of disabling IME detection.
        _JNI.pop("decor", None)
        _JNI.pop("Rect", None)
        _JNI.pop("type", None)
        return None


# ----------------------------------------------------------------------
# File helpers
# ----------------------------------------------------------------------
# ----------------------------------------------------------------------
# Shared-storage access
# ----------------------------------------------------------------------
APP_FOLDER_NAME = "Elyx"
STORAGE_SETTINGS = "storage.json"


def shared_storage_root():
    """Root of the phone's main storage (normally /storage/emulated/0)."""
    if platform == "android":
        try:
            from jnius import autoclass
            Environment = autoclass("android.os.Environment")
            return str(Environment.getExternalStorageDirectory().getAbsolutePath())
        except Exception:
            pass
        return "/storage/emulated/0"
    return os.path.expanduser("~")


def storage_access_granted():
    """True when Elyx may read and write ordinary files in shared storage."""
    if platform != "android":
        return True
    try:
        from jnius import autoclass
        if autoclass("android.os.Build$VERSION").SDK_INT >= 30:
            return bool(
                autoclass("android.os.Environment").isExternalStorageManager())
        from android.permissions import check_permission, Permission
        return bool(check_permission(Permission.READ_EXTERNAL_STORAGE)
                    and check_permission(Permission.WRITE_EXTERNAL_STORAGE))
    except Exception:
        return False


def request_android_storage_access():
    """Ask for storage access (a Settings screen on Android 11 and newer)."""
    if platform != "android":
        return
    from jnius import autoclass
    if autoclass("android.os.Build$VERSION").SDK_INT >= 30:
        activity = autoclass("org.kivy.android.PythonActivity").mActivity
        Intent = autoclass("android.content.Intent")
        Settings = autoclass("android.provider.Settings")
        Uri = autoclass("android.net.Uri")
        try:
            intent = Intent(Settings.ACTION_MANAGE_APP_ALL_FILES_ACCESS_PERMISSION)
            intent.setData(Uri.parse("package:" + activity.getPackageName()))
            activity.startActivity(intent)
        except Exception:
            activity.startActivity(
                Intent(Settings.ACTION_MANAGE_ALL_FILES_ACCESS_PERMISSION))
    else:
        from android.permissions import request_permissions, Permission
        request_permissions([Permission.READ_EXTERNAL_STORAGE,
                             Permission.WRITE_EXTERNAL_STORAGE])


def folder_is_writable(path):
    """Really write a file: some Android versions grant the permission but
    still refuse writes to shared storage, and that must not break Elyx."""
    try:
        os.makedirs(path, exist_ok=True)
        probe = os.path.join(path, ".elyx_write_test")
        with open(probe, "w") as handle:
            handle.write("ok")
        os.remove(probe)
        return True
    except OSError:
        return False


def load_storage_settings(directory):
    try:
        with open(os.path.join(directory, STORAGE_SETTINGS), "r",
                  encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_storage_settings(directory, data):
    try:
        with open(os.path.join(directory, STORAGE_SETTINGS), "w",
                  encoding="utf-8") as handle:
            json.dump(data, handle)
    except OSError:
        pass


def friendly_path(path):
    """Show shared-storage paths the way people think of them."""
    root = shared_storage_root()
    if path == root:
        return "Internal storage"
    if path.startswith(root + os.sep):
        return "Internal storage" + path[len(root):]
    return path


def list_subfolders(path):
    """Visible sub-folders of `path`, sorted; symlinks and hidden ones skipped."""
    names = []
    try:
        with os.scandir(path) as iterator:
            for entry in iterator:
                if (not entry.name.startswith(".")
                        and entry.is_dir(follow_symlinks=False)):
                    names.append(entry.name)
    except OSError:
        return []
    return sorted(names, key=str.lower)


def move_tree(source, target):
    """Move files from `source` into `target` without overwriting anything.

    Returns (moved, skipped). A file only leaves `source` after the copy has
    been verified, so nothing is lost if a copy fails part-way.
    """
    moved = skipped = 0
    for folder, dirs, files in os.walk(source):
        dirs[:] = [name for name in dirs if name != "__pycache__"]
        relative = os.path.relpath(folder, source)
        destination = target if relative == "." else os.path.join(target, relative)
        os.makedirs(destination, exist_ok=True)
        for name in files:
            origin = os.path.join(folder, name)
            copy = os.path.join(destination, name)
            if os.path.exists(copy):
                skipped += 1
                continue
            try:
                shutil.copy2(origin, copy)
                if os.path.getsize(copy) == os.path.getsize(origin):
                    os.remove(origin)
                    moved += 1
                else:
                    os.remove(copy)
                    skipped += 1
            except OSError:
                skipped += 1
    for folder, _dirs, _files in os.walk(source, topdown=False):
        if folder != source:
            try:
                os.rmdir(folder)
            except OSError:
                pass
    return moved, skipped


def import_turtle_engine():
    """Import the turtle engine wherever its files ended up.

    Normally it is a ``turtle_engine/`` folder next to main.py. If the files
    were copied loose next to main.py, or into a folder with another name,
    that still works: any folder holding the engine's __init__.py and
    turtle_*.py files is loaded as the ``turtle_engine`` package.
    """
    existing = sys.modules.get("turtle_engine")
    if existing is not None:
        return existing
    try:
        import turtle_engine
        return turtle_engine
    except ImportError:
        pass

    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [here]
    try:
        candidates += [
            os.path.join(here, name) for name in sorted(os.listdir(here))
            if os.path.isdir(os.path.join(here, name))
        ]
    except OSError:
        pass
    for folder in candidates:
        if all(os.path.isfile(os.path.join(folder, name)) for name in
               ("__init__.py", "turtle_core.py", "turtle_api.py",
                "turtle_commands.py", "turtle_renderer.py", "turtle_preview.py")):
            spec = importlib.util.spec_from_file_location(
                "turtle_engine", os.path.join(folder, "__init__.py"),
                submodule_search_locations=[folder])
            module = importlib.util.module_from_spec(spec)
            sys.modules["turtle_engine"] = module
            try:
                spec.loader.exec_module(module)
            except BaseException:
                sys.modules.pop("turtle_engine", None)
                raise
            return module
    raise ModuleNotFoundError(
        "turtle engine files not found next to main.py (looked in %s)" % here)


def clean_filename(name):
    """Validate a user-typed file name and make sure it ends with .py."""
    name = name.strip()
    if not name or name in (".", ".."):
        raise ValueError("Please enter a file name.")
    if INVALID_NAME_CHARS.search(name):
        raise ValueError('A name cannot contain / \\ : * ? " < > |')
    if not name.lower().endswith(".py"):
        name += ".py"
    return name


def read_text_file(path):
    if os.path.getsize(path) > MAX_FILE_BYTES:
        raise ValueError("This file is larger than 1 MB.")
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


def write_text_file(path, text):
    """Write atomically so a crash can't leave a half-written file."""
    temp_path = path + ".tmp"
    with open(temp_path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    os.replace(temp_path, path)


def format_size(size):
    if size < 1024:
        return f"{size} B"
    return f"{size / 1024:.1f} KB"


def clean_explorer_name(name):
    """Validate a single project item name (file or directory component)."""
    name = str(name).strip()
    if not name or name in (".", ".."):
        raise ValueError("Enter a valid name.")
    if len(name) > 180:
        raise ValueError("Names must be 180 characters or fewer.")
    if INVALID_NAME_CHARS.search(name):
        raise ValueError('A name cannot contain / \\: * ? " < > | or control characters.')
    if name.endswith((".", " ")):
        raise ValueError("Names cannot end with a dot or space.")
    return name


def is_path_inside(root, path, allow_root=True):
    """Return whether path resolves inside root without following outside links."""
    root = os.path.realpath(os.path.abspath(root))
    path = os.path.realpath(os.path.abspath(path))
    try:
        common = os.path.commonpath((root, path))
    except (ValueError, OSError):
        return False
    if common != root:
        return False
    return allow_root or path != root


# ----------------------------------------------------------------------
# Reusable widgets
# ----------------------------------------------------------------------
def paint(widget, color):
    """Give a widget a theme-aware solid background colour."""
    role = _color_role(color)
    with widget.canvas.before:
        color_instruction = Color(*color)
        rect = Rectangle(pos=widget.pos, size=widget.size)
    widget._elyx_bg_role = role
    widget._elyx_bg_instruction = color_instruction
    _register_theme_widget(widget)
    widget.bind(
        pos=lambda w, v: setattr(rect, "pos", v),
        size=lambda w, v: setattr(rect, "size", v),
    )


def divider():
    line = Label(size_hint_y=None, height=dp(1))
    paint(line, C_BORDER)
    return line


def make_label(text="", size=12, color=C_TEXT, halign="left", valign="middle",
               bold=False, markup=False, **kwargs):
    label = Label(
        text=text,
        font_size=sp(size),
        color=color,
        halign=halign,
        valign=valign,
        bold=bold,
        markup=markup,
        **kwargs,
    )
    label._elyx_fg_role = _color_role(color)
    _register_theme_widget(label)
    label.bind(size=lambda widget, value: setattr(widget, "text_size", value))
    return label


class FlatButton(Button):
    """Flat, solid-colour button with pressed and disabled states."""

    def __init__(self, bg=C_BTN, fg=C_TEXT, **kwargs):
        kwargs.setdefault("background_normal", "")
        kwargs.setdefault("background_down", "")
        kwargs.setdefault("background_disabled_normal", "")
        kwargs.setdefault("background_disabled_down", "")
        kwargs.setdefault("font_size", sp(13))
        super().__init__(**kwargs)
        self.bg = bg
        self.color = fg
        self._elyx_bg_role = _color_role(bg)
        self._elyx_fg_role = _color_role(fg)
        _register_theme_widget(self)
        self.disabled_color = (fg[0], fg[1], fg[2], 0.4)
        self.bind(state=self._refresh, disabled=self._refresh)
        self._refresh()

    def _refresh(self, *args):
        r, g, b, a = self.bg
        if self.disabled:
            self.background_color = (r, g, b, 0.5)
        elif self.state == "down":
            self.background_color = (
                min(1, r + 0.14), min(1, g + 0.14), min(1, b + 0.14), a
            )
        else:
            self.background_color = self.bg


# Icon sheet (icons.png beside this file): white icons, tinted to the theme.
ICON_NAMES = (
    "menu play stop folder folder-open folder-plus file file-plus file-code save pencil trash send x check arrow-right arrow-up arrow-down search arrow-left undo redo refresh terminal select-all palette text cut copy clipboard sync import plus"
).split()
ICON_ALIASES = {"rename": "pencil", "close": "x", "up": "arrow-up",
                "down": "arrow-down", "back": "arrow-left"}
_ICON_CACHE = {}


def icon_texture(name):
    """Return the image for an icon, or None to fall back to line drawing."""
    name = ICON_ALIASES.get(name, name)
    if "sheet" not in _ICON_CACHE:
        try:
            from kivy.core.image import Image as CoreImage
            path = os.path.join(
                os.path.dirname(os.path.abspath(__file__)), "icons.png")
            _ICON_CACHE["sheet"] = CoreImage(path).texture
        except Exception:
            _ICON_CACHE["sheet"] = None
    sheet = _ICON_CACHE["sheet"]
    if sheet is None or name not in ICON_NAMES:
        return None
    if name not in _ICON_CACHE:
        cell = sheet.width // 8
        index = ICON_NAMES.index(name)
        # Kivy counts texture y from the bottom of the image.
        _ICON_CACHE[name] = sheet.get_region(
            index % 8 * cell, sheet.height - (index // 8 + 1) * cell,
            cell, cell)
    return _ICON_CACHE[name]


class IconButton(FlatButton):
    """Flat button with a light-weight vector icon and optional clear label."""

    def __init__(self, icon, label=None, **kwargs):
        text = kwargs.pop("text", "")
        if text:
            # Reserve a distinct icon gutter so the icon never sits on top of
            # the label, including on narrow Android popup rows.
            kwargs.setdefault("halign", "left")
            kwargs.setdefault("padding", [dp(42), 0])
        super().__init__(text=text, **kwargs)
        self.icon = icon
        # Kept as descriptive metadata for future accessibility integration.
        self.accessibility_label = label or text or icon.replace("-", " ").title()
        self.bind(pos=self._draw_icon, size=self._draw_icon,
                  disabled=self._draw_icon, color=self._draw_icon,
                  padding=self._draw_icon)
        self._draw_icon()

    def _draw_icon(self, *args):
        self.canvas.after.clear()
        # Labelled buttons have a fixed icon gutter; icon-only buttons are
        # always centered in their available area.
        cx = self.x + dp(18) if self.text else self.center_x
        cy = self.center_y
        size = min(self.height * 0.28, dp(9))
        if size <= 0:
            return
        left, right = cx - size, cx + size
        bottom, top = cy - size, cy + size
        alpha = 0.38 if self.disabled else 1.0
        rgb = self.color[:3]
        # Keep vector strokes crisp but noticeably lighter on high-density
        # Android screens. Every icon branch below inherits this base width.
        weight = max(0.75, dp(1.0))

        texture = icon_texture(self.icon)
        if texture is not None:
            side = int(round(size * 2.4))
            with self.canvas.after:
                Color(rgb[0], rgb[1], rgb[2], alpha)
                Rectangle(texture=texture, size=(side, side),
                          pos=(int(cx - side / 2), int(cy - side / 2)))
            return

        def stroke(points, close=False, width=weight):
            Line(points=points, close=close, width=width)

        def filled_rect(x, y, w, h):
            Rectangle(pos=(x, y), size=(w, h))

        with self.canvas.after:
            Color(rgb[0], rgb[1], rgb[2], alpha)
            icon = self.icon

            if icon == "menu":
                for y in (cy + size * 0.65, cy, cy - size * 0.65):
                    stroke([cx - size, y, cx + size, y], width=weight * 1.2)
            elif icon == "play":
                # Slim outlined play mark: smaller visual footprint and no
                # heavy filled triangle competing with the toolbar.
                stroke([cx - size * 0.62, cy - size * 0.82,
                        cx - size * 0.62, cy + size * 0.82,
                        cx + size * 0.78, cy,
                        cx - size * 0.62, cy - size * 0.82],
                       width=weight * 1.15)
            elif icon == "stop":
                # Compact outlined stop square to match the light play mark.
                box = size * 0.62
                stroke([cx - box, cy - box,
                        cx - box, cy + box,
                        cx + box, cy + box,
                        cx + box, cy - box],
                       close=True, width=weight * 1.15)
            elif icon in ("folder", "folder-open", "folder-plus"):
                if icon == "folder-open":
                    stroke([left, cy + size * 0.35,
                            cx - size * 0.25, cy + size * 0.35,
                            right, cy - size * 0.28,
                            cx + size * 0.70, bottom,
                            left, bottom], close=True)
                    stroke([left, cy + size * 0.35, left, cy + size * 0.75,
                            cx - size * 0.25, cy + size * 0.75,
                            cx - size * 0.05, cy + size * 0.48])
                else:
                    stroke([left, bottom, left, cy + size * 0.42,
                            cx - size * 0.28, cy + size * 0.42,
                            cx - size * 0.05, top,
                            right, top, right, bottom], close=True)
                if icon == "folder-plus":
                    stroke([cx + size * 0.35, cy - size * 0.05,
                            cx + size * 0.35, cy - size * 0.78], width=weight * 1.25)
                    stroke([cx, cy - size * 0.42,
                            cx + size * 0.70, cy - size * 0.42], width=weight * 1.25)
            elif icon in ("file", "file-plus", "file-code"):
                stroke([cx - size * 0.62, bottom,
                        cx - size * 0.62, top,
                        cx + size * 0.20, top,
                        right, cy + size * 0.35,
                        right, bottom], close=True)
                stroke([cx + size * 0.20, top,
                        cx + size * 0.20, cy + size * 0.35,
                        right, cy + size * 0.35])
                if icon == "file-plus":
                    stroke([cx - size * 0.30, cy - size * 0.25,
                            cx + size * 0.62, cy - size * 0.25])
                    stroke([cx + size * 0.16, cy - size * 0.70,
                            cx + size * 0.16, cy + size * 0.18])
                elif icon == "file-code":
                    stroke([cx - size * 0.35, cy - size * 0.12,
                            cx - size * 0.55, cy - size * 0.30,
                            cx - size * 0.35, cy - size * 0.50])
                    stroke([cx + size * 0.22, cy - size * 0.12,
                            cx + size * 0.42, cy - size * 0.30,
                            cx + size * 0.22, cy - size * 0.50])
            elif icon == "save":
                stroke([left, bottom, left, top, right, top, right, bottom], close=True)
                stroke([cx - size * 0.48, top,
                        cx - size * 0.48, cy + size * 0.22,
                        cx + size * 0.48, cy + size * 0.22,
                        cx + size * 0.48, top])
                stroke([cx - size * 0.48, bottom,
                        cx - size * 0.48, cy - size * 0.30,
                        cx + size * 0.48, cy - size * 0.30,
                        cx + size * 0.48, bottom])
            elif icon in ("pencil", "rename"):
                stroke([cx - size * 0.82, cy - size * 0.72,
                        cx + size * 0.52, cy + size * 0.62,
                        cx + size * 0.86, cy + size * 0.28,
                        cx - size * 0.48, cy - size * 1.06])
                stroke([cx - size * 0.98, cy - size * 0.95,
                        cx - size * 0.82, cy - size * 0.72,
                        cx - size * 0.48, cy - size * 1.06])
            elif icon == "trash":
                stroke([cx - size * 0.62, cy + size * 0.55,
                        cx - size * 0.50, bottom,
                        cx + size * 0.50, bottom,
                        cx + size * 0.62, cy + size * 0.55], close=True)
                stroke([cx - size * 0.82, cy + size * 0.68,
                        cx + size * 0.82, cy + size * 0.68])
                stroke([cx - size * 0.30, top,
                        cx + size * 0.30, top])
                stroke([cx - size * 0.20, cy + size * 0.38,
                        cx - size * 0.12, cy - size * 0.55])
                stroke([cx + size * 0.20, cy + size * 0.38,
                        cx + size * 0.12, cy - size * 0.55])
            elif icon == "send":
                stroke([left, cy, right, top,
                        cx + size * 0.22, bottom,
                        cx - size * 0.05, cy - size * 0.08,
                        left, cy], close=True)
                stroke([cx - size * 0.05, cy - size * 0.08,
                        right, top])
            elif icon in ("x", "close"):
                stroke([left * 0 + cx - size * 0.68, cy - size * 0.68,
                        cx + size * 0.68, cy + size * 0.68], width=weight * 1.25)
                stroke([cx - size * 0.68, cy + size * 0.68,
                        cx + size * 0.68, cy - size * 0.68], width=weight * 1.25)
            elif icon == "check":
                stroke([cx - size * 0.82, cy,
                        cx - size * 0.20, cy - size * 0.62,
                        cx + size * 0.88, cy + size * 0.72], width=weight * 1.3)
            elif icon == "arrow-right":
                stroke([cx - size * 0.88, cy, cx + size * 0.78, cy])
                stroke([cx + size * 0.18, cy + size * 0.68,
                        cx + size * 0.88, cy,
                        cx + size * 0.18, cy - size * 0.68])
            elif icon in ("arrow-up", "up"):
                stroke([cx, bottom, cx, top])
                stroke([cx - size * 0.68, cy + size * 0.30,
                        cx, top, cx + size * 0.68, cy + size * 0.30])
            elif icon in ("arrow-down", "down"):
                stroke([cx, bottom, cx, top])
                stroke([cx - size * 0.68, cy - size * 0.30,
                        cx, bottom, cx + size * 0.68, cy - size * 0.30])
            elif icon == "search":
                lens_r = size * 0.62
                lens_x, lens_y = cx - size * 0.18, cy + size * 0.18
                Line(circle=(lens_x, lens_y, lens_r), width=weight * 1.15)
                stroke([lens_x + lens_r * 0.72, lens_y - lens_r * 0.72,
                        cx + size * 0.85, cy - size * 0.85],
                       width=weight * 1.35)
            elif icon in ("arrow-left", "back"):
                stroke([cx + size * 0.88, cy, cx - size * 0.78, cy])
                stroke([cx - size * 0.18, cy + size * 0.68,
                        cx - size * 0.88, cy,
                        cx - size * 0.18, cy - size * 0.68])
            elif icon in ("undo", "redo"):
                f = -1 if icon == "redo" else 1   # redo is the mirror image
                stroke([cx - f * size * 0.50, cy + size * 0.78,
                        cx - f * size * 0.90, cy + size * 0.38,
                        cx - f * size * 0.50, cy - size * 0.02])
                stroke([cx - f * size * 0.90, cy + size * 0.38,
                        cx + f * size * 0.35, cy + size * 0.38,
                        cx + f * size * 0.82, cy + size * 0.02,
                        cx + f * size * 0.82, cy - size * 0.36,
                        cx + f * size * 0.35, cy - size * 0.76,
                        cx - f * size * 0.30, cy - size * 0.76])
            elif icon == "refresh":
                stroke([cx + size * 0.68, cy + size * 0.35,
                        cx + size * 0.68, top,
                        cx - size * 0.05, top,
                        cx - size * 0.72, cy + size * 0.35,
                        cx - size * 0.72, cy - size * 0.32,
                        cx - size * 0.20, bottom])
                stroke([cx - size * 0.72, cy - size * 0.35,
                        cx - size * 0.72, bottom,
                        cx + size * 0.05, bottom,
                        cx + size * 0.72, cy - size * 0.35,
                        cx + size * 0.72, cy + size * 0.32,
                        cx + size * 0.20, top])
            elif icon == "terminal":
                stroke([left, bottom, left, top, right, top, right, bottom], close=True)
                stroke([cx - size * 0.62, cy + size * 0.25,
                        cx - size * 0.25, cy - size * 0.06,
                        cx - size * 0.62, cy - size * 0.38])
                stroke([cx - size * 0.05, cy - size * 0.43,
                        cx + size * 0.52, cy - size * 0.43])
            elif icon == "select-all":
                # Four corner brackets communicate a selection region.
                for sx, sy in ((-1, -1), (-1, 1), (1, -1), (1, 1)):
                    x = cx + sx * size * 0.72
                    y = cy + sy * size * 0.72
                    stroke([x, y - sy * size * 0.28,
                            x, y, x - sx * size * 0.28, y])
            elif icon == "palette":
                Line(circle=(cx, cy, size * 0.82), width=weight * 1.1)
                for ox, oy in ((-0.32, 0.28), (0.20, 0.38), (0.47, -0.08),
                               (0.02, -0.43)):
                    Ellipse(pos=(cx + ox * size - size * 0.12,
                                 cy + oy * size - size * 0.12),
                            size=(size * 0.24, size * 0.24))
            elif icon == "text":
                stroke([cx - size * 0.68, top,
                        cx + size * 0.68, top])
                stroke([cx, top, cx, bottom])
                stroke([cx - size * 0.42, bottom,
                        cx + size * 0.42, bottom])
            elif icon == "cut":
                for loop_y in (cy + size * 0.40, cy - size * 0.40):
                    rr = size * 0.25
                    stroke([cx - size * 0.62, loop_y + rr,
                            cx - size * 0.38, loop_y + rr * 0.72,
                            cx - size * 0.30, loop_y,
                            cx - size * 0.38, loop_y - rr * 0.72,
                            cx - size * 0.62, loop_y - rr,
                            cx - size * 0.86, loop_y - rr * 0.72,
                            cx - size * 0.94, loop_y,
                            cx - size * 0.86, loop_y + rr * 0.72], close=True)
                stroke([cx - size * 0.36, cy + size * 0.30,
                        cx + size * 0.84, cy - size * 0.74])
                stroke([cx - size * 0.36, cy - size * 0.42,
                        cx + size * 0.84, cy + size * 0.74])
            elif icon == "copy":
                stroke([cx - size * 0.42, cy - size * 0.55,
                        cx - size * 0.42, top,
                        right, top, right, cy + size * 0.20], close=True)
                stroke([cx - size * 0.82, bottom,
                        cx - size * 0.82, cy + size * 0.48,
                        cx + size * 0.22, cy + size * 0.48,
                        cx + size * 0.22, bottom], close=True)
            elif icon == "clipboard":
                stroke([cx - size * 0.70, bottom,
                        cx - size * 0.70, cy + size * 0.62,
                        cx - size * 0.30, cy + size * 0.62,
                        cx - size * 0.18, top,
                        cx + size * 0.18, top,
                        cx + size * 0.30, cy + size * 0.62,
                        cx + size * 0.70, cy + size * 0.62,
                        cx + size * 0.70, bottom], close=True)
                stroke([cx - size * 0.36, cy + size * 0.05,
                        cx + size * 0.36, cy + size * 0.05])
                stroke([cx - size * 0.36, cy - size * 0.35,
                        cx + size * 0.36, cy - size * 0.35])
            elif icon == "sync":
                stroke([cx - size * 0.80, cy + size * 0.25,
                        cx + size * 0.58, cy + size * 0.25,
                        cx + size * 0.28, cy + size * 0.58])
                stroke([cx + size * 0.80, cy - size * 0.25,
                        cx - size * 0.58, cy - size * 0.25,
                        cx - size * 0.28, cy - size * 0.58])
            elif icon == "import":
                stroke([cx, top, cx, cy - size * 0.12])
                stroke([cx - size * 0.55, cy + size * 0.38,
                        cx, cy - size * 0.18,
                        cx + size * 0.55, cy + size * 0.38])
                stroke([left, cy - size * 0.45,
                        left, bottom, right, bottom,
                        right, cy - size * 0.45])
            elif icon == "plus":
                stroke([cx - size * 0.78, cy, cx + size * 0.78, cy], width=weight * 1.25)
                stroke([cx, cy - size * 0.78, cx, cy + size * 0.78], width=weight * 1.25)
            else:
                # Unknown icon names get a clear neutral dot rather than a
                # misleading icon or a blank control.
                Ellipse(pos=(cx - size * 0.22, cy - size * 0.22),
                        size=(size * 0.44, size * 0.44))


class ConsoleStream:
    """File-like object that replaces sys.stdout / sys.stderr.

    Writes from the running program's thread go to the IDE console; writes from
    any other thread (Kivy itself, abandoned programs) go to the original stream.
    """

    encoding = "utf-8"
    errors = "replace"

    def __init__(self, app, fallback):
        self.app = app
        self.fallback = fallback

    def write(self, text):
        if not text:
            return 0
        if threading.current_thread() is self.app.worker:
            self.app.append_output(text)
        elif self.fallback is not None:
            try:
                self.fallback.write(text)
            except Exception:
                pass
        return len(text)

    def writelines(self, lines):
        for line in lines:
            self.write(line)

    def flush(self):
        pass

    def isatty(self):
        return False

    def writable(self):
        return True


class FdCapture:
    """Capture C-level writes to stdout/stderr while a program runs.

    Python's print() and tracebacks are already routed by ConsoleStream; this
    also catches output written by native code (SDL, pygame internals).
    """

    def __init__(self, sink):
        self.sink = sink
        self.saved = {}
        self.read_fd = None
        self.thread = None

    def start(self):
        if self.thread is not None:
            return
        try:
            read_fd, write_fd = os.pipe()
        except OSError:
            return
        for fd in (1, 2):
            try:
                self.saved[fd] = os.dup(fd)
                os.dup2(write_fd, fd)
            except OSError:
                self.saved.pop(fd, None)
        os.close(write_fd)
        if not self.saved:
            os.close(read_fd)
            return
        self.read_fd = read_fd
        self.thread = threading.Thread(target=self._pump, daemon=True)
        self.thread.start()

    def _pump(self):
        import codecs
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        while True:
            try:
                data = os.read(self.read_fd, 4096)
            except OSError:
                break
            if not data:
                break
            text = decoder.decode(data)
            if text:
                self.sink(text)

    def stop(self):
        if self.thread is None:
            return
        try:
            ctypes.CDLL(None).fflush(None)  # flush C stdio buffers
        except Exception:
            pass
        for fd, saved in self.saved.items():
            try:
                os.dup2(saved, fd)
            except OSError:
                pass
            try:
                os.close(saved)
            except OSError:
                pass
        self.saved = {}
        self.thread.join(1.0)
        if not self.thread.is_alive():
            try:
                os.close(self.read_fd)
            except OSError:
                pass
        self.thread = None
        self.read_fd = None


class TurtleOverlay(FloatLayout):
    """Opaque full-screen host for the turtle preview.

    It paints its own background and swallows every touch so nothing leaks
    through to the editor underneath.
    """

    def __init__(self, content, **kwargs):
        super().__init__(**kwargs)
        with self.canvas.before:
            Color(0.09, 0.10, 0.14, 1)
            self._bg = Rectangle(pos=self.pos, size=self.size)
        self.bind(pos=self._sync_bg, size=self._sync_bg)
        self.add_widget(content)

    def _sync_bg(self, *_args):
        self._bg.pos = self.pos
        self._bg.size = self.size

    def on_touch_down(self, touch):
        super().on_touch_down(touch)
        return True

    def on_touch_move(self, touch):
        super().on_touch_move(touch)
        return True

    def on_touch_up(self, touch):
        super().on_touch_up(touch)
        return True


HOLD_SECONDS = 0.5  # press-and-hold selects a word on touch screens


class SmartCodeInput(CodeInput):
    """Python editor with smart indentation and its own touch scrolling.

    A quick tap places the cursor and opens the keyboard. Dragging scrolls in
    both directions (with a little momentum) without touching the keyboard.
    Press-and-hold selects the word under the finger; SelectionHandles then
    lets the user drag either end, and the edit bar offers cut/copy/paste.
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._keyboard_retry_pending = False
        # Set by the app: handle overlay and tap / long-press listeners.
        self.ide_handles = None
        self.tap_listener = None
        self.long_press_listener = None
        self.ide_rows = 1
        self.ide_cols = 0
        self.ide_vel = [0, 0]
        self.ide_fling = None
        label = CoreLabel(text="0", font_size=self.font_size,
                          font_name=self.font_name)
        label.refresh()
        self.ide_char_w = label.texture.width
        self.bind(text=self._ide_text_stats)
        self._ide_text_stats(self, self.text)

    # -- smart indentation ---------------------------------------------
    def paste(self):
        """Paste straight from the Android clipboard.

        Pasting through the keyboard's own clipboard panel goes via SDL's text
        input, which can mangle multi-line text; this path doesn't.
        """
        try:
            from kivy.core.clipboard import Clipboard
            data = Clipboard.paste()
        except Exception:
            data = ""
        if not data:
            return
        try:
            self._hide_cut_copy_paste()
        except Exception:
            pass
        self.delete_selection()
        # Pasted text must be inserted literally: don't create extra bracket
        # pairs when a clipboard block happens to contain a single delimiter.
        self._is_pasting = True
        try:
            self.insert_text(data)
        finally:
            self._is_pasting = False

    def insert_text(self, substring, from_undo=False):
        if substring:
            # Normalise line endings, tabs and stray NUL characters.
            substring = (substring.replace("\r\n", "\n").replace("\r", "\n")
                         .replace("\t", INDENT).replace("\x00", ""))
        if not substring:
            return

        # Smart indentation only for a single Enter keypress, not for paste.
        if substring == "\n":
            lines = self.text.split("\n")
            row = min(self.cursor_row, len(lines) - 1)
            col = self.cursor_col
            line_prefix = lines[row][:col]
            indent = line_prefix[:len(line_prefix) - len(line_prefix.lstrip(" \t"))]

            if line_prefix.rstrip().endswith(":"):
                indent += INDENT
            elif not line_prefix.strip() and indent:
                # Dedent one level when pressing Enter on a blank indented line.
                if indent.endswith(INDENT):
                    indent = indent[:-len(INDENT)]
                elif indent.endswith("\t"):
                    indent = indent[:-1]

            super().insert_text("\n" + indent, from_undo=from_undo)
            return

        # Complete pairs from the normal keyboard as well as the symbol bar.
        # Only handle a single typed character: multi-character IME input and
        # clipboard blocks must pass through unchanged.
        if (len(substring) == 1 and not from_undo
                and not getattr(self, "_is_pasting", False)):
            char = substring
            # TextInput.selection is an internal state object and can be truthy
            # even when no visible text is selected. Use the selected text itself.
            has_selection = bool(self.selection_text)
            try:
                cursor_index = self.cursor_index()
                previous_char = self.text[cursor_index - 1:cursor_index]
                next_char = self.text[cursor_index:cursor_index + 1]
            except Exception:
                previous_char = ""
                next_char = ""

            # Typing an existing closer moves over it instead of duplicating it.
            if not has_selection and char in PAIRS.values() and next_char == char:
                self.do_cursor_movement("cursor_right")
                return

            if char in PAIRS:
                # Apostrophes inside words (for example, don't) are ordinary
                # characters, not the start of a quoted string. A quote escaped
                # by a backslash should also be inserted literally.
                if (char in ("'", '"') and not has_selection
                        and (previous_char == "\\"
                             or previous_char == "_"
                             or previous_char.isalnum())):
                    super().insert_text(char, from_undo=from_undo)
                    return

                # Reuse a matching closer already at the cursor. Otherwise add
                # a new closer. Selected text is wrapped by the pair.
                closing = PAIRS[char]
                if not has_selection and next_char == closing:
                    super().insert_text(char, from_undo=from_undo)
                    return

                selected_text = self.selection_text if has_selection else ""
                super().insert_text(char + selected_text + closing,
                                    from_undo=from_undo)
                self.do_cursor_movement("cursor_left")
                return

        super().insert_text(substring, from_undo=from_undo)

    def ensure_soft_keyboard(self, dt=0):
        """Retry one Android keyboard request if a tap left the editor focused
        but Kivy did not acquire a keyboard object.
        """
        if platform != "android" or not self.focus or self._keyboard_retry_pending:
            return
        if self.selection_text:
            return   # toggling focus would clear the selection being edited
        try:
            keyboard = self.keyboard
        except Exception:
            keyboard = None
        if keyboard is not None:
            return

        self._keyboard_retry_pending = True
        self.focus = False
        Clock.schedule_once(self._restore_soft_keyboard_focus, 0.08)

    def _restore_soft_keyboard_focus(self, dt):
        self.focus = True
        self._keyboard_retry_pending = False

    # -- scrolling -----------------------------------------------------
    def _ide_text_stats(self, instance, value):
        self.ide_rows = value.count("\n") + 1
        self.ide_cols = max(map(len, value.split("\n")))

    def _max_scroll_y(self):
        dy = self.line_height + self.line_spacing
        content = self.ide_rows * dy + self.padding[1] + self.padding[3]
        # Allow scrolling until only ~2 lines remain visible at the top.
        return max(0, content - dy * 2)

    def _max_scroll_x(self):
        content = (self.ide_cols * self.ide_char_w
                   + self.padding[0] + self.padding[2] + dp(24))
        return max(0, content - self.width)

    def _scroll_by(self, dx, dy):
        """Scroll by a finger movement; returns True if anything moved."""
        new_x = min(max(self.scroll_x - dx, 0), self._max_scroll_x())
        new_y = min(max(self.scroll_y + dy, 0), self._max_scroll_y())
        moved = new_x != self.scroll_x or new_y != self.scroll_y
        self.scroll_x = new_x
        self.scroll_y = new_y
        if moved:
            self._redraw_text()
        return moved

    def reveal(self, row, col, length=0):
        """Scroll so text at (row, col) is comfortably on screen.

        Used by find / go to line. Nothing moves if the spot is already
        well inside the view.
        """
        dy = self.line_height + self.line_spacing
        if dy <= 0 or self.height <= 0:
            return
        lines = self.text.split("\n")
        row = max(0, min(row, len(lines) - 1))
        line = lines[row]
        col = max(0, min(col, len(line)))
        tab_width = max(1, int(getattr(self, "tab_width", 4) or 4))
        visual_start = len(line[:col].expandtabs(tab_width))
        visual_end = len(line[:col + max(0, length)].expandtabs(tab_width))
        pad_left, pad_top = self.padding[0], self.padding[1]

        # Vertical: distance from the widget's top edge to the row's top.
        rel_y = pad_top + row * dy - self.scroll_y
        margin_y = dy * 1.5
        if rel_y < margin_y or rel_y + dy > self.height - margin_y:
            target = pad_top + row * dy - (self.height / 2 - dy / 2)
            self.scroll_y = min(max(target, 0), self._max_scroll_y())

        # Horizontal: keep the match inside the visible width.
        start_x = pad_left + visual_start * self.ide_char_w - self.scroll_x
        end_x = pad_left + visual_end * self.ide_char_w - self.scroll_x
        if start_x < dp(12) or end_x > self.width - dp(24):
            target_x = pad_left + visual_start * self.ide_char_w - self.width * 0.25
            self.scroll_x = min(max(target_x, 0), self._max_scroll_x())
        self._redraw_text()

    def _redraw_text(self):
        # TextInput doesn't redraw its text when scroll_x/scroll_y are set from
        # outside, so the numbers moved but the text stayed. Ask it to redraw.
        try:
            self._trigger_update_graphics()
        except Exception:
            try:
                self._update_graphics()
            except Exception:
                pass

    def _start_fling(self):
        if abs(self.ide_vel[0]) + abs(self.ide_vel[1]) < dp(3):
            return
        self._stop_fling()
        self.ide_fling = Clock.schedule_interval(self._fling_step, 1 / 60.0)

    def _stop_fling(self):
        if self.ide_fling is not None:
            self.ide_fling.cancel()
            self.ide_fling = None

    def _fling_step(self, dt):
        vx, vy = self.ide_vel
        if (abs(vx) < 0.5 and abs(vy) < 0.5) or not self._scroll_by(vx, vy):
            self._stop_fling()
            return
        self.ide_vel = [vx * 0.94, vy * 0.94]

    # -- touch handling ------------------------------------------------
    def on_touch_down(self, touch):
        if not self.collide_point(*touch.pos):
            return super().on_touch_down(touch)
        if str(getattr(touch, "button", "left")).startswith("scroll"):
            return super().on_touch_down(touch)  # desktop mouse wheel

        self._stop_fling()
        touch.grab(self)
        touch.ud["ide_mode"] = "pending"
        touch.ud["ide_start"] = touch.pos
        touch.ud["ide_axis"] = None
        touch.ud["ide_hold"] = Clock.schedule_once(
            partial(self._hold_touch, touch), HOLD_SECONDS)
        return True

    def _hold_touch(self, touch, dt):
        # A stationary long press selects the word under the finger.
        #
        # Elyx handles this whole gesture itself. Handing the held touch to
        # Kivy made it start its own selection and focus handling, and its
        # touch-up then wiped the word we had just selected, so the selection
        # and edit bar vanished the moment the finger lifted.
        if touch.ud.get("ide_mode") != "pending":
            return
        touch.ud["ide_mode"] = "longpress"
        touch.ud["ide_hold_pos"] = tuple(touch.pos)
        touch.ud["ide_long_done"] = False
        self.focus = True   # first: Kivy clears the selection when focus changes
        touch.ud["ide_finish"] = Clock.schedule_once(
            partial(self._finish_long_press, touch), 0.08)

    def _finish_long_press(self, touch, dt=0):
        if touch.ud.get("ide_long_done"):
            return
        touch.ud["ide_long_done"] = True
        if self.select_word_at_touch(*touch.ud["ide_hold_pos"]):
            touch.ud["ide_anchor"] = self._selection_span()
        elif self.long_press_listener is not None:
            self.long_press_listener()   # nothing to select: offer edit tools

    def _selection_span(self):
        """(start, end) of the current selection, or None."""
        if not self.selection_text:
            return None
        try:
            first, last = self.selection_from, self.selection_to
        except Exception:
            first, last = self._selection_from, self._selection_to
        return (min(first, last), max(first, last))

    def _cursor_index_at_touch(self, x, y):
        """Translate a screen touch into a safe index in the editor text."""
        try:
            col, row = self.get_cursor_from_xy(x, y)
            lines = self.text.split("\n")
            row = max(0, min(int(row), len(lines) - 1))
            col = max(0, min(int(col), len(lines[row])))
            return sum(len(line) + 1 for line in lines[:row]) + col
        except Exception:
            return self.cursor_index()

    def select_word_at_touch(self, x, y):
        """Place the cursor at a long-press location and select its word."""
        if not self.text:
            return False
        try:
            index = self._cursor_index_at_touch(x, y)
            # Set the actual editor cursor before selecting, so the selection
            # starts where the user pressed rather than at an older cursor.
            lines = self.text.split("\n")
            remaining = index
            row = 0
            while row < len(lines) - 1 and remaining > len(lines[row]):
                remaining -= len(lines[row]) + 1
                row += 1
            self.cursor = (min(remaining, len(lines[row])), row)
            return self.select_word_at_cursor()
        except Exception:
            return self.select_word_at_cursor()

    def select_word_at_cursor(self):
        """Select the identifier/word under the current editor cursor."""
        text = self.text
        if not text:
            return False
        try:
            index = self.cursor_index()
        except Exception:
            return False
        index = max(0, min(index, len(text) - 1))

        def is_word_char(char):
            return char == "_" or char.isalnum()

        # At a word boundary, prefer the character immediately under the
        # cursor; if the cursor is just after a word, select that word.
        if not is_word_char(text[index]) and index > 0 and is_word_char(text[index - 1]):
            index -= 1

        if is_word_char(text[index]):
            start = index
            end = index + 1
            while start > 0 and is_word_char(text[start - 1]):
                start -= 1
            while end < len(text) and is_word_char(text[end]):
                end += 1
        else:
            if text[index].isspace():
                return False      # blank space: nothing sensible to select
            start, end = index, index + 1

        try:
            self.select_text(start, end)
            return True
        except Exception:
            return False

    def on_touch_move(self, touch):
        mode = touch.ud.get("ide_mode")
        if mode is None or touch.grab_current is not self:
            return super().on_touch_move(touch)

        if mode == "longpress":
            anchor = touch.ud.get("ide_anchor")
            if anchor is None:
                return True
            index = self._cursor_index_at_touch(touch.x, touch.y)
            first, last = min(anchor[0], index), max(anchor[1], index)
            self.select_text(first, last)
            self.cursor = self.get_cursor_from_index(index)
            return True

        sx, sy = touch.ud["ide_start"]
        if mode == "pending":
            if abs(touch.x - sx) < dp(10) and abs(touch.y - sy) < dp(10):
                return True
            hold = touch.ud.get("ide_hold")
            if hold is not None:
                hold.cancel()
            ax, ay = abs(touch.x - sx), abs(touch.y - sy)
            touch.ud["ide_axis"] = "x" if ax > 1.6 * ay else (
                "y" if ay > 1.6 * ax else None)
            touch.ud["ide_mode"] = "scroll"
            if self.ide_handles is not None:
                self.ide_handles.on_scroll_start()
            dx, dy = touch.x - sx, touch.y - sy  # catch up on the slop distance
        else:
            dx, dy = touch.dx, touch.dy

        axis = touch.ud["ide_axis"]
        if axis == "x":
            dy = 0
        elif axis == "y":
            dx = 0
        self._scroll_by(dx, dy)
        self.ide_vel = [dx, dy]
        return True

    def on_touch_up(self, touch):
        mode = touch.ud.get("ide_mode")
        if mode is None or touch.grab_current is not self:
            return super().on_touch_up(touch)

        hold = touch.ud.get("ide_hold")
        if hold is not None:
            hold.cancel()

        if mode == "pending":
            # A quick tap: let TextInput place the cursor and request the
            # keyboard. Verify acquisition after Kivy has processed the tap;
            # this also recovers when Android left focus set but no keyboard.
            CodeInput.on_touch_down(self, touch)
            span = self._selection_span()   # a double / triple tap selects here
            CodeInput.on_touch_up(self, touch)
            multi = bool(getattr(touch, "is_double_tap", False)
                         or getattr(touch, "is_triple_tap", False))
            if multi and span and not self.selection_text:
                self.select_text(*span)     # keep what Kivy just selected
            elif not multi:
                self.cancel_selection()
            self.focus = True
            Clock.schedule_once(self.ensure_soft_keyboard, 0.12)
            if self.tap_listener is not None:
                self.tap_listener(multi)
        elif mode == "longpress":
            pending = touch.ud.get("ide_finish")
            if pending is not None:
                pending.cancel()
            self._finish_long_press(touch)   # lifted early: select right away
            Clock.schedule_once(self.ensure_soft_keyboard, 0.12)
        elif mode == "scroll":
            self._start_fling()
        touch.ungrab(self)
        return True


class SelectionHandles(Widget):
    """Draggable cursor and selection handles, drawn over the editor.

    Kivy's own handles are positioned once and never follow the custom
    scrolling used by SmartCodeInput, so they were left behind on screen when
    the text moved. These are recomputed from the text position every time
    the editor scrolls, so they always stay attached to the text.

    Dragging a handle moves the cursor or one end of the selection, scrolls
    the editor when the finger nears an edge, and shows a small loupe above
    the finger with the text around the cursor (the finger hides it).
    """

    LOUPE_CHARS = 8

    def __init__(self, editor, ide, **kwargs):
        super().__init__(size_hint=(None, None), size=(0, 0), **kwargs)
        self.editor = editor
        self.ide = ide
        self.mode = "hidden"      # "cursor" while the cursor drop is showing
        self.drag = None
        self._idle_event = None
        self._scroll_event = None
        self._loupe_geom = None
        self.group = InstructionGroup()
        self.canvas.add(self.group)
        self.loupe = Label(
            text="", font_name=editor.font_name, font_size=editor.font_size,
            color=C_TEXT, size_hint=(None, None), halign="left",
            valign="middle", opacity=0,
        )
        self.add_widget(self.loupe)
        self._trigger = Clock.create_trigger(self.redraw, 0)
        editor.bind(
            cursor=self.schedule, scroll_x=self.schedule,
            scroll_y=self.schedule, pos=self.schedule, size=self.schedule,
            padding=self.schedule, font_size=self.schedule,
            selection_text=self.schedule, text=self._on_text,
            focus=self._on_focus,
        )

    # -- state ---------------------------------------------------------
    def schedule(self, *args):
        self._trigger()

    def show_cursor(self):
        """Show the cursor drop (after a tap); it fades away when idle."""
        self.mode = "cursor"
        self._restart_idle()
        self.schedule()

    def hide_cursor(self, *args):
        self.mode = "hidden"
        self._cancel_idle()
        self.schedule()

    def _restart_idle(self):
        self._cancel_idle()
        self._idle_event = Clock.schedule_once(self.hide_cursor, 3.0)

    def _cancel_idle(self):
        if self._idle_event is not None:
            self._idle_event.cancel()
            self._idle_event = None

    def on_scroll_start(self):
        # The selection handles keep following the text; the lone cursor
        # drop just gets out of the way while the page is moving.
        if self.drag is None and not self.editor.selection_text:
            self.hide_cursor()

    def _on_text(self, *args):
        if self.drag is None and not self.editor.selection_text:
            self.hide_cursor()
        self.schedule()

    def _on_focus(self, editor, focused):
        if not focused:
            self.hide_cursor()

    def _selection_range(self):
        ed = self.editor
        try:
            first, last = ed.selection_from, ed.selection_to
        except Exception:
            first, last = ed._selection_from, ed._selection_to
        return (min(first, last), max(first, last))

    def _active_handles(self):
        ed = self.editor
        if ed.selection_text:
            start, end = self._selection_range()
            return [("start", start), ("end", end)]
        cursor_drag = self.drag is not None and self.drag["kind"] == "cursor"
        if self.mode == "cursor" or cursor_drag:
            return [("cursor", ed.cursor_index())]
        return []

    # -- geometry ------------------------------------------------------
    def _metrics(self):
        ed = self.editor
        line_h = ed.line_height + ed.line_spacing
        char_w = getattr(ed, "ide_char_w", 0)
        if line_h <= 0 or char_w <= 0 or ed.width <= 0 or ed.height <= 0:
            return None
        win_x, win_y = ed.to_window(ed.x, ed.y)
        return line_h, char_w, win_x, win_y

    def index_xy(self, index):
        """Window position of a text index: (x, line_bottom, line_h, visible)."""
        metrics = self._metrics()
        if metrics is None:
            return None
        line_h, char_w, win_x, win_y = metrics
        ed = self.editor
        col, row = ed.get_cursor_from_index(index)
        lines = ed.text.split("\n")
        row = max(0, min(row, len(lines) - 1))
        tab_width = max(1, int(getattr(ed, "tab_width", 4) or 4))
        visual_col = len(lines[row][:col].expandtabs(tab_width))
        x = win_x + ed.padding[0] + visual_col * char_w - ed.scroll_x
        top0 = win_y + ed.height - ed.padding[1] + ed.scroll_y
        line_bottom = top0 - (row + 1) * line_h
        visible = (line_bottom + line_h > win_y
                   and line_bottom < win_y + ed.height
                   and win_x - 1 <= x <= win_x + ed.width + 1)
        return x, line_bottom, line_h, visible

    @staticmethod
    def _shape(kind, x, line_bottom):
        """(center_x, center_y, radius) of a handle hanging from the text."""
        radius = dp(9)
        if kind == "start":
            return x - radius, line_bottom - radius, radius
        if kind == "end":
            return x + radius, line_bottom - radius, radius
        return x, line_bottom - radius * 1.55, radius

    # -- drawing -------------------------------------------------------
    def redraw(self, *args):
        self.group.clear()
        for kind, index in self._active_handles():
            placed = self.index_xy(index)
            if placed is None or not placed[3]:
                continue
            self._draw_handle(kind, placed[0], placed[1])
        showing_loupe = self.drag is not None and self._loupe_geom is not None
        if showing_loupe:
            self._draw_loupe()
        self.loupe.opacity = 1 if showing_loupe else 0

    def _draw_handle(self, kind, x, line_bottom):
        cx, cy, radius = self._shape(kind, x, line_bottom)
        self.group.add(Color(*C_ACCENT))
        self.group.add(Ellipse(pos=(cx - radius, cy - radius),
                               size=(radius * 2, radius * 2)))
        if kind == "start":      # corner points at the start of the selection
            self.group.add(Rectangle(pos=(cx, cy), size=(radius, radius)))
        elif kind == "end":
            self.group.add(Rectangle(pos=(cx - radius, cy), size=(radius, radius)))
        else:                    # cursor: a drop pointing up at the caret
            self.group.add(Triangle(points=[
                x, line_bottom,
                x - radius * 0.85, cy + radius * 0.55,
                x + radius * 0.85, cy + radius * 0.55]))

    def _draw_loupe(self):
        bx, by, width, height, caret_x = self._loupe_geom
        self.group.add(Color(0.13, 0.14, 0.19, 0.98))
        self.group.add(RoundedRectangle(pos=(bx, by), size=(width, height),
                                        radius=[dp(8)]))
        self.group.add(Color(*C_ACCENT))
        self.group.add(Rectangle(pos=(caret_x, by + dp(7)),
                                 size=(dp(2), height - dp(14))))

    def _update_loupe(self, touch, index):
        ed = self.editor
        metrics = self._metrics()
        if metrics is None:
            self._loupe_geom = None
            return
        char_w = metrics[1]
        n = self.LOUPE_CHARS
        col, row = ed.get_cursor_from_index(index)
        lines = ed.text.split("\n")
        row = max(0, min(row, len(lines) - 1))
        tab_width = max(1, int(getattr(ed, "tab_width", 4) or 4))
        visual_col = len(lines[row][:col].expandtabs(tab_width))
        line = lines[row].expandtabs(tab_width)
        snippet = (" " * max(0, n - visual_col)
                   + line[max(0, visual_col - n): visual_col + n + 1])
        pad = dp(8)
        width = (2 * n + 1) * char_w + 2 * pad
        height = dp(38)
        bx = min(max(touch.x - width / 2, dp(4)), Window.width - width - dp(4))
        by = min(touch.y + dp(70), Window.height - height - dp(30))
        self._loupe_geom = (bx, by, width, height, bx + pad + n * char_w)
        self.loupe.text = snippet
        self.loupe.size = (width - 2 * pad, height)
        self.loupe.text_size = self.loupe.size
        self.loupe.pos = (bx + pad, by)

    # -- touch ---------------------------------------------------------
    def on_touch_down(self, touch):
        if self.drag is not None:
            return False
        if str(getattr(touch, "button", "left")).startswith("scroll"):
            return False
        best = None
        for kind, index in self._active_handles():
            placed = self.index_xy(index)
            if placed is None or not placed[3]:
                continue
            cx, cy, _radius = self._shape(kind, placed[0], placed[1])
            dist = ((touch.x - cx) ** 2 + (touch.y - cy) ** 2) ** 0.5
            if dist <= dp(30) and (best is None or dist < best[0]):
                best = (dist, kind, index, placed)
        if best is None:
            return False
        _dist, kind, index, placed = best
        x, line_bottom, line_h, _visible = placed
        start, end = (self._selection_range() if self.editor.selection_text
                      else (index, index))
        anchor = end if kind == "start" else start
        self.drag = {
            "kind": kind, "touch": touch, "moved": False,
            "origin": tuple(touch.pos), "anchor": anchor,
            # keep the grab point steady: the text under the finger is the
            # text at the handle's own line and column, not under the fingertip
            "dx": x - touch.x, "dy": (line_bottom + line_h / 2) - touch.y,
        }
        touch.grab(self)
        self._cancel_idle()
        self.editor._stop_fling()
        self._scroll_event = Clock.schedule_interval(self._autoscroll, 1 / 30.0)
        self._apply_drag()
        return True

    def on_touch_move(self, touch):
        if self.drag is None or touch.grab_current is not self:
            return False
        origin = self.drag["origin"]
        if (abs(touch.x - origin[0]) > dp(6)
                or abs(touch.y - origin[1]) > dp(6)):
            self.drag["moved"] = True
        self._apply_drag()
        return True

    def on_touch_up(self, touch):
        if self.drag is None or touch.grab_current is not self:
            return False
        drag, self.drag = self.drag, None
        touch.ungrab(self)
        if self._scroll_event is not None:
            self._scroll_event.cancel()
            self._scroll_event = None
        self._loupe_geom = None
        if drag["kind"] == "cursor":
            if drag["moved"]:
                self._restart_idle()
            else:
                self.ide.toggle_edit_pin()   # tapping the drop opens edit mode
        self.schedule()
        return True

    def _apply_drag(self):
        drag = self.drag
        if drag is None:
            return
        ed = self.editor
        touch = drag["touch"]
        index = ed._cursor_index_at_touch(touch.x + drag["dx"],
                                          touch.y + drag["dy"])
        if drag["kind"] == "cursor":
            ed.cancel_selection()
        else:
            first, last = sorted((drag["anchor"], index))
            if first == last:
                ed.cancel_selection()
            else:
                ed.select_text(first, last)
        ed.cursor = ed.get_cursor_from_index(index)
        self._update_loupe(touch, index)
        self.schedule()

    def _autoscroll(self, dt):
        drag = self.drag
        if drag is None:
            return
        ed = self.editor
        touch = drag["touch"]
        win_x, win_y = ed.to_window(ed.x, ed.y)
        edge = dp(56)
        step = dp(12)
        dx = dy = 0
        if touch.y > win_y + ed.height - edge:
            dy = -step * min(1.0, (touch.y - (win_y + ed.height - edge)) / edge + 0.25)
        elif touch.y < win_y + edge:
            dy = step * min(1.0, ((win_y + edge) - touch.y) / edge + 0.25)
        if touch.x > win_x + ed.width - edge:
            dx = -step * min(1.0, (touch.x - (win_x + ed.width - edge)) / edge + 0.25)
        elif touch.x < win_x + edge:
            dx = step * min(1.0, ((win_x + edge) - touch.x) / edge + 0.25)
        if (dx or dy) and ed._scroll_by(dx, dy):
            self._apply_drag()   # the text moved under the finger


class BracketMatcher:
    """Highlight the bracket pair nearest the editor cursor.

    Python tokenization keeps brackets inside strings and comments from being
    treated as structural delimiters. The highlight is drawn behind the text
    and follows the editor's scroll position.
    """

    OPEN_TO_CLOSE = {"(": ")", "[": "]", "{": "}"}
    CLOSE_TO_OPEN = {value: key for key, value in OPEN_TO_CLOSE.items()}

    def __init__(self, editor, backdrop):
        self.editor = editor
        self.group = InstructionGroup()
        backdrop.canvas.before.add(self.group)
        self._trigger = Clock.create_trigger(self.redraw, 0)
        editor.bind(
            text=self.schedule,
            cursor=self.schedule,
            scroll_x=self.schedule,
            scroll_y=self.schedule,
            pos=self.schedule,
            size=self.schedule,
            padding=self.schedule,
            font_size=self.schedule,
        )
        self.schedule()

    def schedule(self, *args):
        self._trigger()

    def _bracket_tokens(self, source):
        tokens = []
        try:
            stream = tokenize.generate_tokens(io.StringIO(source).readline)
            for item in stream:
                if item.type == tokenize.OP and item.string in "()[]{}":
                    tokens.append((item.string, item.start, item.end))
        except (tokenize.TokenError, IndentationError, SyntaxError):
            # Incomplete code is normal while editing. Keep tokens emitted
            # before the tokenizer reached the incomplete section.
            pass
        return tokens

    def _matching_positions(self, source, cursor):
        tokens = self._bracket_tokens(source)
        stack = []
        pairs = {}
        for index, (char, start, _end) in enumerate(tokens):
            if char in self.OPEN_TO_CLOSE:
                stack.append(index)
            elif char in self.CLOSE_TO_OPEN:
                if stack and tokens[stack[-1]][0] == self.CLOSE_TO_OPEN[char]:
                    opening = stack.pop()
                    pairs[opening] = index
                    pairs[index] = opening

        row, col = cursor[1], cursor[0]
        active = None
        # Prefer the character immediately before the insertion point, then
        # the character immediately after it.
        for index, (_char, start, end) in enumerate(tokens):
            if end == (row + 1, col):
                active = index
                break
        if active is None:
            for index, (_char, start, _end) in enumerate(tokens):
                if start == (row + 1, col):
                    active = index
                    break
        if active is None:
            return []
        other = pairs.get(active)
        result = [tokens[active]]
        if other is not None:
            result.append(tokens[other])
        return result

    @staticmethod
    def _visual_column(line, column, tab_width):
        prefix = line[:column]
        return len(prefix.expandtabs(tab_width))

    def redraw(self, *args):
        ed = self.editor
        self.group.clear()
        if not ed.text or ed.width <= 0 or ed.height <= 0:
            return
        positions = self._matching_positions(ed.text, ed.cursor)
        if not positions:
            return

        dy = ed.line_height + ed.line_spacing
        char_width = getattr(ed, "ide_char_w", 0)
        if dy <= 0 or char_width <= 0:
            return

        lines = ed.text.split("\n")
        tab_width = max(1, int(getattr(ed, "tab_width", 4) or 4))
        top0 = ed.top - ed.padding[1] + ed.scroll_y
        self.group.add(Color(C_ACCENT[0], C_ACCENT[1], C_ACCENT[2], 0.28))
        for _char, start, _end in positions:
            row, col = start
            line_index = row - 1
            if not (0 <= line_index < len(lines)):
                continue
            visual_col = self._visual_column(lines[line_index], col, tab_width)
            x = ed.x + ed.padding[0] + visual_col * char_width - ed.scroll_x
            y = top0 - row * dy
            if x + char_width < ed.x or x > ed.right or y + dy < ed.y or y > ed.top:
                continue
            self.group.add(Rectangle(
                pos=(x, y + dp(1)),
                size=(char_width, max(dp(1), dy - dp(2))),
            ))


class SearchHighlighter:
    """Paint find matches (and the go-to-line flash) behind the editor text."""

    MATCH_COLOR = (1.0, 0.85, 0.2, 0.24)
    CURRENT_COLOR = (1.0, 0.60, 0.15, 0.62)
    FLASH_SECONDS = 1.2

    def __init__(self, editor, backdrop):
        self.editor = editor
        self.group = InstructionGroup()
        backdrop.canvas.before.add(self.group)
        self.matches = []
        self.current = -1
        self.flash_row = None
        self._flash_event = None
        self._trigger = Clock.create_trigger(self.redraw, 0)
        editor.bind(
            text=self.schedule,
            scroll_x=self.schedule,
            scroll_y=self.schedule,
            pos=self.schedule,
            size=self.schedule,
            padding=self.schedule,
            font_size=self.schedule,
        )

    def schedule(self, *args):
        self._trigger()

    def set_matches(self, matches, current):
        self.matches = matches
        self.current = current
        self.schedule()

    def flash_line(self, row):
        self.flash_row = row
        if self._flash_event is not None:
            self._flash_event.cancel()
        self._flash_event = Clock.schedule_once(self._end_flash, self.FLASH_SECONDS)
        self.schedule()

    def _end_flash(self, dt):
        self.flash_row = None
        self._flash_event = None
        self.schedule()

    def redraw(self, *args):
        ed = self.editor
        self.group.clear()
        if (not self.matches and self.flash_row is None) or ed.width <= 0 or ed.height <= 0:
            return
        dy = ed.line_height + ed.line_spacing
        char_width = getattr(ed, "ide_char_w", 0)
        if dy <= 0 or char_width <= 0:
            return

        lines = ed.text.split("\n")
        starts = []
        offset = 0
        for line in lines:
            starts.append(offset)
            offset += len(line) + 1
        tab_width = max(1, int(getattr(ed, "tab_width", 4) or 4))
        top0 = ed.top - ed.padding[1] + ed.scroll_y
        first_row = max(0, int((top0 - ed.top) // dy) - 1)
        last_row = min(len(lines) - 1, int((top0 - ed.y) // dy) + 1)
        if last_row < first_row:
            return

        if self.flash_row is not None and 0 <= self.flash_row < len(lines):
            y = top0 - (self.flash_row + 1) * dy
            self.group.add(Color(C_ACCENT[0], C_ACCENT[1], C_ACCENT[2], 0.22))
            self.group.add(Rectangle(pos=(ed.x, y), size=(ed.width, dy)))

        if not self.matches:
            return
        match_starts = [match[0] for match in self.matches]
        low = bisect.bisect_left(match_starts, starts[first_row])
        high = bisect.bisect_right(
            match_starts, starts[last_row] + len(lines[last_row]))

        def add_rect(match):
            begin, end = match
            row = bisect.bisect_right(starts, begin) - 1
            if not (0 <= row < len(lines)):
                return
            line = lines[row]
            col = begin - starts[row]
            visual_start = len(line[:col].expandtabs(tab_width))
            visual_end = len(line[:col + (end - begin)].expandtabs(tab_width))
            x = ed.x + ed.padding[0] + visual_start * char_width - ed.scroll_x
            width = max(char_width * 0.5, (visual_end - visual_start) * char_width)
            y = top0 - (row + 1) * dy
            if x + width < ed.x or x > ed.right or y + dy < ed.y or y > ed.top:
                return
            self.group.add(Rectangle(
                pos=(x, y + dp(1)), size=(width, max(dp(1), dy - dp(2)))))

        self.group.add(Color(*self.MATCH_COLOR))
        for index in range(low, high):
            if index != self.current:
                add_rect(self.matches[index])
        if 0 <= self.current < len(self.matches):
            self.group.add(Color(*self.CURRENT_COLOR))
            add_rect(self.matches[self.current])


class IndentationGuides:
    """Draw subtle vertical guides for active Python indentation blocks.

    Guides are attached to the editor area's background canvas, so they sit
    behind the text and never intercept touch input. Their positions follow
    the editor's horizontal and vertical scroll offsets.
    """

    def __init__(self, editor, backdrop):
        self.editor = editor
        self.group = InstructionGroup()
        backdrop.canvas.before.add(self.group)
        self._trigger = Clock.create_trigger(self.redraw, 0)
        editor.bind(
            text=self.schedule,
            scroll_x=self.schedule,
            scroll_y=self.schedule,
            pos=self.schedule,
            size=self.schedule,
            padding=self.schedule,
            font_size=self.schedule,
            font_name=self.schedule,
            tab_width=self.schedule,
        )
        self.schedule()

    def schedule(self, *args):
        self._trigger()

    @staticmethod
    def _indent_columns(line, tab_width):
        columns = 0
        for char in line:
            if char == " ":
                columns += 1
            elif char == "\t":
                columns += tab_width - (columns % tab_width)
            else:
                break
        return columns

    def redraw(self, *args):
        ed = self.editor
        self.group.clear()
        self.group.add(Color(C_MUTED[0], C_MUTED[1], C_MUTED[2], 0.30))

        dy = ed.line_height + ed.line_spacing
        if dy <= 0 or ed.width <= 0 or ed.height <= 0:
            return

        tab_width = max(1, int(getattr(ed, "tab_width", 4) or 4))
        source_lines = ed.text.split("\n")
        indents = [self._indent_columns(line, tab_width)
                   for line in source_lines]
        max_indent = max(indents, default=0)
        if max_indent < tab_width:
            return

        char_width = getattr(ed, "ide_char_w", 0)
        if not char_width:
            return

        pad_left, pad_top = ed.padding[0], ed.padding[1]
        top0 = ed.top - pad_top + ed.scroll_y
        visible_top, visible_bottom = ed.top, ed.y

        # Draw a guide only across runs belonging to an indented block.
        for level in range(tab_width, max_indent + 1, tab_width):
            active = [indent >= level for indent in indents]

            # Keep guides continuous across blank lines inside a block. Build
            # nearest nonblank neighbours in linear time for large source files.
            previous_active = [False] * len(source_lines)
            following_active = [False] * len(source_lines)
            nearest = False
            for index, line in enumerate(source_lines):
                previous_active[index] = nearest
                if line.strip():
                    nearest = indents[index] >= level
            nearest = False
            for index in range(len(source_lines) - 1, -1, -1):
                following_active[index] = nearest
                if source_lines[index].strip():
                    nearest = indents[index] >= level
            for index, line in enumerate(source_lines):
                if not line.strip():
                    active[index] = previous_active[index] and following_active[index]

            start = None
            for row, is_active in enumerate(active + [False]):
                if is_active and start is None:
                    start = row
                elif not is_active and start is not None:
                    x = ed.x + pad_left + level * char_width - ed.scroll_x
                    if ed.x <= x <= ed.right:
                        y_top = min(visible_top, top0 - start * dy)
                        y_bottom = max(visible_bottom, top0 - row * dy)
                        if y_top > y_bottom:
                            self.group.add(Line(
                                points=(x, y_bottom, x, y_top),
                                width=dp(1),
                            ))
                    start = None


class LineNumberGutter(StencilView):
    """Line numbers drawn next to a SmartCodeInput.

    Only the visible rows are drawn, using the editor's own scroll offset and
    line height so the numbers stay aligned while scrolling. It also paints a
    subtle highlight behind the current line in the editor.
    """

    def __init__(self, editor, backdrop, **kwargs):
        super().__init__(size_hint_x=None, width=dp(42), **kwargs)
        self.editor = editor
        self._textures = {}
        self._digits = 2
        self._total = editor.text.count("\n") + 1
        self._digit_width = self._render("0").width

        self.width = self._digit_width * self._digits + dp(18)

        # A low-contrast accent wash marks the active row across the editor.
        # It lives on the backdrop so it never tints the syntax-highlighted text.
        with backdrop.canvas.before:
            self._hl_color = Color(
                C_ACCENT[0], C_ACCENT[1], C_ACCENT[2], 0.055
            )
            self._hl_rect = Rectangle(pos=(0, 0), size=(0, 0))
            Color(1, 1, 1, 1)

        self._trigger = Clock.create_trigger(self.redraw, 0)
        editor.bind(
            scroll_y=self._schedule,
            cursor=self._schedule,
            size=self._schedule,
            pos=self._schedule,
            text=self._on_text,
        )
        self.bind(size=self._schedule, pos=self._schedule)
        self._schedule()

    def _render(self, text):
        label = CoreLabel(text=text, font_size=sp(12.5), font_name=MONO_FONT)
        label.refresh()
        return label.texture

    def _texture(self, number):
        texture = self._textures.get(number)
        if texture is None:
            if len(self._textures) > 5000:
                self._textures.clear()
            texture = self._render(str(number))
            self._textures[number] = texture
        return texture

    def _on_text(self, editor, value):
        self._total = value.count("\n") + 1
        self._schedule()

    def _schedule(self, *args):
        self._trigger()

    def redraw(self, *args):
        ed = self.editor
        dy = ed.line_height + ed.line_spacing
        if dy <= 0 or ed.height <= 0:
            return

        total = self._total
        digits = max(2, len(str(total)))
        if digits != self._digits:
            self._digits = digits
            self.width = self._digit_width * digits + dp(18)

        pad_top = ed.padding[1]
        top0 = ed.top - pad_top + ed.scroll_y  # top edge of the first line
        first = max(0, int((ed.scroll_y - pad_top) // dy) - 1)
        last = min(total - 1, int((ed.height - pad_top + ed.scroll_y) // dy) + 1)
        current = ed.cursor_row

        # Current-line highlight inside the editor (clamped to its bounds).
        cur_top = top0 - current * dy
        y0 = max(cur_top - dy, ed.y)
        y1 = min(cur_top, ed.top)
        if y1 > y0:
            self._hl_rect.pos = (ed.x, y0)
            self._hl_rect.size = (ed.width, y1 - y0)
        else:
            self._hl_rect.size = (0, 0)

        self.canvas.clear()
        with self.canvas:
            Color(*C_GUTTER)
            Rectangle(pos=self.pos, size=self.size)
            Color(*C_BORDER)
            Rectangle(pos=(self.right - 1, self.y), size=(1, self.height))
            for number in range(first, last + 1):
                row_bottom = top0 - (number + 1) * dy
                texture = self._texture(number + 1)
                if number == current:
                    # A slim accent marker and brighter numeral make the
                    # active row easy to track without a heavy gutter.
                    Color(C_ACCENT[0], C_ACCENT[1], C_ACCENT[2], 0.9)
                    Rectangle(
                        pos=(self.x + dp(2), row_bottom + dp(2)),
                        size=(dp(2), max(dp(2), dy - dp(4))),
                    )
                    Color(*C_TEXT)
                else:
                    Color(*C_MUTED)
                Rectangle(
                    texture=texture,
                    pos=(self.right - dp(8) - texture.width,
                         row_bottom + (dy - texture.height) / 2),
                    size=texture.size,
                )


# ----------------------------------------------------------------------
# Application
# ----------------------------------------------------------------------
SAMPLE_CODE = (
    'name = input("What is your name? ")\n'
    'print("Hello,", name)\n'
    'print("Your Python IDE is working!")\n'
)

# Built-in learning examples. They open in their own editor tabs and are never
# written to disk unless the user chooses Save / Save as.
EXAMPLE_PROGRAMS = [
    ("Python & classic algorithms", [
        ("Factorial - Recursion", "factorial_recursion.py", '''# Factorial using recursion
# Example: 5! = 5 * 4 * 3 * 2 * 1 = 120

def factorial(n):
    if n < 0:
        raise ValueError("Factorial is not defined for negative numbers")
    if n <= 1:
        return 1
    return n * factorial(n - 1)

number = 5
print(f"{number}! = {factorial(number)}")
'''),
        ("Fibonacci Sequence", "fibonacci_sequence.py", '''# Generate the first 10 numbers in the Fibonacci sequence
# Each number is the sum of the two numbers before it.

a, b = 0, 1
sequence = []

for _ in range(10):
    sequence.append(a)
    a, b = b, a + b

print("Fibonacci:", sequence)
'''),
        ("Prime Number Checker", "prime_checker.py", '''# Check whether a number is prime

def is_prime(number):
    if number < 2:
        return False

    for divisor in range(2, int(number ** 0.5) + 1):
        if number % divisor == 0:
            return False
    return True

number = 29
print(number, "is prime:", is_prime(number))
'''),
        ("Bubble Sort", "bubble_sort.py", '''# Bubble sort: repeatedly swap neighbouring values in the wrong order

numbers = [8, 3, 5, 1, 9, 2]
print("Before:", numbers)

for end in range(len(numbers) - 1, 0, -1):
    swapped = False
    for index in range(end):
        if numbers[index] > numbers[index + 1]:
            numbers[index], numbers[index + 1] = numbers[index + 1], numbers[index]
            swapped = True
    if not swapped:
        break

print("After: ", numbers)
'''),
        ("Binary Search", "binary_search.py", '''# Binary search works on an already sorted list

def binary_search(values, target):
    left = 0
    right = len(values) - 1

    while left <= right:
        middle = (left + right) // 2
        if values[middle] == target:
            return middle
        if values[middle] < target:
            left = middle + 1
        else:
            right = middle - 1
    return -1

numbers = [2, 5, 8, 12, 16, 23, 38, 56]
target = 23
index = binary_search(numbers, target)
print("Found at index:", index)
'''),
        ("Stack - LIFO", "stack_lifo.py", '''# A stack follows LIFO: Last In, First Out

stack = []

# Push items
stack.append("Book A")
stack.append("Book B")
stack.append("Book C")
print("Stack:", stack)

# Pop removes the most recently added item
while stack:
    print("Popped:", stack.pop())
'''),
    ]),
    ("Turtle graphics", [
        ("Colorful Spiral", "turtle_spiral.py", '''# Draw a colorful spiral with the Elyx turtle engine
import turtle

pen = turtle.Turtle()
pen.speed(0)
colors = ["red", "orange", "yellow", "green", "blue", "purple"]

for step in range(90):
    pen.pencolor(colors[step % len(colors)])
    pen.forward(step * 2)
    pen.right(91)

turtle.done()
'''),
        ("Five-Pointed Star", "turtle_star.py", '''# Draw a five-pointed star
import turtle

pen = turtle.Turtle()
pen.pensize(4)
pen.pencolor("purple")
pen.speed(3)

for _ in range(5):
    pen.forward(160)
    pen.right(144)

turtle.done()
'''),
    ]),
    ("Pygame projects", [
        ("Bouncing Ball", "pygame_bouncing_ball.py", '''# A simple animated bouncing ball
import pygame

pygame.init()
WIDTH, HEIGHT = 480, 720
screen = pygame.display.set_mode((WIDTH, HEIGHT))
pygame.display.set_caption("Elyx - Bouncing Ball")
clock = pygame.time.Clock()

x, y = WIDTH // 2, HEIGHT // 2
vx, vy = 4, 3
radius = 24
running = True

while running:
    for event in pygame.event.get():
        if event.type == pygame.QUIT:
            running = False

    x += vx
    y += vy
    if x - radius <= 0 or x + radius >= WIDTH:
        vx = -vx
    if y - radius <= 0 or y + radius >= HEIGHT:
        vy = -vy

    screen.fill((18, 18, 28))
    pygame.draw.circle(screen, (170, 100, 255), (x, y), radius)
    pygame.display.flip()
    clock.tick(60)

pygame.quit()
'''),
        ("Pygame Drawing Basics", "pygame_shapes.py", '''# Draw basic shapes in a Pygame window
import pygame

pygame.init()
screen = pygame.display.set_mode((480, 720))
pygame.display.set_caption("Elyx - Pygame Shapes")
clock = pygame.time.Clock()
running = True

while running:
    for event in pygame.event.get():
        if event.type == pygame.QUIT:
            running = False

    screen.fill((18, 18, 28))
    pygame.draw.rect(screen, (80, 190, 255), (70, 100, 130, 90))
    pygame.draw.circle(screen, (190, 110, 255), (320, 250), 55)
    pygame.draw.line(screen, (255, 190, 90), (60, 400), (420, 560), 8)
    pygame.display.flip()
    clock.tick(30)

pygame.quit()
'''),
    ]),
]

SYMBOLS = ["TAB", "PASTE", "(", ")", "[", "]", "{", "}", ":", '"', "'", "=", "#",
           "_", ".", ",", "+", "-", "*", "/", "<", ">"]
PAIRS = {"(": ")", "[": "]", "{": "}", '"': '"', "'": "'"}


class PythonIDE(App):
    COMPLETIONS = sorted(set(
        keyword.kwlist
        + [name for name in dir(builtins) if not name.startswith("_")]
        + ["append", "self"]
    ))

    # ------------------------------------------------------------------
    # Build
    # ------------------------------------------------------------------
    def build(self):
        self.title = "Python IDE"
        self.theme_name = self.load_theme_preference()
        self.apply_theme(self.theme_name, persist=False, initial=True)
        Window.clearcolor = C_BG
        Window.softinput_mode = ""  # use stable, measured manual IME insets

        # The workspace is a real folder. With storage access that is the Elyx
        # folder in the phone's main storage (or a folder the user picked);
        # without it, the app-private folder, which always works.
        self.default_workspace = os.path.join(self.user_data_dir, "workspace")
        os.makedirs(self.default_workspace, exist_ok=True)
        self.storage_settings = load_storage_settings(self.user_data_dir)
        self.shared_workspace = os.path.join(
            shared_storage_root(), APP_FOLDER_NAME)
        self.has_storage_access = storage_access_granted()
        self.workspace = self.default_workspace
        if platform == "android" and self.has_storage_access:
            chosen = self.storage_settings.get("workspace") or self.shared_workspace
            if folder_is_writable(chosen):
                self.workspace = chosen
        self._explorer_current_dir = self.workspace

        # Keep the workspace importable for programs that import their own files.
        if self.workspace not in sys.path:
            sys.path.insert(0, self.workspace)

        self.input_queue = queue.Queue()
        self.worker = None            # thread of the currently running program
        self.stop_requested = False
        self.output_text = ""
        self.output_truncated = False
        self.flush_pending = False
        self.output_lock = threading.Lock()

        self.current_path = None
        self.dirty = False
        self.open_documents = []
        self.active_document = None
        self.popup = None
        self._loading = False
        self._autosave_event = None
        self._status_event = None
        self.state_text = "Ready"
        self._last_options = ()
        self._bar_current = None
        self.fd_capture = None
        self.kb_height = 0
        self._full_height = Window.height
        # Find / replace / go to line
        self.search_panel = None
        self.search_mode = None
        self.search_matches = []
        self.search_index = -1
        self.search_case = False
        self.search_whole = False
        self.search_anchor = 0
        self.last_query = ""
        self._search_busy = False
        # Edit mode: a contextual top bar replaces the app bar during selection
        self.edit_bar = None
        self.edit_bar_visible = False
        self.edit_pinned = False
        self._edit_sync_trigger = Clock.create_trigger(self._sync_edit_bar, 0)
        self._keyboard_visible = False

        # Route print()/stderr from the running program to the console.
        self._orig_stdout = sys.stdout
        self._orig_stderr = sys.stderr
        sys.stdout = ConsoleStream(self, self._orig_stdout)
        sys.stderr = ConsoleStream(self, self._orig_stderr)

        root = BoxLayout(orientation="vertical")
        self.root_layout = root
        self.editor_root = root
        self.terminal_screen = None
        self._terminal_visible = False
        paint(root, C_BG)

        self.app_bar = self.build_app_bar()
        root.add_widget(self.app_bar)
        root.add_widget(divider())
        root.add_widget(self.build_file_tabs())
        root.add_widget(self.build_editor_area())
        root.add_widget(self.build_console())
        # Keep the custom coding keys at the bottom, immediately above the
        # Android keyboard. The old blue status strip is intentionally removed.
        root.add_widget(self.build_symbol_bar())

        Window.bind(on_keyboard=self.on_keyboard, on_key_down=self.on_key_down)
        Clock.schedule_interval(self.poll_keyboard, 0.2)

        self.editor.bind(text=self.on_editor_text, cursor=self.update_cursor)
        self.editor.bind(focus=self.on_editor_focus)
        self.editor.bind(text=self._on_search_editor_text)
        self.editor.bind(selection_text=self._queue_edit_sync,
                         text=self._queue_edit_sync)
        self.selection_handles = SelectionHandles(self.editor, self)
        self.editor.ide_handles = self.selection_handles
        self.editor.tap_listener = self.on_editor_tap
        self.editor.long_press_listener = self.on_editor_long_press_blank
        self.editor.bind(text=self.update_suggestions,
                         cursor=self.update_suggestions,
                         selection_text=self.update_suggestions)

        self.load_session()
        if not self.open_documents:
            document = self._new_document(
                self.current_path, self.editor.text, self.dirty
            )
            self.open_documents.append(document)
            self.active_document = document
            self._capture_active_document()
        self.update_tab()
        self.update_cursor()
        Clock.schedule_once(self.update_suggestions, 0)
        Clock.schedule_once(self.check_storage_prompt, 1.5)
        Clock.schedule_once(self._attach_handles, 0)
        return root

    def build_app_bar(self):
        # Compact toolbar with clearly separated icon-only action controls.
        bar = BoxLayout(size_hint_y=None, height=dp(42),
                        padding=[dp(8), dp(3), dp(8), dp(3)], spacing=dp(5))
        paint(bar, C_BAR)

        # Top-left menu groups the built-in examples and editor themes.
        self.menu_button = IconButton(
            "menu", label="Main menu", bg=C_BTN, size_hint_x=None,
            width=dp(40),
        )
        self.menu_button.bind(on_release=self.show_main_menu)
        bar.add_widget(self.menu_button)

        self.tab_label = make_label(size=13, markup=True, bold=True)
        bar.add_widget(self.tab_label)

        # The File control is icon-only so its folder glyph cannot collide
        # with a text label on compact phone layouts.
        self.file_button = IconButton(
            "folder", label="File actions", bg=C_BTN,
            size_hint_x=None, width=dp(42),
        )
        self.file_button.bind(on_release=self.show_file_menu)

        # Search sits right beside File: find, replace and go to line.
        self.search_button = IconButton(
            "search", label="Search", bg=C_BTN,
            size_hint_x=None, width=dp(42),
        )
        self.search_button.bind(on_release=self.show_search_menu)

        # Run and Stop use matching, thin outline glyphs with no overlaid text.
        self.run_button = IconButton(
            "play", label="Run code", bg=C_RUN, size_hint_x=None,
            width=dp(48),
        )
        self.run_button.bind(on_release=self.run_code)
        self.stop_button = IconButton(
            "stop", label="Stop code", bg=C_STOP, size_hint_x=None,
            width=dp(48), disabled=True,
        )
        self.stop_button.bind(on_release=self.stop_code)
        bar.add_widget(self.search_button)
        bar.add_widget(self.file_button)
        bar.add_widget(self.run_button)
        bar.add_widget(self.stop_button)
        return bar

    def build_file_tabs(self):
        """Horizontal strip showing every file currently open in the editor."""
        self.file_tabs_scroll = ScrollView(
            size_hint_y=None, height=dp(32), do_scroll_x=True,
            do_scroll_y=False, bar_width=0, scroll_type=["content"],
        )
        paint(self.file_tabs_scroll, C_BAR)
        self.file_tabs_box = BoxLayout(
            size_hint=(None, 1), spacing=dp(3),
            padding=[dp(6), dp(2), dp(6), dp(2)],
        )
        self.file_tabs_box.bind(
            minimum_width=self.file_tabs_box.setter("width")
        )
        self.file_tabs_scroll.add_widget(self.file_tabs_box)
        return self.file_tabs_scroll

    def build_symbol_bar(self):
        self.bar_scroll = ScrollView(
            size_hint_y=None,
            height=dp(38),
            do_scroll_x=True,
            do_scroll_y=False,
            bar_width=0,
            scroll_type=["content"],
        )
        paint(self.bar_scroll, C_BAR)

        def make_box():
            box = BoxLayout(size_hint=(None, 1), spacing=dp(4),
                            padding=[dp(6), dp(4)])
            box.bind(minimum_width=box.setter("width"))
            return box

        self.symbol_box = make_box()
        for symbol in SYMBOLS:
            button = FlatButton(
                text=symbol,
                size_hint=(None, 1),
                width=dp({"TAB": 52, "PASTE": 64}.get(symbol, 38)),
                font_size=sp(13),
            )
            button.bind(on_release=partial(self.insert_symbol, symbol))
            self.symbol_box.add_widget(button)

        self.suggest_box = make_box()
        self.show_bar(self.symbol_box)
        return self.bar_scroll

    def build_editor_area(self):
        area = BoxLayout(orientation="horizontal")
        paint(area, C_BG)

        extra = {}
        if hasattr(TextInput, "do_wrap"):
            extra["do_wrap"] = False  # keep one visual row per line number
        if hasattr(TextInput, "keyboard_suggestions"):
            extra["keyboard_suggestions"] = False  # no autocorrect in code
        # Kivy's own handles and Cut/Copy/Paste bubble are replaced by
        # SelectionHandles and the edit bar (they don't follow our scrolling).
        if hasattr(TextInput, "use_handles"):
            extra["use_handles"] = False
        if hasattr(TextInput, "use_bubble"):
            extra["use_bubble"] = False

        self.editor = SmartCodeInput(
            text=SAMPLE_CODE,
            multiline=True,
            auto_indent=False,
            unfocus_on_touch=False,  # keep the keyboard up while using the symbol bar
            font_size=sp(15.5),
            line_spacing=dp(2),
            font_name=MONO_FONT,
            foreground_color=C_TEXT,          # default colour for unstyled tokens
            background_color=(0, 0, 0, 0),    # transparent: the area paints C_BG
            background_normal="",
            background_active="",
            cursor_color=C_ACCENT,
            selection_color=_c(_ACTIVE_THEME["colors"]["selection"]),
            padding=[dp(10), dp(10), dp(12), dp(10)],
            lexer=PythonLexer(),
            style_name=_ACTIVE_THEME.get("pygments", pick_style()),
            tab_width=4,
            **extra,
        )

        self.indent_guides = IndentationGuides(self.editor, area)
        self.gutter = LineNumberGutter(self.editor, area)
        self.bracket_matcher = BracketMatcher(self.editor, area)
        self.search_highlighter = SearchHighlighter(self.editor, area)
        area.add_widget(self.gutter)
        area.add_widget(self.editor)
        return area

    def build_console(self):
        """Build the redesigned output console without changing its I/O flow."""
        self.console = Splitter(
            sizable_from="top",
            size_hint_y=None,
            height=dp(224),
            # Keep enough room for the console header and a useful output
            # viewport even after the user drags the splitter smaller.
            min_size=dp(140),
            max_size=dp(560),
            strip_size=dp(14),
            keep_within_parent=True,
        )
        content = BoxLayout(orientation="vertical", spacing=0)
        paint(content, C_PANEL)

        # Compact console header: clear title hierarchy and a separate
        # icon-only clear action. The existing clear_output handler is kept.
        header = BoxLayout(
            size_hint_y=None, height=dp(42),
            padding=[dp(12), dp(2), dp(6), dp(2)], spacing=dp(9),
        )
        paint(header, C_BAR)
        console_mark = make_label("›_", size=17, color=C_ACCENT,
                                   bold=True, size_hint_x=None, width=dp(25))
        header.add_widget(console_mark)

        title_stack = BoxLayout(orientation="vertical", spacing=0)
        title_stack.add_widget(make_label(
            "CONSOLE", size=11, color=C_TEXT, bold=True,
        ))
        title_stack.add_widget(make_label(
            "Program output", size=9, color=C_MUTED,
        ))
        header.add_widget(title_stack)
        header.add_widget(Widget())

        clear_button = IconButton(
            "trash", label="Clear output", bg=C_BAR, fg=C_MUTED,
            size_hint=(None, None), size=(dp(38), dp(34)),
        )
        clear_button.bind(on_release=self.clear_output)
        header.add_widget(clear_button)
        content.add_widget(header)
        content.add_widget(divider())

        # Keep the existing ScrollView and output buffer callbacks intact.
        output_area = BoxLayout(orientation="vertical", padding=[dp(2), dp(3)])
        paint(output_area, C_PANEL)
        self.scroll = ScrollView(
            do_scroll_x=False, do_scroll_y=True,
            bar_width=dp(3), scroll_type=["bars", "content"],
        )
        self.output_label = Label(
            text="Ready. Tap the green button to run your code.",
            size_hint_y=None,
            halign="left",
            valign="top",
            font_size=sp(13),
            font_name=MONO_FONT,
            color=C_OUTPUT,
            padding=(dp(12), dp(10)),
        )
        self.output_label._elyx_fg_role = "output"
        _register_theme_widget(self.output_label)
        self.output_label.bind(width=self.update_output_width,
                               texture_size=self.update_output_height)
        self.scroll.add_widget(self.output_label)
        output_area.add_widget(self.scroll)
        content.add_widget(output_area)

        # Shown only while the program is waiting for input(). Keep the same
        # input field, queue submission and visibility behavior.
        self.input_panel = BoxLayout(
            size_hint_y=None, height=0, opacity=0, disabled=True,
            padding=[dp(8), dp(6)], spacing=dp(7),
        )
        paint(self.input_panel, C_BAR)
        self.input_field = TextInput(
            hint_text="Type input and press Enter",
            multiline=False,
            font_size=sp(14),
            write_tab=False,
        )
        self.style_input(self.input_field)
        self.input_field.bind(on_text_validate=self.submit_input)
        send_button = IconButton(
            "send", label="Send input", bg=C_PRIMARY,
            size_hint=(None, None), size=(dp(42), dp(38)),
        )
        send_button.bind(on_release=self.submit_input)
        self.input_panel.add_widget(self.input_field)
        self.input_panel.add_widget(send_button)
        content.add_widget(self.input_panel)

        self.console.add_widget(content)
        return self.console

    def build_status_bar(self):
        bar = BoxLayout(size_hint_y=None, height=dp(22),
                        padding=[dp(10), 0], spacing=dp(10))
        paint(bar, C_STATUS)

        # Cursor line/column is intentionally omitted from the phone layout.
        self.state_label = make_label("Ready", size=11)
        info = f"Python {sys.version_info.major}.{sys.version_info.minor} \u00b7 UTF-8"
        info_label = make_label(info, size=11, halign="right", size_hint_x=None,
                                width=dp(120))
        bar.add_widget(self.state_label)
        bar.add_widget(info_label)
        return bar

    @staticmethod
    def style_input(field):
        field.background_normal = ""
        field.background_active = ""
        field.background_color = C_BG
        field.foreground_color = C_TEXT
        field.hint_text_color = C_MUTED
        field.cursor_color = C_ACCENT
        field._elyx_bg_role = "bg"
        field._elyx_fg_role = "text"
        field._elyx_hint_role = "muted"
        _register_theme_widget(field)
        field.padding = [dp(10), dp(12), dp(10), dp(8)]

    # ------------------------------------------------------------------
    # App lifecycle and keys
    # ------------------------------------------------------------------
    def on_pause(self):
        self.save_session()
        return True

    def on_resume(self):
        Clock.schedule_once(self.refresh_display, 0.2)
        Clock.schedule_once(self.recheck_storage_access, 0.5)

    def on_stop(self):
        terminal = getattr(self, "terminal_screen", None)
        if terminal is not None:
            try:
                terminal.on_leave()
            except Exception:
                pass
        self.close_game_screen()
        self.save_session()
        self.stop_capture()
        sys.stdout = self._orig_stdout
        sys.stderr = self._orig_stderr
        raise_in_thread(self.worker, StopRun)

    def on_keyboard(self, window, key, scancode=None, codepoint=None,
                    modifier=None):
        if key != 27:  # Android back button / Esc
            return False
        overlay = getattr(self, "turtle_overlay", None)
        if overlay is not None and overlay.parent is not None:
            self.close_turtle()
            return True
        game = sys.modules.get("pygame_host")
        if game is not None and game.is_open():
            game.request_close()
            return True
        if self.popup is not None:
            self.close_popup()
            return True
        if self._terminal_visible:
            self.close_terminal()
            return True
        if self.edit_bar_visible:
            self.exit_edit_mode()
            return True
        if self.search_panel is not None and self.search_panel.parent is not None:
            self.close_search()
            return True
        if self.editor.focus:
            self.editor.focus = False
            return True
        if self.has_unsaved_documents():
            self.guard_unsaved(self.exit_app)
            return True
        return False

    def on_key_down(self, window, key, scancode, codepoint, modifier):
        if "ctrl" not in modifier or not codepoint:
            return False
        letter = codepoint.lower()
        if letter == "s":
            self.save_file()
        elif letter == "o":
            self.show_open_dialog()
        elif letter == "n":
            self.new_file()
        elif letter == "r":
            self.run_code(None)
        elif letter == "f":
            self.open_search("find")
        elif letter == "h":
            self.open_search("replace")
        elif letter == "g":
            self.open_search("goto")
        elif letter == "a":
            self.select_all_text()
        elif letter == "c":
            self.copy_selection()
        elif letter == "x":
            self.cut_selection()
        elif letter == "v":
            self.paste_clipboard()
        else:
            return False
        return True

    def on_editor_focus(self, editor, focused):
        self.refresh_console_visibility()

    def refresh_console_visibility(self):
        # Hide the output panel only while the editor owns a visible IME.
        # input() keeps the console visible so its input field remains usable.
        typing = ((self.editor.focus or self._search_focused())
                  and self.kb_height > dp(80))
        self.set_console_visible(not typing)

    def measure_keyboard(self):
        """Return (visible, inset_height, manual_padding_height).

        The project deliberately uses Kivy's manual soft-input mode. Use real
        IME/window measurements instead of guessing from TextInput focus: a
        focused editor does not prove that Android actually opened the keyboard.
        """
        if not self._keyboard_visible and not (
                getattr(self, "editor", None) is not None and self.editor.focus
                or getattr(self, "input_field", None) is not None and self.input_field.focus
                or self._search_focused()
                or self.terminal_screen is not None
                and self.terminal_screen.command_input.focus):
            self._full_height = max(self._full_height, Window.height)

        shrunk = max(0, int(self._full_height - Window.height))
        raw = read_ime_height()
        reported = max(int(Window.keyboard_height or 0), int(raw or 0), shrunk)
        threshold = int(dp(100))
        visible = reported >= threshold

        if not visible:
            return False, 0, 0

        # When Android has already resized the window, don't apply the same
        # inset a second time. Otherwise lift the app exactly once per show/hide
        # transition; do not chase the keyboard's animated intermediate heights.
        padding = 0 if shrunk >= threshold else reported
        return True, reported, padding

    def poll_keyboard(self, dt):
        visible, height, padding = self.measure_keyboard()
        if visible != self._keyboard_visible:
            self._keyboard_visible = visible
            self.kb_height = height if visible else 0
            self.root_layout.padding = [0, 0, 0, padding if visible else 0]
            if self.terminal_screen is not None:
                self.terminal_screen.padding = self.root_layout.padding
            self.refresh_console_visibility()

    def set_console_visible(self, visible):
        parent = self.console.parent
        if visible and parent is None:
            # BoxLayout stores children in reverse visual order. Insert at
            # index=1 so the console returns BELOW the editor (and ABOVE the
            # symbol bar), matching the original root layout order.
            self.root_layout.add_widget(self.console, index=1)
        elif not visible and parent is not None:
            parent.remove_widget(self.console)

    def exit_app(self):
        # A deliberate Discard removes only dirty buffers from the saved session.
        self.open_documents = [
            document for document in self.open_documents
            if not document.get("dirty")
        ]
        self.active_document = None
        self.current_path = None
        self.dirty = False
        self.save_session()
        self.stop()

    # ------------------------------------------------------------------
    # Status bar and tab title
    # ------------------------------------------------------------------
    def set_state(self, text):
        # Keep the internal run/import state even though the blue status strip
        # is no longer part of the phone UI.
        self.state_text = text

    def flash(self, message, seconds=2.5):
        # Preserve the existing notification timing/state behaviour without
        # relying on a status-bar widget that is no longer displayed.
        if self._status_event is not None:
            self._status_event.cancel()
        self._flash_text = message
        self._status_event = Clock.schedule_once(self._end_flash, seconds)

    def _end_flash(self, dt):
        self._status_event = None
        self._flash_text = None

    def _new_document(self, path=None, text="", dirty=False, name=None):
        """Create an editor-buffer record without changing the visible editor."""
        if path:
            path = os.path.abspath(path)
            name = os.path.basename(path)
        elif not name:
            used = {doc.get("name") for doc in self.open_documents}
            name = "untitled.py"
            number = 2
            while name in used:
                name = "untitled%d.py" % number
                number += 1
        return {
            "path": path,
            "name": name or "untitled.py",
            "text": text if isinstance(text, str) else "",
            "dirty": bool(dirty),
            "cursor": (0, 0),
            "scroll_x": 0,
            "scroll_y": 0,
        }

    def _capture_active_document(self):
        """Copy the live editor state into the active tab's buffer record."""
        document = self.active_document
        if document is None or not hasattr(self, "editor"):
            return
        document["path"] = self.current_path
        document["name"] = (
            os.path.basename(self.current_path)
            if self.current_path else document.get("name", "untitled.py")
        )
        document["text"] = self.editor.text
        document["dirty"] = bool(self.dirty)
        try:
            document["cursor"] = tuple(self.editor.cursor)
            document["scroll_x"] = float(self.editor.scroll_x)
            document["scroll_y"] = float(self.editor.scroll_y)
        except Exception:
            pass

    def current_name(self):
        if self.current_path:
            return os.path.basename(self.current_path)
        if self.active_document is not None:
            return self.active_document.get("name", "untitled.py")
        return "untitled.py"

    def refresh_file_tabs(self):
        box = getattr(self, "file_tabs_box", None)
        if box is None:
            return
        box.clear_widgets()
        for document in self.open_documents:
            name = document.get("name") or "untitled.py"
            marker = "  •" if document.get("dirty") else ""
            active = document is self.active_document
            width = dp(min(190, max(76, len(name) * 7 + 24)))
            button = FlatButton(
                text=name + marker,
                bg=C_PRIMARY if active else C_BTN,
                size_hint=(None, 1), width=width,
                font_size=sp(11),
            )
            button.bind(on_release=partial(self.activate_document, document))
            box.add_widget(button)
        if self.active_document is not None:
            Clock.schedule_once(
                lambda _dt: setattr(self.file_tabs_scroll, "scroll_x", 1), 0
            )

    def update_tab(self):
        dot = DIRTY_DOT if self.dirty else ""
        self.tab_label.text = dot + escape_markup(self.current_name())
        self.file_button.color = C_ACCENT if self.dirty else C_TEXT
        self.refresh_file_tabs()

    def update_cursor(self, *args):
        # Keep the cursor location with its document so tab switching restores it.
        if self.active_document is not None:
            try:
                self.active_document["cursor"] = tuple(self.editor.cursor)
                self.active_document["scroll_x"] = float(self.editor.scroll_x)
                self.active_document["scroll_y"] = float(self.editor.scroll_y)
            except Exception:
                pass

    def set_dirty(self, flag):
        self.dirty = bool(flag)
        if self.active_document is not None:
            self.active_document["dirty"] = self.dirty
        self.update_tab()

    # ------------------------------------------------------------------
    # Editor content, files and session
    # ------------------------------------------------------------------
    def on_editor_text(self, editor, value):
        if self._loading:
            return
        if self.active_document is not None:
            self.active_document["text"] = value
        if not self.dirty:
            self.set_dirty(True)
        # Debounced draft save so an Android kill doesn't lose work.
        if self._autosave_event is not None:
            self._autosave_event.cancel()
        self._autosave_event = Clock.schedule_once(self.save_session, 2.0)

    def set_editor_text(self, text):
        self._loading = True
        try:
            self.editor.text = text
        finally:
            self._loading = False
        self.editor.cursor = (0, 0)
        self.editor.scroll_x = 0
        self.editor.scroll_y = 0
        try:
            self.editor.reset_undo()
        except Exception:
            pass

    def activate_document(self, document, instance=None, persist=True):
        """Switch to an already-open file while preserving every buffer."""
        if not any(item is document for item in self.open_documents):
            return
        if document is self.active_document:
            return

        self._capture_active_document()
        was_focused = bool(self.editor.focus)
        self.active_document = document
        self.current_path = document.get("path")
        self.dirty = bool(document.get("dirty"))
        # set_editor_text resets cursor/scroll and emits cursor bindings, so
        # capture the saved view position before replacing the visible buffer.
        saved_cursor = tuple(document.get("cursor", (0, 0)))
        saved_scroll_x = float(document.get("scroll_x", 0))
        saved_scroll_y = float(document.get("scroll_y", 0))
        self.set_editor_text(document.get("text", ""))
        try:
            self.editor.cursor = saved_cursor
            self.editor.scroll_x = saved_scroll_x
            self.editor.scroll_y = saved_scroll_y
        except Exception:
            self.editor.cursor = (0, 0)
        self.update_tab()
        self.update_suggestions()
        if was_focused:
            self.editor.focus = True
        if persist:
            self.save_session()

    def new_file(self):
        document = self._new_document(text="", dirty=False)
        self.open_documents.append(document)
        self.activate_document(document)
        self.editor.focus = True
        self.flash("New file")

    def open_example(self, name, code):
        """Open a bundled example in an editable, unsaved editor tab."""
        for document in self.open_documents:
            if (not document.get("path")
                    and document.get("name") == name
                    and document.get("text") == code):
                self.activate_document(document)
                self.flash("Example opened: %s" % name)
                return

        document = self._new_document(text=code, dirty=False, name=name)
        self.open_documents.append(document)
        self.activate_document(document)
        self.save_session()
        self.flash("Example opened: %s" % name)

    def close_file(self):
        """Close only the active tab, protecting unsaved edits."""
        document = self.active_document
        if document is None:
            return
        self._capture_active_document()
        name = document.get("name") or self.current_name()

        def remove_document():
            if not any(item is document for item in self.open_documents):
                return
            try:
                old_index = self.open_documents.index(document)
            except ValueError:
                return

            self.open_documents.remove(document)
            self.active_document = None
            self.current_path = None
            self.dirty = False

            if self.open_documents:
                # Select the tab now occupying the closed tab's position;
                # if the last tab was closed, this selects the one to its left.
                next_index = min(old_index, len(self.open_documents) - 1)
                self.activate_document(self.open_documents[next_index])
            else:
                blank = self._new_document(text="", dirty=False)
                self.open_documents.append(blank)
                self.active_document = blank
                self.set_editor_text("")
                self.update_tab()
                self.save_session()
            self.flash("Closed %s" % name)

        if document.get("dirty") or self.dirty:
            self.show_dialog(
                "Unsaved changes",
                "Save changes to %s before closing this tab?" % name,
                [
                    ("Cancel", None, "neutral"),
                    ("Discard", remove_document, "danger"),
                    ("Save", lambda: self.save_file(then=remove_document), "primary"),
                ],
                height=dp(220),
            )
        else:
            remove_document()

    def open_file(self, path):
        path = os.path.abspath(path)
        for document in self.open_documents:
            if document.get("path") and os.path.abspath(document["path"]) == path:
                self.activate_document(document)
                self.flash(f"Switched to {os.path.basename(path)}")
                return
        try:
            text = read_text_file(path)
        except Exception as exc:
            self.show_message("Could not open file", str(exc))
            return
        document = self._new_document(path=path, text=text, dirty=False)
        self.open_documents.append(document)
        self.activate_document(document)
        self.save_session()
        self.flash(f"Opened {os.path.basename(path)}")

    def _reset_documents(self, text="", create=True):
        """Discard the old workspace's open-tab list and start a fresh one."""
        self.open_documents = []
        self.active_document = None
        self.current_path = None
        self.dirty = False
        self.set_editor_text(text)
        if create:
            document = self._new_document(text=text, dirty=False)
            self.open_documents.append(document)
            self.active_document = document
        self.update_tab()
        self.save_session()

    def save_file(self, then=None):
        if not self.current_path:
            self.show_save_as(then)
            return
        self.write_current(self.current_path, then)

    def write_current(self, path, then=None):
        path = os.path.abspath(path)
        for document in self.open_documents:
            if (document is not self.active_document and document.get("path")
                    and os.path.abspath(document["path"]) == path):
                self.show_message(
                    "File already open",
                    "That file is already open in another tab. Switch to that tab to edit it.",
                )
                return
        try:
            write_text_file(path, self.editor.text)
        except Exception as exc:
            self.show_message("Could not save file", str(exc))
            return
        self.current_path = path
        if self.active_document is not None:
            self.active_document["path"] = path
            self.active_document["name"] = os.path.basename(path)
            self.active_document["text"] = self.editor.text
        self.set_dirty(False)
        self.save_session()
        self.flash(f"Saved {os.path.basename(path)}")
        if then is not None:
            then()

    def list_files(self):
        entries = []
        try:
            names = os.listdir(self.workspace)
        except OSError:
            return entries
        for name in names:
            path = os.path.join(self.workspace, name)
            if name.lower().endswith(".py") and os.path.isfile(path):
                stat = os.stat(path)
                entries.append((name, path, stat.st_size, stat.st_mtime))
        entries.sort(key=lambda item: item[3], reverse=True)
        return entries

    def session_path(self):
        return os.path.join(self.user_data_dir, "session.json")

    def save_session(self, *args):
        self._capture_active_document()
        documents = []
        for document in self.open_documents:
            path = document.get("path")
            dirty = bool(document.get("dirty"))
            documents.append({
                "path": path,
                "name": document.get("name", "untitled.py"),
                # Clean saved files are read from disk on restore. Unsaved and
                # untitled buffers are included so switching tabs never loses text.
                "text": (document.get("text", "")
                         if dirty or not path else None),
                "dirty": dirty,
                "cursor": list(document.get("cursor", (0, 0))),
                "scroll_x": document.get("scroll_x", 0),
                "scroll_y": document.get("scroll_y", 1),
            })
        try:
            data = {
                "path": self.current_path,
                "workspace": self.workspace,
                "dirty": self.dirty,
                "text": self.editor.text if self.dirty else None,
                "documents": documents,
                "active_index": next(
                    (i for i, item in enumerate(self.open_documents)
                     if item is self.active_document), 0
                ),
            }
            write_text_file(self.session_path(), json.dumps(data))
        except Exception:
            pass

    def load_session(self):
        try:
            with open(self.session_path(), "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except Exception:
            return

        saved_documents = data.get("documents")
        if isinstance(saved_documents, list) and saved_documents:
            self.open_documents = []
            self.active_document = None
            root_abs = os.path.abspath(self.workspace)
            for saved in saved_documents:
                if not isinstance(saved, dict):
                    continue
                path = saved.get("path")
                if path:
                    try:
                        path_abs = os.path.abspath(path)
                        inside = os.path.commonpath((path_abs, root_abs)) == root_abs
                    except (TypeError, ValueError, OSError):
                        inside = False
                    if not inside or not os.path.isfile(path_abs):
                        # Preserve an unsaved buffer even if its original file
                        # was removed; it becomes an untitled document instead.
                        if saved.get("dirty") and isinstance(saved.get("text"), str):
                            path = None
                        else:
                            continue
                    else:
                        path = path_abs
                text = saved.get("text")
                if not isinstance(text, str):
                    if path:
                        try:
                            text = read_text_file(path)
                        except Exception:
                            continue
                    else:
                        text = ""
                document = self._new_document(
                    path=path, text=text, dirty=bool(saved.get("dirty")),
                    name=saved.get("name"),
                )
                cursor = saved.get("cursor", (0, 0))
                if isinstance(cursor, (list, tuple)) and len(cursor) == 2:
                    try:
                        document["cursor"] = (int(cursor[0]), int(cursor[1]))
                    except (TypeError, ValueError):
                        pass
                for key in ("scroll_x", "scroll_y"):
                    try:
                        document[key] = float(saved.get(key, document[key]))
                    except (TypeError, ValueError):
                        pass
                self.open_documents.append(document)

            if self.open_documents:
                try:
                    index = int(data.get("active_index", 0))
                except (TypeError, ValueError):
                    index = 0
                index = max(0, min(index, len(self.open_documents) - 1))
                self.activate_document(
                    self.open_documents[index], persist=False
                )
                return

        # Backward compatibility with the original single-file session format.
        path = data.get("path")
        if path:
            try:
                path_abs = os.path.abspath(path)
                root_abs = os.path.abspath(self.workspace)
                inside_workspace = os.path.commonpath((path_abs, root_abs)) == root_abs
            except (TypeError, ValueError, OSError):
                inside_workspace = False
            if not inside_workspace or not os.path.isfile(path_abs):
                path = None
            else:
                path = path_abs
        if data.get("dirty") and isinstance(data.get("text"), str):
            self.set_editor_text(data["text"])
            self.current_path = path
            self.set_dirty(True)
        elif path:
            try:
                self.set_editor_text(read_text_file(path))
                self.current_path = path
                self.set_dirty(False)
            except Exception:
                pass
        document = self._new_document(
            self.current_path, self.editor.text, self.dirty
        )
        self.open_documents = [document]
        self.active_document = document
        self._capture_active_document()

    # ------------------------------------------------------------------
    # Popups and dialogs
    # ------------------------------------------------------------------
    def open_popup(self, title, content, size_hint=(0.92, None),
                   height=dp(220), pos_hint=None):
        self.close_popup()
        popup = Popup(
            title=title,
            content=content,
            size_hint=size_hint,
            height=height,
            pos_hint=pos_hint or {"center_x": 0.5, "center_y": 0.5},
            background="",
            background_color=C_PANEL,
            overlay_color=(0, 0, 0, 0.65),
            separator_color=C_ACCENT,
            separator_height=dp(2),
            title_color=C_TEXT,
            title_size=sp(15),
        )
        popup.bind(on_dismiss=lambda *a: self._popup_closed(popup))
        self.popup = popup
        return popup

    def _popup_closed(self, popup):
        if self.popup is popup:
            self.popup = None

    def close_popup(self):
        popup, self.popup = self.popup, None
        if popup is not None:
            popup.dismiss()

    def show_dialog(self, title, message, actions, height=dp(210)):
        """actions: list of (label, callback or None, kind) with kind in
        'primary', 'danger' or 'neutral'."""
        self.editor.focus = False
        content = BoxLayout(orientation="vertical", padding=dp(14),
                            spacing=dp(12))
        content.add_widget(make_label(message[:400], size=14, valign="top"))
        row = BoxLayout(size_hint_y=None, height=dp(44), spacing=dp(8))
        popup = self.open_popup(title, content, height=height)
        colors = {"primary": C_PRIMARY, "danger": C_STOP}
        action_icons = {
            "OK": "check", "Cancel": "x", "Save": "save",
            "Overwrite": "save", "Delete": "trash", "Continue": "arrow-right",
            "Not now": "x", "Allow": "check", "Keep private": "x",
            "Use Elyx folder": "folder",
        }
        for label, callback, kind in actions:
            button = IconButton(
                action_icons.get(label, "check" if kind == "primary" else
                                 "trash" if kind == "danger" else "file"),
                text=label, bg=colors.get(kind, C_BTN),
                size_hint_x=1,
            )
            button.bind(on_release=partial(self._dialog_action, popup, callback))
            row.add_widget(button)
        content.add_widget(row)
        popup.open()

    def _dialog_action(self, popup, callback, instance):
        popup.dismiss()
        if callback is not None:
            Clock.schedule_once(lambda dt: callback(), 0)

    def show_message(self, title, message):
        self.show_dialog(title, message, [("OK", None, "primary")])

    def has_unsaved_documents(self):
        return bool(self.dirty or any(
            document.get("dirty") for document in self.open_documents
        ))

    def guard_unsaved(self, then):
        """Run `then` only after all dirty tabs are saved or explicitly discarded."""
        dirty_documents = [
            document for document in self.open_documents
            if document.get("dirty")
        ]
        if not dirty_documents and not self.dirty:
            then()
            return
        if not any(document is self.active_document
                   for document in dirty_documents):
            if dirty_documents:
                self.activate_document(dirty_documents[0])

        count = len(dirty_documents) or 1
        if count > 1:
            message = (
                "%d open files have unsaved changes. Save each tab before "
                "continuing, or discard all of them." % count
            )
            discard_label = "Discard all"
        else:
            message = (
                "Save changes to %s before continuing?" % self.current_name()
            )
            discard_label = "Discard"

        self.show_dialog(
            "Unsaved changes", message,
            [
                ("Cancel", None, "neutral"),
                (discard_label, then, "danger"),
                ("Save", lambda: self.save_file(
                    then=partial(self._guard_unsaved_next, then)
                ), "primary"),
            ],
        )

    def _guard_unsaved_next(self, then):
        """Continue the save/discard check after saving one dirty tab."""
        self.guard_unsaved(then)

    def _save_all_documents_then(self, then):
        """Save dirty tabs one by one, then invoke the supplied callback."""
        dirty_documents = [
            document for document in self.open_documents
            if document.get("dirty")
        ]
        if not dirty_documents and not self.dirty:
            then()
            return
        target = dirty_documents[0] if dirty_documents else self.active_document
        if target is not None and target is not self.active_document:
            self.activate_document(target)
        self.save_file(then=partial(self._save_all_documents_then, then))

    # ------------------------------------------------------------------
    # Storage: the workspace folder and storage access
    # ------------------------------------------------------------------
    def check_storage_prompt(self, dt=None):
        """First launch only: explain storage access and offer to turn it on."""
        if platform != "android" or self.has_storage_access:
            return
        if self.storage_settings.get("asked"):
            return
        self.storage_settings["asked"] = True
        save_storage_settings(self.user_data_dir, self.storage_settings)
        self.show_dialog(
            "Allow storage access",
            "Elyx can work directly on files in your phone's storage (in "
            "an Elyx folder), so other apps can see them too.\n\n"
            "Without it, your files stay private inside the app.",
            [("Not now", None, "neutral"),
             ("Allow", self.request_storage_access, "primary")],
            height=dp(290),
        )

    def request_storage_access(self):
        try:
            request_android_storage_access()
        except Exception as exc:
            self.show_message(
                "Storage access",
                "Could not open the permission screen: %s" % exc)

    def recheck_storage_access(self, dt=None):
        """After returning from Android's permission screen."""
        granted = storage_access_granted()
        if granted == self.has_storage_access:
            return
        self.has_storage_access = granted
        if not granted:
            if self.workspace != self.default_workspace:
                self.flash("Storage access is off - saving may fail.")
            return
        folder_is_writable(self.shared_workspace)  # creates the Elyx folder
        if self.workspace == self.default_workspace:
            self.show_dialog(
                "Use the Elyx folder?",
                "Storage access is on. Use %s as your workspace? Files "
                "already in Elyx will be moved there."
                % friendly_path(self.shared_workspace),
                [("Keep private", None, "neutral"),
                 ("Use Elyx folder", self.adopt_shared_workspace, "primary")],
                height=dp(300),
            )

    def adopt_shared_workspace(self):
        self.guard_unsaved(self._adopt_shared_workspace_now)

    def _adopt_shared_workspace_now(self):
        target = self.shared_workspace
        if not folder_is_writable(target):
            self.show_message(
                "Storage access",
                "Elyx can't write to %s on this phone, so your files stay "
                "private." % friendly_path(target))
            return
        moved, skipped = move_tree(self.default_workspace, target)
        self.switch_workspace(target)
        note = "Moved %d file%s to %s." % (
            moved, "" if moved == 1 else "s", friendly_path(target))
        if skipped:
            note += " %d already existed there and were left alone." % skipped
        self.show_message("Elyx folder ready", note)

    def switch_workspace(self, path, remember=True):
        """Make `path` the folder Elyx edits, runs and browses."""
        self.purge_workspace_modules()  # uses the old workspace path: do first
        if self.workspace in sys.path:
            sys.path.remove(self.workspace)
        self.workspace = path
        if path not in sys.path:
            sys.path.insert(0, path)
        self._explorer_current_dir = path
        self._reset_documents("", create=False)

        entrypoint = os.path.join(path, "main.py")
        if not os.path.isfile(entrypoint):
            files = self.list_files()
            entrypoint = files[0][1] if files else None
        if entrypoint:
            self.open_file(entrypoint)
        else:
            self._reset_documents("", create=True)

        if remember:
            if path == self.default_workspace:
                self.storage_settings.pop("workspace", None)
            else:
                self.storage_settings["workspace"] = path
            save_storage_settings(self.user_data_dir, self.storage_settings)
        self.save_session()
        self.flash("Folder: %s" % friendly_path(path))

    def choose_workspace_folder(self):
        """Pick the folder Elyx works in, using Elyx's own folder browser."""
        if self.worker is not None:
            self.flash("Stop the running program before changing folders.")
            return
        if platform == "android" and not self.has_storage_access:
            self.show_dialog(
                "Storage access needed",
                "Allow storage access to browse and use folders on your phone.",
                [("Not now", None, "neutral"),
                 ("Allow", self.request_storage_access, "primary")],
                height=dp(240),
            )
            return
        self.guard_unsaved(lambda: self.show_folder_picker(self.workspace))

    def show_folder_picker(self, directory=None):
        root = os.path.realpath(shared_storage_root())
        current = os.path.realpath(directory or self.workspace)
        if not is_path_inside(root, current):
            current = root
        content = BoxLayout(orientation="vertical", padding=dp(10),
                            spacing=dp(6))
        content.add_widget(make_label(
            friendly_path(current), size=12, color=C_MUTED, valign="top",
            size_hint_y=None, height=dp(34)))

        scroll = ScrollView(do_scroll_x=False, bar_width=dp(4))
        box = BoxLayout(orientation="vertical", size_hint_y=None,
                        spacing=dp(4))
        box.bind(minimum_height=box.setter("height"))

        def add_row(icon, text, target):
            button = IconButton(
                icon, text=text, bg=C_BTN, size_hint_y=None, height=dp(46),
                halign="left", padding=[dp(42), 0])
            button.bind(size=lambda w, sz: setattr(
                w, "text_size", (sz[0] - dp(48), sz[1])))
            button.bind(on_release=lambda *a: self.show_folder_picker(target))
            box.add_widget(button)

        if current != root:
            add_row("arrow-up", ".. (up one level)", os.path.dirname(current))
        names = list_subfolders(current)
        for name in names:
            add_row("folder", name, os.path.join(current, name))
        if not names:
            box.add_widget(make_label(
                "No folders here.", size=13, color=C_MUTED, halign="center",
                size_hint_y=None, height=dp(40)))
        scroll.add_widget(box)
        content.add_widget(scroll)

        row = BoxLayout(size_hint_y=None, height=dp(44), spacing=dp(6))
        cancel = IconButton("x", text="Cancel", bg=C_BAR)
        new_folder = IconButton("folder-plus", text="New", bg=C_BTN)
        use = IconButton("check", text="Use this", bg=C_PRIMARY)
        for button in (cancel, new_folder, use):
            row.add_widget(button)
        content.add_widget(row)

        popup = self.open_popup("Choose folder", content,
                                size_hint=(0.94, 0.8))
        cancel.bind(on_release=lambda *a: popup.dismiss())
        new_folder.bind(
            on_release=lambda *a: self.show_new_folder_dialog(current))
        use.bind(on_release=lambda *a: self._use_folder(popup, current))
        popup.open()

    def _use_folder(self, popup, path):
        popup.dismiss()
        if not folder_is_writable(path):
            self.show_message(
                "Can't use this folder",
                "Elyx can't write to %s. Pick another folder."
                % friendly_path(path))
            return
        Clock.schedule_once(lambda dt: self.switch_workspace(path), 0)

    def show_new_folder_dialog(self, parent):
        content = BoxLayout(orientation="vertical", padding=dp(14),
                            spacing=dp(8))
        field = TextInput(hint_text="Folder name", multiline=False,
                          font_size=sp(15), size_hint_y=None, height=dp(44),
                          write_tab=False)
        self.style_input(field)
        error = make_label("", size=12, color=C_STOP, size_hint_y=None,
                           height=dp(20))
        row = BoxLayout(size_hint_y=None, height=dp(44), spacing=dp(8))
        cancel = IconButton("x", text="Cancel")
        create = IconButton("folder-plus", text="Create", bg=C_PRIMARY)
        row.add_widget(cancel)
        row.add_widget(create)
        for widget in (field, error, row):
            content.add_widget(widget)
        popup = self.open_popup("New folder", content, height=dp(250),
                                pos_hint={"center_x": 0.5, "top": 0.93})

        def make(*args):
            name = field.text.strip()
            if (not name or name in (".", "..") or "/" in name
                    or "\\" in name):
                error.text = "Use a simple folder name."
                return
            path = os.path.join(parent, name)
            try:
                os.makedirs(path, exist_ok=False)
            except OSError as exc:
                error.text = "Could not create it: %s" % (exc.strerror or exc)
                return
            popup.dismiss()
            Clock.schedule_once(lambda dt: self.show_folder_picker(path), 0)

        def back(*args):
            popup.dismiss()
            Clock.schedule_once(lambda dt: self.show_folder_picker(parent), 0)

        cancel.bind(on_release=back)
        create.bind(on_release=make)
        field.bind(on_text_validate=make)
        popup.bind(on_open=lambda *a: Clock.schedule_once(
            lambda dt: setattr(field, "focus", True), 0.1))
        popup.open()

    def load_theme_preference(self):
        """Load the last selected editor theme, falling back to Elyx Dark."""
        try:
            path = os.path.join(self.user_data_dir, "theme.json")
            with open(path, "r", encoding="utf-8") as handle:
                saved = json.load(handle)
            name = saved.get("theme") if isinstance(saved, dict) else None
            return name if name in THEMES else DEFAULT_THEME
        except (OSError, ValueError, TypeError):
            return DEFAULT_THEME

    def save_theme_preference(self):
        """Persist the selected theme independently of editor session data."""
        try:
            path = os.path.join(self.user_data_dir, "theme.json")
            temp_path = path + ".tmp"
            with open(temp_path, "w", encoding="utf-8") as handle:
                json.dump({"theme": self.theme_name}, handle)
            os.replace(temp_path, path)
        except OSError:
            pass

    def apply_theme(self, name, persist=True, initial=False):
        """Apply one built-in palette to existing and newly created widgets."""
        global _ACTIVE_THEME_NAME, _ACTIVE_THEME
        global C_BG, C_BAR, C_PANEL, C_GUTTER, C_BORDER, C_TEXT, C_MUTED
        global C_ACCENT, C_OUTPUT, C_BTN, C_RUN, C_STOP, C_PRIMARY, C_STATUS

        if name not in THEMES:
            name = DEFAULT_THEME
        _ACTIVE_THEME_NAME = name
        _ACTIVE_THEME = get_theme(name)
        self.theme_name = name
        palette = _ACTIVE_THEME["colors"]
        SearchHighlighter.MATCH_COLOR = _c(palette["search"])
        SearchHighlighter.CURRENT_COLOR = _c(palette["search_current"])

        # Replace the shared colour constants used by the existing drawing code.
        for role, constant in _THEME_ROLE_CONSTANTS.items():
            globals()[constant] = _c(palette[role])
        Window.clearcolor = C_BG

        # Recolour every live widget that was created from a shared palette role.
        live_refs = []
        for reference in _ACTIVE_PAINT_WIDGETS:
            widget = reference()
            if widget is None:
                continue
            live_refs.append(reference)
            bg_role = getattr(widget, "_elyx_bg_role", None)
            if bg_role in palette:
                instruction = getattr(widget, "_elyx_bg_instruction", None)
                if instruction is not None:
                    instruction.rgba = _c(palette[bg_role])
                if hasattr(widget, "bg"):
                    widget.bg = _c(palette[bg_role])
                    refresh = getattr(widget, "_refresh", None)
                    if callable(refresh):
                        refresh()
            fg_role = getattr(widget, "_elyx_fg_role", None)
            if fg_role in palette and hasattr(widget, "color"):
                widget.color = _c(palette[fg_role])
                if hasattr(widget, "disabled_color"):
                    widget.disabled_color = tuple(widget.color[:3]) + (0.4,)
            hint_role = getattr(widget, "_elyx_hint_role", None)
            if hint_role in palette and hasattr(widget, "hint_text_color"):
                widget.hint_text_color = _c(palette[hint_role])
            if isinstance(widget, IconButton):
                try:
                    widget._draw_icon()
                except Exception:
                    pass
        _ACTIVE_PAINT_WIDGETS[:] = live_refs

        # The editor has its own syntax style and selection/caret colours.
        editor = getattr(self, "editor", None)
        if editor is not None:
            editor.foreground_color = C_TEXT
            editor.cursor_color = C_ACCENT
            editor.selection_color = _c(palette["selection"])
            try:
                editor.style_name = _ACTIVE_THEME.get("pygments", "dracula")
                editor._trigger_refresh_text()
            except Exception:
                try:
                    editor._refresh_text()
                except Exception:
                    pass
            try:
                editor._redraw_text()
            except Exception:
                pass

        # Update widgets that draw directly on canvas using the shared globals.
        for name_attr in ("gutter", "indent_guides", "bracket_matcher",
                          "search_highlighter", "selection_handles"):
            visual = getattr(self, name_attr, None)
            if visual is None:
                continue
            try:
                if name_attr == "gutter":
                    visual.redraw()
                else:
                    visual.schedule()
            except Exception:
                pass
        handles = getattr(self, "selection_handles", None)
        if handles is not None:
            handles.loupe.color = C_TEXT
        highlighter = getattr(self, "search_highlighter", None)
        if highlighter is not None:
            highlighter.MATCH_COLOR = _c(palette["search"])
            highlighter.CURRENT_COLOR = _c(palette["search_current"])
            highlighter.schedule()

        # Popups are attached to the Window rather than the app root.
        popup = getattr(self, "popup", None)
        if popup is not None:
            popup.background_color = C_PANEL
            popup.separator_color = C_ACCENT
            popup.title_color = C_TEXT

        if hasattr(self, "file_button"):
            self.update_tab()
        if persist and not initial:
            self.save_theme_preference()

    def show_main_menu(self, instance=None):
        """Main hamburger menu: examples, themes, and the terminal."""
        self.editor.focus = False
        content = BoxLayout(orientation="vertical", padding=dp(12),
                            spacing=dp(8))
        popup = self.open_popup(
            "Elyx Menu", content, size_hint=(0.88, None), height=dp(250)
        )
        for label, icon, callback in (
                ("Examples library", "file-code", self.show_examples_menu),
                ("Editor themes", "palette", self.show_themes_menu),
                ("Terminal", "terminal", self.open_terminal)):
            button = IconButton(
                icon, text=label, bg=C_BTN, size_hint_y=None, height=dp(50),
                padding=[dp(42), 0],
            )
            button.bind(on_release=partial(
                self._dialog_action, popup, callback))
            content.add_widget(button)
        close = IconButton(
            "x", text="Close", bg=C_BAR, size_hint_y=None, height=dp(42))
        close.bind(on_release=lambda *args: popup.dismiss())
        content.add_widget(close)
        popup.open()

    def open_terminal(self, instance=None):
        """Replace the editor surface with Elyx's full-screen terminal."""
        if self._terminal_visible:
            return
        # A currently running editor program may continue in the background;
        # Program Console can attach to its existing output and input queue.
        try:
            from terminal import TerminalScreen
            self.editor.focus = False
            handles = getattr(self, "selection_handles", None)
            if handles is not None and handles.parent is Window:
                Window.remove_widget(handles)
            self.terminal_screen = TerminalScreen(self, self.close_terminal)
            if self.editor_root.parent is not None:
                Window.remove_widget(self.editor_root)
            self.terminal_screen.padding = self.root_layout.padding
            Window.add_widget(self.terminal_screen)
            self._terminal_visible = True
        except Exception as exc:
            if self.editor_root.parent is None:
                Window.add_widget(self.editor_root)
            self.terminal_screen = None
            self._terminal_visible = False
            self.show_message(
                "Terminal unavailable",
                "%s: %s\nCheck that terminal.py is beside ide_main.py." %
                (type(exc).__name__, exc),
            )

    def close_terminal(self, *_args):
        """Return from the terminal to the existing editor without rebuilding it."""
        screen = self.terminal_screen
        if screen is None or not self._terminal_visible:
            return
        program_was_waiting = bool(
            getattr(screen, "_program_input_waiting", False) and
            self.worker is not None
        )
        try:
            screen.on_leave()
        except Exception:
            pass
        if screen.parent is not None:
            Window.remove_widget(screen)
        if self.editor_root.parent is None:
            Window.add_widget(self.editor_root)
        self.terminal_screen = None
        self._terminal_visible = False
        Clock.schedule_once(self._attach_handles, 0.05)
        Clock.schedule_once(self.refresh_display, 0.1)
        if program_was_waiting:
            Clock.schedule_once(self.show_input_panel, 0.12)

    def show_themes_menu(self, instance=None):
        """Display the six built-in themes and apply a selection immediately."""
        self.editor.focus = False
        scroll = ScrollView(
            do_scroll_x=False, do_scroll_y=True, bar_width=dp(3),
            scroll_type=["bars", "content"],
        )
        items = BoxLayout(
            orientation="vertical", size_hint_y=None,
            padding=[dp(10), dp(8), dp(10), dp(8)], spacing=dp(7),
        )
        items.bind(minimum_height=items.setter("height"))
        scroll.add_widget(items)
        popup = self.open_popup(
            "Editor Themes", scroll, size_hint=(0.92, None),
            height=min(dp(570), Window.height * 0.82),
        )
        for theme_name, details in THEMES.items():
            colors = details["colors"]
            selected = theme_name == self.theme_name
            marker = "  ✓" if selected else ""
            button = FlatButton(
                text=theme_name + marker + "\n" + details["description"],
                bg=_c(colors["button"]), fg=_c(colors["text"]),
                size_hint_y=None, height=dp(58), font_size=sp(12),
                halign="left", valign="middle", padding=[dp(14), dp(7)],
            )
            button.bind(size=lambda widget, value: setattr(
                widget, "text_size", (widget.width - dp(28), None)))
            button.bind(on_release=partial(
                self._choose_theme, popup, theme_name))
            items.add_widget(button)

        close = IconButton(
            "x", text="Close", bg=C_BAR, size_hint_y=None, height=dp(42))
        close.bind(on_release=lambda *args: popup.dismiss())
        items.add_widget(close)
        popup.open()

    def _choose_theme(self, popup, name, instance=None):
        popup.dismiss()
        self.apply_theme(name, persist=True)
        self.set_state("Theme: " + name)

    def show_examples_menu(self, instance=None):
        """Show built-in sample programs grouped by topic."""
        self.editor.focus = False
        scroll = ScrollView(
            do_scroll_x=False, do_scroll_y=True, bar_width=dp(3),
            scroll_type=["bars", "content"],
        )
        items_box = BoxLayout(
            orientation="vertical", size_hint_y=None,
            padding=[dp(10), dp(8), dp(10), dp(8)], spacing=dp(6),
        )
        items_box.bind(minimum_height=items_box.setter("height"))
        scroll.add_widget(items_box)
        popup_height = min(dp(610), Window.height * 0.84)
        popup = self.open_popup(
            "Examples", scroll, size_hint=(0.92, None), height=popup_height
        )

        section_icons = {
            "Python & classic algorithms": "file-code",
            "Turtle graphics": "pencil",
            "Pygame projects": "play",
        }
        for section, examples in EXAMPLE_PROGRAMS:
            heading = make_label(
                section, size=12, color=C_ACCENT, bold=True,
                size_hint_y=None, height=dp(28),
            )
            items_box.add_widget(heading)
            for title, filename, code in examples:
                button = IconButton(
                    section_icons.get(section, "file-code"),
                    text=title, bg=C_BTN, size_hint_y=None, height=dp(46),
                    padding=[dp(42), 0], font_size=sp(12),
                )
                button.bind(on_release=partial(
                    self._dialog_action, popup,
                    partial(self.open_example, filename, code),
                ))
                items_box.add_widget(button)

        close = IconButton(
            "x", text="Close", bg=C_BAR, size_hint_y=None,
            height=dp(42),
        )
        close.bind(on_release=lambda *args: popup.dismiss())
        items_box.add_widget(close)
        popup.open()

    def show_file_menu(self, instance=None):
        """File actions without shrinking the editor."""
        self.editor.focus = False
        content = BoxLayout(orientation="vertical", padding=dp(12),
                            spacing=dp(7))
        popup = self.open_popup(
            "File", content, size_hint=(0.90, None),
            height=min(dp(650), Window.height * 0.86)
        )
        content.add_widget(make_label(
            text="Folder: %s" % friendly_path(self.workspace), size=11,
            color=C_MUTED, valign="top", size_hint_y=None, height=dp(38),
        ))

        actions = [
            ("Project explorer", "folder-open", self.open_project_explorer),
            ("New file", "file-plus", self.new_file),
            ("Open file", "folder", self.show_open_dialog),
            ("Open from storage", "folder-open", self.open_from_storage),
            ("Import into folder", "import", self.import_from_storage),
            ("Close file", "x", self.close_file),
            ("Edit actions", "pencil", self.show_edit_menu),
            ("Save", "save", self.save_file),
            ("Save as", "file-plus", self.show_save_as),
            ("Change folder", "folder", self.choose_workspace_folder),
        ]
        if platform == "android" and not self.has_storage_access:
            actions.append(
                ("Allow storage access", "check", self.request_storage_access))
        elif platform == "android" and self.workspace != self.shared_workspace:
            actions.append(
                ("Use Elyx folder", "folder", self.adopt_shared_workspace))

        # The list scrolls so that it fits on small screens.
        scroll = ScrollView(do_scroll_x=False, bar_width=dp(4))
        rows = BoxLayout(orientation="vertical", size_hint_y=None,
                         spacing=dp(7))
        rows.bind(minimum_height=rows.setter("height"))
        scroll.add_widget(rows)
        content.add_widget(scroll)
        for label, icon, callback in actions:
            button = IconButton(
                icon, text=label, bg=C_BTN, size_hint_y=None, height=dp(48),
                padding=[dp(42), 0],
            )
            button.bind(on_release=partial(self._dialog_action, popup, callback))
            rows.add_widget(button)

        close = IconButton(
            "x", label="Close", bg=C_BAR,
            size_hint_x=None, width=dp(44), size_hint_y=None, height=dp(42),
        )
        close.bind(on_release=lambda *args: popup.dismiss())
        content.add_widget(close)
        popup.open()

    # ------------------------------------------------------------------
    # Edit mode: a contextual bar (select all, cut, copy, paste, undo, redo)
    # that replaces the top bar while text is selected, like Pydroid.
    # ------------------------------------------------------------------
    def _ensure_edit_bar(self):
        if self.edit_bar is not None:
            return self.edit_bar
        bar = BoxLayout(size_hint_y=None, height=dp(42),
                        padding=[dp(6), dp(3), dp(6), dp(3)], spacing=dp(4))
        paint(bar, C_BAR)
        with bar.canvas.after:
            Color(*C_ACCENT)
            underline = Rectangle(pos=bar.pos, size=(bar.width, dp(2)))
        bar.bind(
            pos=lambda w, v: setattr(underline, "pos", w.pos),
            size=lambda w, v: setattr(underline, "size", (w.width, dp(2))),
        )

        def tool(icon, label, callback):
            button = IconButton(icon, label=label, bg=C_BAR,
                                size_hint=(None, 1), width=dp(46))
            button.bind(on_release=lambda *args: callback())
            return button

        self.edit_back_btn = tool("arrow-left", "Close edit mode", self.exit_edit_mode)
        self.edit_all_btn = tool("select-all", "Select all", self.edit_select_all)
        self.edit_cut_btn = tool("cut", "Cut", self.edit_cut)
        self.edit_copy_btn = tool("copy", "Copy", self.edit_copy)
        self.edit_paste_btn = tool("clipboard", "Paste", self.edit_paste)
        self.edit_undo_btn = tool("undo", "Undo", self.edit_undo)
        self.edit_redo_btn = tool("redo", "Redo", self.edit_redo)
        self.edit_bar = bar
        return bar

    def _refresh_edit_bar(self):
        bar = self._ensure_edit_bar()
        bar.clear_widgets()
        bar.add_widget(self.edit_back_btn)
        bar.add_widget(Widget())
        if self.editor.selection_text:        # nothing to cut or copy otherwise
            bar.add_widget(self.edit_cut_btn)
            bar.add_widget(self.edit_copy_btn)
        for button in (self.edit_all_btn, self.edit_paste_btn,
                       self.edit_undo_btn, self.edit_redo_btn):
            bar.add_widget(button)
        self.edit_undo_btn.disabled = not getattr(self.editor, "_undo", None)
        self.edit_redo_btn.disabled = not getattr(self.editor, "_redo", None)

    def show_edit_bar(self):
        if not self.edit_bar_visible:
            bar = self._ensure_edit_bar()
            self.root_layout.remove_widget(self.app_bar)
            self.root_layout.add_widget(bar, index=len(self.root_layout.children))
            self.edit_bar_visible = True
        self._refresh_edit_bar()

    def hide_edit_bar(self):
        self.edit_pinned = False
        if not self.edit_bar_visible:
            return
        self.root_layout.remove_widget(self.edit_bar)
        self.root_layout.add_widget(
            self.app_bar, index=len(self.root_layout.children))
        self.edit_bar_visible = False

    def _queue_edit_sync(self, *args):
        self._edit_sync_trigger()

    def _sync_edit_bar(self, dt=None):
        """Show the edit bar while text is selected; hide it afterwards.

        Runs on the next frame, so a selection that Elyx makes and removes
        within one edit (replace, autocomplete) never flashes the bar.
        """
        if self.editor.selection_text:
            self.show_edit_bar()
        elif self.edit_pinned:
            if self.edit_bar_visible:
                self._refresh_edit_bar()
        else:
            self.hide_edit_bar()

    def enter_edit_mode(self):
        self.edit_pinned = True
        self.selection_handles.show_cursor()
        self.show_edit_bar()

    def exit_edit_mode(self):
        self.edit_pinned = False
        self.editor.cancel_selection()
        self.selection_handles.hide_cursor()
        self.hide_edit_bar()

    def toggle_edit_pin(self):
        """Tapping the cursor drop opens (or closes) the edit tools."""
        if (self.edit_bar_visible and self.edit_pinned
                and not self.editor.selection_text):
            self.exit_edit_mode()
        else:
            self.edit_pinned = True
            self.show_edit_bar()

    def on_editor_tap(self, multi=False):
        """A tap in the text. A single tap moves the cursor and ends the
        selection and edit mode; a double or triple tap just selected text."""
        if multi:
            self._queue_edit_sync()
            return
        self.edit_pinned = False
        self.selection_handles.show_cursor()
        self._queue_edit_sync()

    def on_editor_long_press_blank(self):
        """Long press where there is no word to select: offer edit tools."""
        self.enter_edit_mode()

    def edit_select_all(self):
        self.editor.select_all()
        self._queue_edit_sync()

    def edit_cut(self):
        self.cut_selection()
        self.exit_edit_mode()

    def edit_copy(self):
        self.copy_selection()
        self.flash("Copied")
        self.exit_edit_mode()

    def edit_paste(self):
        self.paste_clipboard()
        self.exit_edit_mode()

    def edit_undo(self):
        try:
            self.editor.do_undo()
        except Exception:
            pass
        self._queue_edit_sync()

    def edit_redo(self):
        try:
            self.editor.do_redo()
        except Exception:
            pass
        self._queue_edit_sync()

    def show_edit_menu(self, instance=None):
        """File > Edit actions: switch the top bar to the edit tools."""
        self.enter_edit_mode()

    def _attach_handles(self, dt=None):
        # Added to the window after the app's own root so it draws on top of it.
        if self.selection_handles.parent is None:
            Window.add_widget(self.selection_handles)

    # ------------------------------------------------------------------
    # Search: find, replace, go to line
    # ------------------------------------------------------------------
    SEARCH_LIMIT = 5000

    def show_search_menu(self, instance=None):
        self.editor.focus = False
        content = BoxLayout(orientation="vertical", padding=dp(12),
                            spacing=dp(7))
        popup = self.open_popup(
            "Search", content, size_hint=(0.82, None), height=dp(300)
        )
        actions = (
            ("Find", "search", lambda: self.open_search("find")),
            ("Find and replace", "sync", lambda: self.open_search("replace")),
            ("Go to line", "arrow-right", lambda: self.open_search("goto")),
        )
        for label, icon, callback in actions:
            button = IconButton(
                icon, text=label, bg=C_BTN, size_hint_y=None, height=dp(48),
                padding=[dp(42), 0],
            )
            button.bind(on_release=partial(self._dialog_action, popup, callback))
            content.add_widget(button)

        close = IconButton(
            "x", label="Close", bg=C_BAR,
            size_hint_x=None, width=dp(44), size_hint_y=None, height=dp(40),
        )
        close.bind(on_release=lambda *args: popup.dismiss())
        content.add_widget(close)
        popup.open()

    def _ensure_search_panel(self):
        if self.search_panel is not None:
            return self.search_panel

        extra = {}
        if hasattr(TextInput, "keyboard_suggestions"):
            extra["keyboard_suggestions"] = False

        def make_field(hint, **kwargs):
            field = TextInput(
                multiline=False, hint_text=hint, font_size=sp(14),
                size_hint_y=None, height=dp(40), write_tab=False,
                unfocus_on_touch=False,       # keep the keyboard up on Next/Prev
                text_validate_unfocus=False,  # Enter can be pressed repeatedly
                **extra, **kwargs,
            )
            self.style_input(field)
            field.padding = [dp(10), dp(10), dp(10), dp(6)]
            return field

        self.find_field = make_field("Find")
        self.replace_field = make_field("Replace with")
        self.goto_field = make_field("Line number", input_filter="int")
        for field in (self.find_field, self.replace_field, self.goto_field):
            field.bind(focus=self._on_search_focus)
        self.find_field.bind(text=self._on_find_text,
                             on_text_validate=lambda *a: self.find_step(1))
        self.replace_field.bind(on_text_validate=lambda *a: self.replace_current())
        self.goto_field.bind(on_text_validate=lambda *a: self.goto_line())

        def square(icon, label, bg=C_BTN):
            return IconButton(icon, label=label, bg=bg,
                              size_hint=(None, 1), width=dp(40))

        self.find_prev = square("arrow-up", "Previous match")
        self.find_next = square("arrow-down", "Next match")
        self.search_close = square("x", "Close search", bg=C_BAR)
        self.goto_button = square("arrow-right", "Go to line", bg=C_PRIMARY)
        self.find_prev.bind(on_release=lambda *a: self.find_step(-1))
        self.find_next.bind(on_release=lambda *a: self.find_step(1))
        self.search_close.bind(on_release=lambda *a: self.close_search())
        self.goto_button.bind(on_release=lambda *a: self.goto_line())

        self.case_button = FlatButton(text="Aa", size_hint=(None, 1),
                                      width=dp(44), font_size=sp(12))
        self.word_button = FlatButton(text="Word", size_hint=(None, 1),
                                      width=dp(58), font_size=sp(12))
        self.case_button.bind(on_release=lambda *a: self.toggle_search_option("case"))
        self.word_button.bind(on_release=lambda *a: self.toggle_search_option("whole"))
        self.find_count = make_label("", size=12, color=C_MUTED, halign="right")

        self.replace_button = FlatButton(text="Replace", bg=C_PRIMARY,
                                         size_hint=(None, 1), width=dp(78),
                                         font_size=sp(12))
        self.replace_all_button = FlatButton(text="All", bg=C_PRIMARY,
                                             size_hint=(None, 1), width=dp(52),
                                             font_size=sp(12))
        self.replace_button.bind(on_release=lambda *a: self.replace_current())
        self.replace_all_button.bind(on_release=lambda *a: self.replace_all())

        self.search_row1 = BoxLayout(size_hint_y=None, height=dp(40), spacing=dp(4))
        self.search_row2 = BoxLayout(size_hint_y=None, height=dp(30), spacing=dp(4))
        self.search_row3 = BoxLayout(size_hint_y=None, height=dp(40), spacing=dp(4))

        panel = BoxLayout(orientation="vertical", size_hint_y=None,
                          height=dp(82), spacing=dp(4),
                          padding=[dp(6), dp(4), dp(6), dp(4)])
        paint(panel, C_BAR)
        self.search_panel = panel
        self._style_search_toggles()
        return panel

    def _layout_search_panel(self, mode):
        panel = self.search_panel
        panel.clear_widgets()
        for row in (self.search_row1, self.search_row2, self.search_row3):
            row.clear_widgets()
        if mode == "goto":
            self.search_row1.add_widget(self.goto_field)
            self.search_row1.add_widget(self.goto_button)
            self.search_row1.add_widget(self.search_close)
            panel.add_widget(self.search_row1)
            panel.height = dp(48)
            return
        for widget in (self.find_field, self.find_prev, self.find_next,
                       self.search_close):
            self.search_row1.add_widget(widget)
        for widget in (self.case_button, self.word_button, self.find_count):
            self.search_row2.add_widget(widget)
        panel.add_widget(self.search_row1)
        panel.add_widget(self.search_row2)
        panel.height = dp(82)
        if mode == "replace":
            for widget in (self.replace_field, self.replace_button,
                           self.replace_all_button):
                self.search_row3.add_widget(widget)
            panel.add_widget(self.search_row3)
            panel.height = dp(126)

    def open_search(self, mode="find"):
        self.close_popup()
        panel = self._ensure_search_panel()
        self.search_mode = mode
        self._layout_search_panel(mode)
        if panel.parent is None:
            # Directly above the editor, below the file tabs.
            area = self.editor.parent
            self.root_layout.add_widget(
                panel, index=self.root_layout.children.index(area) + 1)

        self.search_anchor = self.editor.cursor_index()
        if mode == "goto":
            total = self.editor.text.count("\n") + 1
            self.goto_field.hint_text = "Line number (1-%d)" % total
            self.goto_field.text = ""
            self.search_matches = []
            self.search_index = -1
            self.search_highlighter.set_matches([], -1)
            target = self.goto_field
        else:
            selected = self.editor.selection_text
            if selected and "\n" not in selected and len(selected) <= 100:
                self.last_query = selected
            self._search_busy = True
            try:
                self.find_field.text = self.last_query
            finally:
                self._search_busy = False
            self.refresh_search()
            target = self.find_field
        Clock.schedule_once(partial(self._focus_search_field, target), 0.1)

    def _focus_search_field(self, field, dt=None):
        field.focus = True
        if field.text:
            Clock.schedule_once(lambda _dt: field.select_all(), 0.05)

    def close_search(self):
        panel = self.search_panel
        if panel is None or panel.parent is None:
            return
        for field in (self.find_field, self.replace_field, self.goto_field):
            field.focus = False
        self.root_layout.remove_widget(panel)
        self.search_mode = None
        self.search_matches = []
        self.search_index = -1
        self.search_highlighter.set_matches([], -1)
        self.refresh_console_visibility()
        self.update_suggestions()

    def _focused_search_field(self):
        panel = self.search_panel
        if panel is None or panel.parent is None:
            return None
        for field in (self.find_field, self.replace_field, self.goto_field):
            if field.focus:
                return field
        return None

    def _search_focused(self):
        return self._focused_search_field() is not None

    def _on_search_focus(self, field, focused):
        self.refresh_console_visibility()
        self.update_suggestions()

    def _style_search_toggles(self):
        for button, on in ((self.case_button, self.search_case),
                           (self.word_button, self.search_whole)):
            button.bg = C_PRIMARY if on else C_BTN
            button._refresh()

    def toggle_search_option(self, which):
        if which == "case":
            self.search_case = not self.search_case
        else:
            self.search_whole = not self.search_whole
        self._style_search_toggles()
        self.refresh_search(anchor=self.search_anchor)

    # -- matching -----------------------------------------------------
    def _search_pattern(self):
        query = self.find_field.text if self.search_panel is not None else ""
        if not query:
            return None
        body = re.escape(query)
        if self.search_whole:
            body = r"(?<!\w)" + body + r"(?!\w)"
        return re.compile(body, 0 if self.search_case else re.IGNORECASE)

    def compute_matches(self):
        pattern = self._search_pattern()
        if pattern is None:
            return []
        found = []
        for match in pattern.finditer(self.editor.text):
            if match.end() > match.start():
                found.append((match.start(), match.end()))
                if len(found) >= self.SEARCH_LIMIT:
                    break
        return found

    def refresh_search(self, anchor=None, jump=True):
        matches = self.compute_matches()
        self.search_matches = matches
        if matches:
            where = self.search_anchor if anchor is None else anchor
            index = bisect.bisect_left([m[0] for m in matches], where)
            self.search_index = index if index < len(matches) else 0
        else:
            self.search_index = -1
        self._sync_search_ui()
        if jump and matches:
            self.reveal_current_match()

    def _sync_search_ui(self):
        total = len(self.search_matches)
        query = self.find_field.text
        if not query:
            self.find_count.text = ""
            self.find_count.color = C_MUTED
        elif total == 0:
            self.find_count.text = "No results"
            self.find_count.color = C_STOP
        else:
            plus = "+" if total >= self.SEARCH_LIMIT else ""
            self.find_count.text = "%d of %d%s" % (self.search_index + 1, total, plus)
            self.find_count.color = C_MUTED
        self.search_highlighter.set_matches(self.search_matches, self.search_index)

    def reveal_current_match(self):
        if not (0 <= self.search_index < len(self.search_matches)):
            return
        start, end = self.search_matches[self.search_index]
        ed = self.editor
        col, row = ed.get_cursor_from_index(start)
        self._search_busy = True
        try:
            ed.cancel_selection()
            ed.cursor = (col, row)
        finally:
            self._search_busy = False
        ed.reveal(row, col, end - start)
        self.search_anchor = start

    def _on_find_text(self, field, value):
        if self._search_busy:
            return
        self.last_query = value
        self.refresh_search()

    def _on_search_editor_text(self, editor, value):
        # The code changed (typing, tab switch, replace): keep matches current.
        if (self._search_busy or self.search_panel is None
                or self.search_panel.parent is None):
            return
        if self.search_mode == "goto":
            total = value.count("\n") + 1
            self.goto_field.hint_text = "Line number (1-%d)" % total
            return
        self.refresh_search(anchor=editor.cursor_index(), jump=False)

    def find_step(self, direction):
        if self.search_mode not in ("find", "replace"):
            return
        if not self.search_matches:
            self.refresh_search()
            if not self.search_matches:
                if self.find_field.text:
                    self.flash("No matches")
                return
            return
        self.search_index = (self.search_index + direction) % len(self.search_matches)
        self._sync_search_ui()
        self.reveal_current_match()

    # -- replace ------------------------------------------------------
    def _replace_range(self, start, end, replacement):
        """Replace text[start:end] as one editor edit (undo and dirty flag work).

        Goes straight to TextInput.insert_text so the editor's smart bracket
        and quote pairing never rewrites what the user typed as replacement.
        """
        ed = self.editor
        self._search_busy = True
        try:
            ed.select_text(start, end)
            ed.delete_selection()
            if replacement:
                TextInput.insert_text(ed, replacement)
            ed.cancel_selection()
        finally:
            self._search_busy = False

    def replace_current(self):
        if self.search_mode != "replace":
            return
        if not (0 <= self.search_index < len(self.search_matches)):
            self.flash("No match to replace")
            return
        start, end = self.search_matches[self.search_index]
        replacement = self.replace_field.text
        self._replace_range(start, end, replacement)
        self.refresh_search(anchor=start + len(replacement))

    def replace_all(self):
        if self.search_mode != "replace":
            return
        pattern = self._search_pattern()
        if pattern is None:
            self.flash("Type something to find first")
            return
        ed = self.editor
        text = ed.text
        replacement = self.replace_field.text
        new_text, count = pattern.subn(lambda match: replacement, text)
        if count == 0:
            self.flash("No matches")
            return
        old_index = ed.cursor_index()
        scroll_x, scroll_y = ed.scroll_x, ed.scroll_y
        self._replace_range(0, len(text), new_text)
        ed.cursor = ed.get_cursor_from_index(min(old_index, len(new_text)))
        ed.scroll_x, ed.scroll_y = scroll_x, scroll_y
        ed._redraw_text()
        self.refresh_search(anchor=old_index, jump=False)
        self.flash("Replaced %d occurrence%s" % (count, "" if count == 1 else "s"))

    # -- go to line ---------------------------------------------------
    def goto_line(self):
        if self.search_mode != "goto":
            return
        ed = self.editor
        lines = ed.text.split("\n")
        total = len(lines)
        raw = self.goto_field.text.strip()
        try:
            wanted = int(raw)
        except ValueError:
            self.flash("Enter a line number (1-%d)" % total)
            return
        line = max(1, min(wanted, total))
        text = lines[line - 1]
        col = len(text) - len(text.lstrip())  # first non-blank character
        self.close_search()
        ed.cancel_selection()
        ed.cursor = (col, line - 1)
        ed.reveal(line - 1, col, 0)
        self.search_highlighter.flash_line(line - 1)
        Clock.schedule_once(lambda dt: setattr(ed, "focus", True), 0.05)
        if line != wanted:
            self.flash("Line %d is out of range - went to line %d" % (wanted, line))

    def select_all_text(self):
        # Kivy can clear selection during a focus update; schedule after the
        # popup closes so the selection remains visible.
        Clock.schedule_once(lambda _dt: self.editor.select_all(), 0.05)

    def select_word_at_cursor(self):
        self.editor.select_word_at_cursor()

    def cut_selection(self):
        selected = self.editor.selection_text
        if not selected:
            self.flash("Select code first, then tap Cut")
            return
        try:
            from kivy.core.clipboard import Clipboard
            Clipboard.copy(selected)
            self.editor.delete_selection()
        except Exception as exc:
            self.flash("Cut failed: %s" % exc)

    def copy_selection(self):
        selected = self.editor.selection_text
        if not selected:
            self.flash("Long-press a word or select code first")
            return
        try:
            from kivy.core.clipboard import Clipboard
            Clipboard.copy(selected)
        except Exception as exc:
            self.flash("Copy failed: %s" % exc)

    def paste_clipboard(self):
        self.editor.paste()

    def show_save_as(self, then=None):
        self.editor.focus = False
        content = BoxLayout(orientation="vertical", padding=dp(14),
                            spacing=dp(8))
        content.add_widget(make_label(
            f"Folder: {self.workspace}", size=11, color=C_MUTED, valign="top",
            size_hint_y=None, height=dp(34)))
        field = TextInput(text=self.current_name(), multiline=False,
                          font_size=sp(15), size_hint_y=None, height=dp(44),
                          write_tab=False)
        self.style_input(field)
        error = make_label("", size=12, color=C_STOP, size_hint_y=None,
                           height=dp(20))
        row = BoxLayout(size_hint_y=None, height=dp(44), spacing=dp(8))
        cancel = IconButton("x", text="Cancel")
        save = IconButton("save", text="Save", bg=C_PRIMARY)
        row.add_widget(cancel)
        row.add_widget(save)
        content.add_widget(field)
        content.add_widget(error)
        content.add_widget(row)

        popup = self.open_popup("Save as", content, height=dp(280),
                                pos_hint={"center_x": 0.5, "top": 0.93})

        def do_save(*args):
            try:
                name = clean_filename(field.text)
            except ValueError as exc:
                error.text = str(exc)
                return
            path = os.path.join(self.workspace, name)
            popup.dismiss()
            if os.path.exists(path) and path != self.current_path:
                self.show_dialog(
                    "Overwrite file?",
                    f"{name} already exists. Replace it?",
                    [
                        ("Cancel", lambda: self.show_save_as(then), "neutral"),
                        ("Overwrite", lambda: self.write_current(path, then),
                         "danger"),
                    ],
                )
            else:
                Clock.schedule_once(lambda dt: self.write_current(path, then), 0)

        cancel.bind(on_release=lambda *a: popup.dismiss())
        save.bind(on_release=do_save)
        field.bind(on_text_validate=do_save)
        popup.bind(on_open=lambda *a: Clock.schedule_once(
            lambda dt: (setattr(field, "focus", True), field.select_all()), 0.1))
        popup.open()

    # ------------------------------------------------------------------
    # Project explorer (Stage 6)
    # ------------------------------------------------------------------
    def open_project_explorer(self, instance=None):
        """Open a navigable view of the current workspace folder."""
        if self.worker is not None:
            self.flash("Stop the running program before managing project files.")
            return
        self.show_project_explorer(self._explorer_current_dir or self.workspace)

    def _explorer_root(self):
        return os.path.realpath(os.path.abspath(self.workspace))

    def _explorer_checked_path(self, path, allow_root=True):
        path = os.path.realpath(os.path.abspath(path))
        root = self._explorer_root()
        if not is_path_inside(root, path, allow_root=allow_root):
            raise ValueError("That item is outside the current folder.")
        return path

    def show_project_explorer(self, directory=None):
        """Render a polished project explorer without changing file actions."""
        root = self._explorer_root()
        try:
            os.makedirs(root, exist_ok=True)
            current = self._explorer_checked_path(
                directory or self._explorer_current_dir or root
            )
            if not os.path.isdir(current):
                current = root
        except Exception as exc:
            self.show_message("Project explorer", str(exc))
            return

        self._explorer_current_dir = current
        relative = os.path.relpath(current, root)
        relative_label = "/" if relative == "." else (
            "/" + relative.replace(os.sep, "/")
        )

        # Collect entries with the same safety and ordering rules as before:
        # symlinks are skipped, folders come first, then names sort naturally.
        entries = []
        try:
            with os.scandir(current) as iterator:
                for entry in iterator:
                    if entry.is_symlink():
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            entries.append((0, entry.name, entry.path, 0, 0))
                        elif entry.is_file(follow_symlinks=False):
                            stat = entry.stat(follow_symlinks=False)
                            entries.append((1, entry.name, entry.path,
                                            stat.st_size, stat.st_mtime))
                    except OSError:
                        continue
        except OSError as exc:
            self.show_message("Could not read folder", str(exc))
            return
        entries.sort(key=lambda item: (item[0], item[1].casefold()))

        folder_count = sum(1 for item in entries if item[0] == 0)
        file_count = len(entries) - folder_count
        content = BoxLayout(
            orientation="vertical",
            padding=[dp(11), dp(9), dp(11), dp(9)],
            spacing=dp(7),
        )

        # Current-location card gives the path a clear hierarchy and keeps
        # long project paths readable on narrow phone screens.
        location = BoxLayout(
            orientation="vertical", size_hint_y=None, height=dp(54),
            padding=[dp(10), dp(4)], spacing=dp(1),
        )
        paint(location, C_BAR)
        location.add_widget(make_label(
            "CURRENT LOCATION", size=9, color=C_ACCENT, bold=True,
            size_hint_y=None, height=dp(16),
        ))
        location.add_widget(make_label(
            escape_markup(relative_label), size=12, color=C_TEXT,
            markup=True,
        ))
        content.add_widget(location)

        # Keep every existing explorer action and callback. Flexible text
        # buttons make the toolbar fit compact Android display widths.
        toolbar = BoxLayout(
            size_hint_y=None, height=dp(42), spacing=dp(5),
        )
        parent = os.path.dirname(current)
        up_button = IconButton(
            "arrow-up", label="Go to parent folder", bg=C_BTN,
            size_hint_x=None, width=dp(40), disabled=(current == root),
        )
        up_button.bind(on_release=lambda *_: self.show_project_explorer(parent))

        folder_button = IconButton(
            "folder-plus", text="New folder", label="Create new folder",
            bg=C_BTN, font_size=sp(11), padding=[dp(35), 0],
        )
        folder_button.bind(
            on_release=lambda *_: self._prompt_explorer_name(
                "New folder", "", partial(self._create_explorer_folder, current),
                "Folder name", return_directory=current,
            )
        )
        file_button = IconButton(
            "file-plus", text="New Python file", label="Create new Python file",
            bg=C_BTN, font_size=sp(11), padding=[dp(35), 0],
        )
        file_button.bind(
            on_release=lambda *_: self._begin_explorer_new_file(current)
        )
        refresh_button = IconButton(
            "refresh", label="Refresh folder", bg=C_BTN,
            size_hint_x=None, width=dp(40),
        )
        refresh_button.bind(
            on_release=lambda *_: self.show_project_explorer(current)
        )
        for button in (up_button, folder_button, file_button, refresh_button):
            toolbar.add_widget(button)
        content.add_widget(toolbar)

        # Retain the important local-copy/synchronization warning, but present
        # it as quiet supporting information instead of a full-width text row.
        sync_note = make_label(
            "LOCAL COPY  ·  Sync adds/updates; Sync + delete also mirrors removals",
            size=9, color=C_MUTED, halign="left", valign="middle",
            size_hint_y=None, height=dp(26),
        )
        content.add_widget(sync_note)

        list_header = BoxLayout(
            size_hint_y=None, height=dp(22), spacing=dp(5),
        )
        list_header.add_widget(make_label(
            "PROJECT ITEMS", size=10, color=C_TEXT, bold=True,
        ))
        list_header.add_widget(Widget())
        list_header.add_widget(make_label(
            "%d folders  ·  %d files" % (folder_count, file_count),
            size=9, color=C_MUTED, halign="right",
        ))
        content.add_widget(list_header)
        content.add_widget(divider())

        scroll = ScrollView(
            do_scroll_x=False, do_scroll_y=True,
            bar_width=dp(3), scroll_type=["bars", "content"],
        )
        entries_box = BoxLayout(
            orientation="vertical", size_hint_y=None, spacing=dp(5),
            padding=[0, dp(3), dp(1), dp(5)],
        )
        entries_box.bind(minimum_height=entries_box.setter("height"))

        if not entries:
            empty_state = BoxLayout(
                orientation="vertical", size_hint_y=None,
                height=dp(112), padding=[dp(8), dp(12)], spacing=dp(5),
            )
            empty_state.add_widget(make_label(
                "Nothing here yet", size=14, color=C_TEXT, bold=True,
                halign="center", size_hint_y=None, height=dp(28),
            ))
            empty_state.add_widget(make_label(
                "Create a folder or Python file to get started.",
                size=11, color=C_MUTED, halign="center",
            ))
            entries_box.add_widget(empty_state)
        else:
            for kind, name, path, size, mtime in entries:
                entries_box.add_widget(self.make_explorer_row(
                    kind, name, path, size, mtime, current
                ))
        scroll.add_widget(entries_box)
        content.add_widget(scroll)

        close = IconButton(
            "x", text="Close explorer", label="Close project explorer",
            bg=C_BAR, size_hint_y=None, height=dp(40),
            font_size=sp(11), padding=[dp(38), 0],
        )
        content.add_widget(close)
        title = "Project Explorer · " + (os.path.basename(root) or "storage")
        popup = self.open_popup(title, content, size_hint=(0.97, 0.88))
        close.bind(on_release=lambda *_: popup.dismiss())
        popup.open()
        return popup

    def make_explorer_row(self, kind, name, path, size, mtime, current_dir):
        """Build one explorer item with a large open target and clear actions."""
        row = BoxLayout(
            size_hint_y=None, height=dp(62), spacing=dp(5),
            padding=[dp(1), dp(1)],
        )
        paint(row, C_PANEL)

        safe_name = escape_markup(name)
        if kind == 0:
            detail = "Folder  ·  Tap to open"
            icon_name = "folder-open"
            icon_color = C_ACCENT
        else:
            extension = os.path.splitext(name)[1].lower() or "file"
            detail = "%s  ·  %s" % (format_size(size), extension.upper())
            icon_name = "file-code" if extension == ".py" else "file"
            icon_color = _c("#8be9fd") if extension == ".py" else C_MUTED

        label = "[b]%s[/b]\n[size=%d][color=8b93b5]%s[/color][/size]" % (
            safe_name, int(sp(10)), escape_markup(detail)
        )
        open_button = IconButton(
            icon_name, text=label,
            label="Open " + ("folder " if kind == 0 else "file ") + name,
            bg=C_BTN, fg=icon_color, markup=True,
            halign="left", valign="middle", font_size=sp(13),
            padding=[dp(43), 0],
        )
        open_button.bind(
            size=lambda widget, value: setattr(
                widget, "text_size", (max(0, value[0] - dp(51)), value[1])
            )
        )
        if kind == 0:
            open_button.bind(
                on_release=partial(self._explorer_open_directory, path)
            )
        else:
            open_button.bind(on_release=partial(self._explorer_open_file, path))

        rename_button = IconButton(
            "pencil", label="Rename " + name, bg=C_BTN,
            size_hint_x=None, width=dp(38),
        )
        rename_button.bind(on_release=partial(self._explorer_rename_item, path))
        delete_button = IconButton(
            "trash", label="Delete " + name, bg=C_BTN,
            fg=_c("#ff7b72"), size_hint_x=None, width=dp(38),
        )
        delete_button.bind(on_release=partial(self._explorer_confirm_delete, path))

        row.add_widget(open_button)
        row.add_widget(rename_button)
        row.add_widget(delete_button)
        return row

    def _explorer_open_directory(self, path, instance=None):
        try:
            path = self._explorer_checked_path(path)
            if not os.path.isdir(path):
                raise ValueError("This folder no longer exists.")
        except Exception as exc:
            self.show_message("Project explorer", str(exc))
            return
        self.show_project_explorer(path)

    def _explorer_open_file(self, path, instance=None):
        try:
            path = self._explorer_checked_path(path, allow_root=False)
            if not os.path.isfile(path):
                raise ValueError("This file no longer exists.")
        except Exception as exc:
            self.show_message("Project explorer", str(exc))
            return
        if os.path.splitext(path)[1].lower() != ".py":
            relative = os.path.relpath(path, self._explorer_root()).replace(os.sep, "/")
            self.flash("Asset file: use the relative path %s" % relative, seconds=4)
            return
        self.close_popup()
        self.open_file(path)

    def _prompt_explorer_name(self, title, initial, callback, hint,
                              return_directory=None):
        content = BoxLayout(orientation="vertical", padding=dp(12), spacing=dp(8))
        field = TextInput(
            text=initial, hint_text=hint, multiline=False, font_size=sp(15),
            size_hint_y=None, height=dp(46), write_tab=False,
        )
        self.style_input(field)
        error = make_label(
            "", size=11, color=C_STOP, size_hint_y=None, height=dp(28),
        )
        actions = BoxLayout(size_hint_y=None, height=dp(44), spacing=dp(8))
        cancel = IconButton("x", text="Cancel", bg=C_BTN)
        save_label = "Apply" if title.lower().startswith("rename") else "Create"
        save = IconButton(
            "pencil" if save_label == "Apply" else "plus",
            text=save_label, bg=C_PRIMARY,
        )
        actions.add_widget(cancel)
        actions.add_widget(save)
        content.add_widget(field)
        content.add_widget(error)
        content.add_widget(actions)
        popup = self.open_popup(title, content, size_hint=(0.90, None), height=dp(205))

        def submit(*_args):
            try:
                name = clean_explorer_name(field.text)
            except ValueError as exc:
                error.text = str(exc)
                return
            popup.dismiss()
            Clock.schedule_once(lambda _dt: callback(name), 0)

        def cancel_prompt(*_args):
            popup.dismiss()
            if return_directory is not None:
                Clock.schedule_once(
                    lambda _dt: self.show_project_explorer(return_directory), 0
                )

        cancel.bind(on_release=cancel_prompt)
        save.bind(on_release=submit)
        field.bind(on_text_validate=submit)
        popup.bind(on_open=lambda *_: Clock.schedule_once(
            lambda _dt: setattr(field, "focus", True), 0.1
        ))
        popup.open()

    def _create_explorer_folder(self, name, parent):
        try:
            parent = self._explorer_checked_path(parent)
            target = os.path.join(parent, name)
            if not is_path_inside(self._explorer_root(), target, allow_root=False):
                raise ValueError("Invalid folder location.")
            if os.path.lexists(target):
                raise FileExistsError("An item with that name already exists.")
            os.mkdir(target)
        except Exception as exc:
            self.show_message("Could not create folder", str(exc))
            return
        self.flash("Created folder %s" % name)
        self.show_project_explorer(parent)

    def _begin_explorer_new_file(self, parent):
        # A new project file gets its own tab; the current unsaved tab is kept.
        self._prompt_explorer_new_file(parent)

    def _prompt_explorer_new_file(self, parent):
        self._prompt_explorer_name(
            "New Python file", "", partial(self._create_explorer_file, parent),
            "example.py", return_directory=parent,
        )

    def _create_explorer_file(self, name, parent):
        try:
            filename = clean_filename(name)
            parent = self._explorer_checked_path(parent)
            target = os.path.join(parent, filename)
            if not is_path_inside(self._explorer_root(), target, allow_root=False):
                raise ValueError("Invalid file location.")
            with open(target, "x", encoding="utf-8", newline="\n"):
                pass
        except FileExistsError:
            self.show_message("File already exists", "Choose a different filename.")
            return
        except Exception as exc:
            self.show_message("Could not create file", str(exc))
            return
        self.close_popup()
        self.open_file(target)
        self.flash("Created %s" % filename)

    def _explorer_rename_item(self, path, instance=None):
        try:
            path = self._explorer_checked_path(path, allow_root=False)
            if not os.path.lexists(path):
                raise FileNotFoundError("This item no longer exists.")
        except Exception as exc:
            self.show_message("Could not rename item", str(exc))
            return
        parent = os.path.dirname(path)
        old_name = os.path.basename(path)
        self._prompt_explorer_name(
            "Rename item", old_name,
            partial(self._rename_explorer_item, path, parent),
            "New name", return_directory=self._explorer_current_dir,
        )

    def _rename_explorer_item(self, old_path, parent, new_name):
        try:
            old_path = self._explorer_checked_path(old_path, allow_root=False)
            parent = self._explorer_checked_path(parent)
            new_name = clean_explorer_name(new_name)
            new_path = os.path.join(parent, new_name)
            if not is_path_inside(self._explorer_root(), new_path, allow_root=False):
                raise ValueError("Invalid destination.")
            if not os.path.lexists(old_path):
                raise FileNotFoundError("The original item no longer exists.")
            if os.path.abspath(old_path) == os.path.abspath(new_path):
                self.show_project_explorer(parent)
                return
            if os.path.lexists(new_path):
                raise FileExistsError("An item with that name already exists.")
            os.rename(old_path, new_path)

            # Keep every open editor buffer attached to its renamed file/folder.
            self._capture_active_document()
            changed_tabs = False
            for document in self.open_documents:
                doc_path = document.get("path")
                if doc_path and is_path_inside(old_path, doc_path):
                    relative_file = os.path.relpath(doc_path, old_path)
                    document["path"] = (
                        new_path if relative_file == "."
                        else os.path.join(new_path, relative_file)
                    )
                    document["name"] = os.path.basename(document["path"])
                    changed_tabs = True
            if self.active_document is not None:
                self.current_path = self.active_document.get("path")
            if changed_tabs:
                self.update_tab()
                self.save_session()

            # Preserve the explorer location when a containing folder is renamed.
            old_dir = self._explorer_current_dir
            if is_path_inside(old_path, old_dir):
                relative_dir = os.path.relpath(old_dir, old_path)
                self._explorer_current_dir = (
                    new_path if relative_dir == "."
                    else os.path.join(new_path, relative_dir)
                )
            else:
                self._explorer_current_dir = parent
        except Exception as exc:
            self.show_message("Could not rename item", str(exc))
            return
        self.flash("Renamed to %s" % new_name)
        self.show_project_explorer(self._explorer_current_dir)

    def _explorer_confirm_delete(self, path, instance=None):
        try:
            path = self._explorer_checked_path(path, allow_root=False)
            if not os.path.lexists(path):
                raise FileNotFoundError("This item no longer exists.")
        except Exception as exc:
            self.show_message("Could not delete item", str(exc))
            return
        name = os.path.basename(path)
        is_folder = os.path.isdir(path) and not os.path.islink(path)
        item_kind = "folder and all its contents" if is_folder else "file"
        self.show_dialog(
            "Delete project item?",
            "Delete %s '%s' from the local project copy? This cannot be undone. "
            "The original Android folder is changed only after using Sync + delete removed items." %
            (item_kind, name),
            [
                ("Cancel", lambda: self.show_project_explorer(
                    self._explorer_current_dir), "neutral"),
                ("Delete", lambda: self._delete_explorer_item(path), "danger"),
            ],
            height=dp(255),
        )

    def _delete_explorer_item(self, path):
        try:
            path = self._explorer_checked_path(path, allow_root=False)
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path)
            else:
                os.remove(path)

            # Preserve open buffers, but detach tabs backed by deleted items.
            self._capture_active_document()
            detached = False
            for document in self.open_documents:
                doc_path = document.get("path")
                if doc_path and is_path_inside(path, doc_path):
                    document["path"] = None
                    document["dirty"] = True
                    detached = True
            if self.active_document is not None:
                self.current_path = self.active_document.get("path")
                self.dirty = bool(self.active_document.get("dirty"))
            if detached:
                self.set_dirty(self.dirty)
                self.save_session()

            current_dir = self._explorer_current_dir
            if is_path_inside(path, current_dir):
                current_dir = os.path.dirname(path)
            self._explorer_current_dir = current_dir
        except Exception as exc:
            self.show_message("Could not delete item", str(exc))
            return
        self.flash("Deleted %s" % os.path.basename(path))
        self.show_project_explorer(self._explorer_current_dir)

    def show_open_dialog(self):
        self.editor.focus = False
        files = self.list_files()
        content = BoxLayout(orientation="vertical", padding=dp(10),
                            spacing=dp(8))
        content.add_widget(make_label(
            f"Workspace: {self.workspace}", size=11, color=C_MUTED, valign="top",
            size_hint_y=None, height=dp(34)))

        if not files:
            content.add_widget(make_label(
                "No saved files yet.\nWrite some code and choose File → Save.",
                size=14, color=C_MUTED, halign="center"))
        else:
            scroll = ScrollView(do_scroll_x=False, bar_width=dp(4))
            box = BoxLayout(orientation="vertical", size_hint_y=None,
                            spacing=dp(4))
            box.bind(minimum_height=box.setter("height"))
            for name, path, size, mtime in files:
                box.add_widget(self.make_file_row(name, path, size, mtime))
            scroll.add_widget(box)
            content.add_widget(scroll)

        browse = IconButton(
            "folder-open", text="Open from storage", size_hint_y=None,
            height=dp(46), padding=[dp(42), 0])
        content.add_widget(browse)
        close = IconButton(
            "x", label="Close", size_hint_x=None, width=dp(44),
            size_hint_y=None, height=dp(44),
        )
        content.add_widget(close)
        popup = self.open_popup("Open file", content, size_hint=(0.94, 0.72))
        close.bind(on_release=lambda *a: popup.dismiss())
        browse.bind(on_release=partial(
            self._dialog_action, popup, self.open_from_storage))
        popup.open()

    # ------------------------------------------------------------------
    # Browse the phone: open a file in place, or copy it into the workspace
    # ------------------------------------------------------------------
    def open_from_storage(self):
        self.show_storage_browser("open")

    def import_from_storage(self):
        self.show_storage_browser("import")

    def show_storage_browser(self, mode, directory=None):
        self.editor.focus = False
        if platform == "android" and not self.has_storage_access:
            self.show_dialog(
                "Storage access needed",
                "Allow access so Elyx can see the files on your phone.",
                [("Not now", None, "neutral"),
                 ("Allow", self.request_storage_access, "primary")])
            return
        root = os.path.realpath(shared_storage_root())
        current = os.path.realpath(directory or root)
        try:
            entries = sorted(
                (e for e in os.scandir(current) if not e.name.startswith(".")),
                key=lambda e: (not e.is_dir(), e.name.lower()))
        except OSError as exc:
            self.show_message("Could not open folder", str(exc))
            return

        content = BoxLayout(orientation="vertical", padding=dp(10),
                            spacing=dp(8))
        content.add_widget(make_label(
            friendly_path(current), size=11, color=C_MUTED,
            size_hint_y=None, height=dp(30)))
        scroll = ScrollView(do_scroll_x=False, bar_width=dp(4))
        box = BoxLayout(orientation="vertical", size_hint_y=None,
                        spacing=dp(4))
        box.bind(minimum_height=box.setter("height"))
        scroll.add_widget(box)
        content.add_widget(scroll)
        close = IconButton("x", label="Close", size_hint_x=None, width=dp(44),
                           size_hint_y=None, height=dp(44))
        content.add_widget(close)
        title = "Open from storage" if mode == "open" else "Import into folder"
        popup = self.open_popup(title, content, size_hint=(0.94, 0.8))
        close.bind(on_release=lambda *a: popup.dismiss())

        def add_row(icon, text, path, is_dir):
            row = IconButton(icon, text=text, size_hint_y=None, height=dp(48),
                             padding=[dp(42), 0], shorten=True)

            def chosen(*args):
                popup.dismiss()
                if is_dir:
                    action = partial(self.show_storage_browser, mode, path)
                else:
                    action = partial(self.use_storage_file, mode, path)
                Clock.schedule_once(lambda dt: action(), 0)

            row.bind(on_release=chosen)
            box.add_widget(row)

        if current != root:
            add_row("arrow-up", "Up one folder", os.path.dirname(current), True)
        for entry in entries[:300]:
            add_row("folder" if entry.is_dir() else "file", entry.name,
                    entry.path, entry.is_dir())
        popup.open()

    def use_storage_file(self, mode, path):
        text_types = (".py", ".txt", ".json", ".md", ".csv", ".html", ".css",
                      ".js", ".kv", ".xml", ".ini", ".log")
        if mode == "open":
            if path.lower().endswith(text_types):
                self.open_file(path)
                return
            # Images, sounds and fonts can't be edited: copy them in instead.
        name = os.path.basename(path)
        stem, ext = os.path.splitext(name)
        target = os.path.join(self.workspace, name)
        number = 1
        while os.path.exists(target):  # never overwrite
            target = os.path.join(self.workspace, "%s_%d%s" % (stem, number, ext))
            number += 1
        try:
            shutil.copyfile(path, target)
        except OSError as exc:
            self.show_message("Could not import file", str(exc))
            return
        self.show_message(
            "File imported",
            "Saved in %s. In your code, use the name \"%s\"."
            % (friendly_path(self.workspace), os.path.basename(target)))

    def make_file_row(self, name, path, size, mtime):
        row = BoxLayout(size_hint_y=None, height=dp(56), spacing=dp(4))
        stamp = time.strftime("%d %b %H:%M", time.localtime(mtime))
        marker = DIRTY_DOT if any(
            doc.get("path") == path and doc.get("dirty")
            for doc in self.open_documents
        ) else ""
        label = (f"{marker}{escape_markup(name)}\n"
                 f"[size={int(sp(11))}][color=8b93b5]{format_size(size)}"
                 f"  \u00b7  {stamp}[/color][/size]")
        open_button = IconButton(
            "file-code", text=label, label="Open " + name,
            markup=True, halign="left", valign="middle", font_size=sp(14),
            padding=[dp(42), 0],
        )
        open_button.bind(
            size=lambda w, s: setattr(w, "text_size", (s[0] - dp(48), s[1])))
        open_button.bind(on_release=partial(self.pick_file, path))
        delete_button = IconButton(
            "trash", label="Delete " + name, bg=C_BTN, fg=_c("#ff7b72"),
            size_hint_x=None, width=dp(44),
        )
        delete_button.bind(on_release=partial(self.confirm_delete, name, path))
        row.add_widget(open_button)
        row.add_widget(delete_button)
        return row

    def pick_file(self, path, instance):
        self.close_popup()
        self.open_file(path)

    def confirm_delete(self, name, path, instance):
        self.show_dialog(
            "Delete file?",
            f"Delete {name}? This cannot be undone.",
            [
                ("Cancel", self.show_open_dialog, "neutral"),
                ("Delete", lambda: self.delete_file(path), "danger"),
            ],
        )

    def delete_file(self, path):
        try:
            os.remove(path)
        except Exception as exc:
            self.show_message("Could not delete file", str(exc))
            return
        self._capture_active_document()
        detached = False
        for document in self.open_documents:
            if document.get("path") == path:
                document["path"] = None
                document["dirty"] = True
                detached = True
        if self.active_document is not None:
            self.current_path = self.active_document.get("path")
            self.dirty = bool(self.active_document.get("dirty"))
        if detached:
            self.set_dirty(self.dirty)
            self.save_session()
        self.flash(f"Deleted {os.path.basename(path)}")
        self.show_open_dialog()

    # ------------------------------------------------------------------
    # Output console
    # ------------------------------------------------------------------
    def update_output_width(self, label, width):
        label.text_size = (max(0, width - dp(24)), None)

    def update_output_height(self, label, size):
        label.height = max(size[1] + dp(20), dp(40))
        Clock.schedule_once(self.scroll_to_bottom, 0.05)

    def scroll_to_bottom(self, dt):
        self.scroll.scroll_y = 0

    def append_output(self, text):
        """Thread-safe. Buffers text and schedules one batched UI refresh."""
        schedule = False
        with self.output_lock:
            self.output_text += str(text)
            # Trim the buffer itself so memory stays bounded.
            if len(self.output_text) > MAX_CHARS * 2:
                self.output_text = self.output_text[-MAX_CHARS:]
                self.output_truncated = True
            if not self.flush_pending:
                self.flush_pending = True
                schedule = True
        if schedule:
            Clock.schedule_once(self.flush_output, FLUSH_INTERVAL)

    def flush_output(self, dt):
        with self.output_lock:
            text = self.output_text
            truncated = self.output_truncated
            self.flush_pending = False

        lines = text.split("\n")
        if len(lines) > MAX_LINES:
            lines = lines[-MAX_LINES:]
            truncated = True
        text = "\n".join(lines)
        if len(text) > MAX_CHARS:
            text = text[-MAX_CHARS:]
            truncated = True
        if truncated:
            text = TRUNCATED_NOTICE + text

        self.output_label.text = text

    def clear_output(self, instance=None):
        with self.output_lock:
            self.output_text = ""
            self.output_truncated = False
        self.output_label.text = ""
        self.scroll.scroll_y = 0

    # ------------------------------------------------------------------
    # input() support
    # ------------------------------------------------------------------
    def request_input(self, prompt=""):
        if prompt:
            self.append_output(str(prompt))
        Clock.schedule_once(self.show_input_panel, 0)
        answer = self.input_queue.get()
        if answer is _STOP:
            raise StopRun()
        return answer

    def show_input_panel(self, dt):
        if self.worker is None:
            return
        terminal = getattr(self, "terminal_screen", None)
        if terminal is not None and self._terminal_visible:
            terminal.set_program_input_waiting()
            return
        self.set_console_visible(True)
        self.input_panel.height = dp(46)
        self.input_panel.opacity = 1
        self.input_panel.disabled = False
        self.input_field.text = ""
        self.input_field.focus = True
        self.set_state("Waiting for input...")

    def hide_input_panel(self):
        terminal = getattr(self, "terminal_screen", None)
        if terminal is not None and self._terminal_visible:
            terminal.hide_program_input()
        self.input_panel.height = 0
        self.input_panel.opacity = 0
        self.input_panel.disabled = True
        self.input_field.focus = False

    def submit_input(self, instance):
        terminal = getattr(self, "terminal_screen", None)
        if terminal is not None and self._terminal_visible and terminal._program_input_waiting:
            terminal.submit_program_input(terminal.command_input.text)
            return
        if self.worker is None:
            return
        answer = self.input_field.text
        self.hide_input_panel()
        self.set_state("Running...")
        self.append_output(answer + "\n")
        self.input_queue.put(answer)

    # ------------------------------------------------------------------
    # Symbol bar and autocomplete
    # ------------------------------------------------------------------
    def show_bar(self, box):
        if self._bar_current is box:
            return
        self.bar_scroll.clear_widgets()
        self.bar_scroll.add_widget(box)
        self.bar_scroll.scroll_x = 0
        self._bar_current = box

    def insert_symbol(self, symbol, instance):
        field = self._focused_search_field()
        if field is not None:
            # Typing into the find/replace box: keep the symbols out of the code.
            if symbol == "PASTE":
                field.paste()
            elif symbol != "TAB":
                field.insert_text(symbol)
            return
        editor = self.editor
        if symbol == "TAB":
            editor.insert_text(INDENT)
        elif symbol == "PASTE":
            editor.paste()
        elif symbol in PAIRS:
            editor.insert_text(symbol + PAIRS[symbol])
            editor.do_cursor_movement("cursor_left")
        else:
            editor.insert_text(symbol)
        editor.focus = True

    def update_suggestions(self, *args):
        if getattr(self, "_completing", False):
            return  # apply_completion refreshes the strip once when done
        if self._search_focused():
            # Suggestions belong to the editor; show plain symbols while the
            # find / replace box has the keyboard.
            self._last_options = ()
            self.show_bar(self.symbol_box)
            return
        if self.editor.selection_text:
            # Suggestions describe the word before the cursor and make no
            # sense while text is selected; show the symbol bar instead.
            self._last_options = ()
            self.show_bar(self.symbol_box)
            return

        prefix = ""
        try:
            index = self.editor.cursor_index()
            before = self.editor.text[max(0, index - 64):index]
            match = re.search(r"[A-Za-z_]\w*$", before)
            prefix = match.group(0) if match else ""
        except Exception:
            pass

        options = ()
        if prefix:
            options = tuple(
                item for item in self.COMPLETIONS
                if item.startswith(prefix) and item != prefix
            )[:8]

        if not options:
            self._last_options = ()
            self.show_bar(self.symbol_box)
            return

        if options != self._last_options:
            self.suggest_box.clear_widgets()
            for option in options:
                button = FlatButton(
                    text=option,
                    bg=_c("#3d4157"),
                    fg=C_ACCENT,
                    size_hint=(None, 1),
                    width=dp(max(64, min(130, len(option) * 9 + 24))),
                    font_size=sp(13),
                )
                button.bind(on_release=partial(self.apply_completion, option))
                self.suggest_box.add_widget(button)
            self._last_options = options
        self.show_bar(self.suggest_box)

    def apply_completion(self, completion, instance):
        editor = self.editor
        # A completion should only replace the identifier immediately before
        # the cursor; don't disturb a user's active selection.
        if editor.selection_text:
            return

        index = editor.cursor_index()
        before = editor.text[:index]
        match = re.search(r"[A-Za-z_]\w*$", before)
        if not match:
            return

        # Replace the typed prefix in one edit. The prefix is selected only
        # for an instant so it can be removed with delete_selection(), the
        # same path cut/paste use, which also clears the selection state.
        # Then make sure no highlight, handles or cut/copy bubble survive,
        # and rebuild the suggestion strip once instead of on every event.
        was_focused = bool(editor.focus)
        self._completing = True
        try:
            editor.select_text(match.start(), match.end())
            editor.delete_selection()
            editor.insert_text(completion)
            editor.cancel_selection()
            try:
                editor._hide_cut_copy_paste()
            except Exception:
                pass
        finally:
            self._completing = False
        self.update_suggestions()
        if not was_focused:
            editor.focus = True
        Clock.schedule_once(editor.ensure_soft_keyboard, 0.12)

    # ------------------------------------------------------------------
    # Running and stopping code
    # ------------------------------------------------------------------
    def run_code(self, instance):
        if self.worker is not None:
            self.flash("A program is already running.")
            return

        code = self.editor.text
        if not code.strip():
            self.flash("Nothing to run.")
            return

        self.editor.focus = False  # hide the keyboard so the console is visible
        self.clear_output()
        self.purge_workspace_modules()
        if "pygame" in code:
            self.setup_pygame()
        self._turtle_error = False
        self.turtle_runtime = self.setup_turtle(code)

        # Remove stale answers / stop signals from an earlier run.
        while True:
            try:
                self.input_queue.get_nowait()
            except queue.Empty:
                break

        name = self.current_name()
        run_root = os.path.abspath(self.workspace)
        file_path = os.path.abspath(
            self.current_path or os.path.join(run_root, name)
        )

        self.stop_requested = False
        self.run_button.disabled = True
        self.stop_button.disabled = False
        self.set_state("Running...")

        self.fd_capture = FdCapture(self.append_output)
        self.fd_capture.start()

        thread = threading.Thread(
            target=self.execute_code,
            args=(code, name, file_path, run_root, self.turtle_runtime),
            daemon=True,
        )
        self.worker = thread
        thread.start()

    # ------------------------------------------------------------------
    # Turtle graphics
    # ------------------------------------------------------------------
    def setup_turtle(self, code):
        """Prepare the turtle preview when the program uses ``import turtle``.

        Returns the run's TurtleRuntime, or None if the program doesn't use
        turtle or the engine could not start (the reason goes to the console).
        """
        try:
            import_turtle_engine()
            from turtle_engine import TurtleCommandBridge, TurtleRuntime
            from turtle_engine.turtle_preview import (
                TurtlePreviewScreen, code_uses_turtle)
            if not code_uses_turtle(code):
                return None

            old = getattr(self, "turtle_runtime", None)
            if old is not None:
                old.close()

            bridge = getattr(self, "turtle_bridge", None)
            if bridge is None:
                bridge = self.turtle_bridge = TurtleCommandBridge()
            session_id = bridge.start_session()
            runtime = TurtleRuntime(bridge, session_id)

            screen = getattr(self, "turtle_screen", None)
            if screen is None:
                screen = TurtlePreviewScreen(
                    bridge, session_id,
                    on_back=self.close_turtle,
                    on_run=lambda: self.run_code(None),
                    on_stop=lambda: self.stop_code(None),
                    on_reset=self.reset_turtle,
                )
                self.turtle_screen = screen
                self.turtle_overlay = TurtleOverlay(screen)
            else:
                screen.set_session(session_id, clear=True)

            renderer = screen.renderer
            renderer.set_event_dispatcher(
                runtime.dispatch_click, runtime.dispatch_key)
            renderer.set_keyboard_listening(False)
            screen.set_running(True)
            screen.set_status("running")
            self.show_turtle()
            return runtime
        except Exception as exc:
            self.append_output(
                "[turtle] could not start: %s: %s\n"
                "The turtle files (__init__.py and turtle_*.py, six in all) "
                "must be in the app, in a turtle_engine/ folder next to "
                "main.py.\n\n" % (type(exc).__name__, exc))
            return None

    def show_turtle(self):
        overlay = getattr(self, "turtle_overlay", None)
        if overlay is None or overlay.parent is not None:
            return
        Window.add_widget(overlay)
        try:
            self.turtle_screen.on_pre_enter()
        except Exception:
            pass

    def close_turtle(self, *_args):
        """Hide the turtle screen (stopping the program if it is running)."""
        if self.worker is not None:
            self.stop_code(None)
        overlay = getattr(self, "turtle_overlay", None)
        if overlay is None or overlay.parent is None:
            return
        try:
            self.turtle_screen.on_pre_leave()
        except Exception:
            pass
        Window.remove_widget(overlay)
        Clock.schedule_once(self.refresh_display, 0.1)

    def reset_turtle(self):
        if self.worker is not None:
            self.flash("Stop the program before resetting.")
            return
        renderer = self.turtle_screen.renderer
        renderer.cancel_pending()
        renderer.clear_canvas()

    def turtle_ui_done(self):
        """Update the turtle screen once the program has finished."""
        if getattr(self, "turtle_runtime", None) is None:
            return
        self.turtle_runtime = None
        screen = self.turtle_screen
        screen.set_running(False)
        if self._turtle_error:
            screen.set_status("error")
            self.close_turtle()
            self.flash("Turtle program error - see the console.")
        else:
            screen.set_status("done")

    def _set_turtle_keyboard(self, enabled, dt=None):
        screen = getattr(self, "turtle_screen", None)
        if screen is not None:
            screen.renderer.set_keyboard_listening(enabled)

    def wait_for_turtle(self, runtime):
        """Like turtle.mainloop(): stay alive while click/key/timer callbacks
        are registered, until the program is stopped."""
        listening = False
        while (runtime is not None and runtime.has_interactions
               and not self.stop_requested):
            wants = runtime.wants_keyboard
            if wants != listening:
                listening = wants
                Clock.schedule_once(partial(self._set_turtle_keyboard, wants), 0)
            time.sleep(0.1)

    def finish_turtle_session(self, runtime):
        try:
            runtime.close()
        except Exception:
            pass
        bridge = getattr(self, "turtle_bridge", None)
        if bridge is None:
            return
        try:
            if self.stop_requested:
                bridge.cancel_session(runtime.session_id)  # drop queued drawing
            else:
                bridge.finish_session(runtime.session_id)  # let it finish drawing
        except Exception:
            pass
        Clock.schedule_once(partial(self._set_turtle_keyboard, False), 0)

    def setup_pygame(self):
        """Plug in the pygame-compatible layer (pygame/ + pygame_host.py)."""
        try:
            import pygame_host
            pygame_host.setup(self)
            pygame_host.begin_run()
        except Exception as exc:
            self.append_output(
                "[pygame layer] could not start: %s: %s\n"
                "Make sure the pygame/ folder, pygame_host.py and "
                "pygame_render.py are next to main.py.\n\n"
                % (type(exc).__name__, exc))

    def purge_workspace_modules(self):
        """Forget workspace modules so edited helper files are re-imported."""
        prefix = self.workspace + os.sep
        for name, module in list(sys.modules.items()):
            path = getattr(module, "__file__", None)
            if isinstance(path, str) and path.startswith(prefix):
                sys.modules.pop(name, None)

    def stop_code(self, instance):
        thread = self.worker
        if thread is None:
            return

        if self.stop_requested:
            # Second tap: the program ignored the first request (for example it
            # is stuck in a long blocking call). Release the UI and abandon the
            # thread; its output now goes to the original stdout, not the console.
            self.worker = None
            self.append_output(
                "\n[Stopped. The program did not respond and was abandoned; "
                "it may keep using CPU until the app is closed.]\n"
            )
            self.reset_ui()
            return

        self.stop_requested = True
        self.set_state("Stopping... tap stop again to force")
        self.input_queue.put(_STOP)       # wakes a blocked input()
        raise_in_thread(thread, StopRun)  # interrupts running Python code

    def make_builtins(self):
        run_builtins = dict(vars(builtins))
        run_builtins["input"] = self.request_input
        return run_builtins

    def execute_code(self, code, name, file_path, run_root=None,
                     turtle_runtime=None):
        me = threading.current_thread()
        started = time.perf_counter()
        previous_cwd = os.getcwd()
        previous_sys_path = list(sys.path)
        run_root = os.path.abspath(run_root or os.path.dirname(file_path) or self.workspace)
        script_dir = os.path.abspath(os.path.dirname(file_path) or run_root)

        # Give user code normal project-relative file access and imports. This
        # makes open("data.json"), pygame.image.load("assets/a.png"), and
        # sibling module imports resolve from the imported project mirror.
        try:
            os.chdir(run_root)
            if script_dir != run_root:
                sys.path.insert(0, script_dir)
            sys.path.insert(0, run_root)

            # Lets tracebacks show the real source lines of the editor's code.
            linecache.cache[name] = (len(code), None, code.splitlines(True), name)

            compiled = compile(code, name, "exec")
            if turtle_runtime is not None:
                import_turtle_engine()
                from turtle_engine import turtle_module_context
                turtle_scope = turtle_module_context(turtle_runtime)
            else:
                turtle_scope = contextlib.nullcontext()
            with turtle_scope:
                exec(compiled, {
                    "__name__": "__main__",
                    "__file__": file_path,
                    "__builtins__": self.make_builtins(),
                })
                self.wait_for_turtle(turtle_runtime)
        except StopRun:
            self.append_output("\n[Stopped]\n")
        except SystemExit:
            pass
        except SyntaxError as exc:
            self._turtle_error = True
            self.append_output(
                "\n" + "".join(traceback.format_exception_only(type(exc), exc))
            )
        except BaseException as exc:
            self._turtle_error = True
            # Skip this method's own frame so only the user's code is shown.
            tb = exc.__traceback__.tb_next if exc.__traceback__ else None
            self.append_output(
                "\n" + "".join(traceback.format_exception(type(exc), exc, tb))
            )
        finally:
            # cwd is process-global, so always restore it before the next IDE
            # action/run. Restore sys.path too, even if user code changed it.
            try:
                os.chdir(previous_cwd)
            except OSError:
                pass
            sys.path[:] = previous_sys_path
            if turtle_runtime is not None:
                self.finish_turtle_session(turtle_runtime)
            try:
                elapsed = time.perf_counter() - started
                self.append_output(f"\nFinished in {elapsed:.3f} seconds.\n")
            except StopRun:
                pass  # a late stop request landed while finishing; ignore it
            finally:
                Clock.schedule_once(partial(self.finish_run, me), 0)

    def finish_run(self, thread, dt):
        # Ignore if this thread was abandoned or a newer run has replaced it.
        if thread is not self.worker:
            return
        self.worker = None
        self.reset_ui()

    def stop_capture(self):
        if self.fd_capture is not None:
            self.fd_capture.stop()
            self.fd_capture = None

    def refresh_display(self, dt=None):
        # After a full-screen pygame window closes, make Kivy repaint itself.
        try:
            Window.update_viewport()
            Window.canvas.ask_update()
        except Exception:
            pass

    def close_game_screen(self):
        game = sys.modules.get("pygame_host")
        if game is not None:
            game.end_run()

    def reset_ui(self):
        self.turtle_ui_done()
        self.close_game_screen()
        self.stop_capture()
        Clock.schedule_once(self.refresh_display, 0.1)
        Clock.schedule_once(self.refresh_display, 0.6)
        self.run_button.disabled = False
        self.stop_button.disabled = True
        self.hide_input_panel()
        self.set_state("Ready")


if __name__ == "__main__":
    PythonIDE().run()
