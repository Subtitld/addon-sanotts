"""Tests for the sanoTTS add-on.

Copyright (C) 2026 Subtitld contributors
SPDX-License-Identifier: GPL-3.0-or-later

Layers:
  * **Offline** — manifest consistency, WAV writing, nano chunking, error
    mapping. No sanotts, no network. These run anywhere.
  * **Protocol** — drives the add-on as a real subprocess over stdio.
  * **Synthesis** — real audio, gated behind SANOTTS_TEST_SYNTHESIS=1 because
    it downloads voice packs. CI runs it against the FROZEN binary, which is
    the only thing that exercises the data-collection paths where this stack
    fails silently.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import wave
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from sanotts_addon import __main__ as addon  # noqa: E402

MANIFEST = json.loads((REPO_ROOT / 'manifest.json').read_text(encoding='utf-8'))


# ---------------------------------------------------------------------------
# Manifest consistency
# ---------------------------------------------------------------------------
def test_manifest_has_all_voices():
    voices = MANIFEST['voices']
    assert len(voices) == 28, f'expected 28 voices, got {len(voices)}'
    assert len({v['id'] for v in voices}) == 28, 'duplicate voice ids'


def test_languages_match_voices():
    """`languages` must be derived from `voices`, not maintained by hand —
    upstream's own README disagrees with its registry on exactly this."""
    derived = sorted({v['language'] for v in MANIFEST['voices']})
    assert MANIFEST['languages'] == derived
    assert len(derived) == 14, f'expected 14 languages, got {len(derived)}'


def test_sample_rates_are_per_voice_and_not_uniform():
    """Guards the assumption that sank an earlier draft: nano voices are
    24 kHz while piperlite voices are 22.05 kHz."""
    rates = {v['sample_rate'] for v in MANIFEST['voices']}
    assert rates == {22050, 24000}, rates
    nano = [v for v in MANIFEST['voices'] if v['sample_rate'] == 24000]
    assert {v['id'] for v in nano} == {'heart', 'heart-nano'}


def test_espeak_free_voices_are_exactly_the_four_pure_python_languages():
    free = {v['language'] for v in MANIFEST['voices'] if v['espeak_free']}
    assert free == {'en-us', 'zh-cn', 'vi-vn', 'id-id'}, free


def test_every_config_field_is_actually_read():
    """Both addon-piper-tts and addon-supertonic shipped config fields whose
    env var never matched what the code read — silently dead Configure
    dialogs. Assert every declared key has a corresponding SANOTTS_<KEY> read."""
    source = (REPO_ROOT / 'sanotts_addon' / '__main__.py').read_text(encoding='utf-8')
    for field in MANIFEST['config_schema']['fields']:
        env_name = 'SANOTTS_' + field['key'].upper()
        assert env_name in source, (
            f"config field {field['key']!r} declares {env_name}, "
            f'but nothing in __main__.py reads it')


def test_config_fields_use_renderable_types():
    """The Configure dialog renders bool/select/int/file/string. Anything else
    (piper's "directory", kokoro's "number") silently degrades to a text box."""
    allowed = {'bool', 'select', 'int', 'file', 'string', 'secret', 'password'}
    for field in MANIFEST['config_schema']['fields']:
        assert field['type'] in allowed, field


def test_help_key_is_help_not_description():
    """`description` is ignored by the renderer; only `help` shows."""
    for field in MANIFEST['config_schema']['fields']:
        assert 'description' not in field, field['key']
        assert field.get('help'), f"{field['key']} has no help text"


def test_windows_is_not_advertised_until_it_is_tested():
    """sanoTTS builds its espeak data dir with symlinks, which Windows refuses
    without Developer Mode; espeak then dies via C exit() with no traceback.
    The add-on patches that, but the fix is unverified on a real Windows
    runner, so the platform stays out of the manifest until it is."""
    assert 'windows' not in MANIFEST['platforms'], (
        'Windows was added to platforms — only do this once the full voice '
        'suite has passed on an actual Windows runner')


