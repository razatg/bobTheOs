from __future__ import annotations
import asyncio, base64, hashlib, json, logging, os, re, secrets, shlex, shutil, signal, time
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
from .agent_runner import AgentRunner, ExecutionPolicy, codex_usage, compact_codex_event, custom_analysis_marker, estimate_usage, redact_event_text, schedule_tool_marker
from .assets import AssetValidationError, resolve_asset_path, store_generated_file, store_upload
from .models import SecretStore, Store, new_id, now
from .scheduling import ScheduleRepository, Scheduler, display_schedule

ROOT = Path(__file__).resolve().parent.parent
STATE_ROOT = Path(os.getenv('BOB_STATE_ROOT', str(ROOT / 'data' / 'client'))).expanduser().resolve()
OFF_SCOPE_SENTINEL = '[[BOB_OUT_OF_SCOPE]]'
OFF_SCOPE_REPLY = "That’s outside this Bob workspace, mate. I’m here for the ads accounts, reports, wiki, setup, and related project work."
runtime_logger = logging.getLogger('bob.runtime')

def user_requested_technical_help(prompt):
    return bool(re.search(r'\b(deploy|deployment|ssh|vm|docker|terminal|debug|debugging)\b', str(prompt).lower()))

CUSTOMER_ARTIFACT_SUFFIXES = {
    '.md': 'markdown', '.csv': 'csv', '.png': 'image', '.jpg': 'image',
    '.jpeg': 'image', '.webp': 'image', '.mp4': 'video',
}
_WIKI_TARGET = r'(?:wiki/\d{9,10}/[^\s)>|\]]+|/(?:app|data|home|tmp)/[^\s)>|\]]*/wiki/\d{9,10}/[^\s)>|\]]+)'
_CHAT_MEDIA_MARKER = re.compile(r'\[\[chat-media:([^|\]\r\n]+)\|[^\]\r\n]{1,240}\]\]')
_SAFE_CHAT_MEDIA_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,179}')

def _safe_artifact_marker(target, label='', customer_id=None):
    match = re.search(r'(?:^|/)wiki/(\d{9,10})/(.+)$', str(target).strip('<>'))
    if not match:
        return '[artifact unavailable]'
    customer, relative = match.groups()
    relative = relative.rstrip('.,;:')
    parts = Path(relative).parts
    if Path(relative).suffix.lower() in {'.yaml', '.yml'} and not any(part in {'.', '..'} for part in parts):
        review = Path(relative).with_suffix('.review.csv')
        wiki = (STATE_ROOT / 'wiki' / customer).resolve()
        candidate = wiki / review
        if candidate.resolve().is_relative_to(wiki) and candidate.is_file() and not candidate.is_symlink():
            relative = review.as_posix()
            label = 'Review proposal and results'
    if (customer_id and customer != str(customer_id).replace('-', '')
            or not parts or any(part in {'', '.', '..'} for part in parts)
            or re.search(r'[\[\]|]', relative)
            or Path(relative).suffix.lower() not in CUSTOMER_ARTIFACT_SUFFIXES):
        return '[artifact unavailable]'
    safe_label = re.sub(r'[\[\]|]+', '', str(label)).strip() or Path(relative).stem.replace('-', ' ').replace('_', ' ').title()
    return f'[[artifact:wiki/{customer}/{relative}|{safe_label}]]'

def sanitize_user_response(text, *, technical=False, customer_id=None):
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
        lambda match: _safe_artifact_marker(match.group(2), match.group(1), customer_id),
        value,
        flags=re.I,
    )
    value = re.sub(
        rf'\[\[ARTIFACT:\s*({_WIKI_TARGET})(?:\|([^\]]+))?\s*\]\]',
        lambda match: _safe_artifact_marker(match.group(1), match.group(2) or '', customer_id),
        value,
        flags=re.I,
    )
    value = re.sub(
        rf'\[([^\]\n]+)\]\((?:<)?({_WIKI_TARGET})(?:>)?\)',
        lambda match: _safe_artifact_marker(match.group(2), match.group(1), customer_id),
        value,
    )
    value = re.sub(
        rf'(?<![\w/:])({_WIKI_TARGET})',
        lambda match: _safe_artifact_marker(match.group(1), customer_id=customer_id),
        value,
    )
    value = re.sub(r'(?<![\w/])wiki/\d{9,10}/[^\s)>]+\.(?:ya?ml|json|txt)\b', '[internal artifact]', value, flags=re.I)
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
            pending = message['content']
        elif pending is not None:
            pairs.append((pending, message['content'])); pending=None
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
class AccountKnowledgeIn(BaseModel): customer_id: str; content: str
class ArtifactContentIn(BaseModel): content: str
class AccountSelectIn(BaseModel): account_id: str
class PasswordIn(BaseModel): current_password: str; new_password: str
class AccountIn(BaseModel):
    customer_id: str
    account_name: str | None = None
    permission: str = 'read'
    primary_goal: str = 'in_app_conversions'
    currency: str = ''
    creative_lookback_days: int = 15
    creative_min_impressions: int = 50000
    cac_ceiling: float = 200
    bid_budget_change_pct: float = 10
    bid_budget_cooldown_days: int = 14
class ClientIn(BaseModel):
    name: str; slug: str | None = None; identifier: str; password: str
    mcc_name: str | None = None; mcc_id: str | None = None; codex_model: str | None = None
    scheduling_timezone: str = 'Asia/Kolkata'
    accounts: list[AccountIn] = []
class GoogleConfigIn(BaseModel):
    client_instance_id: str | None = None
    developer_token: str
    oauth_client_json: dict | None = None
    client_id: str | None = None
    client_secret: str | None = None
    mcc_id: str | None = None
    mcc_name: str | None = None
    base_url: str | None = None
    redirect_uri: str | None = None
class CreativeConfigIn(BaseModel):
    api_key: str = ''
class AccountPermissionIn(BaseModel):
    permission: str
    can_schedule: bool | None = None
class RuntimeSettingsIn(BaseModel): thread_handoff_input_tokens: int

def account_settings(body):
    goal = body.primary_goal if body.primary_goal in {'installs', 'in_app_conversions'} else None
    if not goal: raise HTTPException(400, 'primary goal must be installs or in_app_conversions')
    if body.currency.strip() and (len(body.currency.strip()) != 3 or not body.currency.strip().isalpha()): raise HTTPException(400, 'currency must be a 3-letter code such as INR or USD')
    if not 1 <= body.creative_lookback_days <= 30: raise HTTPException(400, 'creative lookback must be 1–30 days')
    if body.creative_min_impressions < 0 or body.cac_ceiling < 0 or body.bid_budget_change_pct < 0 or body.bid_budget_cooldown_days < 0:
        raise HTTPException(400, 'account reference values must be non-negative')
    return (goal, body.currency.strip().upper(), 'app_installs' if goal == 'installs' else 'app_in_app_conversions', body.creative_lookback_days, body.creative_min_impressions, body.cac_ceiling, body.bid_budget_change_pct, body.bid_budget_cooldown_days)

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
    store.run('INSERT INTO users VALUES (?,?,?,?,?,?,?,?)',(uid,identifier,hash_password(password),'admin','approved',0,t,None))
    if not existing_client: store.run('INSERT INTO client_instances (id,slug,display_name,worker_ref,status,created_at) VALUES (?,?,?,?,?,?)',(cid,client_name.lower().replace(' ','-'),client_name,cid,'active',t))
    store.run('INSERT INTO client_memberships VALUES (?,?,?,?,?,?)',(uid,cid,'admin','approved',uid,t))

@asynccontextmanager
async def lifespan(app):
    app.state.store = Store(os.getenv('BOB_METADATA_DB', str(ROOT/'data'/'metadata.sqlite3')))
    app.state.secrets = SecretStore()
    provision_environment_admin(app.state.store)
    for path in (STATE_ROOT / '.bob', STATE_ROOT / 'data', STATE_ROOT / 'garf' / 'outputs' / 'raw', STATE_ROOT / 'wiki', STATE_ROOT / 'logs', STATE_ROOT / 'validation' / 'reports'):
        path.mkdir(parents=True, exist_ok=True)
    for account in app.state.store.all('SELECT customer_id FROM client_accounts WHERE is_active=1'):
        ensure_account_kt(account['customer_id'])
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
from server import package_chat
app.include_router(packages_router)
app.mount('/static', StaticFiles(directory=str(Path(__file__).with_name('static'))), name='static')

@app.middleware('http')
async def browser_shell_cache_policy(request: Request, call_next):
    response = await call_next(request)
    if request.url.path in {'/', '/static/app.js'}:
        response.headers['Cache-Control'] = 'no-cache, must-revalidate'
    return response

def membership(store, user, client=None):
    q='SELECT * FROM client_memberships WHERE user_id=? AND status="approved"'; args=[user['id']]
    if client: q+=' AND client_instance_id=?'; args.append(client)
    return store.one(q,args)
def permitted_accounts(store, user, client_instance_id, active_only=True):
    filters = 'WHERE a.client_instance_id=?'
    args = [client_instance_id]
    if active_only:
        filters += ' AND a.is_active=1'
    if user['role'] != 'admin':
        filters += ' AND EXISTS (SELECT 1 FROM user_account_access ua WHERE ua.account_id=a.id AND ua.user_id=?)'
        args.append(user['id'])
    rows = store.all(f'''SELECT a.id,a.customer_id,a.account_name,a.is_active
      FROM client_accounts a {filters} ORDER BY a.account_name''', tuple(args))
    return [dict(row) for row in rows]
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
    accounts = [a['account_name'].lower() for a in store.all('SELECT account_name FROM client_accounts WHERE client_instance_id=?',(row['client_instance_id'],))]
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
SCHEDULE_COMMANDS = {'/sch': 'sch', '/sch-run': 'sch-run', '/sch-pause': 'sch-pause', '/sch-resume': 'sch-resume'}

def schedule_command(value: str) -> str | None:
    """Recognize only an explicit scheduling command; ordinary text stays ordinary Chat."""
    command = str(value or '').lstrip().split(maxsplit=1)[0].casefold() if str(value or '').strip() else ''
    return SCHEDULE_COMMANDS.get(command)

def scope_wrapped_prompt(prompt, account_context=None, account_permission='read', google_connected=False, client_instance_id=None, account_customer_id=None, continuity='', schedule_action=None, media_instruction=''):
    account_kt_path = f"wiki/{account_customer_id}/KT.md" if account_customer_id else 'wiki/<customer_id>/KT.md'
    kt_guidance = "First search for an existing selected-account artifact/report with ./bob search, resolve the requested period and inspect matching report/source dates, coverage and current account rules. Reuse and link matching current work; do not regenerate merely because the user asks again. For a new investigation or missing evidence, use ./bob brief; its account_rules are authoritative. Do not load the whole wiki. Ask when a material account meaning is ambiguous. Respect explicit campaign exclusions.\n\n" if account_customer_id else ''
    schedule_mode = ''
    if schedule_action:
        action = {'sch':'create a weekly scheduled job', 'sch-run':'run an existing scheduled job now',
                  'sch-pause':'pause an existing scheduled job', 'sch-resume':'resume an existing scheduled job'}[schedule_action]
        schedule_mode = (
            f"This is the explicit /{schedule_action} command. Your sole task is to {action}. "
            "Do not fetch data, inspect Google Ads performance, run an analysis, or use shell commands. "
            "Use only the scheduling MCP tools available in this turn. If the command lacks information "
            "or names several possible jobs, ask one focused clarification and make no change.\n\n"
        )
    return ("You are Bob for this workspace only. Answer only questions tied to this Bob project, Google Ads accounts, "
            "wiki, setup, reporting, analysis, budgets, creatives, or technical work clearly connected to this workspace. "
            f"If the user asks for unrelated general knowledge, reply with {OFF_SCOPE_SENTINEL} followed by one short sentence refusing as out of scope.\n\n"
            "Use registered Bob MCP data tools during normal investigations, including performance, bids and creative diagnoses. Baseline recipes do not restrict follow-up analysis. Materialize only the prepared tables, use the Codex sandbox only for a temporary Pandas analysis in .wings-it, then call the registered verifier before presenting a result. Do not reuse a legacy CLI fetch plan from earlier native-thread context.\n\n"
            "When the user says a previous blocker or code has been fixed, or asks to retry or recheck, verify the affected capability now with its safe registered tool or data check. Do not repeat a prior failure solely from native-thread context.\n\n"
            "Scheduling is available only through explicit /sch commands. When the user message starts with /sch, follow the bob-scheduling skill and use only Bob's typed scheduling tools. Otherwise do not create or manage a schedule. Never create, update, pause, resume, or delete a native Codex, ChatGPT, Page, Space, operating-system cron job, or other external automation.\n\n"
            "Hosted setup is Admin-owned: never ask the user for a Google Ads developer token, customer ID, MCC ID, account name, campaign type, currency, or account configuration. Never run local CLI onboarding. If Google authorization is missing, ask the user to say ‘Set me up again’; the gateway supplies the authorization link.\n\n"
            + schedule_mode + kt_guidance
            + f"Current selected account: {account_context or 'none'}. Account permission: {account_permission}. Google Ads connection: {'connected' if google_connected else 'not connected'}. Saved data and wiki analysis are allowed without a Google connection. Only a deterministic GOOGLE_AUTH_REQUIRED tool error means setup is required. READ permission may analyze data and prepare plans but cannot apply changes; READ & WRITE permission may apply explicitly approved changes. Always answer using this selected account. Ignore account names in the user message; they must not change the selected account and must not trigger an account clarification question.\n\n"
            + continuity + media_instruction
            + 'Verify the claims and outputs that matter to this request using the relevant skill and available tools. Fix recoverable tool failures and recheck. State material uncertainty. Return user-facing Markdown directly; do not add a claims or plans JSON envelope. Never treat tool feedback as approval to execute a change. Keep approval hashes internal; ask the user to approve the displayed changes, not a hash. Link the returned readable proposal/review artifact, never an internal YAML plan. Report partial execution from per-change receipts; held rows do not make successful or unrelated rows stale.\n\n'
            + f"User message:\n{prompt}\n\nAUTHORITATIVE CURRENT ACCOUNT: {account_context or 'none'} ({account_customer_id or 'no customer ID'}). Use this account for every lookup, explanation, and recommendation in this turn. Do not reuse an account name from earlier conversation turns."
            )
