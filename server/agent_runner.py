"""Process-boundary Codex adapter with cancellation, timeout, and JSONL events."""
from __future__ import annotations
import asyncio, json, logging, os, re, shutil, signal, sys, time
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger('bob.agent_runner')

MAX_PERSISTED_EVENT_BYTES = 8 * 1024
_SECRET_PATTERN = re.compile(
    r'(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|developer[_-]?token|password|secret)\b(\s*[:=]\s*)([^\s,;]+)'
)

def bounded_text(value, max_bytes=2048):
    """Return UTF-8 text bounded by bytes, not characters."""
    raw = str(value or '').encode('utf-8')
    if len(raw) <= max_bytes:
        return raw.decode('utf-8')
    marker = '…'.encode('utf-8')
    if max_bytes < len(marker):
        return raw[:max_bytes].decode('utf-8', errors='ignore')
    return raw[:max_bytes - len(marker)].decode('utf-8', errors='ignore') + marker.decode()

def redact_event_text(value, max_bytes=2048):
    text = _SECRET_PATTERN.sub(lambda match: f'{match.group(1)}{match.group(2)}[REDACTED]', str(value or ''))
    text = re.sub(r'(?:(?:/app|/data|/home|/Users|/tmp|/private/tmp)/[^\s"\']+)', '[path]', text)
    return bounded_text(text, max_bytes)

def codex_usage(event):
    """Extract cumulative counters from a Codex turn-completed event."""
    if not isinstance(event, dict) or event.get('type') != 'turn.completed':
        return None
    usage = event.get('usage')
    if not isinstance(usage, dict):
        return None
    result = {}
    for key in ('input_tokens', 'cached_input_tokens', 'output_tokens'):
        value = usage.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            result[key] = max(0, int(value))
    return result or None

def estimate_usage(current, previous=None):
    """Estimate this job from cumulative counters, tolerating counter resets."""
    if not current:
        return None
    previous = previous or {}
    estimated = {}
    for key in ('input_tokens', 'cached_input_tokens', 'output_tokens'):
        value = int(current.get(key, 0))
        prior = int(previous.get(key, 0))
        estimated[key] = value - prior if value >= prior else value
    return estimated

def codex_error_text(event):
    """The reason a Codex `error` or `turn.failed` event gives, in words; '' for any other event. Codex wraps
    the model's reply as JSON inside the message: its innermost `message` is the readable part."""
    if not isinstance(event, dict) or event.get('type') not in {'error', 'turn.failed'}:
        return ''
    text = event.get('message') or event.get('error') or ''
    for _ in range(6):   # at most a few layers: event, reply, error
        if isinstance(text, dict):
            text = text.get('message') or text.get('error') or json.dumps(text)
            continue
        try:
            text = json.loads(text)
        except (TypeError, ValueError):
            break
    return redact_event_text(text, 2048).strip()


def normalized_bob_error(event):
    """Translate an exact Bob CLI error marker from failed command output."""
    if not isinstance(event, dict) or not str(event.get('type', '')).startswith('item.'):
        return None
    item = event.get('item') if isinstance(event.get('item'), dict) else {}
    if item.get('type') != 'command_execution' or str(item.get('status', '')).lower() != 'failed':
        return None
    output = '\n'.join(str(item.get(key) or '') for key in ('aggregated_output', 'output', 'stderr', 'text'))
    if re.search(r'(?m)^BOB_ERROR_CODE=SIGN_IN_REQUIRED\s*$', output):
        return {'type': 'bob.error', 'code': 'SIGN_IN_REQUIRED'}
    # The brain's own sandbox could not start the command at all (e.g. "bwrap: Can't mount proc on /proc"):
    # its shell is unusable for the rest of the turn, whatever the command was.
    if re.search(r'(?m)^bwrap: ', output):
        return {'type': 'bob.error', 'code': 'SANDBOX_BROKEN'}
    return None

