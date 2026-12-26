# ruff: noqa: F811
import json
import re
from unittest.mock import patch

import pytest

from app.bot_facts import publish, search_terms
from app import db
from app.models import NotificationConfig, PublicResult, User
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


def test_a_report_no_match_does_not_discard_the_notes_answer(app):
    from app.telegram_result_chat import current

    admin = User.query.one()
    publish(admin, 'Registration for Shed GB#3 closed on Friday.')
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            together(search(), response('openai', 'admin_facts', {'action': 'fact'})),
            response('openai', text='{"answer":"Registration closed on Friday.","sources":[1]}'),
        ]
        question = 'Do we have R30 results and when did registration close for Shed GB#3?'
        answer = ask('s', 'tg:1', question, mentioned=True)

    assert 'Registration closed on Friday.' in answer.text
    assert 'no published results' in answer.text
    workflow = {
        'chat': '-100', 'chat_type': 'group', 'thread': None, 'user': '1', 'private': False,
        'lookup': answer.lookup, 'context': answer.context, 'text': answer.text, 'links': [],
    }
    assert current(workflow)
    db.session.add(PublicResult(
        title='Retatrutide 30mg', created_by=admin.id, publication_status='published',
        tags=PublicResult.query.filter_by(title='Tirz 300').one().tags[:],
        item_results=[{'name': 'Reading', 'result': 'Published finding'}],
    ))
    db.session.commit()
    assert not current(workflow)


@pytest.mark.parametrize('include_report', [False, True])
def test_synthesis_can_use_all_six_relevant_notes(app, include_report):
    admin = User.query.one()
    checks = ['identity', 'purity', 'mass', 'endotoxin', 'appearance', 'labeling']
    for check in checks:
        publish(admin, f'Shed GB#3 testing covered {check}.')
    publish(admin, 'Other GB#3 testing covered moisture.')
    sources = list(range(1, 7))
    fact_tool = response('openai', 'admin_facts', {'action': 'fact'})
    summary = 'The testing covered identity, purity, mass, endotoxin, appearance and labeling.'
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            together(search(), fact_tool) if include_report else fact_tool,
            response('openai', text=json.dumps({
                'answer': summary,
                'sources': sources,
                'support': {str(key): [1] for key in sources},
            })),
        ]
        question = 'What did Shed GB#3 testing cover?'
        if include_report:
            question += ' Also show the T30 results.'
        answer = ask('s', 'u', question, mentioned=True)

    tool_outputs = [
        msg['output'] for msg in call.call_args.kwargs['input'] if msg.get('type') == 'function_call_output'
    ]
    assert {str(key) for key in sources}.issubset(json.loads(tool_outputs[-1]))
    assert 'moisture' not in tool_outputs[-1]
    assert summary in answer.text
    if include_report:
        assert '99.1%' in answer.text and answer.context['report_sources'] == sources
    else:
        assert answer.context['query']['cited'] == sources


def test_parallel_note_lookups_respect_the_shared_limit(app):
    admin = User.query.one()
    db.session.add(NotificationConfig(key='qa_limit_facts', value='3'))
    db.session.commit()
    for detail in [
        'Couriers collect samples.',
        'Couriers return forms.',
        'Warehouses receive boxes.',
        'Warehouses verify labels.',
        'Warehouses record receipts.',
    ]:
        publish(admin, detail)
    courier = response('openai', 'admin_facts', {'action': 'fact', 'semantic_terms': ['couriers']})
    warehouse = response('openai', 'admin_facts', {'action': 'fact', 'semantic_terms': ['warehouses']})
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            together(courier, warehouse),
            response('openai', text='{"answer":"Couriers collect samples.","sources":[1]}'),
        ]
        answer = ask('s', 'u', 'How does it work?', mentioned=True)

    outputs = [
        json.loads(msg['output'])
        for msg in call.call_args.kwargs['input']
        if msg.get('type') == 'function_call_output'
    ]
    assert [len(output) for output in outputs] == [2, 1]
    assert answer.text == 'Couriers collect samples.'


def test_general_definition_and_batch_policy_get_independent_note_lookups(app):
    admin = User.query.one()
    db.session.add(NotificationConfig(key='qa_limit_facts', value='2'))
    db.session.commit()
    publish(admin, 'Endotoxin can be measured using a dedicated assay.')
    publish(admin, 'Endotoxin is a bacterial component.')
    publish(admin, 'Shed GB#3 tested for endotoxin on qualifying items.')
    publish(admin, 'Other GB#3 tested for endotoxin on every item.')
    definition = response('openai', 'admin_facts', {
        'action': 'fact', 'fact_scope': 'general', 'terms': ['endotoxin'],
    })
    policy = response('openai', 'admin_facts', {'action': 'fact'})
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            together(definition, policy),
            response('openai', text=json.dumps({
                'answer': 'The batch tested for endotoxin on qualifying items. Endotoxin is a bacterial component.',
                'sources': [2, 3],
                'support': {'2': [1], '3': [1]},
            })),
        ]
        question = 'Did Shed GB#3 test qualifying items, and what is endotoxin?'
        answer = ask('s', 'u', question, mentioned=True)

    outputs = [
        json.loads(msg['output'])
        for msg in call.call_args.kwargs['input']
        if msg.get('type') == 'function_call_output'
    ]
    assert set(outputs[0]) == {'2'}
    assert set(outputs[1]) == {'3'}
    assert answer.context['query']['tags'] == ['shed gb 3']
    assert answer.context['query']['cited'] == [2, 3]


def test_explicit_mpe_uses_the_existing_coverage_index(app):
    publish(User.query.one(), 'M/P/E is shorthand for mass, purity and endotoxin.')
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            response('openai', 'admin_facts', {'action': 'fact', 'fact_scope': 'general'}),
            response('openai', text='{"answer":"It means mass, purity and endotoxin.","sources":[1]}'),
        ]
        answer = ask('s', 'u', 'What is M/P/E?', mentioned=True)

    assert answer.text == 'It means mass, purity and endotoxin.'
    assert answer.context['query']['cited'] == [1]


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


@pytest.mark.parametrize('native', [True, False])
def test_unconfirmed_product_guess_can_return_to_conversation(app, native):
    db.session.add(NotificationConfig(key='qa_instructions', value='Use one dry joke for harmless banter.'))
    db.session.commit()
    plan = search(terms=['moonwalk']) if native else response(
        'openai', text='{"action":"search","terms":["moonwalk"]}',
    )
    text = 'Only if you lead. My feet are in the cloud.'
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [plan, response('openai', text=json.dumps({
            'action': 'general', 'answer': text, 'topic': 'dancing',
        }))]
        answer = ask('s', 'u', 'Can I moonwalk with you?', mentioned=True)

    assert answer.text == text
    assert answer.context['query'] == {'action': 'general', 'topics': ['dancing']}
    assert 'can_answer_generally' in str(call.call_args.kwargs['input'])
    assert 'Use one dry joke' in call.call_args.kwargs['instructions']


