"""Local Chrome checks for mixed queue and BST administration; no live delivery."""
import base64
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
from datetime import datetime
from urllib.request import urlopen

from websockets.sync.client import connect
from werkzeug.serving import make_server, WSGIRequestHandler

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app import create_app, db
from app.models import BSTGroup, BSTTopic, BSTVendor, GroupTest, NotificationConfig, Participation, ResultAnalysisRun, User
from app import bst_service as bst


work = tempfile.TemporaryDirectory(prefix='gtm-bst-browser-', ignore_cleanup_errors=(os.name == 'nt'))
folder = Path(work.name)
artifacts = Path(os.environ.get('BROWSER_ARTIFACTS_DIR') or tempfile.mkdtemp(prefix='gtm-bst-screenshots-'))
artifacts.mkdir(parents=True, exist_ok=True)
app = create_app({'TESTING': True, 'WTF_CSRF_ENABLED': False, 'SECRET_KEY': 'browser-test-only',
                  'SQLALCHEMY_DATABASE_URI': 'sqlite:///' + str(folder / 'browser.db'),
                  'NOTIFICATION_LOG_PATH': str(folder / 'notifications.log')})
def telegram(method, payload):
    uid = payload.get('user_id', 900)
    return True, {'result': {'id': uid, 'status': 'administrator', 'can_delete_messages': True,
                             'user': {'id': uid, 'is_bot': uid == 900}}}


bst._telegram_api_post = telegram
bst.send_notification_message = lambda *args, **kwargs: True
bst.send_mailjet_message = lambda *args, **kwargs: True
with app.app_context():
    db.create_all()
    db.session.add(NotificationConfig(key='telegram_bot_username', value='BSTBrowserTestBot'))
    admin = User(username='browser-admin', email='admin@example.com', is_admin=True, telegram_user_id='99')
    admin.set_password('secret')
    db.session.add(admin)
    topic = BSTTopic(group=BSTGroup(chat_id='-1001'), chat_id='-1001', thread_id=7,
                     name='Community BST Listings', code='testcode', enabled=True, options={})
    db.session.add(topic)
    db.session.flush()
    test = GroupTest(title='Shared queue recruiting test', status='recruiting', created_by=admin.id)
    db.session.add(test)
    db.session.flush()
    db.session.add(Participation(user_id=admin.id, group_test_id=test.id, name='Pending participant', approved=False, denied=False))
    db.session.add(ResultAnalysisRun(group_test_id=test.id, source_kind='link', source_reference='https://example.com/coa.pdf',
                                     provider='openai', provider_model='example-model', status='failed', error_message='Review this analysis failure.'))
    vendor = BSTVendor(topic_id=topic.id, group_id=topic.group_id, telegram_user_id='42', status='pending', submitted_at=datetime.utcnow(),
                        draft={'vendor_name': 'Example vendor', 'email': 'vendor@example.com', 'guarantees': 'Replacement for damaged deliveries. ' * 20,
                               'dispute_contact': '@vendor_support', 'dispute_process': 'Contact support with order details within fourteen days.'})
    db.session.add(vendor)
    db.session.commit()
    topic_id, vendor_id = topic.id, vendor.id


class QuietHandler(WSGIRequestHandler):
    def log(self, *args):
        pass


