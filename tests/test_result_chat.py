import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app import create_app, db
from app.models import GroupTest, NotificationConfig, PublicResult, ResultAttachment, Tag, User
from app.result_chat import ask, remember
from app.routes import apply_tags_to_record
from app.telegram_result_chat import handle


@pytest.fixture
def app(tmp_path):
    app = create_app({'TESTING': True, 'WTF_CSRF_ENABLED': False,
                      'SQLALCHEMY_DATABASE_URI': f'sqlite:///{tmp_path}/test.db'})
    with app.app_context():
        db.create_all()
        admin = User(username='owner', email='owner@example.org', is_admin=True)
        admin.set_password('secret')
        db.session.add(admin)
        db.session.flush()
        settings = dict(qa_enabled='true', service_base_url='https://example.org',
                        builtin_publicresults_allow_non_private='true',
                        qa_aliases='tz = tirzepatide', result_analysis_openai_api_key='test')
        db.session.add_all(NotificationConfig(key=k, value=v) for k, v in settings.items())
        for title, tag, value, status in [
            ('Tirz 30 M/P', 'Shed GB#3', '99.1%', 'published'),
            ('Tirzepatide 30mg Endo', 'Shed GB#3', '0.1 EU/mL', 'published'),
            ('Tirz 30 draft', 'Shed GB#3', 'pending secret', 'pending'),
            ('Tirz 30 other', 'Other GB #3', 'Other value', 'published'),
            ('Tirz 300', 'Shed GB#3', '300mg result', 'published'),
            ('Tirz 30 hidden', 'Hidden GB#3', 'hidden secret', 'published'),
        ]:
            result = PublicResult(title=title, created_by=admin.id, publication_status=status,
                                  item_results=[{'name': 'Reading', 'result': value}])
            db.session.add(result)
            apply_tags_to_record(result, tag)
            db.session.flush()
            db.session.add(ResultAttachment(public_result_id=result.id, label=title + '.pdf',
                                            storage_key=f'{result.id}.pdf'))
        Tag.query.filter_by(name='Hidden GB#3').one().hidden_from_bots = True
        private = GroupTest(title='Tirz 30 private secret', status='closed', created_by=admin.id)
        db.session.add(private)
        apply_tags_to_record(private, 'Shed GB#3')
        db.session.commit()
        yield app
        db.session.remove()
        db.engine.dispose()


def test_tag_page(app):
    client = app.test_client()
    tag = Tag.query.filter_by(name='Shed GB#3').one()
    url = f'/public-results/tag/{tag.id}'
    assert client.get(url).status_code == 302
    client.post('/login', data={'username': 'owner', 'password': 'secret'})
    assert 'https://example.org' + url in client.get('/admin/tags').text
    assert url in client.get('/my-results').text
    assert url in client.get('/public-results/1').text
    body = client.get(url).text
    assert body.count('Preview certificate') == body.count('>Download</a>') == 3
    assert body.count('Download original') == 3
    assert 'secret' not in body and 'Other value' not in body
    assert body.index('0.1 EU/mL') < body.index('99.1%')
    db.session.add(NotificationConfig(key='public_results_allow_anonymous', value='true'))
    db.session.commit()
    assert '99.1%' in app.test_client().get(url).text


def test_legacy_reports_and_scope(app):
    with patch('app.result_chat.build_provider') as provider:
        call = provider.return_value.client.with_options.return_value.responses.create
        call.return_value.output_text = '{"action":"search","terms":["tz","30mg"],"tags":["GB #3"]}'
        question = 'What were the results for tz 30 in GB #3?'
        menu = ask('scope', 'tg:5', question, mentioned=True)
        messages = call.call_args.kwargs['input']
        assert messages[-1]['role'] == 'user'
        assert json.loads(messages[-1]['content'])['question'] == question
        assert 'recent_newest_first' not in call.call_args.kwargs['instructions']
        assert {name for name, _ in menu.choices} == {'Shed GB#3', 'Other GB #3'}
        choice = dict(menu.choices)['Shed GB#3']
        remember('scope', '7', menu)
        assert ask('other', 'tg:6', reply='7', choice=choice) is None
        result = ask('scope', 'tg:5', reply='7', choice=choice)
        assert '99.1%' in result.text and '0.1 EU/mL' in result.text
        assert 'secret' not in result.text and '300mg' not in result.text
        assert len(result.links) == 3
        remember('scope', '8', result)
        call.return_value.output_text = '{"action":"latest","terms":[],"tags":[]}'
        latest = ask('scope', 'tg:5', 'latest?', reply='8')
        assert '0.1 EU/mL' in latest.text
        remember('scope', '9', latest)
        call.return_value.output_text = '{"action":"previous"}'
        assert '99.1%' in ask('scope', 'tg:5', 'previous?', reply='9').text
        PublicResult.query.filter_by(id=2).update({'publication_status': 'pending'})
        db.session.commit()
        assert '0.1 EU/mL' not in ask('scope', 'tg:5', reply='7', choice=choice).text


