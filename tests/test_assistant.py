# ruff: noqa: F811  (shared pytest application fixture)
import json
import os
from types import SimpleNamespace as Obj
from unittest.mock import patch
from uuid import uuid4

import pytest

from app import db
from app.assistant_runtime import LIMITS, active
from app.bot_facts import publish
from app.models import NotificationConfig, ResultChatState, User
from app.result_chat import ask, remember
from tests.test_result_chat import app  # noqa: F401


def response(provider, name=None, args=None, text=''):
    usage = Obj(input_tokens=120, output_tokens=30)
    if provider == 'anthropic':
        block = Obj(type='tool_use', id='id1', name=name, input=args) if name else Obj(type='text', text=text)
        return Obj(content=[block], usage=usage)
    if provider == 'xai':
        calls = [Obj(id='id1', function=Obj(name=name, arguments=json.dumps(args)))] if name else []
        return Obj(choices=[Obj(message=Obj(content=text, tool_calls=calls))], usage=usage)
    calls = [Obj(type='function_call', call_id='id1', name=name, arguments=json.dumps(args))] if name else []
    return Obj(output=calls, output_text=text, usage=usage)


@pytest.mark.parametrize('provider', ['openai', 'anthropic', 'xai'])
def test_native_round_trip(app, provider):
    publish(User.query.one(), 'Shed GB#3 registration closed on Friday.')
    trace = {}
    with (
        patch('app.result_chat.provider_config', return_value={'name': provider, 'model': 'test'}),
        patch('app.result_chat.build_provider') as build,
    ):
        client = build.return_value.client.with_options.return_value
        call = {
            'openai': client.responses.create,
            'anthropic': client.messages.create,
            'xai': client.chat.completions.create,
        }[provider]
        call.side_effect = [
            response(provider, 'public_results', {'action': 'search', 'interpret_results': True}),
            response(provider, 'admin_facts', {'action': 'fact'}),
            response(
                provider,
                text='{"answer":"The reports show different readings. Registration closed on Friday.","sources":[1],"support":{"1":[1]}}',
            ),
        ]
        answer = ask(
            'a',
            'u',
            'How do the T30 results from Shed GB3 look and when did registration close?',
            mentioned=True,
            trace=trace,
        )
        assert 'Friday' in answer.text and '99.1%' in answer.text
        assert trace['usage']['tools'] == 2 and trace['usage']['calls'] == 3
        assert trace['usage']['input'] == 360 and trace['usage']['fallbacks'] == 0
        assert 'tools' not in call.call_args.kwargs
        assert '99.1%' in str(call.call_args_list[1].kwargs)
        assert 'Friday' in str(call.call_args.kwargs)
        assert 'id1' in str(call.call_args.kwargs)
        assert 'Read the whole message for tone and stakes' not in str(call.call_args_list[0].kwargs)
        assert 'Read the whole message for tone and stakes' in str(call.call_args.kwargs)
        assert not any(word in str(call.call_args_list) for word in ['secret', 'Other value', 'Hidden'])
        assert active.get() is None


@pytest.mark.parametrize(('question', 'reply'), [
    (
        'My lab sample wants my cat to be its taste tester. Is that a problem?',
        'Your cat is a terrible lab instrument. Taste tells you nothing reliable about the sample, and if the cat '
        'actually ate any, the vet gets the next word.',
    ),
    ('I swallowed a lab sample and feel dizzy.', 'Seek urgent medical help and tell them what you swallowed.'),
    ('Did my shadow get called for jury duty?', 'It showed up late and claimed it was following someone.'),
])
def test_conversation_gets_proportionate_tone_and_operator_style(app, question, reply):
    guidance = 'Use dry humor for clear banter and a direct tone for credible harm.'
    db.session.add(NotificationConfig(key='qa_instructions', value=guidance))
    db.session.commit()
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            response('openai', text='{"action":"general"}'),
            response('openai', text=json.dumps({'answer': reply})),
        ]
        answer = ask('s', 'tg:1', question, mentioned=True)

    planning = call.call_args_list[0].kwargs['instructions']
    composing = call.call_args.kwargs['instructions']
    assert 'joke, hypothetical or personal anecdote' in planning
    assert guidance not in planning
    assert guidance in composing and 'carry that voice through the reply' in composing
    assert 'facts themselves' in composing and 'proportionate to the facts given' in composing
    assert 'let the bit' in composing and 'a playful reply can be the whole answer' in composing
    assert 'the same voice as the banter' in composing
    assert 'Be casual and playful' not in composing and 'slightly loopy regular' not in composing
    assert answer.text == reply


