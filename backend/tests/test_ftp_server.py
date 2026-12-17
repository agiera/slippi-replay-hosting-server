import hashlib
import json
import socket
import time
from pathlib import Path

import pytest
from pyftpdlib.authorizers import AuthenticationFailed
from sqlalchemy import select

from app.models.api_token import ApiToken
from app.models.repository import Repository
from app.models.source_metadata import SourceMetadata
from app.models.user import User
from app.services import stream_state
from app.services.ftp_server import (
    FTPSessionContext,
    ReplayFTPHandler,
    SourceTokenAuthorizer,
    TruncatedStreamError,
    _prepare_session_home,
    _authenticate_ftp_credentials,
    _clear_source_metadata_override,
    _decode_site_slpmeta_ubjson,
    _finalize_streamed_slp_raw_length,
    _normalize_metadata_override_payload,
    _is_parsed_slippi_filename,
    _load_source_metadata_override,
    _quarantine_truncated_stream,
    _store_source_metadata_override,
    _take_next_source_metadata_override,
)
from app.services.stream_state import (
    get_stream_events_since,
    record_stream_event as _record_stream_event,
    set_source_connection_state as _set_source_connection_state,
    set_source_player_preview as _set_source_player_preview,
)


@pytest.fixture(autouse=True)
def _stream_state_on_test_db(stream_state_db):
    pass


def _reset_stream_state() -> None:
    stream_state.clear_all()


def _get_source_state(source_name: str) -> dict:
    state = stream_state.get_latest_connection(source_name)
    assert state is not None, f"no connected stream state for {source_name!r}"
    return state


@pytest.mark.parametrize(
    "invalid",
    [None, "v2", "tcp", "lag", "json", "extra", "oversize", "type", "port_extra", "port_hex", "tcp_extra", "lag_extra"],
)
def test_diagnostic_upload_is_log_only(monkeypatch, tmp_path, caplog, invalid):
    from app.services import ftp_server

    payload = {
        "version": 1, "bytes_sent": 1234, "stalls": 2, "max_stall_ms": 500,
        "max_backlog": 4096, "last_socket_error": -6, "start_result": 0,
        "cancel_reason": 1, "footer_result": 1, "finish_result": 1,
        "fallback_result": 1, "local_available": 0, "game_end_seen": 1,
    }
    if invalid in {"v2", "port_extra", "port_hex"}:
        port = {
            "tag": "ca110001", "calls": 4294967295, "attempts": 2, "rearms": 1, "runs": 3,
            "n_chunks": 0, "comcsr": "20025003", "iobuf0": "00000000", "cmd_idx": -1,
            "valid_len": 0,
        }
        payload["version"] = 2
        payload["controller_ports"] = [dict(port) for _ in range(4)]
        if invalid == "port_extra":
            payload["controller_ports"][0]["secret"] = "unexpected"
        if invalid == "port_hex":
            payload["controller_ports"][0]["tag"] = "CA11"
    if invalid == "extra":
        payload["secret"] = "unexpected"
    if invalid in {"tcp", "tcp_extra"}:
        payload["version"] = 2
        payload["tcp"] = {
            "mss_start": 1240, "mss_min": 536, "raises": 1, "raise_result": 0,
            "mss_after_raise": 1240,
        }
        if invalid == "tcp_extra":
            payload["tcp"]["secret"] = 1
    if invalid in {"lag", "lag_extra"}:
        payload["version"] = 2
        payload["lag"] = {
            "mode": "compressed", "frames": 3600, "over_20ms": 2, "over_25ms": 0,
            "over_50ms": 0, "max_dt_us": 21000, "drift_ms": -4, "max_loop_us": 1200,
            "loop_over_5ms": 0, "loop_over_10ms": 0, "comp_calls": 600,
            "max_comp_us": 4500, "comp_total_ms": 950, "max_send_us": 12000, "csv": 1,
        }
        if invalid == "lag_extra":
            payload["lag"]["secret"] = 1
    if invalid == "type":
        payload["stalls"] = "2"
    diagnostic_file = tmp_path / "Game_test.slp.diag.json"
    data = json.dumps(payload).encode()
    if invalid == "json":
        data = b"{"
    if invalid == "oversize":
        data = b"x" * 2049
    diagnostic_file.write_bytes(data)

    handler = ReplayFTPHandler.__new__(ReplayFTPHandler)
    handler.ftp_session = FTPSessionContext(1, 1, "ftpuser", "wii-test", {"public"}, "public", str(tmp_path))
    handler._session_seen_stor_file_keys = {diagnostic_file.name}
    handler._session_upload_context_by_file_key = {}
    handler._session_stor_started_monotonic = {}
    handler._session_replay_transfer_attempted = False
    handler._stop_live_partial_parse = lambda: None

    def unexpected(*args, **kwargs):
        pytest.fail("Diagnostic uploads must not mutate replay state or persist replays")

    monkeypatch.setattr(ftp_server, "_record_stream_event", unexpected)
    monkeypatch.setattr(ftp_server, "_set_source_active_staged_file", unexpected)
    monkeypatch.setattr(ftp_server, "persist_replay_upload", unexpected)
    if invalid == "oversize":
        monkeypatch.setattr(Path, "read_bytes", unexpected)
    with caplog.at_level("INFO", logger="app.services.ftp_server"):
        handler.on_file_received(str(diagnostic_file))

    assert not diagnostic_file.exists()
    assert not handler._session_replay_transfer_attempted
    rejected = invalid not in {None, "v2", "tcp", "lag"}
    assert ("Rejected diagnostic" in caplog.text) == rejected
    if not rejected:
        assert "source='wii-test' replay='Game_test.slp'" in caplog.text
        assert '"bytes_sent":1234' in caplog.text
    if invalid == "v2":
        assert '"tag":"ca110001"' in caplog.text
        assert '"rearms":1' in caplog.text
    if invalid == "tcp":
        assert '"mss_min":536' in caplog.text
        assert '"mss_after_raise":1240' in caplog.text
    if invalid == "lag":
        assert '"mode":"compressed"' in caplog.text
        assert '"max_comp_us":4500' in caplog.text


