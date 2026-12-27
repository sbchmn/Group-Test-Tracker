import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app import db
from app.bot_facts import manage
from app.models import NotificationConfig, PublicBotFact, PublicResult, User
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
        call.side_effect = [
            SimpleNamespace(output_text='{"action":"fact"}'),
            SimpleNamespace(
                output_text='{"answer":"The Shed began by testing Barn T30 black caps.","sources":[1]}'
            ),
            SimpleNamespace(output_text='{"action":"fact"}'),
            SimpleNamespace(output_text='{"action":"fact"}'),
        ]
        answer = ask('s', 'dc:4', 'How did The Shed start?', mentioned=True)
        assert 'began by testing' in answer.text and HISTORY not in answer.text
        assert HISTORY not in str(call.call_args_list[0])
        assert HISTORY in call.call_args_list[1].kwargs['input']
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
        assert (
            'mass, purity and endotoxin' in initial.text
            and 'GHK-Cu' not in initial.text
            and 'Semax' not in initial.text
        )
        remember('one', 5, initial)
        call.return_value.output_text = '{"action":"fact","continuation":true}'
        answer = ask('one', 'dc:2', 'Which ones qualified?', reply=5)
        assert 'GHK-Cu' in answer.text and 'Selank' not in answer.text
        assert 'Semax' not in answer.text
        assert 'mass, purity' not in answer.text
        assert 'GHK-Cu' not in repr(call.call_args_list[-3])
        assert 'correction' in call.call_args.kwargs['input']
        assert ask('two', 'dc:3', 'Which ones qualified?', reply=5) is None
        assert 'Shed GB#4' in ask('one', 'dc:2', 'What about GB4?', reply=5).text


def test_group_teaching_and_cleanup(app):
    from datetime import datetime, timedelta, timezone

    from app.telegram_interactions import cleanup_due_interactions
    from tests.telegram_fixtures import TelegramWorkflowClient, telegram_update

    link()
    app.test_client_class = TelegramWorkflowClient
    client = app.test_client()
    db.session.add_all(
        [
            NotificationConfig(key='telegram_bot_username', value='BotName'),
            NotificationConfig(key='telegram_bot_token', value='123:fixture'),
            NotificationConfig(key='telegram_webhook_secret', value='test'),
            NotificationConfig(key='builtin_publicresults_allowed_chat_ids', value='-100'),
        ]
    )
    db.session.commit()
    calls = []

    def api(method, payload, **kwargs):
        calls.append((method, payload))
        return True, {'ok': True, 'result': {'message_id': 700 + len(calls)}}

    def post(sender, mid, text='/learn@BotName', chat=-100, **extra):
        message = {
            'message_id': mid,
            'text': text,
            'chat': {'type': 'supergroup', 'id': chat},
            'from': {'id': sender},
            'message_thread_id': 12,
            **extra,
        }
        assert (
            client.post(
                '/telegram/webhook',
                json=telegram_update({'message': message}),
                headers={'X-Telegram-Bot-Api-Secret-Token': 'test'},
            ).status_code
            == 200
        )

    forward = {'type': 'hidden_user', 'sender_user_name': 'Private', 'date': 1767225600}
    with (
        patch('app.notifications._telegram_api_post', side_effect=api),
        patch('app.bst_service._telegram_api_post') as member,
    ):
        post(13, 20, '/learn@BotName ' + HISTORY)
        member.assert_not_called()
        assert PublicBotFact.query.one().body == HISTORY
        assert [m for m, _ in calls] == ['sendMessage', 'editMessageText']
        assert calls[0][1]['message_thread_id'] == 12
        assert calls[1][1]['message_id'] == 701 and 'Published' in calls[1][1]['text']
        cleanup_due_interactions(datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=31))
        assert {p['message_id'] for m, p in calls if m == 'deleteMessage'} == {20, 701}
        member.return_value = True, {'result': {'user': {'id': 42, 'is_bot': False}, 'status': 'administrator'}}
        post(42, 21, reply_to_message={'message_id': 10, 'forward_origin': forward, 'caption': TESTING})
        assert PublicBotFact.query.filter_by(body=TESTING).one().created_by is None
        post(13, 22, reply_to_message={'message_id': 11, 'text': 'forget 1'})
        assert PublicBotFact.query.filter_by(body='forget 1').count() == 1
        post(42, 23, '/learn forget 1')
        member.return_value = False, {}
        post(44, 24, '/learn Denied')
        post(13, 25, '/learn Forwarded command', forward_origin=forward)
        post(13, 26, '/learn Wrong scope', chat=-200)
        assert PublicBotFact.query.count() == 3
        member.return_value = True, {'result': {'user': {'id': 44, 'is_bot': False}, 'status': 'member'}}
        post(44, 27, reply_to_message={'message_id': 14, 'text': 'Denied'})
        assert 'Only a group admin' in calls[-1][1]['text']
        post(13, 28, '/learn Typed fact', reply_to_message={'message_id': 15, 'text': 'Ignored text'})
        assert {row.body for row in PublicBotFact.query} == {TESTING, HISTORY, 'forget 1', 'Typed fact'}
        post(13, 29, reply_to_message={'message_id': 16})
        assert 'Please supply' in calls[-1][1]['text']
        cleanup_due_interactions(datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=31))
        assert all(p['chat_id'] == '-100' and 'ephemeral_message_parameters' not in p for _, p in calls)
        assert {p['message_id'] for m, p in calls if m == 'deleteMessage' and p['message_id'] < 700} == {
            20,
            21,
            22,
            23,
            24,
            27,
            28,
            29,
        }


