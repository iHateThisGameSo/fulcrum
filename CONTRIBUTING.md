# Contributing to Fulcrum

Thank you for helping keep multi-provider AI coding workflows lightweight, predictable, and self-healing.

## Design Principles

- **Zero runtime dependencies:** `fulcrum` uses Python 3.10+ standard library only so it installs anywhere in seconds.
- **No daemons, no databases:** state lives in inspectable Markdown and JSON files, and locking uses real OS `flock`.
- **Self-healing and non-destructive:** repair deterministic drift automatically, always create timestamped backups before replacing files, and never delete unmanaged user files silently.
- **Vendor neutrality:** treat Anthropic (Claude), OpenAI (Codex/ChatGPT), and Google (Gemini/Antigravity) as first-class citizens across both CLI and GUI surfaces.

## Local Development

```bash
git clone https://github.com/iHateThisGameSo/fulcrum.git
cd fulcrum
PYTHONPATH=src python3 -m pytest -v tests
```

## Pull Request Checklist

- All new code, comments, docstrings, CLI text, and docs are in English.
- Tests pass with `PYTHONPATH=src python3 -m pytest -v tests` and never mutate the developer's real `$HOME` (always use `tmp_path` via `StorageLayout.resolve(home=tmp_path)`).
- Any Git test fixture strips `GIT_*` environment variables so tests cannot mutate the parent repository.
- Adapter changes for upstream vendor updates include a regression test in `tests/test_policy.py` or `tests/test_identity_inbox.py`.

## License

By contributing, you agree that your contributions will be licensed under the Apache License 2.0.
