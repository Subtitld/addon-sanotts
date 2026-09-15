# Vendored sanoTTS wheel

`sanotts-0.7.0-py3-none-any.whl` is built from the upstream repository at
commit **`d2fffbd0890af9ff7bb021f2ccda3b3f2560028a`** (branch `master`).

## Why vendor it at all

sanoTTS 0.7.0 is **not on PyPI**. The newest release there is 0.5.0, which has
9 voices in 3 languages; the 28-voice / 14-language build this add-on ships
exists only in git. Three reasons the wheel lives here rather than being
installed from a git URL at build time:

1. **Hashability.** `pip --require-hashes` refuses VCS requirements outright —
   there is no way to hash a repository. A hash-pinned build is the only thing
   that makes the GPL §6 Corresponding Source we publish actually *correspond*
   to the binary we publish.
2. **Durability.** GPL §6(d) puts a continuing duty on us to keep that source
   available. We cannot promise that for someone else's repository: upstream
   has no 0.7.0 tag, no PyPI immutability, and a force-push or a deleted repo
   would silently break both our builds and our source offer.
3. **Hermetic CI.** One `py3-none-any` wheel serves every platform in the
   matrix, so no runner needs network access for this dependency.

## Reproducing it

```bash
git clone https://github.com/Ampixa/sanoTTS
cd sanoTTS && git checkout d2fffbd0890af9ff7bb021f2ccda3b3f2560028a
cd pypkg && python -m build --wheel
```

The build is reproducible: an independent rebuild produced a byte-identical
wheel (4,911,425 bytes, sha256 `c1b2b3b3…`). `SHA256SUMS` records the digest
and CI verifies it before installing.

Note `pypkg/` is the package root. The repository's top-level `pyproject.toml`
is a *different* project (`saanotts`, the research tooling) — do not build that.
