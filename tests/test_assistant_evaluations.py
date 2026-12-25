"""Replay synthetic conversations against the real planner adapter, SQL lookup and renderer."""

from datetime import datetime, timedelta
import json
import os
from unittest.mock import patch
from uuid import uuid4

import pytest

from app import db
from app.assistant_memory import summary
from app.bot_facts import publish
from app.models import AssistantDailyUsage, NotificationConfig, PublicResult, ResultChatState, User
from app.result_chat import Answer, ask, remember
from tests.test_assistant import response
from tests.test_result_chat import app  # noqa: F401


def search(**kw):
    return response('openai', 'public_results', {'action': 'search', 'result_scope': 'product', **kw})


def test_wrong_verdict_is_replaced_even_with_valid_citation(app):
    report = db.session.get(PublicResult, 1)
    report.item_results = [dict(name='Actual (mg)', result='27.0'), dict(name='Purity', result='95%')]
    publish(User.query.one(), 'Shed GB3 guarantees: fill ≥90% and purity ≥98%.')
    with patch('app.result_chat.build_provider') as provider:
        call = provider.return_value.client.with_options.return_value.responses.create
        call.side_effect = [search(), response('openai', text=json.dumps(
            dict(answer='Everything exceeded the guarantees.', sources=[1], support={'1': [1]})))]
        answer = ask('tg:2:8:3', 'tg:2', 'Did T30 from Shed GB3 meet the guarantees?', mentioned=True)
        assert answer.text.startswith('No.') and 'Everything' not in answer.text
        assert 'Fill met' in answer.text and 'Purity missed' in answer.text
        assert '95% vs ≥98%' in answer.text and '90.00% vs ≥90%' in answer.text
        assert answer.context['report_sources'] == [1]
        assert 'verified_comparisons' in str(call.call_args.kwargs['input'])


def test_correction_interruption_and_named_return(app):
    with patch('app.result_chat.build_provider') as provider:
        call = provider.return_value.client.with_options.return_value.responses.create
        lookup = search(interpret_results=False)
        call.side_effect = [
            lookup, lookup, response('openai', text='{"action":"general","topic":"moons"}'),
            response('openai', text='{"answer":"A moon walks into a bar. No atmosphere."}'), lookup,
        ]
        scope = 'dc:42:1'
        for i, question in enumerate(['Tirz 300 from Shed GB3', 'Actually, I meant T30',
                                      'Tell me a joke about moons', 'Back to T30 please'], 1):
            answer = ask(scope, 'dc:42', question, mentioned=True)
            if i in (2, 4):
                assert set(answer.context['ids']) == {1, 2}
                assert '300mg result' not in answer.text and 'Other value' not in answer.text
            if i == 3:
                assert 'No atmosphere' in answer.text
            remember(scope, i, answer)
        data = json.loads(call.call_args.kwargs['input'][-1]['content'])
        topics = data['context']['conversation_summary']
        assert topics[0]['subject'] == 'moons' and topics[1]['strength'] == '30 mg'
        assert '99.1%' not in str(topics)


@pytest.mark.parametrize('cached', [False, True])
def test_extended_history_and_reply_anchor(app, cached):
    if cached:
        url = os.environ.get('TEST_CERTIFICATE_REDIS_URI')
        if not url:
            pytest.skip('Requires disposable Redis')
        app.config.update(ASSISTANT_REDIS_URL=url, ASSISTANT_CACHE_NAMESPACE=uuid4().hex)
    scope = 'tg:5:9:1'
    for i in range(1, 13):
        answer = Answer('', context={'query': {'action': 'general', 'topics': [f'subject {i}']}},
                        memory_minutes=90)
        remember(scope, i, answer)
    db.session.add_all([NotificationConfig(key='qa_limit_messages', value='24'),
                        NotificationConfig(key='qa_limit_minutes', value='90')])
    db.session.commit()
    with patch('app.result_chat._parse', return_value={'action': 'unrelated'}) as parse:
        ask(scope, 'tg:5', 'What happened?', mentioned=True)
        items = parse.call_args.kwargs['hints']['conversation_summary']
        assert len(items) == 12 and items[-1]['subject'] == 'subject 1'
        ask(scope, 'tg:5', 'And then?', reply=6)
        items = parse.call_args.kwargs['hints']['conversation_summary']
        assert len(items) == 6 and items[0]['subject'] == 'subject 6'
        assert ask('tg:5:9:2', 'tg:5', 'And then?', reply=6) is None
        assert ask('tg:6:9:1', 'tg:6', 'And then?', reply=6) is None