def test_telegram(app):
    message = {'chat': {'id': -100, 'type': 'supergroup'}, 'text': '@BotName Shed GB# 3 Tirz 30',
               'entities': [{'type': 'mention', 'offset': 0, 'length': 8}]}
    config = {'qa_enabled': 'true', 'telegram_bot_username': 'BotName'}
    with patch('app.result_chat._parse', return_value={'action': 'search', 'terms': ['Tirz 30'],
                                                      'tags': ['Shed GB# 3']}), \
            patch('app.telegram_result_chat.send_telegram_interactive_message', return_value='15') as send:
        assert handle(message, {'id': 6}, config, None)
        assert '99.1%' in send.call_args.args[1] and '0.1 EU/mL' in send.call_args.args[1]
        assert len(send.call_args.kwargs['reply_markup']['inline_keyboard']) == 3
        message['entities'] = []
        assert not handle(message, {'id': 6}, config, None)


@pytest.mark.parametrize('debug', [True, False])
def test_discord(app, debug):
    from app import discord_bot
    db.session.add(NotificationConfig(key='qa_debug_replies', value=str(debug).lower()))
    db.session.commit()
    bot = SimpleNamespace(user=SimpleNamespace(id=21), has_gateway_lease=lambda: True)
    channel = SimpleNamespace(id=42, send=AsyncMock(return_value=SimpleNamespace(id=66)))
    message = SimpleNamespace(author=SimpleNamespace(id=5, bot=False), channel=channel,
                              guild=SimpleNamespace(id=6), reference=None, content='<@21> Shed GB#3 Tirz 30')
    with patch.object(discord_bot, 'APP', app), patch('app.result_chat._parse', return_value={
            'action': 'search', 'terms': ['tirzepatide', '30 mg'], 'tags': ['Shed GB#3']}):
        asyncio.run(discord_bot.DiscordBot.on_message(bot, message))
        assert '99.1%' in channel.send.call_args.args[0] and '0.1 EU/mL' in channel.send.call_args.args[0]
        assert ('GTM debug' in channel.send.call_args.args[0]) is debug


def test_limit_and_comparison(app):
    db.session.add(NotificationConfig(key='qa_minute', value='1'))
    db.session.commit()
    with patch('app.result_chat._parse', return_value={
            'action': 'compare', 'terms': ['Tirz 30'], 'tags': ['Shed GB#3', 'Other GB#3']}) as parse:
        result = ask('s', 'tg:3', 'compare T30 Shed GB3 vs Other GB3', mentioned=True)
        assert '99.1%' in result.text and 'Other value' in result.text
        assert 'limit' in ask('s', 'tg:3', 'repeat', mentioned=True).text
        parse.assert_called_once()


def test_telegram_worker_menu_and_private_followup(app):
    from tests.telegram_fixtures import TelegramWorkflowClient, telegram_update

    app.test_client_class = TelegramWorkflowClient
    client = app.test_client()
    db.session.add_all([
        NotificationConfig(key='telegram_bot_username', value='BotName'),
        NotificationConfig(key='telegram_webhook_secret', value='test'),
        NotificationConfig(key='qa_private', value='true'),
    ])
    db.session.commit()
    chat = {'id': -123, 'type': 'supergroup'}
    sender = {'id': 100}
    message = {'chat': chat, 'message_thread_id': 11, 'from': sender}

    def post(payload):
        response = client.post('/telegram/webhook', json=telegram_update(payload),
                               headers={'X-Telegram-Bot-Api-Secret-Token': 'test'})
        assert response.status_code == 200

    with patch('app.result_chat._parse', return_value={
            'action': 'search', 'terms': ['Tirz', '30 mg'], 'tags': ['GB#3']}) as parse, \
            patch('app.telegram_result_chat.send_telegram_interactive_message', side_effect=['17', '18']) as send, \
            patch('app.routes.answer_telegram_callback_query'):
        post({'message': {**message, 'text': '@BotName Tirz 30 GB#3',
                          'entities': [{'type': 'mention', 'offset': 0, 'length': 8}]}})
        buttons = send.call_args.kwargs['reply_markup']['inline_keyboard']
        choice = next(row[0]['callback_data'] for row in buttons if row[0]['text'] == 'Shed GB#3')
        callback = {'data': choice, 'message': {**message, 'ephemeral_message_id': 17}}
        post({'callback_query': {**callback, 'from': {'id': 101}}})
        assert send.call_count == 1
        post({'callback_query': {**callback, 'from': sender}})
        assert send.call_count == 2
        assert send.call_args.kwargs['receiver_user_id'] == 100
        assert '99.1%' in send.call_args.args[1] and '0.1 EU/mL' in send.call_args.args[1]
        parse.assert_called_once()