@pytest.mark.parametrize('question, plan_terms, action', [
    ('Are there published results for Moonwalk?', ['moonwalk'], 'empty'),
    ('Are there R30 results for Shed GB#3?', [], 'general'),
])
def test_actual_report_requests_keep_the_verified_no_match(app, question, plan_terms, action):
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [search(terms=plan_terms), response('openai', text=json.dumps({
            'action': action, 'answer': 'A conversational guess.',
        }))]
        answer = ask('s', 'u', question, mentioned=True)

    assert 'no published results' in answer.text
    assert 'A conversational guess.' not in answer.text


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


def test_numeric_fact_retries_swapped_metrics_and_preserves_voice(app):
    db.session.add(NotificationConfig(key='qa_debug_replies', value='true'))
    db.session.commit()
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
            response('openai', text=json.dumps(dict(
                answer='The bar was 98% purity and 90% fill. A real nail-biter.',
                sources=[1], support={'1': [2]},
            ))),
        ]
        result = ask('s', 'u', 'What were the limits for Shed GB3?', mentioned=True)
        assert result.text == 'The bar was 98% purity and 90% fill. A real nail-biter.'
        assert 'Reply: model synthesis.' in result.debug
        assert call.call_count == 3 and 'tools' not in call.call_args.kwargs
        assert json.loads(call.call_args.kwargs['input'])['correction'] == 'incorrect_guarantee_metric'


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


@pytest.mark.parametrize('planner_available', [True, False])
def test_telegram_explains_qualified_report_reading_and_followup(app, planner_available):
    from app.telegram_result_chat import current, handle

    row = PublicResult(
        title='Test R20 #5',
        created_by=User.query.one().id,
        publication_status='published',
        item_results=[{'name': 'Endotoxin', 'result': 'NMT 0.05 EU/mL'}],
    )
    db.session.add(row)
    db.session.commit()
    chat = {'id': -100, 'type': 'supergroup'}
    config = {
        'qa_enabled': 'true',
        'telegram_bot_username': 'BotName',
        'builtin_publicresults_allow_non_private': 'true',
    }
    incorrect = compose('Endotoxin was less than 0.05 EU/mL.')
    first_turn = [search(interpret_results=False), incorrect, incorrect]
    if not planner_available:
        first_turn = [TimeoutError()]
    with (
        patch('app.result_chat.build_provider') as build,
        patch('app.telegram_result_chat.send_telegram_interactive_message', side_effect=[17, 18]) as send,
    ):
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            *first_turn,
            search(result_scope='displayed', interpret_results=True),
            compose('This is an upper bound.\n{report_1.measurement_1.meaning}'),
        ]
        assert handle({
            'chat': chat,
            'text': '@BotName What are the results for R20 and how do they look?',
            'entities': [{'type': 'mention', 'offset': 0, 'length': 8}],
        }, {'id': 1}, config, None)
        assert handle({
            'chat': chat,
            'text': 'What does that result mean?',
            'reply_to_message': {'message_id': 17},
        }, {'id': 1}, config, None)

    first, followup = send.call_args_list
    for delivered in (first, followup):
        text = delivered.args[1]
        workflow = delivered.kwargs['continuation']
        assert 'no more than 0.05 EU/mL' in text and 'NMT 0.05 EU/mL' in text
        assert 'less than 0.05 EU/mL' not in text
        assert workflow['context']['ids'] == [row.id] and current(workflow)
    assert 'This is an upper bound.' in followup.args[1]
    row.publication_status = 'pending'
    db.session.commit()
    assert not current(followup.kwargs['continuation'])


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


@pytest.mark.parametrize('question', ["Who's your deputy?", 'Who are your deputies?'])
def test_planner_can_ground_an_informal_question_in_public_notes(app, question):
    note = 'Wren and Juniper1 are your deputies and Finch is your courier.'
    publish(User.query.one(), note)
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            response('openai', 'admin_facts', {'action': 'fact'}),
            response('openai', text=json.dumps({
                'answer': 'Wren and Juniper1 are my deputies!',
                'sources': [1],
                'support': {'1': [1]},
            })),
        ]
        answer = ask('s', 'dc:1', question, mentioned=True)

    plan, synthesis = [call.kwargs for call in call.call_args_list]
    planner_input = next(message['content'] for message in plan['input'] if message['role'] == 'user')
    assert json.loads(planner_input)['context']['matches_public_note_vocabulary'] is True
    assert all(note not in message['content'] for message in plan['input'])
    evidence = next(msg for msg in synthesis['input'] if msg.get('type') == 'function_call_output')
    assert json.loads(evidence['output']) == {'1': [note]}
    assert answer.text == 'Wren and Juniper1 are my deputies!'


def test_failed_informal_synthesis_does_not_send_the_note_as_a_reply(app):
    publish(User.query.one(), 'Wren is your archivist and Finch is your courier.')
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [response('openai', 'admin_facts', {'action': 'fact'}), TimeoutError()]
        answer = ask('s', 'tg:1', "Who's your archivist?", mentioned=True)

    assert 'Please try again' in answer.text
    assert 'Wren' not in answer.text and 'Finch' not in answer.text
    assert answer.context['query']['cited'] == []


def test_planner_can_switch_from_an_unresolved_report_lookup_to_notes(app):
    publish(User.query.one(), 'Lantern is our nickname for the volunteer help desk.')
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            search(),
            response('openai', 'admin_facts', {'action': 'fact'}),
            response('openai', text=json.dumps({
                'answer': 'Lantern is what we call the volunteer help desk.',
                'sources': [1],
                'support': {'1': [1]},
            })),
        ]
        answer = ask('s', 'dc:1', 'What is Lantern?', mentioned=True)

    assert answer.text == 'Lantern is what we call the volunteer help desk.'
    assert call.call_count == 3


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
            '{"answer":"Unverified","sources":[999]}',
        ]
        answer = ask('s', 'tg:1', 'What is lab calibration?', mentioned=True)
        assert 'couldn’t verify' in answer.text
        assert note not in answer.text and 'Unverified' not in answer.text
        assert call.call_count == 3


