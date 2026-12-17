import io
import json
import random
import struct
import zlib
from pathlib import Path

from app.services import ftp_server, stream_state
from app.services.ftp_server import FTPSessionContext, ReplayFTPHandler, StallWatchdogDTPHandler, _decode_slpz_upload
from app.services.slpz import (
    DELTA_FIRST_BYTE,
    DELTA_MAX_PAYLOAD,
    HEADER_LEN,
    SlpzDecodingFile,
    decode_slpz,
)

HEADER = b"{U\x03raw[$U#l\x00\x00\x00\x00"
FOOTER = b"U\x08metadata{U\x07startAtSU\x142026-11-04T00:00:00Z}}"


def _event_sizes(pre: int = 0x40, post: int = 0x54) -> dict[int, int]:
    return {0x36: 0x1A0, 0x37: pre, 0x38: post, 0x39: 0x0A, 0x3A: 0x0C, 0x3B: 0x2C, 0x3C: 0x08}


def _synthetic_slp(frames: int = 120, *, pre: int = 0x40, post: int = 0x54, seed: int = 1) -> bytes:
    rng = random.Random(seed)
    sizes = _event_sizes(pre, post)
    table = b"".join(struct.pack(">BH", cmd, size) for cmd, size in sizes.items())
    raw = bytearray([0x35, len(table) + 1]) + table
    raw += bytes([0x36]) + bytes(rng.randrange(256) for _ in range(sizes[0x36]))
    state = {key: bytearray(rng.randrange(256) for _ in range(64)) for key in [(p, f) for p in (0, 1) for f in (0, 1)]}
    for frame in range(-123, -123 + frames):
        raw += bytes([0x3A]) + struct.pack(">i", frame) + bytes(sizes[0x3A] - 4)
        for cmd in (0x37, 0x38):
            for (player, follower), noise in state.items():
                payload = bytearray(sizes[cmd])
                payload[0:4] = struct.pack(">i", frame)
                payload[4], payload[5] = player, follower
                for i in range(DELTA_FIRST_BYTE, len(payload)):
                    payload[i] = noise[i % len(noise)]
                noise[rng.randrange(len(noise))] = rng.randrange(256)
                raw += bytes([cmd]) + payload
        if frame % 7 == 0:
            raw += bytes([0x3B]) + bytes(rng.randrange(256) for _ in range(sizes[0x3B]))
        raw += bytes([0x3C]) + struct.pack(">ii", frame, frame)
    return HEADER + bytes(raw) + FOOTER


def _delta_encode(slp: bytes) -> bytes:
    """Reference encoder transform; mirrors kernel/SlippiCompress.c."""
    out = bytearray(slp[:HEADER_LEN])
    raw = slp[HEADER_LEN:]
    assert raw[0] == 0x35
    sizes = {0x35: raw[1]}
    for j in range(2, 1 + raw[1], 3):
        sizes[raw[j]] = (raw[j + 1] << 8) | raw[j + 2]
    prev: dict[int, bytes] = {}
    prev_frame = {0x37: bytes(4), 0x38: bytes(4)}
    pos = 0
    while pos < len(raw):
        cmd = raw[pos]
        size = sizes.get(cmd)
        if not size:
            out += raw[pos:]
            break
        payload = bytearray(raw[pos + 1:pos + 1 + size])
        original = bytes(payload)
        if cmd in (0x37, 0x38):
            for i in range(4):
                payload[i] ^= prev_frame[cmd][i]
            prev_frame[cmd] = original[:4]
        if cmd in (0x37, 0x38) and size <= DELTA_MAX_PAYLOAD and payload[4] < 4 and payload[5] < 2:
            slot = (cmd - 0x37) * 8 + payload[4] * 2 + payload[5]
            if slot in prev:
                for i in range(DELTA_FIRST_BYTE, size):
                    payload[i] ^= prev[slot][i]
            prev[slot] = original
        out += bytes([cmd]) + payload
        pos += 1 + size
    return bytes(out)


