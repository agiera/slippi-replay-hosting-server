from app.services.view_cache import (
    PEPPI_SUFFIX,
    archive_view_replay_sidecar_bytes,
    get_cached_replay_path,
    prune_view_cache,
    rebuild_cached_replay_from_archive,
)
import hashlib
import binascii
import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from pyftpdlib.authorizers import AuthenticationFailed, DummyAuthorizer
from pyftpdlib.handlers import DTPHandler, FTPHandler
from pyftpdlib.servers import FTPServer
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.db.session import SessionLocal
from app.models.api_token import ApiToken
from app.models.game import Game
from app.models.player import Player
from app.models.source_metadata import SourceMetadata
from app.models.user import User
from app.schemas.streaming import FirmwareDiagnostics
from app.services.ack_repeater import AckRepeaterThread
from app.services.peppi_ingest import (
    normalize_controller_metadata_players,
    parse_slippi_start_partial,
)
from app.services.replay_upload import DuplicateReplayError, persist_replay_upload
from app.services.slpz import SLPZ_SUFFIX, SlpzDecoder, SlpzError
from app.services.stream_state import (
    drop_connection as _drop_connection,
    get_connection as _get_connection,
    get_latest_connection as _get_latest_source_connection,
    get_source_live_replay_path,
    get_stream_events_since,
    get_stream_status_snapshot,
    normalize_ubjson_player_fields as _normalize_ubjson_player_fields,
    record_stream_event as _record_stream_event,
    session_started_without_completion as _session_started_without_completion,
    set_source_active_staged_file as _set_source_active_staged_file,
    set_source_connection_state as _set_source_connection_state,
    set_source_player_preview as _set_source_player_preview,
)

__all__ = [
    "get_source_live_replay_path",
    "get_stream_events_since",
    "get_stream_status_snapshot",
    "start_ftp_server",
    "stop_ftp_server",
]

logger = logging.getLogger(__name__)

_STREAMED_SLP_HEADER = b"{U\x03raw[$U#l\x00\x00\x00\x00"
_SLP_METADATA_FOOTER_PREFIX = b"U\x08metadata{U\x07startAtSU"


class TruncatedStreamError(ValueError):
    """The client closed the data connection before sending the SLP footer."""


def _finalize_streamed_slp_raw_length(data: bytes) -> bytes:
    """Backfill the raw byte count left blank by sequential Wii FTP uploads."""
    if not data.startswith(_STREAMED_SLP_HEADER):
        return data

    footer_offset = data.rfind(_SLP_METADATA_FOOTER_PREFIX)
    if footer_offset < len(_STREAMED_SLP_HEADER):
        raise TruncatedStreamError("streamed SLP is missing its metadata footer")

    raw_length = footer_offset - len(_STREAMED_SLP_HEADER)
    if raw_length > 0x7FFFFFFF:
        raise ValueError("streamed SLP raw data is too large")

    finalized = bytearray(data)
    finalized[11:15] = raw_length.to_bytes(4, byteorder="big", signed=False)
    return bytes(finalized)


def _patch_streamed_slp_raw_length_for_partial_parse(data: bytes) -> bytes:
    """Temporarily patch streamed SLP raw length for in-progress partial parsing.

    Wii FTP streaming writes a placeholder zero raw-length in the header and
    only backfills the true length once upload is complete. For live preview,
    treat currently received bytes as raw payload so start-event parsing can
    succeed before transfer completion.
    """
    if not data.startswith(_STREAMED_SLP_HEADER):
        return data

    if len(data) <= len(_STREAMED_SLP_HEADER):
        return data

    patched = bytearray(data)
    raw_length = len(data) - len(_STREAMED_SLP_HEADER)
    if raw_length > 0x7FFFFFFF:
        raw_length = 0x7FFFFFFF
    patched[11:15] = int(raw_length).to_bytes(4, byteorder="big", signed=False)
    return bytes(patched)


def _decode_slpz_upload(data: bytes) -> tuple[bytes, bool]:
    decoder = SlpzDecoder()
    decoded = decoder.feed(data) + decoder.flush()
    return decoded, decoder.complete


@dataclass
class FTPSessionContext:
    user_id: int
    token_id: int
    username: str
    source_name: str
    repositories: set[str]
    repository_name: str
    session_home: str
    upload_session_id: str | None = None


class SourceTokenAuthorizer(DummyAuthorizer):
    def __init__(self) -> None:
        super().__init__()
        self._contexts: dict[int, FTPSessionContext] = {}
        self._lock = threading.Lock()

    def validate_authentication(self, username: str, password: str, handler) -> None:
        try:
            context = _authenticate_ftp_credentials(username=username, token_value=password)
        except AuthenticationFailed as exc:
            remote_ip = getattr(handler, "remote_ip", "?")
            logger.error("[FTP][ERROR] Login failed user='%s' ip=%s: %s", username, remote_ip, exc)
            raise

        session_home = _prepare_session_home(
            username=username,
            source_name=context.source_name,
            repositories=context.repositories,
        )
        context = FTPSessionContext(
            user_id=context.user_id,
            token_id=context.token_id,
            username=context.username,
            source_name=context.source_name,
            repositories=context.repositories,
            repository_name=context.repository_name,
            session_home=session_home,
        )

        with self._lock:
            # Multiple Wiis can share the same login username, but the FTP home must
            # belong to the active connection rather than the stale first session.
            # Replacing the username entry on each successful login keeps the current
            # session home accurate and prevents older transfers from continuing to
            # write into a previous session directory.
            if self.has_user(username):
                self.remove_user(username)
            # Store a non-secret placeholder password because credentials are validated above.
            self.add_user(username, "ftp-session", session_home, perm="elradfmwMT")
            self._contexts[id(handler)] = context

    def pop_context(self, handler) -> FTPSessionContext | None:
        with self._lock:
            return self._contexts.pop(id(handler), None)

    def clear_context(self, handler) -> None:
        with self._lock:
            self._contexts.pop(id(handler), None)


class StallWatchdogDTPHandler(DTPHandler):
    """Reap data transfers whose peer has gone completely silent.

    pyftpdlib's stock ``handle_timeout`` only compares byte counters at fixed
    ``timeout``-second checkpoints, so a transfer that received data just
    before a checkpoint earns another full ``timeout`` window even when the
    peer died right after it: a Wii that vanishes mid-stream (its FIN queued
    behind retransmissions on a dead link, so the server never sees a close)
    can keep its stream row "live" for up to twice ``timeout`` — 10 minutes
    at the stock 300 s. This subclass checks every
    ``FTP_DATA_CHECK_INTERVAL_SECONDS`` and only kicks once
    ``FTP_DATA_STALL_LIMIT_SECONDS`` have passed with zero bytes transferred.
    The limit stays well above the Wii client's own 30 s no-progress give-up,
    so routine venue Wi-Fi stalls that recover on their own are unaffected;
    a genuinely dead peer is reaped in roughly ``stall_limit + check_interval``
    seconds, which is what un-sticks the live UI.
    """

    def __init__(self, sock, cmd_channel):
        self.timeout = settings.FTP_DATA_CHECK_INTERVAL_SECONDS
        self.stall_limit_seconds = settings.FTP_DATA_STALL_LIMIT_SECONDS
        self._last_progress = time.monotonic()
        super().__init__(sock, cmd_channel)

    def handle_read(self):
        super().handle_read()
        if self.file_obj is not None and not self.file_obj.closed:
            try:
                self.file_obj.flush()
            except OSError:
                pass

    def handle_timeout(self):
        """Called cyclically; kick only after a full stall-limit of silence."""
        current = self.get_transmitted_bytes()
        now = time.monotonic()
        if current > self._lastdata:
            self._lastdata = current
            self._last_progress = now
        elif now - self._last_progress >= self.stall_limit_seconds:
            self._resp = ("421 Data connection timed out.", logger.info)
            self.close()
            self.cmd_channel.close_when_done()


