"""Per-question budgets, ephemeral inspection and content-free usage accounting."""

import json
import os
import time
from contextvars import ContextVar
from datetime import UTC, datetime

from flask import current_app

from .result_analysis.diagnostics import _append_bounded_line, _lock, _unlock

active = ContextVar('assistant_turn', default=None)
REPLY_DEBUG_SETTING = 'qa_debug_replies'
_LOOKUPS = {
    'admin_facts': 'public notes',
    'public_results': 'published reports',
    'public_certificates': 'public certificates',
}
_FALLBACK_REASONS = {
    'authentication': 'provider authentication failed',
    'call_budget': 'model call or time budget exhausted',
    'invalid_fact_json': 'invalid note response format',
    'invalid_fact_sources': 'note citations failed validation',
    'invalid_general_answer': 'general guidance failed validation',
    'invalid_json': 'the model returned an invalid plan format',
    'invalid_measurement_reference': 'a report reference failed validation',
    'invalid_note_support': 'note references failed validation',
    'invalid_report_json': 'invalid report response format',
    'rate_limited': 'provider rate limit',
    'report_token_limit': 'model output limit',
    'time_budget': 'model time budget exhausted',
    'timeout': 'provider timeout',
    'tools_unsupported': 'model rejected native tools',
    'unverified_comparison': 'unverified guarantee comparison',
    'unbound_report_number': 'a proposed number had no report reference',
    'unsupported_fact_number': 'a proposed number was missing from the cited notes',
    'unsupported_report_number': 'a proposed number was missing from the report',
}
# label, default, minimum, maximum
MAX_EXCHANGES = 12
LIMITS = {
    'calls': ('Model calls', 3, 1, 3),
    'tools': ('Tool requests', 6, 1, 6),
    'facts': ('Public notes', 6, 1, 6),
    'reports': ('Reports per interpretation', 4, 1, 4),
    'minutes': ('Memory in minutes', 30, 1, 120),
    'messages': ('Recent messages (pairs)', 16, 0, MAX_EXCHANGES * 2),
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


def _record_ids(ids):
    return ', '.join(f'#{key}' for key in ids if type(key) is int) or 'none'


def _reply_event(step, data):
    """Project diagnostics onto an allowlist of facts safe to show in chat."""
    if step == 'Plan':
        return 'GTM asked the model to plan the turn.'
    if step == 'Compose':
        return 'GTM asked the model to compose the reply.'
    if step == 'Validated intent':
        from .result_intent import ACTIONS

        action = data['plan'].get('action')
        return f'Intent: {action}.' if action in ACTIONS else 'Intent used local routing.'
    if step == 'Tool' and (label := _LOOKUPS.get(data['name'])):
        return f'Model requested {label}.'
    if step == 'Public vocabulary check':
        return f"Vocabulary check: {data['candidates']} note matches."
    if step in ('Retrieved public notes', 'Retrieved published reports'):
        evidence = data['evidence']
        prefix = f"Reports selected: {len(evidence['reports'])}. " if 'reports' in evidence else ''
        return f"{prefix}Notes selected: {_record_ids(evidence['notes'])}."
    if step == 'Lookup refinement':
        return 'GTM checked whether the lookup needed clarification or refinement.'
    if step == 'Refinement declined':
        return 'GTM kept the original search filters.'
    if step == 'Correction requested':
        return 'GTM asked the model to correct the reply.'
    if step == 'Fallback':
        reason = _FALLBACK_REASONS.get(data['public_reason'], 'model or validation error')
        return f'Fallback: {reason}.'
    return None


class Turn:
    def __init__(self, trace=None):
        self.trace = trace
        self.started = time.monotonic()
        self.limits = limits({})
        self.stats = {'calls': 0, 'tools': 0, 'input': 0, 'output': 0, 'fallbacks': 0, 'missing_usage': 0}
        self.channel = 'chat'
        self.stats.update(lookup=False, miss=False, clarification=False)
        self.pending = []
        self.requests = []
        self.outputs = {}
        self.preview = None
        self.history = []
        self.visible_batches = None
        self.retry_filters = []
        self.initial_answer = None
        self.settings = {}
        self.reply_events = []

    def observe(self, answer):
        q = answer.context.get('query', {})
        lookup = bool(self.requests or answer.lookup or q.get('facts') or answer.status == 'empty')
        resolved = bool(answer.reports or answer.context.get('ids') or answer.links
                        or q.get('facts') or answer.choices)
        self.stats.update(
            lookup=lookup,
            miss=lookup and not resolved and (answer.status == 'empty' or self.stats['miss']),
            clarification=answer.status in ('clarify', 'ambiguous'),
        )

    def event(self, step, **data):
        if step == 'Lookup refinement' and data.get('status') == 'empty':
            self.stats['miss'] = True
        if self.trace is not None:
            self.trace.setdefault('steps', []).append(dict(step=step, **data))
        if self.preview is None and self.settings.get(REPLY_DEBUG_SETTING) == 'true':
            if message := _reply_event(step, data):
                self.reply_events.append(message)

    def reply_debug(self, answer):
        if self.preview is not None or self.settings.get(REPLY_DEBUG_SETTING) != 'true':
            return ''
        notes = answer.context.get('report_sources') or answer.context.get('query', {}).get('cited', [])
        reports = _record_ids(answer.context.get('ids', []))
        return '\n'.join([
            'GTM debug', *self.reply_events,
            f'Reply: {answer.reply_source}. Reports shown: {reports}. Notes used: {_record_ids(notes)}.',
            f"Model calls: {self.stats['calls']}. Tool requests: {self.stats['tools']}.",
        ])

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
            from .assistant_metrics import record

            record(stats, self.channel)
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
        if not isinstance(row, dict) or not all(
            type(row.get(key)) is int for key in ('calls', 'tools', 'input', 'output', 'fallbacks', 'ms')
        ) or 'usd' not in row or (row['usd'] is not None and type(row['usd']) not in (float, int)):
            continue
        totals['turns'] += 1
        for key in ('calls', 'tools', 'input', 'output', 'fallbacks', 'ms'):
            totals[key] += row[key]
        if row['usd'] is not None:
            totals['priced'] += 1
            totals['usd'] += row['usd']
    return totals
