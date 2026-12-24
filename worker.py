import os
import io
import re
import json
import time
import math
import uuid
import base64
import zipfile
import threading
from pathlib import Path
from datetime import datetime
import requests
import anthropic
import models_config
from db import get_db, init_db
from safety import redact

MAX_ZIP_TEXT_BYTES = 10 * 1024 * 1024
IMAGE_TYPES = {'image/jpeg', 'image/png', 'image/gif', 'image/webp'}
_client = None


def get_client():
    global _client
    if _client is None:
        _client = anthropic.Anthropic(api_key=(os.getenv('ANTHROPIC_API_KEY') or '').strip())
    return _client


def log(message):
    print(redact(message), flush=True)


def get_setting(conn, key, default=None):
    row = conn.execute("SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
    return row['value'] if row else default


def set_setting(conn, key, value):
    conn.execute("INSERT INTO app_settings (key, value) VALUES (%s, %s) ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value", (key, str(value)))


def heartbeat_worker():
    conn = get_db()
    try:
        set_setting(conn, 'worker_last_seen', datetime.now().isoformat())
        conn.commit()
    finally:
        conn.close()


def heartbeat_loop():
    # Its own thread: planning with a local model can take minutes.
    while True:
        try:
            heartbeat_worker()
        except Exception as e:
            log(f'Heartbeat failed: {type(e).__name__}')
        time.sleep(20)


def estimate_tokens(text):
    if not text: return 0
    try:
        import tiktoken
        enc = tiktoken.get_encoding("cl100k_base")
        return len(enc.encode(text))
    except Exception:
        return max(1, math.ceil(len(text) / 4))

def est_cost(model, input_tokens, output_tokens=1200):
    """Cost in USD, or None when models.json has no price for the model."""
    return models_config.cost(model, input_tokens, output_tokens)

def ollama_chat(model, prompt, system=None, stream_callback=None):
    conn = get_db()
    base = get_setting(conn, 'ollama_base_url', 'http://host.docker.internal:11434')
    conn.close()
    url = base.rstrip('/') + '/api/chat'
    msgs = []
    if system:
        msgs.append({'role': 'system', 'content': system})
    msgs.append({'role': 'user', 'content': prompt})
    log(f"-> Sending request to Ollama ({model}), stream={bool(stream_callback)}")
    try:
        resp = requests.post(url, json={'model': model, 'messages': msgs, 'stream': bool(stream_callback)}, timeout=300, stream=bool(stream_callback))
        resp.raise_for_status()
        if stream_callback:
            full_text = ""
            for line in resp.iter_lines():
                if line:
                    chunk = json.loads(line)
                    content = chunk.get('message', {}).get('content', '')
                    full_text += content
                    stream_callback(full_text)
            print(f"<- Received streaming response from Ollama", flush=True)
            return full_text
        else:
            print(f"<- Received response from Ollama ({resp.status_code})", flush=True)
            return resp.json().get('message', {}).get('content', '')
    except Exception as e:
        log(f"Ollama error: {type(e).__name__}")
        raise RuntimeError(f"Ollama API error: {e}")

def summarize_text_if_needed(model, label, text, limit_tokens):
    if estimate_tokens(text) <= limit_tokens:
        return text
    prompt = f"Summarize the following content for later Claude batch execution. Preserve requirements, schema names, file names, constraints, business rules, code intent, and deliverable formatting requirements. Keep it dense and loss-minimizing. Label source as {label}.\n\n{text}"
    try:
        summary = ollama_chat(model, prompt, system='You compress context for later LLM execution. Be terse but preserve critical details.')
        return f"[COMPRESSED {label}]\n{summary}"
    except Exception:
        return text # fallback to original if compression fails

def build_attachment_content(conn, message_id, compression_mode='auto', trigger=30000, leader_model='llama3.1:8b'):
    files = conn.execute("SELECT * FROM stored_files WHERE message_id=? ORDER BY created_at", (message_id,)).fetchall()
    content, total_tokens = [], 0
    for f in files:
        path = Path(f['storage_path'])
        if not path.exists(): continue
        data = path.read_bytes()
        mt = f['media_type'] or 'application/octet-stream'
        name = f['original_filename']
        if mt in IMAGE_TYPES:
            content.append({'type': 'image', 'source': {'type': 'base64', 'media_type': mt, 'data': base64.b64encode(data).decode('utf-8')}})
            continue
        if mt == 'application/pdf':
            content.append({'type': 'document', 'source': {'type': 'base64', 'media_type': mt, 'data': base64.b64encode(data).decode('utf-8')}})
            continue
        text_parts, skipped = [], []
        if name.lower().endswith('.zip') or mt in ('application/zip', 'application/x-zip-compressed'):
            try:
                with zipfile.ZipFile(io.BytesIO(data)) as z:
                    budget = MAX_ZIP_TEXT_BYTES
                    for zinfo in z.infolist():
                        if zinfo.is_dir() or '__MACOSX' in zinfo.filename or '.DS_Store' in zinfo.filename: continue
                        try:
                            # Read with a limit: a small zip can expand to gigabytes.
                            with z.open(zinfo) as member:
                                raw = member.read(budget + 1)
                            if len(raw) > budget:
                                skipped.append(zinfo.filename)
                                continue
                            text = raw.decode("utf-8")
                            budget -= len(raw)  # only text that is sent counts
                            text_parts.append(f'<file name="{zinfo.filename}">\n{text}\n</file>')
                        except Exception:
                            skipped.append(zinfo.filename)
            except zipfile.BadZipFile:
                skipped.append(name)
        else:
            try: text_parts.append(f'<file name="{name}">\n{data.decode("utf-8")}\n</file>')
            except UnicodeDecodeError: skipped.append(name)
        if skipped:
            text_parts.append('[Not included (binary, unreadable or too large): ' + ', '.join(skipped[:50]) + ']')
        if text_parts:
            joined = '\n\n'.join(text_parts)
            total_tokens += estimate_tokens(joined)
            content.append({'type': 'text', 'text': joined})
    return content

def format_history_for_anthropic(conn, thread_id, target_msg_id, compression_mode='off', trigger=30000, recent_raw=8, leader_model='llama3.1:8b', max_context=0):
    messages = conn.execute("SELECT * FROM messages WHERE thread_id=? ORDER BY created_at, seq", (thread_id,)).fetchall()
    raw = []
    for msg in messages:
        if msg['message_id'] == target_msg_id: break
        if msg['role'] == 'assistant' and msg['status'] in ('pending', 'queued', 'in_progress', 'error'):
            continue
        raw.append(msg)
    if max_context and len(raw) > max_context + 1:
        raw = raw[-(max_context + 1):]  # N previous messages plus the current prompt
    built = []
    older = raw[:-recent_raw] if recent_raw and len(raw) > recent_raw else []
    recent = raw[-recent_raw:] if recent_raw and len(raw) > recent_raw else raw
    if older:
        older_text = '\n\n'.join([f"[{m['role'].upper()}] {m['content']}" for m in older if m['content']])
        if older_text:
            if compression_mode in ('auto', 'always'):
                older_text = summarize_text_if_needed(leader_model, 'older_chat', older_text, max(1500, trigger // 4))
            built.append({'role': 'user', 'content': [{'type': 'text', 'text': f'Prior conversation summary:\n{older_text}'}]})
    for msg in recent:
        if msg['role'] == 'user':
            parts = []
            if msg['content']: parts.append({'type': 'text', 'text': msg['content']})
            parts.extend(build_attachment_content(conn, msg['message_id'], compression_mode, trigger, leader_model))
            if parts: built.append({'role': 'user', 'content': parts})
        elif msg['role'] == 'assistant' and msg['content']:
            built.append({'role': 'assistant', 'content': [{'type': 'text', 'text': msg['content']} ]})
    return built

def submit_batch(batch_requests):
    """Create a batch once. Returns (batch, None, None) or (None, outcome, reason).

    outcome: 'retry' (definitely not created, try later), 'rejected' (definitely not
    created) or 'unknown' (may have been created, so never resend automatically).
    """
    try:
        client = get_client().with_options(max_retries=0)
        return client.messages.batches.create(requests=batch_requests), None, None
    except anthropic.APIStatusError as e:
        code = e.status_code
        outcome = 'retry' if code in (429, 529) else 'rejected' if 400 <= code < 500 else 'unknown'
        return None, outcome, redact(f'HTTP {code}: {e.message}')[:500]
    except Exception as e:
        return None, 'unknown', type(e).__name__


UNKNOWN_SUBMIT = ('The request may or may not have reached Anthropic, so it was not sent again. '
                  'Check the batches page of the Anthropic Console before resending.')


def fail_message(conn, message_id, reason):
    conn.execute("UPDATE messages SET content=?, status='error' WHERE message_id=?", (f"Error: {reason}", message_id))


def recover_interrupted():
    """Rows marked queued with no batch id mean a submission was interrupted.

    There is one worker and it submits synchronously, so between loop steps no
    such row can be legitimately in progress.
    """
    conn = get_db()
    for m in conn.execute("SELECT message_id FROM messages WHERE status='queued' AND batch_id IS NULL AND role='assistant'").fetchall():
        fail_message(conn, m['message_id'], UNKNOWN_SUBMIT)
    stuck = conn.execute("SELECT task_id, project_run_id FROM project_tasks WHERE status='queued' AND batch_id IS NULL").fetchall()
    for t in stuck:
        conn.execute("UPDATE project_tasks SET status='pending' WHERE task_id=?", (t['task_id'],))
        conn.execute("UPDATE project_runs SET status='error', paused_reason=?, updated_at=? WHERE project_run_id=?", (UNKNOWN_SUBMIT, datetime.now(), t['project_run_id']))
    conn.commit()
    conn.close()


def process_chat_pending():
    conn = get_db()
    pending = conn.execute("SELECT * FROM messages WHERE status='pending' AND parent_project_run_id IS NULL AND role='assistant' ORDER BY created_at, seq").fetchall()
    if not pending:
        conn.close(); return
    batch_requests, included = [], []
    max_tokens = int(get_setting(conn, 'default_batch_max_tokens', '8192'))
    leader_model = get_setting(conn, 'ollama_model', 'llama3.1:8b')
    mode = get_setting(conn, 'default_compression_mode', 'auto')
    for p in pending:
        try:
            thread = conn.execute("SELECT max_context FROM threads WHERE thread_id=?", (p['thread_id'],)).fetchone()
            history = format_history_for_anthropic(conn, p['thread_id'], p['message_id'], mode, int(get_setting(conn, 'default_compression_trigger_tokens','30000')), int(get_setting(conn, 'default_recent_raw_messages','8')), leader_model, (thread or {}).get('max_context') or 0)
        except Exception as e:
            log(f"Could not prepare {p['message_id']}: {type(e).__name__}")
            fail_message(conn, p['message_id'], f'Could not prepare this request ({type(e).__name__}).')
            continue
        batch_requests.append({'custom_id': p['message_id'], 'params': {'model': p['model'], 'max_tokens': max_tokens, 'messages': history}})
        included.append(p['message_id'])
    for mid in included:
        conn.execute("UPDATE messages SET status='queued', batch_id=NULL WHERE message_id=?", (mid,))
    conn.commit()
    if not batch_requests:
        conn.close(); return
    batch, outcome, reason = submit_batch(batch_requests)
    if batch:
        conn.execute("INSERT INTO batches (batch_id, status, created_at, batch_kind) VALUES (?, ?, ?, 'chat')", (batch.id, batch.processing_status, datetime.now()))
        for mid in included:
            conn.execute("UPDATE messages SET batch_id=? WHERE message_id=?", (batch.id, mid))
    else:
        log(f'Batch submission failed ({outcome}): {reason}')
        for mid in included:
            if outcome == 'retry':
                conn.execute("UPDATE messages SET status='pending' WHERE message_id=?", (mid,))
            else:
                fail_message(conn, mid, reason if outcome == 'rejected' else f'{UNKNOWN_SUBMIT} ({reason})')
    conn.commit()
    conn.close()

def plan_project_runs():
    conn = get_db()
    runs = conn.execute("SELECT * FROM project_runs WHERE status='planning' ORDER BY created_at").fetchall()
    if not runs:
        conn.close(); return
    leader_model = get_setting(conn, 'ollama_model', 'llama3.1:8b')
    for pr in runs:
        print(f"Planning project {pr['project_run_id']}...", flush=True)
        planner_prompt = f"Break this project into executable tasks for asynchronous Claude batch agents. Return JSON with keys: title, estimated_agents, tasks. Each task needs title, instructions, and max_output_tokens (cap at 2048). If agent mode is manual, use exactly {pr['manual_agent_count']} tasks unless impossible. If dynamic, choose an appropriate count.\n\nCRITICAL INSTRUCTIONS TO PREVENT REDUNDANCY AND COST INFLATION:\n1. Tasks MUST be mutually exclusive. Do not let multiple tasks write the same backend scaffolding, file structure, or README.\n2. Tell the documentation task to ONLY write docs.\n3. Tell the implementation tasks to ONLY write their specific code without repeating the root project structure or boilerplate.\n4. Tell all workers to be terse and provide only the requested artifact. The leader will do all necessary summarization.\n\nProject request:\n\n{pr['project_prompt']}"
        try:
            thread_msg = conn.execute("SELECT message_id FROM messages WHERE parent_project_run_id=? ORDER BY created_at DESC LIMIT 1", (pr['project_run_id'],)).fetchone()
            last_update = [time.time()]
            def update_ui(text):
                if time.time() - last_update[0] > 1.0:
                    if thread_msg:
                        conn.execute("UPDATE messages SET content=? WHERE message_id=?", (text, thread_msg['message_id']))
                        conn.commit()
                    last_update[0] = time.time()
            plan_txt = ollama_chat(leader_model, planner_prompt, system='You are a project planner. Return valid JSON only. Wrap any preliminary thoughts in <think> or <thought> tags.', stream_callback=update_ui)

            log(f"Planner returned {len(plan_txt)} characters.")
            import re as regex_mod
            # Remove think/thought blocks before searching for JSON
            clean_txt = regex_mod.sub(r'<(think|thought)>.*?</\1>', '', plan_txt, flags=regex_mod.DOTALL)

            m = regex_mod.search(r'\{.*\}', clean_txt, regex_mod.DOTALL)
            if not m:
                raise ValueError("No valid JSON structure returned from Planner model.")
            try:
                plan = json.loads(m.group(0))
            except json.JSONDecodeError as e:
                raise ValueError(f"Ollama returned malformed JSON: {e}")
            if not conn.execute("SELECT 1 FROM project_runs WHERE project_run_id=?", (pr['project_run_id'],)).fetchone():
                continue  # deleted while the planner was running
            tasks = [t for t in (plan.get('tasks') or []) if isinstance(t, dict)] or [{'title': 'Main task', 'instructions': pr['project_prompt']}]
            requested_agents = pr['manual_agent_count'] if pr['agent_mode'] == 'manual' else int(plan.get('estimated_agents', len(tasks) or 1))
            total_est = 0.0
            priced = models_config.has_price(pr['execution_model'])
            for i, t in enumerate(tasks, start=1):
                title = str(t.get('title') or f'Task {i}')
                instructions = str(t.get('instructions') or title)
                try:
                    task_tokens = max(256, min(int(t.get('max_output_tokens') or 2048), 2048))
                except (TypeError, ValueError):
                    task_tokens = 2048
                cost = est_cost(pr['execution_model'], estimate_tokens(instructions) + 2500, 1800) or 0.0
                total_est += cost
                conn.execute("INSERT INTO project_tasks (task_id, project_run_id, task_order, title, instructions, assigned_model, status, estimated_cost, max_output_tokens, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)", (f"tsk_{uuid.uuid4().hex}", pr['project_run_id'], i, title, instructions, pr['execution_model'], cost, task_tokens, datetime.now(), datetime.now()))
            status = 'running'
            paused_reason = None
            if not priced:
                status = 'budget_warning'
                paused_reason = f"No price is set for {pr['execution_model']} in models.json, so the budget cannot be enforced. Press Retry / Continue to run anyway."
            elif total_est >= pr['budget_limit'] * (pr['budget_warning_pct'] / 100.0):
                status = 'budget_warning'
                paused_reason = f"Estimated spend ${total_est:.4f} is near the configured warning threshold for budget ${pr['budget_limit']:.2f}."
            conn.execute("UPDATE project_runs SET status=?, updated_at=?, requested_agent_count=?, paused_reason=? WHERE project_run_id=?", (status, datetime.now(), requested_agents, paused_reason, pr['project_run_id']))
            thread_msg = conn.execute("SELECT message_id FROM messages WHERE parent_project_run_id=? ORDER BY created_at DESC LIMIT 1", (pr['project_run_id'],)).fetchone()
            if thread_msg:
                import re as regex_mod
                think_match = regex_mod.search(r'<(think|thought)>(.*?)</\1>', plan_txt, regex_mod.DOTALL)
                think_str = f"<{think_match.group(1)}>{think_match.group(2)}</{think_match.group(1)}>\n\n" if think_match else ""
                estimate = f"${total_est:.4f}" if priced else 'unknown (no price set)'
                next_step = 'Dispatching to the Batch API...' if status == 'running' else 'Paused, see the warning above.'
                msg = f"{think_str}**Project plan created** with {len(tasks)} tasks. Estimated spend: {estimate}. {next_step}"
                conn.execute("UPDATE messages SET content=?, status='completed_new' WHERE message_id=?", (msg, thread_msg['message_id']))
            conn.commit()
        except Exception as e:
            log(f"Planning failed for {pr['project_run_id']}: {type(e).__name__}")
            conn.rollback()  # drop half-inserted tasks and clear an aborted transaction
            try:
                conn.execute("UPDATE project_runs SET status='error', paused_reason=?, updated_at=? WHERE project_run_id=?", (redact(f"Planning failed: {e}")[:500], datetime.now(), pr['project_run_id']))
                thread_msg = conn.execute("SELECT message_id FROM messages WHERE parent_project_run_id=? ORDER BY created_at DESC LIMIT 1", (pr['project_run_id'],)).fetchone()
                if thread_msg:
                    conn.execute("UPDATE messages SET content=?, status='completed_new' WHERE message_id=?", (redact(f"Ollama planning error: {e}")[:500], thread_msg['message_id']))
                conn.commit()
            except Exception as inner_e:
                log(f"Failed to update error state in DB: {type(inner_e).__name__}")
    conn.close()

def dispatch_project_tasks():
    conn = get_db()
    runs = conn.execute("SELECT * FROM project_runs WHERE status='running'").fetchall()
    if not runs:
        conn.close(); return
    max_tokens = int(get_setting(conn, 'default_batch_max_tokens', '8192'))
    for pr in runs:
        pending_tasks = conn.execute("SELECT * FROM project_tasks WHERE project_run_id=? AND status='pending' ORDER BY task_order", (pr['project_run_id'],)).fetchall()
        if not pending_tasks:
            if conn.execute("SELECT COUNT(*) c FROM project_tasks WHERE project_run_id=? AND status IN ('queued','in_progress')", (pr['project_run_id'],)).fetchone()['c'] == 0:
                conn.execute("UPDATE project_runs SET status='synthesizing', updated_at=? WHERE project_run_id=?", (datetime.now(), pr['project_run_id']))
                conn.commit()
            continue
        allowed = pr['manual_agent_count'] if pr['agent_mode']=='manual' else min(pr['requested_agent_count'] or len(pending_tasks), len(pending_tasks))
        allowed = max(1, allowed or 0)
        dispatch = pending_tasks[:allowed]
        batch_requests = []
        for t in dispatch:
            # Anthropic regex: ^[a-zA-Z0-9_-]{1,64}$ (NO COLONS ALLOWED)
            custom_id = t['task_id']
            system_instruct = "You are an expert AI agent executing a single task within a larger project pipeline. CRITICAL: Keep your response STRICTLY limited to your specific task. Output ONLY the required code or artifact. DO NOT include general project setup, redundant scaffolding, or introductory/concluding pleasantries. DO NOT wrap your entire response in markdown if returning multiple files. Be extremely brief and to the point. The leader agent will summarize later."
            batch_requests.append({'custom_id': custom_id, 'params': {'model': t['assigned_model'], 'max_tokens': min(int(dict(t).get('max_output_tokens') or max_tokens), max_tokens), 'system': system_instruct, 'messages': [{'role': 'user', 'content': [{'type': 'text', 'text': t['instructions']}]}]}})
            conn.execute("UPDATE project_tasks SET status='queued', batch_id=NULL, updated_at=? WHERE task_id=?", (datetime.now(), t['task_id']))
        conn.commit()
        batch, outcome, reason = submit_batch(batch_requests)
        if batch:
            conn.execute("INSERT INTO batches (batch_id, status, created_at, batch_kind, project_run_id) VALUES (?, ?, ?, 'project', ?)", (batch.id, batch.processing_status, datetime.now(), pr['project_run_id']))
            for t in dispatch:
                conn.execute("UPDATE project_tasks SET batch_id=? WHERE task_id=?", (batch.id, t['task_id']))
        else:
            log(f'Project batch submission failed ({outcome}): {reason}')
            for t in dispatch:
                conn.execute("UPDATE project_tasks SET status='pending', updated_at=? WHERE task_id=?", (datetime.now(), t['task_id']))
            if outcome != 'retry':
                why = reason if outcome == 'rejected' else f'{UNKNOWN_SUBMIT} ({reason})'
                conn.execute("UPDATE project_runs SET status='error', paused_reason=?, updated_at=? WHERE project_run_id=?", (f"Claude API error: {why}", datetime.now(), pr['project_run_id']))
        conn.commit()
    conn.close()

def result_text(message):
    text = ''.join(block.text for block in message.content if block.type == 'text')
    if message.stop_reason == 'max_tokens':
        text += '\n\n_[Cut off: the output token limit was reached.]_'
    elif message.stop_reason == 'refusal':
        text += '\n\n_[The model declined to complete this request.]_'
    return text


def result_error(result):
    if result.type == 'errored':
        error = getattr(result.error, 'error', result.error)
        return redact(getattr(error, 'message', 'The request failed.'))[:500]
    if result.type == 'expired':
        return 'The batch expired before this request was processed (24 hour limit). It was not billed; send it again.'
    if result.type == 'canceled':
        return 'The batch was canceled before this request was processed.'
    return f'Unexpected result type: {result.type}'


def apply_chat_result(conn, item):
    mid = item.custom_id
    if item.result.type != 'succeeded':
        fail_message(conn, mid, result_error(item.result))
        return
    message, usage = item.result.message, item.result.message.usage
    row = conn.execute("SELECT model FROM messages WHERE message_id=?", (mid,)).fetchone()
    if not row:
        return  # deleted while the batch was running
    cost = est_cost(row['model'], usage.input_tokens, usage.output_tokens) or 0.0
    conn.execute("UPDATE messages SET content=?, status='completed_new', input_tokens=?, output_tokens=?, cost=? WHERE message_id=?", (result_text(message), usage.input_tokens, usage.output_tokens, cost, mid))


def apply_task_result(conn, pr, item):
    cid = item.custom_id
    task_id = cid.split('::', 1)[1] if '::' in cid else cid
    task = conn.execute("SELECT * FROM project_tasks WHERE task_id=?", (task_id,)).fetchone()
    if not task:
        return
    if item.result.type != 'succeeded':
        log(f"Task {task_id} {item.result.type}: {result_error(item.result)}")
        conn.execute("UPDATE project_tasks SET status='failed', updated_at=? WHERE task_id=?", (datetime.now(), task_id))
        return
    message, usage = item.result.message, item.result.message.usage
    cost = est_cost(task['assigned_model'], usage.input_tokens, usage.output_tokens) or 0.0
    result_msg_id = f"taskmsg_{task_id}"
    conn.execute("INSERT OR REPLACE INTO messages (message_id, thread_id, role, content, attachments, status, created_at, input_tokens, output_tokens, cost, model, parent_project_run_id) VALUES (?, ?, 'assistant', ?, '', 'completed_new', ?, ?, ?, ?, ?, ?)", (result_msg_id, pr['thread_id'], f"### Task: {task['title']}\n\n{result_text(message)}", datetime.now(), usage.input_tokens, usage.output_tokens, cost, task['assigned_model'], pr['project_run_id']))
    conn.execute("UPDATE project_tasks SET status='completed', actual_cost=?, result_message_id=?, updated_at=? WHERE task_id=?", (cost, result_msg_id, datetime.now(), task_id))


def fail_unfinished(conn, batch_id, reason):
    """Close out anything in an ended or lost batch that got no result."""
    for m in conn.execute("SELECT message_id FROM messages WHERE batch_id=? AND status IN ('queued','in_progress')", (batch_id,)).fetchall():
        fail_message(conn, m['message_id'], reason)
    conn.execute("UPDATE project_tasks SET status='failed', updated_at=? WHERE batch_id=? AND status IN ('queued','in_progress')", (datetime.now(), batch_id))


def settle_project(conn, project_run_id):
    # Recomputed from the tasks, so reprocessing a batch cannot count spend twice.
    conn.execute("UPDATE project_runs SET budget_spent=(SELECT COALESCE(SUM(actual_cost), 0) FROM project_tasks WHERE project_run_id=?), updated_at=? WHERE project_run_id=?", (project_run_id, datetime.now(), project_run_id))
    fresh = conn.execute("SELECT * FROM project_runs WHERE project_run_id=?", (project_run_id,)).fetchone()
    if not fresh or fresh['status'] != 'running':
        return
    if fresh['budget_spent'] >= fresh['budget_limit'] * (fresh['budget_warning_pct'] / 100.0):
        conn.execute("UPDATE project_runs SET status='budget_warning', paused_reason=?, updated_at=? WHERE project_run_id=?", (f"Spend ${fresh['budget_spent']:.4f} reached warning threshold for budget ${fresh['budget_limit']:.2f}", datetime.now(), project_run_id))
    elif conn.execute("SELECT COUNT(*) c FROM project_tasks WHERE project_run_id=? AND status IN ('pending','queued','in_progress')", (project_run_id,)).fetchone()['c'] == 0:
        conn.execute("UPDATE project_runs SET status='synthesizing', updated_at=? WHERE project_run_id=?", (datetime.now(), project_run_id))


def retrieve_batches():
    conn = get_db()
    batches = conn.execute("SELECT * FROM batches WHERE status NOT IN ('ended','canceled','failed')").fetchall()
    conn.commit()
    for b in batches:
        try:
            client = get_client()
            r = client.messages.batches.retrieve(b['batch_id'])
            conn.execute("UPDATE batches SET status=? WHERE batch_id=?", (r.processing_status, b['batch_id']))
            if r.processing_status == 'ended':
                pr = conn.execute("SELECT * FROM project_runs WHERE project_run_id=?", (b['project_run_id'],)).fetchone() if b['batch_kind'] == 'project' else None
                # Streams the JSONL results one line at a time.
                for item in client.messages.batches.results(b['batch_id']):
                    if b['batch_kind'] == 'chat':
                        apply_chat_result(conn, item)
                    elif pr:
                        apply_task_result(conn, pr, item)
                fail_unfinished(conn, b['batch_id'], 'The batch ended without a result for this request.')
                if pr:
                    settle_project(conn, pr['project_run_id'])
            elif r.processing_status == 'in_progress':
                conn.execute("UPDATE messages SET status='in_progress' WHERE batch_id=? AND status='queued'", (b['batch_id'],))
                conn.execute("UPDATE project_tasks SET status='in_progress', updated_at=? WHERE batch_id=? AND status='queued'", (datetime.now(), b['batch_id']))
            conn.commit()
        except anthropic.NotFoundError:
            conn.rollback()
            conn.execute("UPDATE batches SET status='failed' WHERE batch_id=?", (b['batch_id'],))
            fail_unfinished(conn, b['batch_id'], 'Anthropic no longer has this batch or its results (they are kept for a limited time, and are tied to the API key workspace).')
            if b['project_run_id']:
                settle_project(conn, b['project_run_id'])
            conn.commit()
        except Exception as e:
            conn.rollback()
            log(f"Batch retrieve error for {b['batch_id']}: {type(e).__name__}: {str(e)[:200]}")
    conn.close()

def synthesize_projects():
    conn = get_db()
    runs = conn.execute("SELECT * FROM project_runs WHERE status IN ('synthesizing','awaiting_summary')").fetchall()
    leader_model = get_setting(conn, 'ollama_model', 'llama3.1:8b')
    for pr in runs:
        tasks = conn.execute("SELECT * FROM project_tasks WHERE project_run_id=? ORDER BY task_order", (pr['project_run_id'],)).fetchall()
        outputs = []
        for t in tasks:
            if t['result_message_id']:
                msg = conn.execute("SELECT content FROM messages WHERE message_id=?", (t['result_message_id'],)).fetchone()
                if msg: outputs.append(msg['content'])
        failed = [t['title'] for t in tasks if t['status'] == 'failed']
        if failed:
            outputs.append('These tasks failed and produced no output: ' + '; '.join(failed))
        if pr['status'] == 'awaiting_summary' and not outputs:
            outputs.append('No completed task outputs were available yet.')
        synth_prompt = f"Project request:\n{pr['project_prompt']}\n\nTask outputs:\n\n" + '\n\n---\n\n'.join(outputs)
        final_id = f"final_{pr['project_run_id']}"
        try:
            conn.execute("INSERT OR IGNORE INTO messages (message_id, thread_id, role, content, attachments, status, created_at, model, parent_project_run_id) VALUES (?, ?, 'assistant', 'Synthesizing...', '', 'in_progress', ?, ?, ?)", (final_id, pr['thread_id'], datetime.now(), leader_model, pr['project_run_id']))
            conn.commit()

            last_update = [time.time()]
            def update_synth_ui(text):
                if time.time() - last_update[0] > 1.0:
                    conn.execute("UPDATE messages SET content=? WHERE message_id=?", (text, final_id))
                    conn.commit()
                    last_update[0] = time.time()

            final = ollama_chat(leader_model, synth_prompt, system='You are the leader model. Synthesize agent outputs into a coherent final result. Wrap preliminary thoughts in <think> tags. If the project was stopped for budget, summarize what was completed, what remains, and the next step.', stream_callback=update_synth_ui)

            conn.execute("UPDATE messages SET content=?, status='completed_new' WHERE message_id=?", (final, final_id))
            conn.execute("UPDATE project_runs SET status='completed', final_summary=?, updated_at=? WHERE project_run_id=?", (final, datetime.now(), pr['project_run_id']))
            conn.commit()
        except Exception as e:
            conn.rollback()
            conn.execute("UPDATE messages SET content=?, status='error' WHERE message_id=?", ('Error: synthesis failed.', final_id))
            conn.execute("UPDATE project_runs SET status='error', paused_reason=?, updated_at=? WHERE project_run_id=?", (redact(str(e))[:500], datetime.now(), pr['project_run_id']))
            conn.commit()
    conn.close()

def run_once():
    for step in (recover_interrupted, plan_project_runs, dispatch_project_tasks,
                 process_chat_pending, retrieve_batches, synthesize_projects):
        try:
            step()
        except Exception as e:
            log(f'Worker error in {step.__name__}: {type(e).__name__}: {str(e)[:200]}')


if __name__ == '__main__':
    init_db()
    threading.Thread(target=heartbeat_loop, daemon=True).start()
    log('Worker started. Waiting for tasks...')
    while True:
        run_once()
        time.sleep(15)
