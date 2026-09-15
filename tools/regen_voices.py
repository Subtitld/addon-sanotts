#!/usr/bin/env python3
"""Regenerate `manifest.json`'s `voices` and `languages` from sanoTTS's own registry.

The registry (`sanotts/tables/voices.json`) is the only authoritative list of
what the Python package can actually speak. Hand-maintaining a parallel copy in
the manifest guarantees drift — the upstream README already disagrees with its
own registry about both the voice count and the language count, which is
exactly the mistake this script exists to avoid.

Run it against an installed sanotts (or a source checkout) and commit the
result:

    python tools/regen_voices.py                       # uses the installed package
    python tools/regen_voices.py --registry path/to/voices.json
    python tools/regen_voices.py --check               # CI: fail if stale

The display name is what the user picks from in Subtitld's dubbing combobox.
That combobox does no language filtering — every voice from every installed
engine lands in one flat list — so the language has to be IN the label or the
list is unusable at 28 entries.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
MANIFEST = REPO_ROOT / 'manifest.json'

# Registry language tags are POSIX-ish (`en_US`, `pt_BR`). Subtitld matches on
# BCP-47-style lowercase tags, and the host sends only the base subtag ('en'),
# so we emit the full tag and let the host's own matching narrow it.
_LANG_DISPLAY = {
    'ar_JO': 'Arabic',
    'cs_CZ': 'Czech',
    'de_DE': 'German',
    'en_US': 'English (US)',
    'es_ES': 'Spanish',
    'fr_FR': 'French',
    'id_ID': 'Indonesian',
    'it_IT': 'Italian',
    'pt_BR': 'Portuguese (BR)',
    'ro_RO': 'Romanian',
    'ru_RU': 'Russian',
    'tr_TR': 'Turkish',
    'vi_VN': 'Vietnamese',
    'zh_CN': 'Chinese',
}

# Voices whose grapheme-to-phoneme path is pure Python. Everything else routes
# through espeak-ng, which is why this add-on is GPL-3.0 (see README). Derived
# from `sanotts.piper_g2p.module_for`, which has espeak-free front ends for
# exactly English, Indonesian, Vietnamese and Chinese-pinyin.
_ESPEAK_FREE_LANGS = frozenset({'en_US', 'id_ID', 'vi_VN', 'zh_CN'})

# Hand-written, because a registry id alone ("hfc", "amy-1p1m") tells a user
# nothing about how the voice sounds or what it costs.
_VOICE_NOTES = {
    'amy':        'balanced',
    'amy-1p1m':   'smallest',
    'amy-1p8m':   'highest quality',
    'hfc':        'alternative timbre',
    'kristin':    'alternative timbre',
    'heart':      'most natural',
    'heart-nano': 'fastest, 294k params',
}


def _pretty_voice(voice_id: str, lang: str) -> str:
    """Human label for the dubbing combobox: `Name (Language, note)`."""
    base = voice_id.replace('-tiny', '').replace('-', ' ')
    name = base.title() if base.isalpha() or ' ' in base else voice_id
    lang_name = _LANG_DISPLAY.get(lang, lang)

    bits = [lang_name]
    if voice_id.endswith('-tiny'):
        bits.append('compact')
    note = _VOICE_NOTES.get(voice_id)
    if note:
        bits.append(note)

    # Non-English voices are one-per-language with ids that ARE the language
    # code ("de", "fr"), so repeating the name adds nothing.
    if name.lower() in (lang.split('_')[0].lower(), lang_name.lower()):
        return f'{lang_name}' + (f' ({", ".join(bits[1:])})' if bits[1:] else '')
    return f'{name} ({", ".join(bits)})'


def load_registry(explicit: Path | None) -> dict:
    if explicit:
        return json.loads(explicit.read_text(encoding='utf-8'))
    try:
        import sanotts  # noqa: F401
    except ImportError:
        sys.stderr.write(
            'sanotts is not installed and --registry was not given.\n'
            'Install it (see pyproject) or pass --registry path/to/voices.json\n'
        )
        raise SystemExit(2)
    path = Path(sanotts.__file__).parent / 'tables' / 'voices.json'
    return json.loads(path.read_text(encoding='utf-8'))


def build_voices(registry: dict) -> tuple[list[dict], list[str]]:
    entries = registry.get('voices') or {}
    voices: list[dict] = []
    for voice_id, meta in sorted(entries.items()):
        lang = meta.get('language') or ''
        voices.append({
            # The id goes on the wire verbatim and is persisted into project
            # files forever — never prefix or rewrite it.
            'id': voice_id,
            'language': lang.lower().replace('_', '-'),
            'display_name': _pretty_voice(voice_id, lang),
            # Per-voice, and genuinely varies (22050 piperlite / 24000 nano).
            # Informational only: the add-on reads the real rate off each
            # SynthesisResult rather than trusting this.
            'sample_rate': meta.get('sample_rate'),
            'espeak_free': lang in _ESPEAK_FREE_LANGS,
        })
    languages = sorted({v['language'] for v in voices})
    return voices, languages


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--registry', type=Path, default=None)
    ap.add_argument('--check', action='store_true',
                    help='exit 1 if manifest.json would change (CI guard)')
    args = ap.parse_args(argv)

    voices, languages = build_voices(load_registry(args.registry))
    manifest = json.loads(MANIFEST.read_text(encoding='utf-8'))
    updated = dict(manifest)
    updated['voices'] = voices
    updated['languages'] = languages
    serialized = json.dumps(updated, indent=2, ensure_ascii=False) + '\n'

    if args.check:
        if MANIFEST.read_text(encoding='utf-8') == serialized:
            sys.stderr.write(f'manifest voices up to date ({len(voices)} voices, '
                             f'{len(languages)} languages)\n')
            return 0
        sys.stderr.write('manifest.json is stale — run tools/regen_voices.py\n')
        return 1

    MANIFEST.write_text(serialized, encoding='utf-8')
    sys.stderr.write(f'wrote {len(voices)} voices across {len(languages)} languages\n')
    espeak_free = sum(1 for v in voices if v['espeak_free'])
    sys.stderr.write(f'  {espeak_free} espeak-free, {len(voices) - espeak_free} via espeak-ng (GPL)\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
