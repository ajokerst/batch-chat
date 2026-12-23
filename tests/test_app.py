"""Auth rules, text safety, and the Streamlit page driven headlessly."""
import os
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

import auth
import models_config
from safety import redact, safe_markdown

APP = str(Path(__file__).resolve().parents[1] / 'app.py')


@pytest.mark.parametrize('bind, env, starts', [
    ('127.0.0.1', {}, True),
    ('localhost', {}, True),
    ('0.0.0.0', {}, False),
    ('192.0.2.5', {}, False),
    ('', {}, False),
    (None, {}, False),
    ('0.0.0.0', {'APP_PASSWORD': 'x'}, True),
    ('127.0.0.1', {'TUNNEL_CONFIGURED': 'yes'}, False),
    ('127.0.0.1', {'TUNNEL_CONFIGURED': 'yes', 'APP_PASSWORD': 'x'}, True),
])
def test_startup_rules(bind, env, starts):
    assert (auth.startup_problem(bind, env) is None) is starts


def test_lockout():
    now = [0.0]
    guard = auth.LoginGuard(clock=lambda: now[0], sleep=lambda s: None)
    assert [guard.check('bad', 'good') for _ in range(5)] == ['wrong'] * 5
    assert guard.check('good', 'good') == 'locked'
    now[0] += auth.LOCK_SECONDS + 1
    assert guard.check('good', 'good') == 'ok'
    assert guard.check('pässword', 'good') == 'wrong'


def test_text_safety():
    assert '![' not in safe_markdown('x ![a](http://example.com/?q=1) ![b][r]')
    assert 'sk-ant' not in redact('boom sk-ant-test-not-a-real-key and sk-ant-other_1')


def test_prices():
    assert models_config.cost('claude-fable-5-2', 1, 1) is None
    assert models_config.cost('unknown-model', 1, 1) is None
    assert models_config.order_models([])[0] == 'claude-sonnet-5-6'
    assert models_config.order_models(['claude-x', 'claude-y']) == ['claude-x', 'claude-y']


@pytest.fixture
def page(monkeypatch):
    class NoModels:
        def __init__(self, **kwargs):
            raise RuntimeError('offline')
    monkeypatch.setattr('anthropic.Anthropic', NoModels)
    # AppTest does not reset button and chat triggers on st.rerun() the way the
    # real server does, so a rerun would replay the click forever. Stop instead;
    # each test then runs the page again itself.
    monkeypatch.setattr('streamlit.rerun', lambda: __import__('streamlit').stop())

    def make(bind='127.0.0.1', password=None):
        monkeypatch.setenv('APP_BIND_ADDRESS', bind)
        if password:
            monkeypatch.setenv('APP_PASSWORD', password)
        else:
            monkeypatch.delenv('APP_PASSWORD', raising=False)
        return AppTest.from_file(APP, default_timeout=30).run().run()
    return make


def test_exposed_without_password_shows_only_the_error(page, sql):
    at = page(bind='0.0.0.0')
    assert 'Refusing to start' in at.error[0].value
    assert not at.chat_input
    assert sql("SELECT to_regclass('threads') AS t")[0]['t']  # fixture schema only
    assert sql('SELECT * FROM threads') == []


def test_password_gate(page):
    at = page(password='correct horse')
    assert not at.chat_input
    at.text_input[0].input('wrong')
    at.button[0].click().run()
    assert at.error[0].value == 'Wrong password.' and not at.chat_input
    at.text_input[0].input('correct horse')
    at.button[0].click().run().run().run()
    assert at.chat_input


def test_send_once_then_delete_everything(page, sql):
    at = page()
    assert not at.exception
    at.chat_input[0].set_value('hello there').run()
    at.run()
    assert not at.exception
    rows = sql('SELECT role, status FROM messages ORDER BY created_at, seq')
    assert [(r['role'], r['status']) for r in rows] == [('user', 'completed'), ('assistant', 'pending')]
    at.checkbox[0].check().run()
    next(b for b in at.button if b.label == 'Delete all data').click().run().run()
    assert not at.exception
    assert sql('SELECT * FROM messages') == []


def test_completed_reply_writes_code_file_and_safe_output(page, sql):
    at = page()
    thread = sql('SELECT thread_id FROM threads')[0]['thread_id']
    header = 'A very long heading ' * 30
    content = f'<think>plan</think>\n# {header}\n```python\nprint(1)\n```\n![x](http://example.com/a)'
    sql("INSERT INTO messages (message_id, thread_id, role, content, status, created_at, cost) VALUES ('ast_x', ?, 'assistant', ?, 'completed_new', now(), 0)",
        (thread, content))
    at.run().run()
    assert not at.exception
    block = sql('SELECT * FROM code_blocks')
    assert len(block) == 1 and len(block[0]['filename']) <= 90
    assert Path(block[0]['storage_path']).read_text() == 'print(1)\n'
    shown = [m.value for m in at.markdown]
    assert 'plan' in shown and not any('![' in value for value in shown)