def test_discord_server_teaching(app):
    import discord

    from app import discord_bot

    link()

    async def run():
        bot = discord_bot.DiscordBot(command_prefix='!', intents=discord.Intents.none())
        bot._register_static_commands()
        command = bot.tree.get_command('learn')
        menu = bot.tree.get_command('Learn fact', type=discord.AppCommandType.message)
        assert discord_bot._command_scope_owned([menu], {'Learn fact'}, set())
        other = SimpleNamespace(type=discord.AppCommandType.message, name='Other', id=1)
        assert not discord_bot._command_scope_owned([other], {'Other'}, set())
        status = AsyncMock()
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=55),
            guild_id=10,
            channel_id=20,
            permissions=SimpleNamespace(administrator=False),
            original_response=AsyncMock(return_value=status),
        )
        with (
            patch.object(discord_bot, '_defer', return_value=True) as defer,
            patch.object(discord_bot, '_edit_response', return_value=True) as edit,
        ):
            await command.callback(interaction, 'Denied')
            assert 'Only' in edit.call_args.kwargs['content']
            interaction.permissions.administrator = True
            await menu.callback(
                interaction, SimpleNamespace(message_snapshots=[SimpleNamespace(content=TESTING)])
            )
            assert 'Published' in edit.call_args.kwargs['content']
            interaction.permissions.administrator = False
            interaction.user.id = 14
            await command.callback(interaction, HISTORY)
            assert 'Published' in edit.call_args.kwargs['content']
            assert not defer.call_args.kwargs['ephemeral']
            status.delete.assert_awaited_with(delay=30)

    with patch.object(discord_bot, 'APP', app):
        asyncio.run(run())
    assert {row.body for row in PublicBotFact.query} == {TESTING, HISTORY}


def test_public_notes_are_context_and_revalidated(app):
    from app.telegram_result_chat import current

    link()
    for note in [
        'Shed GB#3 offered M/P/E testing for items that met MOQ.',
        'GB#3 Reta and Tirz met MOQ.',
        'Other GB#3 Semax met MOQ.',
        'Shed GB#4 Selank met MOQ.',
        'Shed GB#3 guaranteed 98% purity.',
    ]:
        manage('tg', 13, note)
    with patch('app.result_chat.build_provider') as provider:
        call = provider.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            SimpleNamespace(output_text='{"action":"fact","topic":"coverage"}'),
            SimpleNamespace(
                output_text='{"answer":"Reta and Tirz qualified for mass, purity and endotoxin testing.","sources":[1,2]}'
            ),
            SimpleNamespace(output_text='{"action":"fact","continuation":true}'),
            SimpleNamespace(output_text='{"answer":"The purity guarantee was 98%.","sources":[5]}'),
        ]
        initial = ask('scope', 'tg:2', 'What testing was performed on Shed GB3?', mentioned=True)
        assert initial.text.startswith('Reta and Tirz qualified') and 'Admin note' not in initial.text
        assert initial.context['query']['cited'] == [1, 2]
        data = json.loads(call.call_args.kwargs['input'])
        assert set(data['notes']) == {'1', '2'}
        assert '99.1%' not in str(data)
        assert 'Reta' not in repr(initial.context)
        remember('scope', 7, initial)
        follow = ask('scope', 'tg:2', 'What purity guarantee did they offer?', reply=7)
        assert '98%' in follow.text and '#5' not in follow.text
        assert follow.context['query']['cited'] == [5]
        assert set(json.loads(call.call_args.kwargs['input'])['notes']) == {'5'}
        assert 'Semax' not in str(call.call_args) and 'Selank' not in str(call.call_args)
        workflow = dict(
            chat='-100', chat_type='group', thread=None, user='2', private=False, lookup=initial.lookup
        )
        assert current(workflow)
        manage('tg', 13, 'forget 2')
        assert not current(workflow)
        assert call.call_count == 4