def test_license_declares_gpl():
    assert MANIFEST['license'].startswith('GPL-3.0')
    assert (REPO_ROOT / 'LICENSE').read_text(encoding='utf-8').startswith(
        '                    GNU GENERAL PUBLIC LICENSE')


# ---------------------------------------------------------------------------
# WAV writing
# ---------------------------------------------------------------------------
def test_write_wav_roundtrip(tmp_path):
    np = pytest.importorskip('numpy')
    sr = 24000
    t = np.linspace(0, 0.5, int(sr * 0.5), endpoint=False, dtype=np.float32)
    tone = (0.5 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)

    out = tmp_path / 'nested' / 'tone.wav'
    duration = addon._write_wav(out, tone, sr)

    assert out.is_file(), 'parent directory was not created'
    assert duration == pytest.approx(0.5, abs=0.01)
    with wave.open(str(out)) as w:
        assert w.getnchannels() == 1
        assert w.getsampwidth() == 2
        assert w.getframerate() == sr
        assert w.getnframes() == len(tone)


def test_write_wav_clips_instead_of_wrapping(tmp_path):
    """Un-clipped float → int16 wraps to the opposite sign, which is a loud
    click rather than a quiet distortion."""
    np = pytest.importorskip('numpy')
    hot = np.array([2.0, -2.0, 0.0], dtype=np.float32)
    out = tmp_path / 'hot.wav'
    addon._write_wav(out, hot, 22050)
    with wave.open(str(out)) as w:
        frames = np.frombuffer(w.readframes(w.getnframes()), dtype='<i2')
    assert frames[0] == 32767 and frames[1] == -32767


# ---------------------------------------------------------------------------
# Nano chunking
# ---------------------------------------------------------------------------
def test_short_text_is_not_split():
    assert addon._split_for_nano('Hello there.') == ['Hello there.']


def test_long_text_splits_on_sentence_boundaries():
    text = ' '.join(f'This is sentence number {i}.' for i in range(30))
    chunks = addon._split_for_nano(text)
    assert len(chunks) > 1
    for c in chunks:
        assert len(c) <= addon._NANO_SAFE_CHARS, c
    # Nothing lost, and sentence ends preserved.
    assert ''.join(chunks).replace(' ', '') == text.replace(' ', '')


def test_single_runaway_sentence_still_splits():
    """A 400-char sentence with no terminator must not come back over the cap —
    nano voices raise rather than truncate, so an over-limit chunk is a failure."""
    text = 'word ' * 90
    chunks = addon._split_for_nano(text)
    assert all(len(c) <= addon._NANO_SAFE_CHARS for c in chunks)
    assert len(chunks) > 1


# ---------------------------------------------------------------------------
# Error mapping
# ---------------------------------------------------------------------------
class _Named(Exception):
    pass


def _as(name, message):
    exc = type(name, (_Named,), {})(message)
    return exc


def test_unknown_voice_maps_to_unsupported_voice():
    code, msg, _ = addon._humanise_sanotts_error(
        _as('VoicePackError', "unknown voice 'bogus'; known voices: amy, heart"))
    assert code == addon.ERR_UNSUPPORTED_VOICE
    assert 'bogus' in msg


def test_espeak_failure_does_not_blame_the_user():
    """Upstream says 'apt-get install espeak-ng' / 'pip install sanotts[espeak]'.
    The first is wrong (we bundle it) and the second installs literally nothing
    (the extra is an empty list upstream). Neither may reach a user."""
    code, msg, _ = addon._humanise_sanotts_error(
        _as('FrontendError', "the 'espeakng-loader' package is required for "
                             "phonemization; install it with 'pip install sanotts[espeak]'."))
    assert code == addon.ERR_INTERNAL
    assert 'packaging fault in the add-on' in msg
    assert 'apt-get' not in msg
    assert 'pip install' not in msg


