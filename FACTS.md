# FACTS

| id | claim | value | kind | evidence | checked |
|---|---|---|---|---|---|
| F-001 | Python package name | `wincua` | derived | `pyproject.toml:2` | 2026-12-23, book4-edge |
| F-002 | Test suite on Windows ARM64 | 91 passed, 1 failed; `test_oauth_expired_access_token_preserves_refresh_token` raised `ConnectionResetError: [WinError 10054]` | measured | `uv --directory C:/Users/peter/Work/CUA run pytest -q` | 2026-12-23, book4-edge |
| F-003 | OAuth JSON paths flagged by the repository audit | Runtime-created files under pytest `tmp_path`, not missing repository fixtures | derived | `tests/test_oauth.py:530`; `tests/test_tray.py:30` | 2026-12-23, book4-edge |