def prompt_for_selected_account(store, row, prompt):
    """Prevent account names typed in chat from overriding the UI selection."""
    selected = store.one('SELECT account_name FROM client_accounts WHERE id=? AND client_instance_id=?', (row.get('account_id'), row['client_instance_id'])) if row.get('account_id') else None
    if not selected:
        return prompt
    names = store.all('SELECT account_name FROM client_accounts WHERE client_instance_id=? AND is_active=1 ORDER BY LENGTH(account_name) DESC', (row['client_instance_id'],))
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
def oauth_client_values(payload):
    payload = payload or {}
    block = payload.get('web') or payload.get('installed') or payload
    return str(block.get('client_id','')).strip(), str(block.get('client_secret','')).strip()
def environment_name():
    return os.getenv('BOB_ENVIRONMENT', 'local').strip().lower() or 'local'
def default_base_url():
    return os.getenv('BOB_PUBLIC_BASE_URL', 'http://localhost:8000').rstrip('/')
def redirect_uri():
    return os.getenv('GOOGLE_OAUTH_REDIRECT_URI', f'{default_base_url()}/api/google-ads/oauth/callback')
def global_google_config(store):
    return store.one('SELECT * FROM global_google_configs WHERE environment=?',(environment_name(),))
def configured_redirect_uri(store):
    row=global_google_config(store)
    return row['redirect_uri'] if row and row['redirect_uri'] else redirect_uri()
def client_google_config(store, client_id):
    row=store.one('SELECT * FROM client_google_configs WHERE client_instance_id=?',(client_id,))
    if row:
        config=dict(row)
        if not config.get('mcc_id'):
            client=store.one('SELECT mcc_id,mcc_name FROM client_instances WHERE id=?',(client_id,))
            if client and client['mcc_id']:
                config['mcc_id']=client['mcc_id']
                config['mcc_name']=config.get('mcc_name') or client['mcc_name']
        return config
    return global_google_config(store)
def pkce_challenge(verifier):
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip('=')
def exchange_google_code(code, client_id, client_secret, verifier, redirect_uri):
    body = urlencode({'code':code,'client_id':client_id,'client_secret':client_secret,
                      'redirect_uri':redirect_uri,'grant_type':'authorization_code',
                      'code_verifier':verifier}).encode()
    req = URLRequest(os.getenv('GOOGLE_OAUTH_TOKEN_URL','https://oauth2.googleapis.com/token'), data=body,
                     headers={'Content-Type':'application/x-www-form-urlencoded'}, method='POST')
    try:
        with urlopen(req, timeout=15) as response: return json.loads(response.read().decode())
    except (HTTPError, URLError, TimeoutError, ValueError) as exc:
        raise HTTPException(502, f'Google authorization exchange failed: {exc}') from exc
def create_google_oauth_transaction(store, user, client_instance_id, return_path='/'):
    config=client_google_config(store, client_instance_id)
    if not config: raise HTTPException(409,'Google Ads has not been configured by an admin')
    state=secrets.token_urlsafe(32); verifier=secrets.token_urlsafe(48); created=now(); expires=datetime_plus(10/60)
    store.run('INSERT INTO oauth_transactions VALUES (?,?,?,?,?,?,?,?,?)',(new_id(),user['id'],client_instance_id,hash_code(state),app.state.secrets.put(verifier),return_path or '/',expires,'pending',created))
    query={'client_id':config['oauth_client_id'],'redirect_uri':configured_redirect_uri(store),'response_type':'code','scope':'https://www.googleapis.com/auth/adwords','access_type':'offline','prompt':'consent','state':state,'code_challenge':pkce_challenge(verifier),'code_challenge_method':'S256'}
    return os.getenv('GOOGLE_OAUTH_AUTH_URL','https://accounts.google.com/o/oauth2/v2/auth')+'?'+urlencode(query), expires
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
    for shared in ('data', 'wiki', 'logs', 'validation', 'garf', 'decisions', 'search'):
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
    for name in ('CLAUDE.md', 'SOUL.md', 'pyproject.toml'):
        target = ROOT / name
        if target.exists():
            _replace_runtime_copy(workspace / name, target)
    _replace_runtime_copy(workspace / 'AGENTS.md', ROOT / 'AGENTS.md')
    agents_source = ROOT / '.agents'
    if agents_source.exists():
        _replace_runtime_copy(workspace / '.agents', agents_source)
        hosted_onboarding_skill = workspace / '.agents' / 'skills' / 'bob-accounts'
        if hosted_onboarding_skill.exists():
            shutil.rmtree(hosted_onboarding_skill)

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
def materialize_runtime_accounts(store, user_id, client_instance_id, state_root: Path, read_config_path: Path, account_id=None):
    """Build account context independently from live Google authorization."""
    from lib.bob.platform.goals import account_goals
    # Rebuild the CLI-facing account registry in the conversation-local state
    # root so one web conversation's account choice never mutates another's.
    user=store.one('SELECT role FROM users WHERE id=?',(user_id,))
    account_sql='SELECT id,customer_id,account_name,is_active,primary_goal,currency,campaign_goal_type,creative_lookback_days,creative_min_impressions,cac_ceiling,bid_budget_change_pct,bid_budget_cooldown_days,goals_json FROM client_accounts WHERE client_instance_id=? AND is_active=1'
    account_args=[client_instance_id]
    if not user or user['role']!='admin':
        account_sql+=' AND EXISTS (SELECT 1 FROM user_account_access ua WHERE ua.account_id=client_accounts.id AND ua.user_id=?)'
        account_args.append(user_id)
    account_sql+=' ORDER BY account_name'
    accounts = [dict(row) for row in store.all(account_sql,tuple(account_args))]
    registry = state_root / '.bob' / 'accounts.json'
    registry.parent.mkdir(parents=True, exist_ok=True)
    selected = account_id or (accounts[0]['id'] if accounts else None)
    registry.write_text(json.dumps([{
        'google_ads_customer_id': a['customer_id'],
        'account_name': a['account_name'],
        'active': bool(a['is_active']) and a['id'] == selected,
        'google_ads_read_config_path': str(read_config_path),
    } for i, a in enumerate(accounts)], indent=2) + '\n')
    try: registry.chmod(0o600)
    except OSError: pass
    for account in accounts:
        profile_path = state_root / '.bob' / 'accounts' / str(account['customer_id']) / 'profile.json'
        profile_path.parent.mkdir(parents=True, exist_ok=True)
        profile_path.write_text(json.dumps({
            'google_ads_customer_id': account['customer_id'],
            'account_name': account['account_name'],
            'google_ads_read_config_path': str(read_config_path),
            'primary_goal': account['primary_goal'],
            'currency': account['currency'],
            'campaign_goal_type': account['campaign_goal_type'],
            'creative_lookback_days': account['creative_lookback_days'],
            'creative_min_impressions': account['creative_min_impressions'],
            'cac_ceiling': account['cac_ceiling'],
            'bid_budget_change_pct': account['bid_budget_change_pct'],
            'bid_budget_cooldown_days': account['bid_budget_cooldown_days'],
            'goals': account_goals(dict(account, goals=json.loads(account['goals_json']))),
        }, indent=2) + '\n')
        try: profile_path.chmod(0o600)
        except OSError: pass
    return selected

def runtime_google_config(store, user_id, client_instance_id, state_root: Path, account_id=None):
    config=client_google_config(store, client_instance_id)
    connection=store.one('SELECT * FROM google_ads_connections WHERE user_id=? AND client_instance_id=? AND status="connected"',(user_id,client_instance_id))
    path=state_root / '.bob' / 'runtime' / f'google-ads-{user_id}.yaml'
    # Date resolution, saved-data analysis, and account-scoped instructions
    # must work for a new user before they complete Google OAuth.
    materialize_runtime_accounts(store,user_id,client_instance_id,state_root,path,account_id)
    if not config or not connection:
        path.unlink(missing_ok=True)
        return None
    developer=app.state.secrets.get(config['developer_token_ref'])
    secret=app.state.secrets.get(config['oauth_client_secret_ref'])
    refresh=app.state.secrets.get(connection['refresh_token_ref'])
    path.parent.mkdir(parents=True,exist_ok=True)
    lines=[f'developer_token: {json.dumps(developer)}',f'client_id: {json.dumps(config["oauth_client_id"])}',f'client_secret: {json.dumps(secret)}',f'refresh_token: {json.dumps(refresh)}','use_proto_plus: true']
    if config['mcc_id']: lines.append(f'login_customer_id: {json.dumps(config["mcc_id"])}')
    path.write_text('\n'.join(lines)+'\n')
    try: path.chmod(0o600)
    except OSError: pass
    return str(path)

def runtime_creative_config(store, client_instance_id, state_root: Path):
    config=store.one('SELECT * FROM client_creative_configs WHERE client_instance_id=?',(client_instance_id,))
    path=state_root / '.bob' / 'runtime' / 'creative-provider.json'
    if not config:
        path.unlink(missing_ok=True)
        return None
    try:
        api_key=app.state.secrets.get(config['api_key_ref'])
    except (OSError,ValueError):
        path.unlink(missing_ok=True)
        return None
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps({
        'provider':config['provider'],'api_key':api_key,
    }))
    try: path.chmod(0o600)
    except OSError: pass
    return str(path)

def account_permission(store, user_id, client_instance_id, account_id):
    user = store.one('SELECT * FROM users WHERE id=?', (user_id,))
    if user and user['role'] == 'admin':
        return 'read_write'
    row = store.one('SELECT permission FROM user_account_access WHERE user_id=? AND account_id=?', (user_id, account_id))
    return row['permission'] if row and row['permission'] in {'read', 'read_write'} else 'read'

def can_schedule_account(store, user, account_id):
    if not account_id:
        return False
    if user['role'] == 'admin':
        return True
    row=store.one('SELECT can_schedule FROM user_account_access WHERE user_id=? AND account_id=?',
                  (user['id'],account_id))
    return bool(row and row['can_schedule'])

GOOGLE_SETUP_HANDOFF = "You need to log in to your Google account before I can pull live data. Just say ‘Set me up again.’"
GOOGLE_REAUTH_HANDOFF = "You need to log in to your Google account again. Just say ‘Set me up again.’"
OAUTH_SUCCESS_MESSAGE = "You’re all set, mate. Your Google Ads account is connected. What would you like to check first?"

def hosted_connection_state(store, user, client_instance_id):
    if not client_google_config(store, client_instance_id):
        return 'admin_configuration_required'
    if not store.one('SELECT id FROM client_accounts WHERE client_instance_id=? AND is_active=1',(client_instance_id,)):
        return 'admin_configuration_required'
    if not permitted_accounts(store, user, client_instance_id):
        return 'account_access_required'
    connection=store.one('SELECT status FROM google_ads_connections WHERE user_id=? AND client_instance_id=?',(user['id'],client_instance_id))
    return connection['status'] if connection else 'authorization_required'