def test_token_overflow_is_a_user_fixable_bad_params():
    code, msg, _ = addon._humanise_sanotts_error(
        _as('FrontendError', 'phoneme sequence has 246 tokens; maximum is 207'))
    assert code == addon.ERR_BAD_PARAMS
    assert 'too long' in msg.lower()


def test_network_failure_is_retryable_and_says_offline_later():
    import urllib.error
    code, msg, retry = addon._humanise_sanotts_error(
        urllib.error.URLError('connection refused'))
    assert code == addon.ERR_NETWORK_UNAVAILABLE
    assert retry is True
    assert 'offline' in msg.lower()


def test_disk_full_is_detected():
    import errno
    exc = OSError(errno.ENOSPC, 'No space left on device')
    code, _, _ = addon._humanise_sanotts_error(exc)
    assert code == addon.ERR_DISK_FULL


# ---------------------------------------------------------------------------
# espeak path guard
# ---------------------------------------------------------------------------
def test_espeak_path_guard_flags_overlong_paths(monkeypatch):
    """espeak stores its data path in a fixed buffer and truncates silently at
    160 bytes, then dies via C exit() with no Python exception at all. The
    guard must catch that before we hand the path over."""
    monkeypatch.setattr(addon, '_espeak_data_dir', Path('/' + 'x' * 200))
    msg = addon._espeak_path_guard()
    assert msg and 'limit' in msg

    monkeypatch.setattr(addon, '_espeak_data_dir', Path('/tmp/sanotts-ab12/espeak-ng-data'))
    assert addon._espeak_path_guard() is None


def test_espeak_path_guard_is_silent_when_unpatched(monkeypatch):
    monkeypatch.setattr(addon, '_espeak_data_dir', None)
    assert addon._espeak_path_guard() is None


# ---------------------------------------------------------------------------
# Protocol, over a real subprocess
# ---------------------------------------------------------------------------
class _Addon:
    def __init__(self, env_extra=None, exe=None):
        env = dict(os.environ, **(env_extra or {}))
        env['PYTHONPATH'] = str(REPO_ROOT)
        env['PYTHONUNBUFFERED'] = '1'
        cmd = [exe] if exe else [sys.executable, '-m', 'sanotts_addon']
        self.proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env=env, cwd=str(REPO_ROOT))

    def send(self, frame):
        self.proc.stdin.write((json.dumps(frame) + '\n').encode())
        self.proc.stdin.flush()

    def read(self, timeout=60.0):
        box = {}
        t = threading.Thread(target=lambda: box.update(line=self.proc.stdout.readline()),
                             daemon=True)
        t.start()
        t.join(timeout)
        line = box.get('line')
        if not line:
            raise AssertionError(f'no frame within {timeout}s')
        return json.loads(line)

    def read_until(self, *types, timeout=300.0):
        import time
        deadline = time.monotonic() + timeout
        seen = []
        while time.monotonic() < deadline:
            f = self.read(timeout=max(1.0, deadline - time.monotonic()))
            seen.append(f)
            if f.get('type') in types:
                return f, seen
        raise AssertionError(f'never saw {types}; got {[s.get("type") for s in seen]}')

    def close(self):
        try:
            self.send({'type': 'shutdown'})
            self.proc.wait(timeout=15)
        except Exception:
            self.proc.kill()
        finally:
            for s in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
                try:
                    s.close()
                except Exception:
                    pass


def test_hello_advertises_tts_and_all_voices():
    a = _Addon()
    try:
        hello = a.read()
        assert hello['type'] == 'hello'
        assert hello['addon'] == 'sanotts'
        assert hello['protocol'] == 1
        cap = hello['capabilities'][0]
        assert cap['task'] == 'tts.synthesize'
        assert len(cap['voices']) == 28
        assert len(cap['languages']) == 14
        assert cap['voice_clone'] is False
        a.send({'type': 'ready'})
    finally:
        a.close()
    assert a.proc.returncode == 0