@pytest.mark.parametrize('action', ['general', 'fact'])
def test_explaining_how_to_read_tests_can_continue_after_a_note_only_reply(app, action):
    note = 'M/P/E means mass, purity and endotoxin testing.'
    publish(User.query.one(), note)
    explanation = (
        'Mass checks agreement with the expected molecule. Purity describes the share of the detected signal '
        'attributed to it. Endotoxin uses its own units and acceptance criteria. Read each result separately '
        'and compare it with a criterion for that method and unit.'
    )
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            response('openai', 'admin_facts', {'action': 'fact', 'fact_scope': 'general'}),
            response('openai', text=json.dumps({'answer': note, 'sources': [1]})),
            response('openai', 'admin_facts', {'action': action, 'fact_scope': 'general', 'topic': 'coverage'}),
            response('openai', text=json.dumps({'answer': '', 'sources': [], 'background': explanation})),
        ]
        overview = ask('s', 'tg:1', 'What is M/P/E?', mentioned=True)
        remember('s', 17, overview)
        answer = ask('s', 'tg:1', 'How should I interpret M/P/E test results?', reply=17)

    assert answer.text == explanation and not answer.links
    assert answer.context['query']['cited'] == []
    assert note in str(call.call_args.kwargs['input'])
    assert call.call_count == 4


def test_batch_questions_cannot_use_the_general_explanation_fallback(app):
    publish(User.query.one(), 'M/P/E means mass, purity and endotoxin testing.')
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            response('openai', 'admin_facts', {'action': 'general', 'fact_scope': 'general', 'topic': 'coverage'}),
            response('openai', text='{"answer":"","sources":[]}'),
        ]
        answer = ask('s', 'tg:1', 'How should I interpret M/P/E test results for Shed GB#3?', mentioned=True)

    assert 'enough information in the public notes' in answer.text
    assert call.call_count == 2


@pytest.mark.parametrize('available_notes', [True, False])
def test_practical_conversation_can_answer_with_or_without_a_matching_note(app, available_notes):
    note = 'For ETH payments, double-check the recipient’s address.'
    if available_notes:
        publish(User.query.one(), note)
    guidance = (
        'Check whether Cash App offers ETH withdrawals on the recipient’s network for your account. '
        'Availability can vary. If it only offers Bitcoin, use a service that supports sending ETH.'
    )
    answer_text = 'The group’s payment note says to double-check the recipient’s address.' if available_notes else ''
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            response('openai', 'admin_facts', {'action': 'fact', 'topic': 'ETH transfers'}),
            response('openai', text=json.dumps({
                'answer': answer_text,
                'sources': [1] if available_notes else [],
                'support': {'1': [1]} if available_notes else {},
                'background': guidance,
            })),
        ]
        answer = ask('s', 'tg:1', 'How do I use Cash App to send ETH to an ETH address?', mentioned=True)

    assert answer.text == '\n\n'.join(filter(None, (answer_text, guidance)))
    assert answer.context['query']['cited'] == ([1] if available_notes else [])
    assert answer.context['query']['goal'] == 'ETH transfers'
    assert call.call_count == 2


def test_rejected_background_preserves_the_sourced_part_of_the_reply(app):
    note = 'For ETH payments, double-check the recipient’s address.'
    publish(User.query.one(), note)
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            response('openai', 'admin_facts', {'action': 'fact'}),
            response('openai', text=json.dumps({
                'answer': note, 'sources': [1], 'background': 'Send it to 0x123abc.',
            })),
        ]
        answer = ask('s', 'tg:1', 'What should I know about ETH payments?', mentioned=True)

    assert answer.text == note
    assert answer.context['query']['cited'] == [1]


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


def test_certificate_pages_do_not_request_findings(app):
    from app import db
    from app.models import NotificationConfig

    db.session.add(NotificationConfig(key='qa_limit_reports', value='2'))
    db.session.commit()
    with (
        patch('app.result_chat.build_provider') as build,
        patch('app.result_chat._reserve', return_value=True) as reserve,
    ):
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            response('openai', 'public_certificates', {
                'action': 'list', 'result_scope': 'catalog', 'interpret_results': True,
            }),
            compose('No measurements are shown.'),
            compose('No measurements are shown.'),
        ]
        first = ask('s', 'tg:1', 'List all certificates', mentioned=True)
        assert first.text.startswith('I found 2 certificates') and '1–2 of 4' in first.text
        assert not first.context['query'].get('interpret_results')
        # Replay a button issued before the fix as well.
        first.context['query']['interpret_results'] = True
        first.context['query']['lookups'] = ['admin_facts', 'public_certificates']
        remember('s', 1, first)
        last = ask('s', 'tg:1', reply=1, choice='page:2')
        assert last.text.startswith('I found 2 certificates') and '3–4 of 4' in last.text
        assert not last.choices and last.links
        assert sorted(first.context['ids'] + last.context['ids']) == [1, 2, 4, 5]
        assert call.call_count == reserve.call_count == 1


def test_batch_page_directory_only_links_visible_published_tags(app):
    from app import db
    from app.models import PublicResult, Tag
    from app.routes import apply_tags_to_record

    apply_tags_to_record(db.session.get(PublicResult, 3), 'Draft GB#2')
    apply_tags_to_record(db.session.get(PublicResult, 5), 'Shed GB#4, Testing')
    db.session.commit()
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            search(action='links', result_scope='tag_pages', tags=['GB']),
            search(action='links', result_scope='tag_pages', tags=['Shed']),
            search(action='links', result_scope='tag_pages'),
            search(action='links', result_scope='tag_pages', tags=['Testing']),
        ]
        directory = ask('s', 'tg:2', 'Can I get a list of GB results pages?', mentioned=True)
        labels = {name for name, _ in directory.links}
        assert labels == {'Shed GB#3', 'Other GB #3', 'Shed GB#4'}
        assert len(directory.links) == 3 and not directory.reports
        for name, url in directory.links:
            tag = Tag.query.filter_by(name=name).one()
            assert url == f'https://example.org/public-results/tag/{tag.id}'
        remember('s', 1, directory)
        shed = ask('s', 'tg:2', 'Just Shed please', reply=1)
        assert set(dict(shed.links)) == {'Shed GB#3', 'Shed GB#4'}
        tags = ask('other', 'dc:1', 'List tag pages', mentioned=True)
        assert set(dict(tags.links)) == labels | {'Testing'}
        testing = ask('new', 'dc:1', 'Show Testing pages', mentioned=True)
        assert list(dict(testing.links)) == ['Testing']
        assert call.call_count == 4


