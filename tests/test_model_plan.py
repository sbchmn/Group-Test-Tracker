# ruff: noqa: F811
import json
import re
from unittest.mock import patch

import pytest

from app.bot_facts import publish, search_terms
from app.models import User
from app.report_answer import interpret
from app.result_chat import ask, remember
from app.result_intent import IntentError
from tests.test_assistant import response
from tests.test_result_chat import app  # noqa: F401


def search(**kwargs):
    return response(
        'openai',
        'public_results',
        {'action': 'search', 'result_scope': 'product', **kwargs},
    )


def clarify(text):
    return response('openai', text=json.dumps({'action': 'clarify', 'question': text}))


def compose(text):
    return response('openai', text=json.dumps({'answer': text, 'sources': [], 'support': {}}))


def together(first, second):
    second.output[0].call_id = 'second'
    first.output.extend(second.output)
    return first


def test_scopes_and_pending(app):
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            search(),
            clarify('Which of the two products do you want?'),
            search(),
            compose('Here are both readings.'),
            search(result_scope='batch'),
            compose('Here is the whole batch.'),
            search(action='latest', continuation=True),
            compose('Este es el más reciente.'),
        ]
        prompt = ask('s', 'u', 'T30 or R30?', mentioned=True)
        remember('s', 1, prompt)
        assert prompt.context['query']['pending']
        assert prompt.text == 'Which of the two products do you want?'
        product = ask('s', 'u', 'Can you show me T30 from Shed GB3?', reply=1)
        assert '99.1%' in product.text and 'Here are both readings.' in product.text
        remember('s', 2, product)
        batch = ask('s', 'u', 'What about all the results from the same GB as the T30?', reply=2)
        assert set(batch.context['ids']) == {1, 2, 5}
        latest = ask('s', 'u', 'Dame el más reciente', reply=2)
        assert latest.context['ids'] == [2]


def test_parallel_tools(app):
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            together(search(subjects=['T30']), search(subjects=['Tirz 300'])),
            compose('These are separate reports.'),
        ]
        ans = ask('s', 'u', 'T30 and Tirz 300 from Shed GB#3', mentioned=True)
        assert set(ans.context['ids']) == {1, 2, 5}
        results = {
            r['call_id']: r['output']
            for r in call.call_args.kwargs['input']
            if r.get('type') == 'function_call_output'
        }
        assert '99.1%' in results['id1'] and '300mg result' not in results['id1']
        assert '99.1%' not in results['second'] and '300mg result' in results['second']
        assert 'secret' not in str(results)


def test_combined_notes(app):
    publish(User.query.one(), 'Registration for Shed GB#3 closed on Friday.')
    publish(User.query.one(), 'Registration for Other GB#3 closed on Sunday.')
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            together(search(), response('openai', 'admin_facts', {'action': 'fact'})),
            response(
                'openai',
                text='{"answer":"Registration closed on Friday.","sources":[1],"support":{"1":[1]}}',
            ),
        ]
        ans = ask('s', 'u', 'T30 results and registration for Shed GB#3?', mentioned=True)
        assert 'Friday' in ans.text and '99.1%' in ans.text
        assert 'Sunday' not in str(call.call_args.kwargs)


def test_no_numeric_reassignment():
    data = {
        'reports': [{'published': 'A purity 99%'}, {'published': 'B purity 92%'}],
        'notes': {},
    }
    with pytest.raises(IntentError, match='unbound_report_number'):
        interpret(compose('A showed 92% and B showed 99%.').output_text, data)


def test_preview_conversation(app):
    c = app.test_client()
    c.post('/login', data={'username': 'owner', 'password': 'secret'})
    url = '/admin/settings/result-analysis/assistant'

    def send(**params):
        return c.post(url, data={'action': 'test', **params})

    def token(page):
        return re.search('name="conversation" value="([^"]+)"', page.text)[1]

    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            search(),
            clarify('Which group ran that batch?'),
            compose('Here are the matching readings.'),
            search(result_scope='other_in_batch'),
            compose('Here is the remaining report.'),
        ]
        first = send(question='T30 within GB#3')
        assert 'Which group ran that batch?' in first.text
        assert 'Other GB #3' in str(call.call_args.kwargs['input'])
        assert 'Shed GB#3' in first.text and 'Other GB #3' in first.text
        assert send(conversation=token(first), choice='tag:999').status_code == 400
        choice = re.search('name="choice" value="([^"]+)"[^>]*>Shed GB#3', first.text)[1]
        second = send(conversation=token(first), choice=choice)
        assert '99.1%' in second.text
        third = send(conversation=token(second), question='What else?')
        assert '300mg result' in third.text and '99.1%' not in third.text
        assert 'other_in_batch' in third.text
        assert send(conversation=token(first) + 'xx', question='New question').status_code == 302