@pytest.mark.parametrize('topic', ['', 'possible exposure'])
def test_general_product_mention_does_not_add_incidental_notes(app, topic):
    note = 'Shed GB#3 included purity testing for Tirzepatide.'
    publish(User.query.one(), note)
    reply = ('The lab sink is fired from the tasting panel. If you actually swallowed any, '
             'contact Poison Control for advice.')
    trace = {}
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            response('openai', text=json.dumps({'action': 'general', 'topic': topic})),
            response('openai', text=json.dumps({'answer': reply})),
        ]
        answer = ask('s', 'tg:1', 'What about my Tirzepatide that the lab sink dared me to taste?',
                     mentioned=True, trace=trace)

    assert answer.text == reply and answer.context['query']['action'] == 'general'
    assert call.call_count == 2 and trace['usage']['fallbacks'] == 0
    assert all(step['step'] != 'Retrieved public notes' for step in trace['steps'])
    assert note not in str(call.call_args_list)


def test_semantic_lookup_and_no_persisted_prompt(app, tmp_path):
    path = tmp_path / 'usage'
    app.config['ASSISTANT_USAGE_PATH'] = str(path)
    publish(User.query.one(), 'Parcels travel by courier.')
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            response('openai', 'admin_facts', {'action': 'fact', 'semantic_terms': ['courier', 'parcels']}),
            response('openai', text='{"answer":"They travel by courier.","sources":[1],"support":{"1":[1]}}'),
        ]
        answer = ask('a', 'u', 'What shipping method is used?', mentioned=True)
        assert answer.text == 'They travel by courier.'
        assert 'shipping' not in path.read_text() and 'courier' not in path.read_text()
        assert ResultChatState.query.filter(ResultChatState.key.startswith('reply:')).count() == 0


def test_admin_preview(app, tmp_path):
    app.config['ASSISTANT_USAGE_PATH'] = str(tmp_path / 'usage')
    url = '/admin/settings/result-analysis/assistant'
    c = app.test_client()
    assert c.get(url).status_code == 302
    c.post('/login', data={'username': 'owner', 'password': 'secret'})
    assert url in c.get('/admin/settings/result-analysis').text
    fields = {key: val[1] for key, val in LIMITS.items()}
    values = dict(action='save', guidance='Speak plainly.', debug_replies='true',
                  price_input='2', price_output='5', **fields)
    assert c.post(url, data={**values, 'tools': 7}).status_code == 400
    assert c.post(url, data=values).status_code == 302
    assert NotificationConfig.query.filter_by(key='qa_debug_replies').one().value == 'true'
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.return_value = response('openai', 'public_results', {'action': 'search'})
        result = c.post(
            url,
            data={
                'action': 'test',
                'question': 'T30 from Shed GB3',
                'include': '99.1%',
                'exclude': '0.1 EU/mL',
            },
        )
        assert 'no-store' in result.headers['Cache-Control']
        assert 'Speak plainly.' not in call.call_args.kwargs['instructions']
        assert 'GTM debug' not in result.text
        assert '99.1%' in result.text and 'Pass' in result.text and 'Fail' in result.text
        assert '$0.00039' in result.text and 'secret' not in result.text
        assert not ResultChatState.query.filter(ResultChatState.key.startswith('reply:')).count()


