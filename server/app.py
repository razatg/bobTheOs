from __future__ import annotations
import asyncio, base64, hashlib, json, logging, os, re, secrets, shlex, shutil, signal, sqlite3, time
from datetime import datetime, timezone, timedelta
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request as URLRequest, urlopen
from urllib.error import HTTPError, URLError
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict
from .auth import check_password, csrf, current_user, hash_code, hash_password, same_code
from .agent_runner import AgentRunner, ExecutionPolicy, activity_label, codex_usage, compact_codex_event, custom_analysis_marker, estimate_usage, redact_event_text, schedule_tool_marker
from .assets import AssetValidationError, resolve_asset_path, safe_original_name, store_generated_file, store_upload
from .models import SecretStore, Store, new_id, now
from .scheduling import ScheduleRepository, Scheduler, display_schedule

ROOT = Path(__file__).resolve().parent.parent
STATE_ROOT = Path(os.getenv('BOB_STATE_ROOT', str(ROOT / 'data' / 'client'))).expanduser().resolve()
OFF_SCOPE_SENTINEL = '[[BOB_OUT_OF_SCOPE]]'
SANDBOX_BROKEN_REPLY = ("Bob’s workspace isn’t working right now, so I couldn’t finish this. "
                        "Please ask your Admin to check Bob’s sandbox; nothing was changed.")
SANDBOX_BROKEN_ERROR = "Bob’s sandbox couldn’t run commands in this turn (see its events for the bwrap error)"
OFF_SCOPE_REPLY = "That’s outside this Bob workspace, mate. I’m here for the ads accounts, reports, wiki, setup, and related project work."
runtime_logger = logging.getLogger('bob.runtime')

def user_requested_technical_help(prompt):
    return bool(re.search(r'\b(deploy|deployment|ssh|vm|docker|terminal|debug|debugging)\b', str(prompt).lower()))

CUSTOMER_ARTIFACT_SUFFIXES = {
    '.md': 'markdown', '.csv': 'csv', '.png': 'image', '.jpg': 'image',
    '.jpeg': 'image', '.webp': 'image', '.mp4': 'video',
}
_WIKI_FOLDER = r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}'  # a resource's folder in the client wiki, or shared
_WIKI_TARGET = rf'(?:wiki/{_WIKI_FOLDER}/[^\s)>|\]]+|/(?:app|data|home|tmp)/[^\s)>|\]]*/wiki/{_WIKI_FOLDER}/[^\s)>|\]]+)'
_CHAT_MEDIA_MARKER = re.compile(r'\[\[chat-media:([^|\]\r\n]+)\|[^\]\r\n]{1,240}\]\]')
_SAFE_CHAT_MEDIA_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,179}')

def _safe_artifact_marker(target, label='', customer_id=None, wiki=None):
    match = re.search(rf'(?:^|/)wiki/({_WIKI_FOLDER})/(.+)$', str(target).strip('<>'))
    if not match:
        return '[artifact unavailable]'
    customer, relative = match.groups()
    relative = relative.rstrip('.,;:')
    parts = Path(relative).parts
    if Path(relative).suffix.lower() in {'.yaml', '.yml'} and not any(part in {'.', '..'} for part in parts):
        review = Path(relative).with_suffix('.review.csv')
        folder = ((wiki or STATE_ROOT / 'wiki') / customer).resolve()
        candidate = folder / review
        if candidate.resolve().is_relative_to(folder) and candidate.is_file() and not candidate.is_symlink():
            relative = review.as_posix()
            label = 'Review proposal and results'
    if (customer_id and customer.isdigit() and customer != str(customer_id).replace('-', '')
            or not parts or any(part in {'', '.', '..'} for part in parts)
            or re.search(r'[\[\]|]', relative)
            or Path(relative).suffix.lower() not in CUSTOMER_ARTIFACT_SUFFIXES):
        return '[artifact unavailable]'
    safe_label = re.sub(r'[\[\]|]+', '', str(label)).strip() or Path(relative).stem.replace('-', ' ').replace('_', ' ').title()
    return f'[[artifact:wiki/{customer}/{relative}|{safe_label}]]'

_FENCED_BLOCK = re.compile(r'^```[^\n]*\n(.*?)\n```[ \t]*$', re.S | re.M)
_TABLE_LINE = re.compile(r'^\s*(?:[│┃|┌┐└┘├┤┬┴┼─━╭╮╰╯╞╡╪═║╔╗╚╝╠╣╦╩╬]|\+[-=+]+\+?\s*$)')

def _unfence_tables(value):
    """A code block that holds only a table (box-drawn or pipe) is an answer, not code: keep its lines."""
    def keep(match):
        body = match.group(1)
        rows = [line for line in body.splitlines() if line.strip()]
        return body if rows and all(_TABLE_LINE.match(line) for line in rows) else match.group(0)
    return _FENCED_BLOCK.sub(keep, value)

def sanitize_user_response(text, *, technical=False, customer_id=None, wiki=None):
    """Keep accidental runtime detail out of ordinary Bob answers."""
    value = str(text or '').strip()
    if not value:
        return value
    # Hosted chat has one artifact protocol. Normalize the two common model
    # mistakes before scanning ordinary Markdown links and bare wiki paths:
    # wrapping a canonical marker in Markdown, and using a generic uppercase
    # ARTIFACT envelope. This keeps the frontend input deterministic.
    value = re.sub(
        rf'\[([^\]\n]+)\]\(\s*\[\[artifact:({_WIKI_TARGET})\|[^\]]+\]\]\s*\)',
        lambda match: _safe_artifact_marker(match.group(2), match.group(1), customer_id, wiki),
        value,
        flags=re.I,
    )
    value = re.sub(
        rf'\[\[ARTIFACT:\s*({_WIKI_TARGET})(?:\|([^\]]+))?\s*\]\]',
        lambda match: _safe_artifact_marker(match.group(1), match.group(2) or '', customer_id, wiki),
        value,
        flags=re.I,
    )
    value = re.sub(
        rf'\[([^\]\n]+)\]\((?:<)?({_WIKI_TARGET})(?:>)?\)',
        lambda match: _safe_artifact_marker(match.group(2), match.group(1), customer_id, wiki),
        value,
    )
    value = re.sub(
        rf'(?<![\w/:])({_WIKI_TARGET})',
        lambda match: _safe_artifact_marker(match.group(1), customer_id=customer_id, wiki=wiki),
        value,
    )
    value = re.sub(rf'(?<![\w/])wiki/{_WIKI_FOLDER}/[^\s)>]+\.(?:ya?ml|json|txt)\b', '[internal artifact]', value, flags=re.I)
    value = _unfence_tables(value)
    lines=[]; in_fence=False; redacted=False
    for line in value.splitlines():
        if not technical and re.search(r'\b(?:approval|proposal|plan)[ _-]*hash\b|\b[a-fA-F0-9]{64}\b', line, re.I):
            redacted = True
            continue
        if line.strip().startswith('```'):
            in_fence = not in_fence
            redacted = True
            continue
        if not technical and in_fence:
            continue
        if not technical and re.search(r'(?:^|\s)(?:\./bob|(?:sudo\s+)?(?:sed|tail|ls|cat|grep|docker|python3?|git)\b|(?:id|event|data):\s*\{)', line, re.I):
            redacted = True
            continue
        line = re.sub(r'(?:(?:/app|/data|/home|/tmp)/[^\s"\']+)', '[workspace detail]', line)
        line = re.sub(r'(?i)(?:google-ads-(?:api|garf)\.ya?ml|pull-log\.jsonl)', '[internal config]', line)
        lines.append(line)
    result='\n'.join(lines).strip()
    if redacted and not result:
        return 'Bob completed the check. The internal execution details are kept private.'
    return result

def runtime_log_path():
    metadata_db = Path(os.getenv('BOB_METADATA_DB', str(ROOT / 'data' / 'metadata.sqlite3'))).expanduser()
    return metadata_db.parent / 'logs' / 'bob-runtime.jsonl'

def runtime_log(event, **fields):
    """Write one safe, durable diagnostic record without prompts or secrets."""
    record = {'ts': now(), 'event': event, **fields}
    try:
        path = runtime_log_path(); path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size >= 5 * 1024 * 1024:
            rotated = path.with_suffix('.jsonl.1')
            os.replace(path, rotated)
        with path.open('a', encoding='utf-8') as handle:
            handle.write(json.dumps(record, separators=(',', ':'), default=str) + '\n')
    except OSError:
        runtime_logger.exception('unable to write runtime log event=%s', event)

def cgroup_memory_snapshot():
    root=Path('/sys/fs/cgroup')
    def read(name):
        try: return (root/name).read_text().strip()
        except OSError: return None
    current=read(Path('memory.current')); maximum=read(Path('memory.max')); peak=read(Path('memory.peak'))
    events={}
    try:
        for line in (root/'memory.events').read_text().splitlines():
            k,v=line.split()[:2]; events[k]=int(v)
    except (OSError,ValueError): pass
    def number(value):
        try: return int(value) if value and value!='max' else None
        except ValueError: return None
    current_n,limit_n,peak_n=number(current),number(maximum),number(peak)
    return {'current_bytes':current_n,'limit_bytes':limit_n,'peak_bytes':peak_n,'oom_kill_count':events.get('oom_kill',0),'oom_count':events.get('oom',0)}

def process_snapshot(pid, process_group_id, started_monotonic):
    rows=[]; ticks=os.sysconf(os.sysconf_names.get('SC_CLK_TCK','SC_CLK_TCK'))
    now_mono=time.monotonic()
    for name in os.listdir('/proc'):
        if not name.isdigit(): continue
        try:
            stat=Path('/proc')/name/'stat'; raw=stat.read_text(); tail=raw.rsplit(')',1)[1].split()
            if int(tail[2])!=int(process_group_id): continue
            rss=0
            for line in (Path('/proc')/name/'status').read_text().splitlines():
                if line.startswith('VmRSS:'): rss=int(line.split()[1])*1024; break
            cpu=((int(tail[11])+int(tail[12]))/ticks)/max(.1,now_mono-started_monotonic)*100
            cmd=(Path('/proc')/name/'comm').read_text().strip()
            rows.append({'pid':int(name),'name':cmd[:80],'rss_bytes':rss,'cpu_percent':round(cpu,1),'runtime_seconds':round(max(0,now_mono-started_monotonic),1)})
        except (OSError,ValueError,IndexError,ProcessLookupError): continue
    return sorted(rows,key=lambda x:x['rss_bytes'],reverse=True)

def resource_summary():
    snap=cgroup_memory_snapshot(); return {'resource_summary':snap}

def job_timeout_seconds():
    try:
        return max(1, int(os.getenv('BOB_JOB_TIMEOUT_SECONDS', '600')))
    except ValueError:
        return 600

def max_concurrent_jobs():
    try:
        return max(1, int(os.getenv('BOB_MAX_CONCURRENT_JOBS', '1')))
    except ValueError:
        return 1
DEFAULT_THREAD_HANDOFF_INPUT_TOKENS = 5_000_000

def deployment_thread_handoff_input_tokens():
    try:
        return max(0, int(os.getenv('BOB_THREAD_HANDOFF_INPUT_TOKENS', str(DEFAULT_THREAD_HANDOFF_INPUT_TOKENS))))
    except ValueError:
        return DEFAULT_THREAD_HANDOFF_INPUT_TOKENS

def thread_handoff_settings(store):
    override=store.thread_handoff_override(); fallback=deployment_thread_handoff_input_tokens()
    return {'input_tokens':override if override is not None else fallback,
            'source':'admin' if override is not None else 'environment'}

def thread_handoff_input_tokens(store):
    return thread_handoff_settings(store)['input_tokens']

def previous_thread_usage(store, conversation_id, job_id):
    """Return the latest raw cumulative counters stored for this native thread."""
    rows = store.all('''SELECT je.payload FROM job_events je
      JOIN jobs j ON j.id=je.job_id
      WHERE j.conversation_id=? AND j.id<>? AND je.event_type='agent'
        AND je.payload LIKE '%turn.completed%'
      ORDER BY j.created_at DESC,je.event_id DESC LIMIT 1''', (conversation_id, job_id))
    for row in rows:
        try:
            payload = json.loads(row['payload'])
        except (TypeError, json.JSONDecodeError):
            continue
        if payload.get('type') == 'turn.completed' and isinstance(payload.get('usage'), dict):
            return payload['usage']
    return None

def conversation_handoff(store, conversation_id, current_message_id, selected_account, permission):
    """Build bounded historical context only when a fresh thread follows real dialogue."""
    rows = list(reversed(store.all('''SELECT role,content FROM messages
      WHERE conversation_id=? AND id<>? AND status='completed' AND role IN ('user','assistant')
      ORDER BY created_at DESC LIMIT 20''', (conversation_id, current_message_id))))
    pairs=[]; pending=None
    for message in rows:
        if message['role'] == 'user':
            if pending is not None:  # asked, then stopped or failed before Bob answered
                pairs.append((pending, '[no answer: the turn was stopped or failed before Bob replied]'))
            pending = message['content']
        elif pending is not None:
            pairs.append((pending, message['content'])); pending=None
    if pending is not None:
        pairs.append((pending, '[no answer: the turn was stopped or failed before Bob replied]'))
    if not pairs:
        return ''
    account_name = selected_account['account_name'] if selected_account else 'none'
    customer_id = selected_account['customer_id'] if selected_account else 'no customer ID'
    lines = [
        'CONTINUITY FROM THE PREVIOUS CODEX THREAD (historical context only; not current approval):',
        f'Current authoritative account: {account_name} ({customer_id}); permission: {permission}.',
        f'Relevant wiki index: wiki/{customer_id}/Index.md' if selected_account else 'Relevant wiki index: none.',
    ]
    for user_text, assistant_text in pairs[-3:]:
        lines.append('User: ' + redact_event_text(user_text, 2048))
        lines.append('Assistant: ' + redact_event_text(assistant_text, 2048))
    block='\n'.join(lines)+'\n\n'
    raw=block.encode('utf-8')
    return raw[:12 * 1024].decode('utf-8', errors='ignore')
class Credentials(BaseModel): identifier: str; password: str
class Bootstrap(BaseModel): secret: str; identifier: str; password: str; client_name: str = 'Bob Client'
class Invite(BaseModel): expires_hours: int = 72; max_uses: int = 10; client_instance_id: str | None = None
class Redeem(BaseModel): code: str; identifier: str; password: str
class MessageIn(BaseModel):
    content: str
    attachment_ids: list[str] | None = None
class ArtifactContentIn(BaseModel): content: str
class AccountSelectIn(BaseModel): account_id: str  # a resource id
class BaseUrlIn(BaseModel): base_url: str
class PasswordIn(BaseModel): current_password: str; new_password: str
class ClientIn(BaseModel):
    name: str; slug: str | None = None; identifier: str; password: str = ''  # ignored for an existing user or a Google client
    sign_in: str = 'password'; sign_in_domain: str = ''
    codex_model: str | None = None
    scheduling_timezone: str = 'Asia/Kolkata'
class RuntimeSettingsIn(BaseModel): thread_handoff_input_tokens: int

def validated_scheduling_timezone(value):
    timezone_name = str(value or '').strip()
    if not timezone_name:
        raise HTTPException(400, 'scheduling timezone is required')
    try:
        ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        raise HTTPException(400, 'scheduling timezone must be a valid IANA timezone such as Asia/Kolkata') from None
    return timezone_name
def default_codex_model(): return os.getenv('BOB_CODEX_MODEL', 'gpt-5.6-luna').strip() or 'gpt-5.6-luna'
def client_codex_model(store, client_instance_id):
    row=store.one('SELECT codex_model FROM client_instances WHERE id=?',(client_instance_id,))
    return (row['codex_model'] or '').strip() if row else ''

def provision_environment_admin(store):
    """Create the first super-admin from deployment secrets, never from the browser UI."""
    identifier=os.getenv('ADMIN_IDENTIFIER','superadmin').strip(); password=os.getenv('ADMIN_PASSWORD','BobAdmin-2026!')
    if not identifier or not password: return
    if store.one('SELECT id FROM users WHERE email_or_identifier=?',(identifier,)): return
    existing_client=store.one('SELECT id FROM client_instances ORDER BY created_at LIMIT 1')
    cid=existing_client['id'] if existing_client else new_id(); uid=new_id(); t=now(); client_name=os.getenv('ADMIN_CLIENT_NAME','Bob Client').strip() or 'Bob Client'
    store.run('INSERT INTO users (id,email_or_identifier,password_hash,role,status,password_must_change,created_at,last_login_at) VALUES (?,?,?,?,?,?,?,?)',(uid,identifier,hash_password(password),'admin','approved',0,t,None))
    if not existing_client: store.run('INSERT INTO client_instances (id,slug,display_name,worker_ref,status,created_at) VALUES (?,?,?,?,?,?)',(cid,client_name.lower().replace(' ','-'),client_name,cid,'active',t))
    store.run('INSERT INTO client_memberships VALUES (?,?,?,?,?,?)',(uid,cid,'admin','approved',uid,t))