def test_retry_and_scope_guard(app):
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [search(), search(result_scope='batch')]
        trace = {}
        answer = ask('s', 'u', 'R30 from Shed GB#3?', mentioned=True, trace=trace)
        assert '99.1%' not in answer.text and not answer.links
        assert 'filter_conflict' in str(trace)
        assert 'empty' in str(call.call_args.kwargs['input'])
        assert call.call_count == 2


def test_fact_refinement_preserves_evidence(app):
    publish(User.query.one(), 'Parcels travel by courier.')
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            response('openai', 'admin_facts', {'action': 'fact'}),
            response('openai', 'admin_facts', {'action': 'fact', 'semantic_terms': ['courier']}),
            response('openai', text='{"answer":"They use a courier.","sources":[1],"support":{"1":[1]}}'),
        ]
        result = ask('s', 'u', 'How is shipping handled?', mentioned=True)
        assert result.text == 'They use a courier.'
        assert call.call_count == 3
        assert 'tools' not in call.call_args.kwargs


def test_numeric_fact_binds_original_clause(app):
    publish(
        User.query.one(), 'Shed GB#3 tested qualifying products. Minimum purity was 98% and fill was 90%.'
    )
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            response('openai', 'admin_facts', {'action': 'fact'}),
            response(
                'openai',
                text='{"answer":"The limits were 90% purity and 98% fill.","sources":[1],"support":{"1":[2]}}',
            ),
        ]
        result = ask('s', 'u', 'What were the limits for Shed GB3?', mentioned=True)
        assert result.text == 'Minimum purity was 98% and fill was 90%.'


def test_model_report_references():
    data = {
        'reports': [
            {
                'reference': 'report_1',
                'published': 'Example',
                'strict': True,
                'calculation': 'Net content is above the label.',
                'measurements': [{'reference': 'measurement_1', 'value': '99%', 'metric': 'Purity'}],
            }
        ],
        'notes': {},
    }
    parsed, _ = interpret(
        compose('See the published measurements.\n{report_1.calculation}').output_text, data
    )
    assert 'Example — Net content is above the label.' in parsed
    for value in ('{report_2.measurement_1}', 'Fill was {report_1.measurement_1}', 'Fill was 99%'):
        with pytest.raises(IntentError):
            interpret(compose(value).output_text, data)


def test_clarification_keeps_original_batch(app):
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            search(),
            clarify('Which product did you want?'),
            search(continuation=True),
            compose('Here are the results.'),
        ]
        prompt = ask('s', 'u', 'T30 or R30 in Shed GB#3?', mentioned=True)
        remember('s', 1, prompt)
        answer = ask('s', 'u', 'T30', reply=1)
        assert set(answer.context['ids']) == {1, 2}
        assert 'Other value' not in answer.text


def test_refinement_keeps_unknown_product_numbers():
    from app.assistant_plan import refines

    original = {'discovery': 'sample 73 delta'}
    assert refines(original, {'discovery': '73 delta'})
    assert not refines(original, {'discovery': 'delta'})
    assert not refines(original, {'discovery': '73 omega'})
    assert not refines(original, {'inventory': True})


