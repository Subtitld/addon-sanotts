#!/usr/bin/env python3
"""Build the GPL §6(d) Corresponding Source tarball for a release.

Copyright (C) 2026 Subtitld contributors
SPDX-License-Identifier: GPL-3.0-or-later

Why §6(d) and not a written offer: §6(a), (b) and (c) are each conditioned on
conveying the object code "in, or embodied in, a physical product". We ship
downloads, so none of them apply. The reflex "just include a written offer"
would create a three-year obligation for no benefit. §6(d) — offer the
Corresponding Source from the same place, at no further charge — is both the
correct route and the cheap one: attach this tarball to the same GitHub
release as the binary zips.

Contents are the exact revisions frozen into the binary, not "latest".

    python tools/build_source_tarball.py --out dist/sanotts-addon-0.1.0-corresponding-source.tar.gz
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# Must stay in lockstep with tools/fetch_third_party_licenses.py — CI asserts it.
ESPEAK_NG_COMMIT = '4870adfa25b1a32b4361592f1be8a40337c58d6c'
ESPEAK_NG_VERSION = '1.52.0'
ESPEAKNG_LOADER_VERSION = '0.2.4'
# espeakng-loader publishes WHEELS ONLY — there is no sdist on PyPI. That
# matters for compliance rather than being a mere inconvenience: its build.sh
# and hatch_build.py are the scripts that control compilation of the
# libespeak-ng we redistribute, so GPL-3.0's definition of Corresponding
# Source covers them. Take them from git instead. This commit is literally
# tagged "bump version to 0.2.4" upstream.
ESPEAKNG_LOADER_COMMIT = '146599e29be31bf17d99f0bcb7dbb2f92aef3d95'
PHONEMIZER_FORK_VERSION = '3.3.2'
SANOTTS_COMMIT = 'd2fffbd0890af9ff7bb021f2ccda3b3f2560028a'

# The exact flags espeakng-loader builds libespeak-ng with, recorded so the
# source we ship can actually be rebuilt into the binary we ship.
ESPEAK_CMAKE_FLAGS = (
    'cmake -B build -DBUILD_SHARED_LIBS=ON -DENABLE_TESTS=OFF '
    '-DCOMPILE_INTONATIONS=OFF -DCMAKE_BUILD_TYPE=Release '
    '-DCMAKE_INSTALL_PREFIX=_dynamic .'
)


def _run(args: list[str], cwd: Path | None = None) -> None:
    subprocess.run(args, cwd=cwd, check=True, capture_output=True)


def _git_archive(url: str, commit: str, dest: Path, name: str,
                 subdir: str | None = None) -> None:
    """Clone at an exact commit and archive it. Asserts the SHA actually landed —
    a silent fallback to a branch tip would make the 'source' not correspond.

    `subdir` archives only that subtree. Used for sanoTTS, whose repository also
    holds research tooling, a browser demo and MCU ports that we neither build
    nor distribute; `pypkg/` alone is the complete source of the wheel we ship,
    so including the rest would add ~145 MB to every release while making the
    archive LESS precise about what corresponds to the binary.
    """
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp) / name
        print(f'  cloning {url} @ {commit[:12]}', file=sys.stderr)
        _run(['git', 'clone', '--quiet', url, str(work)])
        _run(['git', 'checkout', '--quiet', commit], cwd=work)
        head = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=work,
                              capture_output=True, text=True, check=True).stdout.strip()
        if head != commit:
            raise SystemExit(f'FATAL: {name} HEAD is {head}, expected {commit}')
        tree = f'HEAD:{subdir}' if subdir else 'HEAD'
        _run(['git', 'archive', '--format=tar', f'--prefix={name}/',
              '-o', str(dest / f'{name}.tar'), tree], cwd=work)
        # Recompress so the payload stays one file per component.
        tar_path = dest / f'{name}.tar'
        with tarfile.open(tar_path) as src, \
             tarfile.open(dest / f'{name}.tar.gz', 'w:gz') as out:
            for member in src.getmembers():
                out.addfile(member, src.extractfile(member) if member.isfile() else None)
        tar_path.unlink()


def _fetch_sdist(package: str, version: str, dest: Path) -> None:
    import json
    url = f'https://pypi.org/pypi/{package}/{version}/json'
    with urllib.request.urlopen(url, timeout=60) as resp:
        meta = json.load(resp)
    sdists = [u for u in meta['urls'] if u['packagetype'] == 'sdist']
    if not sdists:
        raise SystemExit(
            f'FATAL: {package} {version} publishes no sdist on PyPI. If its '
            f'source is needed for GPL compliance, fetch it from git instead '
            f'(see ESPEAKNG_LOADER_COMMIT for the pattern).')
    entry = sdists[0]
    print(f"  fetching {entry['filename']}", file=sys.stderr)
    with urllib.request.urlopen(entry['url'], timeout=300) as resp:
        (dest / entry['filename']).write_bytes(resp.read())


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--out', type=Path, required=True)
    args = ap.parse_args(argv)

    with tempfile.TemporaryDirectory() as tmp:
        staging = Path(tmp) / 'corresponding-source'
        staging.mkdir(parents=True)

        print('Assembling Corresponding Source...', file=sys.stderr)
        _git_archive('https://github.com/espeak-ng/espeak-ng',
                     ESPEAK_NG_COMMIT, staging, f'espeak-ng-{ESPEAK_NG_VERSION}')
        _fetch_sdist('phonemizer-fork', PHONEMIZER_FORK_VERSION, staging)
        _git_archive('https://github.com/thewh1teagle/espeakng-loader',
                     ESPEAKNG_LOADER_COMMIT, staging,
                     f'espeakng-loader-{ESPEAKNG_LOADER_VERSION}')
        _git_archive('https://github.com/Ampixa/sanoTTS',
                     SANOTTS_COMMIT, staging, f'sanotts-{SANOTTS_COMMIT[:12]}',
                     subdir='pypkg')

        build = staging / 'build'
        build.mkdir()
        for name in ('pyinstaller.spec', 'pyproject.toml', 'manifest.json'):
            src = REPO_ROOT / name
            if src.is_file():
                shutil.copy2(src, build / name)
        for name in ('requirements.lock', '.github/workflows/release.yml'):
            src = REPO_ROOT / name
            if src.is_file():
                shutil.copy2(src, build / Path(name).name)
        tools_dest = build / 'tools'
        tools_dest.mkdir()
        for script in (REPO_ROOT / 'tools').glob('*.py'):
            shutil.copy2(script, tools_dest / script.name)

        (staging / 'README.md').write_text(f"""# Corresponding Source — Subtitld sanoTTS add-on