@pytest.mark.parametrize('params,needle', [
    ({'voice': 'amy', 'output_path': '/tmp/x.wav'}, 'text'),
    ({'text': 'hi', 'output_path': '/tmp/x.wav'}, 'voice'),
    ({'text': 'hi', 'voice': 'amy'}, 'output_path'),
])
def test_missing_params_are_rejected(params, needle):
    a = _Addon()
    try:
        a.read()
        a.send({'type': 'ready'})
        a.send({'type': 'tts.synthesize', 'id': 'r1', 'params': params})
        err, _ = a.read_until('error')
        assert err['code'] == addon.ERR_BAD_PARAMS
        assert needle in err['message']
    finally:
        a.close()


def test_unknown_voice_is_rejected_before_any_download():
    """Must fail fast on the id, not after pulling a voice pack."""
    a = _Addon()
    try:
        a.read()
        a.send({'type': 'ready'})
        a.send({'type': 'tts.synthesize', 'id': 'r1',
                'params': {'text': 'hi', 'voice': 'nope', 'output_path': '/tmp/x.wav'}})
        err, _ = a.read_until('error', timeout=30)
        assert err['code'] == addon.ERR_UNSUPPORTED_VOICE
        assert 'amy' in err['message']
    finally:
        a.close()


def test_unknown_frame_still_answers():
    a = _Addon()
    try:
        a.read()
        a.send({'type': 'ready'})
        a.send({'type': 'asr.transcribe', 'id': 'r9', 'params': {}})
        err, _ = a.read_until('error')
        assert err['id'] == 'r9' and err['code'] == addon.ERR_BAD_PARAMS
    finally:
        a.close()


# ---------------------------------------------------------------------------
# Real synthesis — opt-in, downloads voice packs
# ---------------------------------------------------------------------------
synthesis = pytest.mark.skipif(
    os.environ.get('SANOTTS_TEST_SYNTHESIS') != '1',
    reason='set SANOTTS_TEST_SYNTHESIS=1 (downloads voice packs)')

# heart-nano is the cheapest download at 356 KB; `de` is the cheapest proof
# that the espeak path — 10 of the 14 languages — actually works. Testing only
# English is the specific trap: it passes with espeak data entirely absent.
_SYNTH_CASES = [('heart-nano', 24000, 'This is a test of the nano voice.'),
                ('amy', 22050, 'This is a test of the piper voice.'),
                ('de', 22050, 'Dies ist ein Test der deutschen Stimme.')]


@synthesis
@pytest.mark.parametrize('voice,expected_sr,text', _SYNTH_CASES)
def test_real_synthesis(voice, expected_sr, text, tmp_path):
    exe = os.environ.get('SANOTTS_TEST_BINARY')  # CI points this at the frozen build
    out = tmp_path / f'{voice}.wav'
    a = _Addon(exe=exe)
    try:
        a.read()
        a.send({'type': 'ready'})
        a.send({'type': 'tts.synthesize', 'id': 'r1',
                'params': {'text': text, 'voice': voice, 'output_path': str(out)}})
        frame, seen = a.read_until('result', 'error', timeout=600)
        assert frame['type'] == 'result', frame
    finally:
        a.close()

    assert out.is_file() and out.stat().st_size > 1000
    with wave.open(str(out)) as w:
        assert w.getnchannels() == 1
        assert w.getsampwidth() == 2
        assert w.getframerate() == expected_sr, 'per-voice sample rate was not honoured'
        frames = w.readframes(w.getnframes())

    import numpy as np
    samples = np.frombuffer(frames, dtype='<i2')
    assert len(samples) > expected_sr * 0.3, 'suspiciously short'
    assert int(np.abs(samples).max()) > 1000, 'output is silent'
    assert float(np.sqrt((samples.astype(np.float64) ** 2).mean())) > 100, 'output is near-silent'

    assert frame['data']['sample_rate'] == expected_sr
    assert frame['data']['channels'] == 1