def _encode_slpz(slp: bytes, chunk: int = 2000) -> bytes:
    transformed = _delta_encode(slp)
    comp = zlib.compressobj(6, zlib.DEFLATED, -12, 8, zlib.Z_FIXED)
    out = bytearray()
    for i in range(0, len(transformed), chunk):
        out += comp.compress(transformed[i:i + chunk]) + comp.flush(zlib.Z_SYNC_FLUSH)
    return bytes(out + comp.flush())


def test_slpz_round_trips_and_compresses():
    slp = _synthetic_slp()
    encoded = _encode_slpz(slp)

    assert decode_slpz(encoded) == slp
    assert len(encoded) * 3 < len(slp)


def test_delta_transform_changes_player_frames():
    slp = _synthetic_slp(frames=4)
    assert _delta_encode(slp) != slp


def test_slpz_decodes_across_arbitrary_chunk_boundaries():
    slp = _synthetic_slp(frames=40, seed=7)
    encoded = _encode_slpz(slp, chunk=777)
    rng = random.Random(3)
    sink = io.BytesIO()
    sink.name = "Game_x.slp"
    writer = SlpzDecodingFile(sink)
    pos = 0
    while pos < len(encoded):
        step = rng.randrange(1, 64)
        writer.write(encoded[pos:pos + step])
        pos += step
    data = sink.getvalue()
    writer.close()

    assert data == slp
    assert writer.decoder.complete


def test_oversized_frame_payloads_pass_through_without_delta():
    slp = _synthetic_slp(frames=10, post=DELTA_MAX_PAYLOAD + 4)
    assert decode_slpz(_encode_slpz(slp)) == slp


