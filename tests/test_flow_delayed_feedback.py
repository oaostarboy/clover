import json
from contextlib import closing

from cron import flow_delivery, flow_events, flow_pipeline, flow_policy


def test_delayed_later_expires_one_day_after_tap(tmp_path):
    scope = 'test-scope'
    settings = {'enabled': True, 'timezone': 'UTC',
                'active_hours': {'start': '00:00', 'end': '00:00'},
                'min_gap_minutes': 0, 'max_per_day': 10}
    candidate = dict(id='quote', revision='1', thread='quote', kind='promise',
                     facts={}, source_ids=['source'], summary='Follow up on the quote')
    shown_at = 1800000000
    tapped_at = shown_at + 60
    expires_at = tapped_at + 86400
    db = flow_pipeline.database(tmp_path)
    delivery_id = flow_delivery.enqueue(db, scope, candidate, shown_at)
    with closing(flow_events._open(db)) as conn, conn:
        flow_pipeline._journal(conn)
        conn.execute('UPDATE flow_outbox SET ack_id=? WHERE delivery_id=?',
                     ('chat-entry', delivery_id))
        conn.execute('INSERT INTO flow_pipeline_delivery VALUES (?, ?, ?, ?, 1, 0)',
                     (scope, delivery_id, json.dumps(candidate), shown_at + 3600))
        conn.execute('INSERT INTO flow_feedback VALUES (?, ?, ?, ?)',
                     (delivery_id, scope, 'later', tapped_at))

    # The scheduler first sees the tap six hours after the user made it.
    flow_pipeline.advance(tmp_path, (scope, settings), [], [], tapped_at + 21600, lambda: True)

    assert flow_policy.select(db, scope, [candidate], expires_at - 1, settings) == []
    assert flow_policy.select(db, scope, [candidate], expires_at, settings) == [candidate]
