# cursor_converter.py
#
# SPDX-License-Identifier: GPL-3.0-or-later

import base64
import json
import os
import platform
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib
from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path
from typing import Callable

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib

from .debug import debug

SANDBOX_PATH_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    ("/usr/share/icons", "/run/host/share/icons"),
    ("/usr/share/icons", "/run/host/usr/share/icons"),
    ("/usr/local/share/icons", "/run/host/usr/local/share/icons"),
    (str(Path.home() / ".local/share/icons"), "/run/host/user-share/icons"),
)

_DOCUMENT_PORTAL_ROOT = Path(f"/run/user/{os.getuid()}/doc") if hasattr(os, "getuid") else None
# Inside the sandbox /run/user/UID/doc is a symlink to this mount, and file
# choosers may return either spelling.
_FLATPAK_PORTAL_ROOT = Path("/run/flatpak/doc")
_IN_FLATPAK = Path("/.flatpak-info").exists()


def _portal_root(path: Path) -> Path | None:
    """Return the document portal root that contains path, if any."""
    for root in (_DOCUMENT_PORTAL_ROOT, _FLATPAK_PORTAL_ROOT):
        if root is not None and path.is_relative_to(root):
            return root
    return None


def host_path(path: str) -> str:
    """Map a Flatpak sandbox path to the path the user sees on the host.

    Folders granted through the file chooser or drag and drop live under the
    document portal (/run/user/UID/doc/ID/NAME); the portal stores the real
    location in an xattr on the NAME entry.
    """
    value = Path(path)
    root = _portal_root(value)
    if root is not None:
        parts = value.relative_to(root).parts
        if len(parts) >= 2:
            entry = root / parts[0] / parts[1]
            try:
                real = os.getxattr(entry, "user.document-portal.host-path")
                return str(Path(os.fsdecode(real.rstrip(b"\0"))).joinpath(*parts[2:]))
            except OSError:
                return path

    for system_path, sandbox_path in SANDBOX_PATH_REPLACEMENTS:
        if path == sandbox_path or path.startswith(sandbox_path + os.sep):
            return system_path + path[len(sandbox_path) :]
    return path


def stored_path(path: str) -> str:
    """Prefer the host path when the sandbox can also reach it directly."""
    mapped = host_path(path)
    if _portal_root(Path(path)) is not None:
        return mapped if Path(mapped).exists() else path
    return mapped


def short_home(path: str) -> str:
    home = GLib.get_home_dir()
    if path == home or path.startswith(home + os.sep):
        return "~" + path[len(home) :]
    return path


def split_portal_path(path: str) -> tuple[str, str]:
    """Return the user-facing path and the portal path for a selected folder.

    File chooser results outside the sandbox grants live under
    /run/user/UID/doc/<id>/<name>. The host path comes from the portal xattr and
    is what the user should see and edit; the portal path is kept separately so
    conversions can still reach the selected folder.
    """
    host = host_path(path)
    if host != path:
        return short_home(host), path
    return short_home(path), ""


def documents_dir() -> Path | None:
    """Return the user's documents directory, or None when there is no safe one.

    The folder is localized (e.g. ~/Documentos), so it cannot be hardcoded.
    Inside Flatpak the sandbox has no access to it ($HOME/Documents is a
    private tmpfs), so the caller must ask the user for a folder instead.
    """
    if os.name == "nt":
        return Path.home() / "Documents"
    if _IN_FLATPAK:
        return None
    special = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOCUMENTS)
    return Path(special) if special else Path.home() / "Documents"


class ConversionStatus(Enum):
    PENDING = auto()
    RUNNING = auto()
    DONE = auto()
    ERROR = auto()
    CANCELED = auto()


@dataclass
class ConversionResult:
    folder_name: str
    folder_path: Path
    output_path: Path | None
    status: ConversionStatus
    error: str | None = None


OnProgressCallback = Callable[[ConversionResult], None]
OnAllDoneCallback = Callable[[list[ConversionResult]], None]


