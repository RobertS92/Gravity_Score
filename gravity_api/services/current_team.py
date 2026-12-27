"""Resolve an athlete's current team from the live roster or current season.

``athletes.school`` is the product current-team field. Roster sync writes it
from ESPN team rosters, but season-stat ingest historically left it unchanged.
Raw scrape identity was also seed-once, so a player could keep a prior club
(LeBron James / Lakers) after current-season stats already showed the new club
(Philadelphia 76ers).

Current team for CFB, men's and women's college basketball, NFL, and NBA:

1. Current ESPN roster team, when that roster observation is at least as new
   as the current-season team.
2. Otherwise the current-season team from season stats / season-scoped ESPN.
3. Otherwise the stored ``athletes.school``.

Departed / inactive athletes keep their stored school; they are not rewritten
onto a new current team by season ingest.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

import asyncpg

from gravity_api.scrapers.clients.espn import normalize_sport
from gravity_api.scrapers.season_calendar import current_season_year
from gravity_api.scrapers.types import SeasonStatLine

logger = logging.getLogger(__name__)

CURRENT_TEAM_SPORTS = frozenset(
    {
        "cfb",
        "ncaaf",
        "ncaab_mens",
        "ncaab_womens",
        "ncaab",
        "mcbb",
        "wcbb",
        "nfl",
        "nba",
    }
)

_IDENTITY_RAW_KEYS = (
    "team",
    "school",
    "college",
    "conference",
    "position",
    "jersey_number",
    "class_year",
)

_TOT = "TOT"


def sport_uses_current_team(sport: str | None) -> bool:
    return normalize_sport(sport or "") in CURRENT_TEAM_SPORTS or (sport or "").lower() in CURRENT_TEAM_SPORTS


def _norm(value: Any) -> str:
    return " ".join(str(value or "").strip().split())


def team_labels_match(left: str | None, right: str | None) -> bool:
    a = _norm(left).lower()
    b = _norm(right).lower()
    if not a or not b:
        return False
    if a == b:
        return True
    return a in b or b in a


def prefer_display_team_name(*candidates: str | None) -> str | None:
    """Prefer a display name (``Philadelphia 76ers``) over an abbreviation."""
    labels = [_norm(c) for c in candidates if _norm(c)]
    if not labels:
        return None
    display = [c for c in labels if " " in c or len(c) > 4]
    return display[0] if display else labels[0]


def _as_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def current_season_team_from_lines(
    lines: Iterable[SeasonStatLine | Mapping[str, Any]],
    sport: str,
    *,
    on: date | None = None,
) -> tuple[str | None, str | None, datetime | None]:
    """Return ``(team_id, team_name, stats_as_of)`` for the current season.

    Uses non-total regular-season rows for the in-progress season year.
    When a player has more than one current-season team, the latest
    ``stats_as_of`` wins.
    """
    day = on or datetime.now(tz=timezone.utc).date()
    year = current_season_year(sport, day)

    best: tuple[datetime, str | None, str | None] | None = None
    for raw in lines:
        if isinstance(raw, SeasonStatLine):
            season_year = int(raw.season_year)
            season_type = raw.season_type
            team_id = str(raw.team_id or "")
            team_name = raw.team_name
            is_total = bool(raw.is_total) or team_id == _TOT
            as_of = raw.stats_as_of
        else:
            try:
                season_year = int(raw.get("season_year"))
            except (TypeError, ValueError):
                continue
            season_type = str(raw.get("season_type") or "regular")
            team_id = str(raw.get("team_id") or "")
            team_name = raw.get("team_name")
            is_total = bool(raw.get("is_total")) or team_id == _TOT
            as_of = raw.get("stats_as_of")
        if season_year != year:
            continue
        if season_type != "regular":
            continue
        if is_total or not team_id or team_id == _TOT:
            continue
        stamp = _as_datetime(as_of) or datetime.min.replace(tzinfo=timezone.utc)
        name = _norm(team_name) or None
        if best is None or stamp >= best[0]:
            best = (stamp, team_id, name)
    if best is None:
        return None, None, None
    stamp, team_id, name = best
    as_of = None if stamp == datetime.min.replace(tzinfo=timezone.utc) else stamp
    return team_id, name, as_of


def choose_current_team(
    *,
    stored_team: str | None,
    roster_team: str | None = None,
    roster_observed_at: datetime | date | str | None = None,
    season_team: str | None = None,
    season_observed_at: datetime | date | str | None = None,
    is_active: bool | None = True,
) -> str | None:
    """Pick the current team label.

    Inactive / departed athletes keep ``stored_team``. Otherwise a current
    roster observation wins when it is at least as new as the current-season
    team; a newer current-season team replaces a stale roster label.
    """
    stored = _norm(stored_team) or None
    if is_active is False:
        return stored

    roster = _norm(roster_team) or None
    season = _norm(season_team) or None
    roster_at = _as_datetime(roster_observed_at)
    season_at = _as_datetime(season_observed_at)

    if roster and season:
        if roster_at and season_at:
            return roster if roster_at >= season_at else season
        if roster_at and not season_at:
            return roster
        if season_at and not roster_at:
            return season
        # No timestamps: current roster is the identity source of truth.
        return roster
    if roster:
        return roster
    if season:
        return season
    return stored


def roster_identity_fields(fields: Mapping[str, Any]) -> dict[str, Any]:
    return {
        key: fields[key]
        for key in _IDENTITY_RAW_KEYS
        if key in fields and fields[key] is not None and fields[key] != ""
    }


async def refresh_raw_roster_identity(
    conn: asyncpg.Connection,
    *,
    athlete_id: str,
    fields: Mapping[str, Any],
) -> bool:
    """Write current roster identity into raw_athlete_data, including transfers."""
    from gravity_api.scrapers.observations import merge_raw_athlete_data

    identity = roster_identity_fields(fields)
    if not identity:
        return False
    identity.setdefault("team", identity.get("college") or identity.get("school"))
    identity.setdefault("college", identity.get("team") or identity.get("school"))
    identity["is_on_roster"] = True
    identity["roster_seeded"] = True
    await merge_raw_athlete_data(conn, athlete_id=athlete_id, fields=identity)
    return True


async def _expand_team_label(
    conn: asyncpg.Connection,
    *,
    athlete_id: str,
    sport: str,
    team_id: str | None,
    team_name: str | None,
    stored_team: str | None,
) -> str | None:
    if stored_team and team_name and team_labels_match(stored_team, team_name):
        return prefer_display_team_name(stored_team, team_name)
    display = prefer_display_team_name(team_name)
    if display and " " in display:
        return display

    try:
        snap = await conn.fetchrow(
            """SELECT team, espn_team_id FROM roster_snapshots
               WHERE athlete_id = $1::uuid AND sport = $2
               ORDER BY snapshot_date DESC
               LIMIT 1""",
            athlete_id,
            sport,
        )
        snap_team = _norm(snap["team"]) if snap and snap.get("team") else ""
        if snap_team and (
            team_labels_match(snap_team, team_name)
            or (team_id and str(snap.get("espn_team_id") or "") == str(team_id))
        ):
            return snap_team
    except Exception:
        logger.debug("roster_snapshots lookup skipped for current team", exc_info=True)

    needle = _norm(team_name)
    if needle:
        try:
            row = await conn.fetchrow(
                """SELECT school_name FROM teams
                   WHERE sport = $1
                     AND (
                       school_name ILIKE $2
                       OR school_name ILIKE $3
                     )
                   LIMIT 1""",
                sport,
                needle,
                f"%{needle}%",
            )
            if row and row.get("school_name"):
                return _norm(row["school_name"])
        except Exception:
            logger.debug("teams lookup skipped for current team", exc_info=True)

    return prefer_display_team_name(team_name, stored_team) or label


async def apply_current_team(
    conn: asyncpg.Connection,
    *,
    athlete_id: str,
    team_name: str,
    sport: str | None = None,
    conference: str | None = None,
    source: str = "current_team",
) -> bool:
    """Persist ``team_name`` as the athlete's current team when they are active."""
    team = _norm(team_name)
    if not team:
        return False
    try:
        row = await conn.fetchrow(
            """SELECT id, name, school, sport, conference, is_active
               FROM athletes WHERE id = $1::uuid""",
            athlete_id,
        )
    except Exception:
        logger.debug("apply_current_team athlete lookup failed", exc_info=True)
        return False
    if not row:
        return False
    if row.get("is_active") is False:
        return False
    row_sport = str(sport or row.get("sport") or "")
    if row_sport and not sport_uses_current_team(row_sport):
        return False

    stored = _norm(row.get("school"))
    if stored and team_labels_match(stored, team) and prefer_display_team_name(stored) == stored:
        # Already on this club; still refresh raw identity to the stored display name.
        await _refresh_raw_team(conn, athlete_id=athlete_id, team_name=stored, conference=conference)
        return False

    display = prefer_display_team_name(team, stored if team_labels_match(stored, team) else None) or team
    try:
        await conn.execute(
            """UPDATE athletes SET
                 school = $2,
                 conference = COALESCE($3, conference),
                 updated_at = NOW()
               WHERE id = $1::uuid
                 AND COALESCE(is_active, TRUE) = TRUE""",
            athlete_id,
            display,
            conference,
        )
    except asyncpg.UniqueViolationError:
        logger.warning(
            "Current-team update skipped for %s (%s → %s): unique name/school/sport",
            athlete_id,
            stored,
            display,
        )
        return False
    except Exception:
        logger.exception("Current-team update failed for %s", athlete_id)
        return False

    await _refresh_raw_team(conn, athlete_id=athlete_id, team_name=display, conference=conference)
    logger.info(
        "Current team %s athlete %s: %s → %s (%s)",
        row_sport,
        athlete_id,
        stored or "?",
        display,
        source,
    )
    return True


