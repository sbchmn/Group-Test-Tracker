import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app import db
from app.bot_facts import manage
from app.models import NotificationConfig, PublicBotFact, User
from app.result_chat import _answer, ask, remember
from tests.test_result_chat import app

TESTING = 'GB#3 had M/P/E for the items that reached MOQ. Reta, Tirz, and GHK-Cu reached MOQ.'
HISTORY = 'The Shed started as a 3rd Party test group for Barn T30 black caps.'
URL = '/admin/settings/result-analysis'


def link():
    admin = User.query.one()
    admin.telegram_user_id = '13'
    admin.discord_user_id = '14'
    db.session.commit()
    return admin


def test_web_crud_and_delivery(app):
    client = app.test_client()
    assert client.post(URL + '/facts', data=dict(action='add', body=TESTING)).status_code == 302
    assert not PublicBotFact.query.count()
    client.post('/login', data={'username': 'owner', 'password': 'secret'})

    def save(**data):
        res = client.post(URL + '/facts', data=data, follow_redirects=True)
        assert res.status_code == 200
        return res.text

    assert TESTING in save(action='add', body=TESTING)
    row = PublicBotFact.query.one()
    original = dict(id=row.id, version=row.fingerprint)
    with patch('app.result_chat._parse', side_effect=TimeoutError):
        reply = ask('scope', 'tg:2', 'what testing was performed on Shed GB#3?', mentioned=True)
        assert 'mass, purity and endotoxin' in reply.text and 'minimum order quantity' in reply.text
        assert not reply.links and '99.1%' not in reply.text
        remember('scope', 10, reply)
        assert 'GHK-Cu' in ask('scope', 'tg:2', 'Which items qualified?', mentioned=True).text
        assert (
            'GHK-Cu'
            not in ask('scope', 'tg:2', 'what testing was performed on Shed GB#30?', mentioned=True).text
        )
        assert '99.1%' in ask('scope', 'tg:2', 'How did T30 from Shed GB3 turn out?', mentioned=True).text
    assert HISTORY in save(action='edit', body=HISTORY, **original)
    assert 'fact changed' in save(action='delete', **original)
    assert PublicBotFact.query.count() == 1
    row = PublicBotFact.query.one()
    assert HISTORY not in save(action='delete', id=row.id, version=row.fingerprint)
    assert not PublicBotFact.query.count()
    assert 'GHK-Cu' not in _answer(config={}, **reply.lookup).text
    assert NotificationConfig.query.filter_by(key='result_analysis_openai_api_key').one().value == 'test'


def test_explicit_learning_and_recall(app):
    admin = link()
    assert 'administrator' in manage('tg', 14, HISTORY)
    assert 'Published' in manage('dc', 14, HISTORY)
    assert 'already' in manage('tg', 13, HISTORY)
    with patch('app.result_chat.build_provider') as provider:
        call = provider.return_value.client.with_options.return_value.responses.create
        call.return_value.output_text = '{"action":"fact"}'
        answer = ask('s', 'dc:4', 'How did The Shed start?', mentioned=True)
        assert HISTORY in answer.text and HISTORY not in str(call.call_args)
        assert 'black caps' not in ask('s', 'dc:4', 'what is the MOQ for GB3?', mentioned=True).text
        ask('s', 'dc:4', 'Please remember this for everyone', mentioned=True)
    assert PublicBotFact.query.count() == 1
    assert HISTORY in manage('tg', 13, 'list')
    admin.is_admin = False
    db.session.commit()
    assert 'administrator' in manage('dc', 14, 'forget 1')
    admin.is_admin = True
    db.session.commit()
    assert 'Withdrew' in manage('dc', 14, 'forget 1')
    assert not PublicBotFact.query.count()


def test_telegram_learn(app):
    from tests.telegram_fixtures import TelegramWorkflowClient, telegram_update

    link()
    app.test_client_class = TelegramWorkflowClient
    client = app.test_client()
    db.session.add_all(
        [
            NotificationConfig(key='telegram_bot_username', value='BotName'),
            NotificationConfig(key='telegram_webhook_secret', value='test'),
        ]
    )
    db.session.commit()

    def post(sender, kind='private'):
        msg = {'text': '/learn ' + TESTING, 'chat': {'type': kind, 'id': sender}, 'from': {'id': sender}}
        assert (
            client.post(
                '/telegram/webhook',
                json=telegram_update({'message': msg}),
                headers={'X-Telegram-Bot-Api-Secret-Token': 'test'},
            ).status_code
            == 200
        )

    with patch('app.routes.send_telegram_chat_message'):
        post(99)
        post(13, 'group')
        assert not PublicBotFact.query.count()
        post(13)
        assert PublicBotFact.query.one().body == TESTING


def test_discord_learn(app):
    import discord

    from app import discord_bot

    link()

    async def run():
        bot = discord_bot.DiscordBot(command_prefix='!', intents=discord.Intents.none())
        bot._register_static_commands()
        command = bot.tree.get_command('learn')
        with (
            patch.object(discord_bot, '_defer', return_value=True),
            patch.object(discord_bot, '_edit_response', new_callable=AsyncMock) as edit,
        ):
            for sender, response in [(4, 'administrator'), (14, 'Published')]:
                await command.callback(SimpleNamespace(user=SimpleNamespace(id=sender)), TESTING)
                assert response in edit.call_args.kwargs['content']

    with patch.object(discord_bot, 'APP', app):
        asyncio.run(run())
    assert PublicBotFact.query.one().body == TESTING


def test_scoped_fact_followup_disambiguation_and_ai_topic(app):
    link()
    manage('dc', 14, TESTING)
    manage('dc', 14, 'Shed GB#4 had M/P/E. Selank reached MOQ.')
    manage('dc', 14, 'Other GB#3 had M/P/E. Semax reached MOQ.')
    with patch('app.result_chat.build_provider') as provider:
        call = provider.return_value.client.with_options.return_value.responses.create
        call.return_value.output_text = '{"action":"fact","topic":"coverage"}'
        initial = ask('one', 'dc:2', 'What checks did Shed GB3 include?', mentioned=True)
        assert 'GHK-Cu' in initial.text and 'Semax' not in initial.text
        remember('one', 5, initial)
        call.return_value.output_text = '{"action":"fact","continuation":true}'
        answer = ask('one', 'dc:2', 'Which ones qualified?', reply=5)
        assert 'GHK-Cu' in answer.text and 'Selank' not in answer.text
        assert 'Semax' not in answer.text
        assert 'mass, purity' not in answer.text
        assert 'GHK-Cu' not in repr(call.call_args)
        assert ask('two', 'dc:3', 'Which ones qualified?', reply=5) is None
        assert 'Selank' in ask('one', 'dc:2', 'What about GB4?', reply=5).text