_INF_KEY_TO_LINUX: dict[str, list[str]] = {
    "pointer": ["arrow", "default", "left_ptr", "top_left_arrow", "alias", "copy", "dnd-ask"],
    "help": ["help", "left_ptr_help", "question_arrow", "whats_this"],
    "work": ["left_ptr_watch", "progress", "pirate"],
    "busy": ["wait", "watch", "half-busy"],
    "cross": [
        "cross",
        "crosshair",
        "cross_reverse",
        "diamond_cross",
        "tcross",
        "zoom-in",
        "zoom-out",
    ],
    "text": ["ibeam", "text", "xterm", "vertical-text"],
    "hand": ["draft", "pencil"],
    "unavailable": [
        "circle",
        "crossed_circle",
        "forbidden",
        "no_drop",
        "not_allowed",
        "no-drop",
        "not-allowed",
        "X_cursor",
    ],
    "vert": [
        "ns-resize",
        "n-resize",
        "s-resize",
        "v_double_arrow",
        "size_ver",
        "row-resize",
        "top_side",
        "bottom_side",
        "sb_v_double_arrow",
    ],
    "horz": [
        "ew-resize",
        "e-resize",
        "w-resize",
        "h_double_arrow",
        "size_hor",
        "col-resize",
        "left_side",
        "right_side",
        "sb_h_double_arrow",
    ],
    "dgn1": [
        "nwse-resize",
        "nw-resize",
        "se-resize",
        "size_fdiag",
        "fd_double_arrow",
        "top_left_corner",
        "bottom_right_corner",
    ],
    "dgn2": [
        "nesw-resize",
        "ne-resize",
        "sw-resize",
        "size_bdiag",
        "bd_double_arrow",
        "top_right_corner",
        "bottom_left_corner",
    ],
    "move": [
        "fleur",
        "move",
        "size_all",
        "all-scroll",
        "all-resize",
        "grabbing",
        "closedhand",
        "dnd-move",
    ],
    "alternate": ["up_arrow", "center_ptr"],
    "link": ["pointer", "hand", "hand1", "hand2", "grab", "openhand", "pointing_hand"],
    "pin": ["cell", "plus"],
    "person": ["context-menu"],
}

_FILENAME_TO_LINUX: dict[str, list[str]] = {
    "arrow": _INF_KEY_TO_LINUX["pointer"],
    "default": _INF_KEY_TO_LINUX["pointer"],
    "normal": _INF_KEY_TO_LINUX["pointer"],
    "help": _INF_KEY_TO_LINUX["help"],
    "appstarting": _INF_KEY_TO_LINUX["work"],
    "work": _INF_KEY_TO_LINUX["work"],
    "wait": _INF_KEY_TO_LINUX["busy"],
    "busy": _INF_KEY_TO_LINUX["busy"],
    "crosshair": _INF_KEY_TO_LINUX["cross"],
    "cross": _INF_KEY_TO_LINUX["cross"],
    "ibeam": _INF_KEY_TO_LINUX["text"],
    "beam": _INF_KEY_TO_LINUX["text"],
    "text": _INF_KEY_TO_LINUX["text"],
    "nwpen": _INF_KEY_TO_LINUX["hand"],
    "pencil": _INF_KEY_TO_LINUX["hand"],
    "no": _INF_KEY_TO_LINUX["unavailable"],
    "unavailable": _INF_KEY_TO_LINUX["unavailable"],
    "sizens": _INF_KEY_TO_LINUX["vert"],
    "sizewe": _INF_KEY_TO_LINUX["horz"],
    "sizenwse": _INF_KEY_TO_LINUX["dgn1"],
    "sizenesw": _INF_KEY_TO_LINUX["dgn2"],
    "sizeall": _INF_KEY_TO_LINUX["move"],
    "move": _INF_KEY_TO_LINUX["move"],
    "uparrow": _INF_KEY_TO_LINUX["alternate"],
    "hand": _INF_KEY_TO_LINUX["link"],
    "link": _INF_KEY_TO_LINUX["link"],
    "pin": _INF_KEY_TO_LINUX["pin"],
    "person": _INF_KEY_TO_LINUX["person"],
}

