import asyncio
import json
import time
import unicodedata
from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.encoders import jsonable_encoder

from fastapi.responses import FileResponse, Response, StreamingResponse
from sqlalchemy import String, and_, exists, false, func, literal_column, or_, select, update
from sqlalchemy.orm import Session, aliased

from app.api.v1.deps import get_optional_user
from app.core.config import settings
from app.core.security import create_download_signature, verify_download_signature
from app.db.session import get_db
from app.models.api_token import ApiToken
from app.models.file import File
from app.models.game import Game
from app.models.player import Player
from app.models.repository import Repository
from app.models.tournament_source import TournamentSource
from app.models.tournament_series import TournamentSeries
from app.models.user import User
from app.schemas.streaming import StreamStatusResponse, TournamentSeriesPublic
from app.schemas.replay import ReplayFileListResponse, ReplayFilePublic, ReplayPlayerPublic
from app.services.slippi_profile import fetch_profile_by_connect_code
from app.services.slpz import SLPZ_SUFFIX, SlpzDecoder, SlpzError
from app.services.stream_notify import stream_change_notifier
from app.services.stream_state import get_source_live_replay_path, get_stream_events_since, get_stream_status_snapshot
from app.services.tournament_slug import resolve_tournament_name
from app.services.view_cache import PEPPI_SUFFIX, get_cached_replay_path, prune_view_cache, rebuild_cached_replay_from_archive

router = APIRouter()

_SSE_HEARTBEAT_SECONDS = 15.0
_SSE_COALESCE_SECONDS = 0.05


def _normalize_search_term(term: str) -> str:
    """
    Normalize search term for Unicode compatibility.
    
    Converts full-width Unicode characters (common in Japanese gaming contexts)
    to their ASCII equivalents so that searching for "rebl" matches "ＲＥＢＬ".
    
    Uses NFKC normalization which performs:
    - Compatibility decomposition (full-width -> half-width)
    - Canonical composition (combining characters -> precomposed)
    """
    if not term:
        return term
    return unicodedata.normalize('NFKC', term)


def _get_search_variants(term: str) -> list[str]:
    """
    Get search variants for a term to handle Unicode normalization.
    
    Returns both the original term and its NFKC-normalized form,
    so we can match against both full-width and ASCII representations.
    """
    if not term:
        return [term]
    
    normalized = unicodedata.normalize('NFKC', term)
    variants = [term, normalized]
    
    # Remove duplicates while preserving order
    seen = set()
    result = []
    for v in variants:
        if v not in seen:
            seen.add(v)
            result.append(v)
    
    return result

_STAGE_NAMES: dict[int, str] = {
    2: "Fountain of Dreams",
    3: "Pokemon Stadium",
    4: "Peach's Castle",
    5: "Kongo Jungle",
    6: "Brinstar",
    7: "Corneria",
    8: "Yoshi's Story",
    9: "Onett",
    10: "Mute City",
    11: "Rainbow Cruise",
    12: "Jungle Japes",
    13: "Great Bay",
    14: "Hyrule Temple",
    15: "Brinstar Depths",
    16: "Yoshi's Island",
    17: "Green Greens",
    18: "Fourside",
    19: "Mushroom Kingdom I",
    20: "Mushroom Kingdom II",
    22: "Venom",
    23: "Poke Floats",
    24: "Big Blue",
    25: "Icicle Mountain",
    27: "Flat Zone",
    28: "Dream Land N64",
    29: "Yoshi's Island N64",
    30: "Kongo Jungle N64",
    31: "Battlefield",
    32: "Final Destination",
}

_CHARACTER_NAMES: dict[int, str] = {
    0: "Captain Falcon",
    1: "Donkey Kong",
    2: "Fox",
    3: "Mr. Game & Watch",
    4: "Kirby",
    5: "Bowser",
    6: "Link",
    7: "Luigi",
    8: "Mario",
    9: "Marth",
    10: "Mewtwo",
    11: "Ness",
    12: "Peach",
    13: "Pikachu",
    14: "Ice Climbers",
    15: "Jigglypuff",
    16: "Samus",
    17: "Yoshi",
    18: "Zelda",
    19: "Sheik",
    20: "Falco",
    21: "Young Link",
    22: "Dr. Mario",
    23: "Roy",
    24: "Pichu",
    25: "Ganondorf",
}


def _parse_csv_values(value: str | None) -> list[str]:
    if not value:
        return []
    items = [part.strip() for part in value.split(",") if part.strip()]
    # Preserve first occurrence order while removing duplicates.
    return list(dict.fromkeys(items))


def _parse_costume_filter_pairs(value: str | None) -> dict[int, set[int]]:
    pairs: dict[int, set[int]] = {}
    for token in _parse_csv_values(value):
        if ":" not in token:
            continue
        character_raw, costume_raw = token.split(":", 1)
        try:
            character_id = int(character_raw.strip())
            costume_id = int(costume_raw.strip())
        except ValueError:
            continue

        if character_id not in pairs:
            pairs[character_id] = set()
        pairs[character_id].add(costume_id)
    return pairs


def _extract_repo_collection(folder: str | None) -> tuple[str | None, str | None]:
    if not folder:
        return None, None

    parts = [part for part in folder.split("/") if part]
    if not parts:
        return None, None

    if parts[0] == "uploads":
        repository = parts[1] if len(parts) > 1 else None
        collection = None
        if len(parts) > 2:
            # Legacy uploads used uploads/<repo>/<YYYY>/<MM>/<DD>; avoid treating years as collections.
            maybe_collection = parts[2]
            if not (maybe_collection.isdigit() and len(maybe_collection) == 4):
                collection = maybe_collection
        return repository, collection

    repository = parts[0]
    collection = parts[1] if len(parts) > 1 else None
    return repository, collection


