"""Regional Rail departures for one station, from SEPTA's Arrivals API.

The API needs no key. It returns the next trains in each direction, for
example::

    {"Jefferson Station Departures: November 24, 2026, 6:32 pm": [
        {"Northbound": [{"train_id": "4754", "destination": "Chestnut H East",
                         "status": "3 min", "depart_time": "...", ...}]},
        {"Southbound": [...]}
    ]}
"""

import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from operator import attrgetter
from zoneinfo import ZoneInfo

import httpx2

from src.logging_config import get_logger

ARRIVALS_URL = 'https://www3.septa.org/api/Arrivals/index.php'
SEPTA_TIME_FORMAT = '%Y-%m-%d %H:%M:%S.%f'
DIRECTIONS = {'northbound': 'Northbound', 'southbound': 'Southbound'}
SERVICE_CODES = {'LOCAL': 'LOC', 'EXPRESS': 'EXP', 'LIMITED': 'LTD'}
# SEPTA marks a canceled train in its service type, not its status, which
# keeps reading 'On Time'. The train's real service type is then unknown.
CANCELED_STATUS = 'CANCELED'
# SEPTA reports 999 minutes late when it has no position for the train yet.
UNKNOWN_DELAY = 999
# SEPTA's times are local to Philadelphia, without a time zone.
SEPTA_TIME_ZONE = ZoneInfo('America/New_York')
# SEPTA stops listing a train once its scheduled time passes, even when it
# is late and still on its way. A train that leaves the list this close to
# (or after) its scheduled departure is kept while it is late...
DROP_WINDOW = timedelta(minutes=2)
# ...but never longer than this after its scheduled departure.
HOLD_LIMIT = timedelta(hours=1)

logger = get_logger(__name__)


class SourceError(Exception):
    """SEPTA could not be reached or sent data that could not be used."""


@dataclass
class Departure:
    train_id: str
    line: str
    destination: str
    direction: str
    service: str
    departs: datetime
    minutes_late: int | None
    status: str
    track: str
    track_changed: bool
    canceled: bool = False


@dataclass
class RunningTrain:
    """What TrainView says about a train on its way to the board's station."""

    minutes_late: int | None
    # True when the train is at the station or past it, False when it is
    # still on its way, and None when TrainView can't tell.
    reached_station: bool | None


def septa_now() -> datetime:
    """The time in Philadelphia, comparable with SEPTA's times."""
    return datetime.now(SEPTA_TIME_ZONE).replace(tzinfo=None)


def late_status(minutes: int) -> str:
    """The display text for a delay, such as ``'7 LATE'``."""
    return 'ON TIME' if minutes == 0 else f'{minutes} LATE'


def parse_status(text: str | None) -> tuple[int | None, str]:
    """Split SEPTA's status into minutes late and the text to display.

    Args:
        text: SEPTA's status, such as ``'On Time'``, ``'7 min'`` or
            ``'Suspended'``.

    Returns:
        Minutes late (None when the status is not a delay) and the display
        text, such as ``'ON TIME'``, ``'7 LATE'`` or ``'SUSPENDED'``.
    """
    text = (text or '').strip()
    if text.lower() == 'on time':
        return 0, 'ON TIME'
    number, _, unit = text.partition(' ')
    if number.isdigit() and unit.lower().startswith('min'):
        minutes = int(number)
        if minutes >= UNKNOWN_DELAY:
            return None, ''
        return minutes, late_status(minutes)
    return None, text.upper()


def track_label(raw: dict) -> tuple[str, bool]:
    """Combine track and platform the way station boards do, such as ``3B``.

    Args:
        raw: One train from the API.

    Returns:
        The label, and whether SEPTA reports a track or platform change.
    """
    changed = bool(raw.get('track_change') or raw.get('platform_change'))
    track = raw.get('track_change') or raw.get('track') or ''
    platform = raw.get('platform_change') or raw.get('platform') or ''
    return f'{track}{platform}'.strip(), changed