_INF_KEY_ALIASES: dict[str, str] = {
    "appstarting": "work",
    "arrow": "pointer",
    "beam": "text",
    "crosshair": "cross",
    "default": "pointer",
    "handwriting": "hand",
    "ibeam": "text",
    "normal": "pointer",
    "nwpen": "hand",
    "precision": "cross",
    "sizenesw": "dgn2",
    "sizens": "vert",
    "sizeall": "move",
    "sizenwse": "dgn1",
    "sizewe": "horz",
    "uparrow": "alternate",
    "wait": "busy",
    "working": "work",
}

_XCURSOR_IMAGE_TYPE = 0xFFFD0002


@dataclass
class _XcursorFrame:
    size: int
    width: int
    height: int
    xhot: int
    yhot: int
    delay: int
    pixels: bytes  # premultiplied BGRA


def _read_xcursor_frames(path: Path) -> list[_XcursorFrame]:
    data = path.read_bytes()
    if data[:4] != b"Xcur":
        raise ValueError(f"{path.name} is not an Xcursor file")
    header_size, _version, ntoc = struct.unpack_from("<III", data, 4)
    frames: list[_XcursorFrame] = []
    for i in range(ntoc):
        chunk_type, _subtype, pos = struct.unpack_from("<III", data, header_size + i * 12)
        if chunk_type != _XCURSOR_IMAGE_TYPE:
            continue
        _hsize, _type, size, _ver, width, height, xhot, yhot, delay = struct.unpack_from(
            "<9I", data, pos
        )
        pixels = data[pos + 36 : pos + 36 + width * height * 4]
        if not width or not height or len(pixels) != width * height * 4:
            raise ValueError(f"truncated image chunk in {path.name}")
        frames.append(_XcursorFrame(size, width, height, xhot, yhot, delay, pixels))
    return frames


def _frame_to_png(frame: _XcursorFrame) -> bytes:
    rows = bytearray()
    for y in range(frame.height):
        rows.append(0)  # PNG filter type: none
        for x in range(frame.width):
            offset = (y * frame.width + x) * 4
            b, g, r, a = frame.pixels[offset : offset + 4]
            if 0 < a < 255:  # undo Xcursor's premultiplied alpha
                r, g, b = (min(255, c * 255 // a) for c in (r, g, b))
            rows += bytes((r, g, b, a))

    def chunk(tag: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body))

    ihdr = struct.pack(">IIBBBBB", frame.width, frame.height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(bytes(rows), 9))
        + chunk(b"IEND", b"")
    )