@pytest.mark.parametrize(('raw', 'status', 'stop_reason', 'shape'), [
    ('planner-output-marker', 'completed', None, 'non_json_text'),
    ('{"action":"general"} planner-output-marker', 'completed', None, 'extra_text_after_json'),
    ('{"action":"planner-output-marker', 'incomplete', 'max_output_tokens', 'incomplete_json'),
    ('{"action"; "planner-output-marker"}', 'completed', None, 'malformed_json'),
])
def test_invalid_plan_recovers_local_notes_without_sending_style_examples_to_planner(
    app, raw, status, stop_reason, shape,
):
    note = 'Pine and Cedar are my coaches, and Ash is my scorekeeper.'
    publish(User.query.one(), note)
    guidance = 'Example: Tell the user a joke about Pine and Cedar.'
    db.session.add(NotificationConfig(key='qa_instructions', value=guidance))
    db.session.commit()
    reply = 'Pine and Cedar. Apparently it takes a committee to teach me to stretch.'
    trace = {}
    planned = response('openai', text=raw)
    planned.status = status
    planned.incomplete_details = Obj(reason=stop_reason)

    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            planned,
            response('openai', text=json.dumps({
                'answer': reply, 'sources': [1], 'support': {'1': [1]}, 'background': '',
            })),
        ]
        answer = ask('s', 'tg:1', "Who's your coach?", mentioned=True, trace=trace)

    first, second = call.call_args_list
    assert guidance not in first.kwargs['instructions'] and guidance in second.kwargs['instructions']
    assert json.loads(second.kwargs['input'])['notes'] == {'1': [note]}
    assert answer.text == reply and answer.context['query']['cited'] == [1]
    assert trace['steps'][-1]['step'] == 'Delivery'
    assert trace['steps'][-1]['reply_source'] == 'model synthesis'
    assert trace['usage']['calls'] == 2 and trace['usage']['tools'] == 0
    fallback = next(step for step in trace['steps'] if step['step'] == 'Fallback')
    completion = next(step for step in trace['steps'] if step['step'] == 'Planner completion')
    assert fallback['reason'] == 'invalid_json' and fallback['response_shape'] == shape
    assert fallback['characters'] == len(raw)
    assert completion['status'] == status and completion['stop_reason'] == stop_reason
    assert 'planner-output-marker' not in json.dumps(trace)


@pytest.mark.parametrize('debug', [True, False])
def test_reply_debug_projects_safe_lookup_and_fallback_steps(app, debug):
    from app.telegram_result_chat import handle

    publish(User.query.one(), 'Shed GB#3 registration closed on Friday. Unrelated note text.')
    db.session.add(NotificationConfig(key='qa_debug_replies', value=str(debug).lower()))
    db.session.add(NotificationConfig(key='qa_instructions', value='Private style marker.'))
    db.session.commit()
    with (
        patch('app.result_chat.build_provider') as build,
        patch('app.telegram_result_chat.send_telegram_interactive_message', return_value='17') as send,
    ):
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [response('openai', 'admin_facts', {'action': 'fact'}), TimeoutError('raw-error-marker')]
        assert handle({
            'chat': {'id': -100, 'type': 'supergroup'},
            'text': '@BotName When did Shed GB#3 registration close?',
            'entities': [{'type': 'mention', 'offset': 0, 'length': 8}],
        }, {'id': 1}, {'qa_enabled': 'true', 'telegram_bot_username': 'BotName'}, None)

    body = send.call_args.args[1]
    workflow = send.call_args.kwargs['continuation']
    assert 'Friday' in body and 'GTM debug' not in workflow['text']
    if debug:
        footer = body.split('\n\nGTM debug\n', 1)[1]
        assert 'Model requested public notes.' in footer
        assert 'Notes selected: #1.' in footer
        assert 'Fallback: provider timeout.' in footer
        assert 'Reply: GTM rendered public notes directly.' in footer
        assert 'Notes used: #1.' in footer
        assert 'Unrelated note text' not in footer
        assert 'Private style marker' not in footer and 'raw-error-marker' not in footer
    else:
        assert body == workflow['text']


