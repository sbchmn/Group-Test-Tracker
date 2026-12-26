"""Conservative comparisons for published measurements and scoped public policies."""

import re
from decimal import Decimal
from fractions import Fraction

from . import bot_facts
from .peptides import BATCH, catalog, contains, norm

METRICS = {
    'purity': 'Purity', 'fill': 'Fill', 'net content': 'Net content',
    'net weight': 'Net content', 'net mass': 'Net content',
    'endotoxin': 'Endotoxin', 'endotoxins': 'Endotoxin',
}
MASS_FIELDS = {'mass', 'net content', 'net mass', 'net weight', 'actual', 'actual fill',
               'actual mass', 'actual weight', 'actual content', 'fill weight', 'fill mass'}
FIELD_UNIT = re.compile(r'\s*(?:\((mg|%)\)|\[(mg|%)\]|\s+(mg)|(%))\s*$', re.I)
UNITS = {'%': '%', 'mg': 'mg', 'eu/mg': 'EU/mg', 'eu/ml': 'EU/mL', 'eu/vial': 'EU/vial'}
OPERATORS = {
    '≥': '≥', '>=': '≥', '>/=': '≥', 'at least': '≥', 'minimum': '≥', 'nlt': '≥',
    '≤': '≤', '<=': '≤', '</=': '≤', 'at most': '≤', 'maximum': '≤', 'nmt': '≤',
    '<': '<', '>': '>', 'less than': '<', 'greater than': '>',
}
METRIC = r'(?:purity|fill|net content|net weight|net mass|endotoxins?)'
VALUE = r'(?P<number>\d{1,8}(?:\.\d{1,8})?)\s*(?P<unit>%|mg|eu/(?:mg|ml|vial))'
PREFIX = '(?P<op>' + '|'.join(map(re.escape, OPERATORS)) + r')?\s*'
READING = re.compile(PREFIX + VALUE, re.I)
MASS_WITH_FILL = re.compile(
    r'(?P<mass>\d{1,8}(?:\.\d{1,8})?\s*mg)\s*\(\s*(?P<fill>\d{1,8}(?:\.\d{1,8})?)\s*%\s*\)', re.I
)
CRITERION = re.compile(
    rf'(?:(?P<before>{METRIC})\s*(?:of\s+|:\s*)?)?{PREFIX}{VALUE}'
    rf'(?:\s+or\s+(?P<suffix>greater|higher|less|lower))?(?:\s+(?P<after>{METRIC}))?', re.I
)
CLAIM = re.compile(
    r'\b(?:passed|failed|cleared|met|meets|exceeds?|exceeded|missed|satisfied|satisfies|within spec|'
    r'falls? short|fell short|above the guarantee|below the guarantee)\b', re.I
)
UNKNOWN = 'I found the readings, but I couldn’t verify how they compare with the guarantees.'
EXCEPTION = re.compile(
    r'\b(?:except\w*|exclu\w*|unless|only|ineligible|exempt\w*|not (?:eligible|covered|included|guaranteed)|'
    r'does not apply|doesn t apply|no guarantee|withdrawn|revoked|superseded)\b'
)


def _criteria(statement):
    # Consume the entire policy clause. Reject ranges, exceptions, alternatives and extra prose.
    statement = re.sub(r'^(?:of\s+|:\s*)', '', statement.strip(), flags=re.I)
    for clause in re.split(r'\s*(?:,\s*(?:and\s+)?|;|\band\b)\s*', statement, flags=re.I):
        match = CRITERION.fullmatch(clause)
        if not match or bool(match['before']) == bool(match['after']):
            raise ValueError
        metric = METRICS[(match['before'] or match['after']).lower()]
        unit = UNITS[match['unit'].lower()]
        if match['op'] and match['suffix']:
            raise ValueError
        op = OPERATORS.get((match['op'] or '').lower())
        if match['suffix']:
            op = '≥' if match['suffix'].lower() in ('greater', 'higher') else '≤'
        if not op:
            # Unqualified purity and fill guarantees are minimums.
            if metric not in ('Purity', 'Fill'):
                raise ValueError
            op = '≥'
        if (metric in ('Purity', 'Fill') and unit != '%'
                or metric == 'Net content' and unit != 'mg'
                or metric == 'Endotoxin' and not unit.startswith('EU/')):
            raise ValueError
        yield metric, (op, Decimal(match['number']), unit)