def test_settings_and_global_limit(app):
    client = app.test_client()
    client.post('/login', data={'username': 'owner', 'password': 'secret'})
    url = '/admin/settings/commands/builtins'
    data = {'publicresults_enabled': 'y', 'qa_enabled': 'y', 'qa_model': 'small',
            'qa_minute': '3', 'qa_daily': '1', 'qa_aliases': 'bad'}
    assert 'Enter one pair' in client.post(url, data=data).text
    data['qa_aliases'] = 'tz = tirzepatide'
    with patch('app.routes._sync_telegram_command_menus'):
        assert client.post(url, data=data).status_code == 302
    assert 'value="small"' in client.get(url).text
    with patch('app.result_chat._parse', return_value={'action': 'list', 'terms': [], 'tags': []}) as parse:
        answer = ask('s', 'tg:1', 'list', mentioned=True)
        assert '1–4 of 4' in answer.text and 'secret' not in answer.text
        assert 'limit' in ask('t', 'dc:2', 'list', mentioned=True).text
        parse.assert_called_once()
        assert parse.call_args.args == ('list', 'small')


def test_variant_then_complementary_reports_and_expiry(app):
    from datetime import datetime, timedelta
    from app.models import ResultChatState

    with patch('app.result_chat._parse', return_value={
            'action': 'search', 'terms': ['Tirz'], 'tags': ['Shed GB#3']}):
        menu = ask('s', 'tg:1', 'Shed GB#3 Tirz?', mentioned=True)
        assert set(dict(menu.choices)) == {'30 mg', '300 mg'}
        remember('s', '23', menu)
        selection = dict(menu.choices)['30 mg']
        answer = ask('s', 'tg:1', reply='23', choice=selection)
        assert '99.1%' in answer.text and '0.1 EU/mL' in answer.text
        assert '300mg result' not in answer.text
        state = db.session.get(ResultChatState, 'reply:s:23')
        state.expires_at = datetime.utcnow() - timedelta(seconds=1)
        db.session.commit()
        assert ask('s', 'tg:1', reply='23', choice=selection) is None


def test_discord_tag_buttons(app):
    from app import discord_bot

    async def interact():
        bot = SimpleNamespace(user=SimpleNamespace(id=21), has_gateway_lease=lambda: True)
        channel = SimpleNamespace(id=42, send=AsyncMock(side_effect=[
            SimpleNamespace(id=66), SimpleNamespace(id=67)]))
        author = SimpleNamespace(id=5, bot=False)
        message = SimpleNamespace(author=author, channel=channel, guild=SimpleNamespace(id=6),
                                  reference=None, content='<@21> GB#3 Tirz 30')
        await discord_bot.DiscordBot.on_message(bot, message)
        view = channel.send.call_args.kwargs['view']
        button = next(item for item in view.children if item.label == 'Shed GB#3')
        interaction = SimpleNamespace(user=author, message=SimpleNamespace(id=66),
                                      delete_original_response=AsyncMock())
        with patch.object(discord_bot, '_defer', return_value=True):
            await button.callback(interaction)
        assert '99.1%' in channel.send.call_args.args[0]
        assert '0.1 EU/mL' in channel.send.call_args.args[0]
        assert len(channel.send.call_args.kwargs['view'].children) == 3

    with patch.object(discord_bot, 'APP', app), patch('app.result_chat._parse', return_value={
            'action': 'search', 'terms': ['Tirz 30'], 'tags': ['GB#3']}):
        asyncio.run(interact())


@pytest.mark.parametrize('failure', [TimeoutError(), ValueError('invalid response')])
def test_provider_outage_exact_lookup_and_ambiguous_request(app, failure):
    with patch('app.result_chat._parse', side_effect=failure):
        answer = ask('s', 'tg:1', 'Shed GB# 3 Tirz 30', mentioned=True)
        assert '99.1%' in answer.text and '0.1 EU/mL' in answer.text
        assert 'secret' not in answer.text and len(answer.links) == 3
        ambiguous = ask('s', 'tg:1', 'GB#3 Tirz 30', mentioned=True)
        assert '/publicresults' in ambiguous.text and not ambiguous.links


def test_stale_selection_and_disabled_chat(app):
    with patch('app.result_chat._parse', return_value={
            'action': 'search', 'terms': ['Tirz 30'], 'tags': ['GB#3']}) as parse:
        menu = ask('s', 'tg:1', 'GB#3 Tirz 30', mentioned=True)
        remember('s', '3', menu)
        choice = dict(menu.choices)['Shed GB#3']
        Tag.query.filter_by(name='Shed GB#3').one().hidden_from_bots = True
        db.session.commit()
        assert not ask('s', 'tg:1', reply='3', choice=choice).links
        NotificationConfig.query.filter_by(key='qa_enabled').one().value = 'false'
        db.session.commit()
        assert ask('s', 'tg:1', 'Shed GB#3 Tirz 30', mentioned=True) is None
        parse.assert_called_once()