def test_batch_page_buttons_preserve_directory_and_visibility(app):
    from app import db
    from app.models import PublicResult, Tag
    from app.routes import apply_tags_to_record

    row = db.session.get(PublicResult, 5)
    apply_tags_to_record(row, ', '.join(f'Alpha GB#{n}' for n in range(1, 10)))
    db.session.commit()
    with patch('app.result_chat._complete') as call:
        call.return_value = '{"action":"links","result_scope":"tag_pages","tags":["Alpha"]}'
        first = ask('s', 'dc:1', 'List Alpha GB pages', mentioned=True)
        assert len(first.links) == 8 and first.choices == [('More pages', 'page:8')]
        remember('s', 1, first)
        last = ask('s', 'dc:1', reply=1, choice='page:8')
        assert list(dict(last.links)) == ['Alpha GB#9'] and not last.choices
        Tag.query.filter_by(name='Alpha GB#9').one().hidden_from_bots = True
        db.session.commit()
        withdrawn = ask('s', 'dc:1', reply=1, choice='page:8')
        assert not withdrawn.links and 'Alpha GB#9' not in withdrawn.text
        assert call.call_count == 1


def test_buy_page_aliases_and_subtypes(app):
    from app import db
    from app.models import PublicResult
    from app.routes import apply_tags_to_record

    apply_tags_to_record(
        db.session.get(PublicResult, 5),
        'Shed Group Buy #4, Shed Buy #5, Shed Flash Buy #3, Shed AirDrop, Testing',
    )
    db.session.commit()
    regular = {'Shed GB#3', 'Shed Group Buy #4', 'Shed Buy #5', 'Other GB #3'}
    all_buys = regular | {'Shed Flash Buy #3', 'Shed AirDrop'}
    broad = ['GB', 'Group Buy', 'Buy', 'Flash Buy', 'AirDrop', 'Air Drop']
    cases = [
        ('GB', broad, [], all_buys),
        ('group buys', broad, [], all_buys),
        ('buys', broad, [], all_buys),
        ('Shed buys', [f'Shed {t}' for t in broad], [], all_buys - {'Other GB #3'}),
        ('regular buys only', ['GB', 'Buy'], ['Flash Buy'], regular),
        ('Flash Buys', ['Flash Buy'], [], {'Shed Flash Buy #3'}),
        ('air drops', ['AirDrop', 'Air Drop'], [], {'Shed AirDrop'}),
        ('Shed buy #3', ['Shed GB #3'], [], {'Shed GB#3'}),
        ('Shed GB #5', ['Shed GB #5', 'Shed Buy #5'], [], {'Shed Buy #5'}),
        ('GB #3', ['GB #3'], [], {'Shed GB#3', 'Other GB #3'}),
    ]
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        for i, (term, filters, exclusions, expected) in enumerate(cases):
            call.return_value = search(
                action='links', result_scope='tag_pages', tags=filters, exclusions=exclusions
            )
            answer = ask(f'buy-{i}', f'tg:{i}', f'Results for {term}?', mentioned=True)
            assert set(dict(answer.links)) == expected, term
            assert not answer.reports
        assert call.call_count == len(cases)


def test_flash_buy_collection_links_once_for_multiple_products(app):
    from app import db
    from app.models import PublicResult, Tag
    from app.routes import apply_tags_to_record

    for title in ('R30 Flash Buy (08/2026)', 'T30 Flash Buy #4'):
        row = PublicResult(title=title, created_by=1)
        db.session.add(row)
        apply_tags_to_record(row, 'Flash Buy')
    db.session.commit()
    tag_id = Tag.query.filter_by(name='Flash Buy').one().id
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.return_value = search(action='links', result_scope='tag_pages', tags=['Flash Buy'])
        answer = ask('s', 'dc:1', 'What results are there for flash buys?', mentioned=True)
        assert answer.links == [('Flash Buy', f'https://example.org/public-results/tag/{tag_id}')]
        assert not answer.choices and '1–1 of 1' in answer.text
        assert call.call_count == 1


def test_directory_follows_model_selection_across_topic_changes(app):
    from app import db
    from app.models import PublicResult
    from app.routes import apply_tags_to_record

    apply_tags_to_record(db.session.get(PublicResult, 5), 'Flash Buy, AirDrop')
    db.session.commit()
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            search(action='links', result_scope='tag_pages', tags=['GB', 'AirDrop'], exclusions=['Flash Buy']),
            search(action='links', result_scope='tag_pages', continuation=True,
                   tags=['Flash Buy'], clear=['exclusions']),
            search(action='links', result_scope='tag_pages', tags=['GB']),
            search(interpret_results=False, tags=['Shed GB#3']),
        ]
        first = ask('s', 'tg:1', 'Show buys except Flash Buys', mentioned=True)
        assert set(dict(first.links)) == {'Shed GB#3', 'Other GB #3', 'AirDrop'}
        remember('s', 1, first)
        second = ask('s', 'tg:1', 'Forget GB#3. Show the ones we skipped.', reply=1)
        assert list(dict(second.links)) == ['Flash Buy']
        assert 'exclusions' in str(call.call_args.kwargs['input'])
        remember('s', 2, second)
        third = ask('s', 'tg:1', 'Just numbered GB pages', reply=2)
        assert set(dict(third.links)) == {'Shed GB#3', 'Other GB #3'}
        remember('s', 3, third)
        findings = ask('s', 'tg:1', 'What were the readings for T30 in Shed GB#3?', reply=3)
        assert '99.1%' in findings.text and '0.1 EU/mL' in findings.text
        assert call.call_count == 4


def test_explicit_reply_selects_older_pending_product_and_preserves_real_directory_requests(app):
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        directory = search(action='links', result_scope='tag_pages', tags=['GB #3'], terms=['GB #3'])
        call.side_effect = [
            clarify('Which batch?'), clarify('Which batch?'), directory,
            compose('Here are both readings.'), directory,
        ]
        scope = 'tg:1:2:3'
        remember(scope, 1, ask(scope, 'u', 'Check T30', mentioned=True))
        remember(scope, 2, ask(scope, 'u', 'Check Tirz 300', mentioned=True))
        assert ask('tg:1:2:4', 'u', 'Shed GB3', reply=1) is None
        assert ask('tg:9:2:3', 'v', 'Shed GB3', reply=1) is None
        result = ask(scope, 'u', 'Shed GB3', reply=1)
        assert set(result.context['ids']) == {1, 2}
        assert '300mg result' not in result.text
        history = json.loads(call.call_args.kwargs['input'])['conversation_newest_first']
        assert len(history) == 1 and history[0]['subject'].get('strength') == '30 mg', history
        links = ask(scope, 'u', 'Give me the GB #3 page links', reply=1)
        assert 'Public tag result pages' in links.text