def custom_analysis_marker(event):
    """Extract safe ad-hoc intent when Bob first enters the Wings It toolchain."""
    if not isinstance(event, dict) or event.get('type') != 'item.completed':
        return None
    item = event.get('item') if isinstance(event.get('item'), dict) else {}
    if item.get('type') not in {'mcp_tool_call', 'mcp_call'}:
        return None
    server_name = item.get('server') or item.get('server_name')
    tool_name = item.get('tool') or item.get('tool_name') or item.get('name')
    if server_name != 'bob' or tool_name not in {'bob_data_catalog', 'bob_prepare_data', 'bob_analyze', 'bob_verify_exploration'}:
        return None
    status = str(item.get('status') or '').lower()
    if status and status not in {'completed', 'success', 'succeeded'}:
        return None
    arguments = item.get('arguments') or item.get('input') or {}
    if isinstance(arguments, str):
        try: arguments = json.loads(arguments)
        except json.JSONDecodeError: arguments = {}
    if tool_name in {'bob_analyze', 'bob_verify_exploration'}:
        name = arguments.get('analysis_name') if isinstance(arguments, dict) else None
        return {'analysis_name': bounded_text(name or 'Ad-hoc analysis', 120), 'phase': 'analyzed'}
    return {
        'analysis_name': 'Ad-hoc analysis',
        'phase': 'identified' if tool_name == 'bob_data_catalog' else 'preparing',
    }

def schedule_tool_marker(event):
    """Identify a completed Bob scheduling operation without persisting its arguments."""
    if not isinstance(event, dict) or event.get('type') != 'item.completed':
        return None
    item = event.get('item') if isinstance(event.get('item'), dict) else {}
    if item.get('type') not in {'mcp_tool_call', 'mcp_call'}:
        return None
    server_name = item.get('server') or item.get('server_name')
    tool_name = item.get('tool') or item.get('tool_name') or item.get('name')
    if server_name != 'bob' or not str(tool_name or '').startswith('bob_schedule_'):
        return None
    status = str(item.get('status') or '').lower()
    if status and status not in {'completed', 'success', 'succeeded'}:
        return None
    return str(tool_name)

from lib.bob.mcp.tools import BOB_TOOLS  # every tool on Bob's one MCP server, with its plugin
SCOPE_PACKAGES_KEY = 'BOB_SCOPE_PACKAGES'
SCOPE_ABILITIES_KEY = 'BOB_SCOPE_ABILITIES'


def tools_in_scope(scope_packages: str | None, abilities: str | None = None) -> list[str]:
    """Tool names for a turn: Bob's own, those of plugins in scope, and those of abilities a plugin in scope
    declares. No scope given (older callers): every tool."""
    if scope_packages is None:
        return list(BOB_TOOLS)
    names = {name.strip() for name in scope_packages.split(',') if name.strip()}
    names |= {f"ability:{name.strip()}" for name in (abilities or '').split(',') if name.strip()}
    return [tool for tool, package in BOB_TOOLS.items() if package is None or package in names]


def bob_mcp_server(environment):
    """Bob's secret-minimal local STDIO MCP child: (command, args, cwd, enabled tool names)."""
    safe_keys = (
        'BOB_AGENT_MODEL',
        'BOB_DISABLE_WRITES',
        'BOB_ALLOW_FETCH',
        'BOB_STATE_ROOT',
        'BOB_METADATA_DB',
        'BOB_CLIENT_INSTANCE_ID',
        'BOB_CONNECTIONS_FILE',
        'BOB_SIGN_INS_FILE',     # each user's own plugin sign-ins (kernel.runtime.handover); never the shell
        'BOB_ACCOUNT_PERMISSION',
        'BOB_EXPLORATION_DIR',
        'BOB_SCHEDULE_USER_ID',
        'BOB_SCHEDULE_CONVERSATION_ID',
        'BOB_HOST_JOB_ID',
        'BOB_SHARED_STATE_ROOT',
        'BOB_PACKAGES_FILE',
        'BOB_TURN_SOURCES',      # each plugin's focus or only resource: where saved pages' numbers came from
        'BOB_PACKAGE_SANDBOX',   # how plugin commands are isolated here (bob_plugin_submit runs their test)
    )
    python = str(Path(sys.executable))
    # uv builds plugins' environments (kernel.catalog.deps): wherever this machine has it, the tool server does too.
    uv = shutil.which('uv')
    path = ':'.join(dict.fromkeys([str(Path(python).parent), *([str(Path(uv).parent)] if uv else []),
                                   '/usr/local/bin', '/usr/bin', '/bin']))
    child_args = ['-i', f'PATH={path}', 'PYTHONUNBUFFERED=1',
                  f'PYTHONPATH={Path(__file__).resolve().parents[1]}']
    child_args.extend(f'{key}={environment[key]}' for key in safe_keys if environment.get(key))
    child_args.extend([python, '-m', 'lib.bob.mcp.server'])
    tools = tools_in_scope(environment.get(SCOPE_PACKAGES_KEY), environment.get(SCOPE_ABILITIES_KEY))
    return '/usr/bin/env', child_args, str(Path(__file__).resolve().parents[1]), tools