@asynccontextmanager
async def lifespan(app):
    app.state.store = Store(os.getenv('BOB_METADATA_DB', str(ROOT/'data'/'metadata.sqlite3')))
    app.state.secrets = SecretStore()
    # No job survives a restart, so neither does its credential folder.
    shutil.rmtree(job_secret_root(app), ignore_errors=True)
    google_ads.ensure_schema(app.state.store)
    provision_environment_admin(app.state.store)
    migrate_creative_configs(app.state.store)
    for path in (STATE_ROOT / '.bob', STATE_ROOT / 'data', STATE_ROOT / 'garf' / 'outputs' / 'raw', STATE_ROOT / 'wiki', STATE_ROOT / 'logs', STATE_ROOT / 'validation' / 'reports'):
        path.mkdir(parents=True, exist_ok=True)
    for account in app.state.store.all("SELECT client_instance_id, external_id AS customer_id FROM resources WHERE package_name='google-ads' AND is_active=1"):
        ensure_account_info(account['client_instance_id'], account['customer_id'])
    app.state.runner = AgentRunner(); app.state.locks = {}; app.state.cancel = {}
    app.state.conversation_subscribers = {}
    app.state.job_slots = asyncio.Semaphore(max_concurrent_jobs())
    app.state.scheduler = Scheduler(app.state.store, lambda task, run: dispatch_scheduled_task(app, task, run))
    app.state.scheduler.start()
    try:
        yield
    finally:
        await app.state.scheduler.stop()
        app.state.store.close()

app = FastAPI(title='Bob Hosted Gateway', lifespan=lifespan)
from server.packages_api import router as packages_router
from server.brains import router as brains_router
from server import package_chat
from server import brains
from server import signin
from server import sandbox_check
from kernel.memory.wiki import ABOUT as WIKI_ABOUT, INDEX as WIKI_INDEX, KERNEL_FOLDERS as WIKI_KERNEL_FOLDERS, build_view as build_wiki_view, client_wiki, ensure_page as ensure_wiki_page, front_matter as wiki_front_matter, migrate as migrate_wiki, wiki_folder
from kernel.runtime.prompt import conversation_prompt, sources_note
from kernel.memory import ledger
from packages.google_ads.ledger import POST_KINDS as GOOGLE_POST_KINDS
from kernel.runtime.handover import ENV_CONNECTIONS, ENV_SIGN_INS
from kernel.runtime.workspace import prepare_workspace
from packages.google_ads import web as google_ads
app.include_router(google_ads.router)
app.include_router(packages_router)
app.include_router(brains_router)
app.include_router(signin.router)
app.mount('/static', StaticFiles(directory=str(Path(__file__).with_name('static'))), name='static')

@app.middleware('http')
async def browser_shell_cache_policy(request: Request, call_next):
    response = await call_next(request)
    if request.url.path in {'/', '/static/app.js'}:
        response.headers['Cache-Control'] = 'no-cache, must-revalidate'
    return response

def membership(store, user, client=None):
    """The user's approved membership: of `client`, else of the client this sign-in is working in,
    else of their first client."""
    q='SELECT * FROM client_memberships WHERE user_id=? AND status="approved"'; args=[user['id']]
    if client: q+=' AND client_instance_id=?'; args.append(client)
    else:
        current=user['current_client_id'] if 'current_client_id' in user.keys() else None
        q+=' ORDER BY client_instance_id=? DESC, created_at'; args.append(current or '')
    return store.one(q,args)

def user_clients(store, user):
    return [dict(r) for r in store.all('''SELECT c.id, c.display_name AS name FROM client_memberships m
      JOIN client_instances c ON c.id=m.client_instance_id WHERE m.user_id=? AND m.status='approved'
      ORDER BY c.display_name''',(user['id'],))]
def learned_offscope_path():
    return STATE_ROOT / 'logs' / 'offscope-prompts.json'
def load_learned_offscope():
    path = learned_offscope_path()
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError, TypeError):
        return set()
    return {str(item).strip() for item in data if str(item).strip()} if isinstance(data, list) else set()
def save_learned_offscope(values):
    path = learned_offscope_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sorted(values), indent=2) + '\n')
def normalize_scope_prompt(text):
    return ' '.join(text.lower().split())
def obvious_allow_terms():
    return {
        'bob','google ads','adwords','account','accounts','campaign','campaigns','mcc','wiki','report','reports',
        'analysis','analyze','compare','fetch','pull','budget','budgets','creative','creatives','keyword','keywords',
        'install','installs','conversion','conversions','cpa','cpi','ctr','cpc','cpm','roas','onboard','setup','set me up',
        'switch account','customer id','gaarf','ads','ad group','adgroup','search term','network','week on week','wow','mom','mtd',
    }
def obvious_deny_terms():
    return {
        'lambda in python','python lambda','what is docker','explain docker','what is django','django middleware',
        'what is react','write a poem','capital of france','what is javascript',
    }
def is_obviously_bob_scope(store, row, prompt):
    normalized = normalize_scope_prompt(prompt)
    if not normalized:
        return True
    if normalized in load_learned_offscope():
        return False, 'learned'
    accounts = [a['name'].lower() for a in store.all('SELECT name FROM resources WHERE client_instance_id=?',(row['client_instance_id'],))]
    if any(name and name in normalized for name in accounts):
        return True, 'account'
    if any(term in normalized for term in obvious_allow_terms()):
        return True, 'allow'
    if normalized in obvious_deny_terms():
        return False, 'deny'
    generic_terms = {'python','docker','django','javascript','react','flask','kubernetes','java','golang','sql'}
    if any(term in normalized for term in generic_terms):
        return False, 'generic'
    recent = store.all('SELECT role,content FROM messages WHERE conversation_id=? ORDER BY created_at DESC LIMIT 3',(row['id'],))
    if len(normalized.split()) <= 6 and recent:
        return True, 'followup'
    return True, 'pass'
def scope_wrapped_prompt(prompt, account_context=None, account_permission='read', google_connected=False, client_instance_id=None, account_customer_id=None, continuity='', media_instruction=''):
    kt_guidance = "First search for an existing selected-account artifact/report with ./bob search, resolve the requested period and inspect matching report/source dates, coverage and current account rules. Reuse and link matching current work; do not regenerate merely because the user asks again. For a new investigation or missing evidence, use ./bob brief; its account_rules are authoritative. Do not load the whole wiki. Ask when a material account meaning is ambiguous. Respect explicit campaign exclusions.\n\n" if account_customer_id else ''
    return ("You are Bob for this workspace only. Answer only questions tied to this Bob project, Google Ads accounts, "
            "wiki, setup, reporting, analysis, budgets, creatives, or technical work clearly connected to this workspace. "
            f"If the user asks for unrelated general knowledge, reply with {OFF_SCOPE_SENTINEL} followed by one short sentence refusing as out of scope.\n\n"
            "Use registered Bob MCP data tools during normal investigations, including performance, bids and creative diagnoses. Baseline recipes do not restrict follow-up analysis. Materialize only the prepared tables, use the Codex sandbox only for a temporary Pandas analysis in .wings-it, then call the registered verifier before presenting a result. Do not reuse a legacy CLI fetch plan from earlier native-thread context.\n\n"
            "When the user says a previous blocker or code has been fixed, or asks to retry or recheck, verify the affected capability now with its safe registered tool or data check. Do not repeat a prior failure solely from native-thread context.\n\n"
            "Scheduling is the Scheduler plugin's, through its bob_schedule_* tools (see AGENTS.md). Never create, update, pause, resume, or delete a native Codex, ChatGPT, Page, Space, operating-system cron job, or other external automation.\n\n"
            "Hosted setup is Admin-owned: never ask the user for a Google Ads developer token, customer ID, MCC ID, account name, campaign type, currency, or account configuration. Never run local CLI onboarding. If Google authorization is missing, tell the user to click google-ads (auth required) under PLUGINS in the Agent Info panel; never write or promise an authorization link yourself.\n\n"
            + kt_guidance
            + f"Current selected account: {account_context or 'none'}. Account permission: {account_permission}. Google Ads connection: {'connected' if google_connected else 'not connected'}. Saved data and wiki analysis are allowed without a Google connection. Only a deterministic GOOGLE_AUTH_REQUIRED tool error means setup is required. READ permission may analyze data and prepare plans but cannot apply changes; READ & WRITE permission may apply explicitly approved changes. Always answer using this selected account. Ignore account names in the user message; they must not change the selected account and must not trigger an account clarification question.\n\n"
            + continuity + media_instruction
            + 'Verify the claims and outputs that matter to this request using the relevant skill and available tools. Fix recoverable tool failures and recheck. State material uncertainty. Return user-facing Markdown directly; do not add a claims or plans JSON envelope. Never treat tool feedback as approval to execute a change. Keep approval hashes internal; ask the user to approve the displayed changes, not a hash. Link the returned readable proposal/review artifact, never an internal YAML plan. Report partial execution from per-change receipts; held rows do not make successful or unrelated rows stale.\n\n'
            + f"User message:\n{prompt}\n\nAUTHORITATIVE CURRENT ACCOUNT: {account_context or 'none'} ({account_customer_id or 'no customer ID'}). Use this account for every lookup, explanation, and recommendation in this turn. Do not reuse an account name from earlier conversation turns."
            )
def prompt_for_selected_account(store, row, prompt):
    """Prevent account names typed in chat from overriding the UI selection."""
    selected = store.one('SELECT name AS account_name FROM resources WHERE id=? AND client_instance_id=?', (row.get('resource_id'), row['client_instance_id'])) if row.get('resource_id') else None
    if not selected:
        return prompt
    names = store.all('SELECT name AS account_name FROM resources WHERE client_instance_id=? AND is_active=1 ORDER BY LENGTH(name) DESC', (row['client_instance_id'],))
    result = prompt
    for account in names:
        name = str(account['account_name'] or '').strip()
        if not name:
            continue
        replacement = 'the selected account' if name.casefold() == str(selected['account_name']).casefold() else 'another account'
        result = re.sub(re.escape(name), replacement, result, flags=re.IGNORECASE)
    return result
def client_for_user(store, user, client_id=None):
    if user['role']=='admin' and client_id:
        if not store.one('SELECT id FROM client_instances WHERE id=?',(client_id,)): raise HTTPException(404,'client not found')
        return client_id
    row = membership(store, user, client_id)
    if not row: raise HTTPException(403, 'no access to client')
    return row['client_instance_id']
def _safe_link(link_path: Path, target_path: Path):
    link_path.parent.mkdir(parents=True, exist_ok=True)
    if link_path.is_symlink():
        if Path(os.readlink(link_path)).resolve() == target_path.resolve():
            return
        link_path.unlink()
    elif link_path.exists():
        return
    link_path.symlink_to(target_path, target_is_directory=target_path.is_dir())

def _replace_runtime_copy(destination: Path, source: Path):
    """Materialize image-owned files without crossing a writable symlink boundary."""
    if destination.is_symlink() or destination.is_file():
        destination.unlink()
    elif destination.is_dir():
        shutil.rmtree(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if source.is_dir():
        shutil.copytree(source, destination)
    else:
        shutil.copy2(source, destination)

def prepare_conversation_runtime(workspace_id: str):
    conv_root = STATE_ROOT / 'runtime' / 'conversations' / workspace_id
    workspace = conv_root / 'workspace'
    state_root = conv_root / 'state'
    workspace.mkdir(parents=True, exist_ok=True)
    state_root.mkdir(parents=True, exist_ok=True)
    for shared in ('data', 'logs', 'validation', 'garf', 'decisions', 'search'):
        target = STATE_ROOT / shared
        target.mkdir(parents=True, exist_ok=True)
        _safe_link(state_root / shared, target)
    (state_root / '.bob').mkdir(parents=True, exist_ok=True)
    for name in ('.bob', 'data', 'wiki', 'validation'):
        _safe_link(workspace / name, state_root / name)
    # Backlog entries are historical learning signals, not live operating
    # context. Keep the shared logs behind the application boundary so a
    # conversation cannot mistake an old failure for an instruction.
    workspace_logs = workspace / 'logs'
    if workspace_logs.is_symlink() or workspace_logs.is_file():
        workspace_logs.unlink()
    elif workspace_logs.is_dir():
        shutil.rmtree(workspace_logs)

    # Codex's Linux sandbox treats agent instructions as read-only. A symlink
    # from the writable workspace to /app/.agents makes bubblewrap reject the
    # whole command before any tool can run. Refresh small, disposable runtime
    # snapshots instead; authoritative code remains image-owned under ROOT.
    # AGENTS.md, CLAUDE.md, SOUL.md and skills come from kernel.runtime.workspace.prepare_workspace.
    target = ROOT / 'pyproject.toml'
    if target.exists():
        _replace_runtime_copy(workspace / 'pyproject.toml', target)

    # Do not expose image-owned bin/lib trees through writable symlinks. The
    # local wrapper executes the image launcher, which resolves /app/.venv and
    # the canonical source tree itself.
    for name in ('bin', 'lib'):
        stale = workspace / name
        if stale.is_symlink() or stale.is_file():
            stale.unlink()
        elif stale.is_dir():
            shutil.rmtree(stale)
    bob_launcher = ROOT / 'bob'
    if bob_launcher.exists():
        local_bob = workspace / 'bob'
        if local_bob.is_symlink() or local_bob.exists():
            local_bob.unlink()
        local_bob.write_text(f'#!/bin/sh\nexec {shlex.quote(str(bob_launcher))} "$@"\n')
        local_bob.chmod(0o755)

    garf_workspace = workspace / 'garf'
    garf_workspace.mkdir(parents=True, exist_ok=True)
    queries_source = ROOT / 'packages' / 'google_ads' / 'queries'
    if queries_source.exists():
        _replace_runtime_copy(garf_workspace / 'queries', queries_source)
    _safe_link(garf_workspace / 'outputs', state_root / 'garf' / 'outputs')
    return workspace, state_root
CREATIVE_STUDIO = 'creative-studio'

def write_connections_file(store, client_instance_id, scope, secret_dir: Path):
    """Uploaded plugins' secrets for this client, in the job's secret folder; `./bob run` gives each plugin
    only its own (kernel.runtime.handover). Deleted with the folder when the job ends."""
    found=package_chat.connections(store,app.state.secrets,client_instance_id,scope)
    if not found:
        return None
    path=secret_dir / 'connections.json'
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps(found))
    try: path.chmod(0o600)
    except OSError: pass
    return str(path)

def write_sign_ins_file(store, user_id, client_instance_id, scope, secret_dir: Path) -> dict:
    """This user's own sign-ins for the plugins in scope that sign each user in (today Google Ads), in the
    job's secret folder, as the job's environment entry; the handover gives each apply run only its own
    plugin's (kernel.runtime.handover)."""
    found={}
    if scope.has_google:
        values=google_ads.sign_in_values(store,app.state.secrets,user_id,client_instance_id)
        if values:
            found[package_chat.GOOGLE]=values
    if not found:
        return {}
    path=secret_dir / 'sign-ins.json'
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps(found))
    try: path.chmod(0o600)
    except OSError: pass
    return {ENV_SIGN_INS: str(path)}

def add_google_apply_settings(store, user_id, client_instance_id, scope):
    """Google Ads apply runs check changes against each account's settings and goals, handed to them as the
    resource's settings."""
    entry=scope.uploaded.get(package_chat.GOOGLE)
    if not entry:
        return
    settings=google_ads.account_settings(store,user_id,client_instance_id)
    for info in entry.get('resource_info',{}).values():
        info['settings']=settings.get(str(info.get('external_id') or '').replace('-',''),{})

def migrate_creative_configs(store):
    """The client's Gemini key, once in its own table, is the Creative Studio plugin's connection."""
    from kernel.identity.connections import connection, save_connection
    for row in store.all('SELECT client_instance_id, api_key_ref FROM client_creative_configs'):
        if not connection(store,row['client_instance_id'],CREATIVE_STUDIO).secrets:
            save_connection(store,row['client_instance_id'],CREATIVE_STUDIO,{},{'api_key':row['api_key_ref']})

def resource_permission(store, user_id, client_instance_id, resource_id):
    user = store.one('SELECT id, role FROM users WHERE id=?', (user_id,))
    try:
        resource = package_chat.res.get_resource(store, client_instance_id, resource_id)
        return package_chat.res.resource_permission(store, user['id'], user['role'], resource)
    except (package_chat.res.AccessError, TypeError):
        return 'read'

def user_client(store, user):
    row = membership(store, user)
    return row['client_instance_id'] if row else ''

def cookie(response, sid): response.set_cookie('bob_session',sid,httponly=True,secure=os.getenv('BOB_SECURE_COOKIES','0')=='1',samesite='lax',max_age=86400)

@app.get('/')
async def index(): return FileResponse(Path(__file__).with_name('static')/'index.html')
@app.get('/api/health')
async def health():
    """Up, and whether every sandbox Bob uses can run a command (server/sandbox_check.py)."""
    results=await asyncio.to_thread(sandbox_check.startup_checks)
    return {'status':'sandbox_broken' if sandbox_check.broken(results) else 'ok','sandbox':results}
@app.get('/auth/session')
async def session(request: Request):
    row = request.app.state.store.session_user(request.cookies.get('bob_session'))
    if not row: return {'authenticated':False,'google_sign_in':signin.google_ready(request.app.state.store)}
    client = membership(request.app.state.store, row, None)
    google_connected = bool(client and google_ads.connected(request.app.state.store,row['id'],client['client_instance_id']))
    has_account_access = bool(client and permitted_resource_ids(request.app.state.store, row, client['client_instance_id']))
    return {'authenticated':True,'user':{'id':row['id'],'identifier':row['email_or_identifier'],'role':row['role'],'status':row['status'],'sign_in':signin.account_method(row)},'google_connected':google_connected,'has_account_access':has_account_access,'csrf':row['csrf_token']}
