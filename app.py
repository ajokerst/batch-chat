import os
import re
import json
import uuid
from datetime import datetime, timedelta
from pathlib import Path
import streamlit as st
from anthropic import Anthropic
from streamlit_autorefresh import st_autorefresh
import auth
import models_config
from db import get_db, init_db
from safety import safe_markdown

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv('APP_DATA_DIR') or APP_DIR / 'data')
FILES_DIR = DATA_DIR / 'files'
GENERATED_DIR = DATA_DIR / 'generated'
FILES_DIR.mkdir(parents=True, exist_ok=True)
GENERATED_DIR.mkdir(parents=True, exist_ok=True)

LANG_EXT = {
    'python': '.py', 'py': '.py', 'sql': '.sql', 'html': '.html', 'javascript': '.js',
    'js': '.js', 'json': '.json', 'markdown': '.md', 'md': '.md', 'bash': '.sh', 'sh': '.sh',
    'yaml': '.yml', 'yml': '.yml', 'xml': '.xml', 'css': '.css', 'typescript': '.ts', 'ts': '.ts',
    'c#': '.cs', 'csharp': '.cs', 'c++': '.cpp', 'f#': '.fs', 'powershell': '.ps1'
}

def get_setting(key, default=None):
    conn = get_db()
    row = conn.execute("SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
    conn.close()
    return row['value'] if row else default

def set_setting(key, value):
    conn = get_db()
    conn.execute("INSERT INTO app_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))
    conn.commit()
    conn.close()

@st.cache_data(ttl="1h")
def get_models():
    try:
        client = Anthropic(api_key=(os.getenv('ANTHROPIC_API_KEY') or '').strip(), timeout=10, max_retries=1)
        ids = [m.id for m in client.models.list() if 'claude' in m.id.lower()]
    except Exception:
        ids = []
    return models_config.order_models(ids)

def save_uploaded_file(uploaded_file, thread_id, message_id):
    file_id = str(uuid.uuid4())
    safe_name = uploaded_file.name.replace('/', '_').replace('\\', '_').replace('\x00', '_')
    # Filesystems limit names to 255 bytes; keep the end so the extension survives.
    safe_name = safe_name.encode('utf-8')[-180:].decode('utf-8', 'ignore')
    storage_path = FILES_DIR / f'{file_id}_{safe_name}'
    data = uploaded_file.getvalue()
    with open(storage_path, 'wb') as f:
        f.write(data)
    conn = get_db()
    conn.execute("INSERT INTO stored_files (file_id, message_id, thread_id, original_filename, media_type, storage_path, file_size, uploaded, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)", (file_id, message_id, thread_id, uploaded_file.name, uploaded_file.type or 'application/octet-stream', str(storage_path), len(data), datetime.now()))
    conn.commit()
    conn.close()
    return {'file_id': file_id, 'media_type': uploaded_file.type or 'application/octet-stream', 'filename': uploaded_file.name, 'storage_path': str(storage_path), 'file_size': len(data)}

def create_code_files_for_message(message_id, thread_id, content):
    if not content: return
    conn = get_db()

    parts = re.split(r'(```[^\n`]*\n.*?```)', content, flags=re.DOTALL)
    last_header = None
    code_index = 1

    for part in parts:
        if part.startswith('```'):
            m = re.match(r'```([^\n`]*)\n(.*)```', part, flags=re.DOTALL)
            if m:
                lang = re.sub(r'[^\w+#\-]', '', (m.group(1).split() or [''])[0]).lower()
                code = m.group(2)
                ext = LANG_EXT.get(lang) or '.' + re.sub(r'[^\w\-]', '', lang)
                if ext == '.': ext = '.txt'

                if last_header:
                    safe_name = re.sub(r'[^a-zA-Z0-9_\- ]', '', last_header).strip()
                    safe_name = re.sub(r'\s+', '_', safe_name)[:80]
                    if not safe_name: safe_name = "code_block"
                    filename = f"{safe_name}{ext}"
                else:
                    filename = f'code_{message_id[:8]}_{code_index}{ext}'
                if len(ext) > 16:
                    filename = f'code_{message_id[:8]}_{code_index}.txt'

                code_id = str(uuid.uuid4())
                path = GENERATED_DIR / f"{code_id}_{filename}"
                with open(path, 'w', encoding='utf-8') as f:
                    f.write(code)
                conn.execute("INSERT OR IGNORE INTO code_blocks (code_id, message_id, thread_id, filename, language, storage_path, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)", (code_id, message_id, thread_id, filename, lang, str(path), datetime.now()))
                code_index += 1
        else:
            headers = re.findall(r'^#+\s+(.+)$', part, flags=re.MULTILINE)
            if headers:
                last_header = headers[-1]

    conn.commit()
    conn.close()

def create_new_thread(mode='chat'):
    conn = get_db()
    thread_id = f"thread_{datetime.now().strftime('%Y%m%d%H%M%S%f')}"
    conn.execute("INSERT INTO threads (thread_id, created_at, title, max_context, mode) VALUES (?, ?, ?, ?, ?)", (thread_id, datetime.now(), 'New Conversation', 0, mode))
    conn.commit()
    conn.close()
    return thread_id

def delete_thread(thread_id):
    conn = get_db()
    files = conn.execute("SELECT storage_path FROM stored_files WHERE thread_id=?", (thread_id,)).fetchall()
    codes = conn.execute("SELECT storage_path FROM code_blocks WHERE thread_id=?", (thread_id,)).fetchall()
    for row in files:
        try: Path(row['storage_path']).unlink(missing_ok=True)
        except Exception: pass
    for row in codes:
        try: Path(row['storage_path']).unlink(missing_ok=True)
        except Exception: pass
    conn.execute("DELETE FROM stored_files WHERE thread_id=?", (thread_id,))
    conn.execute("DELETE FROM code_blocks WHERE thread_id=?", (thread_id,))
    conn.execute("DELETE FROM project_tasks WHERE project_run_id IN (SELECT project_run_id FROM project_runs WHERE thread_id=?)", (thread_id,))
    conn.execute("DELETE FROM messages WHERE thread_id=?", (thread_id,))
    conn.execute("DELETE FROM project_runs WHERE thread_id=?", (thread_id,))
    conn.execute("DELETE FROM threads WHERE thread_id=?", (thread_id,))
    conn.commit()
    conn.close()

def delete_all_data():
    """Delete every conversation and stored file. Settings are kept."""
    conn = get_db()
    for table in ('stored_files', 'code_blocks', 'project_tasks', 'batches', 'messages', 'project_runs', 'threads'):
        conn.execute(f"DELETE FROM {table}")
    conn.commit()
    conn.close()
    for folder in (FILES_DIR, GENERATED_DIR):
        for path in folder.iterdir():
            if path.is_file():
                path.unlink(missing_ok=True)

def render_attachment_downloads(message_id):
    conn = get_db()
    files = conn.execute("SELECT * FROM stored_files WHERE message_id=? ORDER BY created_at", (message_id,)).fetchall()
    conn.close()
    for f in files:
        cols = st.columns([6,2])
        with cols[0]: st.caption(safe_markdown(f"📎 {f['original_filename']} ({f['file_size']} bytes)"))
        with cols[1]:
            data = Path(f['storage_path']).read_bytes() if Path(f['storage_path']).exists() else b''
            st.download_button('Download', data=data, file_name=f['original_filename'], mime=f['media_type'], key=f"dl_{f['file_id']}")

def render_code_downloads(message_id):
    conn = get_db()
    rows = conn.execute("SELECT * FROM code_blocks WHERE message_id=? ORDER BY created_at", (message_id,)).fetchall()
    conn.close()
    for r in rows:
        cols = st.columns([6,2])
        with cols[0]: st.caption(f"💾 Code file: {r['filename']}")
        with cols[1]:
            data = Path(r['storage_path']).read_bytes() if Path(r['storage_path']).exists() else b''
            st.download_button('Download', data=data, file_name=r['filename'], key=f"code_{r['code_id']}")

@st.cache_resource
def init_schema_once():
    init_db()
    return True

st.set_page_config(page_title='Batch Chat v5.1', layout='wide')
auth.require_login(st)
init_schema_once()
st.title('Batch Chat v5.1')
st.caption('Unofficial client for the Claude API. Not affiliated with or endorsed by Anthropic.')

conn = get_db()
pending_count = conn.execute("SELECT COUNT(*) c FROM messages WHERE status IN ('pending','queued','in_progress')").fetchone()['c']
project_pending = conn.execute("SELECT COUNT(*) c FROM project_runs WHERE status IN ('planning','running','budget_warning','error','synthesizing','awaiting_summary')").fetchone()['c']
if pending_count > 0 or project_pending > 0:
    st_autorefresh(interval=4000, key='refresh')

with st.sidebar:
    st.header('Global Settings')
    default_budget = st.number_input('Default project budget ($)', value=float(get_setting('default_project_budget', '2.0')), min_value=0.1, step=0.1)
    default_warn = st.slider('Default budget warning %', min_value=50, max_value=95, value=int(float(get_setting('default_budget_warning_pct', '80'))))
    comp_mode = st.selectbox('Default compression mode', ['off', 'auto', 'always'], index=['off','auto','always'].index(get_setting('default_compression_mode', 'auto')))
    comp_trigger = st.number_input('Compression trigger tokens', min_value=1000, value=int(get_setting('default_compression_trigger_tokens', '30000')), step=1000)
    recent_raw = st.number_input('Recent raw messages to keep', min_value=2, value=int(get_setting('default_recent_raw_messages', '8')), step=1)
    ollama_url = st.text_input('Ollama base URL', value=get_setting('ollama_base_url', 'http://host.docker.internal:11434'))
    ollama_model = st.text_input('Ollama model', value=get_setting('ollama_model', 'llama3.1:8b'))
    batch_max_tokens = st.number_input('Batch max output tokens', min_value=1024, value=int(get_setting('default_batch_max_tokens', '8192')), step=512)
    if st.button('Save Global Settings', use_container_width=True):
        for k, v in {'default_project_budget': default_budget, 'default_budget_warning_pct': default_warn, 'default_compression_mode': comp_mode, 'default_compression_trigger_tokens': comp_trigger, 'default_recent_raw_messages': recent_raw, 'ollama_base_url': ollama_url, 'ollama_model': ollama_model, 'default_batch_max_tokens': batch_max_tokens}.items():
            set_setting(k, v)
        st.success('Saved settings')

    with st.expander('Delete data'):
        st.caption('Removes all conversations, prompts, results and files from this app. Batches already sent to Anthropic still run and are billed.')
        sure = st.checkbox('I understand this cannot be undone')
        if st.button('Delete all data', disabled=not sure):
            delete_all_data()
            st.session_state.current_thread = None
            conn.close(); st.rerun()

    st.divider()
    st.header('Chats')
    cols = st.columns(2)
    if cols[0].button('➕ Chat', use_container_width=True):
        st.session_state.current_thread = create_new_thread('chat')
        conn.close(); st.rerun()
    if cols[1].button('🗂️ Project', use_container_width=True):
        st.session_state.current_thread = create_new_thread('project')
        conn.close(); st.rerun()

    threads = conn.execute("SELECT * FROM threads ORDER BY created_at DESC").fetchall()
    if not threads:
        st.session_state.current_thread = create_new_thread('chat')
        conn.close(); st.rerun()
    if 'current_thread' not in st.session_state or st.session_state.current_thread not in [t['thread_id'] for t in threads]:
        st.session_state.current_thread = threads[0]['thread_id']
    for t in threads:
        c1, c2 = st.columns([5,1])
        title = t['title'] or 'New Conversation'
        label = ('🗂️ ' if t['mode']=='project' else '💬 ') + (title[:28] + ('...' if len(title)>28 else ''))
        with c1:
            if st.button(label, key=f"th_{t['thread_id']}", use_container_width=True, type='primary' if t['thread_id']==st.session_state.current_thread else 'secondary'):
                st.session_state.current_thread = t['thread_id']
                conn.close(); st.rerun()
        with c2:
            if st.button('🗑️', key=f"del_{t['thread_id']}"):
                delete_thread(t['thread_id'])
                st.session_state.current_thread = None
                conn.close(); st.rerun()

thread = conn.execute("SELECT * FROM threads WHERE thread_id=?", (st.session_state.current_thread,)).fetchone()
thread_mode = thread['mode']

with st.expander('Thread Settings', expanded=False):
    models = get_models()
    chat_model = st.selectbox('Execution model', models, key='chat_model')
    if not models_config.has_price(chat_model):
        st.caption('No price set for this model in models.json, so costs are not shown.')
    if thread_mode == 'project':
        budget = st.number_input('Budget for this project ($)', min_value=0.10, value=float(get_setting('default_project_budget', '2.0')), step=0.10)
        warn_pct = st.slider('Warning threshold %', 50, 95, int(float(get_setting('default_budget_warning_pct', '80'))), key='warn_pct')
        agent_mode = st.radio('Agent mode', ['dynamic', 'manual'], horizontal=True)
        manual_agents = st.number_input('Manual agent count', min_value=1, max_value=20, value=int(get_setting('default_manual_agent_count', '3')), disabled=(agent_mode!='manual'))
        compression_mode = st.selectbox('Compression mode', ['off','auto','always'], index=['off','auto','always'].index(get_setting('default_compression_mode', 'auto')))
        compression_trigger = st.number_input('Compress if estimated tokens exceed', min_value=1000, value=int(get_setting('default_compression_trigger_tokens', '30000')), step=1000)
        recent_raw_messages = st.number_input('Keep this many recent messages raw', min_value=2, value=int(get_setting('default_recent_raw_messages', '8')))
    else:
        ctx = st.number_input('Max previous messages (0 = all)', min_value=0, value=int(thread['max_context'] or 0))
        if st.button('Save Thread Settings'):
            conn.execute("UPDATE threads SET max_context=? WHERE thread_id=?", (ctx, thread['thread_id']))
            conn.commit()
            st.success('Saved')

messages = conn.execute("SELECT * FROM messages WHERE thread_id=? ORDER BY created_at, seq", (thread['thread_id'],)).fetchall()

if thread_mode == 'project':
    pr = conn.execute("SELECT * FROM project_runs WHERE thread_id=? ORDER BY created_at DESC LIMIT 1", (thread['thread_id'],)).fetchone()
    if pr:
        cols = st.columns(5)
        cols[0].metric('Status', pr['status'])
        cols[1].metric('Budget', f"${pr['budget_limit']:.2f}")
        cols[2].metric('Spent', f"${pr['budget_spent']:.4f}" if models_config.has_price(pr['execution_model']) else 'unknown')
        cols[3].metric('Warn %', f"{pr['budget_warning_pct']:.0f}%")
        cols[4].metric('Agents', pr['requested_agent_count'] or pr['manual_agent_count'])
        if pr['status'] in ['budget_warning', 'error']:
            st.warning(safe_markdown((pr['paused_reason'] or 'Paused / Error').replace('$', '\\$')))  # two dollar signs would draw as math
            a,b,c = st.columns(3)
            if a.button('Retry / Continue'):
                has_tasks = conn.execute("SELECT COUNT(*) c FROM project_tasks WHERE project_run_id=?", (pr['project_run_id'],)).fetchone()['c']
                conn.execute("UPDATE project_runs SET status=?, paused_reason=NULL, updated_at=? WHERE project_run_id=?", ('running' if has_tasks else 'planning', datetime.now(), pr['project_run_id']))
                conn.commit(); conn.close(); st.rerun()
            if b.button('Stop + Summarize'):
                # Otherwise a later Retry (after a failed summary) would send the stopped tasks and cost money.
                conn.execute("UPDATE project_tasks SET status='cancelled', updated_at=? WHERE project_run_id=? AND status='pending'", (datetime.now(), pr['project_run_id']))
                conn.execute("UPDATE project_runs SET status='awaiting_summary', updated_at=? WHERE project_run_id=?", (datetime.now(), pr['project_run_id']))
                conn.commit(); conn.close(); st.rerun()
            cheaper = models_config.load()['cheaper_model']
            if c.button(f'Switch to {cheaper}'):
                has_tasks = conn.execute("SELECT COUNT(*) c FROM project_tasks WHERE project_run_id=?", (pr['project_run_id'],)).fetchone()['c']
                conn.execute("UPDATE project_tasks SET assigned_model=? WHERE project_run_id=? AND status='pending'", (cheaper, pr['project_run_id']))
                conn.execute("UPDATE project_runs SET execution_model=?, status=?, paused_reason=NULL, updated_at=? WHERE project_run_id=?", (cheaper, 'running' if has_tasks else 'planning', datetime.now(), pr['project_run_id']))
                conn.commit(); conn.close(); st.rerun()
        tasks = conn.execute("SELECT * FROM project_tasks WHERE project_run_id=? ORDER BY task_order", (pr['project_run_id'],)).fetchall()
        if tasks:
            st.subheader('Project Tasks')
            for t in tasks:
                cost_text = f" — est \\${t['estimated_cost']:.4f} / actual \\${t['actual_cost']:.4f}" if models_config.has_price(t['assigned_model']) else ''
                st.write(safe_markdown(f"{t['task_order']}. {t['title']} — {t['status']}{cost_text}"))

for msg in messages:
    with st.chat_message(msg['role']):
        if msg['created_at']:
            st.caption(f"🕒 {str(msg['created_at']).split('.')[0]}")
        if msg['content']:
            content = msg['content']
            # Check for <think> or <thought>
            think_match = re.search(r'<(think|thought)>(.*?)</\1>', content, flags=re.DOTALL)
            open_think_match = re.search(r'<(think|thought)>(.*)', content, flags=re.DOTALL)

            if think_match:
                tag_name = think_match.group(1)
                pre, rest = content.split(f'<{tag_name}>', 1)
                think_content, post = rest.split(f'</{tag_name}>', 1)

                if pre.strip(): st.markdown(safe_markdown(pre))
                with st.expander("💭 Model's thought process"):
                    st.markdown(safe_markdown(think_content))
                if post.strip(): st.markdown(safe_markdown(post))
            elif open_think_match:
                tag_name = open_think_match.group(1)
                pre, think_content = content.split(f'<{tag_name}>', 1)

                if pre.strip(): st.markdown(safe_markdown(pre))
                with st.expander("💭 Model is thinking...", expanded=True):
                    st.markdown(safe_markdown(think_content))
            else:
                st.markdown(safe_markdown(content))
        render_attachment_downloads(msg['message_id'])
        render_code_downloads(msg['message_id'])
        if msg['status'] in ['pending','queued','in_progress']:
            st.info(f"⏳ Message is currently: {msg['status']} in batch queue...")
        if msg['role']=='assistant' and msg['status']=='completed' and (msg['cost'] or 0) > 0:
            st.caption(f"💰 Cost: ${msg['cost']:.5f} | Tokens: {msg['input_tokens']} in, {msg['output_tokens']} out")
        if msg['status'] == 'completed_new':
            # The update claims the row, so two open tabs do not both write the code files.
            claimed = conn.execute("UPDATE messages SET status='completed' WHERE message_id=? AND status='completed_new'", (msg['message_id'],)).rowcount
            if claimed:
                create_code_files_for_message(msg['message_id'], msg['thread_id'], msg['content'])
            conn.commit()
            conn.close(); st.rerun()

# A new key after each send empties the uploader, so files are not attached (and billed) twice.
st.session_state.setdefault('upload_round', 0)
uploaded_files = st.file_uploader('Attach files (images, pdfs, zip, md, txt, sql, code)', accept_multiple_files=True, key=f"upload_{st.session_state.upload_round}")
if thread_mode == 'project':
    st.caption('Project mode uses only the text of your request. Attached files are stored but not sent to the planner or the tasks.')

if prompt := st.chat_input('Message the model (via Batch API)...'):
    user_id = f"msg_{datetime.now().strftime('%Y%m%d%H%M%S%f')}"
    assistant_id = f"ast_{datetime.now().strftime('%Y%m%d%H%M%S%f')}"
    now = datetime.now()
    reply_at = now + timedelta(microseconds=1)
    st.session_state.upload_round += 1
    if len(messages) <= 1 and (thread['title'] == 'New Conversation' or not thread['title']):
        conn.execute("UPDATE threads SET title=? WHERE thread_id=?", (prompt[:45] + ('...' if len(prompt)>45 else ''), thread['thread_id']))
    attachments_meta = []
    if uploaded_files:
        for uf in uploaded_files:
            attachments_meta.append(save_uploaded_file(uf, thread['thread_id'], user_id))
    conn.execute("INSERT INTO messages (message_id, thread_id, role, content, attachments, status, created_at, model) VALUES (?, ?, 'user', ?, ?, 'completed', ?, ?)", (user_id, thread['thread_id'], prompt, json.dumps(attachments_meta), now, chat_model))
    if thread_mode == 'chat':
        conn.execute("INSERT INTO messages (message_id, thread_id, role, content, attachments, status, created_at, model) VALUES (?, ?, 'assistant', '', ?, 'pending', ?, ?)", (assistant_id, thread['thread_id'], chat_model, reply_at, chat_model))
    else:
        project_run_id = str(uuid.uuid4())
        requested_count = int(manual_agents if agent_mode == 'manual' else 0)
        conn.execute("INSERT INTO project_runs (project_run_id, thread_id, status, created_at, updated_at, leader_model, execution_model, budget_limit, budget_warning_pct, agent_mode, manual_agent_count, requested_agent_count, compression_mode, compression_trigger_tokens, recent_raw_messages, project_prompt) VALUES (?, ?, 'planning', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (project_run_id, thread['thread_id'], now, now, get_setting('ollama_model','llama3.1:8b'), chat_model, float(budget), float(warn_pct), agent_mode, int(manual_agents), requested_count, compression_mode, int(compression_trigger), int(recent_raw_messages), prompt))
        conn.execute("INSERT INTO messages (message_id, thread_id, role, content, attachments, status, created_at, model, parent_project_run_id) VALUES (?, ?, 'assistant', ?, ?, 'pending', ?, ?, ?)", (assistant_id, thread['thread_id'], 'Project mode request accepted. Ollama planner will create tasks, then Claude batch agents will execute them asynchronously.', chat_model, reply_at, chat_model, project_run_id))
    conn.commit()
    conn.close(); st.rerun()

conn.close()