class ReplayFTPHandler(FTPHandler):
    dtp_handler = StallWatchdogDTPHandler
    ftp_session: FTPSessionContext | None = None
    _session_transfer_attempted: bool = False
    _session_replay_transfer_attempted: bool = False
    _session_started_event_emitted: bool = False
    _session_seen_stor_file_keys: set[str] = set()
    _session_upload_context_by_file_key: dict[str, tuple[str | None, datetime | None]] = {}
    _session_stor_started_monotonic: dict[str, float] = {}
    _pending_metadata_by_replay_name: dict[str, dict] = {}
    _partial_parse_stop: threading.Event | None = None
    _partial_parse_resolved: threading.Event | None = None

    def _trace_scope(self) -> str:
        if self.ftp_session is None:
            return "source='-' upload_session_id='-'"
        return (
            f"source='{self.ftp_session.source_name}' "
            f"upload_session_id='{self.ftp_session.upload_session_id}'"
        )

    def _trace_upload_scope(
        self,
        *,
        file_key: str | None,
        stream_game_id: str | None,
    ) -> str:
        key = file_key or "-"
        game = stream_game_id or "-"
        return f"{self._trace_scope()} file_key='{key}' stream_game_id='{game}'"

    def pre_process_command(self, line: str, cmd: str, arg: str) -> None:
        try:
            shown = "<redacted>" if cmd.upper() == "PASS" else (arg or "")
            logger.debug("[FTP][TRACE] CMD %s arg='%s'", cmd, shown)
        except Exception:
            pass
        super().pre_process_command(line, cmd, arg)

    def on_login(self, username: str) -> None:
        context = self.authorizer.pop_context(self)
        if context is None:
            raise AuthenticationFailed("Session context missing")
        self.ftp_session = context
        self._session_transfer_attempted = False
        self._session_replay_transfer_attempted = False
        self._session_started_event_emitted = False
        self._session_seen_stor_file_keys = set()
        self._session_upload_context_by_file_key = {}
        self._session_stor_started_monotonic = {}
        self._pending_metadata_by_replay_name = {}
        self._pending_metadata_sidecar_bytes_by_replay_name = {}
        self.ftp_session.upload_session_id = _set_source_connection_state(
            context.source_name,
            context.username,
            context.repositories,
            connected=True,
        )
        logger.debug(
            "[FTP][TRACE] Login %s user='%s' repos=%s session_home='%s'",
            self._trace_scope(), context.username, sorted(context.repositories), context.session_home,
        )
        super().on_login(username)

    def ftp_TYPE(self, line: str) -> None:
        logger.debug("[FTP][TRACE] TYPE %s", line)
        super().ftp_TYPE(line)

    def ftp_PASV(self, line: str) -> None:
        logger.debug("[FTP][TRACE] PASV")
        super().ftp_PASV(line)

    def ftp_STOR(self, file: str, mode: str = "w") -> None:
        self._session_transfer_attempted = True
        stor_file_key = self._session_file_key(file)
        if stor_file_key:
            self._session_seen_stor_file_keys.add(stor_file_key)
            self._session_stor_started_monotonic[stor_file_key] = time.monotonic()
        if not self._is_auxiliary_filename(file):
            self._session_replay_transfer_attempted = True
            if self.ftp_session is not None and not self._session_started_event_emitted:
                _record_stream_event(
                    source_name=self.ftp_session.source_name,
                    username=self.ftp_session.username,
                    repository=self.ftp_session.repository_name,
                    filename=Path(str(file)).name,
                    status="started",
                    upload_session_id=self.ftp_session.upload_session_id,
                )
                self._session_started_event_emitted = True
        # Wii clients may upload to dynamic folders (e.g. /ngpr-17/...).
        # Ensure parent directories exist so STOR does not fail with 550.
        try:
            normalized_path = str(file or "").replace("\\", "/")

            # pyftpdlib passes local filesystem paths to ftp_STOR in many code paths.
            parent_local_dir = os.path.dirname(normalized_path)
            if parent_local_dir and normalized_path.startswith(settings.FTP_STAGING_DIR):
                os.makedirs(parent_local_dir, exist_ok=True)
            else:
                # Fallback when FTP-relative path is provided.
                fs_path = self.fs.ftp2fs(normalized_path)
                parent_dir = os.path.dirname(fs_path)
                if parent_dir:
                    os.makedirs(parent_dir, exist_ok=True)
        except Exception as exc:
            logger.debug("[FTP][TRACE] STOR mkdir failed for '%s': %s", file, exc)
        logger.debug("[FTP][TRACE] STOR file='%s' mode='%s'", file, mode)
        # For a live replay upload, parse the partial SLP as it streams in so the
        # live row shows the same players + stage the finished row will (the
        # controller sidecar alone lacks CPUs, characters and stage).
        if self.ftp_session is not None and not self._is_auxiliary_filename(file):
            _set_source_active_staged_file(
                self.ftp_session.source_name,
                str(file),
                upload_session_id=self.ftp_session.upload_session_id,
            )
            if stor_file_key:
                source_state = self._current_source_state()
                self._session_upload_context_by_file_key[stor_file_key] = (
                    source_state.get("stream_game_id"),
                    source_state.get("active_upload_started_at"),
                )
                captured_stream_game_id, captured_started_at = self._session_upload_context_by_file_key.get(
                    stor_file_key,
                    (None, None),
                )
                logger.debug(
                    "[FTP][TRACE] Bound STOR %s upload_started_at='%s'",
                    self._trace_upload_scope(file_key=stor_file_key, stream_game_id=captured_stream_game_id),
                    captured_started_at,
                )
            self._start_live_partial_parse(Path(str(file)), self.ftp_session.source_name)
        super().ftp_STOR(file, mode)

    def _start_live_partial_parse(self, staged_path: Path, source_name: str) -> None:
        stop_event = threading.Event()
        resolved_event = threading.Event()
        self._stop_live_partial_parse()
        self._partial_parse_stop = stop_event
        self._partial_parse_resolved = resolved_event
        upload_session_id = (
            self.ftp_session.upload_session_id if self.ftp_session is not None else None
        )
        worker = threading.Thread(
            target=_live_partial_parse_worker,
            args=(staged_path, source_name, stop_event),
            kwargs={
                "resolved_event": resolved_event,
                "upload_session_id": upload_session_id,
            },
            daemon=True,
        )
        worker.start()

    def _stop_live_partial_parse(self) -> None:
        if self._partial_parse_stop is not None:
            self._partial_parse_stop.set()
            self._partial_parse_stop = None

    def on_file_received(self, file: str) -> None:
        staged_path = Path(file)
        repository_name = "unknown"
        retain_staged_file = False
        self._session_transfer_attempted = True
        file_key = self._session_file_key(file)
        # The transfer finished; the full-file parse below supersedes the live
        # partial-parse worker, so stop it.
        self._stop_live_partial_parse()
        try:
            if self.ftp_session is None:
                return
            if file_key and file_key not in self._session_seen_stor_file_keys:
                logger.debug("[FTP][TRACE] Ignoring completion for untracked file '%s'", staged_path.name)
                return

            original_name = staged_path.name
            if original_name.lower().endswith(".diag.json"):
                raw_diagnostic: bytes | None = None
                try:
                    if staged_path.stat().st_size > 2048:
                        raise ValueError("diagnostic sidecar exceeds 2048 bytes")
                    raw_diagnostic = staged_path.read_bytes()
                    diagnostic = FirmwareDiagnostics.model_validate_json(raw_diagnostic)
                    logger.info(
                        "[FTP][DIAG] source=%r replay=%r summary=%s",
                        self.ftp_session.source_name,
                        original_name[:-10],
                        diagnostic.model_dump_json(),
                    )
                except ValueError as exc:
                    logger.warning(
                        "[FTP][DIAG] Rejected diagnostic source=%r replay=%r: %s raw=%r",
                        self.ftp_session.source_name,
                        original_name[:-10],
                        exc,
                        raw_diagnostic,
                    )
                return
            data = staged_path.read_bytes()
            if original_name.lower().endswith(SLPZ_SUFFIX):
                try:
                    data, complete = _decode_slpz_upload(data)
                except SlpzError as exc:
                    self._session_replay_transfer_attempted = True
                    _record_stream_event(
                        source_name=self.ftp_session.source_name,
                        username=self.ftp_session.username,
                        repository=self.ftp_session.repository_name,
                        filename=original_name,
                        status="failed",
                        upload_session_id=self.ftp_session.upload_session_id,
                    )
                    logger.error("[FTP][ERROR] Failed to decode compressed replay '%s': %s", original_name, exc)
                    return
                if not complete:
                    retain_staged_file = True
                    self._session_replay_transfer_attempted = True
                    logger.info(
                        "[FTP][TRACE] Retaining resumable .slpz '%s' %s compressed_bytes=%d decoded_bytes=%d",
                        original_name, self._trace_scope(), staged_path.stat().st_size, len(data),
                    )
                    return
                original_name = original_name[:-1]

            if self._is_metadata_sidecar_filename(original_name):
                replay_name = self._replay_name_from_metadata_sidecar(original_name)
                self._pending_metadata_sidecar_bytes_by_replay_name[replay_name] = data
                try:
                    payload = _decode_uploaded_metadata_sidecar(data)
                    payload = _normalize_metadata_override_payload(payload)
                except (ValueError, Exception) as exc:
                    logger.error("[FTP][ERROR] Failed to decode/normalize sidecar '%s': %s", original_name, exc)
                    return
                
                _log_controller_metadata_payload(
                    "SIDECAR",
                    payload,
                    source_name=self.ftp_session.source_name,
                    filename=original_name,
                )
                replay_name = self._replay_name_from_metadata_sidecar(original_name)
                self._pending_metadata_by_replay_name[replay_name] = payload
                _store_source_metadata_override(self.ftp_session.source_name, payload)
                # The SLP metadata defines which players show up. The sidecar only
                # enriches ports that already exist in that roster (e.g. controller
                # firmware); ports present only in the sidecar are omitted.
                _set_source_player_preview(
                    self.ftp_session.source_name,
                    payload.get("players") or [],
                    stage=payload.get("stage"),
                    enrich_only=True,
                    upload_session_id=self.ftp_session.upload_session_id,
                )
                _record_stream_event(
                    source_name=self.ftp_session.source_name,
                    username=self.ftp_session.username,
                    repository=self.ftp_session.repository_name,
                    filename=original_name,
                    status="controller_metadata",
                    upload_session_id=self.ftp_session.upload_session_id,
                )
                logger.info("[FTP] Applied metadata sidecar '%s' for replay '%s'", original_name, replay_name)
                return

            replay_metadata_override = self._pending_metadata_by_replay_name.pop(original_name, None)
            metadata_sidecar_bytes = self._pending_metadata_sidecar_bytes_by_replay_name.pop(original_name, None)
            self._session_replay_transfer_attempted = True

            transfer_seconds = None
            if file_key and file_key in self._session_stor_started_monotonic:
                transfer_seconds = time.monotonic() - self._session_stor_started_monotonic[file_key]
            live_preview_shown = self._partial_parse_resolved.is_set() if self._partial_parse_resolved else False
            rate_kbs = (len(data) / 1024 / transfer_seconds) if transfer_seconds else 0.0
            transfer_s_text = f"{transfer_seconds:.1f}" if transfer_seconds is not None else "?"
            logger.info(
                "[FTP][UPLOAD] Received replay '%s' %s bytes=%d transfer_s=%s rate_kbs=%.0f live_preview=%s",
                original_name, self._trace_scope(), len(data), transfer_s_text, rate_kbs, live_preview_shown,
            )
            if not live_preview_shown:
                # Short transfer + no live preview = the client sent the whole file
                # at game end instead of streaming it.
                suffix = f" (transfer_s={transfer_seconds:.1f} — likely a post-game bulk upload)" if transfer_seconds is not None else ""
                logger.warning(
                    "[FTP][WARN] Replay '%s' from %s completed without a live preview%s",
                    original_name, self._trace_scope(), suffix,
                )

            stream_game_id = None
            upload_started_at = None
            if file_key:
                stream_game_id, upload_started_at = self._session_upload_context_by_file_key.get(
                    file_key,
                    (None, None),
                )
            if stream_game_id is None and self.ftp_session.upload_session_id is not None:
                source_state = _get_connection(self.ftp_session.upload_session_id)
                if source_state is not None:
                    stream_game_id = source_state.get("stream_game_id")
                    upload_started_at = source_state.get("active_upload_started_at")
            logger.debug(
                "[FTP][TRACE] Finalizing file='%s' %s captured_upload_started_at='%s'",
                original_name,
                self._trace_upload_scope(file_key=file_key, stream_game_id=stream_game_id),
                upload_started_at,
            )

            # Mark the upload completed now so a fast QUIT is not misread as an
            # abandoned session while finalization still runs off-loop.
            _record_stream_event(
                source_name=self.ftp_session.source_name,
                username=self.ftp_session.username,
                repository=self.ftp_session.repository_name,
                filename=original_name,
                status="completed",
                upload_session_id=self.ftp_session.upload_session_id,
            )

            # Parse + persist take seconds on the Pi; running them here blocks the
            # FTP event loop and refuses other Wiis' game-start connections.
            worker = threading.Thread(
                target=self._finalize_received_replay,
                kwargs={
                    "original_name": original_name,
                    "data": data,
                    "replay_metadata_override": replay_metadata_override,
                    "metadata_sidecar_bytes": metadata_sidecar_bytes,
                    "stream_game_id": stream_game_id,
                    "upload_started_at": upload_started_at,
                },
                daemon=True,
            )
            worker.start()
        except Exception as exc:
            if self.ftp_session is not None:
                _record_stream_event(
                    source_name=self.ftp_session.source_name,
                    username=self.ftp_session.username,
                    repository=repository_name,
                    filename=staged_path.name,
                    status="failed",
                    upload_session_id=self.ftp_session.upload_session_id,
                )
            logger.error("[FTP] Failed to ingest uploaded file '%s': %s", staged_path, exc)
        finally:
            if file_key:
                self._session_seen_stor_file_keys.discard(file_key)
                self._session_upload_context_by_file_key.pop(file_key, None)
                self._session_stor_started_monotonic.pop(file_key, None)
            if self.ftp_session is not None and not self._is_auxiliary_filename(staged_path.name):
                _set_source_active_staged_file(
                    self.ftp_session.source_name,
                    None,
                    upload_session_id=self.ftp_session.upload_session_id,
                )
            if not retain_staged_file:
                try:
                    staged_path.unlink(missing_ok=True)
                except OSError as exc:
                    logger.warning("Could not remove staged FTP upload '%s': %s", staged_path, exc)

    def _finalize_received_replay(
        self,
        *,
        original_name: str,
        data: bytes,
        replay_metadata_override: dict | None,
        stream_game_id: str | None,
        upload_started_at: datetime | None,
        metadata_sidecar_bytes: bytes | None = None,
    ) -> None:
        started = time.monotonic()
        try:
            data = _finalize_streamed_slp_raw_length(data)
            self._persist_replay_and_record(
                original_name=original_name,
                data=data,
                replay_metadata_override=replay_metadata_override,
                metadata_sidecar_bytes=metadata_sidecar_bytes,
                stream_game_id=stream_game_id,
                upload_started_at=upload_started_at,
            )
        except TruncatedStreamError as exc:
            # The client cut the stream mid-game (usually a Wi-Fi stall). Keep the
            # bytes for forensics; a fixed client re-uploads the full file itself.
            saved_to = _quarantine_truncated_stream(
                source_name=self.ftp_session.source_name if self.ftp_session else "unknown",
                original_name=original_name,
                data=data,
            )
            if self.ftp_session is not None:
                _record_stream_event(
                    source_name=self.ftp_session.source_name,
                    username=self.ftp_session.username,
                    repository=self.ftp_session.repository_name,
                    filename=original_name,
                    status="failed",
                    upload_session_id=self.ftp_session.upload_session_id,
                )
            logger.warning(
                "[FTP][WARN] Truncated stream '%s' %s bytes=%d saved_to='%s': %s",
                original_name, self._trace_scope(), len(data), saved_to, exc,
            )
        except Exception as exc:
            if self.ftp_session is not None:
                _record_stream_event(
                    source_name=self.ftp_session.source_name,
                    username=self.ftp_session.username,
                    repository=self.ftp_session.repository_name,
                    filename=original_name,
                    status="failed",
                    upload_session_id=self.ftp_session.upload_session_id,
                )
            logger.error("[FTP] Failed to finalize uploaded file '%s': %s", original_name, exc)
        finally:
            logger.debug(
                "[FTP][TRACE] Off-loop finalization for '%s' took %.2fs", original_name, time.monotonic() - started,
            )

    def _persist_replay_and_record(
        self,
        *,
        original_name: str,
        data: bytes,
        replay_metadata_override: dict | None,
        stream_game_id: str | None = None,
        upload_started_at: datetime | None = None,
        metadata_sidecar_bytes: bytes | None = None,
    ) -> None:
        """Persist a replay row and emit its stream events.

        The controller-metadata sidecar (when sent) always arrives before the
        .slp on the same session, so any pending override is already applied here.
        """
        if self.ftp_session is None:
            return

        applied_metadata_override = _take_next_source_metadata_override(
            self.ftp_session.source_name,
            replay_metadata_override,
        )

        repository_name = self.ftp_session.repository_name
        if stream_game_id is None or upload_started_at is None:
            source_state = self._current_source_state()
            if stream_game_id is None:
                stream_game_id = source_state.get("stream_game_id")
            if upload_started_at is None:
                upload_started_at = source_state.get("active_upload_started_at")
            logger.debug(
                "[FTP][TRACE] Fallback stream context for replay '%s': %s upload_started_at='%s'",
                original_name,
                self._trace_upload_scope(file_key=original_name, stream_game_id=stream_game_id),
                upload_started_at,
            )
        else:
            logger.debug(
                "[FTP][TRACE] Using captured stream context for replay '%s': %s upload_started_at='%s'",
                original_name,
                self._trace_upload_scope(file_key=original_name, stream_game_id=stream_game_id),
                upload_started_at,
            )

        with SessionLocal() as db:
            token_row = db.scalar(
                select(ApiToken)
                .options(selectinload(ApiToken.repositories))
                .where(ApiToken.id == self.ftp_session.token_id)
            )
            if token_row is None or token_row.revoked_at is not None:
                raise AuthenticationFailed("Source token was revoked")

            try:
                row = persist_replay_upload(
                    db,
                    token_row=token_row,
                    repository_name=repository_name,
                    original_name=original_name,
                    data=data,
                    metadata_override=applied_metadata_override,
                    stream_game_id=stream_game_id,
                    upload_started_at=upload_started_at,
                )
            except DuplicateReplayError as exc:
                # Identical bytes are already stored (e.g. a Wii retrying after a
                # dropped connection); finish the game as if this upload succeeded.
                db.rollback()
                logger.info(
                    "[FTP] Replay '%s' already stored as '%s/%s'; skipping duplicate",
                    original_name, exc.folder, exc.name,
                )
                row = None
                row_name = exc.name
            if row is not None:
                refreshed_override = _refresh_source_metadata_from_file(
                    db,
                    file_id=row._id,
                    existing_payload=applied_metadata_override,
                )
                if refreshed_override:
                    _set_source_player_preview(
                        self.ftp_session.source_name,
                        refreshed_override.get("players") or [],
                        stage=refreshed_override.get("stage"),
                        upload_session_id=self.ftp_session.upload_session_id,
                    )
                db.commit()
                row_name = row.name
                if metadata_sidecar_bytes is not None:
                    try:
                        sidecar_path = archive_view_replay_sidecar_bytes(
                            row.folder,
                            row.name,
                            Path(original_name).suffix,
                            metadata_sidecar_bytes,
                        )
                        if sidecar_path is not None:
                            logger.info("[FTP] Archived metadata sidecar for replay '%s' at '%s'", original_name, sidecar_path)
                    except OSError as exc:
                        logger.warning("[FTP] Failed to archive metadata sidecar for replay '%s': %s", original_name, exc)

        parsed_slippi = _is_parsed_slippi_filename(row_name)
        if parsed_slippi:
            _record_stream_event(
                source_name=self.ftp_session.source_name,
                username=self.ftp_session.username,
                repository=repository_name,
                filename=original_name,
                status="slippi_file_metadata",
                upload_session_id=self.ftp_session.upload_session_id,
            )
            _record_stream_event(
                source_name=self.ftp_session.source_name,
                username=self.ftp_session.username,
                repository=repository_name,
                filename=original_name,
                status="ended",
                upload_session_id=self.ftp_session.upload_session_id,
            )
        else:
            _record_stream_event(
                source_name=self.ftp_session.source_name,
                username=self.ftp_session.username,
                repository=repository_name,
                filename=original_name,
                status="pending_parse",
                upload_session_id=self.ftp_session.upload_session_id,
            )

        logger.info("[FTP] Uploaded %s to repository '%s'", original_name, repository_name)

    def on_incomplete_file_received(self, file: str) -> None:
        self._stop_live_partial_parse()
        self._session_transfer_attempted = True
        file_key = self._session_file_key(file)
        if file_key and file_key not in self._session_seen_stor_file_keys:
            logger.debug("[FTP][TRACE] Ignoring incomplete callback for untracked file '%s'", Path(file).name)
            return
        staged_bytes = 0
        try:
            staged_bytes = Path(file).stat().st_size
        except OSError:
            pass
        transfer_seconds = None
        if file_key and file_key in self._session_stor_started_monotonic:
            transfer_seconds = time.monotonic() - self._session_stor_started_monotonic[file_key]
        transfer_s_text = f"{transfer_seconds:.1f}" if transfer_seconds is not None else "?"
        logger.error(
            "[FTP][ERROR] Incomplete upload file='%s' %s bytes_staged=%d transfer_s=%s",
            Path(file).name, self._trace_scope(), staged_bytes, transfer_s_text,
        )
        if not self._is_auxiliary_filename(Path(file).name):
            self._session_replay_transfer_attempted = True
            if self.ftp_session is not None:
                _set_source_active_staged_file(
                    self.ftp_session.source_name,
                    None,
                    upload_session_id=self.ftp_session.upload_session_id,
                )
        if self.ftp_session is not None:
            _record_stream_event(
                source_name=self.ftp_session.source_name,
                username=self.ftp_session.username,
                repository="unknown",
                filename=Path(file).name,
                status="incomplete",
                upload_session_id=self.ftp_session.upload_session_id,
            )
        staged_path = Path(file)
        try:
            if staged_path.name.lower().endswith(SLPZ_SUFFIX):
                logger.info(
                    "[FTP][TRACE] Retaining incomplete .slpz '%s' (%d bytes) for resume %s",
                    staged_path.name, staged_bytes, self._trace_scope(),
                )
            else:
                if staged_path.is_file() and not self._is_auxiliary_filename(staged_path.name):
                    # A peer that dies without a FIN (dead Wi-Fi link) never lets the
                    # ingest path see TruncatedStreamError, so this callback is the
                    # only chance to keep the partial bytes for forensics and possible
                    # footer-synthesis recovery — mirror the quarantine path used for
                    # streams that did reach ingest.
                    try:
                        staged_size = staged_path.stat().st_size
                        saved_to = _quarantine_truncated_stream(
                            source_name=self.ftp_session.source_name if self.ftp_session is not None else "unknown",
                            original_name=staged_path.name,
                            data=staged_path.read_bytes(),
                        )
                        if saved_to is not None:
                            logger.info(
                                "[FTP][INFO] Quarantined incomplete upload '%s' (%d bytes) -> '%s' %s",
                                staged_path.name, staged_size, saved_to, self._trace_scope(),
                            )
                    except OSError as exc:
                        logger.warning(
                            "[FTP][WARN] Could not quarantine incomplete upload '%s': %s",
                            staged_path.name, exc,
                        )
                try:
                    staged_path.unlink(missing_ok=True)
                except OSError as exc:
                    logger.warning("Could not remove incomplete FTP upload '%s': %s", file, exc)
        except Exception:
            pass
        finally:
            if file_key:
                self._session_seen_stor_file_keys.discard(file_key)
                self._session_upload_context_by_file_key.pop(file_key, None)
                self._session_stor_started_monotonic.pop(file_key, None)

    def on_disconnect(self) -> None:
        self._stop_live_partial_parse()
        if self.ftp_session is not None:
            if self._session_seen_stor_file_keys:
                # STOR started but neither completion nor incomplete callback fired.
                logger.error(
                    "[FTP][ERROR] Disconnect with in-flight uploads %s pending_files=%s",
                    self._trace_scope(), sorted(self._session_seen_stor_file_keys),
                )
            logger.debug(
                "[FTP][TRACE] Disconnect %s transfer_attempted=%s", self._trace_scope(), self._session_transfer_attempted,
            )
            if not self._session_replay_transfer_attempted and self.ftp_session.upload_session_id is not None:
                _drop_connection(self.ftp_session.upload_session_id)
            else:
                if self._session_replay_transfer_attempted and _session_started_without_completion(
                    self.ftp_session.source_name,
                    upload_session_id=self.ftp_session.upload_session_id,
                ):
                    _record_stream_event(
                        source_name=self.ftp_session.source_name,
                        username=self.ftp_session.username,
                        repository=self.ftp_session.repository_name,
                        filename="",
                        status="abandoned",
                        upload_session_id=self.ftp_session.upload_session_id,
                    )
                    logger.error(
                        "[FTP][ERROR] Stream session for source '%s' disconnected without any completed uploads",
                        self.ftp_session.source_name,
                    )
                _set_source_connection_state(
                    self.ftp_session.source_name,
                    self.ftp_session.username,
                    self.ftp_session.repositories,
                    connected=False,
                    upload_session_id=self.ftp_session.upload_session_id,
                )
                _set_source_active_staged_file(
                    self.ftp_session.source_name,
                    None,
                    upload_session_id=self.ftp_session.upload_session_id,
                )
        self.authorizer.clear_context(self)
        super().on_disconnect()

    @staticmethod
    def _is_auxiliary_filename(filename: str) -> bool:
        return str(filename).lower().endswith((".meta.json", ".diag.json"))

    @staticmethod
    def _is_metadata_sidecar_filename(filename: str) -> bool:
        return str(filename).lower().endswith(".meta.json")

    def _current_source_state(self) -> dict:
        """This session's connection row, falling back to the source's latest one."""
        if self.ftp_session is None:
            return {}
        state = None
        if self.ftp_session.upload_session_id is not None:
            state = _get_connection(self.ftp_session.upload_session_id)
        if state is None:
            state = _get_latest_source_connection(self.ftp_session.source_name)
        return state or {}

    @staticmethod
    def _session_file_key(value: str) -> str:
        try:
            normalized = str(value or "").replace("\\", "/").strip()
            if not normalized:
                return ""
            return Path(normalized).name
        except Exception:
            return ""

    @staticmethod
    def _replay_name_from_metadata_sidecar(filename: str) -> str:
        value = str(filename)
        if value.lower().endswith(".meta.json"):
            return value[:-10]
        return value

    def _resolve_repository_for_path(self, staged_path: Path) -> str:
        if self.ftp_session is None:
            raise AuthenticationFailed("Session context missing")

        # Repository selection is token-scoped and independent of uploaded path.
        return self.ftp_session.repository_name


