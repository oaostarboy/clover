"""Render scoped follow-through candidates; no I/O or action authority."""

import json
import re
import unicodedata
from datetime import datetime, timedelta, timezone

from cron.flow_optional import KIND as OPTIONAL_SUGGESTION


# Deliberately support only a bare, single addr-spec. Other address formats
# remain a private text draft and must be supplied in the normal composer.
_ADDRESS = re.compile(r"[A-Za-z0-9_+\-]+(?:\.[A-Za-z0-9_+\-]+)*@(?:[A-Za-z0-9-]+\.)+[A-Za-z0-9-]+")
_DRAFTS = {'mail': 'Email', 'email': 'Email', 'meeting': 'Meeting', 'calendar': 'Meeting'}
_REVIEW = {
    'local_preview': 'Review the prepared work before using it.',
    'comparison': 'Review the comparison before choosing.',
    'goal': 'Review the goal and choose the next step.',
    'job': 'Review the job result before rerunning it.',
    'promise': 'Review what still needs a follow-up.',
    'opportunity': 'Review the opportunity before acting.',
}


def _value(value, limit, *, multiline=False):
    if not isinstance(value, str) or len(value) > limit:
        return ''
    if any(unicodedata.category(character) in {'Cc', 'Cf', 'Cs', 'Zl', 'Zp'}
           and not (multiline and character == '\n') for character in value):
        return ''
    return value.strip()


def _address(value):
    clean = _value(value, 254)
    return clean if clean == value and _ADDRESS.fullmatch(clean) else ''


def _utc(value):
    if type(value) in (int, float) and 0 <= value <= 253402300799:
        return (datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=value)).strftime('%Y-%m-%d %H:%M UTC')
    return ''


def prepare(candidate, now):
    """Return a private display payload. The caller owns timing and revisions.

    Only server-validated facts qualify for a renderable draft. Returned text
    and card arguments are display data, not a source of routing or authority.
    """
    if not isinstance(candidate, dict):
        return None
    identity = {key: candidate.get(key) for key in ('id', 'revision', 'thread')}
    if not all(_value(value, 512) == value and value for value in identity.values()):
        return None
    sources = candidate.get('source_ids')
    if not isinstance(sources, list) or not sources or len(sources) > 64 or not all(
        _value(value, 512) == value and value for value in sources
    ):
        return None
    kind = _value(candidate.get('kind'), 32)
    summary = _value(candidate.get('summary'), 512, multiline=True)
    if not summary or kind not in {*_DRAFTS, *_REVIEW, OPTIONAL_SUGGESTION}:
        return None
    reason = ' '.join(summary.split())
    if len(reason) > 140:
        reason = reason[:139].rsplit(' ', 1)[0] + '…'
    text_parts = [summary]
    card = None
    facts = candidate.get('facts')
    if kind == 'promise' and isinstance(facts, dict) and facts.get('verified_reply') is True:
        # Tracking's missing items are outstanding work, not missing draft fields.
        # The incoming author is the recipient; never reuse it as the sender.
        kind = 'email'
        candidate = {**candidate, 'facts': {**facts, 'missing': [], 'from': ''}}
    if kind == OPTIONAL_SUGGESTION:
        next_step = _value(facts.get('question'), 200) if isinstance(facts, dict) else ''
        if not next_step.endswith('?'):
            return None
    elif kind == 'local_preview':
        work = _value(facts.get('preview'), 2500, multiline=True) if isinstance(facts, dict) else ''
        if not work:
            return None
        lines = [line.strip() for line in work.splitlines() if line.strip()]
        if (len(lines) >= 3 and not lines[0].startswith(('- ', '• '))
                and all(line.startswith(('- ', '• ')) for line in lines[1:])):
            from cron.flow_local_cards import format_preview
            display = format_preview(lines[0], [line[2:] for line in lines[1:]], summary)
            if display.get('card'):
                return {**identity, 'source_ids': list(dict.fromkeys(sources)), **display}
        text_parts.append(work)
        next_step = _REVIEW[kind]
    elif kind == 'calendar' and isinstance(facts, dict) and _utc(facts.get('alternative_at')):
        text_parts.append('Suggested time: ' + _utc(facts['alternative_at']))
        notes = _value(facts.get('meeting_notes'), 6000, multiline=True)
        if notes:
            text_parts.append(notes)
        next_step = 'Review the proposed time before changing the event.'
    elif kind == 'job' and isinstance(facts, dict) and 'job_result' in facts:
        result = _value(facts['job_result'], 6000, multiline=True)
        if not result:
            return None
        text_parts.append(result)
        next_step = 'Review the result before using it.'
    elif kind == 'job' and isinstance(facts, dict) and 'eta' in facts:
        eta, promised = _utc(facts['eta']), _utc(facts.get('promised_at'))
        if not eta or not promised:
            return None
        text_parts.append(f'Promised by {promised}; estimated finish {eta}.')
        next_step = 'Review whether to update the commitment.'
    elif kind == 'goal' and isinstance(facts, dict) and isinstance(facts.get('missing'), list) and facts['missing']:
        step = _value(facts['missing'][0], 200)
        if not step:
            return None
        next_step = 'Next unfinished step: ' + step
    elif kind in _REVIEW:
        next_step = _REVIEW[kind]
    else:
        label = _DRAFTS[kind]
        facts = candidate.get('facts')
        if not isinstance(facts, dict):
            facts = {}
        missing = facts.get('missing', [])
        body = _value(facts.get('body'), 6000, multiline=True)
        subject = _value(facts.get('subject'), 250)
        if isinstance(missing, list) and missing:
            # Only show short field labels, not arbitrary source instructions.
            fields = [_value(field, 40) for field in missing[:3]]
            fields = [field for field in fields if re.fullmatch(r'[A-Za-z][A-Za-z ]*', field)]
            next_step = 'Confirm ' + (', '.join(fields) if fields else 'the missing details') + ' before drafting.'
        elif facts.get('verified') is not True or not body or missing != []:
            next_step = f'Confirm the details before drafting the {label.lower()}.'
        else:
            recipient = _address(facts.get('to')) if label == 'Email' else ''
            sender = _address(facts.get('from')) if label == 'Email' else ''
            next_step = ('Review the email draft before sending.' if recipient else
                         'Confirm the recipient before sending.' if label == 'Email' else
                         'Review the meeting draft before sharing.')
            header = f'{label} draft (not sent)'
            if recipient:
                header += f'\nTo: {recipient}'
            if sender:
                header += f'\nFrom: {sender}'
            if subject:
                header += f'\nSubject: {subject}'
            text_parts.extend((header, body))
            if recipient and (not facts.get('from') or sender):
                args = ', '.join(json.dumps(value, ensure_ascii=False) for value in (recipient, subject, body, sender))
                program = f'root = Email({args})'
                if len(program.encode('utf-8')) <= 8000:
                    card = program
    text_parts.append(next_step)
    return {**identity, 'source_ids': list(dict.fromkeys(sources)),
            'text': '\n\n'.join(text_parts), 'card': card, 'cardText': f'{reason}\n{next_step}'}