def google_auth_handoff(store, user_id, client_instance_id):
    user=store.one('SELECT * FROM users WHERE id=?',(user_id,))
    state=hosted_connection_state(store, user, client_instance_id) if user else 'authorization_required'
    return GOOGLE_REAUTH_HANDOFF if state=='reauth_required' else GOOGLE_SETUP_HANDOFF

def is_google_setup_request(text):
    normalized=re.sub(r'[^a-z0-9]+',' ',text.casefold()).strip()
    return (
        'set me up' in normalized or 'set up' in normalized or normalized in {'setup','onboard me','onboard me bob'}
        or ('connect' in normalized and any(term in normalized for term in ('google','ads','access','account')))
        or ('authoriz' in normalized and any(term in normalized for term in ('google','ads','access','account')))
    )

def hosted_connection_reply(store, user, client_instance_id, return_path):
    state=hosted_connection_state(store, user, client_instance_id)
    if state=='connected':
        return "You’re already connected to Google Ads with your own Google account. Ask me what you’d like to check."
    if state=='admin_configuration_required':
        return "Your Admin needs to configure Google Ads and add an active account for this client before you can connect."
    if state=='account_access_required':
        return "Your Admin needs to grant you access to an active Google Ads account before you can connect."
    url,_=create_google_oauth_transaction(store,user,client_instance_id,return_path)
    return "Righto — open this Google Ads authorization link and sign in with your own Google account:\n\n"+url+"\n\nOnce Google sends you back, I’ll confirm the connection here."
def cookie(response, sid): response.set_cookie('bob_session',sid,httponly=True,secure=os.getenv('BOB_SECURE_COOKIES','0')=='1',samesite='lax',max_age=86400)

@app.get('/')
async def index(): return FileResponse(Path(__file__).with_name('static')/'index.html')
@app.get('/api/health')
async def health(): return {'status':'ok'}
@app.get('/auth/session')
async def session(request: Request):
    row = request.app.state.store.session_user(request.cookies.get('bob_session'))
    if not row: return {'authenticated':False}
    client = membership(request.app.state.store, row, None)
    google_connected = bool(client and request.app.state.store.one('SELECT id FROM google_ads_connections WHERE user_id=? AND client_instance_id=? AND status="connected"',(row['id'],client['client_instance_id'])))
    has_account_access = bool(client and permitted_accounts(request.app.state.store, row, client['client_instance_id']))
    return {'authenticated':True,'user':{'id':row['id'],'identifier':row['email_or_identifier'],'role':row['role'],'status':row['status']},'google_connected':google_connected,'has_account_access':has_account_access,'csrf':row['csrf_token']}
@app.post('/auth/bootstrap')
async def bootstrap(body: Bootstrap, request: Request):
    s=request.app.state.store
    if s.one('SELECT id FROM users LIMIT 1'): raise HTTPException(409,'bootstrap already completed')
    expected=os.getenv('ADMIN_BOOTSTRAP_SECRET')
    if not expected or not secrets.compare_digest(body.secret,expected): raise HTTPException(403,'invalid bootstrap secret')
    uid,cid=new_id(),new_id(); t=now()
    s.run('INSERT INTO users VALUES (?,?,?,?,?,?,?,?)',(uid,body.identifier,hash_password(body.password),'admin','approved',1,t,None))
    s.run('INSERT INTO client_instances (id,slug,display_name,worker_ref,status,created_at) VALUES (?,?,?,?,?,?)',(cid,body.client_name.lower().replace(' ','-'),body.client_name,cid,'active',t))
    s.run('INSERT INTO client_memberships VALUES (?,?,?,?,?,?)',(uid,cid,'admin','approved',uid,t))
    sid,csrf_token=s.create_session(uid); out=JSONResponse({'ok':True,'csrf':csrf_token}); cookie(out,sid); return out
@app.post('/auth/login')
async def login(body: Credentials, request: Request):
    s=request.app.state.store; row=s.one('SELECT * FROM users WHERE email_or_identifier=?',(body.identifier,))
    if not row or not check_password(body.password,row['password_hash']): raise HTTPException(401,'invalid credentials')
    if row['status']=='suspended': raise HTTPException(403,'account suspended')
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
    accounts=s.all('SELECT id FROM client_accounts WHERE client_instance_id=? AND is_active=1',(inv['client_instance_id'],))
    uid=new_id(); t=now()
    # Claim the code before creating the member so only one concurrent request can redeem it.
    claimed=s.run('UPDATE invites SET used_by=COALESCE(used_by,?),used_at=COALESCE(used_at,?),use_count=use_count+1 WHERE id=? AND use_count<max_uses',(uid,t,inv['id']))
    if claimed.rowcount!=1: raise HTTPException(400,'invalid invite')
    s.run('INSERT INTO users VALUES (?,?,?,?,?,?,?,?)',(uid,identifier,hash_password(body.password),'member','approved',0,t,None))
    s.run('INSERT INTO client_memberships VALUES (?,?,?,?,?,?)',(uid,inv['client_instance_id'],'member','approved',inv['created_by'],t))
    for account in accounts:
        s.run('''INSERT INTO user_account_access
          (user_id,account_id,permission,can_schedule,granted_by,created_at)
          VALUES (?,?,?,0,?,?)''',(uid,account['id'],'read',inv['created_by'],t))
    sid,token=s.create_session(uid); out=JSONResponse({'ok':True,'csrf':token,'client_id':client['id'],'client_name':client['display_name'],'account_count':len(accounts),'redirect':'chat'}); cookie(out,sid); return out

@app.post('/api/profile/password')
async def change_password(body: PasswordIn, request: Request):
    user=await csrf(request)
    if len(body.new_password)<12: raise HTTPException(400,'password must be at least 12 characters')
    if not check_password(body.current_password,user['password_hash']): raise HTTPException(403,'current password is incorrect')
    request.app.state.store.run('UPDATE users SET password_hash=?,password_must_change=0 WHERE id=?',(hash_password(body.new_password),user['id'])); return {'ok':True}

@app.get('/api/admin/users')
async def admin_users(request: Request):
    user=await csrf(request)
    if user['role']!='admin': raise HTTPException(403,'admin required')
    client_id=request.query_params.get('client_instance_id')
    if client_id: client_for_user(request.app.state.store,user,client_id)
    return [dict(x) for x in request.app.state.store.all('''SELECT u.id,u.email_or_identifier,u.role,u.status,u.password_must_change,
      u.created_at,u.last_login_at,COALESCE(g.status,'not_connected') google_status
      FROM users u JOIN client_memberships cm ON cm.user_id=u.id
      LEFT JOIN google_ads_connections g ON g.user_id=u.id AND g.client_instance_id=cm.client_instance_id
      WHERE (? IS NULL OR cm.client_instance_id=?) ORDER BY u.created_at''',(client_id,client_id))]

@app.get('/api/admin/codex-sessions')
async def admin_codex_sessions(request: Request):
    user=await csrf(request); s=request.app.state.store
    if user['role']!='admin': raise HTTPException(403,'admin required')
    rows=s.all('''SELECT j.id AS job_id,j.conversation_id,j.status,j.started_at,j.completed_at,j.error,
      j.created_at,j.input_tokens_estimate,j.cached_input_tokens_estimate,j.output_tokens_estimate,
      (SELECT json_extract(je.payload,'$.thread_id') FROM job_events je
       WHERE je.job_id=j.id AND je.event_type='agent' AND json_extract(je.payload,'$.type')='thread.started'
       ORDER BY je.event_id LIMIT 1) AS agent_session_id,
      c.thread_input_tokens_estimate,c.user_id,c.client_instance_id,c.account_id,m.content AS user_prompt,
      u.email_or_identifier AS user_identifier,ci.display_name AS client_name,
      COALESCE(NULLIF(ci.codex_model,''),?) AS model,
      a.account_name,a.customer_id,
      (SELECT json_extract(je.payload,'$.analysis_name') FROM job_events je
       WHERE je.job_id=j.id AND je.event_type='custom_analysis'
       ORDER BY je.event_id LIMIT 1) AS analysis_name,
      (SELECT je.event_type FROM job_events je WHERE je.job_id=j.id ORDER BY je.event_id DESC LIMIT 1) AS last_event_type,
      (SELECT je.payload FROM job_events je WHERE je.job_id=j.id ORDER BY je.event_id DESC LIMIT 1) AS last_event_payload
      FROM jobs j JOIN conversations c ON c.id=j.conversation_id JOIN messages m ON m.id=j.message_id
      JOIN users u ON u.id=c.user_id
      LEFT JOIN client_instances ci ON ci.id=c.client_instance_id
      LEFT JOIN client_accounts a ON a.id=c.account_id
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
        result.append(item)
    return result

@app.get('/api/admin/observability')
async def admin_observability(request: Request):
    user=await csrf(request); s=request.app.state.store
    if user['role']!='admin': raise HTTPException(403,'admin required')
    memory=cgroup_memory_snapshot(); registry=getattr(request.app.state.runner,'process_registry',{})
    active=s.one('''SELECT j.id AS job_id,j.status,j.started_at,j.conversation_id,a.account_name,a.customer_id
      FROM jobs j JOIN conversations c ON c.id=j.conversation_id LEFT JOIN client_accounts a ON a.id=c.account_id
      WHERE j.status IN ('queued','running') ORDER BY j.created_at DESC LIMIT 1''')
    processes=[]; largest=None
    if active and active['job_id'] in registry:
        p=registry[active['job_id']]; processes=process_snapshot(p['pid'],p['process_group_id'],p['started_monotonic']); largest=processes[0] if processes else None
    percent=round(memory['current_bytes']/memory['limit_bytes']*100,1) if memory['current_bytes'] is not None and memory['limit_bytes'] else None
    if memory['oom_kill_count']:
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
    account=store.one('SELECT customer_id FROM client_accounts WHERE id=?',(account_id,)) if account_id else None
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
    if account_id and not s.one('SELECT id FROM client_accounts WHERE id=?',(account_id,)): raise HTTPException(404,'account not found')
    return {'files':explorer_files(kind,client_id,account_id,s),'clients':[dict(r) for r in s.all('SELECT id,display_name FROM client_instances ORDER BY display_name')],'accounts':[dict(r) for r in s.all('SELECT id,client_instance_id,account_name,customer_id FROM client_accounts WHERE is_active=1 ORDER BY account_name')]}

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
          COALESCE(c.mcc_id,gc.mcc_id,'') mcc_id,COALESCE(c.mcc_name,gc.mcc_name,'') mcc_name,
          (SELECT COUNT(*) FROM client_accounts a WHERE a.client_instance_id=c.id) account_count,
          (SELECT COUNT(*) FROM client_memberships m2 WHERE m2.client_instance_id=c.id AND m2.role='member') user_count
          FROM client_instances c LEFT JOIN client_google_configs gc ON gc.client_instance_id=c.id
          ORDER BY c.created_at''')]
    return [dict(x) for x in s.all('''SELECT c.id,c.slug,c.display_name,c.status,c.created_at,c.scheduling_timezone,cm.role,
      COALESCE(c.mcc_id,gc.mcc_id,'') mcc_id,COALESCE(c.mcc_name,gc.mcc_name,'') mcc_name,
      (SELECT COUNT(*) FROM client_accounts a WHERE a.client_instance_id=c.id) account_count,
      (SELECT COUNT(*) FROM client_memberships m2 WHERE m2.client_instance_id=c.id AND m2.role='member') user_count
      FROM client_instances c JOIN client_memberships cm ON cm.client_instance_id=c.id
      LEFT JOIN client_google_configs gc ON gc.client_instance_id=c.id
      WHERE cm.user_id=? AND cm.status="approved" ORDER BY c.created_at''',(user['id'],))]