def _hidden_repository_names(db: Session, user: User | None) -> set[str]:
    """Private repository names the requester is not allowed to see."""
    private_names = {
        name
        for name in db.scalars(select(Repository.name).where(Repository.is_public.is_(False))).all()
        if name
    }
    if not private_names:
        return set()
    if user is None:
        return private_names
    if user.role == "superuser":
        return set()
    member_names = {repo.name for repo in user.repositories}
    return private_names - member_names


def _build_download_url(file_id: int, is_public_repository: bool) -> str:
    """Relative to the API v1 base; signed with an expiry for private repositories."""
    path = f"/replays/files/{file_id}/download"
    if is_public_repository:
        return path
    expires_at = int(time.time()) + settings.SIGNED_DOWNLOAD_TTL_SECONDS
    signature = create_download_signature(file_id, expires_at)
    return f"{path}?exp={expires_at}&sig={signature}"


def _matches_rank_filter(rank_values: list[str], player_one_rank: str | None, player_two_rank: str | None) -> bool:
    if not rank_values:
        return True

    if len(rank_values) == 1:
        target = rank_values[0]
        return player_one_rank == target or player_two_rank == target

    first, second = rank_values[0], rank_values[1]
    return (player_one_rank == first and player_two_rank == second) or (
        player_one_rank == second and player_two_rank == first
    )


def _matches_rating_filter(
    min_rating: int | None,
    max_rating: int | None,
    player_one_rating: int | None,
    player_two_rating: int | None,
) -> bool:
    if min_rating is None and max_rating is None:
        return True

    if player_one_rating is None or player_two_rating is None:
        return False

    if min_rating is not None and (player_one_rating < min_rating or player_two_rating < min_rating):
        return False

    if max_rating is not None and (player_one_rating > max_rating or player_two_rating > max_rating):
        return False

    return True


@router.get("/files/{file_id}/download")
def download_file(
    file_id: int,
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_optional_user),
    exp: int | None = Query(None),
    sig: str | None = Query(None),
) -> FileResponse:
    prune_view_cache()

    file_row = db.get(File, file_id)
    if not file_row:
        raise HTTPException(status_code=404, detail="File not found")

    repository_name, _ = _extract_repo_collection(file_row.folder)
    if repository_name and repository_name in _hidden_repository_names(db, current_user):
        if not verify_download_signature(file_id, exp, sig):
            raise HTTPException(status_code=404, detail="File not found")

    storage_root = Path(settings.REPLAY_STORAGE_DIR).resolve()
    candidate = (storage_root / file_row.folder / file_row.name).resolve()

    if storage_root not in candidate.parents and candidate != storage_root:
        raise HTTPException(status_code=400, detail="Invalid file path")
    if not candidate.exists() or not candidate.is_file():
        raise HTTPException(status_code=404, detail="Replay file is missing from storage")

    # Canonical storage uses peppi; serve temporary raw replay cache for external viewers.
    if file_row.name.endswith(PEPPI_SUFFIX):
        cached = get_cached_replay_path(file_row.folder, file_row.name)
        if not cached:
            cached = rebuild_cached_replay_from_archive(file_row.folder, file_row.name)
        if not cached:
            raise HTTPException(
                status_code=404,
                detail="Raw replay cache/archive is unavailable for this file",
            )
        media_type = "application/x-slippi-replay"
        return FileResponse(path=cached, filename=cached.name, media_type=media_type)

    media_type = "application/octet-stream"
    if candidate.suffix.lower() == ".slp":
        media_type = "application/x-slippi-replay"
    elif candidate.suffix.lower() == ".zlp":
        media_type = "application/x-slippi-replay"

    return FileResponse(path=candidate, filename=file_row.name, media_type=media_type)


@router.get("/stream/sources/{source_name}/download")
def download_live_source_file(source_name: str) -> Response:
    staged_path = get_source_live_replay_path(source_name)
    if staged_path is None:
        raise HTTPException(status_code=404, detail="No active live replay for source")

    staging_root = Path(settings.FTP_STAGING_DIR).resolve()
    candidate = staged_path.resolve()

    if staging_root not in candidate.parents and candidate != staging_root:
        raise HTTPException(status_code=400, detail="Invalid live replay path")
    if not candidate.exists() or not candidate.is_file():
        raise HTTPException(status_code=404, detail="Live replay is unavailable")

    if candidate.suffix.lower() == SLPZ_SUFFIX:
        try:
            decoder = SlpzDecoder()
            decoded = decoder.feed(candidate.read_bytes()) + decoder.flush()
        except (OSError, SlpzError):
            raise HTTPException(status_code=404, detail="Live replay is unavailable")
        return Response(
            content=decoded,
            media_type="application/x-slippi-replay",
            headers={"Content-Disposition": f'attachment; filename="{candidate.name[:-1]}"'},
        )

    media_type = "application/octet-stream"
    if candidate.suffix.lower() in {".slp", ".zlp"}:
        media_type = "application/x-slippi-replay"

    return FileResponse(path=candidate, filename=candidate.name, media_type=media_type)