def _decode_site_slpmeta_ubjson(data: bytes) -> dict:
    if not data:
        raise ValueError("empty payload")

    payload, pos = _parse_ubjson_object(data, 0)
    if pos != len(data):
        raise ValueError("unexpected trailing bytes")

    # Shared with the completed SLP footer parse so the live and completed rows
    # derive the player port identically (from the metadata port field, falling
    # back to the 0-indexed channel key).
    by_port = normalize_controller_metadata_players(payload)
    players: list[dict] = []
    for port in sorted(by_port.keys()):
        players.append({**by_port[port], "port": port})
    return {"players": players}


def _decode_uploaded_metadata_sidecar(raw_data: bytes) -> dict:
    try:
        payload = json.loads(raw_data.decode("utf-8"))
    except Exception as exc:
        raise ValueError("invalid metadata sidecar JSON") from exc

    if not isinstance(payload, dict):
        raise ValueError("metadata sidecar must be a JSON object")

    ubjson_hex = payload.get("ubjson_hex")
    if ubjson_hex is not None:
        if not isinstance(ubjson_hex, str):
            raise ValueError("ubjson_hex must be a string")
        try:
            ubjson_payload = binascii.unhexlify(ubjson_hex.encode("ascii"))
        except (ValueError, binascii.Error) as exc:
            raise ValueError("invalid ubjson_hex value") from exc
        return _decode_site_slpmeta_ubjson(ubjson_payload)

    return payload


