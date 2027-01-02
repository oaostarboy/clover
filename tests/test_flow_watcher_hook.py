"""Synthetic binder; exercise the real owned watcher and flow queue."""
from pathlib import Path

from cron import flow_events as flow, inbox_watcher as watcher
from tests.gateway.test_proactive_command import home  # noqa: F401
from tests.test_paid_inbox_runner import InputBinding, accepted


def test_validated_watcher_batch_persists_without_headers(home):
    binding = InputBinding(home)
    try:
        job = accepted(home, binding)
        db = Path(home) / 'cron' / 'followthrough.sqlite3'
        wakes = []
        refs = []

        def resolve(epoch, uid):
            refs.append((epoch, uid))
            return ('work', '', 174599, {})

        binding.on_followthrough_mail = flow.inbox_callback(
            db, 'scope', 'mailbox', lambda: True, resolve, wakes.append)
        watcher.run(job, binding, now=172800)
        assert not refs and not db.exists()
        binding.items = [{'id': '11', 'from': 'private', 'subject': 'private', 'date': 'fixture'}]
        watcher.run(job, binding, now=174600)
        assert refs == [('1', '11')]
        assert wakes == [174615]
        assert [event['text'] for event in flow.pending(db, 'scope', 174615)] == ['']
    finally:
        binding.client.close()
