"""Tests use a real PostgreSQL database that they are allowed to empty.

Set TEST_DATABASE_URL, for example postgresql://claude:secret@localhost:5432/cbtest
"""
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TEST_URL = os.getenv('TEST_DATABASE_URL')
if not TEST_URL:
    raise pytest.UsageError('Set TEST_DATABASE_URL to a PostgreSQL database the tests may empty.')

_tmp = Path(tempfile.mkdtemp(prefix='batchchat-tests-'))
_models = json.loads((ROOT / 'models.json').read_text())
for entry in _models['models']:  # made-up numbers, only for the arithmetic
    if entry['id'] != 'claude-fable-5-2':
        entry.update(batch_input_usd_per_mtok=1.0, batch_output_usd_per_mtok=2.0)
(_tmp / 'models.json').write_text(json.dumps(_models))

os.environ.update(DATABASE_URL=TEST_URL, DB_CONNECT_RETRIES='1', MODELS_CONFIG=str(_tmp / 'models.json'),
                  APP_DATA_DIR=str(_tmp / 'data'), ANTHROPIC_API_KEY='sk-ant-test-not-a-real-key')

import db  # noqa: E402
import worker  # noqa: E402

TABLES = 'app_settings, threads, messages, batches, stored_files, code_blocks, project_runs, project_tasks'


@pytest.fixture(autouse=True)
def clean_db():
    conn = db.get_db()
    # A test that failed mid-page can leave a connection holding locks.
    conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid()")
    conn.execute(f'DROP TABLE IF EXISTS {TABLES}')
    conn.commit()
    conn.close()
    db.init_db()


@pytest.fixture
def sql():
    def run(statement, params=None):
        conn = db.get_db()
        cur = conn.execute(statement, params)
        rows = cur.fetchall() if cur.cur.description else []
        conn.commit()
        conn.close()
        return rows
    return run


def succeeded(custom_id, text='answer', stop_reason='end_turn'):
    message = NS(content=[NS(type='text', text=text)], stop_reason=stop_reason,
                 usage=NS(input_tokens=1000, output_tokens=500))
    return NS(custom_id=custom_id, result=NS(type='succeeded', message=message))


class FakeClient:
    """Stands in for anthropic.Anthropic. Nothing leaves the machine."""

    def __init__(self):
        self.created = []
        self.status = 'ended'
        self.create_error = None
        self.results_for = lambda requests: [succeeded(r['custom_id']) for r in requests]
        self.messages = NS(batches=self)

    def with_options(self, **kwargs):
        assert kwargs == {'max_retries': 0}
        return self

    def create(self, requests):
        if self.create_error:
            raise self.create_error
        self.created.append(requests)
        return NS(id=f'msgbatch_{len(self.created)}', processing_status='in_progress')

    def retrieve(self, batch_id):
        return NS(id=batch_id, processing_status=self.status)

    def results(self, batch_id):
        return iter(self.results_for(self.created[int(batch_id.split('_')[1]) - 1]))


@pytest.fixture
def fake(monkeypatch):
    client = FakeClient()
    monkeypatch.setattr(worker, 'get_client', lambda: client)
    return client