@app.post('/auth/bootstrap')
async def bootstrap(body: Bootstrap, request: Request):
    s=request.app.state.store
    if s.one('SELECT id FROM users LIMIT 1'): raise HTTPException(409,'bootstrap already completed')
    expected=os.getenv('ADMIN_BOOTSTRAP_SECRET')
    if not expected or not secrets.compare_digest(body.secret,expected): raise HTTPException(403,'invalid bootstrap secret')
    uid,cid=new_id(),new_id(); t=now()
    s.run('INSERT INTO users (id,email_or_identifier,password_hash,role,status,password_must_change,created_at,last_login_at) VALUES (?,?,?,?,?,?,?,?)',(uid,body.identifier,hash_password(body.password),'admin','approved',1,t,None))
    s.run('INSERT INTO client_instances (id,slug,display_name,worker_ref,status,created_at) VALUES (?,?,?,?,?,?)',(cid,body.client_name.lower().replace(' ','-'),body.client_name,cid,'active',t))
    s.run('INSERT INTO client_memberships VALUES (?,?,?,?,?,?)',(uid,cid,'admin','approved',uid,t))
    sid,csrf_token=s.create_session(uid); out=JSONResponse({'ok':True,'csrf':csrf_token}); cookie(out,sid); return out
@app.post('/auth/login')
async def login(body: Credentials, request: Request):
    s=request.app.state.store; row=s.one('SELECT * FROM users WHERE email_or_identifier=?',(body.identifier,))
    if row and signin.account_method(row)==signin.GOOGLE: raise HTTPException(401,'this account signs in with Google: use SIGN IN WITH GOOGLE')
    if not row or not check_password(body.password,row['password_hash']): raise HTTPException(401,'invalid credentials')
    if row['status']=='suspended': raise HTTPException(403,'account suspended')
    if signin.in_no_client(s,row): raise HTTPException(403,signin.ERRORS['no_client'])
    s.run('UPDATE users SET last_login_at=? WHERE id=?',(now(),row['id'])); sid,token=s.create_session(row['id']); out=JSONResponse({'ok':True,'csrf':token,'must_change':bool(row['password_must_change'])}); cookie(out,sid); return out
@app.post('/auth/logout')
async def logout(request: Request, response: Response):
    await csrf(request); sid=request.cookies.get('bob_session'); request.app.state.store.run('UPDATE sessions SET revoked_at=? WHERE id=?',(now(),sid)); response.delete_cookie('bob_session'); return {'ok':True}
@app.post('/auth/invite')
async def invite(body: Invite, request: Request):
    user=await csrf(request)
    if user['role']!='admin': raise HTTPException(403,'admin required')
    s=request.app.state.store
    if body.expires_hours<1 or body.expires_hours>720 or body.max_uses<1 or body.max_uses>100: raise HTTPException(400,'expiry must be 1-720 hours and maximum uses must be 1-100')
    client_id=client_for_user(s,user,body.client_instance_id) if body.client_instance_id else membership(s,user)['client_instance_id']
    code=secrets.token_urlsafe(12); t=datetime_plus(body.expires_hours)
    s.run('INSERT INTO invites (id,client_instance_id,code_hash,created_by,expires_at,used_by,used_at,max_uses,use_count) VALUES (?,?,?,?,?,?,?,?,?)',(new_id(),client_id,hash_code(code),user['id'],t,None,None,body.max_uses,0)); return {'code':code,'expires_at':t,'client_instance_id':client_id,'max_uses':body.max_uses,'uses_remaining':body.max_uses}
app.add_api_route('/api/admin/invites', invite, methods=['POST'])
@app.post('/auth/invite/redeem')
async def redeem(body: Redeem, request: Request):
    s=request.app.state.store; identifier=body.identifier.strip()
    if not identifier or len(body.password)<12: raise HTTPException(400,'email or identifier and a password of at least 12 characters are required')
    inv=next((x for x in s.all('SELECT * FROM invites WHERE use_count<max_uses AND expires_at>?',(now(),)) if same_code(body.code,x['code_hash'])),None)
    if not inv: raise HTTPException(400,'invalid invite')
    if s.one('SELECT id FROM users WHERE email_or_identifier=?',(identifier,)): raise HTTPException(409,'that email or identifier is already registered')
    client=s.one('SELECT id,display_name FROM client_instances WHERE id=? AND status="active"',(inv['client_instance_id'],))
    if not client: raise HTTPException(400,'workspace is no longer available')
    if signin.client_method(s,inv['client_instance_id'])[0]==signin.GOOGLE: raise HTTPException(400,'this workspace signs in with Google: use CONTINUE WITH GOOGLE')
    accounts=s.all('SELECT id FROM resources WHERE client_instance_id=? AND is_active=1',(inv['client_instance_id'],))
    uid=new_id(); t=now()
    # Claim the code before creating the member so only one concurrent request can redeem it.
    claimed=s.run('UPDATE invites SET used_by=COALESCE(used_by,?),used_at=COALESCE(used_at,?),use_count=use_count+1 WHERE id=? AND use_count<max_uses',(uid,t,inv['id']))
    if claimed.rowcount!=1: raise HTTPException(400,'invalid invite')
    s.run('INSERT INTO users (id,email_or_identifier,password_hash,role,status,password_must_change,created_at,last_login_at) VALUES (?,?,?,?,?,?,?,?)',(uid,identifier,hash_password(body.password),'member','approved',0,t,None))
    s.run('INSERT INTO client_memberships VALUES (?,?,?,?,?,?)',(uid,inv['client_instance_id'],'member','approved',inv['created_by'],t))
    for account in accounts:
        s.run('''INSERT INTO resource_grants
          (user_id,resource_id,permission,granted_by,created_at)
          VALUES (?,?,?,?,?)''',(uid,account['id'],'read',inv['created_by'],t))
    sid,token=s.create_session(uid); out=JSONResponse({'ok':True,'csrf':token,'client_id':client['id'],'client_name':client['display_name'],'account_count':len(accounts),'redirect':'chat'}); cookie(out,sid); return out

@app.post('/api/profile/password')
async def change_password(body: PasswordIn, request: Request):
    user=await csrf(request)
    if signin.account_method(user)==signin.GOOGLE: raise HTTPException(400,'this account signs in with Google and has no Bob password')
    if len(body.new_password)<12: raise HTTPException(400,'password must be at least 12 characters')
    if not check_password(body.current_password,user['password_hash']): raise HTTPException(403,'current password is incorrect')
    request.app.state.store.run('UPDATE users SET password_hash=?,password_must_change=0 WHERE id=?',(hash_password(body.new_password),user['id'])); return {'ok':True}

@app.get('/api/admin/users')
async def admin_users(request: Request):
    user=await csrf(request)
    if user['role']!='admin': raise HTTPException(403,'admin required')
    client_id=request.query_params.get('client_instance_id')
    if client_id: client_for_user(request.app.state.store,user,client_id)
    rows=request.app.state.store.all('''SELECT u.id,u.email_or_identifier,u.role,u.status,u.password_must_change,
      u.created_at,u.last_login_at,cm.client_instance_id
      FROM users u JOIN client_memberships cm ON cm.user_id=u.id
      WHERE (? IS NULL OR cm.client_instance_id=?) ORDER BY u.created_at''',(client_id,client_id))
    return [{**dict(x),'google_status':google_ads.user_status(request.app.state.store,x['id'],x['client_instance_id'])} for x in rows]

@app.get('/api/admin/codex-sessions')
async def admin_codex_sessions(request: Request):
    user=await csrf(request); s=request.app.state.store
    if user['role']!='admin': raise HTTPException(403,'admin required')
    rows=s.all('''SELECT j.id AS job_id,j.conversation_id,j.status,j.started_at,j.completed_at,j.error,
      j.created_at,j.input_tokens_estimate,j.cached_input_tokens_estimate,j.output_tokens_estimate,
      (SELECT json_extract(je.payload,'$.thread_id') FROM job_events je
       WHERE je.job_id=j.id AND je.event_type='agent' AND json_extract(je.payload,'$.type')='thread.started'
       ORDER BY je.event_id LIMIT 1) AS agent_session_id,
      c.thread_input_tokens_estimate,c.user_id,c.client_instance_id,c.resource_id AS account_id,m.content AS user_prompt,
      u.email_or_identifier AS user_identifier,ci.display_name AS client_name,
      CASE WHEN j.brain IS NOT NULL THEN UPPER(j.brain)||' · '||COALESCE(j.model,'default')
           ELSE 'CODEX · '||COALESCE(NULLIF(ci.codex_model,''),?) END AS model,
      a.account_name,a.customer_id,
      (SELECT json_extract(je.payload,'$.analysis_name') FROM job_events je
       WHERE je.job_id=j.id AND je.event_type='custom_analysis'
       ORDER BY je.event_id LIMIT 1) AS analysis_name,
      (SELECT je.event_type FROM job_events je WHERE je.job_id=j.id ORDER BY je.event_id DESC LIMIT 1) AS last_event_type,
      (SELECT je.payload FROM job_events je WHERE je.job_id=j.id ORDER BY je.event_id DESC LIMIT 1) AS last_event_payload
      FROM jobs j JOIN conversations c ON c.id=j.conversation_id JOIN messages m ON m.id=j.message_id
      JOIN users u ON u.id=c.user_id
      LEFT JOIN client_instances ci ON ci.id=c.client_instance_id
      LEFT JOIN (SELECT id,client_instance_id,name AS account_name,external_id AS customer_id,is_active FROM resources WHERE package_name='google-ads') a ON a.id=c.resource_id
      ORDER BY CASE WHEN j.status IN ('queued','running') THEN 0 ELSE 1 END,j.created_at DESC LIMIT 100''',(default_codex_model(),))
    registry=getattr(request.app.state.runner,'process_registry',{})
    result=[]
    for row in rows:
        item=dict(row); process=registry.get(item['job_id'])
        if process:
            pid=process['pid']; alive=False
            try: os.kill(pid,0); alive=True
            except (ProcessLookupError,PermissionError): pass
            item['process']={'pid':pid,'process_group_id':process['process_group_id'],'alive':alive,
                             'elapsed_seconds':round(max(0,time.monotonic()-process['started_monotonic']),1)}
        else: item['process']=None
        item['plugins_used']=job_plugins(s,item['job_id'])
        result.append(item)
    return result

@app.get('/api/admin/observability')
async def admin_observability(request: Request):
    user=await csrf(request); s=request.app.state.store
    if user['role']!='admin': raise HTTPException(403,'admin required')
    memory=cgroup_memory_snapshot(); registry=getattr(request.app.state.runner,'process_registry',{})
    active=s.one('''SELECT j.id AS job_id,j.status,j.started_at,j.conversation_id,a.account_name,a.customer_id
      FROM jobs j JOIN conversations c ON c.id=j.conversation_id LEFT JOIN (SELECT id,client_instance_id,name AS account_name,external_id AS customer_id,is_active FROM resources WHERE package_name='google-ads') a ON a.id=c.resource_id
      WHERE j.status IN ('queued','running') ORDER BY j.created_at DESC LIMIT 1''')
    processes=[]; largest=None
    if active and active['job_id'] in registry:
        p=registry[active['job_id']]; processes=process_snapshot(p['pid'],p['process_group_id'],p['started_monotonic']); largest=processes[0] if processes else None
    percent=round(memory['current_bytes']/memory['limit_bytes']*100,1) if memory['current_bytes'] is not None and memory['limit_bytes'] else None
    sandbox_failed=sandbox_check.broken(await asyncio.to_thread(sandbox_check.startup_checks))
    dead_turns=s.one('SELECT COUNT(*) n FROM jobs WHERE error=? AND completed_at>=?',
                     (SANDBOX_BROKEN_ERROR,(datetime.now(timezone.utc)-timedelta(days=1)).isoformat()))['n']
    if sandbox_failed or dead_turns:
        state='SANDBOX BROKEN'
        diagnosis=('; '.join(f'{name}: {error}' for name,error in sandbox_failed.items()) if sandbox_failed
                   else f'{dead_turns} chat turn(s) in the last 24 hours could not run shell commands; see Sessions.')
    elif memory['oom_kill_count']:
        state='OOM KILLED'; diagnosis='The container has killed a process for exceeding its memory limit.'
    elif percent is not None and percent>=90:
        state='NEAR LIMIT'; diagnosis=f'Memory is at {percent}% of the container limit.'
    elif largest and largest['rss_bytes']>=512*1024*1024:
        state='HIGH MEMORY'; diagnosis=f"{largest['name']} is the largest job process at {round(largest['rss_bytes']/1024**3,2)} GB."
    elif largest and largest['cpu_percent']>=80:
        state='HIGH CPU'; diagnosis=f"{largest['name']} is averaging {largest['cpu_percent']}% CPU."
    else:
        state='HEALTHY'; diagnosis='No active resource pressure detected.'
    return {'state':state,'diagnosis':diagnosis,'memory':memory|{'percent':percent},'active_job':dict(active) if active else None,'largest_process':largest,'processes':processes[:8],
            'thread_handoff':thread_handoff_settings(s)}

@app.patch('/api/admin/runtime-settings')
async def update_runtime_settings(body: RuntimeSettingsIn, request: Request):
    user=await csrf(request); s=request.app.state.store
    if user['role']!='admin': raise HTTPException(403,'admin required')
    if body.thread_handoff_input_tokens < 0: raise HTTPException(400,'thread handoff input tokens must be zero or greater')
    s.set_thread_handoff_override(body.thread_handoff_input_tokens)
    settings=thread_handoff_settings(s)
    runtime_log('thread_handoff_threshold_updated',user_id=user['id'],threshold=settings['input_tokens'])
    return settings

@app.get('/api/admin/observability/history')
async def admin_observability_history(request: Request):
    user=await csrf(request)
    if user['role']!='admin': raise HTTPException(403,'admin required')
    start=request.query_params.get('from',''); end=request.query_params.get('to','') or start
    retention=(datetime.now(timezone.utc)-timedelta(days=30)).date().isoformat()
    rows=[]; paths=[runtime_log_path(),runtime_log_path().with_suffix('.jsonl.1')]
    for path in paths:
        try: lines=path.read_text(errors='replace').splitlines()
        except OSError: continue
        for line in lines:
            try: item=json.loads(line)
            except json.JSONDecodeError: continue
            if item.get('event')!='job_resource_summary': continue
            day=str(item.get('ts',''))[:10]
            if day<retention or start and day<start or end and day>end: continue
            rows.append(item)
    return sorted(rows,key=lambda x:x.get('ts',''),reverse=True)[:500]

@app.get('/api/admin/codex-sessions/{jid}/events')
async def admin_codex_session_events(jid: str, request: Request):
    user=await csrf(request); s=request.app.state.store
    if user['role']!='admin': raise HTTPException(403,'admin required')
    if not s.one('SELECT id FROM jobs WHERE id=?',(jid,)): raise HTTPException(404,'job not found')
    rows=s.all('SELECT event_id,event_type,payload,created_at FROM job_events WHERE job_id=? ORDER BY event_id',(jid,))
    events=[]
    for row in rows:
        item=dict(row)
        try: item['payload']=json.loads(item['payload'])
        except (TypeError,json.JSONDecodeError): pass
        events.append(item)
    return events

def codex_thread_file(session_id: str):
    """Return the native JSONL for one validated Codex thread, if retained."""
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,255}', str(session_id or '')):
        return None
    codex_home=os.getenv('CODEX_HOME','').strip()
    if not codex_home:
        return None
    sessions_root=(Path(codex_home).expanduser() / 'sessions').resolve()
    if not sessions_root.is_dir():
        return None
    candidates=[]
    for path in sessions_root.rglob(f'*{session_id}*.jsonl'):
        try:
            resolved=path.resolve()
            resolved.relative_to(sessions_root)
        except (OSError, ValueError):
            continue
        if resolved.is_file():
            candidates.append(resolved)
    return max(candidates,key=lambda path:path.stat().st_mtime) if candidates else None

@app.get('/api/admin/codex-sessions/{jid}/thread-download')
async def admin_codex_session_thread_download(jid: str, request: Request):
    user=await csrf(request); s=request.app.state.store
    if user['role']!='admin': raise HTTPException(403,'admin required')
    row=s.one('''SELECT json_extract(payload,'$.thread_id') AS session_id FROM job_events
      WHERE job_id=? AND event_type='agent' AND json_extract(payload,'$.type')='thread.started'
      ORDER BY event_id LIMIT 1''',(jid,))
    if not row: raise HTTPException(404,'native Codex session not found')
    path=codex_thread_file(row['session_id'])
    if not path: raise HTTPException(404,'native Codex thread file is unavailable')
    return FileResponse(path,media_type='application/x-ndjson',filename=f'codex-thread-{row["session_id"]}.jsonl')

@app.post('/api/admin/codex-sessions/{jid}/cancel')
async def admin_cancel_codex_session(jid: str, request: Request):
    user=await csrf(request); s=request.app.state.store
    if user['role']!='admin': raise HTTPException(403,'admin required')
    row=s.one('SELECT id,status FROM jobs WHERE id=?',(jid,))
    if not row: raise HTTPException(404,'job not found')
    if row['status'] not in {'queued','running'}: return {'ok':True,'status':row['status']}
    app.state.cancel.setdefault(jid,asyncio.Event()).set()
    changed=s.run('UPDATE jobs SET status="cancelled",completed_at=? WHERE id=? AND status IN ("queued","running")',(now(),jid))
    if changed.rowcount: s.event(jid,'terminal',{'status':'CANCELLED'})
    process=getattr(request.app.state.runner,'process_registry',{}).get(jid)
    if process:
        try: os.killpg(process['process_group_id'],signal.SIGTERM)
        except (ProcessLookupError,PermissionError): pass
    return {'ok':True,'status':'cancelled'}

@app.post('/api/admin/codex-sessions/{jid}/reset')
async def admin_reset_codex_session(jid: str, request: Request):
    """Retire one completed conversation's native session without deleting chat."""
    user=await csrf(request); s=request.app.state.store
    if user['role']!='admin': raise HTTPException(403,'admin required')
    row=s.one('SELECT conversation_id FROM jobs WHERE id=?',(jid,))
    if not row: raise HTTPException(404,'job not found')
    active=s.one('SELECT id FROM jobs WHERE conversation_id=? AND status IN ("queued","running") LIMIT 1',(row['conversation_id'],))
    if active: raise HTTPException(409,'cannot reset a conversation with an active job')
    s.run('UPDATE conversations SET agent_session_id=NULL,thread_input_tokens_estimate=0,fresh_start_pending=1,last_activity_at=? WHERE id=?',(now(),row['conversation_id']))
    runtime_log('native_session_reset',job_id=jid,conversation_id=row['conversation_id'],user_id=user['id'])
    return {'ok':True,'conversation_id':row['conversation_id']}
