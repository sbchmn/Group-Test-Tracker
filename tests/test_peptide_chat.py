"""Synthetic public records and findings only."""

from unittest.mock import patch

import pytest

from app import db
from app.models import PublicResult, Tag
from app.result_chat import ask, remember
from app.routes import apply_tags_to_record
from tests.test_result_chat import app


@pytest.fixture
def market(app):
    PublicResult.query.update({'publication_status': 'pending'})
    for title in (
        'Nexora Test',
        'Test',
        'Test Tirz',
        'Test Tags',
        'R30 Flash Buy (08/2026)',
        'New Public Result Image Test',
        'Public Result 1',
    ):
        row = PublicResult(title=title, created_by=1)
        db.session.add(row)
        apply_tags_to_record(row, 'Shed GB#3')
        if title.startswith('R30'):
            apply_tags_to_record(row, 'Shed GB#3, Tirz')
            row.item_results = [
                {'name': 'Net Content', 'result': '31.51 mg'},
                {'name': 'Purity', 'result': '99.90%'},
            ]
    db.session.commit()
    assert len(PublicResult.query.filter_by(publication_status='published').all()) == 7
    assert len(PublicResult.query.filter_by(title='R30 Flash Buy (08/2026)').one().tags) == 2


def question(text, payload='{"action":"list"}', **kwargs):
    with patch('app.result_chat.build_provider') as mock:
        call = mock.return_value.client.with_options.return_value.responses.create
        call.return_value.output_text = payload
        return ask('s', 'tg:1', text, mentioned=True, **kwargs)


@pytest.mark.parametrize(
    'payload',
    [
        '{"action":"list"}',
        '{"action":"list","terms":["tirzepatide"]}',
        '```json\n{"action":"list","terms":["R30"]}\n```',
        '{}',
        'bad',
    ],
)
def test_seven(market, payload):
    answer = question('What certificates are available for tirzepatide?', payload)
    assert 'Test Tirz' in answer.text
    assert 'R30' not in str(answer.links) + answer.text
    assert 'Nexora' not in answer.text


def test_codes(market):
    for text in ('I’m looking for T30 from Shed GB# 3', 'Sad, GHK from Shed GB #3'):
        assert not question(text).links
    for text in (
        'what about Retatrutide 30 from Shed GB #3?',
        'what results are available for R30?',
        'how did R30 Flash Buy from Shed GB 3 turn out?',
    ):
        result = question(text)
        assert 'R30 Flash Buy' in result.text and 'Tirz' not in str(result.links)
    assert '31.51 mg' in result.text and '99.90%' in result.text


def test_labeled_catalog():
    from app.peptides import catalog

    cat = catalog()
    cases = {
        'retatrutide': ['R30', 'R-30', 'R 30', 'r30mg', 'Reta 30', 'Retatrutide 30 mg', 'LY-3437943 0.03g'],
        'tirzepatide': ['T30', 'T-30', 't30mg', 'Tirz 30[mg]', 'tirzepatide 30 mg', 'Mounjaro 30000 mcg'],
        'BPC-157': ['BPC157 5mg', 'BPC-157 5 mg'],
        'TB-500': ['TB500'],
        'GHK-Cu': ['GHK-Cu', 'GHKCU'],
        'KPV': ['KPV'],
        'MOTS-c': ['mots c'],
        'elamipretide': ['SS31', 'SS-31'],
        'CJC-1295': ['CJC-1295 no DAC', 'CJC1295 with DAC'],
        'ipamorelin': ['Ipamorelin'],
        'tesamorelin': ['Tesa'],
        'AOD-9604': ['AOD9604'],
        'bremelanotide': ['PT-141'],
        'Semax': ['Semax'],
        'Selank': ['Selank'],
        'semaglutide': ['Sema', 'Wegovy'],
        'cagrilintide': ['AM-833'],
        'survodutide': ['BI 456906'],
    }
    for name, samples in cases.items():
        for title in samples:
            product = cat.record(title, [])
            assert product['name'] == name, title
            expected = {'tirzepatide': '30 mg', 'retatrutide': '30 mg', 'BPC-157': '5 mg'}.get(name, '')
            assert product['strength'] == expected, title
    for unknown in ('GB#30', 'lot R30', 'model T30', 'R30a', 'R-2026/05', 'BPC1570', '08/2026'):
        assert not cat.parse(unknown)['hits']
    assert cat.record('GHK', [])['status'] == 'ambiguous'
    assert cat.record('R30 T30', [])['status'] == 'ambiguous'
    assert cat.record('R30', ['Tirz'])['status'] == 'conflicting'
    assert cat.record('CJC-1295 no DAC 5mg', [])['strength'] == '5 mg'
    assert cat.record('Tirz 10x2.5mg/vial', [])['pack'] == '10'
    assert cat.record('Tirz 30 IU', [])['strength'] == '30 iu'
    assert cat.record('Tirz 30 mg/mL', [])['strength'] == '30 mg/ml'
    assert cat.record('Tirz measured 31.51mg', [])['strength'] == ''


def test_conversation_and_feedback(market):
    first = question('Any tirz COAs?')
    wrong = PublicResult.query.filter(PublicResult.title.like('R30%')).one()
    first.context['ids'].append(wrong.id)  # Simulate the pre-upgrade reply.
    remember('s', 1, first)
    fixed = question('at least one of those is for Retatrutide, what happened?')
    assert 'Tirz tag' in fixed.text and 'Test Tirz' in fixed.text and 'R30' not in str(fixed.links)
    remember('s', 2, fixed)
    narrow = question('just the 30s from Shed GB 3')
    assert not narrow.links and '30 mg' in narrow.text
    remember('s', 3, narrow)
    switch = question('what about R30?')
    assert 'Shed GB#3' in switch.text and 'retatrutide' in switch.text
    remember('s', 4, switch)
    assert '99.90%' in question('how did it turn out?').text


