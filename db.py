import os
import re
import time
from contextlib import contextmanager

from psycopg import connect
from psycopg.rows import dict_row

# No built-in credentials. The password may be part of the URL or come from PGPASSWORD.
DATABASE_URL = os.getenv('DATABASE_URL', '')
DB_CONNECT_RETRIES = int(os.getenv('DB_CONNECT_RETRIES', '20'))
DB_CONNECT_DELAY = float(os.getenv('DB_CONNECT_DELAY', '2'))
_INIT_LOCK_ID = 81924511

SCHEMA_SQL = [
    """
    CREATE TABLE IF NOT EXISTS app_settings (
        key TEXT PRIMARY KEY,
        value TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS threads (
        thread_id TEXT PRIMARY KEY,
        created_at TIMESTAMP,
        title TEXT,
        max_context INTEGER DEFAULT 0,
        mode TEXT DEFAULT 'chat'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS messages (
        message_id TEXT PRIMARY KEY,
        thread_id TEXT,
        role TEXT,
        content TEXT,
        attachments TEXT,
        status TEXT,
        created_at TIMESTAMP,
        input_tokens INTEGER DEFAULT 0,
        output_tokens INTEGER DEFAULT 0,
        cost DOUBLE PRECISION DEFAULT 0.0,
        model TEXT,
        parent_project_run_id TEXT,
        batch_id TEXT,
        seq BIGSERIAL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS batches (
        batch_id TEXT PRIMARY KEY,
        status TEXT,
        created_at TIMESTAMP,
        batch_kind TEXT DEFAULT 'chat',
        project_run_id TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS stored_files (
        file_id TEXT PRIMARY KEY,
        message_id TEXT,
        thread_id TEXT,
        original_filename TEXT,
        media_type TEXT,
        storage_path TEXT,
        file_size BIGINT,
        uploaded INTEGER DEFAULT 1,
        created_at TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS code_blocks (
        code_id TEXT PRIMARY KEY,
        message_id TEXT,
        thread_id TEXT,
        filename TEXT,
        language TEXT,
        storage_path TEXT,
        created_at TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS project_runs (
        project_run_id TEXT PRIMARY KEY,
        thread_id TEXT,
        status TEXT,
        created_at TIMESTAMP,
        updated_at TIMESTAMP,
        leader_model TEXT,
        execution_model TEXT,
        budget_limit DOUBLE PRECISION,
        budget_spent DOUBLE PRECISION DEFAULT 0.0,
        budget_warning_pct DOUBLE PRECISION DEFAULT 80.0,
        agent_mode TEXT DEFAULT 'dynamic',
        manual_agent_count INTEGER DEFAULT 3,
        requested_agent_count INTEGER DEFAULT 0,
        compression_mode TEXT DEFAULT 'auto',
        compression_trigger_tokens INTEGER DEFAULT 30000,
        recent_raw_messages INTEGER DEFAULT 8,
        paused_reason TEXT,
        project_prompt TEXT,
        final_summary TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS project_tasks (
        task_id TEXT PRIMARY KEY,
        project_run_id TEXT,
        task_order INTEGER,
        title TEXT,
        instructions TEXT,
        max_output_tokens INTEGER DEFAULT 2048,
        assigned_model TEXT,
        status TEXT,
        batch_id TEXT,
        estimated_cost DOUBLE PRECISION DEFAULT 0.0,
        actual_cost DOUBLE PRECISION DEFAULT 0.0,
        result_message_id TEXT,
        created_at TIMESTAMP,
        updated_at TIMESTAMP
    )
    """,
    # Columns added after early installs. They do nothing on a fresh database.
    "ALTER TABLE messages ADD COLUMN IF NOT EXISTS batch_id TEXT",
    "ALTER TABLE messages ADD COLUMN IF NOT EXISTS seq BIGSERIAL",
    "ALTER TABLE project_tasks ADD COLUMN IF NOT EXISTS batch_id TEXT",
    "ALTER TABLE project_tasks ADD COLUMN IF NOT EXISTS max_output_tokens INTEGER DEFAULT 2048",
]