@router.get("/filters")
def list_replay_filters(
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_optional_user),
) -> dict[str, list[str]]:
    folders = db.scalars(select(File.folder).distinct()).all()
    source_names = db.scalars(select(ApiToken.source_name).distinct()).all()
    public_repository_names = db.scalars(
        select(Repository.name).where(Repository.is_public.is_(True)).distinct()
    ).all()
    tournament_names = db.scalars(
        select(func.coalesce(TournamentSeries.current_tournament_name, TournamentSeries.name))
        .join(Repository, Repository.id == TournamentSeries.repository_id)
        .where(Repository.is_public.is_(True))
        .distinct()
    ).all()

    repositories: set[str] = {name for name in public_repository_names if name}
    sources = {name for name in source_names if name}

    hidden_repositories = _hidden_repository_names(db, current_user)
    for folder in folders:
        repository, collection = _extract_repo_collection(folder)
        if repository and repository in hidden_repositories:
            continue
        if repository:
            repositories.add(repository)
        # Keep parsed source as fallback for non-token historical imports.
        if collection:
            sources.add(collection)

    return {
        "repositories": sorted(repositories),
        "tournaments": sorted({name for name in tournament_names if name}),
        "sources": sorted(sources),
        # Backward compatibility for clients still using collection naming.
        "collections": sorted(sources),
    }