def test_diagnostic_stor_does_not_start_a_game(monkeypatch, tmp_path):
    from pyftpdlib.handlers import FTPHandler
    from app.services import ftp_server

    handler = ReplayFTPHandler.__new__(ReplayFTPHandler)
    handler.ftp_session = FTPSessionContext(1, 1, "ftpuser", "wii-test", {"public"}, "public", str(tmp_path))
    handler._session_seen_stor_file_keys = set()
    handler._session_stor_started_monotonic = {}
    handler._session_replay_transfer_attempted = False
    monkeypatch.setattr(ftp_server.settings, "FTP_STAGING_DIR", str(tmp_path))
    monkeypatch.setattr(FTPHandler, "ftp_STOR", lambda *args: None)

    def unexpected(*args, **kwargs):
        pytest.fail("Diagnostic STOR must not create a live game or start partial parsing")

    monkeypatch.setattr(ftp_server, "_record_stream_event", unexpected)
    monkeypatch.setattr(handler, "_start_live_partial_parse", unexpected)
    handler.ftp_STOR(str(tmp_path / "Game_test.slp.diag.json"))
    assert not handler._session_replay_transfer_attempted


def test_finalize_streamed_slp_raw_length():
    header = b"{U\x03raw[$U#l\x00\x00\x00\x00"
    raw = b"\x35\x1c\x36\x02\xf8\x37\x00"
    footer = b"U\x08metadata{U\x07startAtSU\x132011-10-08T07:07:09U\x08playedOnSU\x0anintendont}}"

    finalized = _finalize_streamed_slp_raw_length(header + raw + footer)

    assert finalized[11:15] == len(raw).to_bytes(4, "big")
    assert finalized[:11] == header[:11]
    assert finalized[15:] == raw + footer


def test_finalize_streamed_slp_raw_length_flags_missing_footer_as_truncated():
    header = b"{U\x03raw[$U#l\x00\x00\x00\x00"
    # A stream cut off mid-game: raw events but no metadata footer.
    with pytest.raises(TruncatedStreamError):
        _finalize_streamed_slp_raw_length(header + b"\x35\x1c\x36\x02" * 100)


def test_archive_view_replay_sidecar_as_slp_companion(monkeypatch, tmp_path):
    from app.core.config import settings
    from app.services.view_cache import archive_view_replay_bytes, archive_view_replay_sidecar_bytes

    monkeypatch.setattr(settings, "REPLAY_VIEW_ARCHIVE_DIR", str(tmp_path))
    folder = "uploads/public/source/2026/10/15"
    canonical_name = "replay.peppi.json.gz"
    slp_path = archive_view_replay_bytes(folder, canonical_name, ".slp", b"slp-bytes")
    sidecar_bytes = b'{"ubjson_hex":"7b7d"}'

    sidecar_path = archive_view_replay_sidecar_bytes(folder, canonical_name, ".slp", sidecar_bytes)

    assert slp_path is not None
    assert sidecar_path == slp_path.with_name("replay.slp.meta.json")
    assert sidecar_path.read_bytes() == sidecar_bytes


def test_quarantine_truncated_stream_writes_outside_the_library(monkeypatch, tmp_path):
    from app.services import ftp_server

    monkeypatch.setattr(ftp_server.settings, "REPLAY_TRUNCATED_DIR", str(tmp_path / "truncated"))
    payload = b"{U\x03raw[$U#l\x00\x00\x00\x00partial"

    saved = _quarantine_truncated_stream(source_name="NGPR/WII 07", original_name="Game_x.slp", data=payload)

    assert saved is not None
    assert saved.parent == tmp_path / "truncated" / "NGPR_WII_07"
    assert saved.name.endswith("_Game_x.slp")
    assert saved.read_bytes() == payload