DEFAULT_SETTINGS = {
    'default_budget_warning_pct': '80',
    'default_compression_mode': 'auto',
    'default_compression_trigger_tokens': '30000',
    'default_recent_raw_messages': '8',
    'default_manual_agent_count': '3',
    'default_project_budget': '2.00',
    'default_batch_max_tokens': '8192',
    'ollama_base_url': 'http://host.docker.internal:11434',
    'ollama_model': 'llama3.1:8b',
}

INSERT_IGNORE_RE = re.compile(r'^\s*INSERT\s+OR\s+IGNORE\s+INTO\s+([^\s(]+)\s*(\([^)]*\))\s*VALUES', re.IGNORECASE | re.DOTALL)
INSERT_REPLACE_RE = re.compile(r'^\s*INSERT\s+OR\s+REPLACE\s+INTO\s+([^\s(]+)\s*\(([^)]*)\)\s*VALUES', re.IGNORECASE | re.DOTALL)


def _translate_sql(sql: str) -> str:
    m = INSERT_IGNORE_RE.match(sql)
    if m:
        table = m.group(1)
        cols = m.group(2)
        sql = INSERT_IGNORE_RE.sub(f'INSERT INTO {table} {cols} VALUES', sql)
        sql += ' ON CONFLICT DO NOTHING'

    m = INSERT_REPLACE_RE.match(sql)
    if m:
        table = m.group(1)
        cols = [c.strip() for c in m.group(2).split(',')]
        pk = cols[0]
        updates = ', '.join(f'{c}=EXCLUDED.{c}' for c in cols[1:])
        sql = INSERT_REPLACE_RE.sub(f'INSERT INTO {table} ({", ".join(cols)}) VALUES', sql)
        sql += f' ON CONFLICT ({pk}) DO UPDATE SET {updates}'

    return sql.replace('?', '%s')


class CompatCursor:
    def __init__(self, cur):
        self.cur = cur

    def execute(self, sql, params=None):
        self.cur.execute(_translate_sql(sql), params or ())
        return self

    @property
    def rowcount(self):
        return self.cur.rowcount

    def fetchone(self):
        return self.cur.fetchone()

    def fetchall(self):
        return self.cur.fetchall()

    def __iter__(self):
        return iter(self.cur)

    def close(self):
        self.cur.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


class CompatConnection:
    def __init__(self, conn):
        self.conn = conn

    def cursor(self):
        return CompatCursor(self.conn.cursor(row_factory=dict_row))

    def execute(self, sql, params=None):
        cur = self.conn.cursor(row_factory=dict_row)
        cur.execute(_translate_sql(sql), params or ())
        return CompatCursor(cur)

    def commit(self):
        self.conn.commit()

    def rollback(self):
        self.conn.rollback()

    def close(self):
        self.conn.close()


def raw_connect():
    if not DATABASE_URL:
        raise RuntimeError('DATABASE_URL is not set. See .env.example.')
    last_error = None
    for attempt in range(1, DB_CONNECT_RETRIES + 1):
        try:
            conn = connect(DATABASE_URL, row_factory=dict_row)
            conn.autocommit = False
            return conn
        except Exception as e:
            last_error = e
            if attempt == DB_CONNECT_RETRIES:
                raise
            time.sleep(DB_CONNECT_DELAY)
    raise last_error


def get_db():
    return CompatConnection(raw_connect())


@contextmanager
def advisory_lock(conn, lock_id=_INIT_LOCK_ID):
    conn.execute('SELECT pg_advisory_lock(%s)', (lock_id,))
    try:
        yield
    except Exception:
        conn.rollback()  # an aborted transaction would make the unlock fail too
        raise
    finally:
        conn.execute('SELECT pg_advisory_unlock(%s)', (lock_id,))


def init_db():
    conn = get_db()
    try:
        with advisory_lock(conn):
            for sql in SCHEMA_SQL:
                conn.execute(sql)
            for k, v in DEFAULT_SETTINGS.items():
                conn.execute('INSERT INTO app_settings (key, value) VALUES (%s, %s) ON CONFLICT (key) DO NOTHING', (k, v))
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
