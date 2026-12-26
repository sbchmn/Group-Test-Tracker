"""Check model-written quantities against the specific evidence that owns them."""

import re

from . import guarantees
from .peptides import BATCH, norm
from .result_intent import IntentError

# Match a number together with its unit and inequality. A bare number appearing
# elsewhere in the evidence (including a report ID) cannot support a reading.
QUANTITY = re.compile(
    r'(?:(?<![\w.+−-])|(?=[<>≤≥]))(?P<bound>no more than|no less than|at least|at most|less than|greater than|'
    r'minimum(?: of)?|maximum(?: of)?|under|over|below|above|nmt|nlt|[<>]/?=|[<>≤≥])?\s*'
    r'(?P<approx>≈)?(?P<number>\d+(?:\.\d+)?)\s*(?P<unit>%|mg\b(?!/)|eu/(?:mg|ml|vial)\b)'
    r'(?:\s+(?P<suffix>or greater|or higher|or less|or lower|minimum|maximum))?', re.I
)
BOUNDS = {**guarantees.OPERATORS, 'no more than': '≤', 'no less than': '≥',
          'or greater': '≥', 'or higher': '≥', 'or less': '≤', 'or lower': '≤',
          'minimum of': '≥', 'maximum of': '≤', 'under': '<', 'over': '>', 'above': '>', 'below': '<'}
METRIC = re.compile(rf'\b({guarantees.METRIC})\b', re.I)
SENTENCE = re.compile(r'(?<=[.!?;])\s+|\n+')
NEGATED = re.compile(r"\b(?:not|never|no|didn['’]t|hasn['’]t|isn['’]t|wasn['’]t)\b", re.I)


def _quantity(match):
    if match['bound'] and match['suffix']:
        raise IntentError('ambiguous_bound')
    op = (match['bound'] or match['suffix'] or '').lower()
    return BOUNDS.get(op, ''), match['approx'] or '', match['number'], match['unit'].lower()


def _policies(text):
    """Associate a threshold with an adjacent metric in either word order."""
    pairs = set()
    for m in QUANTITY.finditer(text):
        before = re.search(
            rf'\b({guarantees.METRIC})\b[\s:]*(?:(?:guarantee (?:was|is)|was|is|of|must be|at|minimum|maximum)\s+)?$',
            text[:m.start()], re.I,
        )
        after = re.match(r'\s*(?:for\s+)?' + METRIC.pattern, text[m.end():], re.I)
        if not (before or after):
            continue
        metric = guarantees.METRICS[(before or after)[1].lower()]
        op, approx, number, unit = _quantity(m)
        if not op and metric in ('Purity', 'Fill'):
            op = '≥'
        pairs.add((metric, op, approx, number, unit))
    return pairs


def policy(answer, cited, focused=''):
    expected = _policies(focused or cited)
    actual = _policies(answer)
    if re.search(r'[−-]\s*\d+(?:\.\d+)?\s*(?:%|mg\b|EU/)', answer, re.I):
        raise IntentError('incorrect_guarantee_metric')
    if actual - _policies(cited) or (focused and expected - actual):
        raise IntentError('incorrect_guarantee_metric')
    if expected and QUANTITY.search(answer):
        remainder, count = QUANTITY.subn('', answer)
        if len(actual) != count or NEGATED.search(remainder):
            raise IntentError('incorrect_guarantee_metric')


POSITIVE = re.compile(r'\b(?:passed|passing|met|meets|meeting|cleared|clearing)\b', re.I)
NEGATIVE = re.compile(r'\b(?:failed|failing|missed|missing the mark|fell short)\b', re.I)
UNKNOWN = re.compile(r"\b(?:unknown|unverified|unclear|missing|unavailable|inconclusive|cannot verify|"
                     r"can['’]t verify|couldn['’]t verify|unable to verify)\b", re.I)