def test_finalize_received_replay_quarantines_truncated_stream_and_marks_failed(monkeypatch, tmp_path, caplog):
    from app.services import ftp_server

    monkeypatch.setattr(ftp_server.settings, "REPLAY_TRUNCATED_DIR", str(tmp_path / "truncated"))
    persisted = []
    monkeypatch.setattr(ReplayFTPHandler, "_persist_replay_and_record", lambda self, **kw: persisted.append(kw))

    _reset_stream_state()
    source_name = "truncated-source"
    handler = ReplayFTPHandler.__new__(ReplayFTPHandler)
    handler.ftp_session = FTPSessionContext(
        user_id=1,
        token_id=1,
        username="ftpuser",
        source_name=source_name,
        repositories={"public"},
        repository_name="public",
        session_home=str(tmp_path),
    )
    handler.ftp_session.upload_session_id = _set_source_connection_state(source_name, "ftpuser", {"public"}, connected=True)

    with caplog.at_level("WARNING", logger="app.services.ftp_server"):
        handler._finalize_received_replay(
            original_name="Game_cut.slp",
            data=b"{U\x03raw[$U#l\x00\x00\x00\x00" + b"\x35" * 64,
            replay_metadata_override=None,
            stream_game_id=None,
            upload_started_at=None,
        )

    assert persisted == []
    quarantined = list((tmp_path / "truncated" / source_name).iterdir())
    assert len(quarantined) == 1 and quarantined[0].name.endswith("_Game_cut.slp")
    assert _get_source_state(source_name)["stream_phase"] == "failed"
    assert "[FTP][WARN] Truncated stream 'Game_cut.slp'" in caplog.text
    assert "Failed to finalize" not in caplog.text


def test_finalize_streamed_slp_raw_length_preserves_finalized_replay():
    data = b"{U\x03raw[$U#l\x00\x00\x00\x03abcU\x08metadata{U\x07startAtSU\x00}}"

    assert _finalize_streamed_slp_raw_length(data) is data


def test_finalize_streamed_slp_raw_length_requires_footer():
    data = b"{U\x03raw[$U#l\x00\x00\x00\x00abc"

    with pytest.raises(ValueError, match="missing its metadata footer"):
        _finalize_streamed_slp_raw_length(data)


def test_ftp_auth_accepts_username_and_collection_token(db_session, testing_session_local):
    repo = Repository(name="public", is_public=True)
    user = User(
        username="ftpuser",
        email="ftpuser@example.com",
        hashed_password="x",
        role="uploader",
        is_active=True,
    )
    user.repositories.append(repo)
    db_session.add_all([repo, user])
    db_session.flush()

    raw_token = "slp_collection_token"
    token = ApiToken(
        user_id=user.id,
        collection_name="wii",
        token_prefix=raw_token[:12],
        token_hash=hashlib.sha256(raw_token.encode("utf-8")).hexdigest(),
    )
    token.repositories.append(repo)
    db_session.add(token)
    db_session.commit()

    ctx = _authenticate_ftp_credentials("ftpuser", raw_token, session_factory=testing_session_local)
    assert ctx.user_id == user.id
    assert ctx.token_id == token.id
    assert ctx.repositories == {"public"}


def test_ftp_auth_rejects_wrong_token_or_role(db_session, testing_session_local):
    repo = Repository(name="public", is_public=True)
    user = User(
        username="notuploader",
        email="notuploader@example.com",
        hashed_password="x",
        role="user",
        is_active=True,
    )
    user.repositories.append(repo)
    db_session.add_all([repo, user])
    db_session.flush()

    raw_token = "slp_bad_role"
    token = ApiToken(
        user_id=user.id,
        collection_name="wii",
        token_prefix=raw_token[:12],
        token_hash=hashlib.sha256(raw_token.encode("utf-8")).hexdigest(),
    )
    token.repositories.append(repo)
    db_session.add(token)
    db_session.commit()

    with pytest.raises(AuthenticationFailed):
        _authenticate_ftp_credentials("notuploader", raw_token, session_factory=testing_session_local)

    user.role = "uploader"
    db_session.add(user)
    db_session.commit()

    with pytest.raises(AuthenticationFailed):
        _authenticate_ftp_credentials("notuploader", "wrong-token", session_factory=testing_session_local)


def test_source_token_authorizer_replaces_home_for_reused_username(monkeypatch, tmp_path):
    authorizer = SourceTokenAuthorizer()

    old_home = tmp_path / "old-session-home"
    new_home = tmp_path / "new-session-home"
    old_home.mkdir()
    new_home.mkdir()

    first_context = FTPSessionContext(
        user_id=1,
        token_id=10,
        username="agiera",
        source_name="NGPR-WII-07",
        repositories={"New Game Plus Revival"},
        repository_name="New Game Plus Revival",
        session_home=str(old_home),
    )
    second_context = FTPSessionContext(
        user_id=1,
        token_id=11,
        username="agiera",
        source_name="NGPR-WII-07",
        repositories={"New Game Plus Revival"},
        repository_name="New Game Plus Revival",
        session_home=str(new_home),
    )

    calls = iter([first_context, second_context])
    monkeypatch.setattr(
        "app.services.ftp_server._authenticate_ftp_credentials",
        lambda username, token_value, session_factory=None: next(calls),
    )
    homes = iter([str(old_home), str(new_home)])
    monkeypatch.setattr(
        "app.services.ftp_server._prepare_session_home",
        lambda username, source_name, repositories: next(homes),
    )

    authorizer.validate_authentication("agiera", "token-1", handler=None)
    authorizer.validate_authentication("agiera", "token-2", handler=None)

    assert authorizer.get_home_dir("agiera") == str(new_home)


def _encode_len_prefixed_ascii(value: str) -> bytes:
    raw = value.encode("ascii")
    return bytes((ord("U"), len(raw))) + raw