def parse_departure(raw: dict) -> Departure:
    """Turn one train from the API into a Departure."""
    minutes_late, status = parse_status(raw.get('status'))
    track, track_changed = track_label(raw)
    service = (raw.get('service_type') or '').strip().upper()
    canceled = service.startswith('CANCEL')
    if canceled:
        minutes_late, status, service = None, CANCELED_STATUS, ''
    departs = raw.get('depart_time') or raw['sched_time']
    return Departure(
        train_id=raw.get('train_id') or '',
        line=raw.get('line') or '',
        destination=raw.get('destination') or '',
        direction=raw.get('direction') or '',
        service=SERVICE_CODES.get(service, service[:3]),
        departs=datetime.strptime(departs, SEPTA_TIME_FORMAT),
        minutes_late=minutes_late,
        status=status,
        track=track,
        track_changed=track_changed,
        canceled=canceled,
    )


def parse_arrivals(payload: dict, direction: str = 'both') -> list[Departure]:
    """Parse an Arrivals API response into departures sorted by time.

    Args:
        payload: The decoded JSON response.
        direction: ``'both'``, ``'northbound'`` or ``'southbound'``.

    Returns:
        The departures in the requested direction(s), soonest first.

    Raises:
        SourceError: The response is not in the expected shape.
    """
    try:
        (groups,) = payload.values()
        departures = []
        for group in groups:
            # When no trains are left in one direction (late at night at a
            # quiet station), SEPTA sends an empty list in place of
            # {"Southbound": [...]}.
            if group == []:
                continue
            for name, trains in group.items():
                if direction != 'both' and name != DIRECTIONS[direction]:
                    continue
                departures.extend(parse_departure(raw) for raw in trains or [])
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise SourceError(
            f'Unexpected response from SEPTA: {str(payload)[:200]}'
        ) from error
    return sorted(departures, key=attrgetter('departs'))


def fetch_departures(
    client: httpx2.Client, station: str, results: int, direction: str = 'both'
) -> list[Departure]:
    """Fetch the next departures for a station.

    Args:
        client: HTTP client used for the request.
        station: SEPTA's name for the station, such as
            ``'Jefferson Station'``.
        results: How many trains to ask for in each direction.
        direction: ``'both'``, ``'northbound'`` or ``'southbound'``.

    Returns:
        The departures, soonest first.

    Raises:
        SourceError: SEPTA could not be reached or sent unusable data.
    """
    try:
        response = client.get(
            ARRIVALS_URL,
            params={'station': station, 'results': results},
            timeout=10,
        )
        response.raise_for_status()
        payload = response.json()
    except (httpx2.HTTPError, ValueError) as error:
        raise SourceError(f'SEPTA request failed: {error}') from error
    return parse_arrivals(payload, direction)