def test_invalid_tools_and_limits(app):
    db.session.add(NotificationConfig(key='qa_limit_calls', value='1'))
    db.session.commit()
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.return_value = response('openai', 'private_groups', {'action': 'search'})
        trace = {}
        ask('a', 'u', 'T30 from Shed GB3', mentioned=True, trace=trace)
        assert trace['usage']['fallbacks'] == 1 and not trace['usage']['tools']
        call.return_value = response(
            'openai', 'public_results', {'action': 'search', 'interpret_results': True}
        )
        result = ask('a', 'u', 'How do the T30 results from Shed GB3 look?', mentioned=True, trace={})
        assert call.call_count == 2 and '99.1%' in result.text


@pytest.mark.parametrize('cache', ['sql', 'offline', 'redis'])
def test_bounded_history(app, cache):
    if cache == 'redis':
        if not os.getenv('TEST_CERTIFICATE_REDIS_URI'):
            pytest.skip('Needs Redis')
        app.config.update(
            ASSISTANT_REDIS_URL=os.environ['TEST_CERTIFICATE_REDIS_URI'], ASSISTANT_CACHE_NAMESPACE=uuid4().hex
        )
    if cache == 'offline':
        app.config['ASSISTANT_REDIS_URL'] = 'redis://127.0.0.1:1'
    with patch('app.result_chat._parse') as parse:
        parse.return_value = {'action': 'search'}
        for i, q in enumerate(['T30 from Shed GB3', 'Tirz 300']):
            answer = ask('tg:1:2:3', 'u', q, mentioned=True)
            remember('tg:1:2:3', i + 1, answer)
        parse.return_value = {'action': 'search', 'history_index': 2}
        answer = ask('tg:1:2:3', 'u', 'Back to the earlier one, what were the readings?', mentioned=True)
        history = parse.call_args.kwargs['hints']['recent_newest_first']
        assert len(history) == 2 and '99.1%' not in str(history)
        assert '99.1%' in answer.text and '300mg result' not in answer.text
        ask('tg:1:2:4', 'u', 'What about that?', mentioned=True)
        assert not parse.call_args.kwargs['hints']['recent_newest_first']


def test_text_only_provider_retries_only_explicit_rejection(app):
    class NoTools(Exception):
        status_code = 400

    db.session.add(NotificationConfig(key='qa_instructions', value='Use this voice in conversation.'))
    db.session.commit()
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [NoTools('Tools unsupported'), response('openai', text='{"action":"search"}')]
        trace = {}
        answer = ask('a', 'u', 'T30 from Shed GB3', mentioned=True, trace=trace)
        assert '99.1%' in answer.text and call.call_count == 2
        assert 'tools' not in call.call_args.kwargs
        assert 'Use a lookups array' in call.call_args.kwargs['instructions']
        assert 'Use this voice in conversation' not in call.call_args.kwargs['instructions']
        assert trace['usage']['missing_usage'] == 1


def test_openai_retries_request_rejection_without_json_mode(app):
    class BadRequestError(Exception):
        status_code = 400
        body = {'error': {'param': 'input', 'type': 'invalid_request_error', 'message': 'provider error body'}}

    trace = {}
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            BadRequestError('JSON mode unsupported with tools: provider error body'),
            response('openai', text='{"action":"general"}'),
            response('openai', text='{"answer":"I don’t have access to your location."}'),
        ]
        answer = ask('s', 'tg:1', 'Where am I?', mentioned=True, trace=trace)

    first, second, _ = (request.kwargs for request in call.call_args_list)
    assert first.pop('text') == {'format': {'type': 'json_object'}}
    assert first == second
    assert answer.text == 'I don’t have access to your location.'
    fallback = next(step for step in trace['steps'] if step['step'] == 'Fallback')
    assert fallback['retry'] == 'without_json_mode'
    assert fallback['http_status'] == 400 and fallback['provider_param'] == 'input'
    assert fallback['provider_code'] == 'invalid_request_error'
    assert 'provider error body' not in str(trace)