def test_cli_index_and_isolation(app, tmp_path):
    import json

    from app.models import ProductIndex
    from app.peptides import configured
    from app.product_index import candidates

    config = {
        'products': {'ExamplePeptide': {'aliases': ['xyz'], 'source': 'fixture'}},
        'rules': [
            {'name': 'ExamplePeptide', 'vendor': 'Shed', 'alias': 'EX', 'code': True, 'source': 'fixture'},
            {'name': 'retatrutide', 'vendor': 'Other', 'alias': 'EX', 'code': True, 'source': 'fixture'},
        ],
    }
    path = tmp_path / 'catalog.json'
    path.write_text(json.dumps(config))
    run = app.test_cli_runner()
    args = ['peptide-catalog', '--import-file', str(path), '--preview', 'EX30 from Shed', '--details']
    dry = run.invoke(args=args)
    assert dry.exit_code == 0, dry.exception
    assert 'hidden' not in dry.output and 'draft' not in dry.output and 'private' not in dry.output
    assert 'ExamplePeptide' in dry.output and ProductIndex.query.count() == 0
    for _ in range(2):
        result = run.invoke(args=[*args, '--apply'])
        assert result.exit_code == 0, result.exception
        assert ProductIndex.query.count() == 4
    row = db.session.get(PublicResult, 1)
    row.title = 'EX30'
    db.session.commit()
    assert 'EX30' in question('xyz 30 mg').text
    assert 'EX30' in question('EX30 from Shed').text
    assert not question('EX30 from Other').links
    assert not question('T30 from Shed GB3').text.count('EX30')
    assert 'EX30' not in question('R30').text


def test_blends(app):
    from app.models import NotificationConfig

    db.session.add(
        NotificationConfig(
            key='qa_catalog',
            value='{"products":{"Duo":{"components":{"BPC-157":"5mg","TB-500":"10mg"},"source":"fixture"}}}',
        )
    )
    db.session.add_all(
        [
            PublicResult(title=title, created_by=1)
            for title in ('Duo 15mg', 'BPC157 5mg + TB500 5mg', 'BPC-157 5mg')
        ]
    )
    db.session.commit()
    solo = question('any BPC157?')
    assert 'Duo' not in solo.text and 'TB500' not in solo.text
    blends = question('which blends contain BPC157 5mg?')
    assert 'Duo' in blends.text and 'TB500' in blends.text and 'BPC-157 5mg' not in blends.text
    assert 'Duo' not in question('which blends contain BPC157 15mg?').text
    assert 'Duo' in question('BPC157 5mg + TB500 10mg').text


def test_stale_and_unknown_subjects(app):
    assert not question('any Q999 from Shed GB3?').links
    assert not question('Flibber from Shed GB3?').links
    assert not question('what result for R30 from Jupiter GB#3?').links
    assert not question("what's the weather?").links
    assert '30 mg' in question('what results for T30 from Shed group buy 03?').text


def test_multi_certificate(app):
    from app.models import ResultAttachment

    row = db.session.get(PublicResult, 1)
    row.results_image_key = row.result_attachments[0].storage_key
    db.session.add(ResultAttachment(public_result_id=row.id, storage_key='extra.pdf', label='Identity'))
    db.session.commit()
    answer = question('any T30 COAs from Shed GB3?')
    assert '3 certificates' in answer.text and 'Identity' in answer.text
    assert 'Endo' in answer.text and 'M/P' in answer.text and len(answer.links) == 3
    remember('s', 10, answer)
    assert 'M/P' not in question('only endo').text


def test_suggestion_confirmation_and_review(app):
    payload = '{"action":"certificates","alias":"TZZ","candidate":"tirzepatide"}'
    answer = question('TZZ 30mg?', payload)
    assert not answer.links and 'tirzepatide' in dict(answer.choices)
    remember('s', 1, answer)
    assert 'Tirz 30 M/P' in question('yes').text
    assert not question('TZZ 30mg?').links
    from app.models import ResultChatState

    key = ResultChatState.query.filter(ResultChatState.key.startswith('suggest:')).one().key
    result = app.test_cli_runner().invoke(args=['peptide-catalog', '--approve', key, '--apply'])
    assert result.exit_code == 0, result.exception
    assert 'Tirz 30 M/P' in question('TZZ 30mg?').text


@pytest.mark.parametrize('provider', ['openai', 'xai', 'anthropic'])
def test_provider_scope(app, provider):
    from types import SimpleNamespace

    payload = '{"action":"certificates","terms":["R30"],"tags":["Hidden GB#3"]}'
    with (
        patch('app.result_chat.provider_config', return_value={'name': provider, 'model': 'test'}),
        patch('app.result_chat.build_provider') as factory,
    ):
        client = factory.return_value.client.with_options.return_value
        client.responses.create.return_value.output_text = payload
        client.chat.completions.create.return_value.choices = [
            SimpleNamespace(message=SimpleNamespace(content=payload))
        ]
        client.messages.create.return_value.content = [SimpleNamespace(text=payload)]
        answer = ask('s', 'tg:1', 'T30 from Shed GB3', mentioned=True)
        assert 'M/P' in answer.text and 'Endo' in answer.text
        assert all(
            s not in str(client.mock_calls) for s in ('Hidden', 'secret', 'draft', '99.1%', 'Other value')
        )
        assert 'tirzepatide' in str(client.mock_calls)