@router.get("/files", response_model=ReplayFileListResponse)
def list_files(
    db: Session = Depends(get_db),
    limit: int = Query(50, ge=1, le=200),
    cursor: int | None = Query(None),
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    keyword: str | None = Query(None),
    character: str | None = Query(None),
    costume: str | None = Query(None),
    ranked: int | None = Query(None, ge=0, le=1),
    player: str | None = Query(None),
    rank: str | None = Query(None),
    min_rank: int | None = Query(None),
    max_rank: int | None = Query(None),
    repository: str | None = Query(None),
    tournament: str | None = Query(None),
    source: str | None = Query(None),
    collection: str | None = Query(None),
    handwarmer: str | None = Query(None),
    include_handwarmers: int | None = Query(None, ge=0, le=1),
    current_user: User | None = Depends(get_optional_user),
) -> ReplayFileListResponse:
    player_one = aliased(Player)
    player_two = aliased(Player)

    stmt_ids = (
        select(File._id)
        .select_from(File)
        .join(Game, Game.file_id == File._id, isouter=True)
        .join(Player, Player.game_id == Game._id, isouter=True)
    )

    conditions = []

    for hidden_repo_name in _hidden_repository_names(db, current_user):
        conditions.append(
            ~or_(
                File.folder == hidden_repo_name,
                File.folder.ilike(f"{hidden_repo_name}/%"),
                File.folder.ilike(f"uploads/{hidden_repo_name}/%"),
            )
        )

    if cursor is not None:
        conditions.append(File._id < cursor)

    if date_from:
        conditions.append(Game.start_time >= date_from)

    if date_to:
        conditions.append(Game.start_time <= f"{date_to}T23:59:59.999Z")

    supports_normalize = db.get_bind().dialect.name == "postgresql"

    if keyword:
        # Normalize search term for Unicode compatibility
        # For PostgreSQL, we normalize both the search term and database values
        # For SQLite (testing), we'll use a fallback approach
        normalized_kw = _normalize_search_term(keyword)
        for kw in [part.lower() for part in normalized_kw.split() if part.strip()]:
            pattern = f"%{kw}%"
            matching_stage_ids = [sid for sid, name in _STAGE_NAMES.items() if kw in name.lower()]
            matching_char_ids = [cid for cid, name in _CHARACTER_NAMES.items() if kw in name.lower()]
            player_for_keyword = aliased(Player)
            
            # PostgreSQL has normalize() for Unicode-aware search; SQLite does
            # not, and expression construction never raises, so a try/except
            # around it cannot work: pick the variant from the dialect up front.
            if supports_normalize:
                # Normalize database values using PostgreSQL's normalize function.
                # The form argument is a SQL keyword (unquoted), not a bind parameter:
                # func.normalize(col, 'NFKC') would render normalize(col, $N) which is
                # a syntax error server-side, so we inject it as a literal keyword.
                normalized_display = func.normalize(player_for_keyword.display_name, literal_column("NFKC"))
                normalized_connect = func.normalize(player_for_keyword.connect_code, literal_column("NFKC"))
                normalized_tag = func.normalize(player_for_keyword.tag, literal_column("NFKC"))
                
                player_kw_match = exists(
                    select(player_for_keyword._id)
                    .select_from(player_for_keyword)
                    .where(
                        and_(
                            player_for_keyword.game_id == Game._id,
                            or_(
                                normalized_display.ilike(pattern),
                                normalized_connect.ilike(pattern),
                                normalized_tag.ilike(pattern),
                                player_for_keyword.character_id.in_(matching_char_ids) if matching_char_ids else false(),
                            ),
                        )
                    )
                )
            else:
                player_kw_match = exists(
                    select(player_for_keyword._id)
                    .select_from(player_for_keyword)
                    .where(
                        and_(
                            player_for_keyword.game_id == Game._id,
                            or_(
                                player_for_keyword.display_name.ilike(pattern),
                                player_for_keyword.connect_code.ilike(pattern),
                                player_for_keyword.tag.ilike(pattern),
                                player_for_keyword.character_id.in_(matching_char_ids) if matching_char_ids else false(),
                            ),
                        )
                    )
                )
            
            kw_clauses: list = [
                File.folder.ilike(pattern),
                File.name.ilike(pattern),
                player_kw_match,
            ]
            if matching_stage_ids:
                kw_clauses.append(Game.stage.in_(matching_stage_ids))
            conditions.append(or_(*kw_clauses))

    if character:
        character_ids = set()
        for raw in character.split(","):
            raw = raw.strip()
            if not raw:
                continue
            try:
                character_ids.add(int(raw))
            except ValueError:
                continue
        if character_ids:
            for character_id in character_ids:
                player_for_character = aliased(Player)
                conditions.append(
                    exists(
                        select(player_for_character._id)
                        .select_from(player_for_character)
                        .where(
                            and_(
                                player_for_character.game_id == Game._id,
                                player_for_character.character_id == character_id,
                            )
                        )
                    )
                )

    costume_pairs = _parse_costume_filter_pairs(costume)
    if costume_pairs:
        for character_id, costume_ids in costume_pairs.items():
            if not costume_ids:
                continue
            player_for_costume = aliased(Player)
            conditions.append(
                exists(
                    select(player_for_costume._id)
                    .select_from(player_for_costume)
                    .where(
                        and_(
                            player_for_costume.game_id == Game._id,
                            player_for_costume.character_id == character_id,
                            player_for_costume.costume_id.in_(costume_ids),
                        )
                    )
                )
            )

    if ranked is not None:
        conditions.append(Game.is_ranked == ranked)

    if player:
        # Normalize search term for Unicode compatibility
        normalized_player = _normalize_search_term(player.strip())
        player_pattern = f"%{normalized_player}%"
        
        if supports_normalize:
            # The form argument is a SQL keyword (unquoted); see the keyword-search
            # block above for why literal_column is required here.
            normalized_connect = func.normalize(Player.connect_code, literal_column("NFKC"))
            normalized_display = func.normalize(Player.display_name, literal_column("NFKC"))
            normalized_tag = func.normalize(Player.tag, literal_column("NFKC"))
            normalized_user_id = func.normalize(Player.user_id, literal_column("NFKC"))
            
            conditions.append(
                or_(
                    normalized_connect.ilike(player_pattern),
                    normalized_display.ilike(player_pattern),
                    normalized_tag.ilike(player_pattern),
                    normalized_user_id.ilike(player_pattern),
                )
            )
        else:
            conditions.append(
                or_(
                    Player.connect_code.ilike(player_pattern),
                    Player.display_name.ilike(player_pattern),
                    Player.tag.ilike(player_pattern),
                    Player.user_id.ilike(player_pattern),
                )
            )

    repository_values = _parse_csv_values(repository)
    tournament_values = _parse_csv_values(tournament)
    if tournament_values:
        tournament_repo_names = db.scalars(
            select(Repository.name)
            .select_from(TournamentSeries)
            .join(Repository, Repository.id == TournamentSeries.repository_id)
            .where(func.coalesce(TournamentSeries.current_tournament_name, TournamentSeries.name).in_(tournament_values))
        ).all()

        if not tournament_repo_names:
            conditions.append(false())
        else:
            repository_values.extend(tournament_repo_names)

    if repository_values:
        repo_clauses = []
        for repo_name in list(dict.fromkeys(repository_values)):
            repo_clauses.extend(
                [
                    File.folder == repo_name,
                    File.folder.ilike(f"{repo_name}/%"),
                    File.folder.ilike(f"uploads/{repo_name}/%"),
                ]
            )
        conditions.append(or_(*repo_clauses))

    source_values = _parse_csv_values(source)
    if not source_values:
        source_values = _parse_csv_values(collection)
    if source_values:
        source_clauses = []
        for source_name in source_values:
            source_clauses.extend(
                [
                    File.folder == source_name,
                    File.folder.ilike(f"{source_name}/%"),
                    File.folder.ilike(f"%/{source_name}"),
                    File.folder.ilike(f"%/{source_name}/%"),
                ]
            )
        conditions.append(or_(*source_clauses))

    handwarmer_values = [value.lower() for value in _parse_csv_values(handwarmer)]
    if handwarmer_values:
        normalized_values = []
        for value in handwarmer_values:
            if value in {"real", "handwarmer", "unknown"}:
                normalized_values.append(value)
        if normalized_values:
            conditions.append(Game.handwarmer_label.in_(normalized_values))
    elif include_handwarmers != 1:
        # Default behavior: hide likely handwarmers unless explicitly included.
        # Rows without a parsed game/classification remain visible.
        # Also hide legacy rows marked unknown due to insufficient human players.
        conditions.append(
            or_(
                Game.handwarmer_label.is_(None),
                and_(
                    Game.handwarmer_label != "handwarmer",
                    or_(Game.handwarmer_reason.is_(None), Game.handwarmer_reason != "insufficient_humans"),
                ),
            )
        )

    rank_values = _parse_csv_values(rank)[:2]

    if conditions:
        stmt_ids = stmt_ids.where(and_(*conditions))

    file_ids = db.scalars(stmt_ids.distinct().order_by(File._id.desc()).limit(limit + 1)).all()
    has_more = len(file_ids) > limit
    file_ids = file_ids[:limit]

    if not file_ids:
        return ReplayFileListResponse(items=[], next_cursor=None)

    details = db.execute(
        select(
            File._id.label("file_id"),
            File.folder.label("folder"),
            File.name.label("name"),
            File.tournament_name.label("tournament_name"),
            File.size_bytes.label("size_bytes"),
            File.birth_time.label("birth_time"),
            Game._id.label("game_id"),
            Game.stream_game_id.label("stream_game_id"),
            func.coalesce(player_one.display_name, player_one.connect_code, player_one.tag).label("player_1"),
            func.coalesce(player_two.display_name, player_two.connect_code, player_two.tag).label("player_2"),
            player_one.character_id.label("player_1_character_id"),
            player_one.character_color.label("player_1_character_color"),
            player_one.costume_id.label("player_1_costume_id"),
            player_one.port.label("player_1_port"),
            player_one.type.label("player_1_type"),
            player_one.connect_code.label("player_1_connect_code"),
            player_one.is_winner.label("player_1_is_winner"),
            player_one.rank.label("player_1_rank"),
            player_one.rating.label("player_1_rating"),
            player_two.character_id.label("player_2_character_id"),
            player_two.character_color.label("player_2_character_color"),
            player_two.costume_id.label("player_2_costume_id"),
            player_two.port.label("player_2_port"),
            player_two.type.label("player_2_type"),
            player_two.connect_code.label("player_2_connect_code"),
            player_two.is_winner.label("player_2_is_winner"),
            player_two.rank.label("player_2_rank"),
            player_two.rating.label("player_2_rating"),
            Game.stage.label("stage"),
            Game.is_teams.label("is_teams"),
            Game.last_frame.label("last_frame"),
            Game.handwarmer_label.label("handwarmer_label"),
            Game.handwarmer_reason.label("handwarmer_reason"),
            Game.handwarmer_score.label("handwarmer_score"),
            Game.handwarmer_version.label("handwarmer_version"),
            func.coalesce(Game.start_time, File.birth_time).label("datetime_played"),
        )
        .select_from(File)
        .join(Game, Game.file_id == File._id, isouter=True)
        .join(
            player_one,
            and_(
                player_one.game_id == Game._id,
                player_one.port == select(func.min(Player.port)).where(Player.game_id == Game._id).scalar_subquery(),
            ),
            isouter=True,
        )
        .join(
            player_two,
            and_(
                player_two.game_id == Game._id,
                player_two.port == select(func.min(Player.port)).where(
                    and_(Player.game_id == Game._id, Player.port > player_one.port)
                ).scalar_subquery(),
            ),
            isouter=True,
        )
        .where(File._id.in_(file_ids))
        .order_by(File._id.desc())
    ).all()

    details_by_id = {row.file_id: row for row in details}

    game_ids = [row.game_id for row in details if row.game_id is not None]
    players_by_game_id: dict[int, list[object]] = {}
    if game_ids:
        player_rows = db.execute(
            select(
                Player.game_id.label("game_id"),
                Player.port.label("port"),
                Player.type.label("type"),
                Player.character_id.label("character_id"),
                Player.character_color.label("character_color"),
                Player.costume_id.label("costume_id"),
                Player.team_id.label("team_id"),
                Player.display_name.label("display_name"),
                Player.tag.label("tag"),
                Player.connect_code.label("connect_code"),
                Player.is_winner.label("is_winner"),
                Player.rank.label("rank"),
                Player.rating.label("rating"),
            )
            .where(Player.game_id.in_(game_ids))
            .order_by(Player.game_id.asc(), Player.port.asc())
        ).all()

        for player_row in player_rows:
            players_by_game_id.setdefault(player_row.game_id, []).append(player_row)

    repo_source_pairs = {
        (_extract_repo_collection(row.folder)[0], _extract_repo_collection(row.folder)[1])
        for row in details
    }
    repo_names = {repo for repo, _ in repo_source_pairs if repo}
    source_names = {source for _, source in repo_source_pairs if source}

    public_repo_names = (
        set(
            db.scalars(
                select(Repository.name).where(
                    Repository.name.in_(repo_names), Repository.is_public.is_(True)
                )
            ).all()
        )
        if repo_names
        else set()
    )

    resolved_tournament_by_repo_source: dict[tuple[str, str], str] = {}
    resolved_tournament_by_repo: dict[str, str] = {}
    if repo_names:
        tournament_rows = db.execute(
            select(
                TournamentSeries.id,
                Repository.name,
                TournamentSeries.name,
                TournamentSeries.current_tournament_name,
                TournamentSeries.current_tournament_name_fetched_at,
                TournamentSeries.provider,
                TournamentSeries.slug,
                ApiToken.source_name,
            )
            .select_from(TournamentSeries)
            .join(Repository, Repository.id == TournamentSeries.repository_id)
            .outerjoin(TournamentSource, TournamentSource.tournament_id == TournamentSeries.id)
            .outerjoin(ApiToken, ApiToken.id == TournamentSource.token_id)
            .where(Repository.name.in_(repo_names))
        ).all()

        resolved_name_by_series_id: dict[int, str] = {}
        pending_series_updates: dict[int, tuple[str | None, object | None]] = {}
        for (
            series_id,
            _repo_name,
            series_name,
            current_tournament_name,
            current_tournament_name_fetched_at,
            provider,
            slug,
            _source_name,
        ) in tournament_rows:
            if series_id in resolved_name_by_series_id:
                continue

            resolved_name = current_tournament_name
            resolved_fetched_at = current_tournament_name_fetched_at
            if provider and slug:
                fetched_name, fetched_at = resolve_tournament_name(
                    provider,
                    slug,
                    cached_name=current_tournament_name,
                    cached_at=current_tournament_name_fetched_at,
                    force_refresh=False,
                )
                resolved_name = fetched_name or resolved_name
                resolved_fetched_at = fetched_at or resolved_fetched_at

            # Persist refreshed values so the 24h tournament-name cache is reused.
            if (
                resolved_name != current_tournament_name
                or resolved_fetched_at != current_tournament_name_fetched_at
            ):
                pending_series_updates[series_id] = (resolved_name, resolved_fetched_at)

            resolved_name_by_series_id[series_id] = resolved_name or series_name

        if pending_series_updates:
            for series_id, (resolved_name, resolved_fetched_at) in pending_series_updates.items():
                db.execute(
                    update(TournamentSeries)
                    .where(TournamentSeries.id == series_id)
                    .values(
                        current_tournament_name=resolved_name,
                        current_tournament_name_fetched_at=resolved_fetched_at,
                    )
                )
            db.commit()

        for series_id, repo_name, _series_name, _current_name, _current_at, _provider, _slug, source_name in tournament_rows:
            resolved_name = resolved_name_by_series_id.get(series_id)
            if not repo_name or not resolved_name:
                continue

            if repo_name not in resolved_tournament_by_repo:
                resolved_tournament_by_repo[repo_name] = resolved_name

            if source_name and source_name in source_names:
                resolved_tournament_by_repo_source[(repo_name, source_name)] = resolved_name

    should_enrich_profiles = True
    profile_by_code = {}
    if should_enrich_profiles:
        connect_codes = set()
        for row in details:
            if row.player_1_connect_code:
                connect_codes.add(row.player_1_connect_code)
            if row.player_2_connect_code:
                connect_codes.add(row.player_2_connect_code)

        profile_by_code = {code: fetch_profile_by_connect_code(code) for code in connect_codes}

    items = []
    for file_id in file_ids:
        row = details_by_id.get(file_id)
        if row is None:
            items.append(
                ReplayFilePublic(
                    id=file_id,
                    folder="",
                    name="",
                    stream_game_id=None,
                    resolved_tournament_name=None,
                    repository_is_public=False,
                    size_bytes=0,
                    birth_time=None,
                    player_1=None,
                    player_2=None,
                    player_1_info=None,
                    player_2_info=None,
                    stage=None,
                    game_duration=None,
                    datetime_played=None,
                    handwarmer_label=None,
                    handwarmer_reason=None,
                    handwarmer_score=None,
                    handwarmer_version=None,
                )
            )
            continue

        duration_seconds = row.last_frame // 60 if row.last_frame is not None else None
        player_one_profile = profile_by_code.get(row.player_1_connect_code)
        player_two_profile = profile_by_code.get(row.player_2_connect_code)
        player_one_rank = row.player_1_rank or (player_one_profile.rank if player_one_profile else None)
        player_two_rank = row.player_2_rank or (player_two_profile.rank if player_two_profile else None)
        player_one_rating = row.player_1_rating if row.player_1_rating is not None else (player_one_profile.rating if player_one_profile else None)
        player_two_rating = row.player_2_rating if row.player_2_rating is not None else (player_two_profile.rating if player_two_profile else None)

        if not _matches_rank_filter(rank_values, player_one_rank, player_two_rank):
            continue
        if not _matches_rating_filter(min_rank, max_rank, player_one_rating, player_two_rating):
            continue

        normalized_players: list[ReplayPlayerPublic] = []
        for player_row in players_by_game_id.get(row.game_id, []):
            profile = profile_by_code.get(player_row.connect_code)
            rank_value = player_row.rank or (profile.rank if profile else None)
            rating_value = player_row.rating if player_row.rating is not None else (profile.rating if profile else None)
            name_value = player_row.display_name or player_row.connect_code or player_row.tag

            normalized_players.append(
                ReplayPlayerPublic(
                    name=name_value,
                    connect_code=player_row.connect_code,
                    character_id=player_row.character_id,
                    character_color=player_row.character_color,
                    costume_id=player_row.costume_id,
                    team_id=player_row.team_id,
                    port=player_row.port,
                    type=player_row.type,
                    is_cpu=player_row.type == 1,
                    is_winner=player_row.is_winner,
                    rank=rank_value,
                    rating=rating_value,
                )
            )

        repository_name, source_name = _extract_repo_collection(row.folder)
        resolved_tournament_name = row.tournament_name
        if repository_name and source_name:
            resolved_tournament_name = (
                resolved_tournament_name
                or resolved_tournament_by_repo_source.get((repository_name, source_name))
            )
        if not resolved_tournament_name and repository_name:
            resolved_tournament_name = resolved_tournament_by_repo.get(repository_name)

        is_public_repository = bool(repository_name and repository_name in public_repo_names)
        items.append(
            ReplayFilePublic(
                id=row.file_id,
                folder=row.folder,
                name=row.name,
                stream_game_id=row.stream_game_id,
                source_name=source_name,
                resolved_tournament_name=resolved_tournament_name,
                repository_is_public=is_public_repository,
                download_url=_build_download_url(row.file_id, is_public_repository),
                size_bytes=row.size_bytes,
                birth_time=row.birth_time,
                player_1=row.player_1,
                player_2=row.player_2,
                player_1_info=ReplayPlayerPublic(
                    name=row.player_1,
                    connect_code=row.player_1_connect_code,
                    character_id=row.player_1_character_id,
                    character_color=row.player_1_character_color,
                    costume_id=row.player_1_costume_id,
                    port=row.player_1_port,
                    type=row.player_1_type,
                    is_cpu=row.player_1_type == 1,
                    is_winner=row.player_1_is_winner,
                    rank=player_one_rank,
                    rating=player_one_rating,
                ),
                player_2_info=ReplayPlayerPublic(
                    name=row.player_2,
                    connect_code=row.player_2_connect_code,
                    character_id=row.player_2_character_id,
                    character_color=row.player_2_character_color,
                    costume_id=row.player_2_costume_id,
                    port=row.player_2_port,
                    type=row.player_2_type,
                    is_cpu=row.player_2_type == 1,
                    is_winner=row.player_2_is_winner,
                    rank=player_two_rank,
                    rating=player_two_rating,
                ),
                players=normalized_players,
                stage=row.stage,
                is_teams=bool(row.is_teams),
                game_duration=duration_seconds,
                datetime_played=row.datetime_played,
                handwarmer_label=row.handwarmer_label,
                handwarmer_reason=row.handwarmer_reason,
                handwarmer_score=row.handwarmer_score,
                handwarmer_version=row.handwarmer_version,
            )
        )

    next_cursor = file_ids[-1] if has_more else None

    return ReplayFileListResponse(
        items=items,
        next_cursor=next_cursor,
    )