def _encode_ubjson_object(payload: dict[str, object]) -> bytes:
    out = bytearray(b"{")
    for key, value in payload.items():
        out.extend(_encode_len_prefixed_ascii(key))
        if isinstance(value, dict):
            out.extend(_encode_ubjson_object(value))
        elif isinstance(value, str):
            out.append(ord("S"))
            out.extend(_encode_len_prefixed_ascii(value))
        else:
            raise AssertionError("test UBJSON helper only supports dict and str")
    out.append(ord("}"))
    return bytes(out)


def test_decode_site_slpmeta_ubjson_golden_payload():
    # Payload mirrors Wii controller metadata shape, keyed by controller port 0..3.
    ubj_payload = _encode_ubjson_object(
        {
            "0": {
                "nametag": "TAG0",
                "name": "Display Zero",
                "slippi": "ZERO#001",
                "smashgg": "startgg-user-0",
                "parrygg": "parry-user-0",
                "firmware": "1.2.3",
            },
            "2": {
                "nametag": "TAG2",
                "name": "Display Two",
                "slippi": "TWO#222",
                "smashgg": "startgg-user-2",
                "parrygg": "parry-user-2",
                "firmware": "9.9.9",
            },
        }
    )

    normalized = _decode_site_slpmeta_ubjson(ubj_payload)

    assert normalized == {
        "players": [
            {
                "port": 1,
                "tag": "TAG0",
                "display_name": "Display Zero",
                "slippi_code": "ZERO#001",
                "startgg_id": "startgg-user-0",
                "parrygg_id": "parry-user-0",
                "firmware": "1.2.3",
            },
            {
                "port": 3,
                "tag": "TAG2",
                "display_name": "Display Two",
                "slippi_code": "TWO#222",
                "startgg_id": "startgg-user-2",
                "parrygg_id": "parry-user-2",
                "firmware": "9.9.9",
            },
        ]
    }


def test_normalize_metadata_override_payload_infers_ports_from_player_list_order():
    payload = {
        "stage": "31",
        "players": [
            {"display_name": "Port 1 by position", "slippi_code": "P1#111"},
            {"display_name": "Port 2 by position", "slippi_code": "P2#222"},
        ],
    }

    normalized = _normalize_metadata_override_payload(payload)

    assert normalized["stage"] == 31
    assert normalized["players"][0]["port"] == 1
    assert normalized["players"][0]["display_name"] == "Port 1 by position"
    assert normalized["players"][1]["port"] == 2
    assert normalized["players"][1]["display_name"] == "Port 2 by position"


def test_normalize_metadata_override_payload_infers_ports_from_object_keys():
    payload = {
        "players": {
            "0": {"tag": "P1", "slippi_code": "ONE#001"},
            "2": {"tag": "P3", "slippi_code": "THREE#003"},
        }
    }

    normalized = _normalize_metadata_override_payload(payload)

    assert [player["port"] for player in normalized["players"]] == [1, 3]


def test_source_metadata_override_round_trip(db_session, testing_session_local):
    payload = {
        "players": [
            {
                "port": 1,
                "display_name": "Preview One",
                "tag": "P1",
                "slippi_code": "PREV#001",
                "firmware": "1.0.0",
            }
        ]
    }

    _store_source_metadata_override("test-source", payload, session_factory=testing_session_local)

    stored = db_session.scalar(select(SourceMetadata).where(SourceMetadata.source_name == "test-source"))
    assert stored is not None
    assert stored.metadata_override == payload
    assert _load_source_metadata_override("test-source", session_factory=testing_session_local) == payload

    _clear_source_metadata_override("test-source", session_factory=testing_session_local)
    assert db_session.scalar(select(SourceMetadata).where(SourceMetadata.source_name == "test-source")) is None


def test_take_next_source_metadata_override_consumes_stored_override_once(db_session, testing_session_local):
    payload = {
        "players": [
            {
                "port": 1,
                "display_name": "Preview One",
                "slippi_code": "PREV#001",
            }
        ]
    }

    _store_source_metadata_override("test-source", payload, session_factory=testing_session_local)

    assert _take_next_source_metadata_override("test-source", None, session_factory=testing_session_local) == payload
    assert _load_source_metadata_override("test-source", session_factory=testing_session_local) is None
    assert _take_next_source_metadata_override("test-source", None, session_factory=testing_session_local) is None


def test_take_next_source_metadata_override_prefers_explicit_sidecar_and_clears_stored_override(
    db_session,
    testing_session_local,
):
    stored_payload = {"players": [{"port": 1, "display_name": "Old Sidecar"}]}
    explicit_payload = {"players": [{"port": 1, "display_name": "New Sidecar"}]}

    _store_source_metadata_override("test-source", stored_payload, session_factory=testing_session_local)

    assert (
        _take_next_source_metadata_override("test-source", explicit_payload, session_factory=testing_session_local)
        == explicit_payload
    )
    assert _load_source_metadata_override("test-source", session_factory=testing_session_local) is None