def test_longer_memory_never_extends_buttons(app):
    answer = Answer('', context={'query': {'action': 'search', 'name': 'tirzepatide'},
                                  'allowed': {'strength:0': '30 mg'}}, memory_minutes=30)
    remember('s', 1, answer)
    state = db.session.get(ResultChatState, 'reply:s:1')
    state.created_at = datetime.utcnow() - timedelta(minutes=20)
    db.session.commit()
    assert ask('s', 'u', choice='strength:0', reply=1) is None
    with patch('app.result_chat._parse', return_value={'action': 'unrelated'}) as parse:
        ask('s', 'u', 'And then?', reply=1)
        assert parse.call_args.kwargs['hints']['prior']['name'] == 'tirzepatide'
        db.session.add(NotificationConfig(key='qa_limit_minutes', value='10'))
        db.session.commit()
        assert ask('s', 'u', 'And then?', reply=1) is None


def test_monitoring_separates_preview_from_chat(app):
    from app.assistant_metrics import daily

    db.session.add_all([NotificationConfig(key='qa_price_input', value='1'),
                        NotificationConfig(key='qa_price_output', value='2')])
    db.session.commit()
    with patch('app.result_chat.build_provider') as provider:
        call = provider.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            response('openai', text='{"action":"clarify","question":"Which group?"}'),
            search(), response('openai', text='{"action":"empty"}'), TimeoutError(),
        ]
        ask('tg:7:8:1', 'tg:7', 'Which one?', mentioned=True)
        ask('tg:7:8:1', 'tg:7', 'R30 results in GB3?', mentioned=True)
        ask('preview:1', 'preview:1', 'T30', preview=[], mentioned=True)
    rows = {r.channel: r for r in daily()}
    chat, preview = rows['Telegram'], rows['preview']
    assert chat.turns == 2 and chat.misses == 1 and chat.clarifications == 1
    assert chat.priced == 2 and chat.cost_units == 54000 and chat.ms > 0
    assert preview.turns == 1 and preview.priced == 0 and preview.fallbacks == 1
    assert 'question' not in AssistantDailyUsage.__table__.columns
    db.session.add(AssistantDailyUsage(day=datetime.utcnow().date() - timedelta(days=30),
                                       channel='preview', turns=1, lookups=0, misses=0, clarifications=0,
                                       fallbacks=0, ms=1, priced=0, cost_units=0))
    db.session.commit()
    assert len(daily()) == 2


def test_selected_model_and_prompts_deliver_local_evidence(app):
    from app import assistant_prompts
    from app.result_analysis.settings import DEFAULT_MODELS

    profile = json.loads(os.getenv('ASSISTANT_EVAL_PROFILE', '{}'))
    name = profile.get('provider', 'openai')
    model = profile.get('model', DEFAULT_MODELS[name])
    settings = profile.get('settings', {})
    for key, value in {**settings, 'result_analysis_provider': name, 'qa_model': model,
                       f'result_analysis_{name}_enabled': 'true'}.items():
        db.session.add(NotificationConfig(key=key, value=value))
    if name != 'openai':
        db.session.add(NotificationConfig(key=f'result_analysis_{name}_api_key', value='fixture'))
    db.session.commit()
    with patch('app.result_chat.build_provider') as build:
        client = build.return_value.client.with_options.return_value
        call = {'openai': client.responses.create, 'xai': client.chat.completions.create,
                'anthropic': client.messages.create}[name]
        call.side_effect = [
            response(name, 'public_results', {'action': 'search', 'result_scope': 'product'}),
            response(name, text='{"answer":"Here are the readings.","sources":[],"support":{}}'),
        ]
        reply = ask('s', 'u', 'How did T30 from Shed GB3 look?', mentioned=True)
        assert '99.1%' in reply.text and 'Other value' not in reply.text
        plan, compose = [entry.kwargs for entry in call.call_args_list]
        assert plan['model'] == compose['model'] == model
        system = (compose.get('instructions') or compose.get('system')
                  or compose['messages'][0]['content'])
        assert assistant_prompts.instructions(settings, assistant_prompts.REPORT) in system
        assert 'Never request private data' in system


def test_assistant_migration_round_trip(tmp_path):
    from pathlib import Path
    from flask_migrate import downgrade, upgrade
    from sqlalchemy import inspect
    from app import create_app

    folder = str(Path(__file__).resolve().parents[1] / 'migrations')
    site = create_app(dict(TESTING=True, SQLALCHEMY_DATABASE_URI=f'sqlite:///{tmp_path}/upgrade.db'))
    with site.app_context():
        upgrade(directory=folder, revision='7bc328390ac3')
        db.session.execute(db.text("INSERT INTO result_chat_state (key, expires_at, requests) "
                                   "VALUES ('reply:old:1', '2026-01-01 00:00:00', 0)"))
        db.session.commit()
        upgrade(directory=folder)
        assert db.session.get(ResultChatState, 'reply:old:1').created_at is None
        assert inspect(db.engine).has_table('assistant_daily_usage')
        db.session.remove()
        downgrade(directory=folder, revision='7bc328390ac3')
        assert not inspect(db.engine).has_table('assistant_daily_usage')
        assert 'created_at' not in {c['name'] for c in inspect(db.engine).get_columns('result_chat_state')}
