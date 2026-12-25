import json

import pytest

from app.guarantees import evaluate, render
from app.report_answer import interpret
from app.result_intent import IntentError


def evidence(criterion, value, field='Actual mg', *, label='30 mg', **extra):
    row = dict(product='retatrutide', label=label, batches=['Shed GB#3'], reference='report_1',
               measurements=[dict(metric=field, value=value, reference='measurement_1')], strict=True, **extra)
    return dict(reports=[row], notes={1: 'Shed GB#3 guaranteed ' + criterion + '.'})


@pytest.mark.parametrize('field,value,passed', [
    ('Actual mg', '27.00', True), ('Actual', '26.9999 mg', False),
    ('Actual Fill (mg)', 'NLT 27', True), ('Net Content [mg]', '26.9', False),
    ('Fill (%)', '90', True), ('Fill (%)', '27 mg', None), ('Actual mg', '90%', None),
    ('Net Content', '26 mg', False), ('Net Weight', '27.01mg', True),
    ('Fill', '90%', True), ('Fill', '27 mg', True), ('Actual mass', '0.027 g', None),
    ('Mass', '30 Da', None), ('Net Mass', '27 mg/mL', None),
    ('Actual', '27', None), ('Actual', 'NLT 27 mg', True), ('Actual', '< 27mg', False),
    ('Actual', '≤27mg', None), ('Net Content', 'NMT 28mg', None),
])
def test_fill_uses_exact_mg_and_labeled_strength(field, value, passed):
    rows = evaluate(evidence('at least 90% fill', value, field))
    assert rows[0]['passed'] is passed


@pytest.mark.parametrize('criterion,value,field,passed', [
    ('98% purity', '95%', 'Purity', False),
    ('98% purity', '97.99', 'Purity (%)', False),
    ('98% purity', '98', 'Purity %', True),
    ('98% purity', '98', 'Purity', None),
    ('98% purity', '98%', 'Purity (mg)', None),
    ('purity >= 98%', '98%', 'Purity', True),
    ('purity > 98%', '98%', 'Purity', False),
    ('purity > 98%', '≥98%', 'Purity', None),
    ('purity > 98%', '>98%', 'Purity', True),
    ('98% or higher purity', '99.90%', 'Purity', True),
    ('endotoxin ≤0.5 EU/mg', 'NMT 0.4 EU/mL', 'Endotoxin', None),
    ('endotoxin ≤0.5 EU/mg', 'NMT 0.4 EU/mg', 'Endotoxin', True),
    ('endotoxin <0.5 EU/mg', '0.5 EU/mg', 'Endotoxin', False),
    ('at most 1 EU/mL endotoxin', 'NLT 0.2 EU/mL', 'Endotoxin', None),
    ('98% purity', '30mg', 'Net Content', None),
])
def test_direction_units_and_boundaries(criterion, value, field, passed):
    rows = evaluate(evidence(criterion, value, field))
    assert rows[0]['passed'] is passed


def test_incorrect_cited_model_verdict_is_never_accepted():
    data = evidence('98% purity', '95%', 'Purity')
    raw = json.dumps(dict(answer='Purity exceeded the guarantee.', sources=[1], support={'1': [1]}))
    with pytest.raises(IntentError, match='unverified_comparison'):
        interpret(raw, data)
    assert 'Purity missed' in render(evaluate(data))[0]


def test_conflicting_readings_and_policies_are_unverified():
    data = evidence('90% fill', '30 mg')
    data['notes'][2] = 'Shed GB3 guaranteed 95% fill.'
    assert evaluate(data)[0]['passed'] is None
    del data['notes'][2]
    data['reports'][0]['measurements'].append(dict(metric='Net Content', value='25 mg'))
    assert evaluate(data)[0]['passed'] is None


@pytest.mark.parametrize('note', [
    'Other GB3 guaranteed 90% fill.', 'Shed GB30 guaranteed 90% fill.',
    'Shed GB3 T30 guaranteed 90% fill.', 'Shed GB3 R10 guaranteed 90% fill.',
    'Shed GB3 did not guarantee 90% fill.', 'Shed GB3 guaranteed 90% fill if eligible.',
    'Shed GB3 guaranteed 90% fill for items that reached MOQ. T30 reached MOQ.',
    'Shed GB3 guaranteed 90–95% fill.', 'Shed GB3 proposed a guarantee of 90% fill.',
    'Shed GB3 guaranteed 90% fill. Except R30.',
    'Shed GB3 guaranteed 90% fill. This guarantee excludes R30.',
    'Shed GB3 guaranteed 90% fill. R30 was not eligible.',
    'Shed GB3 guaranteed 90% fill. Only T30 qualified.',
])
def test_unverified_terms_and_unrelated_products_are_excluded(note):
    data = evidence('90% fill', '30 mg')
    data['notes'][1] = note
    assert not evaluate(data)


def test_product_specific_guarantee_matches_label():
    data = evidence('90% fill', '27 mg')
    data['notes'][1] = 'Shed GB3 R30 guaranteed at least 90% fill.'
    assert evaluate(data)[0]['passed'] is True


@pytest.mark.parametrize('label,multi_unit', [('', False), ('0 mg', False), ('30 mg', True), ('30 iu', False)])
def test_fill_requires_single_valid_label(label, multi_unit):
    data = evidence('90% fill', '27 mg', label=label, multi_unit=multi_unit)
    assert evaluate(data)[0]['passed'] is None