def _coerce_metadata_port_from_field(raw_port: object) -> int | None:
    try:
        parsed = int(str(raw_port))
    except (TypeError, ValueError):
        return None

    if 1 <= parsed <= 4:
        return parsed
    if 0 <= parsed <= 3:
        return parsed + 1
    return None


def _coerce_metadata_port_from_hint(raw_port: object) -> int | None:
    try:
        parsed = int(str(raw_port))
    except (TypeError, ValueError):
        return None

    if 0 <= parsed <= 3:
        return parsed + 1
    if 1 <= parsed <= 4:
        return parsed
    return None


def _infer_metadata_port(player: dict, *, key_hint: object | None, list_index: int | None) -> int | None:
    for field in ("port", "player_port", "playerPort", "player_index", "playerIndex"):
        port = _coerce_metadata_port_from_field(player.get(field))
        if port is not None:
            return port

    if key_hint is not None:
        port = _coerce_metadata_port_from_hint(key_hint)
        if port is not None:
            return port

    if list_index is not None:
        return _coerce_metadata_port_from_hint(list_index)

    return None


def _normalize_metadata_override_payload(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("metadata override payload must be a JSON object")

    out: dict[str, object] = {}

    stage = payload.get("stage")
    if stage is not None:
        try:
            out["stage"] = int(stage)
        except (TypeError, ValueError) as exc:
            raise ValueError("stage must be an integer") from exc

    raw_players = payload.get("players")
    if raw_players is not None:
        if isinstance(raw_players, dict):
            entries = [(key, value, None) for key, value in raw_players.items()]
        elif isinstance(raw_players, list):
            entries = [(None, value, index) for index, value in enumerate(raw_players)]
        else:
            raise ValueError("players must be a JSON array or object")

        by_port: dict[int, dict] = {}
        for key_hint, raw_player, list_index in entries:
            if not isinstance(raw_player, dict):
                continue

            port = _infer_metadata_port(raw_player, key_hint=key_hint, list_index=list_index)
            if port is None:
                continue

            normalized_player = dict(raw_player)
            normalized_player["port"] = port
            by_port[port] = normalized_player

        out["players"] = [by_port[port] for port in sorted(by_port.keys())]

    return out


def _log_controller_metadata_payload(
    origin: str,
    payload: dict,
    *,
    source_name: str | None = None,
    filename: str | None = None,
) -> None:
    players = payload.get("players") if isinstance(payload, dict) else None
    player_lines: list[str] = []

    if isinstance(players, list):
        for player in players:
            if not isinstance(player, dict):
                continue
            port = player.get("port")
            display_name = player.get("display_name") or player.get("name") or "-"
            tag = player.get("tag") or player.get("nametag") or "-"
            code = player.get("slippi_code") or player.get("connect_code") or "-"
            firmware = player.get("firmware") or "-"
            player_lines.append(
                f"port={port} display={display_name} tag={tag} code={code} firmware={firmware}"
            )

    stage = payload.get("stage") if isinstance(payload, dict) else None
    context_parts = [f"origin={origin}"]
    if source_name:
        context_parts.append(f"source={source_name}")
    if filename:
        context_parts.append(f"filename={filename}")

    logger.debug("[FTP][META] %s stage=%s players=%d", " ".join(context_parts), stage, len(player_lines))
    if logger.isEnabledFor(logging.DEBUG):
        raw_payload = json.dumps(payload, indent=2, sort_keys=True)
        logger.debug("[FTP][META][RAW] %s", raw_payload)
        for line in player_lines:
            logger.debug("[FTP][META]   %s", line)


def _parse_ubjson_object(data: bytes, start: int) -> tuple[dict, int]:
    if start >= len(data) or data[start] != ord("{"):
        raise ValueError("expected object opener")

    pos = start + 1
    out: dict[str, object] = {}

    while True:
        if pos >= len(data):
            raise ValueError("unterminated object")
        if data[pos] == ord("}"):
            return out, pos + 1

        key, pos = _parse_ubjson_len_prefixed_ascii(data, pos)
        value, pos = _parse_ubjson_value(data, pos)
        out[key] = value


def _parse_ubjson_value(data: bytes, start: int) -> tuple[object, int]:
    if start >= len(data):
        raise ValueError("missing value marker")

    marker = data[start]
    if marker == ord("{"):
        return _parse_ubjson_object(data, start)

    if marker == ord("S"):
        return _parse_ubjson_len_prefixed_ascii(data, start + 1)

    raise ValueError(f"unsupported value marker: {chr(marker)!r}")


def _parse_ubjson_len_prefixed_ascii(data: bytes, start: int) -> tuple[str, int]:
    length, pos = _parse_ubjson_length(data, start)
    end = pos + length
    if end > len(data):
        raise ValueError("truncated string")

    try:
        text = data[pos:end].decode("ascii")
    except UnicodeDecodeError as exc:
        raise ValueError("non-ascii text") from exc

    return text, end


def _parse_ubjson_length(data: bytes, start: int) -> tuple[int, int]:
    if start + 2 > len(data):
        raise ValueError("truncated length marker")

    marker = data[start]
    raw = data[start + 1]
    if marker == ord("U"):
        length = raw
    elif marker == ord("i"):
        length = raw - 256 if raw > 127 else raw
    else:
        raise ValueError("unsupported length marker")

    if length < 0:
        raise ValueError("negative length")

    return length, start + 2


_server_lock = threading.Lock()
_server: FTPServer | None = None
_server_thread: threading.Thread | None = None
_ack_repeater: AckRepeaterThread | None = None


def _is_parsed_slippi_filename(filename: str | None) -> bool:
    return str(filename or "").lower().endswith(".peppi.json.gz")


def _quarantine_truncated_stream(*, source_name: str, original_name: str, data: bytes) -> Path | None:
    safe_source = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in source_name) or "unknown"
    safe_name = Path(original_name).name or "replay.slp"
    target_dir = Path(settings.REPLAY_TRUNCATED_DIR) / safe_source
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        target = target_dir / f"{stamp}_{safe_name}"
        target.write_bytes(data)
        return target
    except OSError as exc:
        logger.error("[FTP][ERROR] Could not quarantine truncated stream '%s': %s", original_name, exc)
        return None