def bob_mcp_config(environment):
    """Return Codex overrides for Bob's MCP child."""
    command, child_args, cwd, tools = bob_mcp_server(environment)
    return [
        ('mcp_servers.bob.command', command),
        ('mcp_servers.bob.args', child_args),
        ('mcp_servers.bob.cwd', cwd),
        ('mcp_servers.bob.required', True),
        ('mcp_servers.bob.enabled_tools', tools),
        # Hosted jobs cannot pause for an interactive MCP approval. These tools
        # enforce account scope, read-only analysis, scheduling permissions,
        # and publish consent at their own boundary.
        ('mcp_servers.bob.default_tools_approval_mode', 'approve'),
        ('mcp_servers.bob.startup_timeout_sec', 10),
        ('mcp_servers.bob.tool_timeout_sec', 1900),   # plugin runs may take up to 30 minutes
    ]

TOOL_ACTIVITY = {
    'bob_resolve_dates': 'waiting on a date lookup', 'bob_data_catalog': 'reading the data catalogue',
    'bob_plugin_fetch': 'downloading the plugin', 'bob_plugin_submit': 'checking and testing the plugin', 'bob_plugin_run': 'running a plugin',
    'bob_make_live': 'making approved changes live',
    'bob_prepare_data': 'preparing data', 'bob_analyze': 'running an analysis',
    'bob_materialize_exploration': 'setting up an exploration', 'bob_verify_exploration': 'checking an exploration',
    'bob_publish_result': 'saving a result', 'bob_record_decision': 'recording a decision',
    'bob_memory_save': 'saving to the wiki', 'bob_search': 'looking through the wiki',
}

def activity_label(item):
    """Plain words for what one in-flight step is doing, from its compact event."""
    if item.get('tool')=='bob' and item.get('subcommand'):
        return 'running ./bob '+' '.join(filter(None,(item['subcommand'],item.get('action'))))
    if item.get('type') in {'mcp_tool_call','mcp_call'}:
        tool=str(item.get('tool') or '')
        return TOOL_ACTIVITY.get(tool) or (f'waiting on the {tool} tool' if tool else 'waiting on a tool')
    if item.get('type')=='command_execution':
        if item.get('tool')=='bob' and item.get('subcommand'):
            return 'running ./bob '+' '.join(filter(None,(item['subcommand'],item.get('action'))))
        return 'running a command'
    return None

_RUN_COMMAND = re.compile(r'(?:^|\s)(?:\./)?bob\s+run\s+[a-z0-9-]+\s+([a-z][a-z0-9-]*)', re.I)
_RUN_RESOURCE = re.compile(r'--resource(?:=|\s+)(?:"([^"]{1,120})"|\'([^\']{1,120})\'|([^\s"\']{1,120}))')


def bob_command_fields(command, match):
    """Which Bob command ran; for `./bob run`, also the plugin command and resource (for provenance)."""
    fields = {'tool': 'bob', 'subcommand': match.group(1).lower()}
    if fields['subcommand'] in {'decision', 'run'} and match.group(2):
        fields['action'] = match.group(2).lower()
    if fields['subcommand'] == 'run':
        name = _RUN_COMMAND.search(command)
        if name:
            fields['command_name'] = name.group(1).lower()
        resource = _RUN_RESOURCE.search(command)
        if resource:
            fields['resource'] = bounded_text(next(group for group in resource.groups() if group), 120)
    return fields


def plugin_run_fields(tool, arguments):
    """A bob_plugin_run call is recorded as the `./bob run` it performs (labels, method and sources)."""
    if tool != 'bob_plugin_run' or not isinstance(arguments, dict):
        return {}
    command = f"./bob run {arguments.get('plugin') or ''} {arguments.get('command') or ''}"
    match = re.search(r'(?:^|\s)(?:\./)?bob\s+([a-z0-9][a-z0-9-]*)(?:\s+([a-z][a-z0-9-]*))?', command, re.I)
    return bob_command_fields(command, match) if match else {}