@dataclass
class BaseCursorConverter:
    """Base class with task scheduling, cancellation and progress."""

    output_dir: Path
    on_progress: OnProgressCallback
    on_all_done: OnAllDoneCallback

    _cancellable: Gio.Cancellable = field(default_factory=Gio.Cancellable, init=False, repr=False)
    _folders: list[Path] = field(default_factory=list, init=False, repr=False)
    _results: list[ConversionResult] = field(default_factory=list, init=False, repr=False)
    _skipped: set[Path] = field(default_factory=set, init=False, repr=False)
    _cancellables: dict[Path, Gio.Cancellable] = field(default_factory=dict, init=False, repr=False)
    _is_running: bool = field(default=False, init=False, repr=False)

    @classmethod
    def _candidate_paths_for(cls, binary_name: str) -> list[str]:
        path_dirs = [e for e in os.environ.get("PATH", "").split(":") if e]
        seen: set[str] = set()
        result: list[str] = []
        for entry in [*path_dirs, str(Path("~/.local/bin").expanduser())]:
            candidate = str(Path(entry) / binary_name)
            if candidate not in seen:
                seen.add(candidate)
                result.append(candidate)
        return result

    @classmethod
    def _resolve_binary_command(cls, binary_name: str) -> list[str]:
        if sys.platform == "win32" and getattr(sys, "frozen", False):
            return [sys.executable, binary_name]
        resolved = shutil.which(binary_name)
        if not resolved:
            raise FileNotFoundError(
                f"{binary_name} not found. Checked:\n"
                + "\n".join(cls._candidate_paths_for(binary_name))
            )
        return [resolved]

    @staticmethod
    def resolve_fallback_path(path: Path) -> Path:
        expanded = path.expanduser()
        if expanded.exists():
            return expanded

        value = str(expanded)
        for system_path, sandbox_path in SANDBOX_PATH_REPLACEMENTS:
            if value == system_path or value.startswith(system_path + os.sep):
                candidate = Path(sandbox_path + value[len(system_path) :])
                if candidate.exists():
                    return candidate
        return expanded

    @staticmethod
    def get_imagemagick_version() -> tuple[int, int, int] | None:
        """Returns (major, minor, patch) or None if ImageMagick is not found."""
        commands = ("magick",) if platform.system() == "Windows" else ("magick", "convert")
        for cmd in commands:
            try:
                result = subprocess.run(
                    [cmd, "-version"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if result.returncode != 0:
                    continue
                match = re.search(r"ImageMagick (\d+)\.(\d+)\.(\d+)", result.stdout)
                if match:
                    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))
            except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as err:
                debug(f"Error checking ImageMagick version with {cmd}: {err}")
                continue
        return None

    @staticmethod
    def is_imagemagick_supported() -> bool:
        """Returns True if ImageMagick >= 7.0 is available."""
        if getattr(sys, "frozen", False) and platform.system() == "Windows":
            return True  # The PyInstaller build bundles wand + libMagickWand DLLs natively

        version = BaseCursorConverter.get_imagemagick_version()
        return version is not None and version >= (7, 0, 0)

    @property
    def is_running(self) -> bool:
        return self._is_running

    def add(self, folder: Path) -> None:
        self._folders.append(folder)

    def add_many(self, folders: list[Path]) -> None:
        self._folders.extend(folders)

    def start(self) -> None:
        """Starts the conversion. Non-blocking — returns immediately."""
        self._is_running = True
        self._cancellable.reset()
        self._results.clear()
        self._skipped.clear()
        self._cancellables.clear()
        self._process_next(0)

    def cancel(self) -> None:
        """Cancels the ongoing conversion, including subprocesses."""
        self._cancellable.cancel()
        for cancellable in self._cancellables.values():
            cancellable.cancel()

    def remove(self, folder: Path) -> None:
        """Removes a folder from the conversion queue."""
        self._skipped.add(folder)
        cancellable = self._cancellables.get(folder)
        if cancellable:
            cancellable.cancel()

    def _process_next(self, index: int) -> None:
        """
        Starts the conversion of item `index` via Gio.Task.
        When it finishes, the callback schedules the next one — asynchronous recursion.
        """
        if index >= len(self._folders):
            self._is_running = False
            self.on_all_done(list(self._results))
            return

        if self._cancellable.is_cancelled():
            self._is_running = False
            self.on_all_done(list(self._results))
            return

        folder = self._folders[index]

        if folder in self._skipped:
            self._process_next(index + 1)
            return

        # Emits RUNNING on the main loop (Gio.Task callbacks always run on the main loop)
        self.on_progress(
            ConversionResult(
                folder_name=folder.name,
                folder_path=folder,
                output_path=self.output_dir / folder.name,
                status=ConversionStatus.RUNNING,
            )
        )

        folder_cancellable = Gio.Cancellable.new()
        self._cancellables[folder] = folder_cancellable

        # If the session cancellable is already cancelled, cancel this one too
        if self._cancellable.is_cancelled():
            folder_cancellable.cancel()

        task = Gio.Task.new(
            None,  # source_object (no owner GObject)
            folder_cancellable,  # propagated cancellable
            self._on_task_done,  # callback on the main loop
            index,  # task_data passed to the callback
        )
        # NOTE: do NOT touch GTK widgets inside this function
        task.run_in_thread(lambda task, _, __, ___: self._worker(task, folder))

    def _on_task_done(
        self,
        _source: None,
        task: Gio.Task,
        index: int,
    ) -> None:
        """
        Called automatically on the main loop by GLib when the task finishes.
        Does not need GLib.idle_add — Gio.Task already ensures this.
        """
        folder = self._folders[index]
        self._cancellables.pop(folder, None)

        try:
            # task.propagate_value() raises GLib.Error if there was an error or cancellation
            ok, result = task.propagate_value()
            if ok:
                self._results.append(result)
                self.on_progress(result)
        except GLib.Error as err:
            if self._cancellable.is_cancelled():
                self._is_running = False
                canceled = ConversionResult(
                    folder_name=folder.name,
                    folder_path=folder,
                    output_path=None,
                    status=ConversionStatus.CANCELED,
                )
                self._results.append(canceled)
                self.on_progress(canceled)
                self.on_all_done(list(self._results))
                return

            cancellable = task.get_cancellable()
            if cancellable and cancellable.is_cancelled():
                canceled = ConversionResult(
                    folder_name=folder.name,
                    folder_path=folder,
                    output_path=None,
                    status=ConversionStatus.CANCELED,
                )
                self.on_progress(canceled)
            else:
                error_result = ConversionResult(
                    folder_name=folder.name,
                    folder_path=folder,
                    output_path=None,
                    status=ConversionStatus.ERROR,
                    error=err.message,
                )
                self._results.append(error_result)
                self.on_progress(error_result)

        # Schedules the next item
        self._process_next(index + 1)

    def _worker(self, task: Gio.Task, folder: Path) -> None:
        raise NotImplementedError

    def _write_error_log(self, out_theme: Path, exc: Exception) -> None:
        try:
            out_theme.mkdir(parents=True, exist_ok=True)
            (out_theme / "conversion-error.txt").write_text(
                f"error={exc}\nPATH={os.environ.get('PATH', '')}\n",
                encoding="utf-8",
            )
        except OSError as err:
            debug(f"Failed to write error log in {out_theme}: {err}")


