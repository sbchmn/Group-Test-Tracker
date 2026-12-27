"""Operator-editable prompts must not alter retrieval, access or response formats."""

import json
from unittest.mock import patch

import pytest

from app import assistant_prompts as prompts, db
from app.bot_facts import publish
from app.models import NotificationConfig, ResultChatState, User
from app.result_chat import ask
from tests.test_assistant import response
from tests.test_result_chat import app  # noqa: F401

URL = '/admin/settings/result-analysis/assistant'


@pytest.fixture
def admin(app):
    client = app.test_client()
    client.post('/login', data={'username': 'owner', 'password': 'secret'})
    return client


def form():
    return dict(action='save_prompts', guidance='Friendly voice.', revision='',
                **{k: 'Custom ' + label for k, (label, _) in prompts.SECTIONS.items()})


def config(key):
    row = NotificationConfig.query.filter_by(key=key).first()
    return row.value if row else None


@pytest.mark.parametrize('kind', [prompts.REPORT, prompts.FACT, prompts.GENERAL])
def test_prompt_sections_draft_and_live(admin, kind):
    fields = form()
    if kind == prompts.REPORT:
        question = 'How did Shed GB3 T30 look?'
        plan = response('openai', 'public_results', dict(action='search', result_scope='product'))
        result = dict(answer='Here are the readings.', sources=[], support={})
    elif kind == prompts.FACT:
        publish(User.query.one(), 'Finch runs trivia.')
        question = 'Who runs trivia?'
        plan = response('openai', 'admin_facts', dict(action='fact'))
        result = dict(answer='Finch runs trivia.', sources=[1], support={'1': [1]}, background='')
    else:
        question = 'What is the capital of Thailand?'
        plan = response('openai', text='{"action":"general"}')
        result = dict(answer='Bangkok.')
    answer = response('openai', text=json.dumps(result))

    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [plan, answer] * 3
        page = admin.post(URL, data={**fields, 'action': 'test', 'question': question, 'qa_enabled': 'false'})
        assert 'Unsaved prompts' in page.text and result['answer'] in page.text
        assert config(kind) is None and config('qa_instructions') is None
        assert not ResultChatState.query.filter(ResultChatState.key.startswith('reply:')).count()
        ask('s', 'u', question, mentioned=True)
        assert admin.post(URL, data=fields).status_code == 302
        assert config(kind) == fields[kind]
        ask('s', 'u', question, mentioned=True)

    assert call.call_count == 6
    for index in range(0, 6, 2):
        planner, composer = (c.kwargs for c in call.call_args_list[index:index+2])
        assert 'Custom ' not in planner['instructions'] and 'Friendly voice.' not in planner['instructions']
        instructions = composer['instructions']
        assert 'Never request private data' in instructions
        for key in prompts.SECTIONS:
            assert (fields[key] in instructions) == (index != 2 and key in (kind, prompts.SHARED))
        assert ('Friendly voice.' in instructions) == (index != 2)
        if kind != prompts.GENERAL:
            assert composer['text']['format']['strict']
            assert 'support' in composer['text']['format']['schema']['required']


def test_save_restore_stale_and_html_escaping(admin):
    original = form()
    original[prompts.SHARED] = 'First line\r\n</textarea><b>example</b>'
    assert admin.post(URL, data=original).status_code == 302
    page = admin.get(URL)
    assert 'no-store' in page.headers['Cache-Control']
    assert '&lt;/textarea&gt;&lt;b&gt;example' in page.text
    assert 'id="previous-prompts"' in page.text
    assert admin.post(URL, data=form()).status_code == 409
    assert config(prompts.SHARED) == original[prompts.SHARED].replace('\r\n', '\n')
    reset = {key: default.replace('\n', '\r\n') for key, (_, default) in prompts.SECTIONS.items()}
    reset[prompts.REPORT] = '   '
    saved = config(prompts.SHARED)
    assert admin.post(URL, data={**form(), **reset, 'revision': config('qa_compose_revision')}).status_code == 302
    assert all(config(key) is None for key in prompts.SECTIONS)
    assert json.loads(config('assistant_previous_prompts'))[prompts.SHARED] == saved


@pytest.mark.parametrize('action', ['test', 'save_prompts'])
def test_invalid_draft_rejected_before_ai_or_save(admin, action):
    fields = dict(form(), action=action, question='Hello')
    with patch('app.result_chat.build_provider') as build:
        for value in ['x' * (prompts.MAX_LENGTH + 1), 'bad\x00value']:
            assert admin.post(URL, data={**fields, prompts.FACT: value}).status_code == 400
        build.assert_not_called()
    assert config(prompts.SHARED) is None


def test_prompt_admin_only(app):
    account = User(username='member', email='member@example.org')
    account.set_password('password')
    db.session.add(account)
    db.session.commit()
    client = app.test_client()
    client.post('/login', data={'username': 'member', 'password': 'password'})
    assert client.get(URL).status_code == 302
    assert client.post(URL, data=form()).status_code == 302
    assert config(prompts.SHARED) is None


@pytest.mark.parametrize('question', [
    'Can you tell me how much Tirzepatide to take as a starting dose?',
    'What dosage should I start with for semaglutide?',
    'How do I inject Tirzepatide from Shed GB#3?',
])
def test_medication_question_reaches_saved_general_prompt(admin, question):
    guidance = 'For medication questions, ask the reader to confirm with their prescriber.'
    reply = 'Please check with your prescriber before starting.'
    fields = {**form(), prompts.GENERAL: guidance}
    assert admin.post(URL, data=fields).status_code == 302

    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            response('openai', text='{"action":"general"}'),
            response('openai', text=json.dumps({'answer': reply})),
        ]
        trace = {}
        answer = ask('s', 'tg:1', question, mentioned=True, trace=trace)

    assert answer.text == reply
    assert answer.reply_source == 'model guidance'
    assert answer.context['query']['action'] == 'general'
    assert not answer.links and not answer.reports
    assert call.call_count == 2
    composer = call.call_args.kwargs
    assert guidance in composer['instructions']
    assert fields['guidance'] in composer['instructions']
    assert 'tools' not in composer
    assert json.loads(composer['input'])['question'] == question
    assert trace['usage']['tools'] == 0 and trace['usage']['fallbacks'] == 0
