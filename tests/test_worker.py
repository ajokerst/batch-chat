import io
import zipfile
from datetime import datetime, timedelta
from types import SimpleNamespace as NS

import anthropic
import httpx2 as httpx  # the HTTP library the pinned anthropic SDK uses
import pytest

import db
import worker
from conftest import succeeded


def add_chat(sql, n=1, thread='thread_1', model='claude-sonnet-5-6', max_context=0):
    now = datetime.now()
    sql("INSERT INTO threads (thread_id, created_at, title, max_context, mode) VALUES (?, ?, 't', ?, 'chat') ON CONFLICT DO NOTHING",
        (thread, now, max_context))
    sql("INSERT INTO messages (message_id, thread_id, role, content, status, created_at, model) VALUES (?, ?, 'user', ?, 'completed', ?, ?)",
        (f'msg_{n}', thread, f'question {n}', now, model))
    sql("INSERT INTO messages (message_id, thread_id, role, content, status, created_at, model) VALUES (?, ?, 'assistant', '', 'pending', ?, ?)",
        (f'ast_{n}', thread, now + timedelta(microseconds=1), model))


def message(sql, mid):
    return sql("SELECT * FROM messages WHERE message_id=?", (mid,))[0]


def status_error(code):
    response = httpx.Response(code, request=httpx.Request('POST', 'https://api.anthropic.com'))
    return anthropic.APIStatusError('nope sk-ant-test-not-a-real-key', response=response, body=None)


def test_fresh_database_and_second_init():
    db.init_db()


def test_chat_round_trip_and_no_resubmission(sql, fake):
    add_chat(sql)
    worker.run_once()
    worker.run_once()
    assert len(fake.created) == 1
    assert fake.created[0][0]['params']['messages'][-1]['content'][0]['text'] == 'question 1'
    row = message(sql, 'ast_1')
    assert (row['content'], row['status']) == ('answer', 'completed_new')
    assert row['cost'] == pytest.approx((1000 * 1.0 + 500 * 2.0) / 1e6)


def test_in_progress_only_marks_that_batch(sql, fake):
    fake.status = 'in_progress'
    add_chat(sql, 1)
    worker.run_once()
    add_chat(sql, 2, thread='thread_2')
    worker.process_chat_pending()
    sql("UPDATE batches SET status='ended' WHERE batch_id='msgbatch_2'")
    worker.retrieve_batches()
    assert message(sql, 'ast_1')['status'] == 'in_progress'
    assert message(sql, 'ast_2')['status'] == 'queued'


def test_partial_failure_expired_canceled_truncated_and_missing(sql, fake):
    for n in range(1, 6):
        add_chat(sql, n, thread=f'thread_{n}')
    fake.results_for = lambda requests: [  # out of order, one missing
        NS(custom_id='ast_3', result=NS(type='canceled')),
        succeeded('ast_1', 'first', stop_reason='max_tokens'),
        NS(custom_id='ast_2', result=NS(type='expired')),
        NS(custom_id='ast_4', result=NS(type='errored', error=NS(error=NS(message='prompt is too long')))),
    ]
    worker.run_once()
    assert message(sql, 'ast_1')['content'].startswith('first')
    assert 'Cut off' in message(sql, 'ast_1')['content']
    assert 'expired' in message(sql, 'ast_2')['content']
    assert 'canceled' in message(sql, 'ast_3')['content']
    assert 'prompt is too long' in message(sql, 'ast_4')['content']
    assert message(sql, 'ast_5')['status'] == 'error'


@pytest.mark.parametrize('error, status', [
    (status_error(429), 'pending'),
    (status_error(400), 'error'),
    (status_error(500), 'error'),
    (TimeoutError('slow'), 'error'),
])
def test_submission_errors(sql, fake, error, status, capsys):
    fake.create_error = error
    add_chat(sql)
    worker.process_chat_pending()
    row = message(sql, 'ast_1')
    assert row['status'] == status
    assert 'sk-ant' not in row['content'] + capsys.readouterr().out


def test_interrupted_submission_is_not_resent(sql, fake):
    add_chat(sql)
    sql("UPDATE messages SET status='queued' WHERE message_id='ast_1'")
    worker.run_once()
    assert fake.created == []
    assert 'not sent again' in message(sql, 'ast_1')['content']


def test_errored_replies_are_left_out_of_history(sql, fake):
    add_chat(sql, 1)
    sql("UPDATE messages SET status='error', content='Error: x' WHERE message_id='ast_1'")
    add_chat(sql, 2)
    worker.process_chat_pending()
    roles = [m['role'] for m in fake.created[0][0]['params']['messages']]
    assert roles == ['user', 'user']


def test_thread_max_context(sql, fake):
    for n in (1, 2, 3):
        add_chat(sql, n, max_context=1)
        worker.run_once()
    texts = [m['content'][0]['text'] for m in fake.created[-1][0]['params']['messages']]
    assert texts == ['answer', 'question 3']


def test_missing_batch_is_closed(sql, fake):
    add_chat(sql)
    worker.process_chat_pending()

    def gone(batch_id):
        response = httpx.Response(404, request=httpx.Request('GET', 'https://api.anthropic.com'))
        raise anthropic.NotFoundError('gone', response=response, body=None)
    fake.retrieve = gone
    worker.retrieve_batches()
    assert message(sql, 'ast_1')['status'] == 'error'
    assert sql('SELECT status FROM batches')[0]['status'] == 'failed'