def _live_partial_parse_worker(
    staged_path: Path,
    source_name: str,
    stop_event: threading.Event,
    resolved_event: threading.Event | None = None,
    upload_session_id: str | None = None,
) -> None:
    """Poll a live, still-uploading SLP file and feed its start block into the preview.

    Runs in a daemon thread while the replay streams in. The Game Start block sits at
    the very beginning of the file, so once enough bytes have arrived we can extract
    the full player list (including CPUs and characters) and stage, then stop. This
    makes the live row match the finished row that the later full parse produces.
    """
    # Keep polling for the lifetime of this STOR session. Some clients open STOR
    # early but do not flush bytes to disk until much later, so a short fixed
    # attempt window can miss the first readable bytes and delay live updates
    # until final ingest.
    poll_seconds = 0.35
    started_monotonic = time.monotonic()
    last_trace_monotonic = started_monotonic
    parse_attempt_count = 0
    empty_read_count = 0
    while True:
        if stop_event.is_set():
            if parse_attempt_count == 0:
                elapsed = time.monotonic() - started_monotonic
                logger.debug(
                    "[FTP][TRACE] Live partial parse stopped before first attempt source='%s' file='%s' empty_reads=%d elapsed_s=%.2f",
                    source_name, staged_path.name, empty_read_count, elapsed,
                )
            return
        try:
            data = staged_path.read_bytes()
        except OSError:
            data = b""

        if not data:
            empty_read_count += 1
            now_monotonic = time.monotonic()
            if now_monotonic - last_trace_monotonic >= 10:
                elapsed = now_monotonic - started_monotonic
                logger.debug(
                    "[FTP][TRACE] Live partial parse waiting for bytes source='%s' file='%s' empty_reads=%d attempts=%d elapsed_s=%.2f",
                    source_name, staged_path.name, empty_read_count, parse_attempt_count, elapsed,
                )
                last_trace_monotonic = now_monotonic
        else:
            parse_attempt_count += 1
            try:
                parse_suffix = staged_path.suffix or ".slp"
                if parse_suffix.lower() == SLPZ_SUFFIX:
                    decoder = SlpzDecoder()
                    data = decoder.feed(data) + decoder.flush()
                    parse_suffix = ".slp"
                parse_bytes = _patch_streamed_slp_raw_length_for_partial_parse(data)
                parsed = parse_slippi_start_partial(parse_bytes, suffix=parse_suffix)
            except Exception as exc:  # defensive: never let the worker crash the thread
                logger.error(
                    "[FTP][ERROR] Live partial parse failed source='%s' file='%s' attempt=%d: %s",
                    source_name, staged_path.name, parse_attempt_count, exc,
                )
                parsed = None

            if parsed is not None and (parsed.players or parsed.stage is not None):
                elapsed = time.monotonic() - started_monotonic
                logger.debug(
                    "[FTP][TRACE] Live partial parse resolved source='%s' file='%s' attempts=%d bytes=%d stage=%s players=%d elapsed_s=%.2f",
                    source_name, staged_path.name, parse_attempt_count, len(data), parsed.stage, len(parsed.players), elapsed,
                )
                _set_source_player_preview(
                    source_name,
                    parsed.players,
                    stage=parsed.stage,
                    upload_session_id=upload_session_id,
                )
                if resolved_event is not None:
                    resolved_event.set()
                return

            now_monotonic = time.monotonic()
            if now_monotonic - last_trace_monotonic >= 10:
                elapsed = now_monotonic - started_monotonic
                logger.debug(
                    "[FTP][TRACE] Live partial parse pending source='%s' file='%s' attempts=%d bytes=%d elapsed_s=%.2f",
                    source_name, staged_path.name, parse_attempt_count, len(data), elapsed,
                )
                last_trace_monotonic = now_monotonic

        if stop_event.wait(poll_seconds):
            return


