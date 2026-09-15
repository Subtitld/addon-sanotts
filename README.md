# sanoTTS add-on for Subtitld

Ultra-light offline **text-to-speech** for [Subtitld](https://github.com/Subtitld/subtitld),
powered by [sanoTTS](https://github.com/Ampixa/sanoTTS) — neural voices of
**294k to 2.3M parameters** that run on CPU with pure numpy.

- Serves the `tts.synthesize` task over Subtitld's add-on protocol.
- **28 voices across 14 languages.**
- **No torch, no onnxruntime.** Inference is numpy.
- Voices download on first use at **0.3–9 MB each**; after that it is fully offline.

## Languages

Arabic, Chinese, Czech, English (US), French, German, Indonesian, Italian,
Portuguese (BR), Romanian, Russian, Spanish, Turkish, Vietnamese.

English has six voices to choose from, including `heart` (the most natural) and
`heart-nano` — a complete voice in **294k parameters / 356 KB**. Czech, German,
Spanish, Italian, Portuguese, Romanian, Russian and Turkish each offer a
standard and a `-tiny` compact voice.

> [!NOTE]
> sanoTTS's website advertises more languages than this. Nepali and Hindi exist
> only in its browser/WASM demo — they are absent from the Python package's
> voice registry and cannot be reached from it. 28 voices / 14 languages is the
> real ceiling of the Python build.

## Licence — please read

> [!IMPORTANT]
> **This add-on is GPL-3.0-or-later**, unlike most Subtitld add-ons.
>
> Ten of the fourteen languages phonemize through **espeak-ng** (GPL-3.0), which
> is frozen into the distributed bundle. That makes the whole archive a GPL
> combined work. English, Chinese, Vietnamese and Indonesian use pure-Python
> front ends and never touch espeak, but they ship in the same archive.
>
> Complete Corresponding Source is attached to every release as
> `*-corresponding-source.tar.gz`, per GPL-3.0 §6(d). Each archive also carries
> a `THIRD_PARTY_LICENSES/` directory with full licence texts and exact upstream
> revisions.
>
> Subtitld itself is already GPL-3.0, so installing this changes nothing for the
> host application. **But this add-on must never be pre-bundled into a Subtitld
> installer, MSIX, flatpak or snap** — doing so would make Subtitld a
> distributor of GPL binaries and inherit the §6(d) duty. It is designed to be
> downloaded by the user, at the user's request, at runtime.

Voice weight packs are **not** redistributed here; they download from the
upstream project and are GPL-3.0 per its model card.

## Requirements

No GPU. No system packages — espeak-ng is bundled, so there is nothing to
`apt-get`. Roughly 260 MB of disk for the add-on, plus a few MB per voice you
actually use.

## Usage

Install from Subtitld's **Add-ons** dialog, then pick a sanoTTS voice as the
dubbing engine for a speaker. The first synthesis with a given voice downloads
its pack (a few seconds); every one after that is local and sub-second.

## Options

| Option | Default | Notes |
|--------|---------|-------|
| `speed` | `1.0×` | Stretches phoneme durations at synthesis time, which sounds better than resampling afterwards. |
| `threads` | `2` | CPU threads for numpy/OpenBLAS. The default keeps synthesis from saturating every core while you edit. |
| `voice_source` | Automatic | Pin voice downloads to Hugging Face or GitHub if one is blocked on your network. |
| `voice_dir` | — | Point at an extracted voice pack to run with no network access at all. |

## Platform support

Linux and macOS. **Windows is deliberately not shipped yet**: sanoTTS builds its
espeak data directory with symlinks, which Windows refuses without Developer
Mode, and espeak-ng then terminates via a C `exit()` with no Python traceback —
the add-on would simply go silent mid-request. This add-on already replaces that
routine with real file copies, but the fix has not been exercised on a real
Windows machine, and shipping an untested build of a failure mode that
*presents as a hang* is not worth it. Adding Windows means adding it to the CI
matrix and to `manifest.json`, then watching the full synthesis suite pass.

## Development

```bash
pip install -e '.[dev]' --no-deps
pip install numpy vendor/wheels/sanotts-*.whl phonemizer-fork espeakng-loader
pytest -q                                  # offline suite
SANOTTS_TEST_SYNTHESIS=1 pytest -q         # opt-in: downloads voice packs
```

`tools/regen_voices.py` regenerates the manifest's voice list from sanoTTS's own
registry — never hand-edit it. `pytest` asserts the two stay in sync.

Build the bundle:

```bash
pip install -e '.[build]'
pyinstaller pyinstaller.spec --noconfirm
```

`pyinstaller.spec` is heavily commented, and worth reading before changing:
nearly every directive in it prevents a failure that appears at *first
synthesis* rather than at build time, and several break only the non-English
voices — so an English-only smoke test will happily pass a broken build.

## Known limitations

- **No pitch control**, and no streaming. sanoTTS exposes neither.
- **Long lines on `heart`/`heart-nano`.** Nano voices raise past roughly 200
  phoneme tokens rather than truncating, so the add-on splits long cues on
  sentence boundaries and concatenates. Joins can be faintly audible. The other
  26 voices have no such cap.
- **Text normalization is upstream's.** Numbers, dates and abbreviations are
  handled by sanoTTS; this add-on does not pre-normalize them.

## Licence

GPL-3.0-or-later. See [LICENSE](LICENSE), and `THIRD_PARTY_LICENSES/` inside
any release archive.
