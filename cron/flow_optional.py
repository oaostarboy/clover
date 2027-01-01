"""Occasional, local-only offers for an otherwise empty scheduled check."""
from datetime import datetime, timezone
import re

from cron import checkin_gate, checkin_sources

KIND = 'optional_suggestion'
WEEK = 7 * 86400


def offer(settings, now, rows):
    if settings.get('_optional_suggestions') is not True or settings.get('_read_tools'):
        return None
    connected = checkin_sources.connected()
    if any(connected.get(key) is not False for key in ('mail', 'calendar', 'tasks')):
        return None
    tz = checkin_gate.resolve_tz(settings.get('timezone', ''))
    if tz is None:
        return None
    local = datetime.fromtimestamp(now, timezone.utc).astimezone(tz)
    if not 8 <= local.hour < 12:
        return None
    shopping = any(row['kind'] == 'user' and re.search(
        r'\b(?:shopping|compare prices|thinking of buying)\b', row['text'], re.I) for row in rows)
    if not shopping and local.month == 1 and local.day <= 7:
        topic = 'subscription-review'
        reason = 'The new year is a good time to check for subscriptions you no longer use.'
        question = 'Want me to help you make a quick review list?'
    elif shopping or local.weekday() == 5:
        topic = 'price-comparison'
        reason = 'If you’re planning a purchase, comparing the total price and return policy can help.'
        question = 'Want help comparing prices you share?'
    else:
        return None
    key = 'optional-suggestion:' + topic
    return dict(id=key, revision=local.date().isoformat(), thread=key, kind=KIND,
                source_ids=['local-date:' + local.date().isoformat()], summary=reason,
                deadline=local.replace(hour=12, minute=0, second=0, microsecond=0).timestamp(),
                facts={'question': question})