def test_group_choice_reloads_only_selected_guarantees(app):
    publish(User.query.one(), 'Other GB#3 guaranteed 87% purity.')
    publish(User.query.one(), 'Shed GB#3 guaranteed 98% purity.')
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [search(action='compare'), clarify('Which group?'), compose('Here are the readings.')]
        first = ask('s', 'u', 'Did T30 from buy #3 meet the guarantees?', mentioned=True)
        assert set(dict(first.choices)) == {'Shed GB#3', 'Other GB #3'}
        remember('s', 1, first)
        result = ask('s', 'u', choice=dict(first.choices)['Shed GB#3'], reply=1)
        assert set(result.context['ids']) == {1, 2}
        payload = json.loads(call.call_args.kwargs['input'])
        assert '98%' in str(payload['notes']) and '87%' not in str(payload['notes'])
        assert 'guarantees' in payload['question']


def test_preview_retains_context_through_failed_turn(app):
    client = app.test_client()
    client.post('/login', data={'username': 'owner', 'password': 'secret'})
    url = '/admin/settings/result-analysis/assistant'

    def send(question, token=''):
        page = client.post(url, data=dict(action='test', question=question, conversation=token))
        return re.search('name="conversation" value="([^"]*)"', page.text)[1]

    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [clarify('Which batch?'), response('openai', text='{"action":"general"}'),
                            TimeoutError()]
        first = send('Check T30')
        assert first and send('Tell me a joke', first)


def test_missing_guarantee_rejects_uncited_claim(app):
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [search(), compose('It exceeded every guarantee.')]
        result = ask('s', 'u', 'Did T30 from Shed GB3 meet the guarantees?', mentioned=True)
        assert 'exceeded' not in result.text
        assert 'couldn’t verify' in result.text and '99.1%' in result.text


@pytest.mark.parametrize('placement,scope', [('title', 'product'), ('tag', 'batch'), ('both', 'product')])
@pytest.mark.parametrize('indexed', [False, True])
def test_named_buy_replaces_policy_batch_and_scopes_product_followup(app, placement, scope, indexed):
    from app.product_index import inventory
    from app.peptides import catalog
    from app.routes import apply_tags_to_record

    publish(User.query.one(), 'GB#6 guaranteed 98% purity and 90% fill.')
    sale = 'Shed Flashy Flash'
    rows = []
    for product in ('T30', 'R30'):
        title = product + (' - Shed Flashy Flash 10/2026' if placement != 'tag' else ' 10/2026')
        row = PublicResult(title=title, created_by=1)
        db.session.add(row)
        apply_tags_to_record(row, sale if placement != 'title' else 'Flash Buy')
        rows.append(row)
    db.session.commit()
    if indexed:
        inventory(catalog(), write=True)
        db.session.commit()
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            response('openai', 'admin_facts', dict(action='fact')),
            response('openai', text=json.dumps(dict(
                answer='They promised 98% purity and 90% fill.', sources=[1], support={'1': [1]}, background='',
            ))),
            search(terms=[sale], continuation=True, result_scope=scope, tags=['GB #6']),
            compose('Here are the readings.'),
            search(interpret_results=False),
            search(interpret_results=False, continuation=True, tags=['Shed GB3']),
            search(interpret_results=False, continuation=True),
        ]
        first = ask('s', 'u', 'What were the vendor guarantees for GB#6?', mentioned=True)
        assert first.context['query']['tags'] == ['gb 6']
        remember('s', 1, first)
        second = ask('s', 'u', 'How do the results look for the Shed Flashy Flash?', mentioned=True)
        assert set(second.context.get('ids', [])) == {r.id for r in rows}, second.text
        assert not second.context['query'].get('tags')
        remember('s', 2, second)
        third = ask('s', 'u', 'T30 Results?', mentioned=True)
        assert third.context['ids'] == [rows[0].id], third.text
        remember('s', 3, third)
        fourth = ask('s', 'u', 'T30 for Shed GB3?', mentioned=True)
        assert set(fourth.context['ids']) == {1, 2}
        remember('s', 4, fourth)
        assert ask('s', 'u', 'What about R30?', reply=2).context['ids'] == [rows[1].id]


@pytest.mark.parametrize('native', [True, False])
def test_named_buy_in_title_and_tag_do_not_inherit_old_product_or_report(app, native):
    from app.routes import apply_tags_to_record

    sale = 'North Star AirDrop'
    row = PublicResult(title='R30 - October', created_by=1)
    db.session.add(row)
    apply_tags_to_record(row, sale)
    db.session.add(PublicResult(title='R30 - North Star AirDrops', created_by=1))
    db.session.commit()
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        plan = dict(action='search', continuation=True, tags=[sale], interpret_results=False)
        call.side_effect = [
            search(report='endo', interpret_results=False),
            search(**plan) if native else response('openai', text=json.dumps(plan)),
            search(continuation=True, interpret_results=False),
        ]
        first = ask('s', 'u', 'T30 Endo from Shed GB3?', mentioned=True)
        assert first.context['ids'] == [2]
        remember('s', 1, first)
        second = ask('s', 'u', 'Results for North Star AirDrop?', mentioned=True)
        assert second.context.get('ids') == [row.id], second.text
        remember('s', 2, second)
        third = ask('s', 'u', 'T30 results across all batches?', mentioned=True)
        assert set(third.context['ids']) == {1, 2, 4}


@pytest.mark.parametrize('tag_only', [True, False])
def test_unmarked_event_uses_visible_labels_and_keeps_qualifiers(app, tag_only):
    from app.models import Tag
    from app.result_chat import _answer
    from app.routes import apply_tags_to_record

    event = 'Winter Weekend 3'
    row = PublicResult(title='T30' if tag_only else 'T30 - Winter Weekend 3', created_by=1)
    db.session.add(row)
    if tag_only:
        apply_tags_to_record(row, event)
    hidden = PublicResult(title='R30 - Winter Weekend 3', created_by=1)
    db.session.add(hidden)
    apply_tags_to_record(hidden, 'Hidden GB#3')
    db.session.add(PublicResult(title='R30 - Winter Weekend 30', created_by=1))
    db.session.commit()
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            search(interpret_results=False),
            search(terms=['Winter Weekend'], continuation=True, interpret_results=False),
        ]
        first = ask('s', 'u', 'Shed GB3 T30 results?', mentioned=True)
        remember('s', 1, first)
        second = ask('s', 'u', 'How did the Winter Weekend 3 results look?', mentioned=True)
        assert second.context.get('ids') == [row.id], second.text
        if tag_only:
            Tag.query.filter_by(name=event).one().hidden_from_bots = True
        else:
            row.publication_status = 'pending'
        db.session.commit()
        assert not _answer(second.lookup['query'], {}).context.get('ids')


