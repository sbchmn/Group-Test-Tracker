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


@pytest.mark.parametrize('draft', [
    'Purity missed at 99.90% vs ≥98%.',
    'Purity never met the bar at 99.90% vs ≥98%.',
    'Purity passed at 99.90% vs ≤98%.',
    'Purity passed at 99.90% vs >98%.',
    'Purity passed at 99.90 mg vs ≥98%.',
    'Purity passed at 99.90% vs ≥98%. Fill passed too.',
    'Purity passed at 99.90% vs ≥98%. It failed.',
    'Purity passed at 99.90% vs ≥98%. See https://example.org.',
])
def test_comparison_rejects_wrong_verdict_bound_unit_and_extra_claims(draft):
    data = evidence('98% purity', '99.90%', 'Purity')
    raw = json.dumps(dict(answer=draft, sources=[1], support={'1': [1]}))
    with pytest.raises(IntentError):
        interpret(raw, data, checks=evaluate(data))


def test_comparison_uses_the_actual_policy_sentence():
    data = evidence('98% purity', '99.90%', 'Purity')
    data['notes'][1] += ' There were 98 participants.'
    draft = 'Purity came in at 99.90%, clearing the 98% minimum. Give that vial a medal.'
    for index in (1, 2):
        raw = json.dumps(dict(answer=draft, sources=[1], support={'1': [index]}))
        if index == 1:
            assert interpret(raw, data, checks=evaluate(data)) == (draft, [1])
        else:
            with pytest.raises(IntentError, match='invalid_note_support'):
                interpret(raw, data, checks=evaluate(data))


def test_report_prose_keeps_products_and_bounds_separate():
    data = evidence('98% purity', '99.90%', 'Purity', title='Sample A')
    other = evidence('98% purity', 'NMT 0.05 EU/mL', 'Endotoxin', title='Sample B')['reports'][0]
    other['reference'] = 'report_2'
    data['reports'].append(other)
    draft = 'Sample A\nPurity was 99.90%.\nSample B\nEndotoxin was no more than 0.05 EU/mL.'
    assert interpret(json.dumps(dict(answer=draft)), data) == (draft, [])
    for change in (('Sample A', 'Sample B'), ('no more than', 'less than'), ('EU/mL', 'EU/mg'),
                   ('Purity', 'Fill'), ('99.90%', '99.90 mg')):
        with pytest.raises(IntentError):
            interpret(json.dumps(dict(answer=draft.replace(*change))), data)


@pytest.mark.parametrize('draft', [
    'At most 98% purity and 90% fill.',
    'Purity≤98% and fill≥90%.',
    'At least -98% purity and 90% fill.',
    'At least 90% purity and 98% fill.',
    'Greater than 98% purity and 90% fill.',
    'At least 98% purity.',
    'At least 98% purity and 90 mg fill.',
])
def test_policy_rejects_modified_limits(draft):
    from app.answer_validation import policy

    note = 'Vendor guaranteed 98% or greater purity and 90% or greater fill.'
    with pytest.raises(IntentError):
        policy(draft, note, note)


def test_mixed_verdict_uses_verified_numbers_and_keeps_the_models_wording():
    data = evidence('98% purity and 90% fill', '95.0%', 'Purity')
    data['reports'][0]['measurements'].append(
        dict(metric='Net content', value='27 mg', reference='measurement_2')
    )
    draft = 'Purity missed at 95.0% vs ≥98%. Fill passed by a whisker at 90.00% vs ≥90%.'
    raw = json.dumps(dict(answer=draft, sources=[1], support={'1': [1]}))
    assert interpret(raw, data, checks=evaluate(data)) == (draft, [1])


def test_partial_page_cannot_claim_a_whole_batch_pass():
    data = evidence('98% purity', '99.90%', 'Purity', title='Example A', page={'total': 4})
    checks = evaluate(data)
    assert checks[0]['grouped']
    draft = 'Purity passed at 99.90% vs ≥98%.'
    raw = json.dumps(dict(answer=draft, sources=[1], support={'1': [1]}))
    with pytest.raises(IntentError, match='unbound_comparison'):
        interpret(raw, data, checks=checks)
    assert render(checks)[0].startswith('Example A\n')


def test_report_prose_can_use_explicit_units_from_the_column():
    data = evidence('90% fill', '31.51', 'Actual (mg)')
    draft = 'Net content came in at 31.51 mg.'
    assert interpret(json.dumps(dict(answer=draft)), data) == (draft, [])
    data['reports'][0]['measurements'][0]['metric'] = 'Actual'
    with pytest.raises(IntentError):
        interpret(json.dumps(dict(answer=draft)), data)


@pytest.mark.parametrize('note', [
    'Other Winter Flash buy. Vendor guarantees 98% purity.',
    'Winter Flash 2 buy. Vendor guarantees 98% purity.',
    'Flash buy. Vendor guarantees 98% purity.',
    'Shed GB#3 guaranteed 98% purity. See Winter Flash.',
    'Winter Flash buy. Vendor guarantees 98% purity. Except R30.',
    'Winter Flash buy. T30 guaranteed 98% purity.',
])
def test_named_sale_does_not_borrow_a_guarantee(note):
    data = evidence('98% purity', '99%', 'Purity', collection='winter flash')
    data['reports'][0]['batches'] = []
    data['notes'][1] = note
    assert not evaluate(data)


@pytest.mark.parametrize('value,expected', [
    ('20.8 mg (103.9 %)', '103.90% vs ≥90%'),
    ('20.80mg (104%)', '104.00% vs ≥90%'),
    ('20.8 mg (83.2%)', None),
    ('20.8 mg (103.9% purity)', None),
    ('20.8 mg (≥103.9%)', None),
    ('<20.8 mg (103.9%)', None),
    ('20.8 mg/mL (103.9%)', None),
])
def test_reported_fill_percent_must_be_consistent_with_printed_mass(value, expected):
    data = evidence('90% fill', value, 'Net Content', label='20 mg')
    data['reports'][0]['measurements'] *= 2
    check, = evaluate(data)
    if expected:
        assert check['passed'] and check['detail'] == expected
    else:
        assert check['passed'] is None
    data['reports'][0]['multi_unit'] = True
    assert evaluate(data)[0]['passed'] is None