async def _refresh_raw_team(
    conn: asyncpg.Connection,
    *,
    athlete_id: str,
    team_name: str,
    conference: str | None,
) -> None:
    fields: dict[str, Any] = {
        "team": team_name,
        "college": team_name,
        "school": team_name,
    }
    if conference:
        fields["conference"] = conference
    try:
        await refresh_raw_roster_identity(conn, athlete_id=athlete_id, fields=fields)
    except Exception:
        logger.debug("raw current-team refresh skipped for %s", athlete_id, exc_info=True)


async def apply_current_team_from_season_lines(
    conn: asyncpg.Connection,
    *,
    athlete_id: str,
    sport: str,
    lines: Sequence[SeasonStatLine],
    on: date | None = None,
) -> bool:
    """Update current team from current-season stat lines when appropriate."""
    if not sport_uses_current_team(sport) or not lines:
        return False
    team_id, team_name, season_at = current_season_team_from_lines(lines, sport, on=on)
    if not team_id and not team_name:
        return False

    try:
        athlete = await conn.fetchrow(
            """SELECT school, sport, is_active, roster_verified_at, conference
               FROM athletes WHERE id = $1::uuid""",
            athlete_id,
        )
    except Exception:
        return False
    if not athlete or athlete.get("is_active") is False:
        return False

    stored = _norm(athlete.get("school")) or None
    roster_team = None
    roster_at = None
    try:
        snap = await conn.fetchrow(
            """SELECT team, snapshot_date FROM roster_snapshots
               WHERE athlete_id = $1::uuid
               ORDER BY snapshot_date DESC
               LIMIT 1""",
            athlete_id,
        )
        if snap and snap.get("team"):
            roster_team = _norm(snap["team"])
            roster_at = snap.get("snapshot_date")
    except Exception:
        logger.debug("roster snapshot lookup skipped during season team apply", exc_info=True)

    expanded = await _expand_team_label(
        conn,
        athlete_id=athlete_id,
        sport=str(athlete.get("sport") or sport),
        team_id=team_id,
        team_name=team_name,
        stored_team=stored,
    )
    chosen = choose_current_team(
        stored_team=stored,
        roster_team=roster_team,
        roster_observed_at=roster_at,
        season_team=expanded or team_name,
        season_observed_at=season_at,
        is_active=True,
    )
    if not chosen:
        return False
    if stored and team_labels_match(stored, chosen) and stored == prefer_display_team_name(stored, chosen):
        return False
    return await apply_current_team(
        conn,
        athlete_id=athlete_id,
        team_name=chosen,
        sport=sport,
        conference=athlete.get("conference"),
        source="current_season",
    )


