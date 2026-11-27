"""`dlinfo` for Haiku, which has no dlinfo(3).

Copyright (C) 2026 Subtitld contributors
SPDX-License-Identifier: GPL-3.0-or-later

phonemizer imports the `dlinfo` package at import time on every system but
Windows, to find the file of a loaded espeak-ng when it was loaded by name.
That package calls glibc's dlinfo(), which Haiku's libroot does not have, so
importing it fails before anything runs. The Haiku zip carries this module in
its place (tools/build_haiku.py), with the same `DLInfo(cdll).path`.

The add-on always hands phonemizer the full path from espeakng_loader, which
phonemizer uses without asking dlinfo; a bare name is looked up the way
Haiku's runtime loader looks up libraries.
"""

from __future__ import annotations

import ctypes
import os

__all__ = ['DLInfo']

_DEFAULT_LIBRARY_PATH = '/boot/system/non-packaged/lib:/boot/system/lib'


class DLInfo:  # pylint: disable=too-few-public-methods
    def __init__(self, cdll: ctypes.CDLL):
        self._cdll = cdll

    @property
    def path(self) -> str:
        name = self._cdll._name  # pylint: disable=protected-access
        if os.sep in name:
            return name
        for folder in os.environ.get('LIBRARY_PATH', _DEFAULT_LIBRARY_PATH).split(os.pathsep):
            candidate = os.path.join(folder, name)
            if os.path.isfile(candidate):
                return candidate
        raise OSError(f'{name} is in none of the library folders')