def test_stream_preview_merges_controller_and_slippi_metadata():
    source_name = "merge-source"

    _reset_stream_state()

    _set_source_connection_state(source_name, "ftpuser", {"public"}, connected=True)
    _set_source_player_preview(
        source_name,
        [
            {
                "port": 1,
                "display_name": "Controller Name",
                "tag": "CTRL",
                "firmware": "1.2.3",
            }
        ],
    )
    _set_source_player_preview(
        source_name,
        [
            {
                "port": 1,
                "slippi_code": "CTRL#001",
            }
        ],
        stage=31,
    )

    state = _get_source_state(source_name)

    assert state["stage_preview"] == 31
    assert len(state["player_preview"]) == 1
    merged = state["player_preview"][0]
    assert merged["port"] == 1
    assert merged["display_name"] == "Controller Name"
    assert merged["tag"] == "CTRL"
    assert merged["firmware"] == "1.2.3"
    assert merged["slippi_code"] == "CTRL#001"


def test_stream_preview_carries_slippi_character_and_cpu():
    source_name = "slp-preview-source"

    _reset_stream_state()

    _set_source_connection_state(source_name, "ftpuser", {"public"}, connected=True)
    # Seed a controller-only human (as the sidecar/on_login would).
    _set_source_player_preview(
        source_name,
        [{"port": 1, "display_name": "Human", "slippi_code": "HUM#001"}],
    )
    # Partial-SLP parse adds character/type/is_cpu for the human and the CPU on port 3,
    # so the live preview matches the completed row.
    _set_source_player_preview(
        source_name,
        [
            {"port": 1, "connect_code": "HUM#001", "character_id": 9, "type": 0, "is_cpu": False},
            {"port": 3, "character_id": 2, "type": 1, "is_cpu": True},
        ],
        stage=8,
    )

    state = _get_source_state(source_name)

    preview_by_port = {player["port"]: player for player in state["player_preview"]}
    assert state["stage_preview"] == 8
    assert set(preview_by_port) == {1, 3}
    assert preview_by_port[1]["display_name"] == "Human"
    assert preview_by_port[1]["character_id"] == 9
    assert preview_by_port[1]["is_cpu"] is False
    assert preview_by_port[3]["character_id"] == 2
    assert preview_by_port[3]["type"] == 1
    assert preview_by_port[3]["is_cpu"] is True


def test_stream_preview_enrich_only_omits_sidecar_only_players():
    source_name = "enrich-only-source"

    _reset_stream_state()

    _set_source_connection_state(source_name, "ftpuser", {"public"}, connected=True)
    # SLP metadata defines the roster: a human on port 1 and a CPU on port 3.
    _set_source_player_preview(
        source_name,
        [
            {"port": 1, "display_name": "Human", "character_id": 9, "type": 0, "is_cpu": False},
            {"port": 3, "character_id": 2, "type": 1, "is_cpu": True},
        ],
        stage=8,
    )
    # Sidecar enriches port 1 (firmware) and also carries a port-2 player that is
    # NOT in the SLP roster; enrich_only must drop the sidecar-only port.
    _set_source_player_preview(
        source_name,
        [
            {"port": 1, "firmware": "1.2.3"},
            {"port": 2, "display_name": "Sidecar Ghost", "firmware": "9.9.9"},
        ],
        enrich_only=True,
    )

    state = _get_source_state(source_name)

    preview_by_port = {player["port"]: player for player in state["player_preview"]}
    # Only the SLP-roster ports remain; the sidecar-only port 2 is omitted.
    assert set(preview_by_port) == {1, 3}
    # Port 1 keeps its SLP fields and gains the sidecar firmware.
    assert preview_by_port[1]["display_name"] == "Human"
    assert preview_by_port[1]["character_id"] == 9
    assert preview_by_port[1]["firmware"] == "1.2.3"
    # Port 3 is untouched by the sidecar.
    assert preview_by_port[3]["character_id"] == 2
    assert preview_by_port[3]["is_cpu"] is True


def test_stream_preview_sidecar_before_slp_roster_enriches_when_roster_lands():
    source_name = "sidecar-first-source"

    _reset_stream_state()

    _set_source_connection_state(source_name, "ftpuser", {"public"}, connected=True)
    # Real-world ordering: the sidecar (.meta.json) is uploaded before the .slp,
    # so its enrichment arrives while the roster is still empty.
    _set_source_player_preview(
        source_name,
        [
            {"port": 1, "firmware": "1.2.3"},
            {"port": 2, "display_name": "Sidecar Ghost", "firmware": "9.9.9"},
        ],
        enrich_only=True,
    )

    state = _get_source_state(source_name)
    preview_by_port = {player["port"]: player for player in state["player_preview"]}
    # Before the SLP roster lands, sidecar data is buffered but does not seed a
    # temporary live preview. The row should wait for parsed SLP metadata.
    assert preview_by_port == {}

    # The partial-SLP parse then lands the roster; the earlier sidecar firmware
    # must now fill in on the matching port without keeping the sidecar-only port.
    _set_source_player_preview(
        source_name,
        [
            {"port": 1, "display_name": "Human", "character_id": 9, "type": 0, "is_cpu": False},
            {"port": 3, "character_id": 2, "type": 1, "is_cpu": True},
        ],
        stage=8,
    )

    state = _get_source_state(source_name)

    preview_by_port = {player["port"]: player for player in state["player_preview"]}
    assert set(preview_by_port) == {1, 3}
    assert preview_by_port[1]["display_name"] == "Human"
    assert preview_by_port[1]["character_id"] == 9
    assert preview_by_port[1]["firmware"] == "1.2.3"
    assert preview_by_port[3]["character_id"] == 2


