"""Server-only admission for revisions already observed by trusted adapters."""
from datetime import datetime, timezone
import math
import time
from pathlib import Path

from cron import flow_events, flow_pipeline


def current_config(home):
    from clover_cli.config import _deep_merge, _expand_env_vars, read_user_config_raw
    from clover_cli.managed_scope import load_managed_config
    try:
        path = home / 'config.yaml'
        raw = read_user_config_raw(path) if path.exists() else {}
        config = _expand_env_vars(_deep_merge(raw, load_managed_config(strict=True)))
        return flow_pipeline.private_defaults(home, config)
    except Exception:
        return {}


def wake_id(config, scope):
    enrolled = flow_pipeline.enrollment(config)
    if enrolled is None or enrolled[0] != scope:
        return None
    value = config['proactive']['followthrough'].get('wake_job_id')
    return value if isinstance(value, str) and value else None


def is_owned_wake(job, home, scope):
    return (job.get('followthrough_wake') == {'home': str(home.resolve()), 'scope': scope}
            and job.get('checkin_role') == 'check'
            and job.get('deliver') == 'local'
            and job.get('schedule', {}).get('kind') == 'once'
            and job.get('state') in {'scheduled', 'completed'}
            and not job.get('paused_at'))


def provision_wake(home, scope, target):
    from clover_cli.managed_scope import load_managed_config
    from cron.jobs import _jobs_lock, _save_jobs_unlocked, load_jobs
    import re

    if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', target):
        return
    with _jobs_lock():
        if wake_id(load_managed_config(strict=True), scope) != target:
            return
        jobs = load_jobs()
        owner = {'home': str(home.resolve()), 'scope': scope}
        if any(j.get('id') == target or j.get('followthrough_wake') == owner for j in jobs):
            return
        jobs.append(dict(id=target, name='Follow-through check', checkin_role='check',
                         deliver='local', schedule=dict(kind='once'), state='completed',
                         enabled=False, repeat=dict(times=1, completed=1), followthrough_wake=owner))
        _save_jobs_unlocked(jobs)


def arm(home, config, scope, due):
    from clover_constants import get_clover_home
    from cron.jobs import rearm_oneshot

    target = wake_id(config, scope)
    if not target or home.resolve() != get_clover_home().resolve():
        return False
    provision_wake(home, scope, target)
    clock = time.time()
    def slot(at):
        return math.floor(clock) if at <= clock else math.ceil(at)
    when = datetime.fromtimestamp(slot(due), timezone.utc)

    def eligible(job):
        if (job.get('id') != target or not is_owned_wake(job, home, scope)
                or wake_id(current_config(home), scope) != target):
            return False
        latest = flow_events.next_ready_at(flow_pipeline.database(home), scope)
        if latest is None or slot(latest) != int(when.timestamp()):
            return False
        active = job.get('next_run_at')
        if not active:
            return True
        at = datetime.fromisoformat(active).timestamp()
        return at != when.timestamp() and not (latest <= clock and clock - 60 <= at <= clock)

    try:
        return rearm_oneshot(target, when, eligible=eligible) is not None
    except (ValueError, OSError):
        # A live claim or a failed wake leaves the durable queue for the next
        # tick or periodic check. It never causes synchronous dispatch.
        return False


def sync_wake(home, now):
    """Recover the same wake after restart or an in-flight claim."""
    config = current_config(home)
    enrolled = flow_pipeline.enrollment(config)
    if enrolled is None:
        flow_pipeline.revoke(home)
        return
    if not wake_id(config, enrolled[0]):
        return
    due = flow_events.next_ready_at(flow_pipeline.database(home), enrolled[0])
    if due is not None:
        arm(home, config, enrolled[0], due)


def typed_facts(thread, source):
    """Project already-authorized adapter fields; never copy control fields."""
    facts = {'work_id': thread, 'verified': True}
    for key, limit in (('from', 512), ('to', 512), ('subject', 512), ('body', 6000)):
        value = source.get(key)
        if isinstance(value, str) and value.strip() and len(value) <= limit:
            facts[key] = value
    items = source.get('items')
    if isinstance(items, list) and len(items) <= 100 and all(
            isinstance(item, str) and item.strip() and len(item) <= 200 for item in items):
        facts['items'] = sorted(set(items))
    deadline = source.get('deadline')
    if type(deadline) in (float, int) and 0 <= deadline <= 253402300799:
        facts['deadline'] = deadline
    return facts


class Producers:
    """Construct only in trusted host code, not from tool or model arguments.

    `admits(kind, source_id)` revalidates the exact scope (including current
    account, project and private destination) and source permissions. Thread
    IDs are independently correlated by that same host, never inferred here.
    """

    def __init__(self, home, scope, admits):
        self.home = Path(home).resolve()
        self.scope = scope
        self.admits = admits
        self.db = flow_pipeline.database(self.home)

    def _config(self, kind, source):
        config = current_config(self.home)
        enrolled = flow_pipeline.enrollment(config)
        if enrolled and enrolled[0] == self.scope and self.admits(kind, source) is True:
            return config
        return None

    def _wake(self, kind, source, now):
        config = self._config(kind, source)
        if config is not None:
            due = flow_events.next_ready_at(self.db, self.scope)
            if due is not None:
                arm(self.home, config, self.scope, due)

    def _ingest(self, kind, source, revision, thread, at, facts, now):
        if self._config(kind, source) is None:
            return False
        factory = flow_events.calendar_event if kind == 'calendar' else flow_events.job_event
        event = factory(source, revision, thread, '', at, typed_facts(thread, facts))
        config = self._config(kind, source)
        if config is None:
            return False
        self.db.parent.mkdir(parents=True, exist_ok=True)
        flow_pipeline.ingest_authorized(self.home, config, self.scope, [event], now)
        self._wake(kind, source, now)
        return True

    def calendar(self, source, revision, thread, at, facts, now):
        return self._ingest('calendar', source, revision, thread, at, facts, now)

    def job(self, source, revision, thread, at, facts, now):
        return self._ingest('job', source, revision, thread, at, facts, now)

    def mail(self, mailbox, resolve):
        if self._config('mail', mailbox) is None:
            return None

        def resolved(epoch, uid):
            match = resolve(epoch, uid)
            if match is not None:
                thread, text, at, facts = match
                return thread, text, at, typed_facts(thread, facts)
            return None

        def ingest(db, scope, rows, now):
            config = self._config('mail', mailbox)
            if config is not None:
                self.db.parent.mkdir(parents=True, exist_ok=True)
                flow_pipeline.ingest_authorized(self.home, config, scope, rows, now)

        return flow_events.inbox_callback(
            self.db, self.scope, mailbox, lambda: self._config('mail', mailbox) is not None,
            resolved, lambda due: self._wake('mail', mailbox, due), ingest_rows=ingest)


def attach_mail(binding, home):
    # Only an independently admitted host adapter may supply this tuple. The
    # watcher binding by itself grants neither follow-through nor correlation.
    admission = getattr(binding, 'followthrough_mail_admission', None)
    if callable(admission):
        admitted = admission()
        if admitted is not None:
            scope, mailbox, admits, resolve = admitted
            binding.on_followthrough_mail = Producers(home, scope, admits).mail(mailbox, resolve)


def ready_to_run(job, home, now):
    config = current_config(home)
    enrolled = flow_pipeline.enrollment(config)
    if not enrolled:
        return False
    scope = enrolled[0]
    if not is_owned_wake(job, home, scope) or wake_id(config, scope) != job.get('id'):
        return False
    due = flow_events.next_ready_at(flow_pipeline.database(home), scope)
    return due is not None and due <= now
