import json
from datetime import datetime, timedelta
from operator import attrgetter
from pathlib import Path

import httpx2
import pytest

from src.septa import (
    DepartureBoard,
    RunningTrain,
    SourceError,
    parse_arrivals,
    parse_departure,
    parse_status,
    track_label,
)

FIXTURE = Path(__file__).parent / 'fixtures' / 'arrivals_jefferson.json'


@pytest.fixture
def payload() -> dict:
    return json.loads(FIXTURE.read_text())


class FakeResponse:
    def __init__(self, payload: dict):
        self._payload = payload

    def raise_for_status(self) -> None:
        pass

    def json(self) -> dict:
        return self._payload


class FakeClient:
    """Stands in for httpx2.Client; fails when ``payload`` is None."""

    def __init__(self, payload: dict | None):
        self.payload = payload
        self.calls = 0

    def get(self, url, params=None, timeout=None) -> FakeResponse:
        self.calls += 1
        if self.payload is None:
            raise httpx2.ConnectError('no network')
        return FakeResponse(self.payload)


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        ('On Time', (0, 'ON TIME')),
        ('7 min', (7, '7 LATE')),
        ('0 min', (0, 'ON TIME')),
        ('999 min', (None, '')),
        ('Suspended', (None, 'SUSPENDED')),
        (None, (None, '')),
    ],
)
def test_parse_status(text, expected):
    assert parse_status(text) == expected


def test_track_label_combines_track_and_platform():
    assert track_label({'track': '3', 'platform': 'B'}) == ('3B', False)


def test_track_label_prefers_changes():
    raw = {'track': '3', 'platform': 'B', 'track_change': '4'}
    assert track_label(raw) == ('4B', True)


def test_parse_arrivals_sorts_both_directions(payload):
    departures = parse_arrivals(payload)
    assert len(departures) == 10
    assert departures == sorted(departures, key=attrgetter('departs'))
    first = departures[0]
    assert first.train_id == '9763'
    assert first.destination == 'Trenton'
    assert first.departs == datetime(2026, 11, 24, 18, 35)
    assert first.service == 'LOC'
    assert first.status == '1 LATE'
    assert first.track == '3A'


def first_train(payload: dict) -> dict:
    (trains,) = next(iter(payload.values()))[0].values()
    return dict(trains[0])


def test_parse_departure_shows_a_canceled_train_as_canceled(payload):
    # As SEPTA sends it: in the service type, padded, while the status
    # still reads On Time.
    raw = first_train(payload) | {
        'service_type': 'CANCELED ',
        'status': 'On Time',
    }
    departure = parse_departure(raw)
    assert departure.canceled
    assert departure.status == 'CANCELED'
    assert departure.minutes_late is None
    assert departure.service == ''


def test_parse_departure_is_not_canceled_normally(payload):
    departure = parse_departure(first_train(payload))
    assert not departure.canceled
    assert departure.service == 'LOC'


def test_parse_arrivals_filters_direction(payload):
    departures = parse_arrivals(payload, 'northbound')
    assert {d.direction for d in departures} == {'N'}


@pytest.mark.parametrize('bad', [{}, {'a': 1, 'b': 2}, {'x': 'oops'}])
def test_parse_arrivals_rejects_unexpected_shapes(bad):
    with pytest.raises(SourceError):
        parse_arrivals(bad)


def test_board_limits_rows_and_caches(payload):
    client = FakeClient(payload)
    board = DepartureBoard(client, 'Jefferson Station', rows=4)
    departures, updated, stale = board.snapshot()
    board.snapshot()
    assert len(departures) == 4
    assert updated is not None
    assert not stale
    assert client.calls == 1


def test_board_keeps_last_good_data_when_septa_fails(payload):
    client = FakeClient(payload)
    board = DepartureBoard(client, 'Jefferson Station', rows=4, ttl_seconds=0)
    good, _, _ = board.snapshot()
    client.payload = None
    departures, updated, stale = board.snapshot()
    assert departures == good
    assert updated is not None
    assert stale


def test_board_before_first_success():
    board = DepartureBoard(FakeClient(None), 'Jefferson Station', rows=4)
    assert board.snapshot() == ([], None, True)


def test_board_set_station_fetches_fresh_departures(payload):
    client = FakeClient(payload)
    board = DepartureBoard(client, 'Jefferson Station', rows=4)
    board.snapshot()
    board.set_station('Elkins Park', 'northbound')
    departures, _, _ = board.snapshot()
    # A new station is fetched at once, without waiting out the TTL.
    assert client.calls == 2
    assert {d.direction for d in departures} == {'N'}
    board.set_station('Elkins Park', 'northbound')
    board.snapshot()
    assert client.calls == 2


def test_parse_arrivals_allows_a_direction_with_no_trains(payload):
    # Late at night SEPTA sends [] in place of {"Southbound": [...]}.
    ((key, groups),) = payload.items()
    northbound = next(g for g in groups if 'Northbound' in g)
    departures = parse_arrivals({key: [northbound, []]})
    assert departures
    assert {d.direction for d in departures} == {'N'}
    assert parse_arrivals({key: [[], []]}) == []