def _matches_product(text, report):
    text = norm(text).removeprefix('the ')
    hits = catalog().parse(text)['hits']
    if len(hits) != 1:
        return False
    # No unexplained qualifiers such as "except", "only" or a different supplier.
    rest = text.removeprefix(hits[0]['span']).strip()
    if rest and not re.fullmatch(r'\d+(?:\.\d+)?(?:\s*mg)?', rest):
        return False
    return all(
        hit['names'] == [report['product']] and (not hit['strength'] or hit['strength'] == report['label'])
        for hit in hits
    )


def _policies(report, notes):
    batches = {norm(t) for t in report.get('batches', []) if BATCH.search(norm(t))}
    collection = report.get('collection')
    if not collection and len(batches) != 1:
        return {}
    batch = collection or next(iter(batches))
    policies = {}
    for key, sentences in bot_facts.sentences(notes).items():
        body = norm(notes[key])
        if collection:
            if not bot_facts.collection_note(notes[key], collection):
                continue
        elif not contains(body, batch) or len(BATCH.findall(body)) != 1:
            continue
        # A separate sentence can qualify an otherwise valid-looking guarantee.
        if EXCEPTION.search(body):
            return {}
        for index, sentence in enumerate(sentences, 1):
            marker = bot_facts.GUARANTEE.search(sentence)
            if not marker:
                continue
            prefix_raw = sentence[:marker.start()]
            policy = sentence[marker.end():].strip(' .')
            if not policy and '%' in prefix_raw:
                # “Shed GB3 had 98% purity and 90% fill guarantees.”
                head, sep, policy = prefix_raw.partition(' had ')
                if not sep:
                    return {}
                prefix_raw = head
            prefix = norm(prefix_raw)
            if collection:
                prefix = prefix.removeprefix('for ').removeprefix('the ')
                prefix = prefix.removeprefix(collection + ' buy')
            prefix = prefix.removeprefix(batch).strip()
            prefix = re.sub(r'\b(?:the|a|vendor|included|had|has|is|was)\b', ' ', prefix).strip()
            if prefix and not _matches_product(prefix, report):
                continue
            if prefix and not re.fullmatch(r'[\w -]+', prefix):
                continue
            condition = ' for items that reached moq'
            if policy.casefold().endswith(condition):
                eligible = [s.casefold().split(' reached moq')[0] for s in sentences
                            if re.search(r' reached MOQ(?:[.]?$| and were eligible)', s, re.I)]
                if not any(_matches_product(p, report) for names in eligible
                           for p in re.split(r',|\band\b', names)):
                    return {}
                policy = policy[:-len(condition)]
            try:
                for metric, rule in _criteria(policy):
                    policies.setdefault(metric, {}).setdefault(rule, set()).add((key, index))
            except ValueError:
                return {}
    return policies


def _verdict(observed, bound, op, target):
    """True/False only when the complete interval lies on one side of the threshold."""
    if op in ('<', '≤'):
        return _verdict(-observed, {'>': '<', '<': '>', '≥': '≤', '≤': '≥', '': ''}[bound],
                        '>' if op == '<' else '≥', -target)
    if bound in ('', '≥', '>') and (observed > target or observed == target and (op == '≥' or bound == '>')):
        return True
    if bound in ('', '≤', '<') and (observed < target or observed == target and (op == '>' or bound == '<')):
        return False
    return None


def measurement_field(header):
    """Only infer units from explicit column labels, never from the product name."""
    suffix = FIELD_UNIT.search(header)
    if not suffix:
        return header, ''
    return header[:suffix.start()], next(filter(None, suffix.groups())).lower()