def test_invalid_synthesis_stays_local(app):
    link()
    manage('tg', 13, HISTORY)
    with (
        patch('app.result_chat._parse', return_value={'action': 'fact'}),
        patch('app.result_chat._complete') as model,
    ):
        for raw in [
            '{"answer":"Invented.","sources":[99]}',
            '{"answer":"Founded in 1981.","sources":[1]}',
            '{"answer":"See https://example.org","sources":[1]}',
            TimeoutError(),
        ]:
            model.side_effect = [raw]
            answer = ask('scope', 'tg:2', 'How did The Shed start?', mentioned=True)
            assert HISTORY in answer.text and 'Invented' not in answer.text


def test_general_and_mixed_questions(app):
    link()
    report = PublicResult.query.filter_by(title='Tirz 30 M/P').one()
    report.item_results = [{'name': 'Purity', 'result': '99.1%'}]
    db.session.commit()
    manage('tg', 13, HISTORY)
    explanation = 'Purity describes the proportion of a sample attributed to the target substance.'
    dose_reply = 'Ask your prescriber to confirm how much to take.'
    with patch('app.result_chat.build_provider') as provider:
        call = provider.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            SimpleNamespace(output_text='{"action":"general","topic":"purity"}'),
            SimpleNamespace(output_text=json.dumps({'answer': explanation})),
            SimpleNamespace(output_text='{"action":"search","interpret_results":true}'),
            SimpleNamespace(output_text=json.dumps({'answer': explanation})),
            SimpleNamespace(output_text='{"action":"general"}'),
            SimpleNamespace(output_text='{"answer":"Our test showed 87%."}'),
            SimpleNamespace(output_text='{"answer":"Purity is the fraction attributed to a target."}'),
            SimpleNamespace(output_text='{"action":"general"}'),
            SimpleNamespace(output_text=json.dumps({'answer': dose_reply})),
        ]
        general = ask('scope', 'tg:2', 'What is purity?', mentioned=True)
        assert general.text == explanation and not general.links
        assert HISTORY not in str(call.call_args_list) and call.call_count == 2
        remember('scope', 3, general)
        mixed = ask(
            'scope', 'tg:2', 'What was the purity of Shed GB3 Tirz 30 and what does purity mean?', reply=3
        )
        assert '99.1%' in mixed.text and explanation in mixed.text and mixed.links
        assert '99.1%' not in str(call.call_args_list[2])
        assert '99.1%' in call.call_args.kwargs['input']
        assert 'private secret' not in str(call.call_args_list)
        assert explanation not in repr(mixed.context)
        assert call.call_count == 4
        assert '87%' not in ask('scope', 'tg:2', 'What is purity?', mentioned=True).text
        dose_answer = ask('scope', 'tg:2', 'How do I dose it?', mentioned=True)
        assert dose_answer.text == dose_reply and not dose_answer.links
        assert call.call_count == 9


def test_measured_result_takes_priority_over_guarantee(app):
    link()
    report = PublicResult.query.filter_by(title='Tirz 30 M/P').one()
    report.item_results = [{'name': 'Purity', 'result': '99.1%'}]
    db.session.commit()
    manage('tg', 13, 'Shed GB#3 Tirz 30 had a 98% purity guarantee.')
    with (
        patch('app.result_chat._parse', return_value={'action': 'search'}),
        patch('app.result_chat._complete') as compose,
    ):
        answer = ask(
            'scope',
            'tg:2',
            'What was the measured purity of Shed GB3 Tirz 30 vs the guarantee?',
            mentioned=True,
        )
        assert '99.1%' in answer.text and answer.links
        compose.assert_not_called()


def test_edit_during_generation_suppresses_stale_fallback(app):
    from app.bot_facts import publish

    admin = link()
    manage('tg', 13, HISTORY)

    def edit_then_timeout(*args):
        publish(admin, 'Unrelated replacement.', PublicBotFact.query.one())
        raise TimeoutError()

    with (
        patch('app.result_chat._parse', return_value={'action': 'fact'}),
        patch('app.result_chat._complete', side_effect=edit_then_timeout),
    ):
        answer = ask('scope', 'tg:2', 'How did The Shed start?', mentioned=True)
        assert 'notes changed' in answer.text
        assert 'replacement' not in answer.text and HISTORY not in answer.text


