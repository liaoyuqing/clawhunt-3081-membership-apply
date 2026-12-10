"""Guard: the suite must import the app package that lives in THIS repository."""
from __future__ import annotations

import os


def test_app_package_resolves_to_this_repo():
    import app

    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    origin = os.path.abspath(app.__file__)
    assert origin.startswith(repo_root + os.sep), f'imported foreign app package: {origin}'
    assert os.path.exists(os.path.join(os.path.dirname(origin), 'services', 'applications.py'))