def test_telegram_mentions_and_replies(app):
    from app.telegram_result_chat import handle

    cfg = {'qa_enabled': 'true', 'telegram_bot_username': 'BotName'}

    def send(text, user=5, topic=1, reply=None):
        message = {'chat': {'id': -100, 'type': 'supergroup'}, 'message_thread_id': topic, 'text': text}
        if '@BotName' in text:
            message['entities'] = [{'type': 'mention', 'offset': text.index('@BotName'), 'length': 8}]
        if reply:
            message['reply_to_message'] = {'message_id': reply}
        return handle(message, {'id': user}, cfg, None)

    with (
        patch('app.result_chat._parse', side_effect=TimeoutError),
        patch('app.telegram_result_chat.send_telegram_interactive_message', side_effect=range(10, 22)) as post,
    ):
        assert send('Sad, @BotName T30 from Shed GB #3')
        assert '99.1%' in post.call_args.args[1]
        assert send('@BotName only Endo')
        assert '99.1%' not in post.call_args.args[1] and '0.1 EU' in post.call_args.args[1]
        assert not send('how did it turn out?', user=9, reply=10)
        assert not send('how did it turn out?', topic=2, reply=10)
        assert send('how did it turn out?', reply=10)
        assert '99.1%' in post.call_args.args[1]
        assert send('@BotName any T30 COAs?')
        assert 'Other GB' in post.call_args.args[1]


def test_discord_repeated_mentions(app):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app import discord_bot

    bot = SimpleNamespace(user=SimpleNamespace(id=21), has_gateway_lease=lambda: True)
    author = SimpleNamespace(id=5, bot=False)
    channel = SimpleNamespace(id=42, send=AsyncMock(side_effect=[SimpleNamespace(id=i) for i in range(10, 15)]))

    async def run():
        for content, ref in [
            ('<@21> any T30 COAs from Shed GB3?', None),
            ('<@21> only Endo', None),
            ('how did it turn out?', 10),
        ]:
            message = SimpleNamespace(
                author=author,
                channel=channel,
                guild=SimpleNamespace(id=1),
                reference=SimpleNamespace(message_id=ref) if ref else None,
                content=content,
            )
            await discord_bot.DiscordBot.on_message(bot, message)

    with patch.object(discord_bot, 'APP', app), patch('app.result_chat._parse', side_effect=TimeoutError):
        asyncio.run(run())
    replies = [a.args[0] for a in channel.send.call_args_list]
    assert 'M/P' in replies[0] and 'Endo' in replies[0]
    assert 'M/P' not in replies[1] and 'Endo' in replies[1]
    assert '99.1%' in replies[2] and '0.1 EU' in replies[2]


def test_catalog_cost_and_pagination(app):
    from sqlalchemy import event

    from app.models import NotificationConfig
    from app.peptides import configured
    from app.product_index import candidates

    db.session.add_all(PublicResult(title=f'Sema 5mg lot {i}', created_by=1) for i in range(500))
    db.session.add_all(PublicResult(title=f'R30 lot {i}', created_by=1) for i in range(10))
    db.session.commit()
    result = app.test_cli_runner().invoke(args=['peptide-catalog', '--backfill'])
    assert result.exit_code == 0, result.exception
    cat = configured({'qa_aliases': 'tz = tirzepatide'})
    statements = []

    def trace(*args):
        statements.append(args[2])

    event.listen(db.engine, 'before_cursor_execute', trace)
    try:
        assert len(candidates(cat, ['retatrutide']).all()) == 10
    finally:
        event.remove(db.engine, 'before_cursor_execute', trace)
    assert len(statements) == 2
    first = question('any R30?')
    assert len(first.links) == 8 and 'of 10' in first.text
    remember('s', '5', first)
    last = ask('s', 'tg:1', reply='5', choice=first.choices[0][1])
    assert len(last.links) == 2 and not set(first.links) & set(last.links)
    db.session.get(PublicResult, 1).title = 'R30 newly edited'
    db.session.commit()
    assert candidates(cat, ['retatrutide']).count() == 11


def test_cross_compound_matrix_and_no_substitutions(app):
    from app.peptides import catalog, norm
    from app.result_chat import _lookup
    from app.result_intent import interpret

    pairs = [
        ('R30', 'Retatrutide 30mg'),
        ('T30', 'Tirz 30mg'),
        ('Sema', 'Wegovy 1 mg'),
        ('BPC157', 'BPC-157 5mg'),
        ('CJC-1295 with DAC', 'CJC1295 DAC 5mg'),
        ('CJC1295 no DAC', 'CJC-1295 without DAC 5mg'),
        ('GHKCU', 'GHK-Cu 20mg'),
        ('PT141', 'Bremelanotide'),
        ('SS31', 'elamipretide'),
        ('KPV', 'KPV 5mg'),
        ('R3', 'R3'),
        ('R300', 'R300'),
        ('Tirz 30iu', 'Tirz 30iu'),
        ('R30mg/ml', 'R30mg/ml'),
        ('TB500', 'TB-500'),
        ('Cagri', 'Cagrilintide'),
        ('Semax', 'Semax'),
        ('Selank', 'Selank'),
        ('AOD9604', 'AOD-9604'),
        ('MOTSc', 'MOTS-c'),
    ]
    PublicResult.query.update({'publication_status': 'pending'})
    for _, title in pairs:
        db.session.add(PublicResult(title=title, created_by=1))
    db.session.commit()
    cat = catalog()
    for text, title in pairs:
        q = interpret(norm(text), cat.parse(text), {'action': 'list'}, cat, {})
        assert [r.title for r, _ in _lookup(q, cat)] == [title], text
    assert not question('R31.51').links
    assert not question('Tirzepatidee 30 mg').links
    assert not question('GHK').links


