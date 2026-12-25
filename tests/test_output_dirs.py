# test_output_dirs.py
#
# SPDX-License-Identifier: GPL-3.0-or-later

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"

# GLib caches user dirs per process, so every case needs a fresh interpreter.
_PRELUDE = f"""
import sys, types
from pathlib import Path

pkg = types.ModuleType("flexa")
pkg.__path__ = [{str(SRC_DIR)!r}]
sys.modules["flexa"] = pkg

# main.py imports the template-backed preferences dialog, which needs the
# compiled GResource. Stub those two modules so _default_output_dir is real.
prefs = types.ModuleType("flexa.preferences")
prefs.FallbackScan = object
prefs.FlexaPreferencesDialog = object
sys.modules["flexa.preferences"] = prefs
window = types.ModuleType("flexa.window")
window.FlexaWindow = object
sys.modules["flexa.window"] = window
"""


def _fake_home(tmp_path: Path, documents: str | None) -> Path:
    config = tmp_path / ".config"
    config.mkdir()
    if documents is not None:
        (config / "user-dirs.dirs").write_text(f'XDG_DOCUMENTS_DIR="$HOME/{documents}"\n')
    return tmp_path


def _run(home: Path, code: str) -> str:
    env = {
        **os.environ,
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
    }
    env.pop("XDG_DOCUMENTS_DIR", None)
    result = subprocess.run(
        [sys.executable, "-c", _PRELUDE + code],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _documents_dir(home: Path, in_flatpak: bool) -> str:
    # The module-level constant is computed at import; pin it for the test.
    return _run(
        home,
        "import flexa.cursor_converter as cc\n"
        f"cc._IN_FLATPAK = {in_flatpak}\n"
        "print(cc.documents_dir())",
    )


def test_documents_dir_honors_xdg_documents_dir(tmp_path):
    home = _fake_home(tmp_path, "Documentos")
    assert _documents_dir(home, in_flatpak=False) == str(home / "Documentos")


def test_documents_dir_none_in_flatpak_even_with_xdg_dir(tmp_path):
    home = _fake_home(tmp_path, "Documentos")
    assert _documents_dir(home, in_flatpak=True) == "None"


def test_documents_dir_falls_back_native_without_xdg_dir(tmp_path):
    home = _fake_home(tmp_path, None)
    assert _documents_dir(home, in_flatpak=False) == str(home / "Documents")


def test_documents_dir_none_in_flatpak_without_xdg_dir(tmp_path):
    home = _fake_home(tmp_path, None)
    assert _documents_dir(home, in_flatpak=True) == "None"


def test_default_windows_output_uses_documents_dir(tmp_path):
    home = _fake_home(tmp_path, "Documentos")
    output = _run(
        home,
        "import flexa.cursor_converter as cc\n"
        "cc._IN_FLATPAK = False\n"
        "from flexa.main import _default_output_dir\n"
        "print(_default_output_dir('output-dir-windows'))",
    )
    assert output == str(home / "Documentos" / "Windows Cursors")


def test_default_windows_output_is_none_in_flatpak_without_xdg_dir(tmp_path):
    home = _fake_home(tmp_path, None)
    output = _run(
        home,
        "import flexa.cursor_converter as cc\n"
        "cc._IN_FLATPAK = True\n"
        "from flexa.main import _default_output_dir\n"
        "print(_default_output_dir('output-dir-windows'))",
    )
    assert output == "None"


def test_custom_output_dir_bypasses_documents_default(tmp_path):
    home = _fake_home(tmp_path, None)
    output = _run(
        home,
        "import flexa.cursor_converter as cc\n"
        "cc._IN_FLATPAK = True\n"
        "from flexa.main import resolve_output_dir\n"
        "print(resolve_output_dir('/tmp/custom-cursors', 'output-dir-windows'))",
    )
    assert output == "/tmp/custom-cursors"


def test_portal_output_takes_precedence(tmp_path):
    portal = tmp_path / "portal-dir"
    portal.mkdir()
    home = _fake_home(tmp_path, None)
    output = _run(
        home,
        "from flexa.main import resolve_output_dir\n"
        f"print(resolve_output_dir('/tmp/host-dir', 'output-dir-windows', {str(portal)!r}))",
    )
    assert output == str(portal)


def test_portal_output_falls_back_when_missing(tmp_path):
    home = _fake_home(tmp_path, None)
    output = _run(
        home,
        "from flexa.main import resolve_output_dir\n"
        "print(resolve_output_dir('/tmp/host-dir', 'output-dir-windows', "
        f"{str(tmp_path / 'gone')!r}))",
    )
    assert output == "/tmp/host-dir"


def test_split_portal_path_returns_host_and_portal(tmp_path):
    home = _fake_home(tmp_path, None)
    portal_root = tmp_path / "doc"
    entry = portal_root / "id" / "custom-folder-windows"
    entry.mkdir(parents=True)
    os.setxattr(
        entry,
        "user.document-portal.host-path",
        b"/home/caue/custom-folder-windows\x00",
    )
    output = _run(
        home,
        "from pathlib import Path\n"
        "import flexa.cursor_converter as cc\n"
        f"cc._DOCUMENT_PORTAL_ROOT = Path({str(portal_root)!r})\n"
        f"print(*cc.split_portal_path({str(entry)!r}), sep='|')",
    )
    assert output == "/home/caue/custom-folder-windows|" + str(entry)


def test_split_portal_path_accepts_flatpak_doc_mount(tmp_path):
    home = _fake_home(tmp_path, None)
    portal_root = tmp_path / "flatpak-doc"
    entry = portal_root / "id" / "out"
    entry.mkdir(parents=True)
    os.setxattr(entry, "user.document-portal.host-path", b"/home/caue/out\x00")
    output = _run(
        home,
        "from pathlib import Path\n"
        "import flexa.cursor_converter as cc\n"
        f"cc._FLATPAK_PORTAL_ROOT = Path({str(portal_root)!r})\n"
        f"print(*cc.split_portal_path({str(entry)!r}), sep='|')",
    )
    assert output == "/home/caue/out|" + str(entry)


def test_empty_output_dir_still_needs_documents_in_flatpak(tmp_path):
    home = _fake_home(tmp_path, None)
    output = _run(
        home,
        "import flexa.cursor_converter as cc\n"
        "cc._IN_FLATPAK = True\n"
        "from flexa.main import resolve_output_dir\n"
        "print(resolve_output_dir('', 'output-dir-windows'))",
    )
    assert output == "None"


def test_validate_output_dir_accepts_writable_dir(tmp_path):
    target = tmp_path / "ok"
    output = _run(
        tmp_path,
        "from pathlib import Path\n"
        "from flexa.main import _validate_output_dir\n"
        f"print(_validate_output_dir(Path({str(target)!r})) is None)",
    )
    assert output == "True"


def test_validate_output_dir_reports_failure(tmp_path):
    blocked = tmp_path / "regular-file"
    blocked.write_text("not a directory")
    error = _run(
        tmp_path,
        "from pathlib import Path\n"
        "from flexa.main import _validate_output_dir\n"
        f"print(_validate_output_dir(Path({str(blocked / 'sub')!r})) is not None)",
    )
    assert error == "True"


def test_no_hardcoded_documents_literal():
    # cursor_converter.py holds the documented native fallback.
    patterns = (
        '"~/Documents',
        "'~/Documents",
        'Path.home() / "Documents"',
        "Path.home() / 'Documents'",
    )
    offenders = [
        path.name
        for path in SRC_DIR.glob("*.py")
        if path.name != "cursor_converter.py"
        and any(pattern in path.read_text() for pattern in patterns)
    ]
    assert offenders == []