def tool_call_fields(item):
    """Which tool was called; for a plugin run the command it performs, for an ability's tool its plugin and account."""
    tool = bounded_text(item.get('tool') or item.get('tool_name') or item.get('name'), 128)
    arguments = item.get('arguments') if isinstance(item.get('arguments'), dict) else {}
    fields = {'server': bounded_text(item.get('server') or item.get('server_name'), 64), 'tool': tool}
    fields.update({name: bounded_text(arguments[name], 128) for name in ('plugin', 'resource') if arguments.get(name)})
    fields.update(plugin_run_fields(tool, arguments))
    return fields


def compact_codex_event(event, max_bytes=MAX_PERSISTED_EVENT_BYTES):
    """Project raw Codex JSONL into a small, secret-safe diagnostic event."""
    if not isinstance(event, dict):
        compact = {'type': 'unknown', 'details_omitted': True}
    else:
        event_type = bounded_text(event.get('type') or 'unknown', 128)
        compact = {'type': event_type}
        if event_type == 'thread.started':
            compact['thread_id'] = bounded_text(event.get('thread_id'), 256)
        elif event_type == 'turn.completed':
            usage = codex_usage(event)
            if usage:
                compact['usage'] = usage
        elif event_type == 'bob.error':
            compact['code'] = bounded_text(event.get('code'), 128)
        elif event_type in {'turn.failed', 'error'}:
            compact['error'] = redact_event_text(event.get('error') or event.get('message'), 2048)
        elif event_type.startswith('item.'):
            item = event.get('item') if isinstance(event.get('item'), dict) else {}
            item_type = bounded_text(item.get('type') or 'unknown', 128)
            compact['item'] = {'type': item_type}
            if item.get('status') is not None:
                compact['item']['status'] = bounded_text(item.get('status'), 64)
            if item.get('exit_code') is not None:
                try: compact['item']['exit_code'] = int(item['exit_code'])
                except (TypeError, ValueError): pass
            if item_type == 'agent_message':
                compact['item']['text'] = redact_event_text(item.get('text'), 2048)
            elif item_type == 'command_execution':
                command = str(item.get('command') or '')
                match = re.search(r'(?:^|\s)(?:\./)?bob\s+([a-z0-9][a-z0-9-]*)(?:\s+([a-z][a-z0-9-]*))?', command, re.I)
                if match:
                    compact['item'].update(bob_command_fields(command, match))
            elif item_type in {'mcp_tool_call', 'mcp_call'}:
                compact['item'].update(tool_call_fields(item))
            label = activity_label(compact['item'])
            if label:
                compact['item']['label'] = label  # plain words the web app shows while the step runs
        elif event_type in {'assistant.final', 'result', 'final', 'stdout', 'command'}:
            preview = event.get('text') or event.get('message') or event.get('result')
            if preview is not None:
                compact['message'] = redact_event_text(preview, 2048)
        else:
            compact['details_omitted'] = True
    encoded = json.dumps(compact, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    if len(encoded) > max_bytes:
        compact = {'type': bounded_text(compact.get('type', 'unknown'), 128), 'details_omitted': True,
                   'original_bytes': len(encoded)}
    return compact

@dataclass
class ExecutionPolicy:
    model: str | None = None
    timeout_seconds: int = 240
    # A guard against a brain whose output never stops, not a size for a turn: Codex repeats each tool's answer
    # in what it prints, so a turn of a few page reads and plugin runs passed 2 MB.
    max_output_bytes: int = 20_000_000
    environment: dict[str, str] | None = None
    job_id: str | None = None
    # Secrets for the harness process only (e.g. the Claude token); never logged or persisted.
    credentials: dict[str, str] | None = None

class AgentRunner:
    SHELL_ENV_KEYS = (
        'BOB_AGENT_MODEL',
        'BOB_PACKAGES_FILE',
        'BOB_PACKAGE_SANDBOX',
        'BOB_DISABLE_WRITES',
        'BOB_ALLOW_FETCH',
        'BOB_STATE_ROOT',
        'BOB_SHARED_STATE_ROOT',
        'BOB_CLIENT_INSTANCE_ID',
        'BOB_ACCOUNT_PERMISSION',
        # Write commands read the user's live grant at apply time (read-only).
        'BOB_METADATA_DB',
        'BOB_SCHEDULE_USER_ID',
    )

    def __init__(self, executable=None):
        self.executable = executable or shutil.which('codex') or 'codex'
        self.process_registry = {}
    @staticmethod
    def _hosted_sandbox_available():
        return bool(shutil.which('bwrap'))

    @staticmethod
    def _debug_enabled():
        return os.getenv('BOB_DEBUG_LOGGING', '').strip().lower() in {'1', 'true', 'yes', 'on'}

    def _debug(self, message, *args):
        if self._debug_enabled():
            logger.warning(message, *args)

    @staticmethod
    def _kill_process_group(proc, force=False):
        """Stop Codex and every shell/tool child it started."""
        if proc.returncode is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGKILL if force else signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            try:
                proc.kill() if force else proc.terminate()
            except ProcessLookupError:
                pass

    @staticmethod
    async def _read_stderr(stream, max_bytes=4000):
        data = bytearray()
        while True:
            chunk = await stream.read(64 * 1024)
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > max_bytes:
                del data[:-max_bytes]
        return bytes(data)

    @staticmethod
    async def _read_jsonl(stream, max_output_bytes, emit, session_id=None, translate=None, errors=None):
        """Read the harness's JSONL without asyncio's default 64 KiB line limit. `translate` turns another
        harness's events into Codex-shaped ones, which is what the rest of Bob records and reads. `errors`
        collects the reasons the harness's error events give, so a failed run reports them."""
        output = 0
        pending = bytearray()
        thread_id = session_id
        final = ''

        async def handle(raw):
            nonlocal thread_id, final
            line = raw.decode(errors='replace').strip()
            if not line:
                return
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                event = {'type':'stdout','text':line}
            for translated in (translate(event) if translate else [event]):
                await handle_event(translated)

        async def handle_event(event):
            nonlocal thread_id, final
            if event.get('type') == 'thread.started':
                thread_id = event.get('thread_id', thread_id)
            item = event.get('item') or {}
            if event.get('type') in {'assistant.final','result','final'}:
                final = event.get('text') or event.get('message') or event.get('result') or final
            elif event.get('type') == 'item.completed' and item.get('type') == 'agent_message':
                final = item.get('text') or final
            await emit(event)
            reason = codex_error_text(event)
            if reason and errors is not None:
                errors.append(reason)
            bob_error = normalized_bob_error(event)
            if bob_error:
                await emit(bob_error)

        while True:
            chunk = await stream.read(64 * 1024)
            if not chunk:
                break
            output += len(chunk)
            if output > max_output_bytes:
                raise RuntimeError('agent output limit exceeded')
            pending.extend(chunk)
            while True:
                newline = pending.find(b'\n')
                if newline < 0:
                    break
                raw = bytes(pending[:newline])
                del pending[:newline + 1]
                await handle(raw)
        if pending:
            await handle(bytes(pending))
        return thread_id, final

    async def run(self, backend, session_id, prompt, workspace, policy, emit, cancel_event=None):
        """Run one turn on the chosen brain; returns (session id, final answer)."""
        if backend == 'claude':
            from server.claude_runner import claude_command, ClaudeEvents
            args, environment = claude_command(self, session_id, prompt, workspace, policy)
            return await self._execute(args, environment, workspace, policy, emit, cancel_event, session_id, ClaudeEvents())
        if backend != 'codex':
            raise ValueError(f'unknown brain: {backend}')
        args, environment = self._codex_command(session_id, prompt, workspace, policy)
        return await self._execute(args, environment, workspace, policy, emit, cancel_event, session_id, None)

    def _codex_command(self, session_id, prompt, workspace, policy):
        environment = os.environ.copy()
        if policy.environment: environment.update(policy.environment)
        if policy.model:
            environment['BOB_AGENT_MODEL'] = policy.model
        if session_id:
            # Resume options must precede the session ID. The native session
            # retains its original working directory, so resume does not take
            # --cd in this Codex CLI version.
            args = [self.executable, 'exec', 'resume']
        else:
            args = [self.executable, 'exec']
        if not session_id:
            # Codex's shell always runs in its bubblewrap sandbox; there is no bypass.
            # The container's seccomp profile (docker/seccomp-bwrap.json) allows bwrap.
            if not self._hosted_sandbox_available():
                raise RuntimeError('Codex sandbox is unavailable: bubblewrap (bwrap) is not installed in the container')
            args += ['--sandbox', 'workspace-write']
        # Codex intentionally filters the environment inherited by shell
        # commands. Pass only Bob's non-secret state paths and client scope;
        # never inherit the container environment wholesale because it also
        # contains admin credentials and deployment secrets.
        for key in self.SHELL_ENV_KEYS:
            value = environment.get(key)
            if value:
                args += ['-c', f'shell_environment_policy.set.{key}={json.dumps(str(value))}']
        for key, value in bob_mcp_config(environment):
            args += ['-c', f'{key}={json.dumps(value)}']
        if not session_id: args += ['--cd', str(workspace)]
        args += ['--json', '--skip-git-repo-check']
        # Conversation workspaces contain symlinks to image-owned skills and
        # CLI code under the application root. Hosted Codex must be told that
        # this root is an allowed sandbox directory, otherwise `.agents` is
        # rejected when the skill is loaded through the symlink.
        add_dirs = [str(Path(__file__).resolve().parents[1])]
        for key in ('BOB_STATE_ROOT', 'BOB_SHARED_STATE_ROOT'):
            root = environment.get(key)
            if root:
                resolved = str(Path(root).expanduser().resolve())
                if resolved not in add_dirs:
                    add_dirs.append(resolved)
        # `exec resume` does not accept --add-dir, and a resumed session does not
        # keep the folders it was started with: it could write only its workspace.
        # The same folders go in as config on every turn, first or resumed.
        if not session_id:
            for root in add_dirs:
                args += ['--add-dir', root]
        args += ['-c', f'sandbox_workspace_write.writable_roots={json.dumps(add_dirs)}']
        if policy.model: args += ['--model', policy.model]
        if session_id: args.append(session_id)
        args.append(prompt)
        return args, environment

    async def _execute(self, args, environment, workspace, policy, emit, cancel_event, session_id, translate):
        if not Path(workspace).exists(): Path(workspace).mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        self._debug('codex start session=%s cwd=%s args=%r', bool(session_id), workspace, args[:-1])
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(workspace),
            env=environment,
            start_new_session=True,
        )
        job_id = getattr(policy, 'job_id', None)
        if job_id:
            self.process_registry[job_id] = {
                'pid': proc.pid,
                'process_group_id': proc.pid,
                'started_monotonic': started,
            }
        thread_id = session_id; final = ''; errors = []
        async def read():
            return await self._read_jsonl(proc.stdout, policy.max_output_bytes, emit, session_id, translate, errors)
        task = None; stderr_task = asyncio.create_task(self._read_stderr(proc.stderr))
        try:
            task = asyncio.create_task(read())
            deadline = asyncio.get_running_loop().time() + policy.timeout_seconds
            while not task.done():
                if cancel_event and cancel_event.is_set():
                    self._kill_process_group(proc)
                    raise asyncio.CancelledError
                if asyncio.get_running_loop().time() >= deadline:
                    self._kill_process_group(proc, force=True)
                    raise RuntimeError(f'agent timed out after {policy.timeout_seconds} seconds')
                await asyncio.sleep(.05)
            thread_id, final = await task
            remaining = max(0.1, deadline - asyncio.get_running_loop().time())
            await asyncio.wait_for(proc.wait(), remaining)
            if cancel_event and cancel_event.is_set():
                raise asyncio.CancelledError
        except asyncio.TimeoutError:
            self._kill_process_group(proc, force=True); await proc.wait()
            raise RuntimeError(f'agent timed out after {policy.timeout_seconds} seconds') from None
        finally:
            if job_id:
                self.process_registry.pop(job_id, None)
            if proc.returncode is None:
                self._kill_process_group(proc, force=True); await proc.wait()
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            if not stderr_task.done():
                await asyncio.gather(stderr_task, return_exceptions=True)
        if translate is not None and getattr(translate, 'error', ''):
            raise RuntimeError(translate.error)
        if proc.returncode != 0:
            err = (await stderr_task).decode(errors='replace')[-4000:]
            self._debug('codex failed exit=%s duration=%.2fs stderr=%s', proc.returncode, time.monotonic() - started, err)
            raise RuntimeError(errors[-1] if errors else err or f'agent exited {proc.returncode}')
        self._debug('codex completed exit=0 duration=%.2fs session=%s', time.monotonic() - started, thread_id)
        return thread_id, final