server = make_server('127.0.0.1', 0, app, request_handler=QuietHandler)
threading.Thread(target=server.serve_forever, daemon=True).start()
base = f'http://127.0.0.1:{server.server_port}'
profile = folder / 'chrome-profile'
log = open(folder / 'chrome.log', 'w')
chrome = subprocess.Popen([os.environ.get('CHROME_BINARY', r'C:\Program Files\Google\Chrome\Application\chrome.exe'),
    '--headless=new', '--no-first-run', '--no-default-browser-check', '--disable-gpu', '--in-process-gpu',
    '--disable-features=NetworkServiceSandbox', '--enable-features=NetworkServiceInProcess', '--no-sandbox', '--ignore-certificate-errors',
    '--remote-debugging-port=0', '--remote-allow-origins=*', '--user-data-dir=' + str(profile), 'about:blank'],
    stdout=subprocess.DEVNULL, stderr=log, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
ws = None
try:
    deadline = time.time() + 25
    while not (profile / 'DevToolsActivePort').exists() and time.time() < deadline:
        time.sleep(.1)
    port = (profile / 'DevToolsActivePort').read_text().splitlines()[0]
    tabs = json.load(urlopen('http://127.0.0.1:' + port + '/json/list'))
    ws = connect(next(tab['webSocketDebuggerUrl'] for tab in tabs if tab['type'] == 'page'), max_size=20000000, proxy=None, compression=None)
    sequence = 0
    exceptions = []

    def call(method, params=None):
        global sequence
        sequence += 1
        ident = sequence
        ws.send(json.dumps({'id': ident, 'method': method, 'params': params or {}}))
        while True:
            result = json.loads(ws.recv(timeout=30))
            if result.get('method') == 'Runtime.exceptionThrown':
                exceptions.append(result['params'])
            if result.get('id') == ident:
                if 'error' in result:
                    raise RuntimeError(result['error'])
                return result.get('result', {})

    def js(expression):
        result = call('Runtime.evaluate', {'expression': expression, 'returnByValue': True, 'awaitPromise': True})
        if 'exceptionDetails' in result:
            raise RuntimeError(result['exceptionDetails'])
        return result.get('result', {}).get('value')

    def wait(expression):
        deadline = time.time() + 20
        probe = f'(() => {{ try {{ return ({expression}); }} catch (err) {{ if (err instanceof TypeError) return false; throw err; }} }})()'
        while time.time() < deadline:
            if js(probe):
                return
            time.sleep(.1)
        raise RuntimeError('Timed out: ' + expression)

    def navigate(path):
        call('Page.navigate', {'url': base + path})
        wait('document.readyState === "complete" && location.pathname === ' + json.dumps(path.split('?')[0]))

    def value(selector, content):
        js('document.querySelector(' + json.dumps(selector) + ').value=' + json.dumps(content))

    call('Runtime.enable')
    navigate('/login')
    value('[name=username]', 'browser-admin')
    value('[name=password]', 'secret')
    js('document.querySelector("form").submit()')
    wait('location.pathname === "/dashboard" && document.readyState === "complete"')
    # Browser input must work; assigning .value directly bypasses readonly and
    # would miss an Add Topic form that real users cannot type into.
    navigate('/admin/bst/topics/new')
    for field, content in {'name': 'Keyboard-created topic', 'chat_id': '-1001', 'thread_id': '9'}.items():
        selector = '[name=' + field + ']'
        js('document.querySelector(' + json.dumps(selector) + ').focus()')
        call('Input.insertText', {'text': content})
        assert js('document.querySelector(' + json.dumps(selector) + ').value') == content, field + ' did not accept typing'
    js('document.querySelector("button[type=submit], form button").click()')
    wait('location.pathname.startsWith("/admin/bst/topics/") && !location.pathname.endsWith("new") && document.readyState === "complete"')
    second_topic_path = js('location.pathname')
    assert js('document.querySelector("[name=name]").value') == 'Keyboard-created topic'
    assert js('!document.querySelector("[name=name]").readOnly && document.querySelector("[name=chat_id]").readOnly && document.querySelector("[name=thread_id]").readOnly')
    navigate(f'/admin/bst/topics/{topic_id}')
    value('#approval-mode', 'simple')
    js('document.querySelector("#approval-mode").form.submit()')
    wait('document.body.textContent.includes("Group approval mode saved.")')
    assert js('document.querySelector("#approval-mode").value') == 'simple'
    value('#approval-mode', 'formal')
    js('document.querySelector("#approval-mode").form.submit()')
    wait('document.querySelector("#approval-mode").value === "formal"')
    value('#pool-name', 'Browser pool')
    value('#pool-minutes', '60')
    value('#pool-allowance', '2')
    js('document.querySelector("#pool-name").form.submit()')
    wait('document.querySelector("h3").textContent === "Review cooldown change"')
    assert js('document.body.textContent.includes("Browser pool: 2 listings per 60 minutes")')
    js('document.querySelector("input[name=expected]").form.submit()')
    wait('document.body.textContent.includes("Cooldown settings saved.")')
    assert js('document.querySelector("#cooldown-pool").selectedOptions[0].text.includes("Browser pool")')
    pool_id = js('document.querySelector("#cooldown-pool").value')
    navigate(second_topic_path)
    value('#cooldown-pool', pool_id)
    js('document.querySelector("#cooldown-pool").form.submit()')
    wait('document.querySelector("h3").textContent === "Review cooldown change"')
    assert js('document.body.textContent.includes("Locations under the proposed policy: Keyboard-created topic, Community BST Listings")')
    js('document.querySelector("input[name=expected]").form.submit()')
    wait('document.body.textContent.includes("Cooldown settings saved.")')
    assert js('document.body.textContent.includes("Review saved settings before activation")')
    js('document.querySelector("form[action$=\'/activate\']").requestSubmit()')
    wait('document.body.textContent.includes("B/S/T moderation is active for this location.")')
    navigate(f'/admin/bst/topics/{topic_id}')
    value('#delegate-id', '43')
    js('document.querySelector("#delegate-role-moderator").click()')
    js('document.querySelector("#delegate-id").form.submit()')
    wait('document.body.textContent.includes("Group permissions saved.")')
    questions = js('document.querySelector("#application-questions").value')
    value('#application-questions', questions + '\nregion | optional | Service region')
    js('document.querySelector("#application-questions").form.submit()')
    wait('document.body.textContent.includes("Application questions saved.")')
    assert 'Service region' in js('document.querySelector("#application-questions").value')
    navigate(f'/admin/bst/topics/{topic_id}/health')
    assert js('document.body.textContent.includes("Pending message deletions") && document.body.textContent.includes("Delete Messages verified") && document.body.textContent.includes("Manage Tags permission missing")')
    navigate(f'/admin/bst/topics/{topic_id}')
    value('#reputation-levels', '0 | Starter | 🌱 | Starter\n2 | Regular | ⭐ | Regular')
    js('document.querySelector("#reputation-levels").form.submit()')
    wait('document.body.textContent.includes("Group reputation settings saved.")')
    value('#rank-benefits', '2 | 3 | 45')
    js('document.querySelector("#rank-benefits").form.submit()')
    wait('document.body.textContent.includes("Rank benefits saved")')
    pages = ['/admin/action-queue', '/admin/bst', f'/admin/bst/topics/{topic_id}', '/admin/bst/vendors/new',
             f'/admin/bst/vendors/{vendor_id}?return_to=queue']
    for width in [320, 390, 820, 1440]:
        call('Emulation.setDeviceMetricsOverride', {'width': width, 'height': 1000, 'deviceScaleFactor': 1, 'mobile': width < 500})
        for number, path in enumerate(pages):
            navigate(path)
            wait('typeof bootstrap !== "undefined"')
            metrics = js('({width:innerWidth, page:document.documentElement.scrollWidth})')
            assert metrics['page'] <= width + 1, (path, width, metrics)
            if path == '/admin/action-queue':
                assert js('document.querySelectorAll("table").length === 1')
                assert js('document.querySelectorAll(".part-checkbox").length === 1')
                assert js('document.body.textContent.includes("BST Application") && document.body.textContent.includes("Inspect Failure")')
            data = call('Page.captureScreenshot', {'format': 'png', 'captureBeyondViewport': True})
            (artifacts / f'bst-{number}-{width}.png').write_bytes(base64.b64decode(data['data']))
    call('Emulation.setDeviceMetricsOverride', {'width': 320, 'height': 1000, 'deviceScaleFactor': 1, 'mobile': True})
    navigate(f'/admin/bst/vendors/{vendor_id}?return_to=queue&type=bst')
    value('[name=reason]', 'Please clarify your dispute process.')
    js('document.querySelector("[name=preview][value=changes]").click()')
    wait('document.querySelector("h3").textContent === "Confirm B/S/T decision" && document.readyState === "complete"')
    assert js('document.body.textContent.includes("Please clarify your dispute process.")')
    assert js('document.documentElement.scrollWidth') <= 321
    js('document.querySelector("input[name=action][value=changes]").form.requestSubmit()')
    wait('location.pathname === "/admin/action-queue" && document.readyState === "complete"')
    assert js('!document.body.textContent.includes("BST Application")')
    navigate(f'/admin/bst/vendors/{vendor_id}')
    assert js('document.querySelector("#strike-summary") && document.body.textContent.includes("Private reports")')
    assert js('document.body.textContent.includes("Please clarify your dispute process.")')
    navigate('/admin/bst/vendors/new')
    for field, content in {'topic_id': str(topic_id), 'telegram_user_id': '12345', 'vendor_name': 'Preapproved vendor',
                            'email': 'preapproved@example.com', 'guarantees': 'Replacement guarantee',
                            'dispute_contact': '@support', 'dispute_process': 'Contact support within fourteen days.'}.items():
        value('[name=' + field + ']', content)
    js('document.querySelector("form").submit()')
    wait('location.pathname.startsWith("/admin/bst/vendors/") && !location.pathname.endsWith("new") && document.readyState === "complete"')
    assert js('document.body.textContent.includes("Posting: Approved")')
    navigate(f'/admin/bst/topics/{topic_id}')
    js('document.querySelector("#show-directory").click()')
    js('document.querySelector("#show-directory").form.submit()')
    wait('document.body.textContent.includes("Group marketplace visibility saved.")')
    navigate('/bst/market/testcode')
    value('#seller-search', 'Preapproved')
    js('document.querySelector("#seller-search").form.submit()')
    wait('Array.from(document.querySelectorAll("a")).some(link => link.textContent === "Preapproved vendor")')
    js('Array.from(document.querySelectorAll("a")).find(link => link.textContent === "Preapproved vendor").click()')
    wait('location.pathname.includes("/bst/market/testcode/sellers/") && document.readyState === "complete"')
    assert js('document.body.textContent.includes("Approved seller") && document.body.textContent.includes("0 active vouches")')
    assert js('!document.body.textContent.includes("preapproved@example.com")')
    profile_path = js('location.pathname')
    for width in [320, 390, 820, 1440]:
        call('Emulation.setDeviceMetricsOverride', {'width': width, 'height': 1000, 'deviceScaleFactor': 1, 'mobile': width < 500})
        for path in ('/bst/market/testcode', profile_path):
            navigate(path)
            assert js('document.documentElement.scrollWidth') <= width + 1, (path, width)
    assert not exceptions, exceptions
    print('BST browser checks passed: setup settings, role grants, application definition, health, '
          '28 responsive views, mixed queue, change-request return, admin preapproval, and member marketplace.')
    print('Screenshots: ' + str(artifacts))
finally:
    if ws:
        try:
            ws.send(json.dumps({'id': 999999, 'method': 'Browser.close'}))
            ws.close()
            chrome.wait(timeout=10)
        except Exception:
            chrome.terminate()
            try:
                chrome.wait(timeout=10)
            except subprocess.TimeoutExpired:
                print('Chrome did not release its temporary profile during cleanup.')
    else:
        chrome.terminate()
        chrome.wait(timeout=10)
    server.shutdown()
    log.close()
    with app.app_context():
        db.session.remove()
        db.engine.dispose()
    assert folder.resolve().is_relative_to(Path(tempfile.gettempdir()).resolve())
    work.cleanup()
