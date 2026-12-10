# Evidence

All logs here are real command output captured on 2026-12-10 during delivery; nothing is hand-written.

| File | Produced by | Result |
| --- | --- | --- |
| `venv-install.log` | `python -m venv` in an empty temp dir, then `pip install -r requirements.txt` | all packages incl. `python-multipart 0.0.34` installed, exit 0 |
| `pytest-venv.log` | same fresh venv, `python -m pytest -q` with only `TEST_DATABASE_URL` pointing at local PostgreSQL 16 | `54 passed, 2 warnings in 18.39s`, exit 0 |
| `../docs/checks/ac-states.log` | `python -m pytest -v -k 'ac1 or ac2 or ac3 or ac4'` | `8 passed`, exit 0 |

The suite creates its own `<TEST_DB_SCHEMA>_<random>` schema, runs the Alembic migration there and drops it afterwards, so the logs can be reproduced on any PostgreSQL 16 instance without pre-existing tables.