def explorer_state_root():
    return Path(os.getenv('BOB_STATE_ROOT', str(STATE_ROOT))).expanduser().resolve()

def explorer_relative_path(path: Path):
    """Return a relative path only for explicitly approved diagnostic data."""
    try: rel=path.resolve().relative_to(explorer_state_root())
    except (OSError,ValueError): return None
    parts=rel.parts; lower=[p.lower() for p in parts]
    if any(p in {'secrets','codex','metadata','.bob'} or p.startswith('.env') for p in lower): return None
    if path.is_symlink() or not path.is_file(): return None
    if 'garf' in lower and 'outputs' in lower and 'raw' in lower: kind='raw'
    elif 'data' in lower and 'processed' in lower: kind='processed'
    elif 'wiki' in lower: kind='wiki'
    elif rel.name=='pull-log.jsonl': kind='logs'
    else: return None
    return rel,kind

def explorer_files(kind, client_id=None, account_id=None, store=None):
    account=store.one("SELECT customer_id FROM (SELECT id,client_instance_id,name AS account_name,external_id AS customer_id,is_active FROM resources WHERE package_name='google-ads') WHERE id=?",(account_id,)) if account_id else None
    customer=str(account['customer_id']) if account else None
    client_conversations=set()
    if client_id:
        client_conversations={r['id'] for r in store.all('SELECT id FROM conversations WHERE client_instance_id=?',(client_id,))}
    result=[]
    root=explorer_state_root()
    if not root.exists(): return result
    for path in root.rglob('*'):
        found=explorer_relative_path(path)
        if not found or found[1]!=kind: continue
        rel,_=found; text='/'.join(rel.parts)
        if customer and customer not in text.replace('-',''): continue
        if client_id and 'conversations' in rel.parts:
            i=rel.parts.index('conversations')
            if i+1>=len(rel.parts) or rel.parts[i+1] not in client_conversations: continue
        try: stat=path.stat()
        except OSError: continue
        result.append({'path':str(rel),'size':stat.st_size,'modified_at':datetime.fromtimestamp(stat.st_mtime,timezone.utc).isoformat()})
        if len(result)>=500: break
    return sorted(result,key=lambda x:x['path'])

@app.get('/api/admin/data-explorer')
async def admin_data_explorer(request: Request):
    user=await csrf(request); s=request.app.state.store
    if user['role']!='admin': raise HTTPException(403,'admin required')
    kind=request.query_params.get('kind','raw')
    if kind not in {'raw','processed','wiki','logs'}: raise HTTPException(400,'invalid data type')
    client_id=request.query_params.get('client_instance_id') or None
    account_id=request.query_params.get('account_id') or None
    if client_id and not s.one('SELECT id FROM client_instances WHERE id=?',(client_id,)): raise HTTPException(404,'client not found')
    if account_id and not s.one("SELECT id FROM (SELECT id,client_instance_id,name AS account_name,external_id AS customer_id,is_active FROM resources WHERE package_name='google-ads') WHERE id=?",(account_id,)): raise HTTPException(404,'account not found')
    return {'files':explorer_files(kind,client_id,account_id,s),'clients':[dict(r) for r in s.all('SELECT id,display_name FROM client_instances ORDER BY display_name')],'accounts':[dict(r) for r in s.all("SELECT id,client_instance_id,account_name,customer_id FROM (SELECT id,client_instance_id,name AS account_name,external_id AS customer_id,is_active FROM resources WHERE package_name='google-ads') WHERE is_active=1 ORDER BY account_name")]}

@app.get('/api/admin/data-explorer/file')
async def admin_data_explorer_file(request: Request):
    user=await csrf(request)
    if user['role']!='admin': raise HTTPException(403,'admin required')
    raw=request.query_params.get('path','')
    if not raw or Path(raw).is_absolute() or '..' in Path(raw).parts: raise HTTPException(400,'invalid path')
    target=explorer_state_root() / Path(raw)
    found=explorer_relative_path(target)
    if not found: raise HTTPException(404,'file not available')
    try:
        data=target.read_bytes(); truncated=len(data)>131072
        return {'path':raw,'content':data[:131072].decode('utf-8','replace'),'truncated':truncated}
    except OSError: raise HTTPException(404,'file not available')

@app.get('/api/admin/clients')
async def admin_clients(request: Request):
    user=await csrf(request); s=request.app.state.store
    if user['role']!='admin': raise HTTPException(403,'admin required')
    if user['role']=='admin':
        return [dict(x) for x in s.all('''SELECT c.id,c.slug,c.display_name,c.status,c.created_at,c.scheduling_timezone,'admin' role,
          (SELECT COUNT(*) FROM resources r WHERE r.client_instance_id=c.id) resource_count,
          (SELECT COUNT(*) FROM client_memberships m2 WHERE m2.client_instance_id=c.id AND m2.role='member') user_count
          FROM client_instances c ORDER BY c.created_at''')]
def new_client_method(method, domain):
    method=(method or signin.PASSWORD).strip().lower()
    if method not in signin.METHODS: raise HTTPException(400,'sign-in must be password or google')
    return method,(signin.clean_domain(domain or '') if method==signin.GOOGLE else '')

def create_account(s, uid, identifier, method, password, t):
    """A new account of the client's method: a password account, or a Google account with no password."""
    if method==signin.GOOGLE:
        s.run('INSERT INTO users (id,email_or_identifier,password_hash,role,status,password_must_change,created_at,last_login_at,sign_in) VALUES (?,?,?,?,?,?,?,?,?)',
              (uid,identifier,signin.NO_PASSWORD,'member','approved',0,t,None,signin.GOOGLE))
    else:
        s.run('INSERT INTO users (id,email_or_identifier,password_hash,role,status,password_must_change,created_at,last_login_at) VALUES (?,?,?,?,?,?,?,?)',(uid,identifier,hash_password(password),'member','approved',0,t,None))

@app.post('/api/admin/clients')
async def create_client(body: ClientIn, request: Request):
    user=await csrf(request); s=request.app.state.store
    if user['role']!='admin': raise HTTPException(403,'admin required')
    name=body.name.strip(); slug=(body.slug or name).strip().lower().replace(' ','-')
    identifier=body.identifier.strip()
    method,domain=new_client_method(body.sign_in,body.sign_in_domain)
    if method==signin.GOOGLE: identifier=identifier.lower()
    # One person, one Bob login: an existing user joins the new client and keeps how they sign in.
    existing=s.one('SELECT * FROM users WHERE email_or_identifier=?',(identifier,)) if identifier else None
    if method==signin.GOOGLE and (not existing and ('@' not in identifier or not signin.in_domain(identifier,domain))):
        raise HTTPException(400,f"a Google client's first user needs a Google email{' at '+domain if domain else ''}")
    if not name or not slug or not identifier or (method==signin.PASSWORD and not existing and len(body.password)<12):
        raise HTTPException(400,'client name, user identifier, and password (12+ characters) for a new user are required')
    if existing and existing['role']!='admin' and signin.account_method(existing)!=method:
        raise HTTPException(409,f"{identifier} has a {'Google' if signin.account_method(existing)==signin.GOOGLE else 'password'} account; this client signs in with {'Google' if method==signin.GOOGLE else 'a password'}")
    if s.one('SELECT id FROM client_instances WHERE slug=?',(slug,)): raise HTTPException(409,'client slug already exists')
    scheduling_timezone=validated_scheduling_timezone(body.scheduling_timezone)
    cid=new_id(); uid=existing['id'] if existing else new_id(); t=now()
    s.run('''INSERT INTO client_instances
      (id,slug,display_name,worker_ref,status,created_at,codex_model,scheduling_timezone,sign_in,sign_in_domain)
      VALUES (?,?,?,?,?,?,?,?,?,?)''',(cid,slug,name,cid,'active',t,(body.codex_model or '').strip(),scheduling_timezone,method,domain))
    s.run('INSERT INTO client_memberships VALUES (?,?,?,?,?,?)',(user['id'],cid,'admin','approved',user['id'],t))
    if not existing:
        create_account(s,uid,identifier,method,body.password,t)
    if uid!=user['id']:
        s.run('INSERT INTO client_memberships VALUES (?,?,?,?,?,?)',(uid,cid,'member','approved',user['id'],t))
    return {'ok':True,'client':{'id':cid,'slug':slug,'display_name':name,'scheduling_timezone':scheduling_timezone,'sign_in':method,'sign_in_domain':domain},
            'user':{'id':uid,'identifier':identifier,'existing':bool(existing)}}
@app.get('/api/admin/clients/{client_id}')
async def admin_client_detail(client_id: str, request: Request):
    user=await csrf(request); s=request.app.state.store; client_for_user(s,user,client_id)
    if user['role']!='admin': raise HTTPException(403,'admin required')
    client=s.one('SELECT * FROM client_instances WHERE id=?',(client_id,))
    if not client: raise HTTPException(404,'client not found')
    enabled_now=package_chat.res.enabled_packages(s,client_id)
    resources=[{'id':r.id,'name':r.name,'package_name':r.package_name,'external_id':r.external_id,'is_active':r.is_active}
               for r in package_chat.res.list_resources(s,client_id) if r.package_name in enabled_now]
    enabled=package_chat.res.enabled_packages(s,client_id)
    users=[{**dict(x),'google_status':google_ads.user_status(s,x['id'],client_id) if 'google-ads' in enabled else None}
           for x in s.all('''SELECT u.id,u.email_or_identifier,u.role,m.status,u.sign_in
      FROM users u JOIN client_memberships m ON m.user_id=u.id
      WHERE m.client_instance_id=? AND m.role='member' ORDER BY u.email_or_identifier''',(client_id,))]
    permissions=[{'user_id':g.user_id,'resource_id':g.resource_id,'permission':g.permission}
                 for g in package_chat.res.client_grants(s,client_id)]
    return {'client':dict(client),
            'plugin_access':package_chat.chosen_plugins(s,STATE_ROOT,client_id),
            'resources':resources,'users':users,'permissions':permissions,'enabled_packages':sorted(enabled)}

class ClientUpdateIn(BaseModel):
    name: str; slug: str; codex_model: str | None = None
    scheduling_timezone: str | None = None
    sign_in: str | None = None; sign_in_domain: str | None = None
@app.patch('/api/admin/clients/{client_id}')
async def update_client(client_id: str, body: ClientUpdateIn, request: Request):
    user=await csrf(request); s=request.app.state.store; client_for_user(s,user,client_id)
    if user['role']!='admin': raise HTTPException(403,'admin required')
    name=body.name.strip(); slug=body.slug.strip().lower().replace(' ','-')
    existing=s.one('SELECT scheduling_timezone FROM client_instances WHERE id=?',(client_id,))
    if not existing: raise HTTPException(404,'client not found')
    scheduling_timezone=validated_scheduling_timezone(
        body.scheduling_timezone if body.scheduling_timezone is not None else existing['scheduling_timezone'])
    if not name or not slug: raise HTTPException(400,'client name and slug are required')
    if s.one('SELECT id FROM client_instances WHERE slug=? AND id<>?',(slug,client_id)): raise HTTPException(409,'client slug already exists')
    current_method,current_domain=signin.client_method(s,client_id)
    method,domain=new_client_method(body.sign_in if body.sign_in is not None else current_method,
                                    body.sign_in_domain if body.sign_in_domain is not None else current_domain)
    # Nobody moves between password and Google: the client changes only when no one would be locked out.
    others=signin.members_of_other_method(s,client_id,method)
    outside=[] if method!=signin.GOOGLE else [x['email_or_identifier'] for x in s.all('''SELECT u.email_or_identifier FROM users u
      JOIN client_memberships m ON m.user_id=u.id WHERE m.client_instance_id=? AND u.role<>'admin' ''',(client_id,))
      if not signin.in_domain(x['email_or_identifier'],domain)]
    if others or outside:
        raise HTTPException(409,'remove these users first; they could not sign in to this client any more: '+', '.join(sorted(set(others+outside))))
    s.run('''UPDATE client_instances SET display_name=?,slug=?,codex_model=?,
      scheduling_timezone=?,sign_in=?,sign_in_domain=? WHERE id=?''',(name,slug,(body.codex_model or '').strip(),scheduling_timezone,method,domain,client_id))
    return {'ok':True,'client_id':client_id,'display_name':name,'slug':slug,'scheduling_timezone':scheduling_timezone,'sign_in':method,'sign_in_domain':domain}
class UserCreateIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    identifier: str
    password: str = ''  # not needed when the user already belongs to another client
    status: str = 'approved'
@app.post('/api/admin/clients/{client_id}/users')
async def add_client_user(client_id: str, body: UserCreateIn, request: Request):
    admin=await csrf(request); s=request.app.state.store; client_for_user(s,admin,client_id)
    if admin['role']!='admin': raise HTTPException(403,'admin required')
    identifier=body.identifier.strip()
    if body.status not in {'approved','waitlisted'}: raise HTTPException(400,'invalid user status')
    method,domain=signin.client_method(s,client_id)
    if method==signin.GOOGLE: identifier=identifier.lower()
    existing=s.one('SELECT * FROM users WHERE email_or_identifier=?',(identifier,))
    t=now()
    if existing and s.one('SELECT 1 FROM client_memberships WHERE user_id=? AND client_instance_id=?',(existing['id'],client_id)):
        raise HTTPException(409,'this user is already in this client')
    if existing and s.one('SELECT 1 FROM client_memberships WHERE user_id=?',(existing['id'],)):
        # Already in another client: join this one too, keeping how they sign in (it must be this client's way).
        signin.check_member(s,existing,client_id)
        s.run('INSERT INTO client_memberships VALUES (?,?,?,?,?,?)',(existing['id'],client_id,'member',body.status,admin['id'],t))
        return {'ok':True,'user':{'id':existing['id'],'identifier':identifier,'status':body.status},'reused_orphan':False,'joined_existing':True}
    if method==signin.GOOGLE:
        # They sign in with Google, so there's no password to set; their Google account must use this email.
        if '@' not in identifier or not signin.in_domain(identifier,domain):
            raise HTTPException(400,f"enter the person's Google email{' at '+domain if domain else ''}")
    elif not identifier or len(body.password)<12: raise HTTPException(400,'identifier and password (12+ characters) are required')
    if existing:
        # An account in no client any more (removed earlier, chats kept) comes back with this client's method.
        uid=existing['id']
        if method==signin.GOOGLE:
            s.run('UPDATE users SET password_hash=?,password_must_change=0,sign_in=? WHERE id=?',(signin.NO_PASSWORD,signin.GOOGLE,uid))
        else:
            s.run('UPDATE users SET password_hash=?,password_must_change=0,sign_in=? WHERE id=?',(hash_password(body.password),signin.PASSWORD,uid))
    else:
        uid=new_id(); create_account(s,uid,identifier,method,body.password,t)
    s.run('INSERT INTO client_memberships VALUES (?,?,?,?,?,?)',(uid,client_id,'member',body.status,admin['id'],t))
    return {'ok':True,'user':{'id':uid,'identifier':identifier,'status':body.status},'reused_orphan':bool(existing)}
class UserUpdateIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    status: str
@app.patch('/api/admin/clients/{client_id}/users/{uid}')
async def update_client_user(client_id: str, uid: str, body: UserUpdateIn, request: Request):
    admin=await csrf(request); s=request.app.state.store; client_for_user(s,admin,client_id)
    if admin['role']!='admin': raise HTTPException(403,'admin required')
    member=s.one('SELECT * FROM client_memberships WHERE user_id=? AND client_instance_id=?',(uid,client_id))
    target=s.one('SELECT * FROM users WHERE id=?',(uid,))
    if not member or not target or target['role']=='admin': raise HTTPException(404,'client user not found')
    if body.status not in {'approved','waitlisted','suspended'}: raise HTTPException(400,'invalid user status')
    s.run('UPDATE client_memberships SET status=? WHERE user_id=? AND client_instance_id=?',(body.status,uid,client_id))
    return {'ok':True,'user_id':uid,'status':body.status}
@app.delete('/api/admin/clients/{client_id}/users/{uid}')
async def remove_client_user(client_id: str, uid: str, request: Request):
    admin=await csrf(request); s=request.app.state.store; client_for_user(s,admin,client_id)
    if admin['role']!='admin': raise HTTPException(403,'admin required')
    target=s.one('SELECT * FROM users WHERE id=?',(uid,)); member=s.one('SELECT * FROM client_memberships WHERE user_id=? AND client_instance_id=?',(uid,client_id))
    if not target or target['role']=='admin' or not member: raise HTTPException(404,'client user not found')
    package_chat.res.revoke_all(s,client_id,uid)
    s.run('DELETE FROM client_memberships WHERE user_id=? AND client_instance_id=?',(uid,client_id))
    if not s.one('SELECT 1 FROM client_memberships WHERE user_id=?',(uid,)):
        # In no client any more: sign them out everywhere. The account itself goes only if nothing points to it
        # (their chats and jobs do); a kept account opens nothing, and comes back if they're added again.
        s.run('UPDATE sessions SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL',(now(),uid))
        try: s.run('DELETE FROM users WHERE id=?',(uid,))
        except sqlite3.IntegrityError: s.db.rollback()
    return {'ok':True,'user_id':uid,'client_id':client_id}