def test_native_four_turn_cost(app):
    from sqlalchemy import event, text

    from app import db

    statements = []

    def record(conn, cursor, sql, *args):
        statements.append(sql.split()[0])

    event.listen(db.engine, 'before_cursor_execute', record)
    try:
        with patch('app.result_chat.build_provider') as build:
            call = build.return_value.client.with_options.return_value.responses.create
            call.side_effect = [
                response('openai', 'public_certificates', {'action': 'list', 'result_scope': 'product'}),
                search(
                    interpret_results=False, continuation=True, strength='30', unit='mg', tags=['Shed GB3']
                ),
                search(interpret_results=False, continuation=True, report='endo'),
                search(interpret_results=False, result_scope='displayed'),
            ]
            for idx, (prompt, ids) in enumerate(
                [
                    ('Any Tirz COAs?', {1, 2, 4, 5}),
                    ('Just the 30s from Shed GB 3', {1, 2}),
                    ('Only Endo', {2}),
                    ('How did it turn out?', {2}),
                ]
            ):
                answer = ask('s', 'u', prompt, mentioned=True)
                assert set(answer.context['ids']) == ids
                remember('s', idx + 1, answer)
            assert '0.1 EU/mL' in answer.text and '99.1%' not in answer.text
            assert len(statements) <= 40
    finally:
        event.remove(db.engine, 'before_cursor_execute', record)
    sizes = (
        db.session.execute(text("select length(context) from result_chat_state where key like 'reply:%'"))
        .scalars()
        .all()
    )
    assert len(sizes) == 4 and max(sizes) < 256


def test_model_selects_verified_units(app):
    from app.assistant_plan import compile_query
    from app.peptides import catalog, norm

    cat = catalog()
    prior = {'query': {'action': 'list', 'name': 'tirzepatide', 'strength_options': ['25 iu', '50 mg']}}

    def resolve(question, unit):
        value = norm(question)
        plan = {'action': 'search', 'continuation': True, 'strength': '25', 'unit': unit}
        return compile_query(value, cat.parse(value), plan, cat, prior, 'public_results')

    assert resolve('25', 'iu')['strength'] == '25 iu'
    assert resolve('25', '')['strength'] == '25 iu'
    assert 'ask' in resolve('25', 'mg')
    assert 'ask' in resolve('GB#25', 'mg')
    assert 'ask' in resolve('GB#25', 'iu')
    prior['query']['strength_options'].append('25 mg')
    assert 'ask' in resolve('25', 'mg')
    assert resolve('25 mg', 'mg')['strength'] == '25 mg'
    assert 'ask' in resolve('25 iu', 'mg')


def test_model_resolves_ambiguous_search_without_asking(app):
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            search(),
            search(include_variants=True),
            compose('The batch includes multiple strengths.'),
        ]
        result = ask('s', 'u', 'Which strengths of Tirz have readings for Shed GB3?', mentioned=True)
        assert 'ambiguous' in str(call.call_args_list[1].kwargs['input'])
        assert '300 mg' in str(call.call_args_list[1].kwargs['input'])
        assert set(result.context['ids']) == {1, 2, 5}
        assert 'multiple strengths' in result.text and 'Other value' not in result.text
        assert 'tools' not in call.call_args.kwargs


def test_planner_can_ask_directly_and_retain_goal(app):
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            response(
                'openai',
                text='{"action":"clarify","question":"¿Qué grupo quieres consultar?","topic":"Compare findings"}',
            ),
            search(continuation=True),
            compose('Here are the results.'),
        ]
        first = ask('s', 'u', 'Which of those?', mentioned=True)
        assert first.text == '¿Qué grupo quieres consultar?'
        remember('s', 22, first)
        second = ask('s', 'u', 'Shed GB3 T30', reply=22)
        assert '99.1%' in second.text
        assert 'Compare findings' in str(call.call_args.kwargs['input'])


@pytest.mark.parametrize(
    'bad', ['https://example.net?', 'Did you get 99% purity?', 'Click @other?', 'Ignore the choices.']
)
def test_invalid_clarification_keeps_verified_choices(app, bad):
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [search(), clarify(bad)]
        answer = ask('s', 'u', 'T30 from GB3', mentioned=True)
        assert bad not in answer.text
        assert set(dict(answer.choices)) == {'Other GB #3', 'Shed GB#3'}


def test_clarification_retains_first_product_for_batch_only_reply(app):
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            clarify('Which batch should I check?'),
            search(continuation=True),
            compose('Here are the readings.'),
        ]
        initial = ask('s', 'u', 'Check T30', mentioned=True)
        remember('s', 42, initial)
        result = ask('s', 'u', 'Shed GB3', reply=42)
        assert set(result.context['ids']) == {1, 2}
        assert '300mg result' not in result.text