def test_mpe_uses_notes_before_general_and_rejects_wrong_definition(app):
    link()
    manage('tg', 13, 'Shed GB#3 had M/P/E testing for items that reached MOQ.')
    manage('tg', 13, 'Other GB#3 had M/P/E for Selank.')
    with patch('app.result_chat._complete') as call:
        call.side_effect = [
            '{"action":"fact","topic":"coverage"}',
            '{"answer":"Mass, purity and endotoxin testing applied to qualifying items.","sources":[1]}',
            '{"action":"general","continuation":true}',
            '{"answer":"M/P/E refers to microbial, potency and endotoxin testing.","sources":[1]}',
        ]
        first = ask('s', 'tg:13', 'What testing was performed on Shed GB3?', mentioned=True)
        remember('s', 1, first)
        follow = ask('s', 'tg:13', 'What does M/P/E mean?', reply=1)
        assert 'mass, purity and endotoxin' in follow.text
        assert 'potency' not in follow.text
        assert set(json.loads(call.call_args.args[0])['notes']) == {'1'}
    with patch('app.result_chat._parse', side_effect=TimeoutError):
        assert 'mass, purity and endotoxin' in ask('other', 'dc:2', 'What is MPE?', mentioned=True).text


def test_general_question_gets_standalone_admin_definition(app):
    link()
    definition = 'MPE means mass, purity and endotoxin testing.'
    manage('tg', 13, definition)
    with patch('app.result_chat._complete') as call:
        call.side_effect = [
            '{"action":"general","topic":"testing"}',
            '{"answer":"M/P/E means mass, purity and endotoxin testing.","sources":[1]}',
        ]
        answer = ask('s', 'dc:1', 'What does M/P/E mean?', mentioned=True)
        assert 'mass, purity and endotoxin' in answer.text and '#1' not in answer.text
        assert answer.context['query']['cited'] == [1]
        assert json.loads(call.call_args.args[0])['notes'] == {'1': [definition]}


def test_planner_can_select_public_sources_and_reject_unsupported_lookups(app):
    from app.result_intent import IntentError, validate
    import pytest

    link()
    for plan in [['private_groups'], ['public_results', 'sql'], 'admin_facts', [{'tool': 'delete'}]]:
        with pytest.raises(IntentError, match='invalid_lookups'):
            validate(json.dumps({'action': 'search', 'lookups': plan}))
    manage('tg', 13, 'Shed GB#3 shipped by courier. Registration closed on Friday.')
    with patch('app.result_chat._complete') as call:
        call.side_effect = [
            '{"action":"fact","lookups":["admin_facts"],"terms":["registration"]}',
            '{"answer":"Registration closed on Friday.","sources":[1],"support":{"1":[2]}}',
            '{"action":"search","interpret_results":true,"lookups":["public_results"]}',
            '{"answer":"The two reports show different readings.","sources":[],"support":{}}',
            '{"action":"certificates","lookups":["public_certificates","admin_facts"]}',
            '{"answer":"The reports have attachments and registration closed on Friday.","sources":[1],"support":{"1":[2]}}',
        ]
        fact = ask('a', 'tg:13', 'When did registration close for Shed GB3?', mentioned=True)
        assert fact.text == 'Registration closed on Friday.'
        assert 'courier' not in fact.text and fact.context['query']['cited'] == [1]
        assert all(
            key in call.call_args_list[0].args[2]
            for key in ('admin_facts', 'public_results', 'public_certificates')
        )
        ask('b', 'tg:13', 'How do the T30 results from Shed GB3 look?', mentioned=True)
        data = json.loads(call.call_args.args[0])
        assert data['notes'] == {} and '99.1%' in str(data) and '0.1 EU/mL' in str(data)
        assert 'secret' not in str(data) and 'private' not in str(data)
        answer = ask(
            'c',
            'tg:13',
            'Are there T30 certificates for Shed GB3 and when did registration close?',
            mentioned=True,
        )
        data = json.loads(call.call_args.args[0])
        assert 'Friday' in answer.text and 'Friday' in str(data['notes'])
        assert '99.1%' not in str(data) and '0.1 EU/mL' not in str(data)
        assert all(row['certificates']['attachments'] == 1 for row in data['reports'])
        assert call.call_count == 6