def arrivals(*trains: dict) -> dict:
    """An Arrivals response listing these northbound trains."""
    return {'Jefferson Station Departures': [{'Northbound': list(trains)}]}


def raw_departure(train_id: str, depart: str, status: str) -> dict:
    return {
        'train_id': train_id,
        'direction': 'N',
        'status': status,
        'sched_time': f'2026-11-29 {depart}:00.000',
        'depart_time': f'2026-11-29 {depart}:00.000',
    }


class Clock:
    def __init__(self, time: str):
        self.set(time)

    def set(self, time: str) -> None:
        self.now = datetime.strptime(f'2026-11-29 {time}', '%Y-%m-%d %H:%M')

    def __call__(self) -> datetime:
        return self.now


class Running:
    """Stands in for TrainView; fails when ``trains`` is None."""

    def __init__(self, trains: dict[str, RunningTrain] | None = None):
        self.trains = {} if trains is None else trains
        self.calls = 0

    def __call__(self, station: str) -> dict[str, RunningTrain]:
        self.calls += 1
        if self.trains is None:
            raise SourceError('no network')
        return self.trains


def late_board(running: Running | None = None, status: str = '5 min'):
    """A board that saw train 101, due at 11:57, then SEPTA dropped it."""
    clock = Clock('11:50')
    client = FakeClient(
        arrivals(
            raw_departure('101', '11:57', status),
            raw_departure('102', '12:30', 'On Time'),
        )
    )
    board = DepartureBoard(
        client,
        'Jefferson Station',
        rows=4,
        ttl_seconds=0,
        running=running,
        clock=clock,
    )
    board.snapshot()
    client.payload = arrivals(raw_departure('102', '12:30', 'On Time'))
    return board, clock


def shown(board) -> list[tuple[str, str]]:
    departures, _, _ = board.snapshot()
    return [(d.train_id, d.status) for d in departures]


def test_board_keeps_late_train_septa_dropped_until_due():
    board, clock = late_board()
    clock.set('11:58')
    assert shown(board) == [('101', '5 LATE'), ('102', 'ON TIME')]
    clock.set('12:01')
    assert shown(board) == [('101', '5 LATE'), ('102', 'ON TIME')]
    clock.set('12:02')
    assert shown(board) == [('102', 'ON TIME')]
    # Once gone, it stays gone.
    clock.set('11:58')
    assert shown(board) == [('102', 'ON TIME')]


def test_board_updates_kept_train_delay_from_trainview():
    running = Running({'101': RunningTrain(9, reached_station=None)})
    board, clock = late_board(running)
    clock.set('12:03')
    assert shown(board) == [('101', '9 LATE'), ('102', 'ON TIME')]
    running.trains['101'] = RunningTrain(4, reached_station=None)
    assert shown(board) == [('102', 'ON TIME')]


def test_board_keeps_train_on_its_way_past_its_estimate():
    # SEPTA says 1 minute late, but TrainView still has it coming.
    running = Running({'101': RunningTrain(1, reached_station=False)})
    board, clock = late_board(running, status='1 min')
    clock.set('11:58')
    assert shown(board)[0] == ('101', '1 LATE')
    clock.now += timedelta(minutes=2, seconds=30)
    assert shown(board)[0] == ('101', '4 LATE')
    running.trains['101'] = RunningTrain(1, reached_station=True)
    assert shown(board) == [('102', 'ON TIME')]


def test_board_drops_kept_train_that_reached_the_station():
    running = Running({'101': RunningTrain(5, reached_station=False)})
    board, clock = late_board(running)
    clock.set('11:58')
    assert shown(board)[0] == ('101', '5 LATE')
    running.trains['101'] = RunningTrain(5, reached_station=True)
    assert shown(board) == [('102', 'ON TIME')]


def test_board_uses_last_delay_when_trainview_fails():
    running = Running(None)
    board, clock = late_board(running)
    clock.set('12:01')
    assert shown(board)[0] == ('101', '5 LATE')
    assert running.calls == 1


def test_board_keeps_late_train_no_longer_than_the_limit():
    running = Running({'101': RunningTrain(120, reached_station=False)})
    board, clock = late_board(running, status='120 min')
    clock.set('12:56')
    assert shown(board)[0] == ('101', '120 LATE')
    clock.set('12:57')
    assert shown(board) == [('102', 'ON TIME')]


@pytest.mark.parametrize('status', ['On Time', 'Suspended'])
def test_board_lets_on_time_and_cancelled_trains_go(status):
    running = Running()
    board, clock = late_board(running, status=status)
    clock.set('11:58')
    assert shown(board) == [('102', 'ON TIME')]


def test_board_trusts_septa_dropping_a_train_well_before_its_time():
    running = Running()
    board, clock = late_board(running)
    clock.set('11:52')
    assert shown(board) == [('102', 'ON TIME')]
    assert running.calls == 0