@pytest.mark.parametrize(('question', 'expected'), [
    ('Where am I?', 'I couldn’t answer that right now. Please try again.'),
    ('T30 from Shed GB3', '99.1%'),
])
def test_provider_rejection_preserves_only_grounded_local_fallback(app, question, expected):
    class BadRequestError(Exception):
        status_code = 400

    trace = {}
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = BadRequestError('provider error body')
        answer = ask('s', 'tg:1', question, mentioned=True, trace=trace)

    assert expected in answer.text
    assert call.call_count == 2
    assert 'text' not in call.call_args.kwargs and 'tools' in call.call_args.kwargs
    assert 'provider error body' not in str(trace)


def test_openai_json_mode_instruction_is_in_planner_input(app):
    def complete(**request):
        if request.get('text') == {'format': {'type': 'json_object'}}:
            instruction, payload = request['input']
            assert instruction['role'] == 'developer'
            assert 'JSON' in instruction['content']
            assert payload['role'] == 'user'
            assert json.loads(payload['content'])['question'] == 'Where am I?'
            assert 'tools' in request
            return response('openai', text='{"action":"general"}')
        assert isinstance(request['input'], str) and 'tools' not in request
        return response('openai', text='{"answer":"I don’t have access to your location."}')

    trace = {}
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = complete
        answer = ask('s', 'tg:1', 'Where am I?', mentioned=True, trace=trace)

    assert answer.text == 'I don’t have access to your location.'
    assert call.call_count == 2 and trace['usage']['fallbacks'] == 0


@pytest.mark.parametrize('valid_plan', [True, False])
def test_general_knowledge_reaches_composer_without_local_evidence(app, valid_plan):
    style = 'Keep it friendly and concise.'
    db.session.add(NotificationConfig(key='qa_instructions', value=style))
    db.session.commit()
    plan = '{"action":"general"}' if valid_plan else 'I can answer that.'
    reply = {'answer': 'Bangkok is the capital of Thailand.'}
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [response('openai', text=plan), response('openai', text=json.dumps(reply))]
        answer = ask('s', 'tg:1', 'What the capital of Thailand?', mentioned=True)

    planner, composer = (request.kwargs for request in call.call_args_list)
    assert planner['instructions'].startswith('You are GTM\'s lookup planner.')
    assert 'conversational assistant' not in planner['instructions'] and style not in planner['instructions']
    assert planner['text'] == {'format': {'type': 'json_object'}}
    assert style in composer['instructions'] and 'tools' not in composer
    assert 'outcome' not in json.loads(composer['input'])
    assert answer.text == reply['answer']
    assert answer.context['query']['action'] == 'general'


def test_invalid_planner_still_checks_explicit_requests_for_public_results(app):
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [response('openai', text='I can look.'),
                            response('openai', text='{"action":"empty"}')]
        answer = ask('s', 'tg:1', 'Any published results for Skylark?', mentioned=True)

    assert answer.status == 'empty' and 'skylark' in answer.text
    assert json.loads(call.call_args.kwargs['input'])['outcome']['status'] == 'empty'


def test_invalid_planner_without_recovery_budget_does_not_report_a_product_miss(app):
    db.session.add(NotificationConfig(key='qa_limit_calls', value='1'))
    db.session.commit()
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.return_value = response('openai', text='I can answer that.')
        answer = ask('s', 'tg:1', 'What the capital of Thailand?', mentioned=True)

    assert answer.text == 'I couldn’t answer that right now. Please try again.'
    call.assert_called_once()


def test_expiry_disable_and_tool_cap(app):
    db.session.add_all(
        [
            NotificationConfig(key='qa_limit_messages', value='0'),
            NotificationConfig(key='qa_limit_tools', value='1'),
        ]
    )
    db.session.commit()
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.return_value = response('openai', 'public_results', {'action': 'search'})
        answer = ask('a', 'u', 'T30 from Shed GB3', mentioned=True)
        remember('a', 1, answer)
        assert ask('a', 'u', 'what about that?', reply=1) is None
        call.return_value.output.extend(response('openai', 'admin_facts', {'action': 'fact'}).output)
        trace = {}
        ask('a', 'u', 'T30 from Shed GB3', mentioned=True, trace=trace)
        assert trace['usage']['tools'] == 0 and trace['usage']['fallbacks'] == 1
        assert 'tool_budget' in str(trace)