@router.get("/stream/tournaments", response_model=list[TournamentSeriesPublic])
def list_stream_tournaments(db: Session = Depends(get_db)) -> list[TournamentSeriesPublic]:
    tournaments = db.scalars(select(TournamentSeries).order_by(TournamentSeries.name.asc())).all()
    return [TournamentSeriesPublic.model_validate(tournament) for tournament in tournaments]


# Server-side bookkeeping on stream rows that must not reach anonymous SSE clients.
_SSE_PRIVATE_SOURCE_KEYS = frozenset({"active_staged_path", "pending_enrichment", "preview_seeded_from_enrichment"})


def _encode_stream_sources(source_names: set[str] | None) -> tuple[dict, list, str]:
    """Snapshot + JSON-encode the live sources; CPU-bound, run off the event loop."""
    snapshot = get_stream_status_snapshot(source_names)
    public_rows = [{k: v for k, v in row.items() if k not in _SSE_PRIVATE_SOURCE_KEYS} for row in snapshot["sources"]]
    sources = jsonable_encoder(public_rows)
    signature = json.dumps(sources, separators=(",", ":"), sort_keys=True)
    return snapshot, sources, signature


@router.get("/stream/events")
async def stream_events(
    request: Request,
    db: Session = Depends(get_db),
    tournament_id: int | None = Query(None),
):
    tournament = None
    source_names: set[str] | None = None
    if tournament_id is not None:
        tournament = db.get(TournamentSeries, tournament_id)
        if not tournament:
            async def empty_stream():
                yield "event: snapshot\ndata: {\"tournament\": null, \"sources\": [], \"events\": []}\n\n"

            return StreamingResponse(empty_stream(), media_type="text/event-stream")
        source_names = {token.source_name for token in tournament.sources}
    tournament_payload = TournamentSeriesPublic.model_validate(tournament).model_dump() if tournament else None
    # Don't hold a pooled DB connection for the lifetime of the SSE stream.
    db.close()

    try:
        cursor = int(request.headers.get("last-event-id", "0") or "0")
    except ValueError:
        cursor = 0

    snapshot, encoded_sources, sources_signature = await asyncio.to_thread(_encode_stream_sources, source_names)
    payload = {
        "tournament": tournament_payload,
        "sources": encoded_sources,
        "events": jsonable_encoder(snapshot["events"]),
    }

    max_event_id = max((int(event.get("event_id", 0)) for event in snapshot["events"]), default=0)
    cursor = max(cursor, max_event_id)

    async def event_stream():
        nonlocal cursor, sources_signature

        yield f"event: snapshot\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n"
        last_emit = time.monotonic()

        while True:
            # Sleep until Postgres NOTIFYs a stream-state change (or the heartbeat
            # interval elapses); no DB query runs while nothing is happening.
            changed = await stream_change_notifier.wait_for_change(timeout=_SSE_HEARTBEAT_SECONDS)
            if await request.is_disconnected():
                break
            if changed:
                # A game start produces a burst of writes; let them coalesce.
                await asyncio.sleep(_SSE_COALESCE_SECONDS)

            emitted = False
            for event_row in await run_in_threadpool(get_stream_events_since, cursor, source_names):
                encoded = json.dumps(jsonable_encoder(event_row), separators=(",", ":"))
                event_id = int(event_row.get("event_id", 0))
                if event_id <= cursor:
                    continue
                cursor = event_id
                emitted = True
                yield f"id: {event_id}\nevent: stream_event\ndata: {encoded}\n\n"

            _snapshot, current_sources, current_sources_signature = await asyncio.to_thread(
                _encode_stream_sources, source_names
            )
            if current_sources_signature != sources_signature:
                sources_signature = current_sources_signature
                status_payload = {
                    "tournament": payload["tournament"],
                    "sources": current_sources,
                }
                yield f"event: status\ndata: {json.dumps(status_payload, separators=(',', ':'))}\n\n"
                emitted = True

            now = time.monotonic()
            if emitted:
                last_emit = now
            elif now - last_emit >= _SSE_HEARTBEAT_SECONDS:
                last_emit = now
                yield f"event: heartbeat\ndata: {{\"cursor\":{cursor}}}\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/stream/status", response_model=StreamStatusResponse)