def test_named_buy_followups_narrow_then_reopen_same_buy(app):
    from app.routes import apply_tags_to_record

    rows = []
    for product in ('T30', 'R30'):
        row = PublicResult(title=product + ' - Autumn Flash', created_by=1)
        db.session.add(row)
        apply_tags_to_record(row, 'Flash Buy')
        rows.append(row)
    db.session.add(PublicResult(title='T30 - Summer Flash Buy', created_by=1))
    db.session.commit()
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            search(result_scope='batch', tags=['Autumn Flash'], interpret_results=False),
            search(continuation=True, interpret_results=False),
            search(result_scope='other_in_batch', interpret_results=False),
        ]
        first = ask('s', 'u', 'What results came back for Autumn Flash?', mentioned=True)
        assert set(first.context.get('ids', [])) == {r.id for r in rows}
        remember('s', 1, first)
        second = ask('s', 'u', 'T30 from the same flash buy?', mentioned=True)
        assert second.context.get('ids') == [rows[0].id], second.text
        remember('s', 2, second)
        third = ask('s', 'u', 'What else was in that buy?', mentioned=True)
        assert third.context.get('ids') == [rows[1].id], third.text


@pytest.mark.parametrize('product_first', [True, False])
def test_clarify_product_and_named_buy_in_either_order(app, product_first):
    row = PublicResult(title='T30 - Winter Flash', created_by=1)
    db.session.add_all([row, PublicResult(title='R30 - Winter Flash', created_by=1)])
    db.session.commit()
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        if not product_first:
            call.return_value = search(interpret_results=False)
            remember('s', 1, ask('s', 'u', 'Tirz 300 from Shed GB3', mentioned=True))
        call.side_effect = [
            clarify('Which buy?' if product_first else 'Which product?'),
            search(continuation=True, terms=['Winter Flash']),
            compose('Here are the readings.'),
        ]
        prompt = ask('s', 'u', 'T30 results?' if product_first else 'Winter Flash results?', mentioned=True)
        remember('s', 2, prompt)
        answer = ask('s', 'u', 'Winter Flash' if product_first else 'T30', reply=2)
        assert answer.context.get('ids') == [row.id], answer.text


@pytest.mark.parametrize('limit', [2, 3])
def test_failed_fact_correction_respects_budget_and_uses_focused_fallback(app, limit):
    db.session.add(NotificationConfig(key='qa_limit_calls', value=str(limit)))
    publish(User.query.one(), 'Shed GB#3 had testing for MOQ items. The vendor guaranteed 98% purity and 90% fill.')
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        wrong = response('openai', text=json.dumps(dict(
            answer='You got 90% purity and 98% fill.', sources=[1], support={'1': [2]},
        )))
        call.side_effect = [response('openai', 'admin_facts', dict(action='fact')), wrong, wrong]
        result = ask('s', 'u', 'What are the guarantees for GB#3?', mentioned=True)
        assert result.text == 'The vendor guaranteed 98% purity and 90% fill.'
        assert result.context['query']['cited'] == [1]
        assert call.call_count == limit


def test_standalone_measured_reply_keeps_links_after_correction(app):
    row = db.session.get(PublicResult, 1)
    row.item_results = [{'name': 'Purity', 'result': '99.1%'}]
    db.session.get(PublicResult, 2).publication_status = 'pending'
    db.session.commit()
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        draft = 'Purity clocked in at 99.1%. Give that vial a raise.'
        call.side_effect = [search(), compose('Fill was 99.1%.'), compose(draft)]
        result = ask('s', 'u', 'How do the T30 results for Shed GB3 look?', mentioned=True)
        assert result.text == draft
        assert result.context['ids'] == [1] and len(result.links) == 2
        assert call.call_count == 3
        assert json.loads(call.call_args.kwargs['input'])['correction'] == 'unsupported_report_number'


@pytest.mark.parametrize('plan_kind', ['parallel', 'compare', 'results_only', 'legacy'])
@pytest.mark.parametrize('indexed', [False, True])
def test_named_sale_guarantees_from_title_without_batch_tag(app, plan_kind, indexed):
    from app.peptides import catalog
    from app.product_index import inventory
    from app.routes import apply_tags_to_record
    from app.telegram_result_chat import current

    admin = User.query.one()
    note = (
        'Shed Flashy Flash buy. Vendor guarantees >/= 98% purity and >/= 90% fill. '
        'Testing included: R20 M/P/E, T30 M/P/E with a M/P Variance Vial. Closed 10/21/2026.'
    )
    publish(admin, note)
    publish(admin, 'Black Friday Flash guarantees 99% purity and 95% fill.')
    publish(admin, 'Shed GB#6 guaranteed 97% purity and 85% fill.')
    publish(admin, 'Shed Flashy Flash 2 buy. Vendor guarantees 96% purity and 88% fill.')
    db.session.add(NotificationConfig(key='qa_limit_facts', value='1'))
    for title, mass, purity in (
        ('T30 - Shed Flashy Flash 10/2026', '31.27 mg', '99.84%'),
        ('Tirz 30 - Black Friday Flash (2026)', '36.3 mg (121.1 %)', '99.8 %'),
        ('T20 - Shed Flashy Flash 10/2026', '20 mg', '99.6%'),
    ):
        row = PublicResult(title=title, created_by=admin.id, item_results=[
            {'name': 'Identity', 'result': 'Tirzepatide'},
            {'name': 'Net Content', 'result': mass},
            {'name': 'Purity', 'result': purity},
            {'name': 'Endotoxin', 'result': '<0.05 EU/ml'},
        ])
        db.session.add(row)
        apply_tags_to_record(row, 'Tirz, Flash, M/P')
        if title.startswith('T30'):
            target = row
    db.session.commit()
    if indexed:
        inventory(catalog(), write=True)
        db.session.commit()
    question = 'how do the T30 results for Shed Flashy Flash look compared to the guarantees?'
    draft = 'Purity passed at 99.84% vs ≥98%. Fill cleared the bar at ≈104.23% vs ≥90%.'
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        plan = search(action='compare' if plan_kind == 'compare' else 'search', tags=['Flash'])
        if plan_kind in ('parallel', 'compare'):
            plan = together(plan, response('openai', 'admin_facts', dict(action='fact', terms=['guarantees'])))
        if plan_kind == 'legacy':
            plan = response('openai', text=json.dumps(dict(action='compare', lookups=['public_results', 'admin_facts'])))
        call.side_effect = [
            plan, response('openai', text=json.dumps(dict(answer=draft, sources=[1], support={'1': [2]}))),
        ]
        answer = ask('s', 'tg:1', question, mentioned=True)
        assert answer.context.get('ids') == [target.id], answer.text
        assert answer.context['query']['collection'] == 'shed flashy flash'
        assert answer.context['report_sources'] == [1]
        assert answer.text == draft
        assert list(dict(answer.links)) == [target.title]
        assert call.call_count == 2
        evidence = str(call.call_args.kwargs['input'])
        assert 'Black Friday' not in evidence and 'GB#6' not in evidence
        assert 'verified_comparisons' in evidence and '104.23%' in evidence
        remember('s', 1, answer)
        call.side_effect = [search(interpret_results=False)]
        assert ask('s', 'tg:1', 'T20 results?', reply=1).context['ids'] == [row.id]
    workflow = dict(chat='-100', chat_type='group', thread=None, user='1', private=False,
                    lookup=answer.lookup, text=answer.text, context=answer.context,
                    links=[list(link) for link in answer.links])
    assert current(workflow)
    target.title = 'T30 - Other Flash'
    db.session.commit()
    assert not current(workflow)