def test_accepted_certificate_precision(app):
    from app.models import ResultAnalysisFinding, ResultAnalysisRun

    row = db.session.get(PublicResult, 1)
    run = ResultAnalysisRun(
        public_result_id=1,
        attachment_id=row.result_attachments[0].id,
        source_kind='upload',
        source_reference='example.pdf',
        provider='openai',
        provider_model='fixture',
        status='applied',
    )
    for decision, value in [('accepted', '<0.050 EU/mL'), ('rejected', 'unreviewed secret')]:
        run.findings.append(
            ResultAnalysisFinding(
                source_label='Endotoxin',
                reported_value=value,
                evidence_text='fixture',
                confidence=1,
                proposed_action='create',
                review_decision=decision,
                reviewed_value=value,
            )
        )
    db.session.add(run)
    db.session.commit()
    answer = question('How did T30 from Shed GB3 turn out?')
    assert '<0.050 EU/mL' in answer.text and 'secret' not in answer.text
    assert 'https://example.org/public-results/1' in dict(answer.links).values()


def test_provider_optional_fields_and_preserved_intent(app):
    from app.result_intent import validate

    parsed = validate(
        '{"action":" Certificates ","strength":30,"batch":3,"terms":"T30",'
        '"unit":null,"vendor":null,"tags":null,"subjects":null,'
        '"compounds":[{"name":"tirzepatide","source_span":"T30"}]}'
    )
    assert parsed['strength'] == '30' and parsed['batch'] == '3'
    assert parsed['terms'] == ['T30'] and parsed['tags'] == []
    assert parsed['alias'] == 'T30' and parsed['candidate'] == 'tirzepatide'
    answer = question('Shed GB3 T30', '{"action":"certificates","strength":30,"compounds":null,"vendor":null}')
    assert '2 certificates' in answer.text and '99.1%' not in answer.text


def test_parser_failure_reasons_are_safe(app, tmp_path, caplog):
    from app.models import NotificationConfig

    path = tmp_path / 'diagnostics.log'
    app.config['RESULT_ANALYSIS_DIAGNOSTIC_LOG_PATH'] = str(path)
    with patch.dict('os.environ', {'OPENAI_API_KEY': ''}):
        for payload, reason in [
            ('{"action":"private-marker"}', 'invalid_action'),
            ('{"action":"search","terms":{"private-marker":1}}', 'invalid_terms'),
            ('private-marker', 'invalid_json'),
            ('{"action":"search","compounds":[false]}', 'invalid_compounds'),
        ]:
            answer = question('T30 from Shed GB3 private-marker', payload)
            assert '99.1%' in answer.text
            assert reason in caplog.text and reason in path.read_text()
        NotificationConfig.query.filter_by(key='result_analysis_openai_api_key').one().value = ''
        db.session.commit()
        answer = question('Shed GB3 T30')
        assert '99.1%' in answer.text
        assert 'missing_api_key' in caplog.text and 'missing_api_key' in path.read_text()
    assert 'private-marker' not in caplog.text + path.read_text()


def test_provider_failure_is_not_a_validation_error(app, tmp_path, caplog):
    from app.models import NotificationConfig

    path = tmp_path / 'diagnostics.log'
    app.config['RESULT_ANALYSIS_DIAGNOSTIC_LOG_PATH'] = str(path)
    with patch('app.result_chat.build_provider', side_effect=ValueError('private-marker')):
        assert '99.1%' in ask('scope', 'tg:1', 'Shed GB3 T30', mentioned=True).text
    assert 'provider_error' in caplog.text
    db.session.add(NotificationConfig(key='result_analysis_openai_enabled', value='false'))
    db.session.commit()
    assert '99.1%' in question('Shed GB3 T30').text
    assert 'provider_disabled' in caplog.text
    assert 'private-marker' not in caplog.text + path.read_text()


def test_parser_runtime_rate_limit_is_safe(app, tmp_path, caplog):
    app.config['RESULT_ANALYSIS_DIAGNOSTIC_LOG_PATH'] = str(tmp_path / 'diagnostics.log')
    failure = RuntimeError('private-provider-body')
    failure.status_code = 429
    with patch('app.result_chat.build_provider', side_effect=failure):
        answer = ask('scope', 'tg:1', 'Shed GB3 T30 private-question', mentioned=True)
    assert '99.1%' in answer.text
    entries = [r for r in caplog.records if 'operation=public_result_parser' in r.getMessage()]
    assert len(entries) == 1 and entries[0].levelname == 'WARNING'
    line = entries[0].getMessage()
    assert 'outcome=local_fallback' in line and 'reason=rate_limited' in line and 'http_status=429' in line
    assert 'private-' not in line and '99.1%' not in line


