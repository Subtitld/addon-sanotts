"""sanoTTS add-on for Subtitld — JSON-line protocol entry-point.

Copyright (C) 2026 Subtitld contributors
SPDX-License-Identifier: GPL-3.0-or-later

This program is free software: you can redistribute it and/or modify it under
the terms of the GNU General Public License as published by the Free Software
Foundation, either version 3 of the License, or (at your option) any later
version. It is distributed WITHOUT ANY WARRANTY; see the GNU General Public
License for more details. You should have received a copy of the GPL along
with this program; if not, see <https://www.gnu.org/licenses/>.

Wire format
-----------
One JSON object per line on stdin/stdout. Stderr is free-form logging, which
the host prefixes and surfaces — it is the ONLY channel a user can see while a
long first-run voice download is in flight, so the download logs there loudly.

What this add-on is
-------------------
A wrapper around sanoTTS: 28 voices across 14 languages at 294k-2.3M
parameters, pure-numpy inference with no torch and no onnxruntime. Serves
`tts.synthesize`.

Ten of the fourteen languages phonemize through espeak-ng (GPL-3.0), which is
why this whole add-on is GPL-3.0-or-later. English, Chinese, Vietnamese and
Indonesian have pure-Python front ends and never touch it.

Three upstream landmines, all handled here
------------------------------------------
1. **Windows cannot build the espeak data directory.** sanoTTS assembles it
   with symlinks; Windows refuses those without Developer Mode, sanoTTS
   swallows the OSError, and espeak-ng then calls C `exit()` — no exception,
   no traceback, the protocol simply goes dead mid-request. `_patch_espeak_data_dir`
   replaces that function with a real-copy implementation.

2. **espeak-ng's data path is capped at 159 bytes.** At 160 it discards the
   path, fails to find `phontab`, and `exit()`s the same silent way. The same
   patch relocates the data into a short directory, and `_espeak_path_guard`
   fails loudly with a real error frame if we somehow still exceed it.

3. **`sanotts.__version__` lies** — it reports "0.5.0" at package version
   0.7.0. Version comes from `importlib.metadata` instead.

A fourth, smaller one: upstream's `FrontendError` tells users to run
`pip install sanotts[espeak]`, which installs nothing at all (the extra is a
declared no-op). `_humanise_sanotts_error` rewrites that before it reaches the
Subtitld UI.

Threading
---------
The host serialises TTS requests, but each runs on a daemon thread so the
frame loop stays responsive. `Synthesizer` instances are cached per voice for
the process lifetime — the module-level `sanotts.synthesize()` helper reloads
the voice pack on EVERY call (4.5 s), which "generate all speeches" would pay
hundreds of times over.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sys
import tempfile
import threading
import traceback
import wave
from pathlib import Path

# numpy spawns one OpenBLAS thread per core and a single short synthesis was
# measured burning 10 s of CPU across every core — antisocial beside a running
# Qt editor. This MUST happen before numpy is first imported anywhere, hence
# module scope, above the lazy sanotts import.
_THREADS = (os.environ.get('SANOTTS_THREADS') or '2').strip() or '2'
for _var in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS',
             'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
    os.environ.setdefault(_var, _THREADS)

ADDON_ID = 'sanotts'
PROTOCOL_VERSION = 1

ERR_BAD_PARAMS = 'bad_params'
ERR_UNSUPPORTED_VOICE = 'unsupported_voice'
ERR_MODEL_MISSING = 'model_missing'
ERR_NETWORK_UNAVAILABLE = 'network_unavailable'
ERR_DISK_FULL = 'disk_full'
ERR_CANCELLED = 'cancelled'
ERR_INTERNAL = 'internal'

# espeak-ng stores its data path in a fixed 160-byte buffer and truncates
# silently. Bisected twice, independently: 159 bytes works, 160 does not.
_ESPEAK_PATH_MAX = 159

# Nano voices raise rather than truncate past this many phoneme tokens; the
# character figure is the conservative equivalent measured on `heart-nano`
# (180 chars fine, 225 over). Piperlite voices are uncapped.
_NANO_SAFE_CHARS = 170

log = logging.getLogger('sanotts_addon')

_stdout_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Protocol frames
# ---------------------------------------------------------------------------
def _emit(frame: dict) -> None:
    data = (json.dumps(frame, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')
    with _stdout_lock:
        try:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()
        except (BrokenPipeError, OSError):
            pass  # host went away; the frame loop exits on the next empty read


def _emit_progress(req_id: str, value: float, message: str = '') -> None:
    _emit({'id': req_id, 'type': 'progress',
           'value': max(0.0, min(1.0, value)), 'message': message})


def _emit_result(req_id: str, data: dict) -> None:
    _emit({'id': req_id, 'type': 'result', 'data': data})


def _emit_error(req_id: str, code: str, message: str, retryable: bool = False) -> None:
    _emit({'id': req_id, 'type': 'error', 'code': code,
           'message': message, 'retryable': retryable})


# ---------------------------------------------------------------------------
# Paths and version
# ---------------------------------------------------------------------------
def _addon_root() -> Path:
    """Directory holding manifest.json, frozen or from source."""
    if getattr(sys, 'frozen', False):
        # PyInstaller --onedir: <root>/bin/<exe>, manifest at <root>/
        return Path(sys.executable).resolve().parent.parent
    return Path(__file__).resolve().parent.parent


def _read_manifest() -> dict:
    try:
        return json.loads((_addon_root() / 'manifest.json').read_text(encoding='utf-8'))
    except Exception:
        return {}


_MANIFEST = _read_manifest()
ADDON_VERSION = str(_MANIFEST.get('version') or '0.0.0')


def _sanotts_version() -> str:
    """Real installed version. NEVER `sanotts.__version__` — it is hardcoded
    to "0.5.0" upstream even in the 0.7.0 package."""
    try:
        from importlib.metadata import version
        return version('sanotts')
    except Exception:
        return 'unknown'


def _cache_dir() -> Path | None:
    raw = (os.environ.get('SANOTTS_CACHE_DIR') or '').strip()
    return Path(raw).expanduser() if raw else None


# ---------------------------------------------------------------------------
# espeak-ng data directory: the Windows + long-path fix
# ---------------------------------------------------------------------------
_espeak_patch_lock = threading.Lock()
_espeak_data_dir: Path | None = None
_espeak_patched = False


def _build_espeak_data_dir() -> Path | None:
    """Assemble espeak's data directory by COPYING, in a short-path location.

    Upstream builds this with symlinks. Windows refuses to create those without
    Developer Mode or admin, upstream catches the OSError and returns None, and
    espeak-ng then dies via C `exit()` with no Python exception at all — the
    add-on's stdio just stops mid-request. Copying costs ~20 MB of temp space
    once per process and works identically everywhere.

    The destination is deliberately short: espeak truncates any data path at
    160 bytes and then fails to find `phontab`, the same silent way. A temp dir
    keeps us far under the cap regardless of how deep the user installed the
    add-on or how long their username is.
    """
    try:
        import espeakng_loader
    except ImportError:
        return None
    try:
        src = Path(espeakng_loader.get_data_path())
    except Exception:
        log.exception('espeakng_loader could not report its data path')
        return None
    if not src.is_dir():
        log.warning('espeak data path does not exist: %s', src)
        return None

    # mkdtemp under the system temp root, which is short on every platform
    # (/tmp, C:\Users\<u>\AppData\Local\Temp, /var/folders/...).
    dest_root = Path(tempfile.mkdtemp(prefix='sanotts-'))
    dest = dest_root / 'espeak-ng-data'
    try:
        shutil.copytree(src, dest)
    except OSError:
        log.exception('could not stage espeak data into %s', dest)
        shutil.rmtree(dest_root, ignore_errors=True)
        return None
    log.info('espeak data staged at %s (%d bytes of path budget used)',
             dest, len(str(dest).encode('utf-8')))
    return dest


def _patch_espeak_data_dir() -> None:
    """Install `_build_espeak_data_dir` over sanoTTS's symlink version.

    Monkeypatching rather than vendoring: it is one function, upstream may fix
    it, and a vendored copy of their frontend would rot silently. If the symbol
    ever disappears we log and continue — English/zh/vi/id never touch espeak,
    so a failed patch must not take the whole add-on down.
    """
    global _espeak_data_dir, _espeak_patched
    with _espeak_patch_lock:
        if _espeak_patched:
            return
        _espeak_patched = True
        try:
            from sanotts import frontend
        except Exception:
            log.warning('could not import sanotts.frontend to patch espeak staging')
            return
        if not hasattr(frontend, '_espeak_compat_data_dir'):
            log.warning('sanotts.frontend._espeak_compat_data_dir is gone; '
                        'upstream may have fixed this. Leaving it alone.')
            return

        _espeak_data_dir = _build_espeak_data_dir()
        if _espeak_data_dir is None:
            log.warning('espeak data staging failed; non-English voices may not work')
            return
        staged = _espeak_data_dir
        frontend._espeak_compat_data_dir = lambda *a, **kw: staged
        log.info('patched sanotts espeak data staging (copy, not symlink)')


def _espeak_path_guard() -> str | None:
    """Return an error message if the staged espeak path would be truncated."""
    if _espeak_data_dir is None:
        return None
    n = len(str(_espeak_data_dir).encode('utf-8'))
    if n > _ESPEAK_PATH_MAX:
        return (f'The espeak-ng data path is {n} bytes, over the {_ESPEAK_PATH_MAX}-byte '
                f'limit espeak enforces. Set SANOTTS_ESPEAK_DIR (or TMPDIR) to a shorter '
                f'path. Path was: {_espeak_data_dir}')
    return None


# ---------------------------------------------------------------------------
# Voices
# ---------------------------------------------------------------------------
def _manifest_voices() -> dict[str, dict]:
    return {v['id']: v for v in (_MANIFEST.get('voices') or []) if v.get('id')}


_VOICES = _manifest_voices()


def _needs_espeak(voice_id: str) -> bool:
    entry = _VOICES.get(voice_id)
    # Unknown voice: assume it might, so the patch runs rather than failing late.
    return not entry or not entry.get('espeak_free', False)


# ---------------------------------------------------------------------------
# Synthesizer cache
# ---------------------------------------------------------------------------
_synth_lock = threading.Lock()
_synths: dict[str, object] = {}
_voice_locks: dict[str, threading.Lock] = {}


def _voice_lock(voice_id: str) -> threading.Lock:
    with _synth_lock:
        return _voice_locks.setdefault(voice_id, threading.Lock())


def _get_synth(voice_id: str, req_id: str):
    """Build (or reuse) a resident Synthesizer for `voice_id`.

    Double-checked locking with a PER-VOICE lock: the first use of a voice
    downloads its pack, and two requests for the same new voice must not race
    into the same half-written cache directory.
    """
    with _synth_lock:
        existing = _synths.get(voice_id)
    if existing is not None:
        return existing

    with _voice_lock(voice_id):
        with _synth_lock:
            existing = _synths.get(voice_id)
        if existing is not None:
            return existing

        if _needs_espeak(voice_id):
            _patch_espeak_data_dir()
            guard = _espeak_path_guard()
            if guard:
                raise RuntimeError(guard)

        import sanotts  # lazy: keeps `hello` inside startup_timeout_sec
        _emit_progress(req_id, 0.15, f'Loading voice {voice_id} (first use downloads it)')
        log.info('building Synthesizer for %r', voice_id)
        kwargs = {}
        cache = _cache_dir()
        if cache is not None:
            kwargs['cache_dir'] = str(cache)
        voice_dir = (os.environ.get('SANOTTS_VOICE_DIR') or '').strip()
        if voice_dir:
            kwargs['voice_dir'] = voice_dir
        # sanoTTS reads SANOTTS_VOICE_SOURCE itself (it is the only os.environ
        # read in the whole package), so the host's config plumbing already
        # delivers it. Log it rather than leave the wiring invisible — a config
        # field nothing visibly consumes is how dead Configure dialogs happen.
        source = (os.environ.get('SANOTTS_VOICE_SOURCE') or '').strip()
        if source:
            log.info('voice download source pinned to %r', source)

        synth = sanotts.Synthesizer(voice=voice_id, **kwargs)
        with _synth_lock:
            _synths[voice_id] = synth
        return synth


# ---------------------------------------------------------------------------
# Audio
# ---------------------------------------------------------------------------
def _write_wav(path: Path, audio, sample_rate: int) -> float:
    """Write mono 16-bit PCM WAV with the stdlib, returning duration in seconds.

    Deliberately not soundfile: PyInstaller's `collect_submodules` returns an
    empty list for a package that is absent at build time, so a soundfile
    dependency turns into a ModuleNotFoundError at first synthesis inside the
    frozen bundle rather than a build failure. `wave` is always there.
    """
    import numpy as np

    arr = np.asarray(audio, dtype=np.float32).reshape(-1)
    pcm = (np.clip(arr, -1.0, 1.0) * 32767.0).astype('<i2')
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), 'wb') as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(int(sample_rate))
        wav.writeframes(pcm.tobytes())
    return len(pcm) / float(sample_rate or 1)


def _split_for_nano(text: str, limit: int = _NANO_SAFE_CHARS) -> list[str]:
    """Split text so each piece stays under a nano voice's token cap.

    Nano voices RAISE past ~200 phoneme tokens instead of truncating, so a long
    cue would simply fail. Split on sentence ends first, and only fall back to
    word boundaries for a single runaway sentence — breaking mid-sentence is
    audible, so we do it as late as possible.
    """
    text = ' '.join(text.split())
    if len(text) <= limit:
        return [text]

    out: list[str] = []
    current = ''
    # Keep the terminator attached to the sentence it ends.
    parts: list[str] = []
    buf = ''
    for ch in text:
        buf += ch
        if ch in '.!?…。！？':
            parts.append(buf.strip())
            buf = ''
    if buf.strip():
        parts.append(buf.strip())

    for part in parts:
        if len(part) > limit:
            if current:
                out.append(current)
                current = ''
            words, chunk = part.split(' '), ''
            for word in words:
                candidate = f'{chunk} {word}'.strip()
                if len(candidate) > limit and chunk:
                    out.append(chunk)
                    chunk = word
                else:
                    chunk = candidate
            if chunk:
                current = chunk
            continue
        candidate = f'{current} {part}'.strip()
        if len(candidate) > limit and current:
            out.append(current)
            current = part
        else:
            current = candidate
    if current:
        out.append(current)
    return [p for p in out if p]


# ---------------------------------------------------------------------------
# Error translation
# ---------------------------------------------------------------------------
def _humanise_sanotts_error(exc: Exception) -> tuple[str, str, bool]:
    """Map a sanoTTS/runtime exception to `(code, message, retryable)`.

    Upstream's own messages are actively misleading in two places, so they get
    rewritten here rather than shown to a Subtitld user:
      * `FrontendError` advises `pip install sanotts[espeak]`, which installs
        NOTHING — the extra is declared as an empty list upstream.
      * the espeak-init failure advises `apt-get install espeak-ng`, when the
        real cause is a file missing from our own bundle.
    """
    name = type(exc).__name__
    text = str(exc)

    if name == 'VoicePackError':
        if 'unknown voice' in text.lower():
            return (ERR_UNSUPPORTED_VOICE, text, False)
        # Download/extract failures land here too.
        return (ERR_MODEL_MISSING,
                f'Could not obtain the voice pack: {text}', True)

    if name == 'FrontendError':
        low = text.lower()
        if 'espeak' in low and ('required' in low or 'initialize' in low):
            # Deliberately do NOT forward upstream's text: it advises
            # `pip install sanotts[espeak]` (an extra declared as an empty
            # list, so it installs nothing) and `apt-get install espeak-ng`
            # (wrong — we bundle it; the real cause is a file missing from our
            # own bundle). Both send the user somewhere useless.
            return (ERR_INTERNAL,
                    'This voice needs the bundled espeak-ng phonemizer and it could '
                    'not be loaded. This is a packaging fault in the add-on, not '
                    'something to fix on your machine — please report it at '
                    'https://github.com/Subtitld/addon-sanotts/issues',
                    False)
        if 'maximum' in low or 'tokens' in low:
            return (ERR_BAD_PARAMS,
                    f'This line is too long for the selected voice. Split the '
                    f'subtitle into shorter cues. ({text})', False)
        return (ERR_INTERNAL, text, False)

    if isinstance(exc, OSError):
        import errno
        if getattr(exc, 'errno', None) == errno.ENOSPC:
            return (ERR_DISK_FULL, f'Out of disk space: {exc}', False)

    # Network: voice packs download over HTTPS on first use.
    import urllib.error
    if isinstance(exc, (urllib.error.URLError, TimeoutError, ConnectionError)):
        return (ERR_NETWORK_UNAVAILABLE,
                f'Could not download the voice pack: {exc}. '
                'Once a voice is cached, synthesis is fully offline.', True)

    return (ERR_INTERNAL, f'{name}: {text}', False)


# ---------------------------------------------------------------------------
# The request
# ---------------------------------------------------------------------------
class _Request:
    def __init__(self, req_id: str):
        self.req_id = req_id
        self.cancel = threading.Event()
        self.thread: threading.Thread | None = None


_active_lock = threading.Lock()
_active: dict[str, _Request] = {}


def _handle_synthesize(state: _Request, params: dict) -> None:
    req_id = state.req_id
    text = (params.get('text') or '').strip()
    voice_id = (params.get('voice') or '').strip()
    output_path = params.get('output_path')

    if not text:
        _emit_error(req_id, ERR_BAD_PARAMS, 'text is empty')
        return
    if not voice_id:
        _emit_error(req_id, ERR_BAD_PARAMS, 'voice is required')
        return
    if not output_path:
        _emit_error(req_id, ERR_BAD_PARAMS, 'output_path is required')
        return
    if _VOICES and voice_id not in _VOICES:
        _emit_error(req_id, ERR_UNSUPPORTED_VOICE,
                    f'unknown voice {voice_id!r}; this add-on provides: '
                    + ', '.join(sorted(_VOICES)))
        return
    if state.cancel.is_set():
        _emit_error(req_id, ERR_CANCELLED, 'cancelled')
        return

    # `speed` is a CONFIG field, not a per-request one: the host already
    # time-stretches add-on output with ffmpeg atempo and hardcodes pitch to 0,
    # so honouring a per-request rate here would double-apply it.
    try:
        speed = float(os.environ.get('SANOTTS_SPEED') or 1.0)
    except (TypeError, ValueError):
        speed = 1.0
    scale = None if abs(speed - 1.0) < 1e-6 else (1.0 / speed if speed > 0 else None)

    try:
        _emit_progress(req_id, 0.05, 'Preparing')
        synth = _get_synth(voice_id, req_id)

        if state.cancel.is_set():
            _emit_error(req_id, ERR_CANCELLED, 'cancelled')
            return

        _emit_progress(req_id, 0.6, 'Synthesizing')
        is_nano = bool(getattr(synth, 'is_nano', False))
        chunks = _split_for_nano(text) if is_nano else [text]
        if len(chunks) > 1:
            log.info('nano voice %s: split %d chars into %d chunks',
                     voice_id, len(text), len(chunks))

        import numpy as np
        pieces, sample_rate = [], None
        for chunk in chunks:
            if state.cancel.is_set():
                _emit_error(req_id, ERR_CANCELLED, 'cancelled')
                return
            result = synth.synthesize(chunk, duration_length_scale=scale)
            # Per-voice and genuinely variable (22050 piperlite / 24000 nano) —
            # read it off the result, never assume.
            sample_rate = result.sample_rate
            pieces.append(np.asarray(result.audio, dtype=np.float32).reshape(-1))

        audio = pieces[0] if len(pieces) == 1 else np.concatenate(pieces)
        duration = _write_wav(Path(output_path), audio, sample_rate)
    except Exception as exc:  # noqa: BLE001 — every path must end in one frame
        code, message, retryable = _humanise_sanotts_error(exc)
        log.exception('synthesis failed for voice %s', voice_id)
        _emit_error(req_id, code, message, retryable)
        return

    _emit_progress(req_id, 1.0, '')
    _emit_result(req_id, {
        'path': str(output_path),
        'duration_sec': round(duration, 3),
        'sample_rate': int(sample_rate or 0),
        'channels': 1,
        'voice': voice_id,
    })
    log.info('synthesized %.2fs @ %sHz with %s', duration, sample_rate, voice_id)


def _spawn(req_id: str, target, *args) -> None:
    state = _Request(req_id)
    with _active_lock:
        _active[req_id] = state

    def _run():
        try:
            target(state, *args)
        except Exception:
            log.exception('worker crashed')
            tail = traceback.format_exc().strip().splitlines()[-1]
            _emit_error(req_id, ERR_INTERNAL, f'worker crashed: {tail}')
        finally:
            with _active_lock:
                _active.pop(req_id, None)

    t = threading.Thread(target=_run, name=f'sanotts-{req_id}', daemon=True)
    state.thread = t
    t.start()


# ---------------------------------------------------------------------------
# Handshake + frame loop
# ---------------------------------------------------------------------------
def _send_hello() -> None:
    _emit({
        'type': 'hello',
        'protocol': PROTOCOL_VERSION,
        'addon': ADDON_ID,
        'version': ADDON_VERSION,
        'capabilities': [{
            'task': 'tts.synthesize',
            'languages': _MANIFEST.get('languages') or [],
            'voices': sorted(_VOICES),
            'streaming': False,
            'voice_clone': False,
        }],
    })


def _read_frame() -> dict | None:
    line = sys.stdin.buffer.readline()
    if not line:
        return None
    text = line.decode('utf-8', errors='replace').strip().lstrip('\ufeff')
    if not text:
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        log.warning('malformed frame %r: %s', line[:200], exc)
        return {}


def _main_loop() -> int:
    while True:
        frame = _read_frame()
        if frame is None:
            log.info('stdin closed; exiting')
            return 0
        if not frame:
            continue
        ftype = frame.get('type')

        if ftype == 'shutdown':
            with _active_lock:
                states = list(_active.values())
            for s in states:
                s.cancel.set()
            for s in states:
                if s.thread is not None:
                    s.thread.join(timeout=4.0)
            return 0

        if ftype == 'ready':
            continue

        if ftype == 'cancel':
            target = frame.get('target')
            with _active_lock:
                s = _active.get(target) if isinstance(target, str) else None
            if s is not None:
                s.cancel.set()
            continue

        if ftype == 'tts.synthesize':
            req_id = frame.get('id')
            params = frame.get('params') or {}
            if not isinstance(req_id, str) or not req_id:
                log.warning('tts.synthesize without id')
                continue
            if not isinstance(params, dict):
                _emit_error(req_id, ERR_BAD_PARAMS, 'params must be an object')
                continue
            _spawn(req_id, _handle_synthesize, params)
            continue

        req_id = frame.get('id')
        if isinstance(req_id, str) and req_id:
            _emit_error(req_id, ERR_BAD_PARAMS, f'unsupported frame type {ftype!r}')


def main() -> int:
    logging.basicConfig(
        level=os.environ.get('SANOTTS_LOG_LEVEL', 'INFO').upper(),
        format='%(asctime)s %(levelname)s %(name)s: %(message)s',
        stream=sys.stderr,
    )
    log.info('sanotts-addon %s (sanotts %s, %d voices) on %s',
             ADDON_VERSION, _sanotts_version(), len(_VOICES), sys.platform)

    _send_hello()
    try:
        return _main_loop()
    except KeyboardInterrupt:
        return 130
    except Exception:
        log.exception('main loop crashed')
        return 1


if __name__ == '__main__':
    sys.exit(main())
