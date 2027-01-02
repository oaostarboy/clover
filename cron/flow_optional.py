"""Eligibility and context for model-chosen local ideas."""
from datetime import datetime, timezone

from cron import checkin_gate, checkin_sources

KIND = 'optional_suggestion'
WEEK = 7 * 86400


def context(settings, now):
    if settings.get('_optional_suggestions') is not True or settings.get('_read_tools'):
        return None
    connected = checkin_sources.connected()
    if any(connected.get(key) is not False for key in ('mail', 'calendar', 'tasks')):
        return None
    tz = checkin_gate.resolve_tz(settings.get('timezone', ''))
    if tz is None:
        return None
    return {'local_time': datetime.fromtimestamp(now, timezone.utc).astimezone(tz).isoformat(),
            'connected': connected}