def test_report_before_quality_answer(market):
    import json
    from app.bot_facts import publish
    from app.models import User
    from app.telegram_result_chat import current

    admin = User.query.one()
    publish(admin, 'GB#3 had 98% purity and 90% fill guarantees. Tirz and Reta met MOQ.')
    publish(admin, 'Other GB#3 guaranteed 87% purity.')
    publish(admin, 'Shed GB#30 guaranteed 82% purity.')
    prompt = 'How do the R30 results from Shed GB#3 look, are they quality?'
    with patch('app.result_chat._complete') as model:
        model.side_effect = [
            '{"action":"general","explanation":"Please provide the report details."}',
            '{"answer":"Purity was 99.90%. Net content was 1.51 mg (5.03%) above the label. These readings cannot establish safety.","sources":[1],"support":{"1":[1]}}',
        ]
        result = ask('s', 'tg:1', prompt, mentioned=True)
        assert '5.03%' in result.text and 'provide' not in result.text
        assert 'Admin note' not in result.text and result.context['report_sources'] == [1]
        assert 'R30 Flash Buy' in result.text and '31.51 mg' in result.text and len(result.links) == 2
        data = json.loads(model.call_args.args[0])
        assert '99.90%' in data['reports'][0]['published']
        assert '1.51 mg' in data['reports'][0]['calculation']
        assert set(data['notes']) == {'1'}
        assert 'secret' not in str(data) and 'https://' not in str(data)
        assert '99.90%' not in str(result.context)
        workflow = dict(
            chat='-100',
            chat_type='group',
            thread=None,
            user='2',
            private=False,
            lookup=result.lookup,
            text=result.text,
            context=result.context,
            links=[list(l) for l in result.links],
        )
        assert current(workflow)
        PublicResult.query.filter_by(title='R30 Flash Buy (08/2026)').one().publication_status = 'pending'
        db.session.commit()
        assert not current(workflow)
        assert model.call_count == 2


def test_quality_invalid_answer_and_withdrawal(market):
    with patch('app.result_chat._complete') as model:
        model.side_effect = ['{"action":"search"}', '{"answer":"The purity is 97%."}']
        result = ask('s', 'tg:1', 'Are the R30 results good quality?', mentioned=True)
        assert '97%' not in result.text and '99.90%' in result.text
        remember('s', 1, result)

        def withdraw(question, *args):
            if '"reports"' in question:
                PublicResult.query.filter_by(
                    title='R30 Flash Buy (08/2026)'
                ).one().publication_status = 'pending'
                db.session.commit()
                return '{"answer":"Measured net content was 31.51 mg."}'
            return '{"action":"general","continuation":true}'

        model.side_effect = withdraw
        changed = ask('s', 'tg:1', 'Is that good?', reply=1)
        assert 'changed' in changed.text and '31.51' not in changed.text and not changed.links


def test_guarantees_and_followup_use_distinct_evidence(market):
    import json
    from app.bot_facts import publish
    from app.models import User

    note = (
        'Shed GB#3 included a vendor guarantee of at least 98% purity and at least 90% fill '
        'for items that reached MOQ. R30 and 5-Amino-1MQ reached MOQ and were eligible for '
        'Mass, Purity, and Endotoxin (M/P/E) testing.'
    )
    publish(User.query.one(), note)
    question_text = 'what where the guarantees included in shed GB 3'
    with patch('app.result_chat._complete') as model:
        model.side_effect = [
            '{"action":"fact"}',
            json.dumps({'answer': note, 'sources': [1]}),
            json.dumps({'answer': note, 'sources': [1]}),
            '{"action":"fact","continuation":true}',
            '{"answer":"Yes. Purity was 99.90% and fill was 105.03% of label, both above the guarantees.","sources":[1],"support":{"1":[1,2]}}',
        ]
        first = ask('s', 'tg:1', question_text, mentioned=True)
        assert '98%' in first.text and '90%' in first.text and 'minimum order quantity' in first.text
        assert 'R30' not in first.text and 'testing' not in first.text and 'Admin note' not in first.text
        assert '5-Amino' in model.call_args.args[0]
        assert first.context['query']['cited'] == [1]
        remember('s', 7, first)
        second = ask('s', 'tg:1', 'Did R30 meet those guarantees?', reply=7)
        assert second.text.startswith('Yes.') and '105.03%' in second.text and '31.51 mg' in second.text
        assert 'Admin note' not in second.text and second.context['report_sources'] == [1]
        assert 'R30' in ' '.join(json.loads(model.call_args.args[0])['notes']['1'])
    with patch('app.result_chat._parse', side_effect=TimeoutError):
        fallback = ask('other', 'dc:1', question_text, mentioned=True)
        assert '98%' in fallback.text and '90%' in fallback.text and 'minimum order quantity' in fallback.text
        assert 'R30' not in fallback.text and 'Admin note' not in fallback.text
        assert fallback.context['query']['cited'] == [1]


def test_moq_condition_does_not_cross_from_testing_to_guarantee(market):
    import json
    from app.bot_facts import publish
    from app.models import User

    note = (
        'Shed GB#3 included Mass, Purity, and Endotoxin testing for items that reached MOQ. '
        'The R30 and 5-Amino-1MQ reached MOQ. The vendor guaranteed 98% or greater purity and 90% or greater fill.'
    )
    publish(User.query.one(), note)
    question_text = 'what where the guarantees included in shed GB 3'
    with patch('app.result_chat._complete') as model:
        for bad in [
            'The vendor guaranteed at least 98% purity and at least 90% fill for items that reached MOQ.',
            'The vendor guaranteed at least 90% purity and at least 98% fill.',
            'The vendor guaranteed at least 98% purity and at least 90% fill. — Admin note #1',
        ]:
            model.side_effect = [
                '{"action":"fact"}',
                json.dumps({'answer': bad, 'sources': [1], 'support': {'1': [3]}}),
            ]
            first = ask('s', 'tg:1', question_text, mentioned=True)
            assert first.text == 'The vendor guaranteed at least 98% purity and at least 90% fill.'
            assert len(json.loads(model.call_args.args[0])['notes']['1']) == 3
            assert first.context['query']['cited'] == [1]
        remember('s', 9, first)
        model.side_effect = [
            '{"action":"search","lookups":["public_results","admin_facts"]}',
            '{"answer":"Yes. Purity was 99.90% and fill was 105.03% of label.","sources":[1],"support":{"1":[3]}}',
        ]
        follow = ask('s', 'tg:1', 'Did R30 meet those guarantees?', reply=9)
        assert follow.text.startswith('Yes.') and '31.51 mg' in follow.text
        assert 'MOQ' in model.call_args.args[0] and '98%' in model.call_args.args[0]
    with patch('app.result_chat._parse', side_effect=TimeoutError):
        fallback = ask('other', 'dc:1', question_text, mentioned=True)
        assert fallback.text == first.text


