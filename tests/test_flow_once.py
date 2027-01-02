from cron import flow_local
from clover_cli import proactive


def test_master_off_is_not_reported_on():
    assert proactive._choices({'enabled': False})['followthrough'] is False


def test_claim_survives_crash_and_window_change(tmp_path):
    db = tmp_path / 'test.sqlite3'
    a, b = [{'source_id': x, 'text': x, 'seq': n} for n, x in enumerate('ab')]
    assert flow_local.claim(db, 'one', [a]) == [a]
    assert not flow_local.claim(db, 'one', [a])
    assert flow_local.claim(db, 'one', [a,b]) == [b]
    assert not flow_local.claim(db, 'one', [b])
    assert flow_local.claim(db, 'two', [a]) == [a]