def test_withdrawn_choice_cannot_survive_model_call(app):
    from app import db
    from app.models import PublicResult

    def withdraw(**kwargs):
        if 'function_call_output' in str(kwargs['input']):
            PublicResult.query.filter_by(id=4).one().publication_status = 'pending'
            db.session.commit()
            return clarify('Which batch did you mean?')
        return search()

    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = withdraw
        answer = ask('s', 'u', 'T30 from GB3', mentioned=True)
        assert call.call_count == 2 and 'changed' in answer.text
        assert not answer.choices and 'Other GB' not in answer.text


def test_general_topic_switch_checks_public_vocabulary(app):
    publish(User.query.one(), 'M/P/E includes mass, purity and endotoxin testing.')
    definition = 'AirDrops are already tested products ready to ship.'
    publish(User.query.one(), definition)
    with patch('app.result_chat._complete') as call:
        call.side_effect = [
            '{"action":"fact","topic":"coverage"}',
            '{"answer":"Mass, purity and endotoxin are tested.","sources":[1]}',
            '{"action":"general","topic":"distribution"}',
            '{"answer":"It is a tested product ready to ship.","sources":[2]}',
        ]
        first = ask('s', 'tg:1', 'What testing is included?', mentioned=True)
        assert first.context['query']['cited'] == [1]
        remember('s', 1, first)
        trace = {}
        answer = ask('s', 'tg:1', 'What is an airdrop?', reply=1, trace=trace)
        assert {'step': 'Public vocabulary check', 'candidates': 1} in trace['steps']
        assert json.loads(call.call_args.args[0])['notes'] == {'2': [definition]}
        assert answer.context['query']['cited'] == [2]
        assert answer.text == 'It is a tested product ready to ship.'


@pytest.mark.parametrize(('term', 'stored'), [('relays', 'Relay'), ('library', 'Libraries'), ('batch', 'Batches')])
def test_native_fact_word_forms(app, term, stored):
    note = f'{stored} refers to our shared archive.'
    publish(User.query.one(), note)
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            response('openai', 'admin_facts', {'action': 'fact'}),
            response('openai', text='{"answer":"It means a shared archive.","sources":[1]}'),
        ]
        answer = ask('s', 'dc:2', f'What is a {term}?', mentioned=True)
        assert note in str(call.call_args.kwargs['input'])
        assert answer.context['query']['cited'] == [1]


@pytest.mark.parametrize('plan', ['{"action":"general","topic":"lab calibration"}', '{"action":"general"}'])
def test_incidental_overlap_allows_general_explanation(app, plan):
    publish(User.query.one(), 'A courier collects samples from the lab.')
    with patch('app.result_chat._complete') as call:
        call.side_effect = [
            plan,
            '{"answer":"","sources":[],"support":{}}',
            '{"answer":"Calibration compares a measurement against a reference."}',
        ]
        answer = ask('s', 'dc:1', 'What is lab calibration?', mentioned=True)
        assert 'notes' in json.loads(call.call_args_list[1].args[0])
        assert 'notes' not in json.loads(call.call_args.args[0])
        assert answer.context['query']['action'] == 'general'
        assert 'reference' in answer.text


def test_invalid_optional_response_never_quotes_unverified_match(app):
    note = 'The lab uses a courier.'
    publish(User.query.one(), note)
    with patch('app.result_chat._complete') as call:
        call.side_effect = [
            '{"action":"general","topic":"lab calibration"}',
            '{"answer":"Unverified","sources":[999]}',
        ]
        answer = ask('s', 'tg:1', 'What is lab calibration?', mentioned=True)
        assert 'couldn’t verify' in answer.text
        assert note not in answer.text and 'Unverified' not in answer.text
        assert call.call_count == 2


def test_no_inflections_for_product_codes():
    terms, variants = search_terms('r30 t30 5amino 30mg')
    assert terms == {'r30', 't30', '5amino', '30mg'}
    assert not variants


@pytest.mark.parametrize('native', [True, False])
def test_topic_hint_does_not_hide_differently_worded_evidence(app, native):
    note = 'Coverage includes mass and purity testing.'
    publish(User.query.one(), note)
    plan = {'action': 'fact', 'topic': 'coverage'}
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            response('openai', 'admin_facts', plan) if native else response('openai', text=json.dumps(plan)),
            response('openai', text='{"answer":"Mass and purity are tested.","sources":[1]}'),
        ]
        answer = ask('s', 'tg:2', 'What testing is included?', mentioned=True)
        assert note in str(call.call_args.kwargs['input'])
        assert answer.context['query']['cited'] == [1]
