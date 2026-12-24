"""Per-question budgets, ephemeral inspection and content-free usage accounting."""

import json
import os
import time
from contextvars import ContextVar
from datetime import UTC, datetime

from flask import current_app

from .result_analysis.diagnostics import _append_bounded_line, _lock, _unlock

active = ContextVar('assistant_turn', default=None)
# label, default, minimum, maximum
LIMITS = {
    'calls': ('Model calls', 3, 1, 3),
    'tools': ('Tool requests', 6, 1, 6),
    'facts': ('Public notes', 6, 1, 6),
    'reports': ('Reports per interpretation', 4, 1, 4),
    'minutes': ('Memory in minutes', 15, 1, 15),
    'messages': ('Recent messages (pairs)', 8, 0, 8),
    'tokens': ('Output tokens per call', 500, 150, 1500),
    'seconds': ('AI time budget in seconds', 25, 3, 45),
}


def limits(settings):
    values = {}
    for name, (_, default, low, high) in LIMITS.items():
        value = int(settings.get('qa_limit_' + name) or default)
        if not low <= value <= high or (name == 'messages' and value % 2):
            raise ValueError(name)
        values[name] = value
    return values


class Turn:
    def __init__(self, trace=None):
        self.trace = trace
        self.started = time.monotonic()
        self.limits = limits({})
        self.stats = {'calls': 0, 'tools': 0, 'input': 0, 'output': 0, 'fallbacks': 0, 'missing_usage': 0}
        self.pending = []
        self.requests = []
        self.outputs = {}
        self.preview = None
        self.history = []
        self.visible_batches = None
        self.retry_filters = []
        self.initial_answer = None
        self.settings = {}

    def event(self, step, **data):
        if self.trace is not None:
            self.trace.setdefault('steps', []).append(dict(step=step, **data))

    def remaining(self):
        return self.limits['seconds'] - (time.monotonic() - self.started)

    def usage(self, response):
        usage = getattr(response, 'usage', None)
        for side, alt in [('input', 'prompt_tokens'), ('output', 'completion_tokens')]:
            n = getattr(usage, side + '_tokens', None)
            if type(n) is not int:
                n = getattr(usage, alt, None)
            if type(n) is not int:
                return
            self.stats[side] += n
        self.stats['missing_usage'] -= 1

    def finish(self):
        stats = self.stats
        stats.update(
            at=datetime.now(UTC).replace(tzinfo=None).isoformat(timespec='seconds'),
            ms=round(1000 * (time.monotonic() - self.started)),
            usd=None,
        )
        rates = [self.settings.get('qa_price_' + side) for side in ('input', 'output')]
        if all(rates) and not stats['missing_usage'] and stats['calls']:
            stats['usd'] = round(sum(float(r) * stats[k] for r, k in zip(rates, ('input', 'output'))) / 1e6, 8)
        if self.trace is not None:
            self.trace['usage'] = stats
        if stats['calls'] or stats['fallbacks']:
            _append_bounded_line(_path(), json.dumps(stats) + '\n', 512 * 1024)


def _path():
    os.makedirs(current_app.instance_path, exist_ok=True)
    return current_app.config.get('ASSISTANT_USAGE_PATH') or os.path.join(
        current_app.instance_path, 'assistant-usage.jsonl'
    )


def usage_summary():
    totals = {
        'turns': 0,
        'calls': 0,
        'tools': 0,
        'input': 0,
        'output': 0,
        'fallbacks': 0,
        'ms': 0,
        'priced': 0,
        'usd': 0,
    }
    try:
        with open(_path(), encoding='utf8') as handle:
            _lock(handle, exclusive=False)
            try:
                lines = handle.readlines()[-500:]
            finally:
                _unlock(handle)
    except OSError:
        return totals
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        totals['turns'] += 1
        for key in ('calls', 'tools', 'input', 'output', 'fallbacks', 'ms'):
            totals[key] += row[key]
        if row['usd'] is not None:
            totals['priced'] += 1
            totals['usd'] += row['usd']
    return totals
