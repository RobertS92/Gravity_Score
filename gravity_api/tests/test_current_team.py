"""Current team comes from the live roster or current-season source."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from gravity_api.scrapers.parsers.espn_stats import parse_v3_season_stat_lines
from gravity_api.scrapers.season_calendar import current_season_year
from gravity_api.scrapers.types import SeasonStatLine
from gravity_api.services.current_team import (
    apply_current_team,
    apply_current_team_from_season_lines,
    choose_current_team,
    current_season_team_from_lines,
    overlay_current_team_on_athlete,
    refresh_raw_roster_identity,
)
from gravity_api.services.roster_retirement import departure_status

FIXTURES = Path(__file__).parent / "fixtures" / "espn" / "nba" / "1966"
AS_OF = datetime(2026, 12, 26, 18, 0, tzinfo=timezone.utc)
ON = AS_OF.date()


def _line(
    *,
    sport: str,
    year: int,
    team_id: str,
    team_name: str | None,
    is_total: bool = False,
    as_of: datetime | None = None,
) -> SeasonStatLine:
    return SeasonStatLine(
        league=sport,
        season_year=year,
        season_type="regular",
        team_id=team_id,
        team_name=team_name,
        is_total=is_total,
        stats={"pts": 10.0, "gp": 1.0},
        source_key="espn.v3.stats",
        source_url="https://example.test/stats",
        stats_as_of=as_of or AS_OF,
    )


def test_nba_season_year_is_2027_on_dec_2026():
    assert current_season_year("nba", ON) == 2027


def test_lebron_v3_fixture_current_season_team_is_philadelphia():
    payload = json.loads((FIXTURES / "v3_stats.json").read_text())
    lines = parse_v3_season_stat_lines(
        payload,
        league="nba",
        season_year=2027,
        season_type="regular",
        source_url="fixture:v3_stats",
        stats_as_of=AS_OF,
    )
    team_id, team_name, _as_of = current_season_team_from_lines(lines, "nba", on=ON)
    assert team_id == "20"
    assert team_name is not None
    assert "76ers" in team_name or team_name in {"PHI", "Philadelphia 76ers"}
    # Prior Lakers season must not win current-team selection.
    lakers_only = [
        _line(sport="nba", year=2026, team_id="13", team_name="Los Angeles Lakers")
    ]
    assert current_season_team_from_lines(lakers_only, "nba", on=ON) == (None, None, None)


def test_lebron_lakers_roster_loses_to_current_season_76ers():
    """Fails if current team stays on the stale Lakers roster label."""
    chosen = choose_current_team(
        stored_team="Los Angeles Lakers",
        roster_team="Los Angeles Lakers",
        roster_observed_at=AS_OF - timedelta(days=40),
        season_team="Philadelphia 76ers",
        season_observed_at=AS_OF,
        is_active=True,
    )
    assert chosen == "Philadelphia 76ers"
    assert chosen != "Los Angeles Lakers"


def test_college_transfer_current_roster_beats_prior_season_school():
    chosen = choose_current_team(
        stored_team="Duke",
        roster_team="North Carolina",
        roster_observed_at=AS_OF,
        season_team="Duke",
        season_observed_at=AS_OF - timedelta(days=10),
        is_active=True,
    )
    assert chosen == "North Carolina"


def test_college_departure_does_not_rewrite_inactive_current_team():
    chosen = choose_current_team(
        stored_team="BYU",
        roster_team=None,
        season_team="Washington Wizards",
        season_observed_at=AS_OF,
        is_active=False,
    )
    assert chosen == "BYU"
    status, reason = departure_status("Freshman", has_pro_match=True)
    assert status == "left_for_draft"
    assert reason == "active_pro_roster_match"


def test_choose_current_team_covers_priority_sports_season_fallback():
    for sport, stored, season in (
        ("nba", "Los Angeles Lakers", "Philadelphia 76ers"),
        ("nfl", "Kansas City Chiefs", "Las Vegas Raiders"),
        ("cfb", "Alabama", "Texas"),
        ("ncaab_mens", "Duke", "North Carolina"),
        ("ncaab_womens", "South Carolina", "UConn"),
    ):
        chosen = choose_current_team(
            stored_team=stored,
            roster_team=stored,
            roster_observed_at=AS_OF - timedelta(days=30),
            season_team=season,
            season_observed_at=AS_OF,
        )
        assert chosen == season, sport


@pytest.mark.asyncio
async def test_season_ingest_moves_lebron_off_lakers(monkeypatch):
    athlete_id = "00000000-0000-0000-0000-000000000196"
    conn = MagicMock()
    conn.fetchrow = AsyncMock(
        side_effect=[
            {
                "school": "Los Angeles Lakers",
                "sport": "nba",
                "is_active": True,
                "roster_verified_at": AS_OF - timedelta(days=40),
                "conference": "Western",
            },
            None,  # roster snapshot
            {
                "id": athlete_id,
                "name": "LeBron James",
                "school": "Los Angeles Lakers",
                "sport": "nba",
                "conference": "Western",
                "is_active": True,
            },
        ]
    )
    conn.execute = AsyncMock(return_value="UPDATE 1")
    monkeypatch.setattr(
        "gravity_api.services.current_team.refresh_raw_roster_identity",
        AsyncMock(return_value=True),
    )

    moved = await apply_current_team_from_season_lines(
        conn,
        athlete_id=athlete_id,
        sport="nba",
        lines=[
            _line(
                sport="nba",
                year=2027,
                team_id="20",
                team_name="Philadelphia 76ers",
            ),
            _line(
                sport="nba",
                year=2027,
                team_id="TOT",
                team_name=None,
                is_total=True,
            ),
        ],
        on=ON,
    )
    assert moved is True
    update_sql = conn.execute.await_args_list[0].args[0]
    assert "UPDATE athletes SET" in update_sql
    assert conn.execute.await_args_list[0].args[2] == "Philadelphia 76ers"


@pytest.mark.asyncio
async def test_inactive_departure_does_not_apply_season_team():
    conn = MagicMock()
    conn.fetchrow = AsyncMock(
        return_value={
            "school": "BYU",
            "sport": "ncaab_mens",
            "is_active": False,
            "roster_verified_at": AS_OF,
            "conference": "Big 12",
        }
    )
    conn.execute = AsyncMock()
    moved = await apply_current_team_from_season_lines(
        conn,
        athlete_id="00000000-0000-0000-0000-000000005142",
        sport="ncaab_mens",
        lines=[
            _line(
                sport="ncaab_mens",
                year=current_season_year("ncaab_mens", ON),
                team_id="252",
                team_name="BYU",
            )
        ],
        on=ON,
    )
    assert moved is False
    conn.execute.assert_not_called()


@pytest.mark.asyncio
async def test_apply_current_team_skips_inactive_rows():
    conn = MagicMock()
    conn.fetchrow = AsyncMock(
        return_value={
            "id": "00000000-0000-0000-0000-000000005142",
            "name": "AJ Dybantsa",
            "school": "BYU",
            "sport": "ncaab_mens",
            "conference": "Big 12",
            "is_active": False,
        }
    )
    conn.execute = AsyncMock()
    changed = await apply_current_team(
        conn,
        athlete_id="00000000-0000-0000-0000-000000005142",
        team_name="Washington Wizards",
        sport="ncaab_mens",
    )
    assert changed is False
    conn.execute.assert_not_called()


@pytest.mark.asyncio
async def test_overlay_profile_school_from_current_season_stats():
    conn = MagicMock()

    async def fetchrow(sql, *args):
        text = " ".join(str(sql).split())
        if "roster_snapshots" in text:
            return {
                "team": "Los Angeles Lakers",
                "snapshot_date": (AS_OF - timedelta(days=40)).date(),
            }
        if "athlete_season_stats" in text:
            return {
                "team_id": "20",
                "team_name": "Philadelphia 76ers",
                "stats_as_of": AS_OF,
            }
        return None

    conn.fetchrow = AsyncMock(side_effect=fetchrow)
    athlete = {
        "id": "00000000-0000-0000-0000-000000000196",
        "sport": "nba",
        "school": "Los Angeles Lakers",
        "is_active": True,
        "roster_verified_at": AS_OF - timedelta(days=40),
    }
    out = await overlay_current_team_on_athlete(conn, athlete)
    assert out["school"] == "Philadelphia 76ers"
    assert out["current_team"] == "Philadelphia 76ers"


@pytest.mark.asyncio
async def test_roster_refresh_writes_identity_when_raw_row_exists(monkeypatch):
    merged = {}

    async def fake_merge(conn, *, athlete_id, fields):
        merged.update(fields)

    monkeypatch.setattr(
        "gravity_api.scrapers.observations.merge_raw_athlete_data",
        fake_merge,
    )
    conn = MagicMock()
    wrote = await refresh_raw_roster_identity(
        conn,
        athlete_id="00000000-0000-0000-0000-000000000196",
        fields={
            "team": "Philadelphia 76ers",
            "college": "Philadelphia 76ers",
            "position": "F",
        },
    )
    assert wrote is True
    assert merged["team"] == "Philadelphia 76ers"
    assert merged["college"] == "Philadelphia 76ers"
