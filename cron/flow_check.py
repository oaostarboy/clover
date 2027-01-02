"""``clover cron followthrough``: only this home's follow-through check, then exit.

The desktop host starts it when a check is due. It never ticks the scheduler, so
the user's other scheduled jobs stay where they are. ``run_job`` holds the same
file lock as a gateway's check job, so the two never run at once.
"""
import logging
from pathlib import Path

logger = logging.getLogger(__name__)


def run_once() -> int:
    from agent.estop import check_paused
    from cron import flow_pipeline, flow_producers, scheduler

    if check_paused('cron', logger):
        return 0
    home = Path(scheduler._get_clover_home())
    if flow_pipeline.enrollment(flow_producers.current_config(home)) is None:
        return 0
    success, _, _, error = scheduler.run_job({
        'id': 'followthrough-check', 'name': 'Follow-through check',
        'schedule_display': 'on demand', 'checkin_role': 'check', 'deliver': 'local', 'prompt': 'Private follow-through check.'})
    if not success:
        logger.warning('Follow-through check failed: %s', error)
    return 0 if success else 1
