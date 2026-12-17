import json

import pytest
from cryptography.exceptions import InvalidTag

from app.migrate import convert_folder
from app.vault import read_session, seal, unseal


def test_secrets_and_cookie_migration(tmp_path):
    a = seal("secret", "proxy:12")
    assert a != seal("secret", "proxy:12")
    with pytest.raises(InvalidTag):
        unseal(a, "proxy:13")
    cookies = [{"name":"test", "value":"private-cookie-content"}]
    old = tmp_path / "cookies.json"
    old.write_text(json.dumps(cookies))
    with pytest.raises(RuntimeError):
        convert_folder(tmp_path,12)
    convert_folder(tmp_path,12,True)
    assert not old.exists()
    assert "private-cookie-content" not in (tmp_path/"cookies.enc").read_text()
    assert read_session(tmp_path,12) == cookies
    with pytest.raises(InvalidTag):
        read_session(tmp_path,13)
