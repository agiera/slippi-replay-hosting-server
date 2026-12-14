"""Build a ``slippi_console.dat`` preloaded with a freshly created source token.

The binary layout is ``struct slippi_settings`` from the Wii client's
``common/include/Slippi.h`` (the sticks-stuff/Nintendont fork; the password and
server slots also match ``scripts/batch_patch_wii_ftp_password.py``). All
integers are big-endian, like the Wii that writes and reads the file:

    0   u32      rtc_bias       console-specific, copied from the template
    4   char[32] nickname       stamped from the setup form
    36  u32      ftp_enabled    stamped 1/0 from the setup form
    40  char[64] ftp_server     stamped from the setup form
    104 u16      ftp_port       stamped from the setup form
    106 char[32] ftp_username   stamped with the account username (FTP auth
                                requires it to match the token's owner)
    138 char[32] ftp_password   stamped with the raw token
    170 char[64] ftp_directory  stamped from the setup form

The unpatched template ships at ``backend/app/assets/slippi_console.dat`` and
must not contain real secrets: everything sensitive is stamped per creation.
"""

import logging
import struct
from pathlib import Path

logger = logging.getLogger(__name__)

TEMPLATE_PATH = Path(__file__).resolve().parents[1] / "assets" / "slippi_console.dat"

NICKNAME_OFFSET = 4
NICKNAME_SIZE = 32
NICKNAME_MAX_LEN = NICKNAME_SIZE - 1
FTP_ENABLED_OFFSET = 36
FTP_SERVER_OFFSET = 40
FTP_SERVER_SIZE = 64
FTP_SERVER_MAX_LEN = FTP_SERVER_SIZE - 1
FTP_PORT_OFFSET = 104
FTP_USERNAME_OFFSET = 106
FTP_USERNAME_SIZE = 32
FTP_USERNAME_MAX_LEN = FTP_USERNAME_SIZE - 1
FTP_PASSWORD_OFFSET = 138
FTP_PASSWORD_SIZE = 32
FTP_PASSWORD_MAX_LEN = FTP_PASSWORD_SIZE - 2
FTP_DIRECTORY_OFFSET = 170
FTP_DIRECTORY_SIZE = 64
FTP_DIRECTORY_MAX_LEN = FTP_DIRECTORY_SIZE - 1
MIN_TEMPLATE_SIZE = FTP_DIRECTORY_OFFSET + FTP_DIRECTORY_SIZE


def validate_value(label: str, value: str, max_len: int) -> None:
    if "\x00" in value:
        raise ValueError(f"{label} contains a NUL byte")
    try:
        value.encode("ascii")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{label} must be ASCII") from exc
    if len(value) > max_len:
        raise ValueError(f"{label} too long: {len(value)} > {max_len}")


def encode_field(value: str, size: int) -> bytes:
    encoded = value.encode("ascii")
    return encoded + (b"\x00" * (size - len(encoded)))


def patch_console_dat(
    template: bytes,
    raw_token: str,
    nickname: str | None = None,
    ftp_enabled: bool | None = None,
    ftp_server: str | None = None,
    ftp_port: int | None = None,
    ftp_username: str | None = None,
    ftp_directory: str | None = None,
) -> bytes:
    validate_value("Token", raw_token, FTP_PASSWORD_MAX_LEN)
    if nickname is not None:
        validate_value("Nickname", nickname, NICKNAME_MAX_LEN)
    if ftp_server is not None:
        validate_value("FTP server", ftp_server, FTP_SERVER_MAX_LEN)
    if ftp_username is not None:
        validate_value("FTP username", ftp_username, FTP_USERNAME_MAX_LEN)
    if ftp_directory is not None:
        validate_value("FTP directory", ftp_directory, FTP_DIRECTORY_MAX_LEN)
    if ftp_port is not None and not 0 < ftp_port <= 0xFFFF:
        raise ValueError(f"FTP port out of range: {ftp_port}")
    if len(template) < MIN_TEMPLATE_SIZE:
        raise ValueError(
            f"slippi_console.dat template too small: {len(template)} bytes, need at least {MIN_TEMPLATE_SIZE}"
        )
    patched = bytearray(template)
    if nickname is not None:
        patched[NICKNAME_OFFSET : NICKNAME_OFFSET + NICKNAME_SIZE] = encode_field(nickname, NICKNAME_SIZE)
    if ftp_enabled is not None:
        patched[FTP_ENABLED_OFFSET : FTP_ENABLED_OFFSET + 4] = struct.pack(">I", 1 if ftp_enabled else 0)
    if ftp_server is not None:
        patched[FTP_SERVER_OFFSET : FTP_SERVER_OFFSET + FTP_SERVER_SIZE] = encode_field(
            ftp_server, FTP_SERVER_SIZE
        )
    if ftp_port is not None:
        patched[FTP_PORT_OFFSET : FTP_PORT_OFFSET + 2] = struct.pack(">H", ftp_port)
    if ftp_username is not None:
        patched[FTP_USERNAME_OFFSET : FTP_USERNAME_OFFSET + FTP_USERNAME_SIZE] = encode_field(
            ftp_username, FTP_USERNAME_SIZE
        )
    patched[FTP_PASSWORD_OFFSET : FTP_PASSWORD_OFFSET + FTP_PASSWORD_SIZE] = encode_field(
        raw_token, FTP_PASSWORD_SIZE
    )
    if ftp_directory is not None:
        patched[FTP_DIRECTORY_OFFSET : FTP_DIRECTORY_OFFSET + FTP_DIRECTORY_SIZE] = encode_field(
            ftp_directory, FTP_DIRECTORY_SIZE
        )
    return bytes(patched)


def build_console_dat(
    raw_token: str,
    nickname: str | None = None,
    ftp_enabled: bool | None = None,
    ftp_server: str | None = None,
    ftp_port: int | None = None,
    ftp_username: str | None = None,
    ftp_directory: str | None = None,
    template_path: Path | None = None,
) -> bytes:
    path = template_path if template_path is not None else TEMPLATE_PATH
    try:
        template = path.read_bytes()
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"slippi_console.dat template not found: {path}") from exc
    return patch_console_dat(
        template,
        raw_token,
        nickname=nickname,
        ftp_enabled=ftp_enabled,
        ftp_server=ftp_server,
        ftp_port=ftp_port,
        ftp_username=ftp_username,
        ftp_directory=ftp_directory,
    )