def _load_source_metadata_override(source_name: str, session_factory=SessionLocal) -> dict | None:
    with session_factory() as db:
        row = db.scalar(select(SourceMetadata).where(SourceMetadata.source_name == source_name))
        if row is None or not isinstance(row.metadata_override, dict):
            return None
        return row.metadata_override


def _store_source_metadata_override(source_name: str, payload: dict, session_factory=SessionLocal) -> None:
    with session_factory() as db:
        row = db.scalar(select(SourceMetadata).where(SourceMetadata.source_name == source_name))
        if row is None:
            row = SourceMetadata(source_name=source_name, metadata_override=payload)
        else:
            row.metadata_override = payload
        db.add(row)
        db.commit()


def _clear_source_metadata_override(source_name: str, session_factory=SessionLocal) -> None:
    with session_factory() as db:
        row = db.scalar(select(SourceMetadata).where(SourceMetadata.source_name == source_name))
        if row is None:
            return
        db.delete(row)
        db.commit()


def _take_next_source_metadata_override(
    source_name: str,
    replay_metadata_override: dict | None,
    session_factory=SessionLocal,
) -> dict | None:
    if replay_metadata_override is not None:
        _clear_source_metadata_override(source_name, session_factory=session_factory)
        return replay_metadata_override

    stored_override = _load_source_metadata_override(source_name, session_factory=session_factory)
    if stored_override is None:
        return None

    _clear_source_metadata_override(source_name, session_factory=session_factory)
    return stored_override