async def overlay_current_team_on_athlete(
    conn: asyncpg.Connection,
    athlete: dict[str, Any],
) -> dict[str, Any]:
    """Read-path overlay so API school matches roster or current-season team."""
    sport = str(athlete.get("sport") or "")
    athlete_id = str(athlete.get("id") or "")
    if not athlete_id or not sport_uses_current_team(sport):
        return athlete
    stored = _norm(athlete.get("school")) or None
    is_active = athlete.get("is_active")
    if is_active is False:
        return athlete

    roster_team = None
    roster_at = athlete.get("roster_verified_at")
    try:
        snap = await conn.fetchrow(
            """SELECT team, snapshot_date FROM roster_snapshots
               WHERE athlete_id = $1::uuid
               ORDER BY snapshot_date DESC
               LIMIT 1""",
            athlete_id,
        )
        if snap and snap.get("team"):
            roster_team = _norm(snap["team"])
            roster_at = snap.get("snapshot_date") or roster_at
    except Exception:
        roster_team = stored

    season_team = None
    season_at = None
    try:
        year = current_season_year(sport, datetime.now(tz=timezone.utc).date())
        row = await conn.fetchrow(
            """SELECT team_id, team_name, stats_as_of
               FROM athlete_season_stats
               WHERE athlete_id = $1::uuid
                 AND sport = $2
                 AND season_year = $3
                 AND season_type = 'regular'
                 AND team_id <> 'TOT'
               ORDER BY stats_as_of DESC NULLS LAST
               LIMIT 1""",
            athlete_id,
            sport,
            year,
        )
        if row:
            season_team = await _expand_team_label(
                conn,
                athlete_id=athlete_id,
                sport=sport,
                team_id=str(row.get("team_id") or "") or None,
                team_name=row.get("team_name"),
                stored_team=stored,
            )
            season_at = row.get("stats_as_of")
    except Exception:
        logger.debug("current-season team overlay skipped", exc_info=True)

    chosen = choose_current_team(
        stored_team=stored,
        roster_team=roster_team,
        roster_observed_at=roster_at,
        season_team=season_team,
        season_observed_at=season_at,
        is_active=True if is_active is None else bool(is_active),
    )
    if chosen:
        athlete["school"] = chosen
        athlete["current_team"] = chosen
    return athlete
