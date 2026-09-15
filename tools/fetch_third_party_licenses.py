#!/usr/bin/env python3
"""Assemble THIRD_PARTY_LICENSES/ for the distributed archive.

Copyright (C) 2026 Subtitld contributors
SPDX-License-Identifier: GPL-3.0-or-later

We freeze sanoTTS (MIT), phonemizer-fork (GPL-3.0+) and libespeak-ng (GPL-3.0+)
into a single executable image and convey them as one archive, so GPL §5(c)
governs the whole thing and §4/§5 require the licence notices to travel with it.

This is a BUILD-FAILING step, not a best-effort one. Two specific holes make
that necessary:

  * `espeakng-loader` ships NO licence text at all — its dist-info contains
    only INSTALLER/METADATA/RECORD/WHEEL, with no License field and no
    classifier, while the wheel redistributes libespeak-ng plus ~20 MB of
    GPL-3.0 espeak data. A frozen bundle therefore carries zero espeak licence
    text unless we inject it. Upstream failing its notice duty does not excuse
    ours.
  * PyInstaller discards `.dist-info` directories, so even licences that ARE
    present in site-packages do not survive the freeze.

Run before packing the archive:

    python tools/fetch_third_party_licenses.py --out release-staging/THIRD_PARTY_LICENSES
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path

# espeakng-loader 0.2.4 pins espeak-ng at this submodule commit, which is
# upstream tag 1.52.0. Verified against the CI path compiled into the shipped
# binary. If the loader ever bumps it, `verify_espeak_provenance` in CI fails
# and the corresponding-source tarball must be regenerated.
ESPEAK_NG_COMMIT = '4870adfa25b1a32b4361592f1be8a40337c58d6c'
ESPEAK_NG_VERSION = '1.52.0'
_ESPEAK_RAW = f'https://raw.githubusercontent.com/espeak-ng/espeak-ng/{ESPEAK_NG_COMMIT}'

# sanoTTS's default branch is `master`; `main` 404s.
SANOTTS_COMMIT = 'd2fffbd0890af9ff7bb021f2ccda3b3f2560028a'
_SANOTTS_RAW = f'https://raw.githubusercontent.com/Ampixa/sanoTTS/{SANOTTS_COMMIT}'

# Files we fetch from upstream because the installed artifacts do not carry them.
_FETCH = {
    f'espeak-ng-{ESPEAK_NG_VERSION}': [
        ('COPYING', f'{_ESPEAK_RAW}/COPYING'),
        ('COPYING.BSD2', f'{_ESPEAK_RAW}/COPYING.BSD2'),
        ('COPYING.APACHE', f'{_ESPEAK_RAW}/COPYING.APACHE'),
        ('COPYING.UCD', f'{_ESPEAK_RAW}/COPYING.UCD'),
    ],
    'sanotts-0.7.0': [
        ('LICENSE.MIT', f'{_SANOTTS_RAW}/LICENSE.MIT'),
    ],
}

# Without these the archive is non-compliant on the day it is published.
_REQUIRED = [
    f'espeak-ng-{ESPEAK_NG_VERSION}/COPYING',
    'sanotts-0.7.0/LICENSE.MIT',
]

_SOURCE_NOTES = {
    f'espeak-ng-{ESPEAK_NG_VERSION}': f"""espeak-ng {ESPEAK_NG_VERSION}
Licence: GPL-3.0-or-later (see COPYING)
Upstream: https://github.com/espeak-ng/espeak-ng
Commit:   {ESPEAK_NG_COMMIT}

Redistributed here as libespeak-ng (shared library) plus espeak-ng-data,
by way of the `espeakng-loader` PyPI wheel, which ships no licence text of
its own. Used to phonemize 10 of this add-on's 14 languages; English,
Chinese, Vietnamese and Indonesian use pure-Python front ends instead.

Corresponding Source for this binary is attached to the same GitHub release
as this archive, as `*-corresponding-source.tar.gz`.
""",
    'sanotts-0.7.0': f"""sanoTTS 0.7.0
Licence: MIT for the Python package (see LICENSE.MIT); bundled grapheme-to-
phoneme data is Apache-2.0 (misaki) and MIT (indo-g2p) — see NOTICE.md.
Upstream: https://github.com/Ampixa/sanoTTS
Commit:   {SANOTTS_COMMIT} (branch `master`)

Not published to PyPI at this version: PyPI's newest is 0.5.0, which has 9
voices in 3 languages. This add-on vendors a wheel built from the commit
above to reach 28 voices in 14 languages.