def _refresh_source_metadata_from_file(db, *, file_id: int, existing_payload: dict | None = None) -> dict | None:
    existing_payload = existing_payload if isinstance(existing_payload, dict) else {}

    game_row = db.scalar(select(Game).where(Game.file_id == file_id))
    if game_row is None:
        return existing_payload or None

    existing_players_by_port: dict[int, dict] = {}
    existing_players = existing_payload.get("players") if isinstance(existing_payload, dict) else None
    if isinstance(existing_players, list):
        for player in existing_players:
            if not isinstance(player, dict):
                continue
            try:
                port = int(player.get("port"))
            except (TypeError, ValueError):
                continue
            existing_players_by_port[port] = dict(player)

    merged_payload: dict = dict(existing_payload) if isinstance(existing_payload, dict) else {}
    if game_row.stage is not None:
        merged_payload["stage"] = game_row.stage

    merged_players: list[dict] = []
    for player_row in db.scalars(select(Player).where(Player.game_id == game_row._id).order_by(Player.port)).all():
        merged_player = dict(existing_players_by_port.get(player_row.port, {}))
        merged_player["port"] = player_row.port
        if player_row.display_name:
            merged_player["display_name"] = player_row.display_name
        if player_row.tag:
            merged_player["tag"] = player_row.tag
        if player_row.connect_code:
            merged_player["slippi_code"] = player_row.connect_code
        if player_row.character_id is not None:
            merged_player["character"] = player_row.character_id
        if player_row.startgg_id:
            merged_player["startgg_id"] = player_row.startgg_id
        if player_row.parrygg_id:
            merged_player["parrygg_id"] = player_row.parrygg_id
        merged_players.append(merged_player)

    if merged_players:
        merged_payload["players"] = merged_players

    return merged_payload