def test_missing_provider_and_url_are_visible_to_admin(app, monkeypatch):
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    NotificationConfig.query.filter(NotificationConfig.key.in_(
        ['service_base_url', 'result_analysis_openai_api_key'])).delete()
    db.session.commit()
    client = app.test_client()
    client.post('/login', data={'username': 'owner', 'password': 'secret'})
    html = client.get('/admin/settings/commands/builtins').text
    assert 'configure its key' in html and 'Configure the public service URL' in html


@pytest.mark.parametrize(('unpublish', 'disable_debug'), [(True, False), (False, False), (False, True)])
def test_telegram_retry_revalidates_before_delivery(app, unpublish, disable_debug):
    from datetime import datetime
    from app.models import TelegramDelivery, ResultChatState
    from app.telegram_responses import process_next_response

    debug = NotificationConfig(key='qa_debug_replies', value='true')
    db.session.add_all([NotificationConfig(key='telegram_bot_token', value='123:fixture'), debug])
    db.session.commit()
    config = {'qa_enabled': 'true', 'telegram_bot_username': 'BotName'}
    message = {'chat': {'id': -100, 'type': 'supergroup'}, 'text': '@BotName Shed GB#3 Tirz 30',
               'entities': [{'type': 'mention', 'offset': 0, 'length': 8}]}
    with patch('app.result_chat._parse', return_value={
            'action': 'search', 'terms': ['tirz 30'], 'tags': ['Shed GB#3']}) as parse:
        with patch('app.notifications._telegram_api_post', return_value=(False, {'error': 'flood_control'})):
            assert handle(message, {'id': 6}, config, None)
        queued = TelegramDelivery.query.filter_by(provider='response').one()
        queued.available_at = datetime.utcnow()
        if unpublish:
            PublicResult.query.filter_by(id=2).update({'publication_status': 'pending'})
        if disable_debug:
            debug.value = 'false'
        db.session.commit()
        with patch('app.notifications._telegram_api_post', return_value=(True, {'result': {'message_id': 8}})) as api:
            assert process_next_response()
            if unpublish:
                api.assert_not_called()
                assert queued.state == 'suppressed'
            else:
                api.assert_called_once()
                assert ('GTM debug' in api.call_args.args[1]['text']) is not disable_debug
                assert '99.1%' in api.call_args.args[1]['text']
                assert db.session.get(ResultChatState, 'reply:tg:6:-100:None:8')
        parse.assert_called_once()


def test_ephemeral_question_stays_private_and_never_uses_request_host(app):
    db.session.delete(NotificationConfig.query.filter_by(key='service_base_url').one())
    db.session.commit()
    config = {'qa_enabled': 'true', 'telegram_bot_username': 'BotName'}
    message = {'chat': {'id': -100, 'type': 'supergroup'}, 'text': '@BotName Shed GB#3 Tirz 30',
               'ephemeral_message_id': 25, 'entities': [{'type': 'mention', 'offset': 0, 'length': 8}]}
    with app.test_request_context('/telegram/webhook', base_url='https://untrusted.example'), \
            patch('app.result_chat._parse', return_value={
                'action': 'search', 'terms': ['Tirz 30'], 'tags': ['Shed GB#3']}), \
            patch('app.telegram_result_chat.send_telegram_interactive_message', return_value='26') as send:
        assert handle(message, {'id': 5}, config, None)
        assert send.call_args.kwargs['receiver_user_id'] == 5
        assert send.call_args.kwargs['reply_markup'] is None
        assert 'untrusted.example' not in str(send.call_args)


def test_mismatched_analysis_cannot_surface_private_findings(app):
    from app.models import ResultAnalysisRun, ResultAnalysisFinding

    report = PublicResult.query.filter_by(id=1).one()
    run = ResultAnalysisRun(group_test_id=GroupTest.query.one().id,
                            attachment_id=report.result_attachments[0].id,
                            source_kind='upload', source_reference='example.pdf',
                            provider='openai', provider_model='fixture', status='applied')
    run.findings.append(ResultAnalysisFinding(source_label='Mass', reported_value='private value',
                                              evidence_text='fixture', confidence=1, proposed_action='create',
                                              review_decision='accepted', reviewed_value='private value'))
    db.session.add(run)
    db.session.commit()
    with patch('app.result_chat._parse', return_value={
            'action': 'search', 'terms': ['Tirz 30'], 'tags': ['Shed GB#3']}):
        answer = ask('s', 'tg:1', 'Shed GB#3 Tirz 30', mentioned=True)
        assert '99.1%' in answer.text and 'private value' not in answer.text