def test_stream_preview_sidecar_seeds_baked_identity_fields_before_slp_roster():
    source_name = "baked-sidecar-source"

    _reset_stream_state()

    _set_source_connection_state(source_name, "ftpuser", {"public"}, connected=True)
    _set_source_player_preview(
        source_name,
        [
            {
                "port": 1,
                "name": "Test User1",
                "nametag": "TEST1",
                "slippi": "TEST#001",
                "firmware": "1.0.0",
            },
            {
                "port": 4,
                "name": "Test User4",
                "nametag": "TEST4",
                "slippi": "TEST#004",
                "firmware": "1.0.0",
            },
        ],
        enrich_only=True,
    )

    state = _get_source_state(source_name)

    assert state["player_preview"] == []
    assert state["pending_enrichment"][1]["display_name"] == "Test User1"
    assert state["pending_enrichment"][1]["tag"] == "TEST1"
    assert state["pending_enrichment"][1]["slippi_code"] == "TEST#001"
    assert state["pending_enrichment"][4]["display_name"] == "Test User4"
    assert state["pending_enrichment"][4]["tag"] == "TEST4"
    assert state["pending_enrichment"][4]["slippi_code"] == "TEST#004"


def test_stream_preview_slp_roster_overrides_seeded_sidecar_identity_fields_but_keeps_firmware():
    source_name = "baked-sidecar-overridden-source"

    _reset_stream_state()

    _set_source_connection_state(source_name, "ftpuser", {"public"}, connected=True)
    _set_source_player_preview(
        source_name,
        [
            {
                "port": 1,
                "name": "Test User1",
                "nametag": "TEST1",
                "slippi": "TEST#001",
                "firmware": "1.0.0",
            }
        ],
        enrich_only=True,
    )

    _set_source_player_preview(
        source_name,
        [
            {
                "port": 1,
                "display_name": "Real Player",
                "connect_code": "REAL#777",
                "character_id": 9,
                "type": 0,
                "is_cpu": False,
            }
        ],
        stage=31,
    )

    state = _get_source_state(source_name)

    preview = state["player_preview"][0]
    assert state["stage_preview"] == 31
    assert preview["display_name"] == "Real Player"
    assert preview["slippi_code"] == "REAL#777"
    assert preview["firmware"] == "1.0.0"
    assert preview["character_id"] == 9


def test_stream_phase_marks_ended_as_completion():
    source_name = "phase-source"

    _reset_stream_state()

    _set_source_connection_state(source_name, "ftpuser", {"public"}, connected=True)
    _record_stream_event(source_name, "ftpuser", "public", "", "started")
    _record_stream_event(source_name, "ftpuser", "public", "a.slp", "controller_metadata")
    _record_stream_event(source_name, "ftpuser", "public", "a.slp", "slippi_file_metadata")
    _record_stream_event(source_name, "ftpuser", "public", "a.slp", "ended")

    state = _get_source_state(source_name)

    assert state["stream_phase"] == "ended"
    assert state["last_completed_at"] is not None


def test_parsed_slippi_filename_helper():
    assert _is_parsed_slippi_filename("abc.peppi.json.gz") is True
    assert _is_parsed_slippi_filename("abc.slp") is False


def test_get_stream_events_since_returns_incremental_ordered_events():
    source_name = "events-source"

    _reset_stream_state()

    _set_source_connection_state(source_name, "ftpuser", {"public"}, connected=True)
    _record_stream_event(source_name, "ftpuser", "public", "", "started")
    _record_stream_event(source_name, "ftpuser", "public", "a.meta.json", "controller_metadata")
    _record_stream_event(source_name, "ftpuser", "public", "a.slp", "ended")

    all_events = get_stream_events_since(0, {source_name})
    assert len(all_events) >= 3
    assert [event["status"] for event in all_events[-3:]] == ["started", "controller_metadata", "ended"]

    first_cursor = int(all_events[-2]["event_id"])
    tail_events = get_stream_events_since(first_cursor, {source_name})
    assert len(tail_events) >= 1
    assert tail_events[-1]["status"] == "ended"


def test_prepare_session_home_is_stable_per_source(monkeypatch, tmp_path):
    monkeypatch.setattr("app.services.ftp_server.settings.FTP_STAGING_DIR", str(tmp_path))

    first_home = _prepare_session_home("agiera", "WII-01", {"public"})
    resumed_home = _prepare_session_home("agiera", "WII-01", {"public"})
    second_home = _prepare_session_home("agiera", "WII-02", {"public"})

    assert first_home == resumed_home
    assert first_home != second_home
    assert Path(first_home).exists()
    assert Path(second_home).exists()
    assert (Path(first_home) / "public").exists()
    assert (Path(second_home) / "public").exists()