def test_five_amino_public_result(app):
    from app.models import NotificationConfig, ResultAttachment, ResultChatState

    db.session.add(NotificationConfig(key='qa_minute', value='20'))
    title = '5-Amino-1MQ Shed GB#1'
    row = PublicResult(
        title=title,
        created_by=1,
        item_results=[
            {'name': 'Purity', 'result': '99.91%'},
            {'name': 'Net Content', 'result': '53.49 mg'},
            {'name': 'Identity', 'result': 'Confirmed'},
        ],
    )
    db.session.add(row)
    apply_tags_to_record(row, '5Amino, M/P, Shed GB#1')
    db.session.flush()
    db.session.add(ResultAttachment(public_result_id=row.id, label='Original certificate', storage_key='5.pdf'))
    db.session.commit()

    for payload in ('{"action":"list"}', '{"action":"search","lookups":["public_results"]}', 'bad'):
        answer = question('do you have any 5 amino results?', payload)
        assert title in answer.text and answer.context['ids'] == [row.id]
        assert title in dict(answer.links)
        assert not answer.context['query'].get('strength')

    result = question('What were the results for 5Amino in Shed GB#1?', '{"action":"search"}')
    assert all(value in result.text for value in ('99.91%', '53.49 mg', 'Confirmed'))
    assert not question('Any 5 amino 53.49 mg results?').links

    # A plausible, unfamiliar numeric alias needs confirmation, never auto-learning.
    payload = '{"action":"list","alias":"5AM1","candidate":"5-Amino-1MQ"}'
    menu = question('Any 5AM1 results?', payload)
    assert not menu.links and '5 amino 1 mq' in dict(menu.choices)
    assert not ResultChatState.query.filter(ResultChatState.key.startswith('suggest:')).count()
    assert not question('Any 5AM2 results?', payload.replace('5AM1', '5AM2')).choices
    row.publication_status = 'pending'
    db.session.commit()
    assert not question('Any 5AM1 results?', payload).choices
    assert not question('Any 5 amino results?').links


def test_unlisted_product_discovery(app):
    from app.peptides import catalog

    assert not catalog().parse('5 amino')['hits']
    for title, tag in [
        ('42-Nova-7Q 50 mg', '42Nova'),
        ('142-Nova-7Q', '142Nova'),
        ('Other test', '42NovaHidden'),
        ('42-Nova-7Q hidden', 'Hidden GB#3'),
    ]:
        row = PublicResult(title=title, created_by=1)
        db.session.add(row)
        apply_tags_to_record(row, tag)
    db.session.commit()
    result = question('Do you have any 42 nova results?', '{"action":"list","terms":["42 nova"]}')
    assert [name for name, _ in result.links] == ['42-Nova-7Q 50 mg']
    assert not question('Any 42 nova 5 mg results?').links
    assert not question('Any 42 nova 8q results?').links
    assert not question('Any 42 nova hidden results?').links
    unrelated = question('Any 42 nova results?', '{"action":"list","terms":["Tirz"]}')
    assert unrelated.links == result.links


def test_result_availability_and_reply_use_findings(app):
    from app.models import ResultAttachment

    readings = {
        'Identity': 'Tesamorelin',
        'Purity': '99.87%',
        'Net Content': '20.60 mg',
        'Appearance': 'White Lyophilized Powder',
    }
    row = PublicResult(
        title='Tesa 20mg', created_by=1, item_results=[{'name': k, 'result': v} for k, v in readings.items()]
    )
    db.session.add(row)
    db.session.flush()
    db.session.add(
        ResultAttachment(public_result_id=row.id, label='Original certificate', storage_key='20.pdf')
    )
    db.session.commit()
    listing = '{"action":"availability","lookups":["public_certificates"]}'
    first = question('Are there any results available for Tesamorelin?', listing)
    assert all(value in first.text for value in readings.values())
    assert row.title in dict(first.links)
    documents = question('Any certificates for Tesamorelin?', listing)
    assert 'Original certificate' in documents.text and '99.87%' not in documents.text
    remember('s', 1, documents)
    # A new publication must not change the subject of a reply to the listing.
    db.session.add(PublicResult(title='Tesa 10mg', created_by=1))
    db.session.commit()
    follow = question(
        'Thanks, what were the results?', '{"action":"previous","lookups":["public_results"]}', reply=1
    )
    assert all(value in follow.text for value in readings.values())
    assert follow.links == first.links


def test_report_reference_and_navigation_are_distinct(app):
    latest = question('Latest T30 in Shed GB3?', '{"action":"latest"}')
    assert '0.1 EU/mL' in latest.text
    remember('s', 1, latest)
    follow = question('Show me the readings', '{"action":"previous"}', reply=1)
    assert '0.1 EU/mL' in follow.text and '99.1%' not in follow.text
    older = question('Show me the older report', '{"action":"search"}', reply=1)
    assert '99.1%' in older.text and '0.1 EU/mL' not in older.text
    remember('s', 2, older)
    assert question('What were its findings?', 'bad', reply=2).links == older.links