@dataclass
class CursorConverter(BaseCursorConverter):
    """Windows → Linux (win2xcur)"""

    win2xcur_bin: str = "win2xcur"
    fallback_path: Path | None = None

    @classmethod
    def is_win2xcur_available(cls) -> bool:
        """Returns True if the win2xcur binary can be located on the system."""
        try:
            cls._resolve_binary_command(cls.win2xcur_bin)
            return True
        except FileNotFoundError:
            return False

    def _worker(self, task: Gio.Task, folder: Path) -> None:
        """
        Runs in a separate thread (GLib pool).
        Does not touch widgets. Communicates result via task.return_value().
        """
        theme_name = folder.name
        out_theme = self.output_dir / theme_name
        cursors_dir = out_theme / "cursors"
        cancellable = task.get_cancellable()

        try:
            if cancellable and cancellable.is_cancelled():
                task.return_error(GLib.Error("Cancelled"))
                return

            cursors_dir.mkdir(parents=True, exist_ok=True)
            mapping = self._build_mapping(folder)
            self._run_win2xcur_sync(folder, cursors_dir, mapping, cancellable)
            if self.fallback_path:
                self._copy_missing_linux_cursors(self.fallback_path, cursors_dir)
            self._write_scalable_cursors(cursors_dir, out_theme / "cursors_scalable")
            self._write_index_theme(out_theme, theme_name)

            result = ConversionResult(
                folder_name=theme_name,
                folder_path=folder,
                output_path=out_theme,
                status=ConversionStatus.DONE,
            )
            task.return_value(result)

        except Exception as exc:
            if cancellable and cancellable.is_cancelled():
                task.return_error(GLib.Error("Cancelled"))
            else:
                self._write_error_log(out_theme, exc)
                task.return_error(GLib.Error(str(exc)))

    def _run_win2xcur_sync(
        self,
        source_dir: Path,
        cursors_dir: Path,
        mapping: dict[str, list[str]],
        cancellable: Gio.Cancellable | None,
    ) -> None:
        """
        Calls win2xcur for each file via Gio.Subprocess.
        Since we are in a worker thread, we use communicate() which blocks
        the thread (not the main loop).
        """
        win2xcur_cmd = self._resolve_binary_command(self.win2xcur_bin)

        for win_filename, linux_names in mapping.items():
            if cancellable and cancellable.is_cancelled():
                return

            src_file = source_dir / win_filename
            if not src_file.exists():
                continue

            primary_name = linux_names[0]
            out_file = cursors_dir / primary_name

            with tempfile.TemporaryDirectory(dir=cursors_dir) as temp_dir:
                launcher = Gio.SubprocessLauncher.new(
                    Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE
                )
                launcher.set_environ([f"{k}={v}" for k, v in os.environ.items()])
                proc = launcher.spawnv([*win2xcur_cmd, str(src_file), "-o", temp_dir])

                ok, _stdout, stderr_bytes = proc.communicate(None, cancellable)

                if not ok or proc.get_exit_status() != 0:
                    data = stderr_bytes.get_data() if stderr_bytes else None
                    stderr = data.decode(errors="replace") if data is not None else ""
                    raise RuntimeError(f"win2xcur failed for {src_file.name}: {stderr}")

                generated = Path(temp_dir) / src_file.stem
                if not generated.exists():
                    raise FileNotFoundError(f"win2xcur did not produce output for {src_file.name}")

                shutil.move(str(generated), str(out_file))

            for alias in linux_names[1:]:
                link = cursors_dir / alias
                if not link.exists():
                    if platform.system() == "Windows":
                        shutil.copy2(out_file, link)
                    else:
                        link.symlink_to(primary_name)

    def _build_mapping(self, folder: Path) -> dict[str, list[str]]:
        inf = next((f for f in folder.iterdir() if f.suffix.lower() == ".inf"), None)
        return self._parse_inf(inf) if inf else self._map_by_filename(folder)

    @staticmethod
    def is_valid_fallback_path(path: Path) -> bool:
        cursors_dir = path / "cursors" if (path / "cursors").is_dir() else path
        return cursors_dir.is_dir() and any(
            item.is_file() and not item.suffix for item in cursors_dir.iterdir()
        )

    def _copy_missing_linux_cursors(self, fallback_path: Path, cursors_dir: Path) -> None:
        source_dir = (
            fallback_path / "cursors" if (fallback_path / "cursors").is_dir() else fallback_path
        )
        source_root = source_dir.resolve()

        for source in source_dir.iterdir():
            if source.suffix or not source.is_file() or (cursors_dir / source.name).exists():
                continue
            try:
                source.resolve().relative_to(source_root)
            except ValueError:
                continue
            shutil.copy2(source, cursors_dir / source.name)

    def _parse_inf(self, inf: Path) -> dict[str, list[str]]:
        strings = self._parse_inf_strings(inf)
        mapping: dict[str, list[str]] = {}
        for inf_key, value in strings.items():
            canonical = _INF_KEY_ALIASES.get(inf_key, inf_key)
            linux_names = _INF_KEY_TO_LINUX.get(canonical)
            if not linux_names:
                continue
            filename = value.strip().strip('"')
            if filename:
                mapping.setdefault(filename, []).extend(linux_names)
        return mapping

    def _parse_inf_strings(self, inf: Path) -> dict[str, str]:
        content = inf.read_text(encoding="utf-8", errors="ignore")
        section = self._extract_section(content, "strings")
        strings: dict[str, str] = {}
        for raw in section:
            line = self._strip_comment(raw).strip()
            if not line or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip().lower()
            value = value.strip()
            if key and value:
                strings[key] = value
        return strings

    def _extract_section(self, content: str, name: str) -> list[str]:
        lines: list[str] = []
        inside = False
        for line in content.splitlines():
            stripped = line.strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                inside = stripped[1:-1].strip().lower() == name.lower()
                continue
            if inside:
                lines.append(line)
        return lines

    def _strip_comment(self, line: str) -> str:
        in_quotes = False
        for i, ch in enumerate(line):
            if ch == '"':
                in_quotes = not in_quotes
            elif ch == ";" and not in_quotes:
                return line[:i]
        return line

    def _map_by_filename(self, folder: Path) -> dict[str, list[str]]:
        mapping: dict[str, list[str]] = {}
        for f in folder.iterdir():
            if f.suffix.lower() not in {".cur", ".ani"}:
                continue
            stem = f.stem.lower()
            mapping[f.name] = _FILENAME_TO_LINUX.get(stem, [stem])
        return mapping

    def _write_scalable_cursors(self, cursors_dir: Path, scalable_dir: Path) -> None:
        """
        GNOME Shell 51+ draws the pointer from cursors_scalable/ (SVG + metadata.json,
        the format KDE also uses) and falls back to Adwaita when it is missing.
        Each Xcursor frame is wrapped as an embedded PNG inside an SVG.
        """
        scalable_dir.mkdir(parents=True, exist_ok=True)

        aliases: list[Path] = []
        for source in sorted(cursors_dir.iterdir()):
            target = scalable_dir / source.name
            if source.is_symlink():
                aliases.append(source)
                continue
            if not source.is_file():
                continue

            try:
                frames = _read_xcursor_frames(source)
            except (ValueError, struct.error) as err:
                debug(f"Skipping scalable cursor for {source.name}: {err}")
                continue
            if not frames:
                continue
            # GNOME Shell plays every metadata entry as an animation frame, so keep one size.
            largest = max(frame.size for frame in frames)
            frames = [frame for frame in frames if frame.size == largest]

            target.mkdir(exist_ok=True)
            metadata: list[dict[str, int | str]] = []
            for i, frame in enumerate(frames):
                filename = f"{source.name}-{i:02d}.svg"
                png = base64.b64encode(_frame_to_png(frame)).decode("ascii")
                (target / filename).write_text(
                    '<svg xmlns="http://www.w3.org/2000/svg" '
                    'xmlns:xlink="http://www.w3.org/1999/xlink" '
                    f'width="{frame.width}" height="{frame.height}" '
                    f'viewBox="0 0 {frame.width} {frame.height}">'
                    f'<image width="{frame.width}" height="{frame.height}" '
                    'style="image-rendering:pixelated" '
                    f'xlink:href="data:image/png;base64,{png}"/></svg>\n',
                    encoding="utf-8",
                )
                entry: dict[str, int | str] = {
                    "filename": filename,
                    "hotspot_x": frame.xhot,
                    "hotspot_y": frame.yhot,
                    "nominal_size": frame.size,
                }
                if len(frames) > 1:
                    entry["delay"] = frame.delay
                metadata.append(entry)

            (target / "metadata.json").write_text(json.dumps(metadata, indent=1), encoding="utf-8")

        # Aliases go last so a link is made only when its primary cursor was written.
        for source in aliases:
            target = scalable_dir / source.name
            link = os.readlink(source)
            if (scalable_dir / link).is_dir() and not target.exists() and not target.is_symlink():
                target.symlink_to(link)

    def _write_index_theme(self, out_theme: Path, name: str) -> None:
        (out_theme / "index.theme").write_text(
            f"[Icon Theme]\nName={name}\n"
            f"Comment={name} (converted from Windows)\n"
            "Inherits=hicolor\n",
            encoding="utf-8",
        )


