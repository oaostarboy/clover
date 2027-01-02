"""Display-only previews for already-prepared local work.

Merge format_preview(...) into the follow-through preview beside its id, thread
and revision at the producer callsite. Delivery identity and authorization stay
with the caller; this formatter does not perform actions.
"""

import json
from collections.abc import Iterable

_MAX_CARD_BYTES = 8 * 1024  # Desktop OpenUI source limit.
_MAX_LEAD_BYTES = 1024  # Host cardText limit.
_MAX_ITEMS = 20
_MAX_FIELD_LENGTH = 1000  # Leave room for bullets and UTF-16 renderer limits.


def format_preview(title: str, items: Iterable[str], reason: str) -> dict[str, str]:
    """Return full text and, when it fits, a card made of static Clover blocks."""
    rows = list(items)
    bullets = [f'• {item}' for item in rows if item.strip()]
    result = {'text': '\n\n'.join(filter(None, (title, reason, '\n'.join(bullets))))}
    if not title.strip() or not 0 < len(bullets) <= _MAX_ITEMS:
        return result
    if any(len(value) > _MAX_FIELD_LENGTH for value in (title, reason, *bullets)):
        return result
    if len(reason.encode('utf-8')) > _MAX_LEAD_BYTES:
        return result

    blocks = [('Title', title), *(( 'Text', row) for row in bullets)]
    encoded = [f'{block}({json.dumps(value, ensure_ascii=False)})' for block, value in blocks]
    program = 'root = Col([' + ', '.join(encoded) + '])'
    if len(program.encode('utf-8')) <= _MAX_CARD_BYTES:
        result.update(card=program, cardText=reason)
    return result