def get_stream_status(
    db: Session = Depends(get_db),
    tournament_id: int | None = Query(None),
) -> StreamStatusResponse:
    tournament = None
    source_names: set[str] | None = None
    if tournament_id is not None:
        tournament = db.get(TournamentSeries, tournament_id)
        if not tournament:
            return StreamStatusResponse(tournament=None, sources=[], events=[])
        source_names = {token.source_name for token in tournament.sources}

    snapshot = get_stream_status_snapshot(source_names)

    repository_names: set[str] = set()
    source_names_in_snapshot: set[str] = set()
    for source_row in snapshot["sources"]:
        source_name = source_row.get("source_name")
        if source_name:
            source_names_in_snapshot.add(source_name)
        for repository_name in source_row.get("repositories") or []:
            if repository_name:
                repository_names.add(repository_name)

    for event_row in snapshot["events"]:
        source_name = event_row.get("source_name")
        if source_name:
            source_names_in_snapshot.add(source_name)
        repository_name = event_row.get("repository")
        if repository_name:
            repository_names.add(repository_name)

    resolved_tournament_by_repo_source: dict[tuple[str, str], str] = {}
    resolved_tournament_by_repo: dict[str, str] = {}
    if repository_names:
        tournament_rows = db.execute(
            select(
                TournamentSeries.id,
                Repository.name,
                TournamentSeries.name,
                TournamentSeries.current_tournament_name,
                TournamentSeries.current_tournament_name_fetched_at,
                TournamentSeries.provider,
                TournamentSeries.slug,
                ApiToken.source_name,
            )
            .select_from(TournamentSeries)
            .join(Repository, Repository.id == TournamentSeries.repository_id)
            .outerjoin(TournamentSource, TournamentSource.tournament_id == TournamentSeries.id)
            .outerjoin(ApiToken, ApiToken.id == TournamentSource.token_id)
            .where(Repository.name.in_(repository_names))
        ).all()

        resolved_name_by_series_id: dict[int, str] = {}
        pending_series_updates: dict[int, tuple[str | None, object | None]] = {}
        for (
            series_id,
            _repo_name,
            series_name,
            current_tournament_name,
            current_tournament_name_fetched_at,
            provider,
            slug,
            _source_name,
        ) in tournament_rows:
            if series_id in resolved_name_by_series_id:
                continue

            resolved_name = current_tournament_name
            resolved_fetched_at = current_tournament_name_fetched_at
            if provider and slug:
                fetched_name, fetched_at = resolve_tournament_name(
                    provider,
                    slug,
                    cached_name=current_tournament_name,
                    cached_at=current_tournament_name_fetched_at,
                    force_refresh=False,
                )
                resolved_name = fetched_name or resolved_name
                resolved_fetched_at = fetched_at or resolved_fetched_at

            if (
                resolved_name != current_tournament_name
                or resolved_fetched_at != current_tournament_name_fetched_at
            ):
                pending_series_updates[series_id] = (resolved_name, resolved_fetched_at)

            resolved_name_by_series_id[series_id] = resolved_name or series_name

        if pending_series_updates:
            for series_id, (resolved_name, resolved_fetched_at) in pending_series_updates.items():
                db.execute(
                    update(TournamentSeries)
                    .where(TournamentSeries.id == series_id)
                    .values(
                        current_tournament_name=resolved_name,
                        current_tournament_name_fetched_at=resolved_fetched_at,
                    )
                )
            db.commit()

        for (
            series_id,
            repository_name,
            _series_name,
            _current_name,
            _current_at,
            _provider,
            _slug,
            source_name,
        ) in tournament_rows:
            resolved_name = resolved_name_by_series_id.get(series_id)
            if not repository_name or not resolved_name:
                continue

            if repository_name not in resolved_tournament_by_repo:
                resolved_tournament_by_repo[repository_name] = resolved_name

            if source_name and source_name in source_names_in_snapshot:
                resolved_tournament_by_repo_source[(repository_name, source_name)] = resolved_name

    connect_codes: set[str] = set()
    for source_row in snapshot["sources"]:
        for preview in source_row.get("player_preview") or []:
            slippi_code = (preview.get("slippi_code") or "").strip()
            if slippi_code:
                connect_codes.add(slippi_code)

    profile_by_code = {code: fetch_profile_by_connect_code(code) for code in connect_codes}

    enriched_sources: list[dict] = []
    for source_row in snapshot["sources"]:
        source_payload = dict(source_row)
        enriched_preview = []
        rank_lookup_complete = True
        for preview in source_row.get("player_preview") or []:
            slippi_code = (preview.get("slippi_code") or "").strip() or None
            profile = profile_by_code.get(slippi_code) if slippi_code else None
            if slippi_code and slippi_code not in profile_by_code:
                rank_lookup_complete = False
            # Normalize the live preview into the exact same player shape the
            # finished-replay endpoint returns, using the same name resolution
            # (display_name -> connect_code -> tag). The controller sidecar only
            # knows identity fields; character/type/winner are unknown until the
            # SLP is parsed, so they stay null here.
            enriched_preview.append(
                {
                    "name": preview.get("display_name") or slippi_code or preview.get("tag"),
                    "connect_code": slippi_code,
                    "character_id": preview.get("character_id"),
                    "character_color": None,
                    "costume_id": None,
                    "port": preview.get("port"),
                    "type": preview.get("type"),
                    "is_cpu": bool(preview.get("is_cpu")),
                    "is_winner": None,
                    "rank": profile.rank if profile else None,
                    "rating": profile.rating if profile else None,
                }
            )
        source_payload["player_preview"] = enriched_preview
        source_payload["rank_lookup_complete"] = rank_lookup_complete

        source_name = source_row.get("source_name")
        repositories = source_row.get("repositories") or []
        resolved_name = None
        for repository_name in repositories:
            resolved_name = (
                resolved_tournament_by_repo_source.get((repository_name, source_name))
                or resolved_tournament_by_repo.get(repository_name)
            )
            if resolved_name:
                break
        source_payload["resolved_tournament_name"] = resolved_name
        enriched_sources.append(source_payload)

    enriched_events: list[dict] = []
    for event_row in snapshot["events"]:
        event_payload = dict(event_row)
        source_name = event_row.get("source_name")
        repository_name = event_row.get("repository")
        event_payload["resolved_tournament_name"] = (
            resolved_tournament_by_repo_source.get((repository_name, source_name))
            or resolved_tournament_by_repo.get(repository_name)
        )
        enriched_events.append(event_payload)

    return StreamStatusResponse(
        tournament=TournamentSeriesPublic.model_validate(tournament) if tournament else None,
        sources=enriched_sources,
        events=enriched_events,
    )