def test_truncated_slpz_keeps_decoded_prefix():
    slp = _synthetic_slp(frames=60)
    encoded = _encode_slpz(slp, chunk=1000)
    sink = io.BytesIO()
    sink.name = "Game_cut.slp"
    writer = SlpzDecodingFile(sink)
    writer.write(encoded[: len(encoded) // 2])
    decoded = sink.getvalue()

    assert decoded and slp.startswith(decoded)
    assert not writer.decoder.complete


def test_slpz_upload_decode_reports_incomplete_until_final_block():
    slp = _synthetic_slp(frames=60)
    encoded = _encode_slpz(slp, chunk=1000)
    incomplete, is_complete = _decode_slpz_upload(encoded[:-4])

    assert slp.startswith(incomplete)
    assert not is_complete

    complete, is_complete = _decode_slpz_upload(encoded)
    assert complete == slp
    assert is_complete


def test_interrupted_slpz_upload_can_resume_from_retained_staging_file(monkeypatch, tmp_path):
    encoded = _encode_slpz(_synthetic_slp(frames=8))
    partial = encoded[:-8]
    staged_path = tmp_path / "Game_resume.slpz"
    staged_path.write_bytes(partial)

    handler = ReplayFTPHandler.__new__(ReplayFTPHandler)
    handler.ftp_session = FTPSessionContext(
        1, 1, "ftpuser", "wii-test", {"public"}, "public", str(tmp_path)
    )
    handler._session_seen_stor_file_keys = {staged_path.name}
    handler._session_upload_context_by_file_key = {}
    handler._session_stor_started_monotonic = {}
    handler._session_replay_transfer_attempted = False
    handler._session_transfer_attempted = False
    handler._partial_parse_stop = None
    handler._partial_parse_resolved = None
    handler._pending_metadata_by_replay_name = {}
    handler._pending_metadata_sidecar_bytes_by_replay_name = {}
    handler._stop_live_partial_parse = lambda: None
    completed = []
    handler._finalize_received_replay = lambda **kwargs: completed.append(kwargs)

    monkeypatch.setattr(ftp_server, "_set_source_active_staged_file", lambda *a, **k: None)
    monkeypatch.setattr(ftp_server, "_record_stream_event", lambda **kwargs: None)
    monkeypatch.setattr(
        ftp_server.threading,
        "Thread",
        lambda *, target, kwargs, daemon: _ImmediateThread(target, kwargs),
    )

    handler.on_incomplete_file_received(str(staged_path))
    assert staged_path.read_bytes() == partial

    # FTP REST + STOR appends to the retained file at the server-reported size.
    with staged_path.open("ab") as resumed:
        resumed.write(encoded[len(partial):])
    handler._session_seen_stor_file_keys = {staged_path.name}
    handler.on_file_received(str(staged_path))

    assert completed[0]["original_name"] == "Game_resume.slp"
    assert completed[0]["data"] == _synthetic_slp(frames=8)
    assert not staged_path.exists()


class _ImmediateThread:
    def __init__(self, target, kwargs):
        self._target = target
        self._kwargs = kwargs

    def start(self):
        self._target(**self._kwargs)


def test_corrupt_slpz_marks_failed_without_raising(caplog):
    sink = io.BytesIO()
    sink.name = "Game_bad.slp"
    writer = SlpzDecodingFile(sink)
    with caplog.at_level("ERROR", logger="app.services.slpz"):
        assert writer.write(b"\xff" * 32) == 32
        writer.write(b"\x00" * 8)
        writer.close()

    assert writer.failed
    assert writer.closed
    assert "Corrupt slpz stream" in caplog.text


def test_stor_slpz_keeps_compressed_upload_resumable(monkeypatch, tmp_path):
    from pyftpdlib.handlers import FTPHandler

    handler = ReplayFTPHandler.__new__(ReplayFTPHandler)
    handler.ftp_session = FTPSessionContext(1, 1, "ftpuser", "wii-test", {"public"}, "public", str(tmp_path))
    handler._session_seen_stor_file_keys = set()
    handler._session_stor_started_monotonic = {}
    handler._session_upload_context_by_file_key = {}
    handler._session_replay_transfer_attempted = False
    handler._session_started_event_emitted = True
    handler.data_channel = None
    monkeypatch.setattr(ftp_server.settings, "FTP_STAGING_DIR", str(tmp_path))
    monkeypatch.setattr(ftp_server, "_set_source_active_staged_file", lambda *a, **k: None)
    monkeypatch.setattr(handler, "_current_source_state", lambda: {})
    started = []
    monkeypatch.setattr(handler, "_start_live_partial_parse", lambda path, source: started.append(path))

    def fake_stor(self, file, mode="w"):
        self._in_dtp_queue = (open(file, mode + "b"), "STOR")

    monkeypatch.setattr(FTPHandler, "ftp_STOR", fake_stor)

    handler.ftp_STOR(str(tmp_path / "Game_x.slpz"))

    fd, cmd = handler._in_dtp_queue
    assert Path(fd.name).name == "Game_x.slpz"
    assert started == [tmp_path / "Game_x.slpz"]
    assert handler._session_seen_stor_file_keys == {"Game_x.slpz"}

    slp = _synthetic_slp(frames=8)
    encoded = _encode_slpz(slp)
    fd.write(encoded)
    fd.close()
    assert (tmp_path / "Game_x.slpz").read_bytes() == encoded


def _make_real_ftp_handler(tmp_path: Path, source_name: str = "wii-real-ftp"):
    from pyftpdlib.filesystems import AbstractedFS

    responses: list[str] = []
    handler = ReplayFTPHandler.__new__(ReplayFTPHandler)
    handler.ftp_session = FTPSessionContext(
        1, 1, "ftpuser", source_name, {"public"}, "public", str(tmp_path)
    )
    handler._session_transfer_attempted = False
    handler._session_replay_transfer_attempted = False
    handler._session_started_event_emitted = False
    handler._session_seen_stor_file_keys = set()
    handler._session_upload_context_by_file_key = {}
    handler._session_stor_started_monotonic = {}
    handler._pending_metadata_by_replay_name = {}
    handler._pending_metadata_sidecar_bytes_by_replay_name = {}
    handler._partial_parse_stop = None
    handler._partial_parse_resolved = None
    handler._current_type = "i"
    handler._restart_position = 0
    handler.data_channel = None
    handler._in_dtp_queue = None
    handler.respond = responses.append
    handler.run_as_current_user = lambda fn, *a, **kw: fn(*a, **kw)
    handler.fs = AbstractedFS(str(tmp_path), handler)
    return handler, responses


def test_real_ftp_size_rest_stor_resumes_slpz_and_handles_zero_byte_tail(monkeypatch, tmp_path):
    slp = _synthetic_slp(frames=10)
    encoded = _encode_slpz(slp)
    split = len(encoded) // 2

    staged_dir = tmp_path / "public"
    staged_dir.mkdir(parents=True)
    staged_path = staged_dir / "Game_real.slpz"
    staged_path.write_bytes(encoded[:split])

    monkeypatch.setattr(ftp_server.settings, "FTP_STAGING_DIR", str(tmp_path))
    monkeypatch.setattr(ftp_server, "_set_source_active_staged_file", lambda *a, **k: None)
    monkeypatch.setattr(ftp_server, "_record_stream_event", lambda **kwargs: None)
    monkeypatch.setattr(ftp_server, "_get_latest_source_connection", lambda *a, **k: {})
    monkeypatch.setattr(
        ftp_server.threading,
        "Thread",
        lambda *, target, kwargs, daemon: _ImmediateThread(target, kwargs),
    )

    handler, responses = _make_real_ftp_handler(tmp_path)
    monkeypatch.setattr(handler, "_start_live_partial_parse", lambda path, source: None)
    monkeypatch.setattr(handler, "_stop_live_partial_parse", lambda: None)
    completed = []
    handler._finalize_received_replay = lambda **kwargs: completed.append(kwargs)

    # 1. Partial resume: SIZE -> REST -> STOR appends the tail without truncating.
    handler.ftp_SIZE(str(staged_path))
    assert responses[-1] == f"213 {split}"

    handler.ftp_REST(str(split))
    assert responses[-1] == f"350 Restarting at position {split}."

    handler.ftp_STOR(str(staged_path))
    assert responses[-1].startswith("150 ")
    fd, cmd = handler._in_dtp_queue
    assert cmd == "STOR"
    assert fd.tell() == split
    fd.write(encoded[split:])
    fd.close()

    handler.on_file_received(str(staged_path))
    assert len(completed) == 1
    assert completed[0]["original_name"] == "Game_real.slp"
    assert completed[0]["data"] == slp
    assert not staged_path.exists()

    # 2. Zero-byte tail resume: full compressed file retained, client sends REST <full> + STOR + 0 bytes.
    completed.clear()
    staged_path.write_bytes(encoded)
    handler._session_seen_stor_file_keys.clear()
    handler.ftp_SIZE(str(staged_path))
    assert responses[-1] == f"213 {len(encoded)}"

    handler.ftp_REST(str(len(encoded)))
    assert responses[-1] == f"350 Restarting at position {len(encoded)}."

    handler.ftp_STOR(str(staged_path))
    fd, cmd = handler._in_dtp_queue
    assert fd.tell() == len(encoded)
    fd.close()

    handler.on_file_received(str(staged_path))
    assert len(completed) == 1
    assert completed[0]["original_name"] == "Game_real.slp"
    assert completed[0]["data"] == slp
    assert not staged_path.exists()


def test_on_file_received_retains_incomplete_slpz_and_cleans_up_corrupt_slpz(stream_state_db, monkeypatch, tmp_path):
    stream_state.clear_all()
    source_name = "wii-slpz-edge"
    sid = stream_state.set_source_connection_state(source_name, "ftpuser", {"public"}, connected=True)

    slp = _synthetic_slp(frames=10)
    partial = _encode_slpz(slp)[:-8]
    incomplete_path = tmp_path / "Game_partial.slpz"
    incomplete_path.write_bytes(partial)

    handler, _ = _make_real_ftp_handler(tmp_path, source_name=source_name)
    handler.ftp_session.upload_session_id = sid
    handler._session_seen_stor_file_keys = {incomplete_path.name}
    handler._stop_live_partial_parse = lambda: None
    completed = []
    handler._finalize_received_replay = lambda **kwargs: completed.append(kwargs)

    monkeypatch.setattr(
        ftp_server.threading,
        "Thread",
        lambda *, target, kwargs, daemon: _ImmediateThread(target, kwargs),
    )

    handler.on_file_received(str(incomplete_path))
    assert incomplete_path.exists()
    assert incomplete_path.read_bytes() == partial
    assert completed == []
    assert handler._session_replay_transfer_attempted is True

    corrupt_path = tmp_path / "Game_corrupt.slpz"
    corrupt_path.write_bytes(b"\xff" * 64)
    handler._session_seen_stor_file_keys = {corrupt_path.name}
    handler.on_file_received(str(corrupt_path))

    assert not corrupt_path.exists()
    assert completed == []
    state = stream_state.get_connection(sid)
    assert state is not None
    assert state["stream_phase"] == "failed"


def test_sidecar_metadata_matches_resumed_slpz_upload(monkeypatch, tmp_path):
    slp = _synthetic_slp(frames=8)
    encoded = _encode_slpz(slp)
    sidecar_payload = {"players": [{"port": 1, "display_name": "SidecarPlayer", "slippi_code": "SID#001"}]}
    sidecar_bytes = json.dumps(sidecar_payload).encode("utf-8")

    meta_path = tmp_path / "Game_meta.slp.meta.json"
    meta_path.write_bytes(sidecar_bytes)
    slpz_path = tmp_path / "Game_meta.slpz"
    slpz_path.write_bytes(encoded)

    handler, _ = _make_real_ftp_handler(tmp_path)
    handler._stop_live_partial_parse = lambda: None
    completed = []
    handler._finalize_received_replay = lambda **kwargs: completed.append(kwargs)

    monkeypatch.setattr(ftp_server, "_store_source_metadata_override", lambda *a, **k: None)
    monkeypatch.setattr(ftp_server, "_set_source_player_preview", lambda *a, **k: None)
    monkeypatch.setattr(ftp_server, "_set_source_active_staged_file", lambda *a, **k: None)
    monkeypatch.setattr(ftp_server, "_record_stream_event", lambda **kwargs: None)
    monkeypatch.setattr(
        ftp_server.threading,
        "Thread",
        lambda *, target, kwargs, daemon: _ImmediateThread(target, kwargs),
    )

    handler._session_seen_stor_file_keys = {meta_path.name, slpz_path.name}
    handler.on_file_received(str(meta_path))
    assert not meta_path.exists()

    handler.on_file_received(str(slpz_path))
    assert len(completed) == 1
    assert completed[0]["original_name"] == "Game_meta.slp"
    assert completed[0]["replay_metadata_override"] == {"players": [{"port": 1, "display_name": "SidecarPlayer", "slippi_code": "SID#001"}]}
    assert completed[0]["metadata_sidecar_bytes"] == sidecar_bytes
    assert not slpz_path.exists()


def test_stall_watchdog_handle_read_flushes_file_obj(tmp_path):
    target = tmp_path / "stream.slpz"
    handler = StallWatchdogDTPHandler.__new__(StallWatchdogDTPHandler)
    handler.ac_in_buffer_size = 65536
    handler.tot_bytes_received = 0
    handler.transfer_finished = False
    handler._data_wrapper = None
    handler.recv = lambda n: b"abc123"

    flushes = []
    raw_file = open(target, "wb", buffering=8192)

    class SpyFile:
        closed = False

        def write(self, data):
            return raw_file.write(data)

        def flush(self):
            flushes.append(raw_file.tell())
            raw_file.flush()

    handler.file_obj = SpyFile()
    try:
        handler.handle_read()
        assert len(flushes) == 1
        assert target.read_bytes() == b"abc123"
    finally:
        raw_file.close()