@app.post('/api/admin/clients')
async def create_client(body: ClientIn, request: Request):
    user=await csrf(request); s=request.app.state.store
    if user['role']!='admin': raise HTTPException(403,'admin required')
    name=body.name.strip(); slug=(body.slug or name).strip().lower().replace(' ','-')
    if not name or not slug or not body.identifier.strip() or len(body.password)<12: raise HTTPException(400,'client name, user identifier, and password (12+ characters) are required')
    if s.one('SELECT id FROM client_instances WHERE slug=?',(slug,)): raise HTTPException(409,'client slug already exists')
    if s.one('SELECT id FROM users WHERE email_or_identifier=?',(body.identifier.strip(),)): raise HTTPException(409,'user identifier already exists')
    normalized_accounts=[]; seen_accounts=set()
    for account in body.accounts:
        customer_id=''.join(ch for ch in account.customer_id if ch.isdigit())
        if len(customer_id)!=10: raise HTTPException(400,'customer ID must contain 10 digits')
        if customer_id in seen_accounts: raise HTTPException(409,'duplicate account customer ID')
        seen_accounts.add(customer_id); normalized_accounts.append((account,customer_id,account_settings(account)))
    scheduling_timezone=validated_scheduling_timezone(body.scheduling_timezone)
    cid,uid=new_id(),new_id(); t=now(); source_config=s.one('''SELECT g.developer_token_ref,g.oauth_client_id,g.oauth_client_secret_ref
      FROM client_google_configs g JOIN client_memberships m ON m.client_instance_id=g.client_instance_id
      WHERE m.user_id=? AND m.role="admin" AND m.status="approved" ORDER BY g.updated_at DESC LIMIT 1''',(user['id'],))
    s.run('''INSERT INTO client_instances
      (id,slug,display_name,worker_ref,status,created_at,mcc_id,mcc_name,codex_model,scheduling_timezone)
      VALUES (?,?,?,?,?,?,?,?,?,?)''',(cid,slug,name,cid,'active',t,(body.mcc_id or '').replace('-',''),body.mcc_name or '',(body.codex_model or '').strip(),scheduling_timezone)); s.run('INSERT INTO client_memberships VALUES (?,?,?,?,?,?)',(user['id'],cid,'admin','approved',user['id'],t)); s.run('INSERT INTO users VALUES (?,?,?,?,?,?,?,?)',(uid,body.identifier.strip(),hash_password(body.password),'member','approved',0,t,None)); s.run('INSERT INTO client_memberships VALUES (?,?,?,?,?,?)',(uid,cid,'member','approved',user['id'],t))
    if source_config: s.run('INSERT INTO client_google_configs (client_instance_id,developer_token_ref,oauth_client_id,oauth_client_secret_ref,mcc_id,mcc_name,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)',(cid,source_config['developer_token_ref'],source_config['oauth_client_id'],source_config['oauth_client_secret_ref'],(body.mcc_id or '').replace('-',''),body.mcc_name or '',t,t))
    for account,customer_id,settings in normalized_accounts:
        if s.one('SELECT id FROM client_accounts WHERE client_instance_id=? AND customer_id=?',(cid,customer_id)): raise HTTPException(409,'duplicate account customer ID')
        account_id=new_id(); s.run('''INSERT INTO client_accounts
          (id,client_instance_id,customer_id,account_name,is_active,created_at,primary_goal,currency,campaign_goal_type,creative_lookback_days,creative_min_impressions,cac_ceiling,bid_budget_change_pct,bid_budget_cooldown_days)
          VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',(account_id,cid,customer_id,(account.account_name or customer_id).strip(),1,t,*settings))
        if account.permission in {'read','read_write'}:
            s.run('''INSERT INTO user_account_access
              (user_id,account_id,permission,can_schedule,granted_by,created_at)
              VALUES (?,?,?,0,?,?)''',(uid,account_id,account.permission,user['id'],t))
    return {'ok':True,'client':{'id':cid,'slug':slug,'display_name':name,'scheduling_timezone':scheduling_timezone},'user':{'id':uid,'identifier':body.identifier.strip()}}
@app.get('/api/admin/clients/{client_id}')
async def admin_client_detail(client_id: str, request: Request):
    user=await csrf(request); s=request.app.state.store; client_for_user(s,user,client_id)
    if user['role']!='admin': raise HTTPException(403,'admin required')
    client=s.one('SELECT * FROM client_instances WHERE id=?',(client_id,))
    if not client: raise HTTPException(404,'client not found')
    cfg=s.one('SELECT mcc_id,mcc_name FROM client_instances WHERE id=?',(client_id,))
    accounts=[dict(x) for x in s.all('SELECT * FROM client_accounts WHERE client_instance_id=? ORDER BY account_name',(client_id,))]
    users=[dict(x) for x in s.all('''SELECT u.id,u.email_or_identifier,u.role,m.status,COALESCE(g.status,'not_connected') google_status
      FROM users u JOIN client_memberships m ON m.user_id=u.id LEFT JOIN google_ads_connections g ON g.user_id=u.id AND g.client_instance_id=m.client_instance_id
      WHERE m.client_instance_id=? AND m.role='member' ORDER BY u.email_or_identifier''',(client_id,))]
    permissions=[dict(x) for x in s.all('''SELECT ua.user_id,ua.account_id,ua.permission,ua.can_schedule FROM user_account_access ua
      JOIN client_accounts a ON a.id=ua.account_id WHERE a.client_instance_id=?''',(client_id,))]
    creative=s.one('SELECT provider FROM client_creative_configs WHERE client_instance_id=?',(client_id,))
    return {'client':dict(client),'config':dict(cfg) if cfg else None,
            'creative_config':{'configured':bool(creative),'provider':creative['provider'] if creative else 'gemini'},
            'accounts':accounts,'users':users,'permissions':permissions}

@app.get('/api/admin/clients/{client_id}/creative-config')
async def get_client_creative_config(client_id: str, request: Request):
    user=await csrf(request); s=request.app.state.store; client_for_user(s,user,client_id)
    if user['role']!='admin': raise HTTPException(403,'admin required')
    row=s.one('SELECT provider FROM client_creative_configs WHERE client_instance_id=?',(client_id,))
    return {'configured':bool(row),'provider':row['provider'] if row else 'gemini'}

@app.put('/api/admin/clients/{client_id}/creative-config')
async def put_client_creative_config(client_id: str, body: CreativeConfigIn, request: Request):
    user=await csrf(request); s=request.app.state.store; client_for_user(s,user,client_id)
    if user['role']!='admin': raise HTTPException(403,'admin required')
    existing=s.one('SELECT * FROM client_creative_configs WHERE client_instance_id=?',(client_id,))
    api_key=body.api_key.strip()
    if not api_key and not existing:
        raise HTTPException(400,'Gemini API key is required')
    key_ref=app.state.secrets.put(api_key) if api_key else existing['api_key_ref']
    created=existing['created_at'] if existing else now(); updated=now()
    s.run('''INSERT INTO client_creative_configs
      (client_instance_id,provider,api_key_ref,image_model,created_at,updated_at)
      VALUES (?,"gemini",?,'',?,?) ON CONFLICT(client_instance_id) DO UPDATE SET
      provider="gemini",api_key_ref=excluded.api_key_ref,image_model='',updated_at=excluded.updated_at''',
      (client_id,key_ref,created,updated))
    return {'configured':True,'provider':'gemini'}
@app.post('/api/admin/clients/{client_id}/accounts')
async def add_client_account(client_id: str, body: AccountIn, request: Request):
    user=await csrf(request); s=request.app.state.store; client_for_user(s,user,client_id)
    if user['role']!='admin': raise HTTPException(403,'admin required')
    customer_id=''.join(ch for ch in body.customer_id if ch.isdigit())
    if len(customer_id)!=10: raise HTTPException(400,'customer ID must contain 10 digits')
    if s.one('SELECT id FROM client_accounts WHERE client_instance_id=? AND customer_id=?',(client_id,customer_id)): raise HTTPException(409,'account already exists')
    settings=account_settings(body); aid=new_id(); t=now()
    s.run('''INSERT INTO client_accounts
      (id,client_instance_id,customer_id,account_name,is_active,created_at,primary_goal,currency,campaign_goal_type,creative_lookback_days,creative_min_impressions,cac_ceiling,bid_budget_change_pct,bid_budget_cooldown_days)
      VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',(aid,client_id,customer_id,(body.account_name or customer_id).strip(),1,t,*settings))
    return {'ok':True,'account':{'id':aid,'customer_id':customer_id,'account_name':body.account_name or customer_id}}
class ClientUpdateIn(BaseModel):
    name: str; slug: str; mcc_name: str | None = None; mcc_id: str | None = None; codex_model: str | None = None
    scheduling_timezone: str | None = None
@app.patch('/api/admin/clients/{client_id}')
async def update_client(client_id: str, body: ClientUpdateIn, request: Request):
    user=await csrf(request); s=request.app.state.store; client_for_user(s,user,client_id)
    if user['role']!='admin': raise HTTPException(403,'admin required')
    name=body.name.strip(); slug=body.slug.strip().lower().replace(' ','-'); mcc_id=''.join(ch for ch in (body.mcc_id or '') if ch.isdigit())
    existing=s.one('SELECT scheduling_timezone FROM client_instances WHERE id=?',(client_id,))
    if not existing: raise HTTPException(404,'client not found')
    scheduling_timezone=validated_scheduling_timezone(
        body.scheduling_timezone if body.scheduling_timezone is not None else existing['scheduling_timezone'])
    if not name or not slug: raise HTTPException(400,'client name and slug are required')
    if len(mcc_id) not in {0,9,10}: raise HTTPException(400,'MCC ID must contain 9 or 10 digits')
    if s.one('SELECT id FROM client_instances WHERE slug=? AND id<>?',(slug,client_id)): raise HTTPException(409,'client slug already exists')
    s.run('''UPDATE client_instances SET display_name=?,slug=?,mcc_id=?,mcc_name=?,codex_model=?,
      scheduling_timezone=? WHERE id=?''',(name,slug,mcc_id,body.mcc_name or '',(body.codex_model or '').strip(),scheduling_timezone,client_id))
    if s.one('SELECT client_instance_id FROM client_google_configs WHERE client_instance_id=?',(client_id,)):
        s.run('UPDATE client_google_configs SET mcc_id=?,mcc_name=?,updated_at=? WHERE client_instance_id=?',(mcc_id,body.mcc_name or '',now(),client_id))
    return {'ok':True,'client_id':client_id,'display_name':name,'slug':slug,'mcc_id':mcc_id,'mcc_name':body.mcc_name or '',
            'scheduling_timezone':scheduling_timezone}
class AccountUpdateIn(BaseModel):
    account_name: str = ''
    customer_id: str
    is_active: bool = True
    primary_goal: str = 'in_app_conversions'
    currency: str = ''
    creative_lookback_days: int = 15
    creative_min_impressions: int = 50000
    cac_ceiling: float = 200
    bid_budget_change_pct: float = 10
    bid_budget_cooldown_days: int = 14
@app.patch('/api/admin/clients/{client_id}/accounts/{account_id}')
async def update_client_account(client_id: str, account_id: str, body: AccountUpdateIn, request: Request):
    user=await csrf(request); s=request.app.state.store; client_for_user(s,user,client_id)
    if user['role']!='admin': raise HTTPException(403,'admin required')
    customer_id=''.join(ch for ch in body.customer_id if ch.isdigit())
    account=s.one('SELECT * FROM client_accounts WHERE id=? AND client_instance_id=?',(account_id,client_id))
    if not account: raise HTTPException(404,'account not found')
    if len(customer_id)!=10: raise HTTPException(400,'customer ID must contain 10 digits')
    if s.one('SELECT id FROM client_accounts WHERE client_instance_id=? AND customer_id=? AND id<>?',(client_id,customer_id,account_id)): raise HTTPException(409,'account customer ID already exists')
    supplied = body.model_fields_set
    merged = dict(account)
    merged.update(body.model_dump(exclude_unset=True))
    body = AccountUpdateIn(**{key: merged[key] for key in AccountUpdateIn.model_fields})
    name=body.account_name.strip() or customer_id
    settings=account_settings(body)
    from lib.bob.platform.goals import account_goals, APPROACH_FIELDS
    goals = account_goals(dict(account, goals=json.loads(account['goals_json'])))
    for key, (legacy, _) in APPROACH_FIELDS.items():
        if legacy in supplied:
            goals['usual_approach'][key] = merged[legacy]
    s.run('''UPDATE client_accounts SET account_name=?,customer_id=?,is_active=?,primary_goal=?,currency=?,campaign_goal_type=?,creative_lookback_days=?,creative_min_impressions=?,cac_ceiling=?,bid_budget_change_pct=?,bid_budget_cooldown_days=?,goals_json=? WHERE id=?''',(name,customer_id,int(body.is_active),*settings,json.dumps(goals),account_id))
    return {'ok':True,'account_id':account_id,'account_name':name,'customer_id':customer_id,'is_active':body.is_active,**dict(zip(('primary_goal','currency','campaign_goal_type','creative_lookback_days','creative_min_impressions','cac_ceiling','bid_budget_change_pct','bid_budget_cooldown_days'),settings))}
class GoalsIn(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    objective: str = ''
    targets: dict[str, float] = {}
    usual_approach: dict[str, float | None] = {}
    priority_order: list[str] = []
    budget_envelope: dict[str, float] = {}
    risk_constraints: list[str] = []
    excluded_entities: list[str] = []
    protected_names: list[str] = []
    review_date: str | None = None

@app.put('/api/admin/clients/{client_id}/accounts/{account_id}/goals')
async def save_account_goals(client_id: str, account_id: str, body: GoalsIn, request: Request):
    user = await csrf(request)
    if user['role'] != 'admin':
        raise HTTPException(403, 'admin required')
    store = request.app.state.store
    account = store.one('SELECT * FROM client_accounts WHERE id=? AND client_instance_id=?', (account_id, client_id))
    if not account:
        raise HTTPException(404, 'account not found')
    if set(body.usual_approach) - {'cac_reference', 'typical_change_pct', 'preferred_wait_days'}:
        raise HTTPException(400, 'unknown usual approach field')
    if any(value < 0 for value in (*body.targets.values(), *body.budget_envelope.values(),
                                   *(v for v in body.usual_approach.values() if v is not None))):
        raise HTTPException(400, 'targets and budget values must be nonnegative')
    if body.review_date:
        try:
            datetime.strptime(body.review_date, '%Y-%m-%d')
        except ValueError:
            raise HTTPException(400, 'review date must be YYYY-MM-DD')
    goals = body.model_dump()
    if 'usual_approach' not in body.model_fields_set:
        from lib.bob.platform.goals import account_goals
        goals['usual_approach'] = account_goals(dict(account, goals=json.loads(account['goals_json'])))['usual_approach']
    store.run('UPDATE client_accounts SET goals_json=? WHERE id=?', (json.dumps(goals), account_id))
    return {'ok': True, 'goals': goals}

class UserCreateIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    identifier: str
    password: str
    status: str = 'approved'
@app.post('/api/admin/clients/{client_id}/users')
async def add_client_user(client_id: str, body: UserCreateIn, request: Request):
    admin=await csrf(request); s=request.app.state.store; client_for_user(s,admin,client_id)
    if admin['role']!='admin': raise HTTPException(403,'admin required')
    identifier=body.identifier.strip()
    if not identifier or len(body.password)<12: raise HTTPException(400,'identifier and password (12+ characters) are required')
    if body.status not in {'approved','waitlisted'}: raise HTTPException(400,'invalid user status')
    existing=s.one('SELECT * FROM users WHERE email_or_identifier=?',(identifier,))
    t=now()
    if existing:
        if s.one('SELECT 1 FROM client_memberships WHERE user_id=?',(existing['id'],)):
            raise HTTPException(409,'user identifier already exists')
        uid=existing['id']
        s.run('UPDATE users SET password_hash=?,password_must_change=0 WHERE id=?',(hash_password(body.password),uid))
    else:
        uid=new_id(); s.run('INSERT INTO users VALUES (?,?,?,?,?,?,?,?)',(uid,identifier,hash_password(body.password),'member','approved',0,t,None))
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
@app.post('/api/admin/clients/{client_id}/users/{uid}/google-ads/reauth')
async def require_user_google_reauth(client_id: str, uid: str, request: Request):
    admin=await csrf(request); s=request.app.state.store; client_for_user(s,admin,client_id)
    if admin['role']!='admin': raise HTTPException(403,'admin required')
    member=s.one('SELECT role FROM client_memberships WHERE user_id=? AND client_instance_id=?',(uid,client_id))
    if not member or member['role']!='member': raise HTTPException(404,'client user not found')
    connection=s.one('SELECT id FROM google_ads_connections WHERE user_id=? AND client_instance_id=?',(uid,client_id))
    if not connection: raise HTTPException(409,'user has no Google Ads connection to renew')
    s.run('UPDATE google_ads_connections SET status="reauth_required",last_error="Reauthorization requested by an administrator",updated_at=? WHERE id=?',(now(),connection['id']))
    return {'ok':True,'user_id':uid,'google_status':'reauth_required'}
@app.delete('/api/admin/clients/{client_id}/users/{uid}')
async def remove_client_user(client_id: str, uid: str, request: Request):
    admin=await csrf(request); s=request.app.state.store; client_for_user(s,admin,client_id)
    if admin['role']!='admin': raise HTTPException(403,'admin required')
    target=s.one('SELECT * FROM users WHERE id=?',(uid,)); member=s.one('SELECT * FROM client_memberships WHERE user_id=? AND client_instance_id=?',(uid,client_id))
    if not target or target['role']=='admin' or not member: raise HTTPException(404,'client user not found')
    s.run('DELETE FROM user_account_access WHERE user_id=? AND account_id IN (SELECT id FROM client_accounts WHERE client_instance_id=?)',(uid,client_id))
    s.run('DELETE FROM client_memberships WHERE user_id=? AND client_instance_id=?',(uid,client_id))
    if not s.one('SELECT 1 FROM client_memberships WHERE user_id=?',(uid,)): s.run('DELETE FROM users WHERE id=?',(uid,))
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
    target=s.one('SELECT id FROM users WHERE id=?',(uid,))
    if not target: raise HTTPException(404,'user not found')
    if len(body.password)<12: raise HTTPException(400,'password must be at least 12 characters')
    s.run('UPDATE users SET password_hash=?,password_must_change=0 WHERE id=?',(hash_password(body.password),uid))
    return {'ok':True,'user_id':uid}

@app.post('/api/admin/google-ads/config')
async def save_google_config(body: GoogleConfigIn, request: Request):
    user=await csrf(request); s=request.app.state.store
    client_id=body.client_instance_id or client_for_user(s,user)
    if user['role']!='admin':
        raise HTTPException(403,'admin required')
    oauth_id, oauth_secret = oauth_client_values(body.oauth_client_json)
    oauth_id = body.client_id or oauth_id; oauth_secret = body.client_secret or oauth_secret
    if not body.developer_token.strip() or not oauth_id or not oauth_secret:
        raise HTTPException(400,'developer token and OAuth client credentials are required')
    t=now(); env=environment_name(); existing_global=global_google_config(s)
    dev_ref=app.state.secrets.put(body.developer_token.strip())
    secret_ref=app.state.secrets.put(oauth_secret)
    saved_base_url=(body.base_url or default_base_url()).strip().rstrip('/')
    saved_redirect=(body.redirect_uri or f'{saved_base_url}/api/google-ads/oauth/callback').strip()
    if existing_global:
        s.run('UPDATE global_google_configs SET developer_token_ref=?,oauth_client_id=?,oauth_client_secret_ref=?,base_url=?,redirect_uri=?,updated_at=? WHERE environment=?',(dev_ref,oauth_id,secret_ref,saved_base_url,saved_redirect,t,env))
    else:
        s.run('INSERT INTO global_google_configs (environment,developer_token_ref,oauth_client_id,oauth_client_secret_ref,base_url,redirect_uri,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)',(env,dev_ref,oauth_id,secret_ref,saved_base_url,saved_redirect,t,t))
    existing=s.one('SELECT * FROM client_google_configs WHERE client_instance_id=?',(client_id,))
    mcc_id=(body.mcc_id or '').replace('-',''); mcc_name=body.mcc_name or ''
    if existing:
        s.run('UPDATE client_google_configs SET developer_token_ref=?,oauth_client_id=?,oauth_client_secret_ref=?,mcc_id=?,mcc_name=?,updated_at=? WHERE client_instance_id=?',(dev_ref,oauth_id,secret_ref,mcc_id,mcc_name,t,client_id))
    else:
        s.run('INSERT INTO client_google_configs (client_instance_id,developer_token_ref,oauth_client_id,oauth_client_secret_ref,mcc_id,mcc_name,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)',(client_id,dev_ref,oauth_id,secret_ref,mcc_id,mcc_name,t,t))
    return {'ok':True,'client_instance_id':client_id,'environment':env,'oauth_client_id':oauth_id,'base_url':saved_base_url,'redirect_uri':saved_redirect,'mcc_id':mcc_id or None}

@app.get('/api/admin/google-ads/config')
async def get_google_config(request: Request):
    user=await csrf(request); s=request.app.state.store; client_id=request.query_params.get('client_instance_id')
    if user['role']!='admin': raise HTTPException(403,'admin required')
    if client_id: client_for_user(s,user,client_id)
    row=global_google_config(s); client=s.one('SELECT client_instance_id,mcc_id,mcc_name,created_at,updated_at FROM client_google_configs WHERE client_instance_id=?',(client_id,)) if client_id else None
    return {'configured':bool(row),'environment':environment_name(),'oauth_client_id':row['oauth_client_id'] if row else None,'base_url':row['base_url'] if row else default_base_url(),'redirect_uri':row['redirect_uri'] if row else redirect_uri(),'client':dict(client) if client else None}
@app.post('/api/admin/google-ads/test')
async def test_google_config(request: Request):
    user=await csrf(request); s=request.app.state.store
    if user['role']!='admin': raise HTTPException(403,'admin required')
    config=global_google_config(s)
    if not config: return {'status':'not_configured','checks':[],'message':'Configure the Bob Google Ads application first.'}
    checks=[{'name':'OAuth client configured','ok':bool(config['oauth_client_id'] and config['oauth_client_secret_ref'])},{'name':'Redirect URI configured','ok':bool(config['redirect_uri'])},{'name':'Authorization URL ready','ok':True},{'name':'Developer token present','ok':bool(config['developer_token_ref'])}]
    return {'status':'ready_for_user_authorization','checks':checks,'message':'Ready for a client user to authorize Google Ads.'}

@app.post('/api/admin/users/{uid}/accounts/{account_id}/grant')
async def grant_account(uid: str, account_id: str, body: AccountPermissionIn, request: Request):
    admin=await csrf(request); s=request.app.state.store
    if admin['role']!='admin': raise HTTPException(403,'admin required')
    account=s.one('SELECT * FROM client_accounts WHERE id=?',(account_id,)); target=s.one('SELECT * FROM users WHERE id=?',(uid,))
    if not account or not target: raise HTTPException(404,'user or account not found')
    if not membership(s,admin,account['client_instance_id']) or not membership(s,target,account['client_instance_id']): raise HTTPException(403,'client membership required')
    if body.permission not in {'read','read_write'}: raise HTTPException(400,'permission must be read or read_write')
    current=s.one('SELECT can_schedule FROM user_account_access WHERE user_id=? AND account_id=?',(uid,account_id))
    can_schedule=int(body.can_schedule) if body.can_schedule is not None else int(current['can_schedule']) if current else 0
    s.run('''INSERT INTO user_account_access
      (user_id,account_id,permission,can_schedule,granted_by,created_at)
      VALUES (?,?,?,?,?,?) ON CONFLICT(user_id,account_id) DO UPDATE SET
      permission=excluded.permission,can_schedule=excluded.can_schedule,
      granted_by=excluded.granted_by,created_at=excluded.created_at''',
      (uid,account_id,body.permission,can_schedule,admin['id'],now()))
    return {'ok':True,'user_id':uid,'account_id':account_id,'permission':body.permission,'can_schedule':bool(can_schedule)}

@app.post('/api/admin/users/{uid}/accounts/{account_id}/revoke')
async def revoke_account(uid: str, account_id: str, request: Request):
    admin=await csrf(request); s=request.app.state.store
    if admin['role']!='admin': raise HTTPException(403,'admin required')
    account=s.one('SELECT * FROM client_accounts WHERE id=?',(account_id,))
    if not account or not membership(s,admin,account['client_instance_id']): raise HTTPException(404,'account not found')
    s.run('DELETE FROM user_account_access WHERE user_id=? AND account_id=?',(uid,account_id)); return {'ok':True}

@app.get('/api/admin/accounts')
async def admin_accounts(request: Request):
    user=await csrf(request); s=request.app.state.store
    if user['role']!='admin': raise HTTPException(403,'admin required')
    client_id=client_for_user(s,user)
    accounts=s.all('SELECT id,customer_id,account_name,is_active FROM client_accounts WHERE client_instance_id=? ORDER BY customer_id',(client_id,))
    result=[]
    for account in accounts:
        grants=s.all('''SELECT u.id user_id,u.email_or_identifier,ua.permission FROM user_account_access ua
          JOIN users u ON u.id=ua.user_id WHERE ua.account_id=? ORDER BY u.email_or_identifier''',(account['id'],))
        item=dict(account); item['grants']=[dict(g) for g in grants]; result.append(item)
    return result

@app.get('/api/admin/codex-sessions/{jid}/conversation')
async def admin_codex_session_conversation(jid: str, request: Request):
    user=await csrf(request); s=request.app.state.store
    if user['role']!='admin': raise HTTPException(403,'admin required')
    row=s.one('''SELECT j.id AS job_id,c.id AS conversation_id,c.title,u.email_or_identifier AS user_identifier,
      ci.display_name AS client_name,a.account_name,a.customer_id
      FROM jobs j JOIN conversations c ON c.id=j.conversation_id JOIN users u ON u.id=c.user_id
      LEFT JOIN client_instances ci ON ci.id=c.client_instance_id LEFT JOIN client_accounts a ON a.id=c.account_id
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

@app.post('/api/google-ads/oauth/start')
async def google_oauth_start(request: Request):
    user=await csrf(request); s=request.app.state.store
    client_id=client_for_user(s,user,request.query_params.get('client_instance_id'))
    authorization_url,expires=create_google_oauth_transaction(s,user,client_id,request.query_params.get('return_path','/'))
    return {'authorization_url':authorization_url,'expires_at':expires}

def oauth_return_conversation(store, transaction):
    query=dict(parse_qsl(urlsplit(transaction['return_path'] or '/').query,keep_blank_values=True))
    conversation_id=query.get('conversation')
    if not conversation_id:
        return None
    return store.one('SELECT id FROM conversations WHERE id=? AND user_id=? AND client_instance_id=?',(
        conversation_id,transaction['user_id'],transaction['client_instance_id']))

@app.get('/api/google-ads/oauth/callback')
async def google_oauth_callback(code: str | None = None, state: str | None = None, error: str | None = None, request: Request = None):
    if not state: return RedirectResponse(url='/?google_auth=failed', status_code=303)
    s=request.app.state.store; tx=s.one('SELECT * FROM oauth_transactions WHERE state_hash=? AND status="pending"',(hash_code(state),))
    if not tx or tx['expires_at'] < now(): return RedirectResponse(url='/?google_auth=failed', status_code=303)
    def result(status):
        path=tx['return_path'] or '/'; parts=urlsplit(path); query=dict(parse_qsl(parts.query,keep_blank_values=True)); query['google_auth']=status
        return RedirectResponse(url=urlunsplit(('', '', parts.path or '/', urlencode(query), '')), status_code=303)
    if error: s.run('UPDATE oauth_transactions SET status="failed" WHERE id=?',(tx['id'],)); return result('failed')
    if not code: s.run('UPDATE oauth_transactions SET status="failed" WHERE id=?',(tx['id'],)); return result('failed')
    config=client_google_config(s,tx['client_instance_id'])
    try:
        if not config: raise HTTPException(503,'Google Ads application is not configured')
        token=exchange_google_code(code,config['oauth_client_id'],app.state.secrets.get(config['oauth_client_secret_ref']),app.state.secrets.get(tx['pkce_verifier_ref']),configured_redirect_uri(s))
    except Exception as exc:
        s.run('UPDATE oauth_transactions SET status="failed" WHERE id=?',(tx['id'],)); runtime_log('oauth_failed',user_id=tx['user_id'],client_instance_id=tx['client_instance_id'],error_type=type(exc).__name__); return result('failed')
    refresh=token.get('refresh_token')
    if not refresh: s.run('UPDATE oauth_transactions SET status="failed" WHERE id=?',(tx['id'],)); return result('failed')
    existing=s.one('SELECT id FROM google_ads_connections WHERE user_id=? AND client_instance_id=?',(tx['user_id'],tx['client_instance_id']))
    ref=app.state.secrets.put(refresh); t=now()
    if existing: s.run('UPDATE google_ads_connections SET refresh_token_ref=?,scopes=?,status="connected",last_error=NULL,last_verified_at=?,updated_at=? WHERE id=?',(ref,token.get('scope','https://www.googleapis.com/auth/adwords'),t,t,existing['id']))
    else: s.run('INSERT INTO google_ads_connections VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',(new_id(),tx['user_id'],tx['client_instance_id'],None,None,ref,token.get('scope','https://www.googleapis.com/auth/adwords'),'connected',t,None,t,t))
    s.run('UPDATE oauth_transactions SET status="consumed" WHERE id=?',(tx['id'],))
    conversation=oauth_return_conversation(s,tx)
    if conversation:
        s.run('INSERT INTO messages VALUES (?,?,?,?,?,?)',(new_id(),conversation['id'],'assistant',OAUTH_SUCCESS_MESSAGE,'completed',now()))
        s.run('UPDATE conversations SET last_activity_at=? WHERE id=?',(now(),conversation['id']))
    return result('success')

def datetime_plus(hours):
    from datetime import datetime,timedelta,timezone
    return (datetime.now(timezone.utc)+timedelta(hours=hours)).isoformat()
async def conversation(request, cid):
    user=await current_user(request); row=request.app.state.store.one('SELECT * FROM conversations WHERE id=?',(cid,))
    if not row or row['user_id']!=user['id'] or not membership(request.app.state.store,user,row['client_instance_id']): raise HTTPException(404,'conversation not found')
    return user,row
@app.get('/api/conversations')
async def conversations(request: Request):
    user=await current_user(request); rows=request.app.state.store.all('SELECT * FROM conversations WHERE user_id=? ORDER BY last_activity_at DESC',(user['id'],)); return [dict(x) for x in rows]

def create_account_conversation(store, user, client_instance_id, account_id):
    """Create the durable, account-bound shell for one user's Bob conversation."""
    cid=new_id(); t=now()
    store.run('''INSERT INTO conversations
      (id,user_id,client_instance_id,account_id,agent_backend,agent_session_id,workspace_id,title,created_at,last_activity_at)
      VALUES (?,?,?,?,?,?,?,?,?,?)''',(cid,user['id'],client_instance_id,account_id,'codex',None,cid,'New conversation',t,t))
    return {'id':cid,'account_id':account_id}

@app.post('/api/conversations')
async def create_conversation(request: Request):
    user=await csrf(request); s=request.app.state.store; m=membership(s,user)
    if not m: raise HTTPException(403,'no client access')
    accounts = permitted_accounts(s, user, m['client_instance_id'])
    account_id = accounts[0]['id'] if accounts else None
    created = create_account_conversation(s, user, m['client_instance_id'], account_id)
    packages = [] if accounts else package_chat.picker_entries(s, user, m['client_instance_id'])
    if packages:
        resource_id = package_chat.res.parse_picker_id(packages[0]['id'])
        s.run('UPDATE conversations SET resource_id=? WHERE id=?', (resource_id, created['id']))
        created['resource_id'] = resource_id
    return created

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

def insert_user_message(store, conversation_id, content, assets):
    message_id=new_id(); created=now()
    store.run('INSERT INTO messages VALUES (?,?,?,?,?,?)',(
        message_id,conversation_id,'user',content,'completed',created))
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

async def generated_chat_assets(store, text, workspace, row):
    """Persist one safe, job-local media result as an assistant attachment."""
    match=_CHAT_MEDIA_MARKER.search(text)
    clean=_CHAT_MEDIA_MARKER.sub('',text).strip()
    if not match:
        return clean,[]
    media_root=(workspace/'.chat-media').resolve()
    name=match.group(1)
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
        return f'{clean}\n\nThe generated media could not be attached.',[]
    store.run('''INSERT INTO client_assets
      (id,client_instance_id,uploader_user_id,original_name,media_type,size_bytes,sha256,storage_relpath,created_at)
      VALUES (?,?,?,?,?,?,?,?,?)''',(
        asset_id,row['client_instance_id'],row['user_id'],stored.original_name,stored.media_type,
        stored.size_bytes,stored.sha256,stored.storage_relpath,now(),
    ))
    return clean,[store.one('SELECT * FROM client_assets WHERE id=?',(asset_id,))]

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
        target=target_dir/f'original{source.suffix.lower()}'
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

@app.get('/api/accounts')
async def user_accounts(request: Request):
    user=await current_user(request); s=request.app.state.store; client=membership(s,user)
    if not client: raise HTTPException(403,'no client access')
    return permitted_accounts(s, user, client['client_instance_id'])+package_chat.picker_entries(s, user, client['client_instance_id'])

@app.post('/api/conversations/{cid}/account')
async def select_conversation_account(cid: str, body: AccountSelectIn, request: Request):
    user,row=await conversation(request,cid); s=request.app.state.store
    resource_id=package_chat.res.parse_picker_id(body.account_id)
    if resource_id:
        try: package_chat.permitted_resource(s,user,row['client_instance_id'],resource_id)
        except package_chat.res.AccessError: raise HTTPException(404,'account not found') from None
    else:
        account=next((account for account in permitted_accounts(s, user, row['client_instance_id']) if account['id']==body.account_id), None)
        if not account: raise HTTPException(404,'account not found')
    active=s.one('SELECT id FROM jobs WHERE conversation_id=? AND status IN ("queued","running") ORDER BY created_at DESC LIMIT 1',(cid,))
    if active:
        raise HTTPException(409,'Bob is still working on this conversation. Stop or wait for the current job before changing accounts.')
    if resource_id:
        target=s.one('''SELECT id FROM conversations WHERE user_id=? AND client_instance_id=? AND resource_id=?
          ORDER BY last_activity_at DESC LIMIT 1''',(user['id'],row['client_instance_id'],resource_id))
        created=target is None
        if created:
            target=create_account_conversation(s,user,row['client_instance_id'],None)
            s.run('UPDATE conversations SET resource_id=? WHERE id=?',(resource_id,target['id']))
        return {'ok':True,'account_id':body.account_id,'conversation_id':target['id'],'created':created}
    target=s.one('''SELECT id FROM conversations
      WHERE user_id=? AND client_instance_id=? AND account_id=?
      ORDER BY last_activity_at DESC LIMIT 1''',(user['id'],row['client_instance_id'],body.account_id))
    created=target is None
    if created:
        target=create_account_conversation(s,user,row['client_instance_id'],body.account_id)
    return {'ok':True,'account_id':body.account_id,'conversation_id':target['id'],'created':created}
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
    if not row.get('account_id') and not row.get('resource_id'):
        available=permitted_accounts(s,user,row['client_instance_id'])
        if len(available)==1:
            row['account_id']=available[0]['id']
            s.run('UPDATE conversations SET account_id=?,last_activity_at=? WHERE id=?',(row['account_id'],now(),cid))
    active = s.one('SELECT id FROM jobs WHERE conversation_id=? AND status IN ("queued","running") ORDER BY created_at DESC LIMIT 1',(cid,))
    if active:
        raise HTTPException(409, 'Bob is still working on this conversation. Please wait for the current job or stop it before sending another prompt.')
    assets=validated_message_assets(s,user,row,body.attachment_ids)
    command=schedule_command(body.content)
    if is_google_setup_request(body.content) and not row.get('resource_id'):
        mid,_=insert_user_message(s,cid,body.content,assets)
        reply=hosted_connection_reply(s,user,row['client_instance_id'],f'/?conversation={cid}')
        s.run('INSERT INTO messages VALUES (?,?,?,?,?,?)',(new_id(),cid,'assistant',reply,'completed',now()))
        return {'job_id':None,'message_id':mid,'immediate_response':reply}
    connection=s.one('SELECT status FROM google_ads_connections WHERE user_id=? AND client_instance_id=?',(user['id'],row['client_instance_id']))
    allowed,_reason = is_obviously_bob_scope(s, row, body.content)
    if not allowed and not assets:
        mid,_=insert_user_message(s,cid,body.content,assets)
        s.run('INSERT INTO messages VALUES (?,?,?,?,?,?)',(new_id(),cid,'assistant',OFF_SCOPE_REPLY,'completed',now()))
        return {'job_id':None,'message_id':mid,'immediate_response':OFF_SCOPE_REPLY}
    # Serialize only within one conversation. Different conversations get
    # isolated runtime state and may run concurrently.
    lock=app.state.locks.setdefault(cid,asyncio.Lock())
    if lock.locked(): raise HTTPException(409,'conversation is busy')
    mid,t=insert_user_message(s,cid,body.content,assets); jid=new_id(); s.run('''INSERT INTO jobs
      (id,conversation_id,message_id,status,error,started_at,completed_at,created_at)
      VALUES (?,?,?,?,?,?,?,?)''',(jid,cid,mid,'queued',None,None,None,t)); runtime_log('job_queued',job_id=jid,conversation_id=cid,user_id=row['user_id'],client_instance_id=row['client_instance_id'],account_id=row.get('account_id'),schedule_action=command); asyncio.create_task(run_job(request.app,jid,cid,body.content,row,lock,schedule_action=command)); return {'job_id':jid,'message_id':mid}

def scheduled_run_for_job(store, job_id):
    row=store.one('SELECT * FROM scheduled_runs WHERE job_id=?',(job_id,))
    return dict(row) if row else None

def scheduled_artifact(store, job_id, selected_account, final):
    run=scheduled_run_for_job(store,job_id)
    if not run or not selected_account:
        return final,None
    marker=re.search(r'\[\[artifact:([^|\]]+)(?:\|[^\]]*)?\]\]',final)
    if marker:
        return final,marker.group(1)
    task=store.one('SELECT * FROM scheduled_tasks WHERE id=?',(run['task_id'],))
    if not task:
        return final,None
    customer=''.join(ch for ch in selected_account['customer_id'] if ch.isdigit())
    stamp=datetime.fromisoformat(run['scheduled_for']).astimezone(ZoneInfo(task['timezone'])).strftime('%Y-%m-%d')
    relative=f'Scheduled/{task["id"]}/{stamp}-{run["id"][:8]}.md'
    path=STATE_ROOT/'wiki'/customer/relative
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(f'# {task["title"]} — {stamp}\n\n{final.strip()}\n',encoding='utf-8')
    marker=f'[[artifact:wiki/{customer}/{relative}|{task["title"]} — {stamp}]]'
    return f'{final.rstrip()}\n\n{marker}',f'wiki/{customer}/{relative}'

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

async def dispatch_scheduled_task(app_instance, task, run):
    s=app_instance.state.store; repo=ScheduleRepository(s)
    user=s.one('SELECT * FROM users WHERE id=? AND status="approved"',(task['owner_user_id'],))
    account=s.one('SELECT * FROM client_accounts WHERE id=? AND client_instance_id=? AND is_active=1',
                  (task['account_id'],task['client_instance_id']))
    if not user or not membership(s,user,task['client_instance_id']):
        return fail_scheduled_dispatch(app_instance,task,run,
            'I couldn’t run this job because its owner no longer has access. Ask your Admin to review it.',
            'owner_access')
    if not account or not can_schedule_account(s,user,task['account_id']):
        return fail_scheduled_dispatch(app_instance,task,run,
            'I couldn’t run this job because scheduling or account access was removed. Ask your Admin to review it.',
            'account_access')
    if hosted_connection_state(s,user,task['client_instance_id'])!='connected':
        return fail_scheduled_dispatch(app_instance,task,run,google_auth_handoff(
            s,user['id'],task['client_instance_id']),'google_authorization')
    row=s.one('SELECT * FROM conversations WHERE id=? AND user_id=?',
              (task['conversation_id'],task['owner_user_id']))
    if not row:
        return fail_scheduled_dispatch(app_instance,task,run,
            'I couldn’t run this job because its Chat is no longer available.','conversation_missing')
    row=dict(row); local=datetime.fromisoformat(run['scheduled_for']).astimezone(ZoneInfo(task['timezone']))
    visible=f"SCHEDULED · {local.strftime('%A %I:%M %p').upper()}\n\n{task['prompt']}"
    message_id,created=insert_user_message(s,row['id'],visible,[]); job_id=new_id()
    s.run('''INSERT INTO jobs
      (id,conversation_id,message_id,status,error,started_at,completed_at,created_at)
      VALUES (?,?,?,?,?,?,?,?)''',(job_id,row['id'],message_id,'queued',None,None,None,created))
    repo.attach_job(run['id'],job_id,message_id)
    publish_conversation_event(app_instance,row['id'],{'type':'scheduled_job','job_id':job_id})
    runtime_log('scheduled_job_queued',job_id=job_id,scheduled_task_id=task['id'],scheduled_run_id=run['id'],
                conversation_id=row['id'],user_id=row['user_id'],account_id=row['account_id'])
    lock=app_instance.state.locks.setdefault(row['id'],asyncio.Lock())
    prompt=(task['prompt']+'\n\nThis is a scheduled read-only run. Always produce a dated customer-facing '
            'Markdown report in the selected account wiki, link it in the final response using Bob’s Artifact marker, '
            'and state plainly that nothing was changed in Google Ads.')
    asyncio.create_task(run_job(app_instance,job_id,row['id'],prompt,row,lock))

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

async def run_job(app_instance,jid,cid,prompt,row,lock,schedule_action=None):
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
            started=time.monotonic(); s.run('UPDATE jobs SET status="running",started_at=? WHERE id=?',(now(),jid)); s.event(jid,'status',{'status':'THINKING'}); runtime_log('job_started',job_id=jid,conversation_id=cid,user_id=row['user_id'],client_instance_id=row['client_instance_id'],account_id=row.get('account_id'),timeout_seconds=job_timeout_seconds())
            auth_required = False
            reported_usage = None
            analysis_marked = False
            try:
                async def emit(event):
                    nonlocal auth_required, reported_usage, analysis_marked
                    auth_required = auth_required or (event.get('type') == 'bob.error' and event.get('code') == 'GOOGLE_AUTH_REQUIRED')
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
                package_job = package_chat.prepare_package_job(s,row,STATE_ROOT,ROOT) if row.get('resource_id') else None
                if package_job:
                    workspace, state_root = package_job.workspace, package_job.workspace.parent / 'state'
                    state_root.mkdir(parents=True, exist_ok=True)
                else:
                    workspace, state_root = prepare_conversation_runtime(row['workspace_id'])
                chat_media_root=workspace/'.chat-media'
                chat_media_root.mkdir(parents=True,exist_ok=True)
                attachment_context=materialize_message_assets(s,current['message_id'],workspace)
                runtime_config=None if schedule_action or package_job else runtime_google_config(s,row['user_id'],row['client_instance_id'],state_root,row['account_id'])
                creative_config=None if schedule_action or package_job else runtime_creative_config(s,row['client_instance_id'],state_root)
                google_connected = bool(s.one('SELECT id FROM google_ads_connections WHERE user_id=? AND client_instance_id=? AND status="connected"',(row['user_id'],row['client_instance_id'])))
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
                if creative_config:
                    environment['BOB_CREATIVE_PROVIDER_CONFIG'] = creative_config
                environment['BOB_ACCOUNT_PERMISSION'] = package_job.permission if package_job else account_permission(s, row['user_id'], row['client_instance_id'], row.get('account_id'))
                if package_job: environment.update(package_job.environment)
                selected_account=s.one('SELECT account_name,customer_id FROM client_accounts WHERE id=? AND client_instance_id=?',(row['account_id'],row['client_instance_id'])) if row.get('account_id') else None
                if selected_account:
                    environment['BOB_SELECTED_CUSTOMER_ID'] = selected_account['customer_id']
                    environment['BOB_SCHEDULE_ACCOUNT_ID'] = row['account_id']
                policy=ExecutionPolicy(model=client_codex_model(s,row['client_instance_id']) or default_codex_model(),timeout_seconds=job_timeout_seconds(),environment=environment,job_id=jid,schedule_action=schedule_action)
                media_instruction = '' if schedule_action else (
                    f"CHAT MEDIA: If you create one user-facing PNG, JPEG, WebP, or MP4 that is not already "
                    f"presented through an artifact, save the final file in {chat_media_root} and append "
                    "[[chat-media:filename|caption]] to your final response. This marker is internal; never "
                    "use it for JSON, prompts, metadata, or an existing artifact.\n\n"
                )
                internal_prompt=attachment_context+prompt_for_selected_account(s,row,prompt)
                fresh_start = bool(row.get('fresh_start_pending'))
                continuity = '' if schedule_action or fresh_start or row['agent_session_id'] else conversation_handoff(s,cid,current['message_id'],selected_account,environment['BOB_ACCOUNT_PERMISSION'])
                prior_usage = previous_thread_usage(s,cid,jid) if row['agent_session_id'] and not schedule_action else None
                agent_session_id = None if schedule_action else row['agent_session_id']
                sid,final=await app_instance.state.runner.run(row['agent_backend'],agent_session_id,package_chat.job_prompt(package_job, internal_prompt, continuity, media_instruction, OFF_SCOPE_SENTINEL) if package_job else scope_wrapped_prompt(internal_prompt, selected_account['account_name'] if selected_account else None, environment['BOB_ACCOUNT_PERMISSION'], google_connected, None if agent_session_id else row['client_instance_id'], selected_account['customer_id'] if selected_account else None, continuity, schedule_action, media_instruction),workspace,policy,emit,app_instance.state.cancel.get(jid))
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
                if auth_required:
                    final = google_auth_handoff(s,row['user_id'],row['client_instance_id'])
                final,generated_assets=await generated_chat_assets(s,final,workspace,row)
                final = sanitize_user_response(
                    final,
                    technical=user_requested_technical_help(prompt),
                    customer_id=selected_account['customer_id'] if selected_account else None,
                )
                artifact_path=None
                if scheduled and not auth_required:
                    final,artifact_path=scheduled_artifact(s,jid,selected_account,final)
                estimates = estimate_usage(reported_usage, prior_usage)
                lifetime = int(row.get('thread_input_tokens_estimate') or 0) + (estimates['input_tokens'] if estimates else 0)
                threshold = thread_handoff_input_tokens(s)
                handoff = bool(threshold and estimates and lifetime >= threshold)
                next_sid = row['agent_session_id'] if schedule_action else None if handoff else sid
                next_lifetime = int(row.get('thread_input_tokens_estimate') or 0) if schedule_action else 0 if handoff else lifetime
                s.run('UPDATE conversations SET agent_session_id=?,thread_input_tokens_estimate=?,fresh_start_pending=0,last_activity_at=? WHERE id=?',(next_sid,next_lifetime,now(),cid))
                assistant_message_id=insert_assistant_message(s,cid,final,generated_assets)
                if estimates:
                    s.run('''UPDATE jobs SET status='completed',completed_at=?,input_tokens_estimate=?,cached_input_tokens_estimate=?,output_tokens_estimate=? WHERE id=?''',(now(),estimates['input_tokens'],estimates['cached_input_tokens'],estimates['output_tokens'],jid))
                else:
                    s.run('UPDATE jobs SET status="completed",completed_at=? WHERE id=?',(now(),jid))
                s.event(jid,'terminal',{'status':'COMPLETED','message_id':assistant_message_id})
                if scheduled:
                    finish_scheduled_job(s,jid,final,artifact_path,needs_attention=auth_required)
                    publish_conversation_event(app_instance,cid,{'type':'refresh','job_id':jid})
                if handoff:
                    runtime_log('thread_handoff_scheduled',job_id=jid,conversation_id=cid,input_tokens_estimate=lifetime,threshold=threshold)
                runtime_log('job_completed',job_id=jid,conversation_id=cid,duration_seconds=round(time.monotonic()-started,2),input_tokens_estimate=estimates['input_tokens'] if estimates else None,cached_input_tokens_estimate=estimates['cached_input_tokens'] if estimates else None,output_tokens_estimate=estimates['output_tokens'] if estimates else None,thread_handoff_scheduled=handoff); runtime_log('job_resource_summary',job_id=jid,conversation_id=cid,status='completed',duration_seconds=round(time.monotonic()-started,2),**resource_summary()['resource_summary'])
            except asyncio.CancelledError:
                changed=s.run('UPDATE jobs SET status="cancelled",completed_at=? WHERE id=? AND status IN ("queued","running")',(now(),jid))
                if changed.rowcount: s.event(jid,'terminal',{'status':'CANCELLED'})
                if scheduled: ScheduleRepository(s).finish(scheduled['id'],'interrupted','The scheduled run was stopped.')
                if scheduled: publish_conversation_event(app_instance,cid,{'type':'refresh','job_id':jid})
                runtime_log('job_cancelled',job_id=jid,conversation_id=cid,duration_seconds=round(time.monotonic()-started,2)); runtime_log('job_resource_summary',job_id=jid,conversation_id=cid,status='cancelled',duration_seconds=round(time.monotonic()-started,2),**resource_summary()['resource_summary'])
            except Exception as exc:
                if app_instance.state.cancel.get(jid) and app_instance.state.cancel[jid].is_set():
                    changed=s.run('UPDATE jobs SET status="cancelled",completed_at=? WHERE id=? AND status IN ("queued","running")',(now(),jid))
                    if changed.rowcount: s.event(jid,'terminal',{'status':'CANCELLED'})
                    if scheduled: ScheduleRepository(s).finish(scheduled['id'],'interrupted','The scheduled run was stopped.')
                    if scheduled: publish_conversation_event(app_instance,cid,{'type':'refresh','job_id':jid})
                    runtime_log('job_cancelled',job_id=jid,conversation_id=cid,duration_seconds=round(time.monotonic()-started,2)); runtime_log('job_resource_summary',job_id=jid,conversation_id=cid,status='cancelled',duration_seconds=round(time.monotonic()-started,2),**resource_summary()['resource_summary'])
                else:
                    if auth_required:
                        final = google_auth_handoff(s,row['user_id'],row['client_instance_id'])
                        s.run('UPDATE conversations SET agent_session_id=?,last_activity_at=? WHERE id=?',(sid if 'sid' in locals() else row.get('agent_session_id'),now(),cid))
                        s.run('UPDATE jobs SET status="completed",completed_at=?,error=NULL WHERE id=?',(now(),jid))
                        assistant_message_id=new_id(); s.run('INSERT INTO messages VALUES (?,?,?,?,?,?)',(assistant_message_id,cid,'assistant',final,'completed',now()))
                        s.event(jid,'terminal',{'status':'COMPLETED','message_id':assistant_message_id})
                        if scheduled: finish_scheduled_job(s,jid,final,needs_attention=True)
                        if scheduled: publish_conversation_event(app_instance,cid,{'type':'refresh','job_id':jid})
                        runtime_log('job_completed',job_id=jid,conversation_id=cid,duration_seconds=round(time.monotonic()-started,2),authorization_required=True)
                        return
                    detail=str(exc).strip() or f'{type(exc).__name__} (no message)'; safe_detail=redact_event_text(detail,1000); s.run('UPDATE jobs SET status="failed",error=?,completed_at=? WHERE id=? AND status IN ("queued","running")',(safe_detail,now(),jid)); s.event(jid,'terminal',{'status':'FAILED','error':safe_detail})
                    if scheduled:
                        reply='I couldn’t complete this scheduled run. Nothing was changed in Google Ads. You can say “run this now” to try again.'
                        insert_assistant_message(s,cid,reply)
                        ScheduleRepository(s).finish(scheduled['id'],'failed',reply,failure_category='runner_failure')
                        publish_conversation_event(app_instance,cid,{'type':'refresh','job_id':jid})
                    runtime_log('job_failed',job_id=jid,conversation_id=cid,duration_seconds=round(time.monotonic()-started,2),error=redact_event_text(detail,4000),exception_type=type(exc).__name__); runtime_log('job_resource_summary',job_id=jid,conversation_id=cid,status='failed',duration_seconds=round(time.monotonic()-started,2),**resource_summary()['resource_summary'])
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

@app.get('/api/jtbd')
async def jtbd(request: Request):
    user=await current_user(request); s=request.app.state.store; client=membership(s,user)
    if not client: raise HTTPException(403,'no client access')
    account_ids={item['id'] for item in permitted_accounts(s,user,client['client_instance_id'])}
    tasks=s.all('''SELECT st.*,a.account_name,a.customer_id,u.email_or_identifier owner_name
      FROM scheduled_tasks st JOIN client_accounts a ON a.id=st.account_id
      JOIN users u ON u.id=st.owner_user_id
      WHERE st.client_instance_id=? AND st.status<>'deleted'
      ORDER BY st.updated_at DESC''',(client['client_instance_id'],))
    result=[]
    for row in tasks:
        item=dict(row); can_open=item['account_id'] in account_ids or user['role']=='admin'
        runs=[]
        for stored in s.all('''SELECT id,trigger_type,scheduled_for,started_at,completed_at,status,summary,
          recommendation_count,artifact_path,failure_category FROM scheduled_runs
          WHERE task_id=? ORDER BY created_at DESC LIMIT 3''',(item['id'],)):
            run=dict(stored)
            if not can_open:
                run['summary']='Account access required to view this result.'
                run['artifact_path']=None
                run['recommendation_count']=None
                run['failure_category']=None
            runs.append(run)
        item['schedule']=display_schedule(item['day_of_week'],item['local_time'],item['timezone'])
        item['can_open_artifact']=can_open
        item['runs']=runs
        result.append(item)
    return result

@app.get('/api/admin/scheduler')
async def scheduler_health(request: Request):
    user=await current_user(request)
    if user['role']!='admin': raise HTTPException(403,'admin required')
    return request.app.state.scheduler.health()

def wiki_root(): return STATE_ROOT / 'wiki'

def account_kt_path(customer_id):
    digits = ''.join(ch for ch in str(customer_id) if ch.isdigit())
    if not digits:
        raise HTTPException(400, 'invalid customer ID')
    return wiki_root() / digits / 'KT.md'

def default_account_kt():
        return '''# Account Knowledge\n\nAdd one confirmed clarification per bullet, in plain language. This page is specific to this Google Ads account.\n\n## Clarifications\n\n- Add an account-specific meaning here.\n- Add an account-specific campaign naming or metric rule here.\n\n## When Bob should ask\n\n- Ask when an unfamiliar term or unclear scope could change the metric, data pull, or recommendation.\n- Otherwise use the confirmed meaning and continue.\n'''

def ensure_account_kt(customer_id):
    path = account_kt_path(customer_id)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(default_account_kt(), encoding='utf-8')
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
        row = store.one('SELECT account_name,customer_id FROM client_accounts WHERE client_instance_id=? AND id=? LIMIT 1',(client_instance_id,account_id))
    else:
        row = store.one('SELECT account_name,customer_id FROM client_accounts WHERE client_instance_id=? AND is_active=1 ORDER BY account_name LIMIT 1',(client_instance_id,))
    if row: return dict(row)
    # Compatibility fallback for existing desktop profiles during migration.
    state_root = Path(os.getenv('BOB_STATE_ROOT', str(STATE_ROOT))).expanduser().resolve()
    try:
        accounts = json.loads((state_root / '.bob' / 'accounts.json').read_text())
    except (OSError, ValueError, TypeError):
        return None
    return next((account for account in accounts if isinstance(account, dict) and account.get('active')), None) if isinstance(accounts, list) else None
def sync_state_accounts(store, client_instance_id):
    state_root=Path(os.getenv('BOB_STATE_ROOT',str(STATE_ROOT))).expanduser().resolve()
    registry=state_root/'.bob'/'accounts.json'
    if not registry.exists():
        registry=ROOT/'.bob'/'accounts.json'
    try: accounts=json.loads(registry.read_text())
    except (OSError,ValueError,TypeError): return
    if not isinstance(accounts,list): return
    for account in accounts:
        if not isinstance(account,dict): continue
        customer=str(account.get('google_ads_customer_id','')).replace('-','').strip()
        if not customer or store.one('SELECT id FROM client_accounts WHERE client_instance_id=? AND customer_id=?',(client_instance_id,customer)): continue
        store.run('''INSERT INTO client_accounts
          (id,client_instance_id,customer_id,account_name,is_active,created_at)
          VALUES (?,?,?,?,?,?)''',(new_id(),client_instance_id,customer,account.get('account_name') or customer,1,now()))

@app.get('/api/agent-info')
async def agent_info(request: Request):
    user = await current_user(request)
    client = membership(request.app.state.store, user)
    client_row = request.app.state.store.one('SELECT display_name FROM client_instances WHERE id=?', (client['client_instance_id'],)) if client else None
    conversation_id=request.query_params.get('conversation_id')
    conversation_row=request.app.state.store.one('SELECT account_id,resource_id FROM conversations WHERE id=? AND user_id=?',(conversation_id,user['id'])) if conversation_id else None
    resource_name = package_chat.resource_label(request.app.state.store, client['client_instance_id'], conversation_row['resource_id']) if client and conversation_row else None
    account = {'account_name': resource_name} if resource_name else active_account(request.app.state.store, client['client_instance_id'], conversation_row['account_id'] if conversation_row else None) if client else None
    configured_model = client_codex_model(request.app.state.store, client['client_instance_id']) if client else ''
    configured_model = configured_model or default_codex_model()
    return {
        'ascii': bob_ascii(),
        'photo_url': '/static/assets/bob-agent-card.png',
        'name': 'BOB',
        'role': 'SENIOR PERFORMANCE MARKETING LEAD',
        'specialty': 'GOOGLE ADS / APP CAMPAIGNS',
        'style': 'DIRECT / DATA-BACKED / AUSSIE',
        'description': 'Bob calls the signal, cuts the noise, and gives you the next move. Direct, opinionated, and backed by the numbers.',
        'client_name': client_row['display_name'] if client_row else 'Unknown client',
        'account_name': account.get('account_name', 'Unnamed account') if account else 'No active account',
        'model': f'CODEX / {configured_model}' if configured_model else 'CODEX / DEFAULT',
    }

def safe_wiki_path(path: str):
    root=wiki_root().resolve(); target=(root/path).resolve()
    if target!=root and root not in target.parents: raise HTTPException(400,'invalid wiki path')
    return target

ARTIFACT_SUFFIXES = CUSTOMER_ARTIFACT_SUFFIXES
HIDDEN_ARTIFACT_NAMES = {'kt.md','banner-design.md','banner-design-strategy.md'}

def artifact_accounts(store, user, conversation_id=None):
    client = membership(store, user)
    if not client:
        return []
    accounts = permitted_accounts(store, user, client['client_instance_id'])
    if conversation_id:
        conversation = store.one(
            'SELECT account_id FROM conversations WHERE id=? AND user_id=? AND client_instance_id=?',
            (conversation_id, user['id'], client['client_instance_id']),
        )
        if not conversation:
            raise HTTPException(404, 'conversation not found')
        accounts = [account for account in accounts if account['id'] == conversation['account_id']]
    return accounts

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
    if suffix not in ARTIFACT_SUFFIXES:
        return False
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
    if not visible_artifact_path(path):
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

def editable_artifact(path: Path, target: Path) -> bool:
    return editable_design_artifact(path) or editable_video_storyboard(path, target)

def permitted_artifact(store, user, path: str):
    normalized = path.strip('/')
    parts = Path(normalized).parts
    if len(parts) < 2 or not parts[0].isdigit():
        raise HTTPException(404, 'artifact not found')
    customer_id = parts[0]
    client = membership(store, user)
    if not client:
        raise HTTPException(404, 'artifact not found')
    account = next(
        (account for account in permitted_accounts(store, user, client['client_instance_id'])
         if account['customer_id'] == customer_id),
        None,
    )
    if not account:
        raise HTTPException(404, 'artifact not found')
    target = safe_wiki_path(normalized)
    if target.is_symlink() or not visible_artifact_path(Path(normalized)) or not target.is_file():
        raise HTTPException(404, 'artifact not found')
    return target, account

def user_facing_artifact_markdown(path: Path) -> str:
    content = path.read_text(errors='replace')
    # Older strategist docs included the runtime's absolute input path. It is
    # internal metadata, not useful artifact content; suppress it in every
    # user-facing read/download while preserving the stored source document.
    return re.sub(r'(?m)^\s*-\s*Strategist input:.*(?:\n|$)', '', content)

@app.get('/api/artifacts')
async def artifact_index(request: Request):
    user = await current_user(request)
    root = wiki_root()
    if not root.exists():
        return []
    accounts = artifact_accounts(request.app.state.store, user, request.query_params.get('conversation_id'))
    results = []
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
        'editable': editable_artifact(Path(path), target),
        'account_name': account['account_name'],
        'customer_id': account['customer_id'],
        'updated_at': target.stat().st_mtime,
    }

@app.put('/api/artifacts/{path:path}')
async def update_artifact(path: str, body: ArtifactContentIn, request: Request):
    user=await csrf(request); target,_=permitted_artifact(request.app.state.store,user,path)
    if not editable_artifact(Path(path), target):
        raise HTTPException(403,'artifact is read-only')
    encoded=body.content.encode('utf-8')
    if len(encoded)>250_000:
        raise HTTPException(413,'editable artifact is too large')
    target.write_bytes(encoded)
    return {'ok':True,'updated_at':target.stat().st_mtime}

@app.get('/api/wiki')
async def wiki_index(request: Request):
    user=await current_user(request); root=wiki_root()
    if not root.exists(): return []
    accounts=artifact_accounts(request.app.state.store,user,request.query_params.get('conversation_id'))
    allowed={account['customer_id'] for account in accounts}
    return [{'path':str(p.relative_to(root)),'updated_at':p.stat().st_mtime}
            for p in root.rglob('*.md') if p.is_file() and p.relative_to(root).parts[0] in allowed]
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
    account = next((a for a in permitted_accounts(store, user, client['client_instance_id']) if a['customer_id'] == digits), None)
    if not account:
        raise HTTPException(404, 'account not found')
    return account

@app.get('/api/account-knowledge')
async def account_knowledge(request: Request):
    user=await current_user(request); account=account_for_knowledge(request.app.state.store,user,request.query_params.get('customer_id',''))
    path=ensure_account_kt(account['customer_id'])
    return {'path':str(path.relative_to(wiki_root())),'customer_id':account['customer_id'],'account_name':account['account_name'],'content':path.read_text(encoding='utf-8',errors='replace'),'updated_at':path.stat().st_mtime}

@app.put('/api/account-knowledge')
async def update_account_knowledge(body: AccountKnowledgeIn, request: Request):
    user=await csrf(request); account=account_for_knowledge(request.app.state.store,user,body.customer_id)
    if len(body.content)>100_000: raise HTTPException(413,'account KT is limited to 100,000 characters')
    path=ensure_account_kt(account['customer_id']); path.write_text(body.content, encoding='utf-8')
    return {'ok':True,'updated_at':path.stat().st_mtime}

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
