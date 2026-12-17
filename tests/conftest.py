import os
import pytest


@pytest.fixture(autouse=True)
def secure_test_storage(monkeypatch, tmp_path):
    from app.vault import cipher
    from app.auth.guard import _attempts
    from app.api.state import _states
    _attempts.clear()
    _states.clear()
    path = tmp_path / "master.key"
    path.write_bytes(os.urandom(32))
    path.chmod(0o600)
    (tmp_path / "bootstrap").write_text("test-code")
    monkeypatch.setenv("HH_KEY_FILE", str(path))
    cipher.cache_clear()
    yield
    cipher.cache_clear()
