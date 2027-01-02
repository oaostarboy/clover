"""Later suppresses delivery; it does not schedule a reminder."""
import json
import socket
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
import yaml

from tests.test_flow_initiative import _harness

DAY = 24 * 3600
WEEK = 7 * DAY


@pytest.fixture
def scheduled(tmp_path, monkeypatch):
    from cron import checkin_sources, scheduler

    clock = SimpleNamespace(now=datetime(2027, 1, 2, 9, tzinfo=timezone.utc).timestamp())
    monkeypatch.setattr(scheduler.time, 'time', lambda: clock.now)
    monkeypatch.setattr(checkin_sources, 'connected', lambda: dict(mail=False, calendar=False, tasks=False))

    def no_network(*args, **kwargs):
        pytest.fail('Later regression must not use the network')

    monkeypatch.setattr(socket.socket, 'connect', no_network)
    monkeypatch.setattr(socket.socket, 'connect_ex', no_network)
    h = _harness(tmp_path, monkeypatch, host_local=True, max_per_day=10)
    config = tmp_path / 'managed' / 'config.yaml'
    cfg = yaml.safe_load(config.read_text())
    cfg['proactive']['followthrough']['settings'] = {'optional_suggestions': True}
    config.write_text(yaml.safe_dump(cfg))

    def add(text):
        h.add(text)
        # The shared harness timestamps turns relative to fixture creation.
        with closing(sqlite3.connect(h.db)) as conn, conn:
            conn.execute('UPDATE flow_local_input SET at=? WHERE scope=? AND source_id=?',
                         (clock.now - 1, h.scope, f'user:{h.seq}'))

    def outbox():
        with closing(sqlite3.connect(h.db)) as conn:
            return conn.execute('SELECT delivery_id,scope,payload,created_at,ack_id FROM flow_outbox '
                                'ORDER BY created_at,delivery_id').fetchall()

    return clock, h, add, outbox


@pytest.fixture
def delayed_later(scheduled):
    clock, h, add, outbox = scheduled
    add('I promised a tomato leaf guide for the community garden.')
    card = h.check('Tomato leaf guide')['Tomato leaf guide']
    original = outbox()
    [(delivery, scope, _, shown, receipt)] = original
    assert (delivery, scope, shown) == (card[0], h.scope, clock.now)
    assert receipt

    clock.now += 3600
    h.decide(card, 'later')
    return clock.now, delivery, original


@pytest.fixture
def held_revision(scheduled, delayed_later):
    clock, h, add, outbox = scheduled
    tap, _, original = delayed_later
    clock.now = tap + DAY - 60  # first scheduler run to see the feedback
    add('The garden still needs that tomato leaf guide.')
    h.check(dict(summary='The guide is still due.', topic='leaf tomato guide',
                 preview='Guide: leaf tomato'))
    assert outbox() == original


def test_later_expiry_stays_silent_after_a_held_revision(scheduled, delayed_later, held_revision):
    clock, h, _, outbox = scheduled
    tap, _, original = delayed_later
    clock.now = tap + DAY
    h.check()  # No new evidence or model decision: nothing is due for delivery.
    assert outbox() == original


def test_fresh_input_can_deliver_once_after_later_expires(scheduled, delayed_later, held_revision):
    clock, h, add, outbox = scheduled
    tap, delivery, original = delayed_later
    clock.now = tap + DAY + 60
    add('The garden asked me to add yellow-leaf photos to the guide.')
    h.check('Tomato leaf guide')
    [prior, fresh] = outbox()
    assert prior == original[0]
    assert fresh[0] != delivery and fresh[1] == h.scope and fresh[3] == clock.now
    h.check()
    assert outbox() == [prior, fresh]


def test_optional_later_does_not_bypass_weekly_cap_or_replay_at_expiry(scheduled):
    clock, h, add, outbox = scheduled

    def offer(topic='balcony herbs'):
        return dict(kind='optional_suggestion', topic=topic, summary='The basil keeps wilting.',
                    question='Want to track when the basil pot dries out?', source_ids=[f'user:{h.seq}'])

    add('My basil keeps wilting on the balcony.')
    h.check(offer())
    original = outbox()
    [(delivery, scope, _, shown, receipt)] = original
    assert scope == h.scope and receipt
    clock.now += 60  # Tap while the optional card is still live.
    h.decide((delivery,), 'later')
    tap = clock.now

    clock.now = tap + DAY + 1
    add('The basil wilted again after a hot afternoon.')
    h.check(offer('herbs balcony'))
    assert outbox() == original  # Hold elapsed, weekly cap did not.

    clock.now = shown + WEEK
    h.check()
    assert outbox() == original  # A cooldown expiring is not a delivery trigger.

    clock.now += 60
    add('The basil wilted even after moving it out of the afternoon sun.')
    h.check(offer('herbs balcony'))
    [prior, fresh] = outbox()
    assert prior == original[0]
    assert fresh[0] != delivery and fresh[1] == h.scope and fresh[3] == clock.now
    assert json.loads(fresh[2])['text'].endswith(offer()['question'])
    h.check()
    assert outbox() == [prior, fresh]