class DepartureBoard:
    """The latest departures, fetched from SEPTA at most once per TTL.

    Every display polls the server, but only one request per TTL goes to
    SEPTA. When SEPTA fails, the last good departures are kept and the
    snapshot is marked stale.

    SEPTA stops listing a train once its scheduled time passes, even when
    it is late and still on its way. The board keeps such a train until it
    is due: its scheduled departure plus its delay. While it does, it asks
    ``running`` (TrainView) for the train's latest delay, and drops the
    train as soon as it reaches the station or is seen past it. While
    TrainView has the train still on its way, it stays past its estimated
    time, which is only as good as SEPTA's delay, shown as late as it now is.
    """

    def __init__(
        self,
        client: httpx2.Client,
        station: str,
        rows: int,
        direction: str = 'both',
        ttl_seconds: int = 30,
        running: Callable[[str], dict[str, RunningTrain]] | None = None,
        clock: Callable[[], datetime] = septa_now,
    ):
        """
        Args:
            running: Given the station, returns the trains running, by
                train number. Called only while a late train is being kept.
                It may raise SourceError.
            clock: The current time in Philadelphia.
        """
        self._client = client
        self._station = station
        self._rows = rows
        self._direction = direction
        self._ttl = ttl_seconds
        self._running = running
        self._clock = clock
        self._departures: list[Departure] = []
        # Late trains SEPTA no longer lists that the board is keeping.
        self._kept: set[str] = set()
        self._updated: datetime | None = None
        self._last_attempt: float | None = None
        self._failed = False
        self._lock = threading.Lock()

    def set_station(self, station: str, direction: str) -> None:
        """Show another station or direction from the next snapshot on.

        The departures for the old one are dropped, so the next snapshot
        fetches fresh ones rather than waiting out the TTL.
        """
        with self._lock:
            if (station, direction) == (self._station, self._direction):
                return
            self._station = station
            self._direction = direction
            self._departures = []
            self._kept = set()
            self._updated = None
            self._last_attempt = None
            self._failed = False

    def snapshot(self) -> tuple[list[Departure], datetime | None, bool]:
        """Return the departures, when they were fetched, and staleness.

        Returns:
            Up to ``rows`` departures, the time of the last successful
            fetch (None if there has not been one), and whether the latest
            attempt to refresh failed.
        """
        with self._lock:
            now = time.monotonic()
            if (
                self._last_attempt is None
                or now - self._last_attempt >= self._ttl
            ):
                self._last_attempt = now
                self._refresh()
            return self._departures[: self._rows], self._updated, self._failed

    def _refresh(self) -> None:
        try:
            listed = fetch_departures(
                self._client, self._station, self._rows, self._direction
            )
        except SourceError as error:
            if not self._failed:
                logger.warning('%s', error)
            self._failed = True
            return
        if self._failed:
            logger.info('SEPTA data is back')
        self._failed = False
        self._updated = datetime.now()
        kept = self._still_due(listed)
        self._kept = {departure.train_id for departure in kept}
        self._departures = sorted(listed + kept, key=attrgetter('departs'))

    def _still_due(self, listed: list[Departure]) -> list[Departure]:
        """Late trains SEPTA has stopped listing that haven't come yet."""
        now = self._clock()
        listed_ids = {departure.train_id for departure in listed}
        candidates = [
            departure
            for departure in self._departures
            if departure.train_id
            and departure.train_id not in listed_ids
            # SEPTA dropped it around its scheduled time, rather than
            # cancelling it or listing it again in the future.
            and now >= departure.departs - DROP_WINDOW
            and now < departure.departs + HOLD_LIMIT
            and departure.minutes_late is not None
        ]
        if not candidates:
            return []
        running = self._fetch_running()
        kept = []
        for departure in candidates:
            train = running.get(departure.train_id)
            if train and train.reached_station:
                continue
            if train and train.minutes_late is not None:
                departure = replace(
                    departure,
                    minutes_late=train.minutes_late,
                    status=late_status(train.minutes_late),
                )
            if train and train.reached_station is False:
                # Still on its way, whatever SEPTA's delay says.
                overdue = math.ceil(
                    (now - departure.departs) / timedelta(minutes=1)
                )
                if overdue > departure.minutes_late:
                    departure = replace(
                        departure,
                        minutes_late=overdue,
                        status=late_status(overdue),
                    )
            else:
                # Without word from TrainView on where the train is, the
                # last delay given stands.
                due = departure.departs + timedelta(
                    minutes=departure.minutes_late
                )
                if now >= due:
                    continue
            if departure.train_id not in self._kept:
                logger.info(
                    'Keeping train %s, %s min late, which SEPTA no longer '
                    'lists',
                    departure.train_id,
                    departure.minutes_late,
                )
            kept.append(departure)
        return kept

    def _fetch_running(self) -> dict[str, RunningTrain]:
        if self._running is None:
            return {}
        try:
            return self._running(self._station)
        except SourceError as error:
            logger.debug('No TrainView data for late trains: %s', error)
            return {}
