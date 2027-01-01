import asyncio
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from acp_adapter.completions import CompletionBroker, notice_params, run_watcher
from clover_cli.config import get_clover_home
from tools import async_delegation, process_registry as registry


@unittest.skipUnless(os.name == 'posix', 'requires a local POSIX shell')
class CompletionRecoveryTest(unittest.IsolatedAsyncioTestCase):
    def test_stopped_terminal_does_not_settle_helper_claim(self):
        reg = registry.ProcessRegistry()
        session = 'original'
        terminal = dict(type='completion', session_id='job', session_key=session,
                        origin_clover_home=str(get_clover_home().resolve()), exit_code=-15)
        helper = dict(type='async_delegation', session_key=session, delegation_id='helper')
        foreign = dict(terminal, origin_clover_home='/not-this-home')
        for evt in (terminal, helper, foreign):
            reg.completion_queue.put(evt)
        with (patch.object(registry, 'process_registry', reg),
              patch.object(async_delegation, 'claim_event_delivery', return_value='claim') as claim,
              patch.object(async_delegation, 'complete_event_delivery') as complete):
            broker = CompletionBroker(lambda: {session}, lambda _: True)
            ready, = broker.collect()
            self.assertEqual(notice_params(ready)['title'], 'Background work stopped')
            self.assertEqual(notice_params(ready)['delegationIds'], ['helper'])
            claim.assert_called_once_with(helper, 'acp')
            pending = broker.take(ready.id, session)
            assert pending is not None
            broker.settle(pending, True)
            complete.assert_called_once_with(helper, 'claim')
            self.assertEqual(reg.completion_queue.get_nowait(), foreign)

    async def test_real_job_busy_then_lost_notice_retry(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as root:
            reg = registry.ProcessRegistry()
            with patch.object(registry, 'process_registry', reg):
                self.owned = {'other'}
                self.idle = False
                broker = CompletionBroker(lambda: self.owned, lambda _: self.idle)
                job = reg.spawn_local('while [ ! -f go ]; do sleep .01; done; printf ready',
                                      cwd=root, session_key='original')
                job.notify_on_complete = True
                Path(root, 'go').touch()
                for _ in range(300):
                    if not reg.completion_queue.empty():
                        break
                    await asyncio.sleep(.01)
                self.assertEqual(job.exit_code, 0)
                self.assertEqual(broker.collect(), [])
                self.owned = {'original'}
                self.assertEqual(broker.collect(), [])
                self.idle = True
                notices = asyncio.Queue()
                watcher = asyncio.create_task(run_watcher(broker, notices.put, interval=.01, retry_after=.02))
                try:
                    first = await asyncio.wait_for(notices.get(), 2)
                    self.assertIsNone(broker.take(first['completionId'], 'other'))
                    second = await asyncio.wait_for(notices.get(), 2)
                    self.assertEqual(first, second)
                    pending = broker.take(first['completionId'], 'original')
                    assert pending is not None
                    self.assertIn('ready', pending.text)
                    broker.settle(pending, False)
                    third = await asyncio.wait_for(notices.get(), 2)
                    pending = broker.take(third['completionId'], 'original')
                    assert pending is not None
                    broker.settle(pending, True)
                    self.assertEqual(broker.collect(), [])
                finally:
                    watcher.cancel()
                    await asyncio.gather(watcher, return_exceptions=True)