def test_stale_session_timeout_does_not_clobber_newer_session(monkeypatch, tmp_path):
    from pyftpdlib.handlers import FTPHandler
    from app.services import ftp_server

    _reset_stream_state()
    source_name = "wii-stale"
    old_home = tmp_path / "old"
    new_home = tmp_path / "new"
    (old_home / "public").mkdir(parents=True)
    (new_home / "public").mkdir(parents=True)
    old_file = old_home / "public" / "old.slp"
    new_file = new_home / "public" / "new.slp"
    old_file.write_bytes(b"partial")

    monkeypatch.setattr(ftp_server.settings, "FTP_STAGING_DIR", str(tmp_path))
    monkeypatch.setattr(FTPHandler, "ftp_STOR", lambda *args: None)
    monkeypatch.setattr(FTPHandler, "on_disconnect", lambda *args: None)

    old_sid = _set_source_connection_state(source_name, "ftpuser", {"public"}, connected=True)
    old_handler = ReplayFTPHandler.__new__(ReplayFTPHandler)
    old_handler.ftp_session = FTPSessionContext(1, 1, "ftpuser", source_name, {"public"}, "public", str(old_home), old_sid)
    old_handler._session_transfer_attempted = False
    old_handler._session_replay_transfer_attempted = False
    old_handler._session_started_event_emitted = False
    old_handler._session_seen_stor_file_keys = set()
    old_handler._session_upload_context_by_file_key = {}
    old_handler._session_stor_started_monotonic = {}
    old_handler._partial_parse_stop = None
    old_handler._partial_parse_resolved = None
    old_handler.authorizer = type("Auth", (), {"clear_context": lambda *a: None})()
    monkeypatch.setattr(old_handler, "_start_live_partial_parse", lambda *a, **k: None)
    old_handler.ftp_STOR(str(old_file))

    new_sid = _set_source_connection_state(source_name, "ftpuser", {"public"}, connected=True)
    new_handler = ReplayFTPHandler.__new__(ReplayFTPHandler)
    new_handler.ftp_session = FTPSessionContext(1, 1, "ftpuser", source_name, {"public"}, "public", str(new_home), new_sid)
    new_handler._session_transfer_attempted = False
    new_handler._session_replay_transfer_attempted = False
    new_handler._session_started_event_emitted = False
    new_handler._session_seen_stor_file_keys = set()
    new_handler._session_upload_context_by_file_key = {}
    new_handler._session_stor_started_monotonic = {}
    new_handler._partial_parse_stop = None
    new_handler._partial_parse_resolved = None
    monkeypatch.setattr(new_handler, "_start_live_partial_parse", lambda *a, **k: None)
    new_handler.ftp_STOR(str(new_file))

    # Stale session times out and disconnects after new session already started.
    old_handler.on_incomplete_file_received(str(old_file))
    old_handler.on_disconnect()

    latest = _get_source_state(source_name)
    assert latest["upload_session_id"] == new_sid
    assert latest["connected"] is True
    assert latest["active_staged_path"] == str(new_file)
    assert latest["stream_phase"] == "started"

    events = get_stream_events_since(0, {source_name})
    by_status = {ev["status"]: ev for ev in events}
    assert by_status["incomplete"]["upload_session_id"] == old_sid
    assert by_status["abandoned"]["upload_session_id"] == old_sid


def _make_watchdog_handler(**overrides):
    from app.services.ftp_server import StallWatchdogDTPHandler

    handler = StallWatchdogDTPHandler.__new__(StallWatchdogDTPHandler)
    handler.tot_bytes_sent = 0
    handler.tot_bytes_received = 0
    handler._lastdata = 0
    handler._last_progress = time.monotonic()
    handler.timeout = 15.0
    handler.stall_limit_seconds = 75.0
    handler._resp = ()
    handler.closed = []

    class FakeCmdChannel:
        def __init__(self):
            self.close_when_done_calls = 0

        def close_when_done(self):
            self.close_when_done_calls += 1

    handler.cmd_channel = FakeCmdChannel()
    handler.close = lambda: handler.closed.append(True)
    for key, value in overrides.items():
        setattr(handler, key, value)
    return handler


def test_stall_watchdog_leaves_recent_progress_alone():
    handler = _make_watchdog_handler(_last_progress=time.monotonic() - 30)
    handler.handle_timeout()
    assert handler.closed == []
    assert handler.cmd_channel.close_when_done_calls == 0


def test_stall_watchdog_kicks_after_silence_limit():
    handler = _make_watchdog_handler(_last_progress=time.monotonic() - 80)
    handler.handle_timeout()
    assert handler.closed == [True]
    assert handler.cmd_channel.close_when_done_calls == 1
    assert handler._resp[0].startswith("421")


def test_stall_watchdog_counts_late_arriving_bytes_as_progress():
    handler = _make_watchdog_handler(
        _last_progress=time.monotonic() - 200,
        tot_bytes_received=1234,
    )
    handler.handle_timeout()
    assert handler.closed == []
    assert handler._lastdata == 1234
    # The silence timer restarts, so a later kick needs a full new stall window.
    assert time.monotonic() - handler._last_progress < 1


def test_replay_handler_uses_stall_watchdog_dtp_handler():
    from app.services.ftp_server import StallWatchdogDTPHandler

    assert ReplayFTPHandler.dtp_handler is StallWatchdogDTPHandler