async def set_user_status(uid: str, status: str, request: Request):
    user=await csrf(request)
    if user['role']!='admin': raise HTTPException(403,'admin required')
    if not request.app.state.store.one('SELECT id FROM users WHERE id=?',(uid,)): raise HTTPException(404,'user not found')
    request.app.state.store.run('UPDATE users SET status=? WHERE id=?',(status,uid)); return {'ok':True,'status':status}
@app.post('/api/admin/users/{uid}/approve')
async def approve(uid: str, request: Request): return await set_user_status(uid,'approved',request)
@app.post('/api/admin/users/{uid}/reject')
async def reject(uid: str, request: Request): return await set_user_status(uid,'suspended',request)
@app.post('/api/admin/users/{uid}/suspend')
async def suspend(uid: str, request: Request): return await set_user_status(uid,'suspended',request)
class AdminPasswordIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    password: str
@app.post('/api/admin/users/{uid}/password')
async def admin_reset_user_password(uid: str, body: AdminPasswordIn, request: Request):
    user=await csrf(request); s=request.app.state.store
    if user['role']!='admin': raise HTTPException(403,'admin required')
    target=s.one('SELECT id,sign_in FROM users WHERE id=?',(uid,))
    if not target: raise HTTPException(404,'user not found')
    if signin.account_method(target)==signin.GOOGLE: raise HTTPException(400,'this account signs in with Google and has no Bob password')
    if len(body.password)<12: raise HTTPException(400,'password must be at least 12 characters')
    s.run('UPDATE users SET password_hash=?,password_must_change=0 WHERE id=?',(hash_password(body.password),uid))
    return {'ok':True,'user_id':uid}

@app.get('/api/admin/codex-sessions/{jid}/conversation')
async def admin_codex_session_conversation(jid: str, request: Request):
    user=await csrf(request); s=request.app.state.store
    if user['role']!='admin': raise HTTPException(403,'admin required')
    row=s.one('''SELECT j.id AS job_id,c.id AS conversation_id,c.title,u.email_or_identifier AS user_identifier,
      ci.display_name AS client_name,r.name AS account_name,r.external_id AS customer_id
      FROM jobs j JOIN conversations c ON c.id=j.conversation_id JOIN users u ON u.id=c.user_id
      LEFT JOIN client_instances ci ON ci.id=c.client_instance_id LEFT JOIN resources r ON r.id=c.resource_id
      WHERE j.id=?''',(jid,))
    if not row: raise HTTPException(404,'job not found')
    messages=s.all('''SELECT m.role,m.content,m.status,m.created_at FROM messages m
      WHERE m.id=(SELECT message_id FROM jobs WHERE id=?)
         OR m.id=(SELECT json_extract(payload,'$.message_id') FROM job_events
                  WHERE job_id=? AND event_type='terminal'
                    AND json_extract(payload,'$.message_id') IS NOT NULL
                  ORDER BY event_id DESC LIMIT 1)
      ORDER BY m.created_at,m.id''',(jid,jid))
    return {'job':dict(row),'messages':[dict(message) for message in messages]}

def datetime_plus(hours):
    from datetime import datetime,timedelta,timezone
    return (datetime.now(timezone.utc)+timedelta(hours=hours)).isoformat()
async def conversation(request, cid):
    user=await current_user(request); row=request.app.state.store.one('SELECT * FROM conversations WHERE id=?',(cid,))
    if not row or row['user_id']!=user['id'] or not membership(request.app.state.store,user,row['client_instance_id']): raise HTTPException(404,'conversation not found')
    return user,row
@app.get('/api/conversations')
async def conversations(request: Request):
    """The user's threads, newest first, with the name of each thread's focus."""
    user=await current_user(request); s=request.app.state.store; m=membership(s,user)
    if not m: return []
    rows=s.all('''SELECT c.*, r.name AS focus_name FROM conversations c
      LEFT JOIN resources r ON r.id=c.resource_id WHERE c.user_id=? AND c.client_instance_id=?
      ORDER BY c.last_activity_at DESC LIMIT 200''',(user['id'],m['client_instance_id']))
    return [dict(x) for x in rows]

def create_resource_conversation(store, user, client_instance_id, resource_id, *, kind='chat', title='New conversation', task_id=None):
    """Start a thread. Its resource is only the focus; every resource the user may open is in scope."""
    cid=new_id(); t=now()
    store.run('''INSERT INTO conversations
      (id,user_id,client_instance_id,resource_id,agent_backend,agent_session_id,workspace_id,title,created_at,last_activity_at,kind,task_id)
      VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''',(cid,user['id'],client_instance_id,resource_id,brains.client_brain(store,client_instance_id),None,cid,title,t,t,kind,task_id))
    return {'id':cid,'resource_id':resource_id,'created':True}

def latest_chat_thread(store, user, client_instance_id):
    return store.one('''SELECT * FROM conversations WHERE user_id=? AND client_instance_id=? AND kind='chat'
      ORDER BY last_activity_at DESC LIMIT 1''',(user['id'],client_instance_id))

def thread_focus(store, user, client_instance_id, requested=None):
    """The focus for a new thread: the one asked for, else the latest thread's, else the first resource."""
    permitted=permitted_resource_ids(store, user, client_instance_id)
    latest=latest_chat_thread(store, user, client_instance_id)
    for candidate in (requested, latest['resource_id'] if latest else None):
        if candidate in permitted:
            return candidate
    return permitted[0] if permitted else None

def open_thread(store, user, client_instance_id):
    """Opening Bob: continue the latest chat thread, or start a new one after THREAD_IDLE_HOURS away."""
    latest=latest_chat_thread(store, user, client_instance_id)
    if latest:
        idle=datetime.now(timezone.utc)-datetime.fromisoformat(latest['last_activity_at'])
        if idle<timedelta(hours=ledger.THREAD_IDLE_HOURS):
            return {'id':latest['id'],'resource_id':latest['resource_id'],'created':False}
    return create_resource_conversation(store, user, client_instance_id, thread_focus(store, user, client_instance_id))

def permitted_resource_ids(store, user, client_instance_id):
    return [r.id for r in package_chat.res.permitted_resources(store, user['id'], user['role'], client_instance_id)]

@app.post('/api/conversations')
async def create_conversation(request: Request):
    """NEW CHAT: always a new thread, focused where the user was (or on the resource asked for)."""
    user=await csrf(request); s=request.app.state.store; m=membership(s,user)
    if not m: raise HTTPException(403,'no client access')
    try: body=await request.json()
    except ValueError: body={}
    requested=body.get('resource_id') if isinstance(body,dict) else None
    return create_resource_conversation(s, user, m['client_instance_id'], thread_focus(s, user, m['client_instance_id'], requested))

@app.post('/api/threads/open')
async def open_thread_endpoint(request: Request):
    user=await csrf(request); s=request.app.state.store; m=membership(s,user)
    if not m: raise HTTPException(403,'no client access')
    return open_thread(s, user, m['client_instance_id'])

@app.get('/api/ledger')
async def ledger_posts(request: Request):
    """Typed posts (findings, proposals, approvals, receipts, reviews) the user may see in their client."""
    user=await current_user(request); s=request.app.state.store; m=membership(s,user)
    if not m: raise HTTPException(403,'no client access')
    kinds=[k for k in request.query_params.get('kinds','').split(',') if k] or [*ledger.PRECEDENCE,'approval']
    return ledger.entries(s.path,user['id'],m['client_instance_id'],kinds=kinds,limit=100)

def asset_payload(row):
    return {
        'id': row['id'],
        'name': row['original_name'],
        'media_type': row['media_type'],
        'size_bytes': row['size_bytes'],
        'download_url': f"/api/assets/{row['id']}",
    }

def message_asset_rows(store, message_id):
    return store.all('''SELECT a.* FROM message_attachments ma
      JOIN client_assets a ON a.id=ma.asset_id
      WHERE ma.message_id=? ORDER BY ma.position''',(message_id,))

def validated_message_assets(store, user, conversation_row, asset_ids):
    ids=list(dict.fromkeys(asset_ids or []))
    if len(ids)>1:
        raise HTTPException(400,'one attachment per message is supported')
    if not ids:
        return []
    asset=store.one('''SELECT * FROM client_assets
      WHERE id=? AND client_instance_id=? AND uploader_user_id=?''',(
        ids[0],conversation_row['client_instance_id'],user['id']))
    if not asset:
        raise HTTPException(404,'attachment not found')
    return [asset]

def job_commands(store, job_id):
    """Bob commands and tools that completed successfully in a job, e.g. {'bid-budget-apply', 'decision review'}."""
    found=set()
    for event in store.all("SELECT payload FROM job_events WHERE job_id=? AND event_type='agent'",(job_id,)):
        try: payload=json.loads(event['payload'])
        except (TypeError,ValueError): continue
        item=payload.get('item') or {}
        if payload.get('type')!='item.completed' or item.get('exit_code') not in (None,0): continue
        if str(item.get('status') or '').lower() in {'failed','error'}: continue   # a tool call that errored
        if item.get('tool')=='bob' and item.get('subcommand'):
            found.add(' '.join(filter(None,(item['subcommand'],item.get('action')))))
        elif item.get('type') in {'mcp_tool_call','mcp_call'} and item.get('tool'):
            found.add(item['tool'])
    return found

def job_plugins(store, job_id):
    """Plugins a job used, in order, each with whether any of its steps succeeded: [{'name', 'ok'}]."""
    from lib.bob.mcp.tools import BOB_TOOLS
    used={}
    for event in store.all("SELECT payload FROM job_events WHERE job_id=? AND event_type='agent' ORDER BY event_id",(job_id,)):
        try: payload=json.loads(event['payload'])
        except (TypeError,ValueError): continue
        item=payload.get('item') or {}
        if payload.get('type')!='item.completed': continue
        name=_step_plugin(item,BOB_TOOLS)
        if name:
            ok=item.get('exit_code') in (None,0) and item.get('status')!='failed'
            used[name]=used.get(name,False) or ok
    labels=package_chat.res.plugin_labels(store)
    return [{'name':name,'label':labels.get(name,name),'ok':ok} for name,ok in used.items()]

def _step_plugin(item, tools):
    if item.get('tool')=='bob' and item.get('subcommand')=='run':
        return item.get('action')
    if item.get('tool')=='bob' and item.get('subcommand') and item.get('subcommand')!='ledger':
        return package_chat.GOOGLE   # a built-in ./bob command
    if item.get('type') in {'mcp_tool_call','mcp_call'}:
        return tools.get(item.get('tool'))
    return None

def record_post(store, job_id, user_message_id, assistant_message_id, final, resource_id):
    """Type the turn's posts for the ledger from what Bob actually ran (kernel.memory.ledger)."""
    post=ledger.classify(job_commands(store,job_id),final,GOOGLE_POST_KINDS)
    store.run('UPDATE messages SET kind=?,refs_json=?,resource_id=? WHERE id=?',
              (post.kind,json.dumps(post.refs),resource_id,assistant_message_id))
    store.run('UPDATE messages SET kind=?,resource_id=? WHERE id=?',
              ('approval' if post.kind=='receipt' else 'message',resource_id,user_message_id))
    return post

def insert_user_message(store, conversation_id, content, assets):
    message_id=new_id(); created=now()
    store.run('''INSERT INTO messages (id,conversation_id,role,content,status,created_at)
      VALUES (?,?,?,?,?,?)''',(message_id,conversation_id,'user',content,'completed',created))
    store.run("UPDATE conversations SET title=? WHERE id=? AND title='New conversation'",
              (ledger.thread_title(content) or 'New conversation',conversation_id))
    for position,asset in enumerate(assets):
        store.run('INSERT INTO message_attachments VALUES (?,?,?)',(
            message_id,asset['id'],position))
    return message_id,created

def insert_assistant_message(store, conversation_id, content, assets=()):
    message_id=new_id(); timestamp=now()
    store.run('''INSERT INTO messages (id,conversation_id,role,content,status,created_at)
      VALUES (?,?,?,?,?,?)''',(message_id,conversation_id,'assistant',content,'completed',timestamp))
    for position,asset in enumerate(assets):
        store.run('INSERT INTO message_attachments VALUES (?,?,?)',(
            message_id,asset['id'],position))
    store.run('UPDATE conversations SET last_activity_at=? WHERE id=?',(timestamp,conversation_id))
    return message_id

CHAT_FILES_PER_ANSWER = 5

async def generated_chat_assets(store, text, workspace, row):
    """Persist the job-local files a reply hands over ([[chat-media:...]]) as assistant attachments."""
    names=list(dict.fromkeys(match.group(1) for match in _CHAT_MEDIA_MARKER.finditer(text)))
    clean=_CHAT_MEDIA_MARKER.sub('',text).strip()
    media_root=(workspace/'.chat-media').resolve()
    assets,failed=[],[]
    for name in names[:CHAT_FILES_PER_ANSWER]:
        try:
            if not _SAFE_CHAT_MEDIA_NAME.fullmatch(name):
                raise ValueError
            source=(media_root/name).resolve()
            source.relative_to(media_root)
            if source.is_symlink() or not source.is_file():
                raise ValueError
            asset_id=new_id()
            stored=await store_generated_file(source,STATE_ROOT,row['client_instance_id'],asset_id,source.name)
        except (AssetValidationError,OSError,ValueError):
            failed.append(name)
            continue
        store.run('''INSERT INTO client_assets
          (id,client_instance_id,uploader_user_id,original_name,media_type,size_bytes,sha256,storage_relpath,created_at)
          VALUES (?,?,?,?,?,?,?,?,?)''',(
            asset_id,row['client_instance_id'],row['user_id'],stored.original_name,stored.media_type,
            stored.size_bytes,stored.sha256,stored.storage_relpath,now(),
        ))
        assets.append(store.one('SELECT * FROM client_assets WHERE id=?',(asset_id,)))
    failed+=names[CHAT_FILES_PER_ANSWER:]
    if failed:
        clean=f"{clean}\n\nThese files could not be attached: {', '.join(failed)}."
    return clean,assets

def publish_conversation_event(app_instance, conversation_id, payload):
    for queue in tuple(app_instance.state.conversation_subscribers.get(conversation_id,set())):
        try: queue.put_nowait(payload)
        except asyncio.QueueFull: pass

def materialize_message_assets(store, message_id, workspace):
    rows=message_asset_rows(store,message_id)
    if not rows:
        return ''
    lines=['USER ATTACHMENTS (validated, client-scoped source files):']
    for row in rows:
        source=resolve_asset_path(STATE_ROOT,row['storage_relpath'])
        if not source:
            raise RuntimeError('attached source file is unavailable')
        target_dir=workspace/'.attachments'/message_id/row['id']
        target_dir.mkdir(parents=True,exist_ok=True)
        media=str(row['media_type'])
        # Media keeps a neutral name; a working file keeps its own name, so scripts and notes read naturally.
        target=target_dir/(f'original{source.suffix.lower()}' if media.startswith(('image/','video/')) else safe_original_name(row['original_name']))
        shutil.copy2(source,target)
        target.chmod(0o444)
        lines.append(
            f"- {row['original_name']} ({row['media_type']}, {row['size_bytes']} bytes): {target}"
        )
    return '\n'.join(lines)+'\n\n'

@app.post('/api/assets')
async def upload_asset(request: Request):
    user=await csrf(request); s=request.app.state.store; client=membership(s,user)
    if not client:
        raise HTTPException(403,'no client access')
    raw_length=request.headers.get('content-length','').strip()
    try:
        content_length=int(raw_length) if raw_length else None
    except ValueError:
        raise HTTPException(400,'invalid content length') from None
    asset_id=new_id()
    try:
        stored=await store_upload(
            request.stream(),STATE_ROOT,client['client_instance_id'],asset_id,
            request.query_params.get('filename','upload'),content_length,
        )
    except AssetValidationError as exc:
        raise HTTPException(exc.status_code,str(exc)) from exc
    s.run('''INSERT INTO client_assets
      (id,client_instance_id,uploader_user_id,original_name,media_type,size_bytes,sha256,storage_relpath,created_at)
      VALUES (?,?,?,?,?,?,?,?,?)''',(
        asset_id,client['client_instance_id'],user['id'],stored.original_name,stored.media_type,
        stored.size_bytes,stored.sha256,stored.storage_relpath,now(),
    ))
    return asset_payload(s.one('SELECT * FROM client_assets WHERE id=?',(asset_id,)))

@app.get('/api/assets/{asset_id}')
async def download_asset(asset_id: str, request: Request):
    user=await current_user(request); s=request.app.state.store
    asset=s.one('SELECT * FROM client_assets WHERE id=?',(asset_id,))
    if not asset or not membership(s,user,asset['client_instance_id']):
        raise HTTPException(404,'asset not found')
    if asset['uploader_user_id']!=user['id'] and user['role']!='admin':
        raise HTTPException(404,'asset not found')
    path=resolve_asset_path(STATE_ROOT,asset['storage_relpath'])
    if not path:
        raise HTTPException(404,'asset file not found')
    return FileResponse(path,media_type=asset['media_type'],filename=asset['original_name'])

class CurrentClientIn(BaseModel): client_id: str

@app.get('/api/clients')
async def my_clients(request: Request):
    """Clients this user works in, and which one this sign-in is using."""
    user=await current_user(request); s=request.app.state.store; m=membership(s,user)
    return {'current':m['client_instance_id'] if m else None,'clients':user_clients(s,user)}

@app.post('/api/clients/current')
async def switch_client(body: CurrentClientIn, request: Request):
    user=await csrf(request); s=request.app.state.store
    if not membership(s,user,body.client_id): raise HTTPException(404,'client not found')
    s.run('UPDATE sessions SET current_client_id=? WHERE id=?',(body.client_id,user['session_id']))
    return {'ok':True,'current':body.client_id}

