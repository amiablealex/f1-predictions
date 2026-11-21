"""Minimal OpenF1 client, used only as a fallback when Jolpica is late.

Free tier: no auth, 3 req/s, 30/min, and no access at all while any
session is live (from ~30 min before it starts to ~30 min after it ends).
Every failure is reported as `OpenF1Unavailable`; the caller treats that
as "try again next poll", never as an error worth alerting on.

Only the handful of fields the fallback needs are read; everything else
in the responses is ignored.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import requests

log = logging.getLogger(__name__)


class OpenF1Unavailable(Exception):
    """Locked, rate-limited, down, or returned something unreadable."""


@dataclass(frozen=True)
class OpenF1Session:
    session_key: int
    meeting_key: int
    session_name: str
    date_start: datetime


def _parse_dt(value: str) -> datetime:
    return datetime.fromisoformat(value)


class OpenF1Client:
    def __init__(
        self,
        base_url: str = "https://api.openf1.org/v1",
        user_agent: str = "KitsniffF1Predictions",
        timeout_seconds: float = 15,
        min_request_interval_seconds: float = 0.4,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.user_agent = user_agent
        self.timeout = timeout_seconds
        self.min_interval = min_request_interval_seconds
        self._last_request = 0.0

    def _get(self, path: str, **params: Any) -> list[dict]:
        wait = self.min_interval - (time.monotonic() - self._last_request)
        if wait > 0:
            time.sleep(wait)
        url = f"{self.base_url}/{path}"
        try:
            resp = requests.get(
                url, params=params, timeout=self.timeout,
                headers={"User-Agent": self.user_agent, "Accept": "application/json"},
            )
        except requests.exceptions.RequestException as exc:
            raise OpenF1Unavailable(f"network error on {path}: {exc}") from exc
        finally:
            self._last_request = time.monotonic()
        if resp.status_code == 404:
            return []   # OpenF1 answers 404 {"detail": "No results found."}
        if resp.status_code != 200:
            raise OpenF1Unavailable(f"{resp.status_code} from {path}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise OpenF1Unavailable(f"bad JSON from {path}") from exc
        if not isinstance(data, list):
            raise OpenF1Unavailable(f"unexpected payload from {path}: {str(data)[:120]}")
        return data

    # -- lookups ---------------------------------------------------------------

    def find_session(
        self, season: int, session_name: str, scheduled_start: datetime,
        tolerance: timedelta = timedelta(hours=3),
    ) -> OpenF1Session | None:
        """The OpenF1 session of this name starting within `tolerance` of ours."""
        rows = self._get("sessions", year=season, session_name=session_name)
        best: OpenF1Session | None = None
        for r in rows:
            try:
                if r.get("is_cancelled"):
                    continue
                s = OpenF1Session(
                    int(r["session_key"]), int(r["meeting_key"]),
                    r["session_name"], _parse_dt(r["date_start"]),
                )
            except (KeyError, TypeError, ValueError):
                continue
            gap = abs(s.date_start - scheduled_start)
            if gap <= tolerance and (best is None or gap < abs(best.date_start - scheduled_start)):
                best = s
        return best

    def meeting_session(self, meeting_key: int, session_name: str) -> OpenF1Session | None:
        for r in self._get("sessions", meeting_key=meeting_key, session_name=session_name):
            try:
                return OpenF1Session(
                    int(r["session_key"]), int(r["meeting_key"]),
                    r["session_name"], _parse_dt(r["date_start"]),
                )
            except (KeyError, TypeError, ValueError):
                continue
        return None

    def session_result(self, session_key: int) -> list[dict]:
        return self._get("session_result", session_key=session_key)

    def starting_grid(self, session_key: int) -> list[dict]:
        return self._get("starting_grid", session_key=session_key)

    def pit(self, session_key: int) -> list[dict]:
        return self._get("pit", session_key=session_key)

    def drivers(self, session_key: int) -> list[dict]:
        return self._get("drivers", session_key=session_key)


def build_openf1_client(config) -> OpenF1Client:
    return OpenF1Client(
        base_url=config.get("OPENF1_BASE_URL", "https://api.openf1.org/v1"),
        user_agent=config["JOLPICA_USER_AGENT"],
        timeout_seconds=config.get("OPENF1_REQUEST_TIMEOUT_SECONDS", 15),
    )
