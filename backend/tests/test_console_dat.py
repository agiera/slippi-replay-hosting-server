import base64
import struct

import pytest
from sqlalchemy import select

from app.models.user import User
from app.services import console_dat

TEMPLATE_SIZE = 234


def make_template(size: int = TEMPLATE_SIZE) -> bytes:
    template = bytearray(size)
    template[4 : 4 + 8] = b"TEMPLATE"
    template[40 : 40 + 10] = b"old.server"
    template[104 : 106] = struct.pack(">H", 21)
    template[106 : 106 + 7] = b"olduser"
    template[138 : 138 + 5] = b"oldpw"
    if size >= 178:
        template[170:178] = b"/old/dir"
    return bytes(template)


def test_patch_stamps_every_form_field():
    token = "slp_" + "a" * 26
    patched = console_dat.patch_console_dat(
        make_template(),
        token,
        nickname="Battle Stadium",
        ftp_enabled=True,
        ftp_server="203.0.113.7",
        ftp_port=2121,
        ftp_username="consoleuser",
        ftp_directory="/var/data/slippi",
    )
    assert len(patched) == TEMPLATE_SIZE
    assert patched[4 : 4 + 14] == b"Battle Stadium"
    assert patched[18:36] == b"\x00" * (32 - 14)
    assert patched[36:40] == b"\x00\x00\x00\x01"
    assert patched[40 : 40 + 11] == b"203.0.113.7"
    assert patched[51:104] == b"\x00" * (64 - 11)
    assert patched[104:106] == b"\x08\x49"
    assert patched[106 : 106 + 11] == b"consoleuser"
    assert patched[117:138] == b"\x00" * (32 - 11)
    assert patched[138 : 138 + len(token)] == token.encode("ascii")
    assert patched[170 : 170 + 16] == b"/var/data/slippi"
    assert patched[186:234] == b"\x00" * (64 - 16)


def test_patch_stamps_disabled_ftp():
    token = "slp_" + "a" * 26
    patched = console_dat.patch_console_dat(make_template(), token, ftp_enabled=False)
    assert patched[36:40] == b"\x00\x00\x00\x00"


def test_patch_leaves_unprovided_fields_from_template():
    token = "slp_" + "a" * 26
    template = make_template()
    patched = console_dat.patch_console_dat(template, token)
    assert patched[0:36] == template[0:36]
    assert patched[40:138] == template[40:138]
    assert patched[170:] == template[170:]
    assert patched[138 : 138 + len(token)] == token.encode("ascii")


def test_patch_rejects_token_too_long():
    with pytest.raises(ValueError, match="too long"):
        console_dat.patch_console_dat(make_template(), "slp_" + "a" * 27)


def test_patch_rejects_non_ascii_token():
    with pytest.raises(ValueError, match="ASCII"):
        console_dat.patch_console_dat(make_template(), "slp_\u00e9" + "a" * 25)


def test_patch_rejects_nul_in_token():
    with pytest.raises(ValueError, match="NUL"):
        console_dat.patch_console_dat(make_template(), "slp_\x00" + "a" * 25)


def test_patch_rejects_nickname_too_long():
    with pytest.raises(ValueError, match="Nickname too long"):
        console_dat.patch_console_dat(make_template(), "slp_" + "a" * 26, nickname="n" * 32)


def test_patch_rejects_server_too_long():
    with pytest.raises(ValueError, match="FTP server too long"):
        console_dat.patch_console_dat(make_template(), "slp_" + "a" * 26, ftp_server="s" * 64)


def test_patch_rejects_username_too_long():
    with pytest.raises(ValueError, match="FTP username too long"):
        console_dat.patch_console_dat(make_template(), "slp_" + "a" * 26, ftp_username="u" * 32)


def test_patch_rejects_directory_too_long():
    with pytest.raises(ValueError, match="FTP directory too long"):
        console_dat.patch_console_dat(make_template(), "slp_" + "a" * 26, ftp_directory="d" * 64)


@pytest.mark.parametrize("port", [0, -1, 70000])
def test_patch_rejects_port_out_of_range(port):
    with pytest.raises(ValueError, match="out of range"):
        console_dat.patch_console_dat(make_template(), "slp_" + "a" * 26, ftp_port=port)


def test_patch_rejects_template_that_is_too_small():
    with pytest.raises(ValueError, match="too small"):
        console_dat.patch_console_dat(make_template(233), "slp_" + "a" * 26)


def test_build_reads_template_from_given_path(tmp_path):
    template = tmp_path / "slippi_console.dat"
    template.write_bytes(make_template())
    token = "slp_" + "b" * 26
    patched = console_dat.build_console_dat(token, template_path=template)
    assert patched[138 : 138 + len(token)] == token.encode("ascii")


def test_build_missing_template_raises_clear_error(tmp_path):
    missing = tmp_path / "slippi_console.dat"
    with pytest.raises(FileNotFoundError, match="template not found"):
        console_dat.build_console_dat("slp_" + "c" * 26, template_path=missing)