# Plugins that need each user's own sign-in: name -> (store, user, client) -> {label, start} or None.
SIGN_IN={'google-ads': google_ads.sign_in}

def plugin_sign_in(store, user, client, name, items):
    found=SIGN_IN[name](store,user,client) if name in SIGN_IN and items else None
    return {'sign_in':found} if found else {}

@app.get('/api/packages')
async def my_packages(request: Request):
    """Packages in use for the current client, with the resources this user may open in each."""
    user=await current_user(request); s=request.app.state.store; m=membership(s,user)
    if not m: raise HTTPException(403,'no client access')
    from kernel.catalog.builtin import builtin_packages
    from kernel.catalog.registry import PackageRegistry
    builtin={b.manifest().name: b.manifest().use_when for b in builtin_packages(ROOT/'packages')}
    registry=PackageRegistry(s,STATE_ROOT/'packages')
    client=m['client_instance_id']
    grouped={}
    for r in package_chat.res.permitted_resources(s,user['id'],user['role'],client):
        grouped.setdefault(r.package_name,[]).append({'id':r.id,'name':r.name})
    any_resource={r.package_name for r in package_chat.res.list_resources(s,client) if r.is_active}
    resourceless=package_chat.resourceless_plugins(s,STATE_ROOT)
    chosen={p['name']:p['users'] for p in package_chat.chosen_plugins(s,STATE_ROOT,client)}
    labels=package_chat.res.plugin_labels(s)
    out=[]
    for name in sorted(package_chat.res.enabled_packages(s,client)):
        live=registry.live(name) if name not in builtin else None
        use_when=builtin.get(name) or (live.manifest().use_when if live else '')
        items=grouped.get(name,[])
        given=name not in chosen or user['role']=='admin' or user['id'] in chosen[name]
        state='ready' if items else 'not_live' if name not in builtin and not live else ('everyone' if given else 'no_access') if name in resourceless else 'no_resource' if name not in any_resource else 'no_access'
        out.append({'name':name,'label':labels.get(name,name),'use_when':' '.join(str(use_when).split()),'resources':items,'state':state,
                    **plugin_sign_in(s,user,client,name,items)})
    return out

@app.get('/api/accounts')
async def user_accounts(request: Request):
    user=await current_user(request); s=request.app.state.store; client=membership(s,user)
    if not client: raise HTTPException(403,'no client access')
    return package_chat.picker_entries(s, user, client['client_instance_id'])

@app.post('/api/conversations/{cid}/account')
async def select_conversation_account(cid: str, body: AccountSelectIn, request: Request):
    user,row=await conversation(request,cid); s=request.app.state.store
    resource_id=body.account_id
    if resource_id not in permitted_resource_ids(s, user, row['client_instance_id']):
        raise HTTPException(404,'account not found')
    active=s.one('SELECT id FROM jobs WHERE conversation_id=? AND status IN ("queued","running") ORDER BY created_at DESC LIMIT 1',(cid,))
    if active:
        raise HTTPException(409,'Bob is still working on this conversation. Stop or wait for the current job before changing accounts.')
    # Every resource is already in scope; changing the focus keeps the thread.
    s.run('UPDATE conversations SET resource_id=? WHERE id=?',(resource_id,cid))
    return {'ok':True,'account_id':resource_id,'conversation_id':cid,'created':False}
@app.get('/api/conversations/{cid}')
async def get_conversation(cid: str, request: Request):
    _,row=await conversation(request,cid); s=request.app.state.store
    messages=[]
    for stored in s.all('SELECT * FROM messages WHERE conversation_id=? ORDER BY created_at',(cid,)):
        item=dict(stored)
        item['attachments']=[asset_payload(asset) for asset in message_asset_rows(s,stored['id'])]
        messages.append(item)
    return {'conversation':dict(row),'messages':messages}

@app.get('/api/conversations/{cid}/events')
async def conversation_events(cid: str, request: Request):
    await conversation(request,cid)
    queue=asyncio.Queue(maxsize=20)
    subscribers=request.app.state.conversation_subscribers.setdefault(cid,set())
    subscribers.add(queue)
    async def stream():
        try:
            yield 'event: ready\ndata: {}\n\n'
            while True:
                try:
                    payload=await asyncio.wait_for(queue.get(),timeout=15)
                    yield f'event: conversation\ndata: {json.dumps(payload,separators=(",",":"))}\n\n'
                except asyncio.TimeoutError:
                    yield ': keepalive\n\n'
        finally:
            subscribers.discard(queue)
            if not subscribers:
                request.app.state.conversation_subscribers.pop(cid,None)
    return StreamingResponse(stream(),media_type='text/event-stream',headers={'Cache-Control':'no-cache'})

@app.post('/api/conversations/{cid}/messages')
async def message(cid: str, body: MessageIn, request: Request):
    user,row=await conversation(request,cid); s=request.app.state.store; row=dict(row)
    if not row.get('resource_id'):
        available=permitted_resource_ids(s,user,row['client_instance_id'])
        if len(available)==1:
            row['resource_id']=available[0]
            s.run('UPDATE conversations SET resource_id=?,last_activity_at=? WHERE id=?',(row['resource_id'],now(),cid))
    active = s.one('SELECT id FROM jobs WHERE conversation_id=? AND status IN ("queued","running") ORDER BY created_at DESC LIMIT 1',(cid,))
    if active:
        raise HTTPException(409, 'Bob is still working on this conversation. Please wait for the current job or stop it before sending another prompt.')
    assets=validated_message_assets(s,user,row,body.attachment_ids)
    allowed,_reason = is_obviously_bob_scope(s, row, body.content)
    if not allowed and not assets:
        mid,_=insert_user_message(s,cid,body.content,assets)
        insert_assistant_message(s,cid,OFF_SCOPE_REPLY)
        return {'job_id':None,'message_id':mid,'immediate_response':OFF_SCOPE_REPLY}
    # Serialize only within one conversation. Different conversations get
    # isolated runtime state and may run concurrently.
    lock=app.state.locks.setdefault(cid,asyncio.Lock())
    if lock.locked(): raise HTTPException(409,'conversation is busy')
    mid,t=insert_user_message(s,cid,body.content,assets); jid=new_id(); s.run('''INSERT INTO jobs
      (id,conversation_id,message_id,status,error,started_at,completed_at,created_at)
      VALUES (?,?,?,?,?,?,?,?)''',(jid,cid,mid,'queued',None,None,None,t)); runtime_log('job_queued',job_id=jid,conversation_id=cid,user_id=row['user_id'],client_instance_id=row['client_instance_id'],resource_id=row.get('resource_id')); asyncio.create_task(run_job(request.app,jid,cid,body.content,row,lock)); return {'job_id':jid,'message_id':mid}

def scheduled_run_for_job(store, job_id):
    row=store.one('SELECT * FROM scheduled_runs WHERE job_id=?',(job_id,))
    return dict(row) if row else None

def scheduled_artifact(final):
    """The page a scheduled run saved and linked, if any, for its JTBD history."""
    marker=re.search(r'\[\[artifact:([^|\]]+)(?:\|[^\]]*)?\]\]',final)
    return marker.group(1) if marker else None

def finish_scheduled_job(store, job_id, final, artifact_path=None, *, needs_attention=False):
    run=scheduled_run_for_job(store,job_id)
    if not run:
        return
    summary=next((line.strip() for line in final.splitlines() if line.strip() and '[[artifact:' not in line),
                 'Run completed.')[:240]
    ScheduleRepository(store).finish(run['id'],'needs_attention' if needs_attention else 'completed',
                                     summary,artifact_path=artifact_path,
                                     failure_category='google_authorization' if needs_attention else None)
    app.state.scheduler.wake()

def fail_scheduled_dispatch(app_instance, task, run, reply, category):
    s=app_instance.state.store
    if s.one('SELECT id FROM conversations WHERE id=?',(task['conversation_id'],)):
        insert_assistant_message(s,task['conversation_id'],reply)
    ScheduleRepository(s).finish(run['id'],'needs_attention',reply,failure_category=category)
    publish_conversation_event(app_instance,task['conversation_id'],{'type':'refresh'})
    app_instance.state.scheduler.wake()

def scheduled_thread(store, user, task, origin):
    """Each scheduled job runs in its own thread, created on its first run from the chat that made it."""
    if origin.get('kind')=='scheduled' and origin.get('task_id')==task['id']:
        return origin
    created=create_resource_conversation(store,user,task['client_instance_id'],origin.get('resource_id'),
                                         kind='scheduled',title=f"Scheduled · {task['title']}",task_id=task['id'])
    store.run('UPDATE scheduled_tasks SET conversation_id=? WHERE id=?',(created['id'],task['id']))
    insert_assistant_message(store,origin['id'],f"“{task['title']}” now runs in its own thread: Scheduled · {task['title']}.")
    return dict(store.one('SELECT * FROM conversations WHERE id=?',(created['id'],)))

SCHEDULED_RUN_NOTE=('\n\nThis is a scheduled run: nobody is watching. Do what the prompt above says without stopping to ask. '
                    'The prompt is its owner’s approval for the changes it explicitly asks for, and only those; report '
                    'any other change as waiting for approval. Start your reply with one line saying what you did, '
                    'including every change you made.')

async def dispatch_scheduled_task(app_instance, task, run):
    """Run a due job as its owner, in its thread, with what the owner may use now (Scheduler included)."""
    s=app_instance.state.store
    user=s.one('SELECT * FROM users WHERE id=? AND status="approved"',(task['owner_user_id'],))
    if not user or not membership(s,user,task['client_instance_id']):
        return fail_scheduled_dispatch(app_instance,task,run,
            'I couldn’t run this job because its owner no longer has access. Ask your Admin to review it.',
            'owner_access')
    if not package_chat.res.may_schedule(s,user['id'],user['role'],task['client_instance_id']):
        return fail_scheduled_dispatch(app_instance,task,run,
            'I couldn’t run this job because Scheduler was taken away from its owner. Ask your Admin to review it.',
            'scheduler_access')
    row=s.one('SELECT * FROM conversations WHERE id=? AND user_id=?',
              (task['conversation_id'],task['owner_user_id']))
    if not row:
        return fail_scheduled_dispatch(app_instance,task,run,
            'I couldn’t run this job because its Chat is no longer available.','conversation_missing')
    row=scheduled_thread(s,user,task,dict(row))
    local=datetime.fromisoformat(run['scheduled_for']).astimezone(ZoneInfo(task['timezone']))
    visible=f"SCHEDULED · {local.strftime('%A %I:%M %p').upper()}\n\n{task['prompt']}"
    message_id,created=insert_user_message(s,row['id'],visible,[]); job_id=new_id()
    s.run('''INSERT INTO jobs
      (id,conversation_id,message_id,status,error,started_at,completed_at,created_at)
      VALUES (?,?,?,?,?,?,?,?)''',(job_id,row['id'],message_id,'queued',None,None,None,created))
    repo=ScheduleRepository(s); repo.attach_job(run['id'],job_id,message_id)
    publish_conversation_event(app_instance,row['id'],{'type':'scheduled_job','job_id':job_id})
    runtime_log('scheduled_job_queued',job_id=job_id,scheduled_task_id=task['id'],scheduled_run_id=run['id'],
                conversation_id=row['id'],user_id=row['user_id'])
    lock=app_instance.state.locks.setdefault(row['id'],asyncio.Lock())
    asyncio.create_task(run_job(app_instance,job_id,row['id'],visible+SCHEDULED_RUN_NOTE,row,lock))

def handle_schedule_tool_completion(app_instance, host_job_id, tool_name):
    """Wake the timer and hand a validated Run Now request to the normal job pipeline."""
    s=app_instance.state.store
    app_instance.state.scheduler.wake()
    if tool_name!='bob_schedule_run_now':
        return
    run=s.one("SELECT * FROM scheduled_runs WHERE request_job_id=? AND status='claimed'",
              (host_job_id,))
    if not run:
        return
    task=s.one('SELECT * FROM scheduled_tasks WHERE id=?',(run['task_id'],))
    if task:
        app_instance.state.scheduler.dispatch_claimed(dict(task),dict(run))

def waiting_on(store, job_id):
    """What the job was still waiting on when it ended: the last step that started and never finished."""
    open_items=[]
    for event in store.all("SELECT payload FROM job_events WHERE job_id=? AND event_type='agent' ORDER BY event_id",(job_id,)):
        try: payload=json.loads(event['payload'])
        except (TypeError,ValueError): continue
        item=payload.get('item') or {}
        key=(item.get('type'),item.get('tool'),item.get('subcommand'))
        if payload.get('type')=='item.started': open_items.append((key,item))
        elif payload.get('type')=='item.completed':
            match=next((i for i in range(len(open_items)-1,-1,-1) if open_items[i][0]==key),None)
            if match is not None: open_items.pop(match)
    return activity_label(open_items[-1][1]) if open_items else None

def spoken_duration(seconds):
    seconds=int(round(seconds)); minutes,rest=divmod(seconds,60)
    return f'{minutes}m {rest}s' if minutes else f'{rest}s'

def record_stop(app_instance, job_id, conversation_id, session_id, seconds, *, keep_session=True):
    """A stopped turn keeps its harness session (the next message continues it) and leaves a note in the
    thread saying how long it ran and what it was waiting on."""
    store=app_instance.state.store
    if session_id and keep_session:
        store.run('UPDATE conversations SET agent_session_id=? WHERE id=?',(session_id,conversation_id))
    doing=waiting_on(store,job_id)
    insert_assistant_message(store,conversation_id,
        f"Stopped after {spoken_duration(seconds)}{' while '+doing if doing else ''}. "
        "Say “carry on” to continue from there, or ask something else.")
    publish_conversation_event(app_instance,conversation_id,{'type':'refresh','job_id':job_id})

def thread_on_client_brain(store, row):
    """Move a thread to the client's current brain. A harness can't resume another's session, so the
    thread restarts with the summary hand-off (conversation_handoff) on its next turn."""
    brain=brains.client_brain(store,row['client_instance_id'])
    if row.get('agent_backend')==brain:
        return row
    store.run('UPDATE conversations SET agent_backend=?,agent_session_id=NULL,thread_input_tokens_estimate=0 WHERE id=?',(brain,row['id']))
    runtime_log('thread_brain_changed',conversation_id=row['id'],brain=brain)
    return {**row,'agent_backend':brain,'agent_session_id':None}

def job_secret_root(app_instance) -> Path:
    """Per-job credential folders, under the secret store and outside every conversation folder."""
    return Path(app_instance.state.secrets.root) / 'jobs'