def test_findings_followup_preserves_complementary_reports(app):
    menu = question('List links for T30 from Shed GB3')
    remember('s', 1, menu)
    details = question(
        'What are the measurements?', '{"action":"certificates","lookups":["public_certificates"]}', reply=1
    )
    assert '99.1%' in details.text and '0.1 EU/mL' in details.text
    assert details.links == menu.links


@pytest.mark.parametrize(
    'payload', ['{"action":"search","terms":["Delta 42"]}', '{"action":"search","continuation":true}', 'bad']
)
def test_new_result_subject_replaces_displayed_report(app, payload):
    first = question('T30 from Shed GB3')
    remember('s', 1, first)
    row = PublicResult(
        title='Delta-42 20mg', created_by=1, item_results=[{'name': 'Identity', 'result': 'Confirmed'}]
    )
    db.session.add(row)
    apply_tags_to_record(row, 'Shed GB#3')
    db.session.commit()
    for prompt in (
        'Any results available for Delta 42?',
        'Any Delta 42 20mg results?',
        'Any Delta 42 results from Shed GB3?',
    ):
        answer = question(prompt, payload, reply=1)
        assert 'Confirmed' in answer.text and 'Tirz' not in answer.text
    miss = question('Any Delta 42 30mg results from Shed GB3?', payload, reply=1)
    assert not miss.links and not miss.context


def test_batch_inventory_after_product_needs_addressing_and_resets_filters(market):
    from app.telegram_result_chat import handle

    cfg = {'qa_enabled': 'true', 'telegram_bot_username': 'BotName'}

    def send(text, reply=None):
        message = {'chat': {'id': -100, 'type': 'supergroup'}, 'text': text}
        if '@BotName' in text:
            message['entities'] = [{'type': 'mention', 'offset': text.index('@BotName'), 'length': 8}]
        if reply:
            message['reply_to_message'] = {'message_id': reply}
        return handle(message, {'id': 5}, cfg, None)

    with (
        patch('app.result_chat._parse', return_value={'action': 'search', 'continuation': True}) as parse,
        patch('app.telegram_result_chat.send_telegram_interactive_message', side_effect=[10, 11, 12]) as post,
    ):
        assert send('Tell me about the reta from GB#3 @BotName')
        assert 'R30 Flash Buy' in post.call_args.args[1] and 'Test Tirz' not in post.call_args.args[1]
        question_text = 'What results are available for GB#3?'
        assert not send(question_text)
        assert parse.call_count == 1
        assert send(question_text, 10)
        assert 'name' not in post.call_args.kwargs['continuation']['context']['query']
        page = post.call_args.kwargs['continuation']['context']
        assert len(page['ids']) == 4
        choice = next(key for key in page['allowed'] if key.startswith('page:'))
        more = ask('tg:5:-100:None', 'tg:5', reply=11, choice=choice)
        assert 'Test Tirz' in more.text
        assert len(set(page['ids'] + more.context['ids'])) == 7
        assert send('What about GB#4?', 10)
        assert 'retatrutide' in post.call_args.args[1]


@pytest.mark.parametrize(
    'prompt,other',
    [
        ('What results are available for GB#3?', False),
        ('What about all the results available for GB#3?', False),
        ('Were any other results available for that GB?', True),
    ],
)
def test_batch_followup_without_planner_scope(market, prompt, other):
    first = question('Tell me about the reta from GB#3', '{"action":"search"}')
    remember('s', 1, first)
    answer = question(prompt, '{"action":"search","continuation":true}', reply=1)
    assert 'name' not in answer.context['query']
    choice = next(iter(answer.context['allowed']))
    remember('s', 2, answer)
    more = ask('s', 'tg:1', reply=2, choice=choice)
    shown = set(answer.context['ids'] + more.context['ids'])
    assert len(shown) == (6 if other else 7)
    assert (first.context['ids'][0] in shown) != other


def test_model_scope_with_implicit_batch(app):
    from tests.test_assistant import response
    from app.result_intent import validate, IntentError

    with pytest.raises(IntentError, match='invalid_result_scope'):
        validate('{"action":"search","result_scope":"everything"}')
    first = question('Latest T30 from Shed GB3?')
    remember('s', 1, first)
    for scope, expected in [
        ('batch', {1, 2, 5}),
        ('other_in_batch', {1, 5}),
        ('displayed', {2}),
        ('product', {1, 2}),
    ]:
        with patch('app.result_chat.build_provider') as build:
            call = build.return_value.client.with_options.return_value.responses.create
            call.side_effect = [
                response('openai', 'public_results', {'action': 'search', 'continuation': True, 'result_scope': scope}),
                response('openai', text='{"answer":"Here are the requested readings.","sources":[],"support":{}}'),
            ]
            answer = ask('s', 'tg:1', 'Can you walk me through it?', reply=1)
            assert set(answer.context.get('ids', [])) == expected, (scope, answer)
            assert 'Other value' not in answer.text and 'secret' not in answer.text
            assert 'result_scope' in call.call_args_list[0].kwargs['tools'][0]['parameters']['properties']