def test_named_sale_policy_followup_ignores_similar_notes_and_stale_batch(app):
    from app.routes import apply_tags_to_record

    admin = User.query.one()
    buy = PublicResult(title='R30 - North Star AirDrop 09/2026', created_by=admin.id, item_results=[
        {'name': 'Purity', 'result': '97.2%'}, {'name': 'Actual (mg)', 'result': '29.1'},
    ])
    db.session.add(buy)
    apply_tags_to_record(buy, 'AirDrop, Reta')
    db.session.add(NotificationConfig(key='qa_limit_facts', value='1'))
    publish(admin, 'North Star AirDrop guarantees 99% purity and 95% fill.')
    publish(admin, 'Other North Star AirDrop guarantees 90% purity and 90% fill.')
    publish(admin, 'North Star AirDrop 2 guarantees 91% purity and 92% fill.')
    publish(admin, 'Shed GB3 guaranteed 89% purity and 85% fill.')
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            search(interpret_results=False),
            response('openai', 'admin_facts', dict(action='fact', continuation=True)),
            response('openai', text=json.dumps(dict(
                answer='The minimums were 99% purity and 95% fill.', sources=[1], support={'1': [1]},
            ))),
            search(continuation=True), TimeoutError(),
        ]
        remember('s', 1, ask('s', 'u', 'T30 results in Shed GB3?', mentioned=True))
        policy = ask('s', 'u', 'What are the guarantees for North Star AirDrop?', reply=1)
        assert policy.context['query']['cited'] == [1]
        assert policy.context['query']['collection'] == 'north star airdrop'
        assert not policy.context['query']['tags']
        remember('s', 2, policy)
        follow = ask('s', 'u', 'Did R30 meet those guarantees?', reply=2)
        assert follow.context['ids'] == [buy.id]
        assert 'Purity missed (97.2% vs ≥99%)' in follow.text
        assert 'Fill met (97.00% vs ≥95%)' in follow.text
        assert follow.context['report_sources'] == [1]


@pytest.fixture
def sale_policies(app):
    admin = User.query.one()
    for body in (
        'Unrelated public note.',
        '$65 and under group buy. Vendor guarantees are >98% Purity and >90% Fill. '
        'Opened 12/24/2026 and Closes 01/01/2027. Testing included in cost is M/P/E with LCMS, '
        'and a M/P Variance Vial.',
        'Shed Group Buy #6 (GB#6). Vendor YuanTai(YT), guarantees >/= 98% Purity and >/= 90% Fill. '
        'Testing included in cost is M/P at Nexora Labs (with LCMS and 2 variance vials) '
        'and Endos at BT Labs. Closed 12/12/2026.',
        'Shed Flashy Flash buy. Vendor guarantees >/= 98% purity and >/= 90% fill. '
        'Testing included: R20 M/P/E, T30 M/P/E with a M/P Variance Vial. Closed 10/21/2026.',
    ):
        publish(admin, body)


@pytest.mark.parametrize('path', ['offline', 'action_only', 'general', 'native', 'mixed'])
def test_telegram_sale_policy_isolated_on_fallback(sale_policies, path):
    from app.telegram_result_chat import handle

    mention = '@shed_admin_bot'
    message = {
        'chat': {'id': -100, 'type': 'supergroup'},
        'text': mention + ' what are the guarantees for Shed Flashy Flash?',
        'entities': [{'type': 'mention', 'offset': 0, 'length': len(mention)}],
    }
    config = {'qa_enabled': 'true', 'telegram_bot_username': 'shed_admin_bot',
              'builtin_publicresults_allow_non_private': 'true'}
    plan = response('openai', 'admin_facts', {'action': 'fact', 'terms': ['guarantees']})
    if path == 'mixed':
        plan = together(search(result_scope='batch'), plan)
    elif path == 'offline':
        plan = TimeoutError()
    elif path == 'action_only':
        plan = response('openai', text='{"action":"fact"}')
    elif path == 'general':
        plan = response('openai', text='{"action":"general","topic":"guarantees"}')
    with (
        patch('app.result_chat.build_provider') as build,
        patch('app.telegram_result_chat.send_telegram_interactive_message', return_value=7) as send,
    ):
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [plan, TimeoutError()]
        assert handle(message, {'id': 1}, config, None)
        assert send.call_args.args[1] == 'Vendor guarantees >/= 98% purity and >/= 90% fill.'
        query = send.call_args.kwargs['continuation']['context']['query']
        assert query['facts'] == query['cited'] == [4]
        assert query['collection'] == 'shed flashy flash'
        if path != 'offline':
            supplied = str(call.call_args.kwargs['input'])
            assert 'Shed Flashy Flash buy' in supplied
            assert 'YuanTai' not in supplied and 'under group buy' not in supplied


@pytest.mark.parametrize('offline', [False, True])
def test_guarantee_fallback_replaces_prior_sale_and_never_borrows_other_limits(sale_policies, offline):
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create

        def ask_policy(question, reply=None):
            if offline:
                call.side_effect = [TimeoutError()]
            else:
                call.side_effect = [
                    response('openai', 'admin_facts', dict(action='fact', continuation=True, tags=['GB#6'])),
                    TimeoutError(),
                ]
            return ask('s', 'u', question, reply=reply, mentioned=True)

        numbered = ask_policy('What are the guarantees for Shed GB6?')
        assert numbered.context['query']['cited'] == [3]
        remember('s', 1, numbered)
        sale = ask_policy('What are the guarantees for Shed Flashy Flash?', 1)
        assert sale.context['query']['cited'] == [4] and 'YuanTai' not in sale.text
        remember('s', 2, sale)
        other = ask_policy('What are the guarantees for the $65 and under group buy?', 2)
        assert other.context['query']['cited'] == [2]
        assert other.text == 'Vendor guarantees are >98% Purity and >90% Fill.'
        remember('s', 3, other)
        missing = ask_policy('What are the guarantees for Summer Flash?', 3)
        assert '%' not in missing.text and not missing.context['query']['facts']
        assert ask_policy('What were the guarantees for that buy?', 2).context['query']['cited'] == [4]