async def run_job(app_instance,jid,cid,prompt,row,lock):
    s=app_instance.state.store
    async with lock:
        async with app_instance.state.job_slots:
            scheduled=scheduled_run_for_job(s,jid)
            if scheduled:
                ScheduleRepository(s).mark_started(scheduled['id'])
            current=s.one('SELECT status,message_id FROM jobs WHERE id=?',(jid,))
            if (current and current['status']=='cancelled') or (app_instance.state.cancel.get(jid) and app_instance.state.cancel[jid].is_set()):
                if current and current['status']!='cancelled':
                    changed=s.run('UPDATE jobs SET status="cancelled",completed_at=? WHERE id=? AND status IN ("queued","running")',(now(),jid))
                    if changed.rowcount: s.event(jid,'terminal',{'status':'CANCELLED'})
                if scheduled: ScheduleRepository(s).finish(scheduled['id'],'interrupted','The scheduled run was stopped.')
                runtime_log('job_cancelled',job_id=jid,conversation_id=cid); return
            started=time.monotonic(); s.run('UPDATE jobs SET status="running",started_at=? WHERE id=?',(now(),jid)); s.event(jid,'status',{'status':'THINKING'}); runtime_log('job_started',job_id=jid,conversation_id=cid,user_id=row['user_id'],client_instance_id=row['client_instance_id'],resource_id=row.get('resource_id'),timeout_seconds=job_timeout_seconds())
            auth_required = False
            sandbox_broken = False
            reported_usage = None
            analysis_marked = False
            job_secret_dir = job_secret_root(app_instance) / jid
            wiki_view = None
            seen_session = None  # the harness session this turn ran in, kept even if the user stops it
            try:
                async def emit(event):
                    nonlocal auth_required, sandbox_broken, reported_usage, analysis_marked, seen_session
                    if event.get('type') == 'thread.started' and event.get('thread_id'):
                        seen_session = event['thread_id']
                    auth_required = auth_required or (event.get('type') == 'bob.error' and event.get('code') == 'GOOGLE_AUTH_REQUIRED')
                    if event.get('type') == 'bob.error' and event.get('code') == 'SANDBOX_BROKEN' and not sandbox_broken:
                        sandbox_broken = True
                        runtime_log('sandbox_broken',job_id=jid,conversation_id=cid)
                    usage = codex_usage(event)
                    if usage:
                        reported_usage = usage
                    s.event(jid,'agent',compact_codex_event(event))
                    marker = custom_analysis_marker(event)
                    if marker and not analysis_marked:
                        s.event(jid,'custom_analysis',marker)
                        analysis_marked = True
                    schedule_tool = schedule_tool_marker(event)
                    if schedule_tool:
                        handle_schedule_tool_completion(app_instance,jid,schedule_tool)
                def blocked_reply():
                    """The fixed reply when the turn could not really run: a dead shell, or Google sign-in missing."""
                    if sandbox_broken:
                        return SANDBOX_BROKEN_REPLY
                    return google_ads.auth_handoff(s,row['user_id'],row['client_instance_id']) if auth_required else None
                scope = package_chat.conversation_scope(s,row,STATE_ROOT,ROOT)
                if scope.has_google:
                    workspace, state_root = prepare_conversation_runtime(row['workspace_id'])
                else:
                    workspace = STATE_ROOT/'runtime'/'conversations'/row['workspace_id']/'workspace'
                    state_root = workspace.parent/'state'
                    state_root.mkdir(parents=True, exist_ok=True)
                prepare_workspace(workspace, scope.packages, ROOT, ROOT/'skills')
                wiki_names = client_folder_names(s,row['client_instance_id'])
                client_wiki_root = client_wiki(STATE_ROOT,row['client_instance_id'])
                for page, origin in package_chat.declared_knowledge(scope):
                    ensure_wiki_page(client_wiki_root, page, origin, wiki_names)
                wiki_view = (state_root/'wiki', client_wiki_root)
                # Bob reads the whole client wiki; only Google Ads' own commands write, into their accounts' folders.
                build_wiki_view(*wiki_view, package_chat.writable_wiki_folders(scope), wiki_names)
                _safe_link(workspace/'wiki', wiki_view[0])
                google_job = scope.has_google
                chat_media_root=workspace/'.chat-media'
                chat_media_root.mkdir(parents=True,exist_ok=True)
                attachment_context=materialize_message_assets(s,current['message_id'],workspace)
                runtime_config=google_ads.write_runtime_config(s,app.state.secrets,row['user_id'],row['client_instance_id'],state_root,scope.google_account_id,secret_dir=job_secret_dir) if google_job else None
                plugin_secrets=write_connections_file(s,row['client_instance_id'],scope,job_secret_dir)
                sign_ins=write_sign_ins_file(s,row['user_id'],row['client_instance_id'],scope,job_secret_dir)
                add_google_apply_settings(s,row['user_id'],row['client_instance_id'],scope)
                google_connected = google_ads.connected(s,row['user_id'],row['client_instance_id'])
                environment = {
                    'BOB_STATE_ROOT': str(state_root),
                    'BOB_SHARED_STATE_ROOT': str(STATE_ROOT),
                    'BOB_METADATA_DB': str(s.path),
                    'BOB_CLIENT_INSTANCE_ID': row['client_instance_id'],
                    'BOB_EXPLORATION_DIR': str(workspace / '.wings-it'),
                    'BOB_SCHEDULE_USER_ID': row['user_id'],
                    'BOB_SCHEDULE_CONVERSATION_ID': cid,
                    'BOB_HOST_JOB_ID': jid,
                }
                if runtime_config:
                    environment['BOB_GOOGLE_ADS_RUNTIME_CONFIG'] = runtime_config
                if plugin_secrets:
                    environment[ENV_CONNECTIONS] = plugin_secrets
                environment.update(sign_ins)
                environment['BOB_ACCOUNT_PERMISSION'] = scope.permission
                environment.update(package_chat.scope_environment(scope, state_root))
                selected_account=google_ads.account(s,row['client_instance_id'],scope.google_account_id) if scope.google_account_id else None
                if selected_account:
                    ensure_account_info(row['client_instance_id'], selected_account['customer_id'], selected_account.get('account_name') or '')
                    environment['BOB_SELECTED_CUSTOMER_ID'] = selected_account['customer_id']
                    # Pages Bob saves after Google Ads commands draw on this account (kernel.memory.provenance).
                    environment['BOB_ENGINEERED_SOURCES'] = json.dumps({package_chat.GOOGLE: selected_account['id']})
                row=thread_on_client_brain(s,row)
                brain=row['agent_backend']
                s.run('UPDATE jobs SET brain=?,model=? WHERE id=?',(brain,brains.brain_model(s,row['client_instance_id'],brain,default_codex_model()),jid))
                policy=ExecutionPolicy(model=brains.brain_model(s,row['client_instance_id'],brain,default_codex_model()),timeout_seconds=job_timeout_seconds(),environment=environment,job_id=jid,credentials=brains.brain_credentials(s,app.state.secrets,brain))
                media_instruction = (
                    f"CHAT FILES: To hand the person a file you made (a CSV of results, or a PNG, JPEG, WebP or "
                    f"MP4), save the final file in {chat_media_root} and append [[chat-media:filename|caption]] "
                    f"to your final response, one marker per file, up to {CHAT_FILES_PER_ANSWER}. Each shows "
                    "under your answer with a download; say a CSV opens in Excel or any spreadsheet app. Use it when "
                    "the person asks for the data or a file; a page saved to the wiki has its own links "
                    "instead. This marker is internal; never use it for prompts, metadata or scratch files.\n\n"
                )
                internal_prompt=attachment_context+prompt_for_selected_account(s,row,prompt)
                fresh_start = bool(row.get('fresh_start_pending'))
                continuity = '' if fresh_start or row['agent_session_id'] else conversation_handoff(s,cid,current['message_id'],selected_account,environment['BOB_ACCOUNT_PERMISSION'])
                # Codex reports cumulative thread counters; Claude Code reports each run's own.
                prior_usage = previous_thread_usage(s,cid,jid) if row['agent_session_id'] and brain=='codex' else None
                agent_session_id = row['agent_session_id']
                sid,final=await app_instance.state.runner.run(row['agent_backend'],agent_session_id,scope_wrapped_prompt(internal_prompt, selected_account['account_name'] if selected_account else None, environment['BOB_ACCOUNT_PERMISSION'], google_connected, None if agent_session_id else row['client_instance_id'], selected_account['customer_id'] if selected_account else None, (sources_note(scope.packages) if len(scope.packages)>1 else '')+continuity, media_instruction) if scope.has_google else conversation_prompt(internal_prompt, scope.packages, continuity=continuity, media_instruction=media_instruction, off_scope_sentinel=OFF_SCOPE_SENTINEL),workspace,policy,emit,app_instance.state.cancel.get(jid))
                if app_instance.state.cancel.get(jid) and app_instance.state.cancel[jid].is_set():
                    raise asyncio.CancelledError
                final = final or 'No final response returned.'
                # Accept normal text; unwrap envelopes from older resumed sessions.
                candidate = final.strip()
                if candidate.startswith('```json') and candidate.endswith('```'):
                    candidate = candidate[7:-3].strip()
                try:
                    envelope = json.loads(candidate)
                    if isinstance(envelope, dict) and isinstance(envelope.get('answer'), str):
                        final = envelope['answer']
                except (ValueError, TypeError):
                    pass
                if final.startswith(OFF_SCOPE_SENTINEL):
                    learned = load_learned_offscope()
                    learned.add(normalize_scope_prompt(prompt))
                    save_learned_offscope(learned)
                    final = final[len(OFF_SCOPE_SENTINEL):].strip() or OFF_SCOPE_REPLY
                blocked = blocked_reply()
                if blocked:
                    final = blocked
                final,generated_assets=await generated_chat_assets(s,final,workspace,row)
                final = sanitize_user_response(
                    final,
                    technical=user_requested_technical_help(prompt),
                    customer_id=selected_account['customer_id'] if selected_account else None,
                    wiki=wiki_view[1],
                )
                artifact_path=scheduled_artifact(final) if scheduled and not blocked else None
                estimates = estimate_usage(reported_usage, prior_usage)
                lifetime = int(row.get('thread_input_tokens_estimate') or 0) + (estimates['input_tokens'] if estimates else 0)
                threshold = thread_handoff_input_tokens(s)
                handoff = bool(threshold and estimates and lifetime >= threshold)
                next_sid = None if handoff else sid
                next_lifetime = 0 if handoff else lifetime
                s.run('UPDATE conversations SET agent_session_id=?,thread_input_tokens_estimate=?,fresh_start_pending=0,last_activity_at=? WHERE id=?',(next_sid,next_lifetime,now(),cid))
                assistant_message_id=insert_assistant_message(s,cid,final,generated_assets)
                record_post(s,jid,current['message_id'],assistant_message_id,final,
                            selected_account['id'] if selected_account else row.get('resource_id'))
                if estimates:
                    s.run('''UPDATE jobs SET status='completed',completed_at=?,input_tokens_estimate=?,cached_input_tokens_estimate=?,output_tokens_estimate=? WHERE id=?''',(now(),estimates['input_tokens'],estimates['cached_input_tokens'],estimates['output_tokens'],jid))
                else:
                    s.run('UPDATE jobs SET status="completed",completed_at=? WHERE id=?',(now(),jid))
                if sandbox_broken:
                    s.run('UPDATE jobs SET error=? WHERE id=?',(SANDBOX_BROKEN_ERROR,jid))  # shows in Admin → Sessions
                s.event(jid,'terminal',{'status':'COMPLETED','message_id':assistant_message_id})
                if scheduled:
                    finish_scheduled_job(s,jid,final,artifact_path,needs_attention=bool(blocked))
                    publish_conversation_event(app_instance,cid,{'type':'refresh','job_id':jid})
                if handoff:
                    runtime_log('thread_handoff_scheduled',job_id=jid,conversation_id=cid,input_tokens_estimate=lifetime,threshold=threshold)
                runtime_log('job_completed',job_id=jid,conversation_id=cid,duration_seconds=round(time.monotonic()-started,2),input_tokens_estimate=estimates['input_tokens'] if estimates else None,cached_input_tokens_estimate=estimates['cached_input_tokens'] if estimates else None,output_tokens_estimate=estimates['output_tokens'] if estimates else None,thread_handoff_scheduled=handoff); runtime_log('job_resource_summary',job_id=jid,conversation_id=cid,status='completed',duration_seconds=round(time.monotonic()-started,2),**resource_summary()['resource_summary'])
            except asyncio.CancelledError:
                changed=s.run('UPDATE jobs SET status="cancelled",completed_at=? WHERE id=? AND status IN ("queued","running")',(now(),jid))
                if changed.rowcount: s.event(jid,'terminal',{'status':'CANCELLED'})
                record_stop(app_instance,jid,cid,seen_session,time.monotonic()-started)
                if scheduled: ScheduleRepository(s).finish(scheduled['id'],'interrupted','The scheduled run was stopped.')
                if scheduled: publish_conversation_event(app_instance,cid,{'type':'refresh','job_id':jid})
                runtime_log('job_cancelled',job_id=jid,conversation_id=cid,duration_seconds=round(time.monotonic()-started,2)); runtime_log('job_resource_summary',job_id=jid,conversation_id=cid,status='cancelled',duration_seconds=round(time.monotonic()-started,2),**resource_summary()['resource_summary'])
            except Exception as exc:
                if app_instance.state.cancel.get(jid) and app_instance.state.cancel[jid].is_set():
                    changed=s.run('UPDATE jobs SET status="cancelled",completed_at=? WHERE id=? AND status IN ("queued","running")',(now(),jid))
                    if changed.rowcount: s.event(jid,'terminal',{'status':'CANCELLED'})
                    record_stop(app_instance,jid,cid,seen_session,time.monotonic()-started)
                    if scheduled: ScheduleRepository(s).finish(scheduled['id'],'interrupted','The scheduled run was stopped.')
                    if scheduled: publish_conversation_event(app_instance,cid,{'type':'refresh','job_id':jid})
                    runtime_log('job_cancelled',job_id=jid,conversation_id=cid,duration_seconds=round(time.monotonic()-started,2)); runtime_log('job_resource_summary',job_id=jid,conversation_id=cid,status='cancelled',duration_seconds=round(time.monotonic()-started,2),**resource_summary()['resource_summary'])
                else:
                    blocked = blocked_reply() if 'blocked_reply' in locals() else None
                    if blocked:
                        final = blocked
                        s.run('UPDATE conversations SET agent_session_id=?,last_activity_at=? WHERE id=?',(sid if 'sid' in locals() else row.get('agent_session_id'),now(),cid))
                        s.run('UPDATE jobs SET status="completed",completed_at=?,error=? WHERE id=?',(now(),SANDBOX_BROKEN_ERROR if sandbox_broken else None,jid))
                        assistant_message_id=insert_assistant_message(s,cid,final)
                        s.event(jid,'terminal',{'status':'COMPLETED','message_id':assistant_message_id})
                        if scheduled: finish_scheduled_job(s,jid,final,needs_attention=True)
                        if scheduled: publish_conversation_event(app_instance,cid,{'type':'refresh','job_id':jid})
                        runtime_log('job_completed',job_id=jid,conversation_id=cid,duration_seconds=round(time.monotonic()-started,2),authorization_required=auth_required,sandbox_broken=sandbox_broken)
                        return
                    detail=str(exc).strip() or f'{type(exc).__name__} (no message)'; safe_detail=redact_event_text(detail,1000); s.run('UPDATE jobs SET status="failed",error=?,completed_at=? WHERE id=? AND status IN ("queued","running")',(safe_detail,now(),jid)); s.event(jid,'terminal',{'status':'FAILED','error':safe_detail})
                    if scheduled:
                        reply='I couldn’t complete this scheduled run. You can say “run this now” to try again.'
                        insert_assistant_message(s,cid,reply)
                        ScheduleRepository(s).finish(scheduled['id'],'failed',reply,failure_category='runner_failure')
                        publish_conversation_event(app_instance,cid,{'type':'refresh','job_id':jid})
                    runtime_log('job_failed',job_id=jid,conversation_id=cid,duration_seconds=round(time.monotonic()-started,2),error=redact_event_text(detail,4000),exception_type=type(exc).__name__); runtime_log('job_resource_summary',job_id=jid,conversation_id=cid,status='failed',duration_seconds=round(time.monotonic()-started,2),**resource_summary()['resource_summary'])
            finally:
                # The Google Ads config lives only while its job runs.
                shutil.rmtree(job_secret_dir, ignore_errors=True)
@app.get('/api/jobs/{jid}')
async def job(jid: str, request: Request):
    user=await current_user(request); row=request.app.state.store.one('SELECT j.*,c.user_id FROM jobs j JOIN conversations c ON c.id=j.conversation_id WHERE j.id=? AND c.user_id=?',(jid,user['id']));
    if not row: raise HTTPException(404,'job not found')
    return dict(row)
@app.get('/api/conversations/{cid}/active-job')
async def active_job(cid: str, request: Request):
    user,_=await conversation(request,cid); row=request.app.state.store.one('''SELECT j.*,
      EXISTS(SELECT 1 FROM scheduled_runs sr WHERE sr.job_id=j.id) scheduled
      FROM jobs j WHERE j.conversation_id=? AND j.status IN ('queued','running')
      ORDER BY j.created_at DESC LIMIT 1''',(cid,))
    return dict(row) if row else None

JTBD_ORDER={'running':0,'needs_attention':1,'active':2,'done':3,'paused':4}

@app.get('/api/jtbd')
async def jtbd(request: Request):
    """The client's scheduled jobs: running and active first by next run, then done, paused last. Everyone in
    the client sees the jobs; only their owner and Admins see what the runs found."""
    user=await current_user(request); s=request.app.state.store; client=membership(s,user)
    if not client: raise HTTPException(403,'no client access')
    tasks=s.all('''SELECT st.*,u.email_or_identifier owner_name
      FROM scheduled_tasks st JOIN users u ON u.id=st.owner_user_id
      WHERE st.client_instance_id=? AND st.status<>'deleted' ''',(client['client_instance_id'],))
    result=[]
    for row in tasks:
        item=dict(row); can_open=item['owner_user_id']==user['id'] or user['role']=='admin'
        runs=[]
        for stored in s.all('''SELECT id,trigger_type,scheduled_for,started_at,completed_at,status,summary,
          recommendation_count,artifact_path,failure_category FROM scheduled_runs
          WHERE task_id=? ORDER BY created_at DESC LIMIT 3''',(item['id'],)):
            run=dict(stored)
            if not can_open:
                run.update(summary='Only its owner and Admins see what this run found.',artifact_path=None,
                           recommendation_count=None,failure_category=None)
            runs.append(run)
        item['schedule']=display_schedule(item['days'],item['local_time'],item['timezone'],bool(item['recurring']))
        item['can_open_artifact']=can_open
        item['conversation_id']=item['conversation_id'] if can_open else None
        item['runs']=runs
        result.append(item)
    result.sort(key=lambda item:(JTBD_ORDER.get(item['status'],2),item['next_run_at'] or '~'))
    return result

@app.get('/api/admin/scheduler')
async def scheduler_health(request: Request):
    user=await current_user(request)
    if user['role']!='admin': raise HTTPException(403,'admin required')
    return request.app.state.scheduler.health()

def wiki_root(client_instance_id: str) -> Path:
    """The client's wiki (kernel.memory.wiki): everyone in the client reads all of it."""
    return client_wiki(STATE_ROOT, client_instance_id)

def client_folder_names(store, client_instance_id: str) -> dict[str, str]:
    """Every resource folder of the client's wiki -> the resource's name (not for plugins without folders)."""
    folderless = package_chat.resourceless_plugins(store, STATE_ROOT)
    return {wiki_folder(r.external_id, r.id): r.name for r in package_chat.res.list_resources(store, client_instance_id)
            if r.is_active and r.package_name not in folderless}

def default_account_info(name=''):
    title = f'# Account Info' + (f': {name}' if name else '')
    return (f'{title}\n\nWhat Bob should know about this account. Anyone in the client can read it; people with access '
            'to the account can edit it. Bob reads it as a guide before working on the account.\n\n'
            '## Meanings\n\n- Add an account-specific term or metric meaning here.\n\n'
            '## Rules\n\n- Add a campaign naming rule or a campaign to leave alone here.\n\n'
            '## When Bob should ask\n\n- Ask when an unfamiliar term or unclear scope could change the metric, data pull, '
            'or recommendation.\n- Otherwise use the confirmed meaning and continue.\n')

def ensure_account_info(client_instance_id, customer_id, name=''):
    """A Google Ads account's About.md (Account Info), created from a template; an older KT.md is moved into it."""
    digits = ''.join(ch for ch in str(customer_id) if ch.isdigit())
    if not digits:
        raise HTTPException(400, 'invalid customer ID')
    root = wiki_root(client_instance_id)
    migrate_wiki(root)
    path = root / digits / WIKI_ABOUT
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(default_account_info(name), encoding='utf-8')
    return path