@pytest.mark.parametrize('needs_batch', [False, True])
def test_guarantee_comparison_uses_saved_style_and_goal_in_preview(app, market, needs_batch):
    import json
    import re

    from app.bot_facts import publish
    from app.models import NotificationConfig, User
    from tests.test_assistant import response

    style = 'Sound like a witty neighbor. Give the punchline with the result.'
    db.session.add(NotificationConfig(key='qa_instructions', value=style))
    publish(User.query.one(), 'Shed GB#3 guaranteed at least 98% purity.')
    publish(User.query.one(), 'Other GB#3 guaranteed at least 87% purity.')
    client = app.test_client()
    client.post('/login', data={'username': 'owner', 'password': 'secret'})
    url = '/admin/settings/result-analysis/assistant'
    question = 'How did the R30 from buy #3 compare to the guarantees?'
    clarification = response('openai', text=json.dumps({
        'action': 'clarify', 'question': 'Which vendor or batch identifier was the R30 from?',
    }))
    wrong_route = response('openai', 'public_results', {
        'action': 'links', 'result_scope': 'tag_pages', 'tags': ['GB #3'], 'terms': ['GB #3'],
        'topic': 'find Group Buy #3',
    })
    summary = 'Purity cleared the bar at 99.90% vs ≥98%. Somebody give that vial a tiny trophy.'
    composition = response('openai', text=json.dumps({
        'answer': summary, 'sources': [1], 'support': {'1': [1]},
    }))
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [clarification, *([wrong_route] if needs_batch else []), composition]
        data = {'action': 'test', 'question': question}
        if needs_batch:
            first = client.post(url, data={**data, 'question': question.replace(' from buy #3', '')})
            token = re.search('name="conversation" value="([^"]+)"', first.text)[1]
            assert 'Waiting for clarification' in first.text
            data.update(question='GB #3', conversation=token)
        page = client.post(url, data=data)
        assert summary in page.text
        assert 'Public tag result pages' not in page.text
        assert style in call.call_args.kwargs['instructions']
        payload = json.loads(call.call_args.kwargs['input'])
        assert 'guarantees' in payload['question']
        assert '98%' in str(payload['notes']) and '87%' not in str(payload['notes'])
        assert payload['reports'][0]['product'] == 'retatrutide'
        assert payload['reports'][0]['label'] == '30 mg'
        if needs_batch:
            prior = payload['conversation_newest_first'][0]['subject']
            assert prior['pending'] and prior['strength'] == '30 mg'
            assert 'guarantees' in prior['goal']


@pytest.mark.parametrize('question,parallel', [
    ('How did the results for GB#3 compare to the guarantees?', True),
    ('How did the results compare to those guarantees?', False),
])
def test_batch_policy_then_mixed_product_comparison(market, question, parallel):
    import json

    from app.bot_facts import publish
    from app.models import NotificationConfig, User
    from app.telegram_result_chat import current
    from tests.test_assistant import response

    PublicResult.query.filter(~PublicResult.title.in_(['R30 Flash Buy (08/2026)', 'Public Result 1'])).update(
        {'publication_status': 'pending'}
    )
    second = PublicResult.query.filter_by(title='Public Result 1').one()
    second.item_results = [
        {'name': 'Mass, Purity, & ID', 'result': 'Pass / 99.49% / Tirzepatide'},
        {'name': 'Endotoxin', 'result': 'Pass / 0.01 EU/ml'},
    ]
    style = 'Answer like a witty regular in the group.'
    db.session.add(NotificationConfig(key='qa_instructions', value=style))
    publish(User.query.one(), (
        'Shed GB#3 included Mass, Purity, and Endotoxin testing for items that reached MOQ. '
        'The R30 and 5-Amino-1MQ reached MOQ. The vendor guaranteed 98% or greater purity and 90% or greater fill.'
    ))

    def compose(text):
        return response('openai', text=json.dumps(dict(answer=text, sources=[1], support={'1': [3]})))

    policy = 'GB#3 came with a minimum of 98% purity and 90% fill. The fine print was feeling generous.'
    comparison = (
        'Shed GB#3 · R30 Flash Buy (08/2026)\n'
        'Purity cleared the bar at 99.90% vs ≥98%. Fill passed at ≈105.03% vs ≥90%.\n'
        'Shed GB#3 · Public Result 1\n'
        'Purity passed at 99.49% vs ≥98%. Fill is unverified (reading missing). The scale took the day off.'
    )
    plan = response('openai', 'public_results', {'action': 'compare', 'result_scope': 'batch'})
    if parallel:
        notes = response('openai', 'admin_facts', {'action': 'fact'})
        notes.output[0].call_id = 'notes'
        plan.output.extend(notes.output)
    with patch('app.result_chat.build_provider') as build:
        call = build.return_value.client.with_options.return_value.responses.create
        call.side_effect = [
            response('openai', 'admin_facts', {'action': 'fact'}),
            compose(policy),
            plan,
            compose(comparison.replace('Fill is unverified', 'Fill passed')),
            compose(comparison),
        ]
        first = ask('s', 'tg:1', 'What are the guarantees for GB#3?', mentioned=True)
        assert first.text == policy
        assert first.context['query']['focus'] == 'guarantee'
        remember('s', 1, first)
        answer = ask('s', 'tg:1', question, reply=1)
        assert answer.text == comparison
        assert answer.context['report_sources'] == [1]
        assert len(answer.links) == 3
        assert call.call_count == 5
        for index in (1, 3, 4):
            assert style in call.call_args_list[index].kwargs['instructions']
        payload = json.loads(call.call_args.kwargs['input'])
        assert payload['correction'] == 'incorrect_comparison_verdict'
        assert len(payload['verified_comparisons']) == 4
        assert 'tools' not in call.call_args.kwargs
    workflow = dict(chat='-100', chat_type='group', thread=None, user='1', private=False,
                    lookup=answer.lookup, text=answer.text, context=answer.context,
                    links=[list(link) for link in answer.links])
    assert current(workflow)
    assert not current(dict(workflow, text='Altered'))
    second.publication_status = 'pending'
    db.session.commit()
    assert not current(workflow)
