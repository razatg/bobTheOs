"""Small SQLite metadata store; native agent history remains outside this database."""
from __future__ import annotations
import json, os, secrets, sqlite3, uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

def now() -> str: return datetime.now(timezone.utc).isoformat()
def new_id() -> str: return uuid.uuid4().hex

class Store:
    def __init__(self, path: str | Path):
        self.path = str(path); Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        schema = (Path(__file__).with_name('schema.sql')).read_text()
        if 'resource_id' in {row['name'] for row in self.db.execute('PRAGMA table_info(scheduled_tasks)')}:
            # Scheduling was tied to one Google Ads account; the Scheduler plugin's jobs are not. Old jobs go.
            self.db.executescript('DROP TABLE IF EXISTS scheduled_runs; DROP TABLE IF EXISTS scheduled_tasks;')
        self.db.executescript(schema)
        from kernel.catalog.registry import SCHEMA as PACKAGE_SCHEMA
        from kernel.identity.connections import SCHEMA as CONNECTION_SCHEMA
        from kernel.identity.resources import SCHEMA as RESOURCE_SCHEMA
        from kernel.identity.sign_in import SCHEMA as SIGN_IN_SCHEMA
        self.db.executescript(PACKAGE_SCHEMA + RESOURCE_SCHEMA + CONNECTION_SCHEMA + SIGN_IN_SCHEMA)
        from kernel.memory.ledger import COLUMNS as LEDGER_COLUMNS
        for table, columns in LEDGER_COLUMNS.items():
            for column, definition in columns:
                self._ensure_column(table, column, definition)
        # A user may belong to several clients; each sign-in remembers which one it is working in.
        self._ensure_column('sessions', 'current_client_id', 'TEXT')
        # The brain and model that actually ran each job (the client's setting can change later).
        self._ensure_column('jobs', 'brain', 'TEXT')
        self._ensure_column('jobs', 'model', 'TEXT')
        from kernel.catalog.registry import COLUMNS as PACKAGE_COLUMNS
        for column, definition in PACKAGE_COLUMNS:
            self._ensure_column('packages', column, definition)
        from server.brains import COLUMNS as BRAIN_COLUMNS
        for column, definition in BRAIN_COLUMNS:
            self._ensure_column('client_instances', column, definition)
        # Each client signs in with a password or with Google, and so does each account (server.signin).
        from server import signin
        self.db.executescript(signin.SCHEMA)
        for column, definition in signin.CLIENT_COLUMNS:
            self._ensure_column('client_instances', column, definition)
        for column, definition in signin.USER_COLUMNS:
            self._ensure_column('users', column, definition)
        self._once('codex-sessions-sandboxed',
                   # A resumed Codex session keeps the sandbox it started with, and sessions started under the
                   # old desktop bypass had none. Start them afresh; the next turn carries the conversation over.
                   "UPDATE conversations SET agent_session_id=NULL WHERE agent_backend='codex'")
        self.db.commit()
    def _once(self, name, sql):
        self.db.execute('CREATE TABLE IF NOT EXISTS migrations (name TEXT PRIMARY KEY, applied_at TEXT NOT NULL)')
        if not self.db.execute('SELECT 1 FROM migrations WHERE name=?', (name,)).fetchone():
            self.db.execute(sql)
            self.db.execute('INSERT INTO migrations (name,applied_at) VALUES (?,?)', (name, now()))
    def _ensure_column(self, table, column, definition):
        columns = {row['name'] for row in self.db.execute(f'PRAGMA table_info({table})')}
        if column not in columns:
            self.db.execute(f'ALTER TABLE {table} ADD COLUMN {column} {definition}')
    def close(self): self.db.close()
    def one(self, sql, args=()): return self.db.execute(sql, args).fetchone()
    def all(self, sql, args=()): return self.db.execute(sql, args).fetchall()
    def run(self, sql, args=()):
        cur = self.db.execute(sql, args); self.db.commit(); return cur
    def thread_handoff_override(self):
        row = self.one('SELECT thread_handoff_input_tokens FROM runtime_settings WHERE singleton=1')
        return int(row['thread_handoff_input_tokens']) if row else None
    def set_thread_handoff_override(self, value):
        self.run('''INSERT INTO runtime_settings (singleton,thread_handoff_input_tokens,updated_at)
          VALUES (1,?,?) ON CONFLICT(singleton) DO UPDATE SET
          thread_handoff_input_tokens=excluded.thread_handoff_input_tokens,updated_at=excluded.updated_at''',
          (int(value), now()))
    def create_session(self, user_id, hours=24):
        sid, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
        self.run('INSERT INTO sessions (id,user_id,csrf_token,expires_at,created_at,revoked_at) VALUES (?,?,?,?,?,NULL)', (sid,user_id,csrf,(datetime.now(timezone.utc)+timedelta(hours=hours)).isoformat(),now()))
        return sid, csrf
    def session_user(self, sid):
        if not sid: return None
        row = self.one('SELECT s.id AS session_id,s.user_id AS id,s.csrf_token,s.current_client_id,s.expires_at,s.created_at,s.revoked_at,u.email_or_identifier,u.password_hash,u.role,u.status,u.password_must_change,u.created_at AS user_created_at,u.last_login_at,u.sign_in FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.id=? AND s.revoked_at IS NULL AND s.expires_at>?',(sid,now()))
        return row
    def event(self, job_id, event_type, payload):
        n = self.one('SELECT COALESCE(MAX(event_id),0)+1 n FROM job_events WHERE job_id=?',(job_id,))['n']
        self.run('INSERT INTO job_events VALUES (?,?,?,?,?)',(job_id,n,event_type,json.dumps(payload),now())); return n

class SecretStore:
    """Small local-dev secret store; production should point this at a real secret manager."""
    def __init__(self, root: str | Path | None = None):
        self.root = Path(root or os.getenv('BOB_SECRET_ROOT', 'data/secrets')).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        try: self.root.chmod(0o700)
        except OSError: pass

    def put(self, value: str) -> str:
        ref = f'secret:{new_id()}'
        path = self.root / ref.split(':', 1)[1]
        path.write_text(value)
        try: path.chmod(0o600)
        except OSError: pass
        return ref

    def get(self, ref: str) -> str:
        if not ref.startswith('secret:'): raise ValueError('invalid secret reference')
        return (self.root / ref.split(':', 1)[1]).read_text()

    def delete(self, ref: str) -> None:
        if ref.startswith('secret:'):
            (self.root / ref.split(':', 1)[1]).unlink(missing_ok=True)