def bob_ascii():
    """Return Bob's canonical face from SOUL.md, keeping the UI in sync."""
    try:
        section = (ROOT / 'SOUL.md').read_text(errors='replace').split("## Bob's Face (ASCII)", 1)[1]
        face = section.split('```', 2)[1].strip('\n')
        # The speech bubble belongs in Bob's conversational output. In the
        # narrow Agent Info rail it makes the ASCII art overflow horizontally.
        return '\n'.join(line.split('      "', 1)[0].rstrip() for line in face.splitlines())
    except (OSError, IndexError):
        return ''

def active_account(store, client_instance_id, account_id=None):
    if account_id:
        row = store.one("SELECT account_name,customer_id FROM (SELECT id,client_instance_id,name AS account_name,external_id AS customer_id,is_active FROM resources WHERE package_name='google-ads') WHERE client_instance_id=? AND id=? LIMIT 1",(client_instance_id,account_id))
    else:
        row = store.one("SELECT account_name,customer_id FROM (SELECT id,client_instance_id,name AS account_name,external_id AS customer_id,is_active FROM resources WHERE package_name='google-ads') WHERE client_instance_id=? AND is_active=1 ORDER BY account_name LIMIT 1",(client_instance_id,))
    if row: return dict(row)
    # Compatibility fallback for existing desktop profiles during migration.
    state_root = Path(os.getenv('BOB_STATE_ROOT', str(STATE_ROOT))).expanduser().resolve()
    try:
        accounts = json.loads((state_root / '.bob' / 'accounts.json').read_text())
    except (OSError, ValueError, TypeError):
        return None
    return next((account for account in accounts if isinstance(account, dict) and account.get('active')), None) if isinstance(accounts, list) else None
@app.get('/api/agent-info')
async def agent_info(request: Request):
    user = await current_user(request)
    client = membership(request.app.state.store, user)
    client_row = request.app.state.store.one('SELECT display_name FROM client_instances WHERE id=?', (client['client_instance_id'],)) if client else None
    conversation_id=request.query_params.get('conversation_id')
    conversation_row=request.app.state.store.one('SELECT resource_id FROM conversations WHERE id=? AND user_id=?',(conversation_id,user['id'])) if conversation_id else None
    resource_name = package_chat.resource_label(request.app.state.store, client['client_instance_id'], conversation_row['resource_id']) if client and conversation_row else None
    account = {'account_name': resource_name} if resource_name else active_account(request.app.state.store, client['client_instance_id'], None) if client else None
    brain = brains.client_brain(request.app.state.store, client['client_instance_id']) if client else 'codex'
    configured_model = brains.brain_model(request.app.state.store, client['client_instance_id'], brain, default_codex_model()) if client else default_codex_model()
    return {
        'ascii': bob_ascii(),
        'photo_url': '/static/assets/bob-agent-card.png',
        'name': 'BOB',
        'role': 'THE GROWTH GUY',
        'specialty': 'ALL THINGS GROWTH',
        'style': 'DIRECT / DATA-BACKED / AUSSIE',
        'description': 'Bob calls the signal, cuts the noise, and gives you the next move. Direct, opinionated, and backed by the numbers.',
        'client_name': client_row['display_name'] if client_row else 'Unknown client',
        'account_name': account.get('account_name', 'Unnamed account') if account else 'No active account',
        'model': f'{brains.LABELS[brain].upper()} / {configured_model}' if configured_model else f'{brains.LABELS[brain].upper()} / DEFAULT',
    }

def safe_wiki_path(client_instance_id: str, path: str):
    root=wiki_root(client_instance_id).resolve(); target=(root/path).resolve()
    if target!=root and root not in target.parents: raise HTTPException(400,'invalid wiki path')
    return target

ARTIFACT_SUFFIXES = CUSTOMER_ARTIFACT_SUFFIXES
HIDDEN_ARTIFACT_NAMES = {'banner-design.md','banner-design-strategy.md'}

def artifact_accounts(store, user, conversation_id=None):
    client = membership(store, user)
    if not client:
        return []
    if conversation_id and not store.one(
            'SELECT 1 FROM conversations WHERE id=? AND user_id=? AND client_instance_id=?',
            (conversation_id, user['id'], client['client_instance_id'])):
        raise HTTPException(404, 'conversation not found')
    # The client wiki is the client's shared memory: everyone in the client reads all of it.
    cid = client['client_instance_id']
    folders = [{'id': folder, 'account_name': label, 'customer_id': folder, 'client_instance_id': cid}
               for folder, label in WIKI_KERNEL_FOLDERS.items()]
    folders += [{'id': folder, 'account_name': name, 'customer_id': folder, 'client_instance_id': cid}
                for folder, name in client_folder_names(store, cid).items()]
    return folders

def artifact_title(path: Path):
    if path.suffix.lower() == '.md':
        try:
            heading = next(
                (line.lstrip('#').strip() for line in path.read_text(errors='replace').splitlines()
                 if line.startswith('#') and line.lstrip('#').strip()),
                '',
            )
            if heading:
                return heading
        except OSError:
            pass
    return path.stem.replace('-', ' ').replace('_', ' ').strip().title()

def visible_artifact_path(path: Path) -> bool:
    parts=path.parts; suffix=path.suffix.lower()
    if suffix not in ARTIFACT_SUFFIXES or any(part.startswith('.') for part in parts):
        return False  # page history (.history) and hidden files stay out of view
    if any(part.endswith('.files') for part in parts[:-1]):
        return True   # files attached to a saved page (kernel.memory.wiki), reachable from it
    if suffix in {'.png','.jpg','.jpeg','.webp'}:
        # Expose only generated run outputs and dated, account-scoped design
        # evidence. Keep arbitrary images elsewhere in the wiki private.
        if (
            len(parts) == 5
            and parts[0].isdigit()
            and parts[1:3] == ('design', 'static-banner-assets')
            and re.fullmatch(r'\d{4}-\d{2}-\d{2}', parts[3])
            and parts[4]
        ):
            return True
        if 'creative-runs' not in parts:
            return False
    if 'creative-runs' not in parts:
        return True
    run_index=parts.index('creative-runs')
    if len(parts)==run_index+3 and parts[run_index+2]=='index.md':
        return True
    if (
        suffix == '.md'
        and len(parts) == run_index + 4
        and parts[run_index + 2] == 'details'
    ):
        return True
    return (
        suffix in {'.png','.jpg','.jpeg','.webp','.mp4'}
        and len(parts)>run_index+3
        and parts[run_index+2] in {'outputs','references'}
    )

def listed_artifact_path(path: Path) -> bool:
    """Keep creative media reachable from its run page without flooding navigation."""
    if not visible_artifact_path(path) or any(part.endswith('.files') for part in path.parts[:-1]):
        return False
    if 'creative-runs' not in path.parts:
        return True
    run_index=path.parts.index('creative-runs')
    return len(path.parts)==run_index+3 and path.parts[run_index+2]=='index.md'

def editable_design_artifact(path: Path) -> bool:
    return len(path.parts)>=2 and path.parts[-2]=='design' and path.name in {'DESIGN.md','DESIGN_STRATEGY.md'}

def editable_video_storyboard(path: Path, target: Path) -> bool:
    parts = path.parts
    if 'creative-runs' not in parts or path.name != 'index.md':
        return False
    run_index = parts.index('creative-runs')
    if len(parts) != run_index + 3:
        return False
    try:
        return target.read_text(errors='replace').startswith('<!-- bob-video-storyboard -->')
    except OSError:
        return False

def editable_info_page(store, user, path: Path, client_instance_id: str) -> bool:
    """A resource's About.md (its info page): anyone who can open that resource may edit it."""
    if len(path.parts) != 2 or path.name != WIKI_ABOUT:
        return False
    return any(wiki_folder(r.external_id, r.id) == path.parts[0]
               for r in package_chat.res.permitted_resources(store, user['id'], user['role'], client_instance_id))

def editable_by_header(store, user, path: Path, target: Path, client_instance_id: str) -> bool:
    """A saved page whose header says `editable: true`: anyone who can open its resource (or anyone in the
    client, for pages outside resource folders) may edit it."""
    if target.suffix.lower() != '.md' or wiki_front_matter(target).get('editable') is not True:
        return False
    folders = client_folder_names(store, client_instance_id)
    if path.parts[0] not in folders:
        return True
    return any(wiki_folder(r.external_id, r.id) == path.parts[0]
               for r in package_chat.res.permitted_resources(store, user['id'], user['role'], client_instance_id))

def editable_artifact(path: Path, target: Path, store=None, user=None, client_instance_id='') -> bool:
    if store is not None and (editable_info_page(store, user, path, client_instance_id)
                              or editable_by_header(store, user, path, target, client_instance_id)):
        return True
    return editable_design_artifact(path) or editable_video_storyboard(path, target)

def permitted_artifact(store, user, path: str):
    normalized = path.strip('/')
    parts = Path(normalized).parts
    accounts = artifact_accounts(store, user)
    if normalized == WIKI_INDEX and accounts:
        target = safe_wiki_path(accounts[0]['client_instance_id'], normalized)
        if not target.is_file() or target.is_symlink():
            raise HTTPException(404, 'artifact not found')
        return target, wiki_index_account(accounts[0]['client_instance_id'])
    if len(parts) < 2:
        raise HTTPException(404, 'artifact not found')
    account = next((account for account in accounts if account['customer_id'] == parts[0]), None)
    if not account:
        raise HTTPException(404, 'artifact not found')
    target = safe_wiki_path(account['client_instance_id'], normalized)
    if target.is_symlink() or not visible_artifact_path(Path(normalized)) or not target.is_file():
        raise HTTPException(404, 'artifact not found')
    return target, account

def wiki_index_account(client_instance_id):
    """Index.md sits at the wiki's root, outside any folder; Bob's kernel writes it."""
    return {'id': '', 'account_name': 'Wiki', 'customer_id': '', 'client_instance_id': client_instance_id}

def user_facing_artifact_markdown(path: Path) -> str:
    content = path.read_text(errors='replace')
    # Older strategist docs included the runtime's absolute input path. It is
    # internal metadata, not useful artifact content; suppress it in every
    # user-facing read/download while preserving the stored source document.
    return re.sub(r'(?m)^\s*-\s*Strategist input:.*(?:\n|$)', '', content)

@app.get('/api/artifacts')
async def artifact_index(request: Request):
    user = await current_user(request)
    accounts = artifact_accounts(request.app.state.store, user, request.query_params.get('conversation_id'))
    if not accounts:
        return []
    root = wiki_root(accounts[0]['client_instance_id'])
    if not root.exists():
        return []
    results = []
    index = root / WIKI_INDEX
    if index.is_file() and not index.is_symlink():
        results.append({'path': WIKI_INDEX, 'title': 'Wiki index', 'type': 'markdown', 'account_name': 'Wiki',
                        'customer_id': '', 'updated_at': index.stat().st_mtime})
    for account in accounts:
        account_root = root / account['customer_id']
        if not account_root.exists():
            continue
        for path in account_root.rglob('*'):
            kind = ARTIFACT_SUFFIXES.get(path.suffix.lower())
            relative_path=path.relative_to(root)
            if path.is_symlink() or not path.is_file() or not kind or path.name.lower() in HIDDEN_ARTIFACT_NAMES or not listed_artifact_path(relative_path):
                continue
            resolved = path.resolve()
            if account_root.resolve() not in resolved.parents:
                continue
            relative = str(path.relative_to(root))
            results.append({
                'path': relative,
                'title': artifact_title(path),
                'type': kind,
                'account_name': account['account_name'],
                'customer_id': account['customer_id'],
                'updated_at': path.stat().st_mtime,
            })
    return sorted(results, key=lambda item: (
        item['customer_id'],
        0 if len(Path(item['path']).parts) == 2 and Path(item['path']).name.lower() == 'index.md'
        else 1 if 'creative-runs' in Path(item['path']).parts and Path(item['path']).name.lower() == 'index.md'
        else 2,
        item['path'].lower(),
    ))

@app.get('/api/artifacts/{path:path}')
async def artifact_page(path: str, request: Request):
    user = await current_user(request)
    target, account = permitted_artifact(request.app.state.store, user, path)
    kind=ARTIFACT_SUFFIXES[target.suffix.lower()]
    if request.query_params.get('download') == '1':
        if kind == 'markdown':
            return Response(
                user_facing_artifact_markdown(target),
                media_type='text/markdown; charset=utf-8',
                headers={'Content-Disposition': f'attachment; filename="{target.name}"'},
            )
        return FileResponse(target, filename=target.name, media_type='application/octet-stream')
    if request.query_params.get('raw') == '1':
        if kind not in {'image', 'video'}: raise HTTPException(400,'raw view is available only for images and videos')
        return FileResponse(target)
    return {
        'path': path,
        'title': artifact_title(target),
        'type': kind,
        'content': '' if kind in {'image', 'video'} else user_facing_artifact_markdown(target) if kind=='markdown' else target.read_text(errors='replace'),
        'media_url': f'/api/artifacts/{path}?raw=1' if kind in {'image', 'video'} else None,
        'editable': editable_artifact(Path(path), target, request.app.state.store, user, account['client_instance_id']),
        'account_name': account['account_name'],
        'customer_id': account['customer_id'],
        'updated_at': target.stat().st_mtime,
    }

@app.put('/api/artifacts/{path:path}')
async def update_artifact(path: str, body: ArtifactContentIn, request: Request):
    user=await csrf(request); target,account=permitted_artifact(request.app.state.store,user,path)
    if not editable_artifact(Path(path), target, request.app.state.store, user, account['client_instance_id']):
        raise HTTPException(403,'artifact is read-only')
    encoded=body.content.encode('utf-8')
    if len(encoded)>250_000:
        raise HTTPException(413,'editable artifact is too large')
    target.write_bytes(encoded)
    return {'ok':True,'updated_at':target.stat().st_mtime}

@app.get('/api/wiki')
async def wiki_index(request: Request):
    user=await current_user(request)
    accounts=artifact_accounts(request.app.state.store,user,request.query_params.get('conversation_id'))
    if not accounts: return []
    root=wiki_root(accounts[0]['client_instance_id'])
    if not root.exists(): return []
    allowed={account['customer_id'] for account in accounts}
    return [{'path':str(p.relative_to(root)),'updated_at':p.stat().st_mtime}
            for p in root.rglob('*.md') if p.is_file() and not p.is_symlink() and p.relative_to(root).parts[0] in allowed
            and visible_artifact_path(p.relative_to(root))]
@app.get('/api/wiki/{path:path}')
async def wiki_page(path: str, request: Request):
    user=await current_user(request); target,_=permitted_artifact(request.app.state.store,user,path)
    if target.suffix.lower()!='.md': raise HTTPException(404,'wiki page not found')
    return {'path':path,'content':user_facing_artifact_markdown(target),'updated_at':target.stat().st_mtime}

def account_for_knowledge(store, user, customer_id):
    client = membership(store, user)
    if not client:
        raise HTTPException(403, 'no client access')
    digits = ''.join(ch for ch in str(customer_id) if ch.isdigit())
    account = next((a for a in google_ads.permitted_accounts(store, user, client['client_instance_id']) if a['customer_id'] == digits), None)
    if not account:
        raise HTTPException(404, 'account not found')
    return account

@app.get('/api/jobs/{jid}/events')
async def events(jid: str, request: Request):
    user=await current_user(request); row=request.app.state.store.one('SELECT j.*,c.user_id FROM jobs j JOIN conversations c ON c.id=j.conversation_id WHERE j.id=? AND c.user_id=?',(jid,user['id']));
    if not row: raise HTTPException(404,'job not found')
    try: last=int(request.headers.get('Last-Event-ID') or request.query_params.get('last_event_id','0'))
    except ValueError: last=0
    async def stream():
        cursor=last
        while True:
            rows=request.app.state.store.all('SELECT * FROM job_events WHERE job_id=? AND event_id>? ORDER BY event_id',(jid,cursor))
            for e in rows:
                cursor=e['event_id']; yield f"id: {cursor}\nevent: {e['event_type']}\ndata: {e['payload']}\n\n"
                if e['event_type']=='terminal': return
            state=request.app.state.store.one('SELECT status FROM jobs WHERE id=?',(jid,))['status']
            if state in {'completed','failed','cancelled'}: return
            yield ': keep-alive\n\n'; await asyncio.sleep(1)
    return StreamingResponse(stream(),media_type='text/event-stream',headers={'Cache-Control':'no-cache','X-Accel-Buffering':'no'})
@app.post('/api/jobs/{jid}/cancel')
async def cancel(jid: str, request: Request):
    user=await csrf(request); row=request.app.state.store.one('SELECT j.* FROM jobs j JOIN conversations c ON c.id=j.conversation_id WHERE j.id=? AND c.user_id=?',(jid,user['id']));
    if not row: raise HTTPException(404,'job not found')
    if row['status'] not in {'queued','running'}: return {'ok':True,'status':row['status']}
    app.state.cancel.setdefault(jid,asyncio.Event()).set()
    changed=request.app.state.store.run('UPDATE jobs SET status="cancelled",completed_at=? WHERE id=? AND status IN ("queued","running")',(now(),jid))
    if changed.rowcount:
        request.app.state.store.event(jid,'terminal',{'status':'CANCELLED'})
    process=getattr(request.app.state.runner,'process_registry',{}).get(jid)
    if process:
        try: os.killpg(process['process_group_id'],signal.SIGTERM)
        except (ProcessLookupError,PermissionError): pass
    runtime_log('job_cancel_requested',job_id=jid,conversation_id=row['conversation_id'],user_id=user['id'])
    return {'ok':True,'status':'cancelled'}
