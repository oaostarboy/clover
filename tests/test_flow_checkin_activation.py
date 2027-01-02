import json

import pytest

from clover_cli import proactive_checkin
from cron import checkin_jobs, flow_pipeline, scheduler


@pytest.mark.parametrize('enabled', [True, False])
def test_chat_only_check_seeds_without_an_account_connection(tmp_path, monkeypatch, enabled):
    monkeypatch.setenv('CLOVER_HOME', str(tmp_path))
    monkeypatch.setattr(scheduler, '_expand_routing_tokens', lambda _: [])
    scope = dict(profile='home', charm='charm', privateChat='private',
                 account='clover:local', project='clover:chat')
    config = dict(proactive=dict(checkin=dict(enabled=enabled, deliver='local'),
                                followthrough=dict(enabled=True, scope=scope)))
    (tmp_path / 'config.yaml').write_text(json.dumps(config), encoding='utf-8')
    assert checkin_jobs.seed_default_jobs() is enabled
    jobs = checkin_jobs.find_jobs()
    if enabled:
        assert jobs['check']['deliver'] == 'local'
        assert not checkin_jobs.seed_default_jobs()
        enrolled = flow_pipeline.enrollment(config)
        assert enrolled[0] == json.dumps(list(scope.values()), separators=(',', ':'))
        assert enrolled[1]['_read_tools'] == []
        assert 'no home channel' not in proactive_checkin.status_text()
    else:
        assert not jobs
        assert flow_pipeline.enrollment(config)[1]['enabled'] is False