def _signup_as_uploader(client, db_session, username):
    signup = client.post(
        "/api/v1/auth/signup",
        json={"username": username, "email": f"{username}@example.com", "password": "password123"},
    )
    assert signup.status_code == 200
    user = db_session.scalar(select(User).where(User.username == username))
    assert user is not None
    user.role = "uploader"
    db_session.add(user)
    db_session.commit()
    return signup.json()["access_token"]


def _create_token(client, access_token, source_name="wii-setup"):
    res = client.post(
        "/api/v1/users/me/api-tokens",
        json={"source_name": source_name},
        headers={"Authorization": f"Bearer {access_token}"},
    )
    assert res.status_code == 200
    return res.json()["token"]


def _use_template(monkeypatch, tmp_path):
    template = tmp_path / "slippi_console.dat"
    template.write_bytes(make_template())
    monkeypatch.setattr(console_dat, "TEMPLATE_PATH", template)


def test_token_creation_response_no_longer_embeds_console_dat(client, db_session, monkeypatch, tmp_path):
    _use_template(monkeypatch, tmp_path)
    access_token = _signup_as_uploader(client, db_session, "plaincreate")

    res = client.post(
        "/api/v1/users/me/api-tokens",
        json={"source_name": "wii-setup"},
        headers={"Authorization": f"Bearer {access_token}"},
    )
    assert res.status_code == 200
    assert "console_dat_base64" not in res.json()


def test_console_dat_endpoint_stamps_form_values(client, db_session, monkeypatch, tmp_path):
    _use_template(monkeypatch, tmp_path)
    access_token = _signup_as_uploader(client, db_session, "consoleuser")
    raw_token = _create_token(client, access_token)

    res = client.post(
        "/api/v1/users/me/console-dat",
        json={
            "token": raw_token,
            "nickname": "Main Stadium",
            "ftp_enabled": True,
            "ftp_server": "203.0.113.20",
            "ftp_port": 2121,
            "ftp_directory": "/var/data/slippi",
        },
        headers={"Authorization": f"Bearer {access_token}"},
    )
    assert res.status_code == 200
    raw = base64.b64decode(res.json()["console_dat_base64"])
    assert raw[4 : 4 + 12] == b"Main Stadium"
    assert raw[36:40] == b"\x00\x00\x00\x01"
    assert raw[40 : 40 + 12] == b"203.0.113.20"
    assert raw[104:106] == b"\x08\x49"
    assert raw[106 : 106 + 11] == b"consoleuser"
    assert raw[138 : 138 + len(raw_token)].split(b"\x00")[0].decode("ascii") == raw_token
    assert raw[170 : 170 + 16] == b"/var/data/slippi"


def test_console_dat_endpoint_rejects_another_users_token(client, db_session, monkeypatch, tmp_path):
    _use_template(monkeypatch, tmp_path)
    owner_access = _signup_as_uploader(client, db_session, "tokenowner")
    owner_token = _create_token(client, owner_access)
    intruder_access = _signup_as_uploader(client, db_session, "intruder")

    res = client.post(
        "/api/v1/users/me/console-dat",
        json={"token": owner_token},
        headers={"Authorization": f"Bearer {intruder_access}"},
    )
    assert res.status_code == 404


def test_console_dat_endpoint_rejects_revoked_token(client, db_session, monkeypatch, tmp_path):
    _use_template(monkeypatch, tmp_path)
    access_token = _signup_as_uploader(client, db_session, "revoker")
    raw_token = _create_token(client, access_token)

    listed = client.get("/api/v1/users/me/api-tokens", headers={"Authorization": f"Bearer {access_token}"})
    assert listed.status_code == 200
    token_id = listed.json()[0]["id"]
    delete_res = client.delete(
        f"/api/v1/users/me/api-tokens/{token_id}",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    assert delete_res.status_code in (200, 204)

    res = client.post(
        "/api/v1/users/me/console-dat",
        json={"token": raw_token},
        headers={"Authorization": f"Bearer {access_token}"},
    )
    assert res.status_code == 404


def test_console_dat_endpoint_requires_auth(client, db_session, monkeypatch, tmp_path):
    _use_template(monkeypatch, tmp_path)
    res = client.post("/api/v1/users/me/console-dat", json={"token": "slp_" + "a" * 26})
    assert res.status_code == 401


def test_console_dat_endpoint_returns_500_when_template_missing(client, db_session, monkeypatch, tmp_path):
    monkeypatch.setattr(console_dat, "TEMPLATE_PATH", tmp_path / "missing.dat")
    access_token = _signup_as_uploader(client, db_session, "notemplate")
    raw_token = _create_token(client, access_token)

    res = client.post(
        "/api/v1/users/me/console-dat",
        json={"token": raw_token},
        headers={"Authorization": f"Bearer {access_token}"},
    )
    assert res.status_code == 500
    assert "template not found" in res.json()["detail"]