Voice weight packs are NOT redistributed here. They download on first use
from the upstream project's releases and are GPL-3.0 per its model card.
""",
    'phonemizer-fork-3.3.2': """phonemizer-fork 3.3.2
Licence: GPL-3.0-or-later (see LICENSE)
Upstream: https://github.com/bootphon/phonemizer (fork)

This is the component that makes the whole archive GPL-3.0-or-later.
""",
    'espeakng-loader-0.2.4': """espeakng-loader 0.2.4
Licence: MIT for the ~1.5 KB Python shim ONLY (see LICENSE.MIT).

IMPORTANT: version 0.2.4's wheel shipped NO licence file and no License
metadata field, despite redistributing GPL-3.0 libespeak-ng binaries and
data. Upstream added an MIT LICENSE to its repository afterwards, but that
covers only the loader shim — the espeak-ng library and data it wraps remain
GPL-3.0-or-later. See ../espeak-ng-*/ for those terms.
""",
}


def _fetch(url: str, timeout: float = 60.0) -> bytes:
    req = urllib.request.Request(url, headers={'User-Agent': 'subtitld-addon-sanotts'})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _harvest_installed(out: Path) -> list[str]:
    """Copy licence texts out of installed dist-info, before PyInstaller eats them."""
    collected: list[str] = []
    try:
        from importlib.metadata import distributions
    except ImportError:
        return collected

    for dist in distributions():
        try:
            name = dist.metadata['Name']
            version = dist.version
        except Exception:
            continue
        if not name:
            continue
        files = list(dist.files or [])
        texts = [f for f in files
                 if 'licenses' in str(f).lower() or
                 Path(str(f)).name.upper().startswith(('LICENSE', 'COPYING', 'NOTICE'))]
        if not texts:
            continue
        target = out / f'{name}-{version}'
        target.mkdir(parents=True, exist_ok=True)
        for rel in texts:
            try:
                data = (dist.locate_file(rel)).read_bytes()
            except Exception:
                continue
            (target / Path(str(rel)).name).write_bytes(data)
            collected.append(f'{name}-{version}/{Path(str(rel)).name}')
    return collected


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--out', type=Path, required=True)
    ap.add_argument('--offline', action='store_true',
                    help='skip network fetches (local dev only; fails the required check)')
    args = ap.parse_args(argv)

    out: Path = args.out
    out.mkdir(parents=True, exist_ok=True)

    harvested = _harvest_installed(out)
    print(f'harvested {len(harvested)} licence file(s) from installed packages',
          file=sys.stderr)

    if not args.offline:
        for component, items in _FETCH.items():
            target = out / component
            target.mkdir(parents=True, exist_ok=True)
            for filename, url in items:
                try:
                    (target / filename).write_bytes(_fetch(url))
                    print(f'  fetched {component}/{filename}', file=sys.stderr)
                except Exception as exc:
                    print(f'  FAILED {component}/{filename}: {exc}', file=sys.stderr)

    for component, note in _SOURCE_NOTES.items():
        target = out / component
        target.mkdir(parents=True, exist_ok=True)
        (target / 'SOURCE.txt').write_text(note, encoding='utf-8')

    index = [
        '# Third-party licences',
        '',
        'This add-on is distributed under the GNU General Public License v3.0 or later.',
        'The archive contains the components below; each directory holds that',
        "component's licence text and a SOURCE.txt naming its exact upstream revision.",
        '',
        '## Where to get the source',
        '',
        'Complete Corresponding Source for the GPL-licensed components in this',
        'archive is published, at no charge, as a `*-corresponding-source.tar.gz`',
        'asset attached to the SAME GitHub release you downloaded this archive from:',
        '',
        '    https://github.com/Subtitld/addon-sanotts/releases',
        '',
        'That tarball contains espeak-ng, phonemizer-fork and sanoTTS at the exact',
        'revisions used here, plus the build scripts and the pinned requirements.',
        '',
        '## Components',
        '',
    ]
    for component in sorted(p.name for p in out.iterdir() if p.is_dir()):
        files = sorted(f.name for f in (out / component).iterdir() if f.is_file())
        index.append(f'- **{component}** — {", ".join(files)}')
    index.append('')
    (out / 'README.md').write_text('\n'.join(index), encoding='utf-8')

    missing = [r for r in _REQUIRED if not (out / r).is_file()]
    if missing:
        print('\nFATAL: required licence files missing from the archive:',
              file=sys.stderr)
        for m in missing:
            print(f'  {m}', file=sys.stderr)
        print('Publishing without these would violate GPL sections 4 and 5.',
              file=sys.stderr)
        return 1

    print(f'\nTHIRD_PARTY_LICENSES assembled at {out}', file=sys.stderr)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
