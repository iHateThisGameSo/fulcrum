# Contributing to Fulcrum

Thank you for helping keep multi-provider AI coding workflows lightweight, predictable, and self-healing.

## Design Principles

- **Core dependencies:** `fulcrum` uses Python 3.10+ standard library only so it installs anywhere in seconds.
- **Core storage:** state lives in inspectable Markdown and JSON files, and locking uses real OS `flock`.
- **Self-healing and non-destructive:** repair deterministic drift automatically, always create timestamped backups before replacing files, and never delete unmanaged user files silently.
- **Vendor neutrality:** treat Anthropic (Claude), OpenAI (Codex/ChatGPT), and Google (Gemini/Antigravity) as first-class citizens across both CLI and GUI surfaces.

The optional signed bus requires Linux, cryptography and a user service. Its integration tests run on Linux.

## Local Development

```bash
git clone https://github.com/persiopucci/fulcrum.git
cd fulcrum
python3 -m pip install -e ".[dev]"
PYTHONPATH=src python3 -m pytest -v tests
```

Run `bash ci/linux.sh` on Ubuntu 24.04 x86-64 with Python 3.12 and a C compiler to repeat the public CI checks. Set `PYTHON312` to the desired interpreter path. The script installs hash-locked wheels in a temporary environment. Supply a new output directory as its only argument to retain the tested wheel.

## Pull Request Checklist

- All new code, comments, docstrings, CLI text, and docs are in English.
- Tests pass with `python3 -m pip install -e ".[dev]"` and `PYTHONPATH=src python3 -m pytest -v tests` and never mutate the developer's real `$HOME` (always use `tmp_path` via `StorageLayout.resolve(home=tmp_path)`).
- Any Git test fixture strips `GIT_*` environment variables so tests cannot mutate the parent repository.
- Adapter changes for upstream vendor updates include a regression test in `tests/test_policy.py` or `tests/test_identity_inbox.py`.

## License

By contributing, you agree that your contributions will be licensed under the Apache License 2.0.