def test_broken_result_stream_is_rolled_back_and_retried(sql, fake):
    add_chat(sql, 1)
    add_chat(sql, 2, thread='thread_2')

    def broken(requests):
        yield succeeded('ast_1')
        raise ConnectionError('dropped')
    good = fake.results_for
    fake.results_for = broken
    worker.run_once()
    assert message(sql, 'ast_1')['status'] == 'queued'
    fake.results_for = good
    worker.retrieve_batches()
    assert message(sql, 'ast_1')['status'] == 'completed_new'


def add_project(sql, model='claude-sonnet-5-6', budget=2.0):
    now = datetime.now()
    sql("INSERT INTO threads (thread_id, created_at, title, mode) VALUES ('thread_p', ?, 'p', 'project')", (now,))
    sql("INSERT INTO project_runs (project_run_id, thread_id, status, created_at, updated_at, execution_model, budget_limit, project_prompt) VALUES ('run1', 'thread_p', 'planning', ?, ?, ?, ?, 'build it')",
        (now, now, model, budget))
    sql("INSERT INTO messages (message_id, thread_id, role, content, status, created_at, parent_project_run_id) VALUES ('ast_p', 'thread_p', 'assistant', 'accepted', 'pending', ?, 'run1')", (now,))


PLAN = '<think>hmm {not json}</think>{"estimated_agents": 2, "tasks": [{"title": "A", "instructions": "do a", "max_output_tokens": 600}, {"title": "B", "instructions": "do b"}]}'


@pytest.fixture
def ollama(monkeypatch):
    prompts = []

    def chat(model, prompt, system=None, stream_callback=None):
        prompts.append(prompt)
        return PLAN if 'planner' in (system or '') else 'summary'
    monkeypatch.setattr(worker, 'ollama_chat', chat)
    return prompts


def test_project_end_to_end_with_one_failed_task(sql, fake, ollama):
    add_project(sql)

    def results(requests):
        return [succeeded(requests[0]['custom_id'], 'A done'),
                NS(custom_id=requests[1]['custom_id'], result=NS(type='expired'))]
    fake.results_for = results
    for _ in range(3):
        worker.run_once()
    assert len(fake.created) == 1
    assert [r['params']['max_tokens'] for r in fake.created[0]] == [600, 2048]
    assert len({r['custom_id'] for r in fake.created[0]}) == 2
    run = sql('SELECT * FROM project_runs')[0]
    assert run['status'] == 'completed'
    assert run['budget_spent'] == pytest.approx(0.002)
    assert 'failed and produced no output: B' in ollama[-1]


def test_unpriced_model_pauses_instead_of_ignoring_the_budget(sql, fake, ollama):
    add_project(sql, model='claude-fable-5-2')
    worker.run_once()
    run = sql('SELECT * FROM project_runs')[0]
    assert run['status'] == 'budget_warning' and 'cannot be enforced' in run['paused_reason']
    assert fake.created == []


def test_over_budget_pauses(sql, fake, ollama):
    add_project(sql, budget=0.001)
    worker.run_once()
    assert sql('SELECT status FROM project_runs')[0]['status'] == 'budget_warning'
    assert fake.created == []


def test_attachments(sql, tmp_path):
    zipped = io.BytesIO()
    with zipfile.ZipFile(zipped, 'w', zipfile.ZIP_DEFLATED) as z:
        z.writestr('big.txt', 'a' * (worker.MAX_ZIP_TEXT_BYTES + 1))
        z.writestr('ok.txt', 'hello')
        z.writestr('bin.dat', b'\xff\xfe\x00')
    for i, (name, mt, data) in enumerate([('a.zip', 'application/zip', zipped.getvalue()),
                                          ('pic.svg', 'image/svg+xml', b'<svg/>')]):
        path = tmp_path / name
        path.write_bytes(data)
        sql("INSERT INTO stored_files (file_id, message_id, original_filename, media_type, storage_path, created_at) VALUES (?, 'm', ?, ?, ?, ?)",
            (str(i), name, mt, str(path), datetime.now()))
    conn = db.get_db()
    blocks = worker.build_attachment_content(conn, 'm')
    conn.close()
    assert [b['type'] for b in blocks] == ['text', 'text']
    assert 'hello' in blocks[0]['text'] and 'Not included' in blocks[0]['text']
    assert len(blocks[0]['text']) < 1000
    assert '<svg/>' in blocks[1]['text']


def test_binary_zip_members_do_not_use_up_the_text_limit(sql, tmp_path, monkeypatch):
    monkeypatch.setattr(worker, 'MAX_ZIP_TEXT_BYTES', 100)
    path = tmp_path / 'p.zip'
    with zipfile.ZipFile(path, 'w') as z:
        z.writestr('photo.png', b'\xff' * 90)
        z.writestr('dump.sql', 'select 1;' * 5)
    sql("INSERT INTO stored_files (file_id, message_id, original_filename, media_type, storage_path, created_at) VALUES ('1', 'm', 'p.zip', 'application/zip', ?, ?)",
        (str(path), datetime.now()))
    conn = db.get_db()
    blocks = worker.build_attachment_content(conn, 'm')
    conn.close()
    assert 'select 1;' in blocks[0]['text'] and 'photo.png' in blocks[0]['text']