def test_named_sale_policy_rejects_other_buy_citation_and_retries_with_same_note(sale_policies):
    answer = 'Shed Flashy Flash guaranteed at least 98% purity and at least 90% fill.'
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            response('openai', text='{"action":"fact"}'),
            response('openai', text=json.dumps(dict(
                answer='YuanTai guaranteed 98% purity and 90% fill.', sources=[3], support={'3': [2]},
            ))),
            response('openai', text=json.dumps(dict(answer=answer, sources=[4], support={'4': [2]}))),
        ]
        result = ask('s', 'u', 'What are the guarantees for Shed Flashy Flash?', mentioned=True)
        assert result.text == answer
        assert result.context['query']['cited'] == [4]
        payload = json.loads(call.call_args.kwargs['input'])
        assert payload['correction'] == 'invalid_fact_sources'
        assert payload['collection'] == 'shed flashy flash'
        assert list(payload['notes']) == ['4']
        remember('s', 1, result)
        call.side_effect = [TimeoutError()]
        followup = ask('s', 'u', 'What were their guarantees?', reply=1)
        assert followup.context['query']['cited'] == [4]


@pytest.mark.parametrize('question,parallel', [
    ('What about retatrutide?', True),
    ('And R20?', False),
    ('How did the Reta look?', True),
    ('What about the retatrutide results from that buy?', True),
])
def test_product_switch_keeps_verified_sale_comparison(sale_policies, question, parallel):
    from app.assistant_plan import GUARANTEE_GOAL

    tirz = PublicResult(title='T30 - Shed Flashy Flash', created_by=1, item_results=[
        {'name': 'Purity', 'result': '99.84%'}, {'name': 'Net Content', 'result': '31.27 mg'},
    ])
    reta = PublicResult(title='Reta 20mg - Shed Flashy Flash', created_by=1, item_results=[
        {'name': 'Purity', 'result': '99.8 %'}, {'name': 'Net Content', 'result': '20.8 mg (103.9 %)'},
    ])
    db.session.add_all([tirz, reta, PublicResult(title='Reta 20mg - Black Friday Flash', created_by=1)])
    db.session.commit()
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [search(), TimeoutError()]
        first = ask('s', 'u', 'Did the T30 from Shed Flashy Flash meet the guarantees?', mentioned=True)
        assert first.context['report_sources'] == [4]
        remember('s', 1, first)
        plan = search(interpret_results=True)
        if parallel:
            plan = together(
                search(interpret_results=True, terms=['retatrutide'], tags=['shed flashy flash'],
                       topic='compare retatrutide readings with applicable guarantees for the named Flash sale'),
                response('openai', 'admin_facts', dict(
                    action='fact', result_scope='tag_pages', terms=['shed flashy flash'],
                    semantic_terms=['guarantee', 'criteria'], topic='guarantees for the named Flash sale',
                )),
            )
        draft = 'Purity passed at 99.8% vs ≥98%. Fill cleared the bar at 103.90% vs ≥90%.'
        call.side_effect = [plan, response('openai', text=json.dumps(dict(
            answer=draft, sources=[4], support={'4': [2]},
        ))) if parallel else TimeoutError()]
        result = ask('s', 'u', question, mentioned=True)
        assert result.context['ids'] == [reta.id]
        query = result.context['query']
        assert query['goal'] == GUARANTEE_GOAL
        assert query['note_ids'] == result.context['report_sources'] == [4]
        assert query['collection'] == 'shed flashy flash' and query.get('strength') != '30 mg'
        if parallel:
            assert result.text == draft
            assert result.reply_source == 'model synthesis'
        else:
            assert 'Fill met (103.90% vs ≥90%)' in result.text
        evidence = str(call.call_args.kwargs['input'])
        assert 'verified_comparisons' in evidence and 'YuanTai' not in evidence
        assert 'Black Friday' not in evidence and '31.27' not in evidence
        remember('s', 2, result)
        call.side_effect = [search(interpret_results=False)]
        raw = ask('s', 'u', 'Just the raw T30 results?', mentioned=True)
        assert raw.context['query'].get('goal') != GUARANTEE_GOAL
        assert 'report_sources' not in raw.context


@pytest.mark.parametrize('retry', [False, True])
def test_plain_findings_exclude_incidental_policy_lookup(sale_policies, retry):
    from app.routes import apply_tags_to_record

    row = PublicResult(title='T30 - Shed Flashy Flash 10/2026', created_by=1, item_results=[
        {'name': 'Identity', 'result': 'Tirzepatide'},
        {'name': 'Net Content', 'result': '31.27 mg'},
        {'name': 'Purity', 'result': '99.84%'},
        {'name': 'Endotoxin', 'result': '<0.05 EU/ml'},
    ])
    db.session.add(row)
    apply_tags_to_record(row, 'Tirz, Flash, M/P')
    db.session.commit()
    plan = together(
        search(compounds=[dict(name='tirzepatide', span='30 mg')], include_variants=True,
               interpret_results=True, strength='30 mg', tags=['Flashy Flash'], terms=['Flashy Flash'],
               topic='Find T30 results for Flashy Flash'),
        response('openai', 'admin_facts', dict(
            action='general', result_scope='product', terms=['Flashy Flash', 'T30'],
            semantic_terms=['T30', 'result code', 'test label'], topic='Interpret T30 meaning for Flashy Flash lookup',
        )),
    )
    draft = ('Tirzepatide brought a little extra. Net content was 31.27 mg. '
             'Purity was 99.84%. Endotoxin was less than 0.05 EU/mL.')
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        invalid = response('openai', text=json.dumps(dict(answer=draft, sources=[58], support={})))
        call.side_effect = [plan, *([invalid] if retry else []), compose(draft)]
        trace = {}
        result = ask('s', 'u', 'What were the T30 results for Flashy Flash?', mentioned=True, trace=trace)
        assert result.context['ids'] == [row.id]
        assert result.context['query']['note_ids'] == []
        assert result.reply_source == 'model synthesis' and result.text == draft
        assert result.links and trace['usage']['fallbacks'] == 0
        assert call.call_count == 2 + int(retry)
        for request in call.call_args_list[1:]:
            data = request.kwargs
            assert 'Vendor guarantees' not in str(data['input'])
            assert data['text']['format']['schema']['properties']['sources']['maxItems'] == 0
        if retry:
            assert json.loads(call.call_args.kwargs['input'])['correction'] == 'invalid_report_sources'
