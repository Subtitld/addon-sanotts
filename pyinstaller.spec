# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the Subtitld sanoTTS add-on.

Copyright (C) 2026 Subtitld contributors
SPDX-License-Identifier: GPL-3.0-or-later

Produces `dist/sanotts-addon/`. Every directive below was established by
freezing this stack and running the resulting binary across all 14 languages;
each one is annotated with the exact failure it prevents, because most of them
fail at FIRST SYNTHESIS rather than at build time — the build succeeds, the
handshake succeeds, and only a real non-English synthesis reveals the problem.

Run from the addon root:

    pyinstaller pyinstaller.spec --noconfirm
"""

# ruff: noqa: F821  # PyInstaller injects Analysis/PYZ/EXE/COLLECT at runtime.

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

SPEC_ROOT = Path(SPECPATH).resolve()


def _safe_data(package: str) -> list:
    try:
        return collect_data_files(package)
    except Exception as exc:  # pragma: no cover
        print(f'WARNING: collect_data_files({package!r}) failed: {exc}')
        return []


def _safe_submodules(package: str) -> list:
    try:
        return collect_submodules(package)
    except Exception as exc:  # pragma: no cover
        print(f'WARNING: collect_submodules({package!r}) failed: {exc}')
        return []


# ---------------------------------------------------------------------------
# Data files. All three of these are load-bearing and all three fail LATE.
# ---------------------------------------------------------------------------
# sanotts: without this the build succeeds and then EVERY voice dies with
#   VoicePackError: missing bundled voice registry: <MEIPASS>/sanotts/tables/voices.json
# (~9.5 MB: the registry plus the whole g2p front end.)
datas = _safe_data('sanotts')

# espeakng_loader: without this, English/Chinese/Vietnamese/Indonesian still
# work — they have pure-Python front ends — while the other TEN languages die
# with "data path not exists". That asymmetry is the trap: an English-only
# smoke test passes and you ship a broken multilingual build. (~19.7 MB.)
datas += _safe_data('espeakng_loader')

# language_tags: reached via phonemizer -> segments -> csvw -> language_tags.
# Without it the first non-English synthesis dies at IMPORT time with
#   FileNotFoundError: .../language_tags/data/json/index.json
datas += _safe_data('language_tags')

datas += [(str(SPEC_ROOT / 'manifest.json'), '.')]


# ---------------------------------------------------------------------------
# The espeak shared library — the subtlest failure in the whole build.
#
# `collect_data_files` drops any file whose extension is in
# importlib.machinery.ALL_SUFFIXES, and on Linux that includes a bare `.so`.
# espeakng_loader ships three identical copies:
#     libespeak-ng.so          <- DROPPED (extension is exactly '.so')
#     libespeak-ng.so.1        <- kept ('.1' is not a suffix)
#     libespeak-ng.so.1.52.0   <- kept
# and `espeakng_loader.get_library_path()` returns precisely the unversioned
# name. It only lands in the bundle as a side effect of PyInstaller's ctypes
# analysis, which fires only while espeakng_loader is in the module graph —
# an accident, not a guarantee. When it is missing, every espeak voice fails
# with a message blaming YOUR system ("apt-get install espeak-ng") when the
# real cause is a file absent from our own bundle.
#
# So: collect the libraries explicitly and never rely on that side effect.
# ---------------------------------------------------------------------------
def _espeak_binaries() -> list[tuple[str, str]]:
    try:
        import espeakng_loader
    except ImportError:
        print('WARNING: espeakng_loader not importable; '
              'the 10 espeak languages will NOT work in this build')
        return []
    pkg_dir = Path(espeakng_loader.__file__).parent
    found: list[tuple[str, str]] = []
    for pattern in ('libespeak-ng*', 'espeak-ng*.dll', '*.dylib'):
        for path in pkg_dir.rglob(pattern):
            if path.is_file() and 'espeak-ng-data' not in path.parts:
                rel = path.parent.relative_to(pkg_dir)
                dest = str(Path('espeakng_loader') / rel) if str(rel) != '.' else 'espeakng_loader'
                found.append((str(path), dest))
    if not found:
        print('WARNING: no libespeak-ng library found to bundle')
    else:
        print(f'bundling {len(found)} espeak library file(s)')
    return found


binaries = _espeak_binaries()

# sanotts picks front ends by STRING (piperlite_g2p="indo"|"lexicon"|"espeak"),
# and phonemizer resolves backends by name, so static analysis under-collects
# both. Note this must not be the thing keeping the espeak .so alive — that is
# handled explicitly above.
hiddenimports = (
    _safe_submodules('sanotts')
    + _safe_submodules('espeakng_loader')
    + _safe_submodules('phonemizer')
)

a = Analysis(
    [str(SPEC_ROOT / 'sanotts_addon' / '__main__.py')],
    pathex=[str(SPEC_ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        'torch', 'torchaudio', 'transformers', 'tensorflow', 'jax', 'flax',
        'PySide6', 'PyQt6', 'PyQt5', 'tkinter', 'Tkinter', '_tkinter',
        'matplotlib', 'scipy', 'pandas', 'gradio',
        'numpy.f2py', 'numpy.distutils', 'numpy.testing',
        'setuptools', 'pkg_resources',
        # NOTE: 'babel' must NOT be excluded. csvw/datatypes.py imports
        # babel.numbers and babel.dates at module scope, so excluding it kills
        # all ten espeak languages with an error that blames phonemizer. Its
        # 32 MB of CLDR locale data IS droppable though — see below.
    ],
    noarchive=False,
)


# ---------------------------------------------------------------------------
# Trim babel's CLDR locale data: 32 MB -> ~0.7 MB.
# The phonemization path never reads a locale, but `import babel` must work.
# Keeping only root/en/en_US preserves every voice (verified across all 14
# languages) and takes the bundle from 148 MB to 114 MB.
# ---------------------------------------------------------------------------
def _trim_babel_locales(datas_list):
    keep_dat = {'root.dat', 'en.dat', 'en_US.dat'}
    kept, dropped = [], 0
    for entry in datas_list:
        dest = entry[0] if entry else ''
        parts = Path(dest).parts
        if 'babel' in parts and 'locale-data' in parts and dest.endswith('.dat'):
            if Path(dest).name not in keep_dat:
                dropped += 1
                continue
        kept.append(entry)
    if dropped:
        print(f'trimmed {dropped} babel locale-data files')
    return kept


a.datas = _trim_babel_locales(a.datas)


# ---------------------------------------------------------------------------
# libexpat sanity check.
#
# Do NOT blanket-drop the bundled libexpat the way a stdlib-only add-on can.
# With numpy in the graph, PyInstaller bundles whatever expat it resolved on
# the build host, and if that host has an OLD expat shadowing the distro one
# (e.g. a hand-built 2.5.0 in /usr/local/lib), the frozen binary dies before
# reaching Python:
#     Failed to load libpython3.x.so: undefined symbol: XML_SetReparseDeferralEnabled
# Dropping it is not a fix either — then the same stale system copy gets used.
#
# So verify the bundled copy actually exports the symbol libpython needs, and
# substitute a known-good system copy if it does not. On a clean CI runner this
# is a silent no-op; on a contaminated build host it turns a dead binary into a
# working one (or, failing that, a loud error instead of a mystery).
# ---------------------------------------------------------------------------
_EXPAT_SYMBOL = 'XML_SetReparseDeferralEnabled'


def _exports_symbol(path: str, symbol: str) -> bool:
    try:
        out = subprocess.run(['nm', '-D', '--defined-only', path],
                             capture_output=True, text=True, timeout=30)
        return symbol in out.stdout
    except Exception:
        return True  # no nm (macOS/Windows): assume fine rather than break the build


def _fix_libexpat(entries):
    if not sys.platform.startswith('linux'):
        return entries
    out = []
    for entry in entries:
        name = entry[0] if entry else ''
        src = entry[1] if len(entry) > 1 else ''
        if not os.path.basename(name).startswith('libexpat.so'):
            out.append(entry)
            continue
        if _exports_symbol(src, _EXPAT_SYMBOL):
            out.append(entry)
            continue
        replacement = None
        for cand in ('/usr/lib/x86_64-linux-gnu/libexpat.so.1',
                     '/usr/lib64/libexpat.so.1',
                     '/lib/x86_64-linux-gnu/libexpat.so.1'):
            if os.path.exists(cand) and _exports_symbol(cand, _EXPAT_SYMBOL):
                replacement = cand
                break
        if replacement:
            print(f'WARNING: build host libexpat at {src} lacks {_EXPAT_SYMBOL}; '
                  f'substituting {replacement}')
            out.append((name, replacement) + tuple(entry[2:]))
        else:
            print(f'ERROR: bundled libexpat lacks {_EXPAT_SYMBOL} and no good '
                  f'system copy was found. The frozen binary will not start. '
                  f'Fix the build host (a stale expat in /usr/local/lib is the '
                  f'usual cause).')
            out.append(entry)
    return out


a.binaries = _fix_libexpat(a.binaries)

pyz = PYZ(a.pure, a.zipped_data)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='sanotts-addon',
    debug=False,
    bootloader_ignore_signals=False,
    # strip=False: stripping the OpenBLAS .so recovers under 2 MB of 25 and
    # breaks macOS codesigning.
    strip=False,
    upx=False,
    console=True,  # stdio is the protocol channel
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='sanotts-addon',
)