def comparison(text, checks, result):
    """Require one scoped verdict per computed check, even for mixed outcomes."""
    if not checks:
        if (not UNKNOWN.search(text) or re.search(r'\d|%', text)
                or guarantees.CLAIM.search(text) or re.search(r'\b(?:yes|no|pass|fail)\b', text, re.I)):
            raise IntentError('unverified_comparison')
        return
    grouped = checks[0]['grouped']
    required = {key for row in checks for key in row['sources']}
    if set(result.get('sources', [])) != required:
        raise IntentError('missing_comparison_source')
    for row in checks:
        for key, indexes in row['support'].items():
            # supported_text has already checked that an implicit [1] is unambiguous.
            if not set(indexes).issubset(result.get('support', {}).get(key, [1])):
                raise IntentError('invalid_note_support')
    pending = list(checks)
    subject = None
    for sentence in SENTENCE.split(text):
        sentence = sentence.strip()
        if grouped and sentence.rstrip(':') in {c['subject'] for c in checks}:
            subject = sentence.rstrip(':')
            continue
        metrics = METRIC.findall(sentence)
        if not metrics:
            # A conversational aside must not introduce a second verdict.
            if (re.search(r'\d|%|\b(?:yes|no|pass|fail|spec|above|below|everything|both|all)\b', sentence, re.I)
                    or guarantees.CLAIM.search(sentence)):
                raise IntentError('unverified_comparison')
            continue
        metric = guarantees.METRICS[metrics[0].lower()]
        candidates = [c for c in pending if c['metric'] == metric and (not grouped or c['subject'] == subject)]
        if len(metrics) != 1 or len(candidates) != 1:
            raise IntentError('unbound_comparison')
        row = candidates[0]
        pending.remove(row)
        verdict = row['passed']
        detail = row['detail']
        if ' vs ' in detail:
            reading, target = detail.split(' vs ')
            expected = [_quantity(QUANTITY.fullmatch(v)) for v in (reading, target)]
        else:
            expected = []
            if detail not in sentence.lower():
                raise IntentError('incorrect_comparison_reason')
        if ([_quantity(m) for m in QUANTITY.finditer(sentence)] != expected
                or re.search(r'\d|%', QUANTITY.sub('', sentence))):
            raise IntentError('incorrect_comparison_values')
        if (bool(POSITIVE.search(sentence)) != (verdict is True)
                or bool(NEGATIVE.search(sentence)) != (verdict is False)
                or bool(UNKNOWN.search(sentence)) != (verdict is None)
                or NEGATED.search(sentence.replace('no unambiguous per-vial mass', ''))
                or re.search(r'\b(?:above|below|exceed\w*|pass|fail|except|barely)\b', sentence, re.I)):
            raise IntentError('incorrect_comparison_verdict')
    if pending:
        raise IntentError('missing_comparison')


def _validate_clause(clause, report):
    for batch in report.get('batches', []):
        for ident in BATCH.findall(norm(batch)):
            clause = re.sub(rf'\bGB\s*#?\s*{ident}\b', '', clause, flags=re.I)
    if not re.search(r'\d', clause):
        return
    if NEGATED.search(QUANTITY.sub('', clause)) or len(set(METRIC.findall(clause.lower()))) > 1:
        raise IntentError('unbound_report_number')
    allowed = set()
    for item in report.get('measurements', []):
        field, unit = guarantees.measurement_field(item['metric'])
        names = [field]
        if norm(field) in guarantees.MASS_FIELDS:
            names.append('net content')
        if not any(name and re.search(r'\b' + re.escape(name) + r'(?!\w)', clause, re.I) for name in names):
            continue
        value = item['value'].strip()
        raw = QUANTITY.fullmatch(value) or (unit and QUANTITY.fullmatch(value + unit))
        if raw and (not unit or raw['unit'].lower() == unit):
            allowed.add(_quantity(raw))
    calc = report.get('calculation', '')
    if calc and re.search(r'\b(?:net content|fill|label)\b', clause, re.I):
        # Never treat the labelled strength or the difference as the actual mass.
        numbers = list(QUANTITY.finditer(calc))
        direction = re.search(r'\b(above|below)\b', clause, re.I)
        if direction:
            if direction[1].lower() not in calc:
                raise IntentError('incorrect_label_direction')
            allowed.update(_quantity(m) for m in numbers[:2])
        if re.search(r'\b(?:of (?:the )?label|fill)\b', clause, re.I) and len(numbers) == 4:
            allowed.add(_quantity(numbers[-1]))
        if report.get('label'):
            clause = re.sub(re.escape(report['label']) + r'\s+label\b', 'label', clause, flags=re.I)
    if (re.search(r'\d|%', QUANTITY.sub('', clause))
            or any(_quantity(m) not in allowed for m in QUANTITY.finditer(clause))):
        raise IntentError('unsupported_report_number')


def readings(text, reports):
    """Limit numeric prose to the named report, metric and exact published value."""
    report = reports[0] if len(reports) == 1 else None
    for line in text.splitlines():
        matched = [r for r in reports if r.get('title') == line.rstrip(':')]
        if len(matched) == 1:
            report = matched[0]
            continue
        if not re.search(r'\d', line):
            continue
        if not report:
            raise IntentError('unbound_report_number')
        for clause in re.split(r'(?<=[.!?;])\s+|,\s+|\s+(?:and|but)\s+', line, flags=re.I):
            _validate_clause(clause, report)