def test_admin_trace_fact_and_report(app, tmp_path):
    app.config['ASSISTANT_USAGE_PATH'] = str(tmp_path / 'usage')
    publish(User.query.one(), 'Shed GB#3 registration closed on Friday.')
    c = app.test_client()
    c.post('/login', data={'username': 'owner', 'password': 'secret'})
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        plan = response('openai', 'public_results', {'action': 'search'})
        other = response('openai', 'admin_facts', {'action': 'fact'})
        other.output[0].call_id = 'id2'
        plan.output.extend(other.output)
        call.side_effect = [
            plan,
            response(
                'openai', text='{"answer":"Registration closed on Friday.","sources":[1],"support":{"1":[1]}}'
            ),
        ]
        page = c.post(
            '/admin/settings/result-analysis/assistant',
            data={'action': 'test', 'question': 'How do T30 results from Shed GB3 look?'},
        )
        assert 'Retrieved published reports' in page.text and 'Friday' in page.text and '99.1%' in page.text
        assert 'Other value' not in page.text


@pytest.mark.parametrize(
    'reason',
    [
        'report_token_limit',
        'report_content_filter',
        'report_refusal',
        'empty_report_response',
        'invalid_report_json',
    ],
)
def test_report_format_failures_keep_local_results(app, reason, caplog):
    result = response('openai', text='sensitive-marker')
    if reason in ('report_token_limit', 'report_content_filter'):
        result.status = 'incomplete'
        result.incomplete_details = Obj(
            reason='max_output_tokens' if reason == 'report_token_limit' else 'content_filter'
        )
    elif reason == 'report_refusal':
        result.output = [Obj(type='message', content=[Obj(type='refusal', refusal='sensitive-marker')])]
    elif reason == 'empty_report_response':
        result.output_text = ''
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            response('openai', 'public_results', {'action': 'search', 'interpret_results': True}),
            result, result,
        ]
        answer = ask('a', 'u', 'How do the T30 results from Shed GB3 look?', mentioned=True)
        assert '99.1%' in answer.text and '0.1 EU/mL' in answer.text and answer.links
        assert 'sensitive-marker' not in caplog.text + answer.text
        assert f'reason={reason}' in caplog.text
        assert call.call_args_list[0].kwargs['text'] == {'format': {'type': 'json_object'}}
        fmt = call.call_args.kwargs['text']['format']
        assert fmt['type'] == 'json_schema' and fmt['strict']
        assert fmt['schema']['properties']['support']['required'] == []


def test_strict_report_support_and_fences():
    from app.report_answer import interpret, openai_format
    from app.result_intent import IntentError

    data = {'notes': {7: 'Registration ended Friday.', 8: 'Another note.'}, 'reports': []}
    fmt = openai_format(data['notes'])
    assert fmt['schema']['properties']['support']['required'] == ['7', '8']
    assert fmt['schema']['properties']['sources']['items']['enum'] == [7, 8]
    assert fmt['schema']['properties']['support']['properties']['7']['items'] == {'type': 'integer'}
    payload = {'answer': 'Registration ended Friday.', 'sources': [7], 'support': {'7': [1], '8': []}}
    raw = json.dumps(payload)
    assert interpret('```json\n' + raw + '\n```', data) == (payload['answer'], [7])
    with pytest.raises(IntentError, match='invalid_report_json'):
        interpret('Extra text ' + raw, data)
    payload['support']['7'] = []
    with pytest.raises(IntentError, match='invalid_note_support'):
        interpret(json.dumps(payload), data)