def _authenticate_ftp_credentials(
    username: str,
    token_value: str,
    session_factory=SessionLocal,
) -> FTPSessionContext:
    normalized_username = username.strip()
    if not normalized_username or not token_value:
        raise AuthenticationFailed("Missing username or source token")

    token_hash = hashlib.sha256(token_value.encode("utf-8")).hexdigest()

    with session_factory() as db:
        user = db.scalar(
            select(User).where(
                User.username == normalized_username,
                User.is_active.is_(True),
            )
        )
        if user is None or user.role not in {"uploader", "superuser"}:
            raise AuthenticationFailed("Invalid account for FTP uploads")

        token_row = db.scalar(
            select(ApiToken)
            .options(selectinload(ApiToken.repositories))
            .where(
                ApiToken.user_id == user.id,
                ApiToken.token_hash == token_hash,
                ApiToken.revoked_at.is_(None),
            )
        )
        if token_row is None:
            raise AuthenticationFailed("Invalid source token")

        repositories = {repo.name for repo in token_row.repositories}
        if not repositories:
            raise AuthenticationFailed("Source token has no repository access")

        if len(repositories) == 1:
            repository_name = next(iter(repositories))
        else:
            tournament_repo_names = {
                tournament.repository.name
                for tournament in token_row.tournaments
                if tournament.repository and tournament.repository.name
            }
            if len(tournament_repo_names) != 1:
                raise AuthenticationFailed(
                    "Source token must map to exactly one repository for FTP uploads"
                )
            repository_name = next(iter(tournament_repo_names))

        return FTPSessionContext(
            user_id=user.id,
            token_id=token_row.id,
            username=user.username,
            source_name=token_row.source_name,
            repositories=repositories,
            repository_name=repository_name,
            session_home="",
        )


def _prepare_session_home(
    username: str,
    source_name: str,
    repositories: set[str],
) -> str:
    base_dir = Path(settings.FTP_STAGING_DIR)
    identity = hashlib.sha256(f"{username}\0{source_name}".encode("utf-8")).hexdigest()[:24]
    session_dir = base_dir / "resumable" / identity
    session_dir.mkdir(parents=True, exist_ok=True)

    for repository_name in repositories:
        (session_dir / repository_name).mkdir(parents=True, exist_ok=True)

    return str(session_dir)


def _parse_passive_ports(raw: str) -> range | None:
    value = raw.strip()
    if not value:
        return None
    try:
        start_raw, end_raw = value.split("-", maxsplit=1)
        start = int(start_raw)
        end = int(end_raw)
    except Exception as exc:
        raise ValueError("FTP_PASSIVE_PORTS must use format 'start-end'") from exc

    if start <= 0 or end <= 0 or end < start:
        raise ValueError("FTP_PASSIVE_PORTS must be a positive ascending range")

    return range(start, end + 1)


def start_ftp_server() -> None:
    global _server, _server_thread

    with _server_lock:
        if _server is not None:
            return

        authorizer = SourceTokenAuthorizer()
        handler_cls = ReplayFTPHandler
        handler_cls.authorizer = authorizer
        logger.info("[FTP] Using handler class: %s", handler_cls.__name__)

        masquerade_address = settings.FTP_MASQUERADE_ADDRESS.strip()
        if masquerade_address:
            handler_cls.masquerade_address = masquerade_address

        passive_ports = _parse_passive_ports(settings.FTP_PASSIVE_PORTS)
        if passive_ports is not None:
            handler_cls.passive_ports = passive_ports

        Path(settings.FTP_STAGING_DIR).mkdir(parents=True, exist_ok=True)

        _server = FTPServer((settings.FTP_HOST, settings.FTP_PORT), handler_cls)
        _server.max_cons = settings.FTP_MAX_CONNECTIONS
        _server.max_cons_per_ip = settings.FTP_MAX_CONNECTIONS_PER_IP

        _server_thread = threading.Thread(target=_server.serve_forever, kwargs={"timeout": 1.0}, daemon=True)
        _server_thread.start()

        _start_ack_repeater(passive_ports)

    logger.info("[FTP] Server listening on %s:%s", settings.FTP_HOST, settings.FTP_PORT)


def _start_ack_repeater(passive_ports: range | None) -> None:
    global _ack_repeater

    if not settings.FTP_ACK_REPEATER_ENABLED:
        return
    if passive_ports is None:
        logger.warning("[FTP][WARN] ACK repeater disabled: it needs FTP_PASSIVE_PORTS")
        return
    try:
        _ack_repeater = AckRepeaterThread(passive_ports)
    except OSError as exc:
        logger.warning("[FTP][WARN] ACK repeater disabled: %s (needs CAP_NET_RAW)", exc)
        return
    _ack_repeater.start()


def stop_ftp_server() -> None:
    global _server, _server_thread, _ack_repeater

    with _server_lock:
        if _server is None:
            return

        if _ack_repeater is not None:
            _ack_repeater.stop()
            _ack_repeater = None
        _server.close_all()
        if _server_thread is not None:
            _server_thread.join(timeout=2)

        _server = None
        _server_thread = None

    logger.info("[FTP] Server stopped")