@dataclass
class ReverseCursorConverter(BaseCursorConverter):
    """Linux → Windows (x2wincurtheme)"""

    x2wincurtheme_bin: str = "x2wincurtheme"
    fallback_path: Path | None = None

    @classmethod
    def is_x2wincurtheme_available(cls) -> bool:
        try:
            cls._resolve_binary_command(cls.x2wincurtheme_bin)
            return True
        except FileNotFoundError:
            return False

    def _worker(self, task: Gio.Task, folder: Path) -> None:
        theme_name = folder.parent.name if folder.name.lower() == "cursors" else folder.name
        out_theme = self.output_dir / theme_name
        cancellable = task.get_cancellable()

        try:
            if cancellable and cancellable.is_cancelled():
                task.return_error(GLib.Error("Cancelled"))
                return

            out_theme.mkdir(parents=True, exist_ok=True)
            theme_dir = self._resolve_theme_dir(folder)
            self._run_x2wincurtheme_sync(theme_dir, out_theme, theme_name, cancellable)
            if self.fallback_path:
                self._copy_missing_windows_cursors(self.fallback_path, out_theme)

            result = ConversionResult(
                folder_name=theme_name,
                folder_path=folder,
                output_path=out_theme,
                status=ConversionStatus.DONE,
            )
            task.return_value(result)

        except Exception as exc:
            if cancellable and cancellable.is_cancelled():
                task.return_error(GLib.Error("Cancelled"))
            else:
                self._write_error_log(out_theme, exc)
                task.return_error(GLib.Error(str(exc)))

    def _resolve_theme_dir(self, folder: Path) -> Path:
        """Return the theme root dir (must contain a cursors/ subdir)."""
        if (folder / "cursors").is_dir():
            return folder / "cursors"
        return folder

    @staticmethod
    def is_valid_fallback_path(path: Path) -> bool:
        return path.is_dir() and any(
            item.is_file() and item.suffix.lower() in {".cur", ".ani"} for item in path.iterdir()
        )

    def _copy_missing_windows_cursors(self, fallback_path: Path, out_dir: Path) -> None:
        source_root = fallback_path.resolve()
        existing_names = {item.name.casefold() for item in out_dir.iterdir() if item.is_file()}

        for source in fallback_path.iterdir():
            if source.suffix.lower() not in {".cur", ".ani"} or not source.is_file():
                continue
            if source.name.casefold() in existing_names:
                continue
            try:
                source.resolve().relative_to(source_root)
            except ValueError:
                continue
            shutil.copy2(source, out_dir / source.name)
            existing_names.add(source.name.casefold())

    def _run_x2wincurtheme_sync(
        self,
        theme_dir: Path,
        out_dir: Path,
        theme_name: str,
        cancellable: Gio.Cancellable | None,
    ) -> None:
        if sys.platform == "win32" and getattr(sys, "frozen", False):
            # No frozen Windows build, call x2wincurtheme directly in-process
            # to avoid launching a subprocess that lacks add_dll_directory setup.
            from win2xcur.main.x2wincurtheme import main as x2wincurtheme_main

            old_argv = sys.argv
            try:
                sys.argv = [
                    "x2wincurtheme",
                    "-n",
                    theme_name,
                    "-o",
                    str(out_dir),
                    str(theme_dir),
                ]
                ret = x2wincurtheme_main()
                if ret and ret != 0:
                    raise RuntimeError(f"x2wincurtheme failed with exit code {ret}")
            finally:
                sys.argv = old_argv
            return

        x2wincurtheme_cmd = self._resolve_binary_command(self.x2wincurtheme_bin)

        launcher = Gio.SubprocessLauncher.new(
            Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE
        )
        launcher.set_environ([f"{k}={v}" for k, v in os.environ.items()])
        proc = launcher.spawnv(
            [*x2wincurtheme_cmd, "-n", theme_name, "-o", str(out_dir), str(theme_dir)]
        )

        ok, _stdout, stderr_bytes = proc.communicate(None, cancellable)

        if not ok or proc.get_exit_status() != 0:
            data = stderr_bytes.get_data() if stderr_bytes else None
            stderr = data.decode(errors="replace") if data is not None else ""
            raise RuntimeError(f"x2wincurtheme failed for {theme_dir.name}: {stderr}")