def test_uncatalogued_tool_returns_public_evidence_before_synthesis(app):
    from app.models import PublicResult
    from app.routes import apply_tags_to_record

    for title, tags in [('Report Delta', '73Delta'), ('73-Delta withheld', 'Hidden GB#3')]:
        row = PublicResult(
            title=title, created_by=1, item_results=[{'name': 'Identity', 'result': 'Confirmed'}]
        )
        db.session.add(row)
        apply_tags_to_record(row, tags)
    db.session.commit()
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            response('openai', 'public_results', {'action': 'search', 'terms': ['73 delta']}),
            response('openai', text='{"answer":"Identity was confirmed.","sources":[],"support":{}}'),
        ]
        answer = ask('a', 'u', 'Could you check whether we have any 73 delta results?', mentioned=True)
        evidence = str(call.call_args.kwargs['input'])
        assert 'Report Delta' in evidence and 'Confirmed' in evidence and 'withheld' not in evidence
        assert 'Identity was confirmed.' in answer.text and 'Report Delta' in dict(answer.links)


def test_openai_fact_support_and_sanitized_fallback(app, caplog):
    admin = User.query.one()
    publish(admin, 'Shed GB#3 registration closed Friday.')
    publish(admin, 'Shed GB#3 shipped by courier.')
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        for text, reason in [
            ('Registration closed Friday.', None),
            ('sensitive-marker', 'missing_fact_sources'),
            ('', 'empty_fact_answer_with_sources'),
            ('sensitive-marker' * 100, 'fact_answer_too_long'),
            ('@sensitive-marker', 'disallowed_fact_format'),
        ]:
            caplog.clear()
            cited = [] if reason == 'missing_fact_sources' else [1]
            data = {'answer': text, 'sources': cited, 'support': {'1': [1] if cited else [], '2': []}}
            call.side_effect = [
                response('openai', 'admin_facts', {'action': 'fact'}),
                response('openai', text=json.dumps(data)),
                response('openai', text=json.dumps(data)),
            ]
            answer = ask('s', 'tg:1', 'When did registration close for Shed GB3?', mentioned=True)
            fmt = call.call_args.kwargs['text']['format']
            assert fmt['name'] == 'public_fact_answer' and fmt['strict']
            assert set(fmt['schema']['properties']['support']['required']) == {'1', '2'}
            assert 'Friday' in answer.text and 'sensitive-marker' not in answer.text + caplog.text
            if reason:
                assert f'reason={reason}' in caplog.text
            else:
                assert answer.text == text and 'local_fallback' not in caplog.text


def test_composer_remembers_banter_in_same_thread_only(app):
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        planning = response('openai', text='{"action":"general"}')
        callback = 'jury duty for a shadow'
        call.side_effect = [
            planning, response('openai', text=json.dumps({'answer': 'It pleaded shade.', 'topic': callback})),
            planning, response('openai', text='{"answer":"A hung jury. Too many shades of gray."}'),
            planning, response('openai', text='{"answer":"What happened?"}'),
        ]
        first = ask('tg:5:9:1', 'tg:5', 'Did my shadow get called for jury duty?', mentioned=True)
        assert 'Be casual and playful' in call.call_args.kwargs['instructions']
        remember('tg:5:9:1', 13, first)
        ask('tg:5:9:1', 'tg:5', 'How did it go?', mentioned=True)
        for request in call.call_args_list[-2:]:
            data = str(request.kwargs['input'])
            assert callback in data and 'It pleaded shade.' not in data and '_ids' not in data
        ask('tg:5:9:2', 'tg:5', 'How did it go?', mentioned=True)
        assert callback not in str(call.call_args_list[-2:])


def test_long_menu_does_not_erase_memory():
    from app.assistant_memory import compact

    query = dict(name='retatrutide', strength='30 mg', pending=True, goal='compare guarantees',
                 strength_options=['100 mg'] * 50)
    subject = compact({'query': query})['subject']
    assert subject['goal'] == query['goal'] and subject['strength'] == '30 mg'
    assert subject['pending'] and 'strength_options' not in subject