def _compare(report, metric, rule):
    op, target, unit = rule
    values = set()
    precision = 0
    for m in report.get('measurements', []):
        header = m['metric']
        raw = m['value'].strip()
        # Some labs publish ordered, slash-separated fields as a single row.
        # Split only on spaced slashes so EU/mL remains one unit.
        if metric == 'Purity' and re.fullmatch(r'mass,\s*purity,?\s*(?:&|and)\s*id', header, re.I):
            parts = re.split(r'\s+/\s+', raw)
            if len(parts) != 3:
                return None, 'unclear reading'
            header, raw = 'Purity', parts[1]
        field, field_unit = measurement_field(header)
        field = norm(field)
        name = 'Net content' if field in MASS_FIELDS else METRICS.get(field)
        paired = MASS_WITH_FILL.fullmatch(raw) if name in ('Fill', 'Net content') else None
        if paired:
            raw = paired['mass']
        if name == 'Fill' and (field_unit == 'mg' or raw.lower().endswith('mg')):
            name = 'Net content'
        if name != metric and not (metric == 'Fill' and name == 'Net content'):
            continue
        match = READING.fullmatch(raw) or (field_unit and READING.fullmatch(raw + field_unit))
        if not match:
            return None, 'unclear reading'
        if field_unit and field_unit != match['unit'].lower():
            return None, 'units differ'
        bound = OPERATORS.get((match['op'] or '').lower(), '')
        value = Fraction(Decimal(match['number']))
        measured_unit = UNITS[match['unit'].lower()]
        if metric == 'Fill' and name == 'Net content':
            label = re.fullmatch(r'(\d{1,8}(?:\.\d{1,8})?) mg', report.get('label', ''))
            if not label or report.get('multi_unit') or not Decimal(label[1]) or measured_unit != 'mg':
                return None, 'no unambiguous per-vial mass'
            scale = Fraction(100) / Fraction(Decimal(label[1]))
            value *= scale
            if paired:
                # The lab can compute fill before rounding the printed mass.
                # Require overlapping rounding intervals at both printed precisions.
                reported = Fraction(Decimal(paired['fill']))
                mass_step = Fraction(1, 10 ** len(match['number'].partition('.')[2]))
                fill_step = Fraction(1, 10 ** len(paired['fill'].partition('.')[2]))
                if 2 * abs(value - reported) >= mass_step * scale + fill_step:
                    return None, 'conflicting readings'
                value = reported
            measured_unit = '%'
        if unit != measured_unit:
            return None, 'units differ'
        precision = max(precision, len(match['number'].partition('.')[2]))
        values.add((bound, value))
    if len(values) != 1:
        return None, 'conflicting readings' if values else 'reading missing'
    bound, value = values.pop()
    verdict = _verdict(value, bound, op, Fraction(target))
    shown = Decimal(value.numerator) / Decimal(value.denominator)
    display = f'{shown:.{precision}f}' if metric != 'Fill' else f'{shown:.2f}'
    if Decimal(display) != shown:
        if Decimal(display) == target:
            display = f'{shown:.10f}'.rstrip('0').rstrip('.')
        display = '≈' + display
    if unit != '%':
        unit = ' ' + unit
    return verdict, f'{bound}{display}{unit} vs {op}{target}{unit}'


def evaluate(data):
    """Compute all applicable criteria independently. Do not trust model-selected citations."""
    checks = []
    reports = data['reports']
    if not reports:
        return []
    # Complementary certificates can share a label. Never combine different
    # products or let one unlabelled report supply another one's fill.
    partial = any(r.get('page', {}).get('total', 0) > len(reports) for r in reports)
    groups = {}
    for r in reports:
        scope = (r.get('product'), r.get('label'), r.get('collection') or tuple(r.get('batches', [])))
        if partial or not all(scope):
            scope += (r.get('reference'),)
        groups.setdefault(scope, []).append(r)
    for group in groups.values():
        report = dict(group[0], measurements=[m for r in group for m in r.get('measurements', [])],
                      multi_unit=any(r.get('multi_unit') for r in group))
        checks.extend(_checks(report, group, data['notes'], grouped=partial or len(groups) > 1))
    return checks


def _checks(report, reports, notes, *, grouped):
    for metric, rules in _policies(report, notes).items():
        support = {}
        for key, index in sorted(set().union(*rules.values())):
            support.setdefault(str(key), []).append(index)
        if len(rules) != 1:
            passed, detail = None, 'conflicting criteria'
        elif any(r.get('truncated') or len(r.get('measurements', [])) >= 16 for r in reports):
            passed, detail = None, 'incomplete report'
        else:
            passed, detail = _compare(report, metric, next(iter(rules)))
        yield dict(
            subject=report.get('title') or report.get('reference'), grouped=grouped,
            reports=[r.get('reference') for r in reports], metric=metric, passed=passed,
            detail=detail, sources=[int(key) for key in support], support=support,
        )


def render(checks):
    if not checks:
        return UNKNOWN, []
    lines = []
    sources = set()
    grouped = checks[0]['grouped']
    previous = None
    for row in checks:
        if grouped and previous != row['reports']:
            lines.append(row['subject'])
            previous = row['reports']
        sources.update(row['sources'])
        status = {True: 'met', False: 'missed', None: 'unverified'}[row['passed']]
        lines.append(f"{row['metric']} {status} ({row['detail']})")
    if grouped:
        return '\n'.join(lines), sorted(sources)
    if all(row['passed'] is True for row in checks):
        intro = 'Yes.'
    elif any(row['passed'] is False for row in checks):
        intro = 'No.'
    else:
        intro = 'I couldn’t verify every guarantee.'
    return intro + ' ' + '. '.join(lines) + '.', sorted(sources)