This archive is the Complete Corresponding Source for the GPL-licensed parts of
the `sanotts-addon` binaries published on the same GitHub release, provided
under GPL-3.0 section 6(d).

## Contents

| Component | Version / revision | Licence |
|---|---|---|
| espeak-ng | {ESPEAK_NG_COMMIT} (tag {ESPEAK_NG_VERSION}) | GPL-3.0-or-later |
| phonemizer-fork | {PHONEMIZER_FORK_VERSION} (PyPI sdist) | GPL-3.0-or-later |
| espeakng-loader | {ESPEAKNG_LOADER_COMMIT} (v{ESPEAKNG_LOADER_VERSION}) | MIT shim over GPL binaries |
| sanoTTS | {SANOTTS_COMMIT} `pypkg/` (branch `master`) | MIT |
| build/ | our spec, manifest, pinned requirements and CI workflow | GPL-3.0-or-later |

## Rebuilding

espeakng-loader is included from git rather than PyPI because it publishes no
sdist, and its `build.sh` / `hatch_build.py` are the scripts that control
compilation of the libespeak-ng binary shipped in the add-on.

libespeak-ng, as redistributed inside the binaries, is built by
espeakng-loader with:

    {ESPEAK_CMAKE_FLAGS}

The add-on bundle itself is produced by `build/release.yml`, which installs
`build/requirements.lock` (hash-pinned) plus the vendored sanoTTS wheel, then
runs `pyinstaller build/pyinstaller.spec`.

Only sanoTTS's `pypkg/` subtree is included: that is the complete source of
the wheel frozen into the add-on. The rest of its repository (research
tooling, the browser/WASM demo, MCU ports) is neither built nor distributed
here.

Note that sanoTTS 0.7.0 is not on PyPI — PyPI's newest is 0.5.0, with 9 voices
in 3 languages instead of 28 in 14. The wheel is built from the commit above.

## Voice weights

Voice packs are NOT part of this source archive and are not redistributed in
the binaries either. They download on first use from the sanoTTS project's own
releases into the user's cache directory.
""", encoding='utf-8')

        args.out.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(args.out, 'w:gz') as tar:
            tar.add(staging, arcname='corresponding-source')

    size_mb = args.out.stat().st_size / (1024 * 1024)
    print(f'wrote {args.out} ({size_mb:.1f} MB)', file=sys.stderr)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
