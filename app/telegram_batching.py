"""Batch announcements without cutting a mention, tag or HTML escape in half."""

import html
from html.parser import HTMLParser


_TEXT_LIMIT = 4096
_ENTITY_BUDGET = 80
_TAGS = frozenset('a b strong i em u ins s strike del span tg-spoiler tg-emoji code pre blockquote'.split())


def _units(text):
    return len(text.encode('utf-16-le')) // 2


class _Text(HTMLParser):
    def __init__(self, value):
        super().__init__()
        self.parts = []
        self.tags = []
        self.valid = True
        self.feed(value)
        self.close()

    def handle_data(self, data):
        self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        if tag not in _TAGS:
            self.valid = False
        self.tags.append(tag)

    def handle_endtag(self, tag):
        if not self.tags or self.tags.pop() != tag:
            self.valid = False


def plain_html(value):
    return ''.join(_Text(value).parts)


def _fit(body, mentions=0):
    if _units(body) > _TEXT_LIMIT or body.count('<') + mentions > _ENTITY_BUDGET:
        return False
    parsed = _Text(body)
    return parsed.valid and not parsed.tags


def _safe_blocks(block):
    if _fit(block):
        yield block
        return
    fragments, size = [], 0
    for character in plain_html(block):
        encoded = html.escape(character)
        units = _units(encoded)
        if size + units > _TEXT_LIMIT:
            yield ''.join(fragments)
            fragments, size = [], 0
        fragments.append(encoded)
        size += units
    if fragments:
        yield ''.join(fragments)


def batch_announcement(lines, mentions, participant_line, buttons):
    """Return HTML chunks and keyboards; only the last chunk carries actions."""
    header = '\n'.join(lines)
    all_mentions = participant_line(' '.join(mentions)) if mentions else ''
    combined = f'{header}\n\n{all_mentions}' if all_mentions else header
    if _fit(combined, len(mentions)) and len(buttons) <= 100:
        return [(combined, buttons)]

    chunks = []
    current = ''
    for line in lines:
        for block in _safe_blocks(line):
            candidate = f'{current}\n{block}' if current else block
            if not _fit(candidate):
                chunks.append(current)
                candidate = block
            current = candidate
    if current:
        chunks.append(current)

    if mentions and not all(_fit(participant_line(token), 1) for token in mentions):
        def participant_line(value):
            return f'Participants: {value}'
    tokens = []
    for token in mentions:
        candidate = participant_line(' '.join([*tokens, token]))
        if tokens and not _fit(candidate, len(tokens) + 1):
            chunks.append(participant_line(' '.join(tokens)))
            tokens = []
        tokens.append(token)
    if tokens:
        chunks.append(participant_line(' '.join(tokens)))
    output = [(body, []) for body in chunks if body.strip()]
    if len(buttons) <= 100 and output:
        output[-1] = (output[-1][0], buttons)
    else:
        output.extend(('Group test links', buttons[i:i + 100]) for i in range(0, len(buttons), 100))
    return output