def test_stall_watchdog_init_schedules_check_interval(monkeypatch):
    from app.core.config import settings
    from app.services.ftp_server import StallWatchdogDTPHandler

    scheduled = []

    class FakeIOLoop:
        READ = 1

        def register(self, fd, instance, events):
            pass

        def modify(self, fd, events):
            pass

        def unregister(self, fd):
            pass

        def call_every(self, seconds, callback, _errback=None):
            scheduled.append((seconds, callback, _errback))
            return object()

    class FakeCmdChannel:
        def __init__(self):
            self.ioloop = FakeIOLoop()
            self.log = lambda *a, **kw: None
            self.log_exception = lambda *a, **kw: None

    def instantiate_with_socket():
        s1, s2 = socket.socketpair()
        try:
            return StallWatchdogDTPHandler(s1, FakeCmdChannel())
        finally:
            s1.close()
            s2.close()

    handler = instantiate_with_socket()
    assert scheduled[0][0] == settings.FTP_DATA_CHECK_INTERVAL_SECONDS
    assert handler.timeout == settings.FTP_DATA_CHECK_INTERVAL_SECONDS
    assert scheduled[0][0] != 300

    monkeypatch.setattr(settings, "FTP_DATA_CHECK_INTERVAL_SECONDS", 9.0)
    scheduled.clear()
    handler2 = instantiate_with_socket()
    assert scheduled[0][0] == 9.0
    assert handler2.timeout == 9.0


def test_player_preview_pinned_to_upload_session_id():
    _reset_stream_state()
    source_name = "wii-pinned"
    replay_sid = _set_source_connection_state(source_name, "ftpuser", {"public"}, connected=True)
    diag_sid = _set_source_connection_state(source_name, "ftpuser", {"public"}, connected=True)

    _set_source_player_preview(
        source_name,
        [{"port": 1, "display_name": "BonkCushy", "character_id": 12}],
        stage=8,
        upload_session_id=replay_sid,
    )

    replay_row = stream_state.get_connection(replay_sid)
    diag_row = stream_state.get_connection(diag_sid)
    assert replay_row is not None
    assert diag_row is not None
    assert replay_row["stage_preview"] == 8
    assert replay_row["player_preview"][0]["display_name"] == "BonkCushy"
    assert diag_row["stage_preview"] is None
    assert diag_row["player_preview"] == []


def test_auxiliary_only_session_dropped_on_disconnect(monkeypatch, tmp_path):
    from pyftpdlib.handlers import FTPHandler

    _reset_stream_state()
    source_name = "wii-diag-only"
    diag_home = tmp_path / "diag"
    (diag_home / "public").mkdir(parents=True)
    diag_file = diag_home / "public" / "Game_001.slp.diag.json"
    diag_file.write_text("{}")

    monkeypatch.setattr(FTPHandler, "on_disconnect", lambda *args: None)

    diag_sid = _set_source_connection_state(source_name, "ftpuser", {"public"}, connected=True)
    handler = ReplayFTPHandler.__new__(ReplayFTPHandler)
    handler.ftp_session = FTPSessionContext(1, 1, "ftpuser", source_name, {"public"}, "public", str(diag_home), diag_sid)
    handler._session_transfer_attempted = True
    handler._session_replay_transfer_attempted = False
    handler._session_started_event_emitted = False
    handler._session_seen_stor_file_keys = {"Game_001.slp.diag.json"}
    handler._session_upload_context_by_file_key = {}
    handler._session_stor_started_monotonic = {}
    handler._pending_metadata_by_replay_name = {}
    handler._pending_metadata_sidecar_bytes_by_replay_name = {}
    handler._partial_parse_stop = None
    handler._partial_parse_resolved = None
    handler.authorizer = type("Auth", (), {"clear_context": lambda *a: None})()

    handler.on_file_received(str(diag_file))
    handler.on_disconnect()

    assert stream_state.get_connection(diag_sid) is None
    snapshot = stream_state.get_stream_status_snapshot({source_name})
    assert snapshot["sources"] == []


def test_on_disconnect_preserves_resumable_session_home_and_retained_slpz(monkeypatch, tmp_path):
    from pyftpdlib.handlers import FTPHandler

    _reset_stream_state()
    source_name = "wii-resume-disconnect"
    session_home = tmp_path / "resumable" / "abc"
    repo_dir = session_home / "public"
    repo_dir.mkdir(parents=True)
    partial_slpz = repo_dir / "Game_partial.slpz"
    partial_slpz.write_bytes(b"partial-compressed-slpz")

    monkeypatch.setattr(FTPHandler, "on_disconnect", lambda *args: None)

    sid = _set_source_connection_state(source_name, "ftpuser", {"public"}, connected=True)
    handler = ReplayFTPHandler.__new__(ReplayFTPHandler)
    handler.ftp_session = FTPSessionContext(1, 1, "ftpuser", source_name, {"public"}, "public", str(session_home), sid)
    handler._session_transfer_attempted = True
    handler._session_replay_transfer_attempted = True
    handler._session_started_event_emitted = True
    handler._session_seen_stor_file_keys = set()
    handler._session_upload_context_by_file_key = {}
    handler._session_stor_started_monotonic = {}
    handler._pending_metadata_by_replay_name = {}
    handler._pending_metadata_sidecar_bytes_by_replay_name = {}
    handler._partial_parse_stop = None
    handler._partial_parse_resolved = None
    handler.authorizer = type("Auth", (), {"clear_context": lambda *a: None})()

    handler.on_disconnect()

    assert session_home.exists()
    assert partial_slpz.read_bytes() == b"partial-compressed-slpz"
    row = stream_state.get_connection(sid)
    assert row is not None
    assert row["connected"] is False
    assert row["stream_phase"] == "abandoned"
