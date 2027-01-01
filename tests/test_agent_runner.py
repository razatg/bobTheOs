import asyncio
import json
from pathlib import Path
import os
import stat
import tempfile
import unittest
from unittest.mock import patch

from server.brain_events import CodexEvents
from server.codex_runner import codex_command
from server.agent_runner import AgentRunner, bob_mcp_config, compact_codex_event, custom_analysis_marker, estimate_usage, normalized_bob_error, redact_event_text, schedule_tool_marker


class AgentRunnerTests(unittest.TestCase):
    def test_first_bob_wings_it_call_becomes_safe_marker(self):
        catalog = {'type':'item.completed','item':{'type':'mcp_tool_call','server':'bob',
                   'tool':'bob_data_catalog','status':'completed','arguments':{}}}
        self.assertEqual(custom_analysis_marker(catalog), {
            'analysis_name':'Ad-hoc analysis','phase':'identified',
        })
        event = {'type':'item.completed','item':{'type':'mcp_tool_call','server':'bob',
                 'tool':'bob_analyze','status':'completed','arguments':{
                     'analysis_name':'Ad-group CPM anomalies','sources':{'private':'secret'}}}}
        self.assertEqual(custom_analysis_marker(event), {
            'analysis_name':'Ad-group CPM anomalies','phase':'analyzed',
        })
        self.assertEqual(compact_codex_event(event), {'type':'item.completed','item':{
            'type':'mcp_tool_call','status':'completed','server':'bob','tool':'bob_analyze',
            'label':'running an analysis'}})  # plain words only; arguments stay out
        event['item']['status'] = 'failed'
        self.assertIsNone(custom_analysis_marker(event))

    def test_mcp_child_environment_is_explicit_and_secret_minimal(self):
        values = dict(bob_mcp_config({
            'BOB_STATE_ROOT':'/safe/state','BOB_TURN_SOURCES':'{}','BOB_PACKAGE_SANDBOX':'process',
            'ADMIN_PASSWORD':'never-pass-this',
        }))
        args = values['mcp_servers.bob.args']
        self.assertEqual(values['mcp_servers.bob.command'], '/usr/bin/env')
        self.assertEqual(values['mcp_servers.bob.default_tools_approval_mode'], 'approve')
        self.assertEqual(values['mcp_servers.bob.enabled_tools'], [
            'bob_resolve_dates', 'bob_search', 'bob_memory_save', 'bob_plugin_fetch', 'bob_plugin_submit', 'bob_eval', 'bob_plugin_run', 'bob_make_live', 'bob_data_catalog', 'bob_prepare_data',
            'bob_analyze', 'bob_materialize_exploration', 'bob_verify_exploration', 'bob_publish_result', 'bob_record_decision',
            'bob_schedule_list', 'bob_schedule_create', 'bob_schedule_update',
            'bob_schedule_pause', 'bob_schedule_resume', 'bob_schedule_run_now',
            'bob_schedule_delete',
        ])   # no scope given: every tool
        self.assertEqual(args[0], '-i')
        self.assertIn('BOB_STATE_ROOT=/safe/state', args)
        self.assertIn('BOB_TURN_SOURCES={}', args)
        self.assertIn('BOB_PACKAGE_SANDBOX=process', args)   # the submit tool tests plugins the same way
        self.assertNotIn('BOB_EXPLORATION_DIR=', args)
        self.assertFalse(any('ADMIN_PASSWORD' in value for value in args))

    def test_a_turn_offers_only_the_tools_of_plugins_in_scope(self):
        google = ['bob_resolve_dates', 'bob_search', 'bob_memory_save', 'bob_eval', 'bob_plugin_run', 'bob_make_live', 'bob_data_catalog', 'bob_prepare_data', 'bob_analyze',
                  'bob_materialize_exploration', 'bob_verify_exploration', 'bob_publish_result', 'bob_record_decision']
        schedule = ['bob_schedule_list', 'bob_schedule_create', 'bob_schedule_update', 'bob_schedule_pause',
                    'bob_schedule_resume', 'bob_schedule_run_now', 'bob_schedule_delete']
        only_irf = dict(bob_mcp_config({'BOB_SCOPE_PACKAGES': 'irf'}))['mcp_servers.bob.enabled_tools']
        self.assertEqual(only_irf, ['bob_resolve_dates', 'bob_search', 'bob_memory_save', 'bob_eval', 'bob_plugin_run', 'bob_make_live'])
        both = dict(bob_mcp_config({'BOB_SCOPE_PACKAGES': 'google-ads,irf', 'BOB_SCOPE_ABILITIES': 'analysis'}))[
            'mcp_servers.bob.enabled_tools']
        self.assertEqual(both, google)   # analysis tools: a plugin in scope declares analysis
        builder = dict(bob_mcp_config({'BOB_SCOPE_PACKAGES': 'plugin-builder'}))['mcp_servers.bob.enabled_tools']
        self.assertEqual(builder, ['bob_resolve_dates', 'bob_search', 'bob_memory_save', 'bob_plugin_fetch', 'bob_plugin_submit', 'bob_eval', 'bob_plugin_run',
                                   'bob_make_live'])
        scheduler = dict(bob_mcp_config({'BOB_SCOPE_PACKAGES': 'scheduler'}))['mcp_servers.bob.enabled_tools']
        self.assertEqual(scheduler, ['bob_resolve_dates', 'bob_search', 'bob_memory_save', 'bob_eval', 'bob_plugin_run', 'bob_make_live', *schedule])   # only with Scheduler

    def test_claude_hides_the_tools_of_plugins_out_of_scope(self):
        from types import SimpleNamespace
        from server.claude_runner import claude_command
        policy = SimpleNamespace(environment={'BOB_SCOPE_PACKAGES': 'irf'}, model='', credentials={})
        args, _env = claude_command(AgentRunner, None, 'hi', '/tmp', policy)
        hidden = args[args.index('--disallowedTools') + 1:]
        self.assertIn('mcp__bob__bob_analyze', hidden)
        self.assertNotIn('mcp__bob__bob_resolve_dates', hidden)

    def test_completed_schedule_tool_is_detected_without_persisting_arguments(self):
        event = {'type':'item.completed','item':{'type':'mcp_tool_call','server':'bob',
                 'tool':'bob_schedule_create','status':'completed','arguments':{
                     'prompt':'private user prompt','day_of_week':'Monday','local_time':'03:00'}}}
        self.assertEqual(schedule_tool_marker(event), 'bob_schedule_create')
        compact = compact_codex_event(event)
        self.assertEqual(compact['item']['tool'], 'bob_schedule_create')
        self.assertNotIn('arguments', compact['item'])

    def test_exact_failed_bob_auth_marker_becomes_typed_event(self):
        event = {'type':'item.completed','item':{'type':'command_execution','status':'failed',
                 'command':'./bob fetch --query account_daily',
                 'aggregated_output':'BOB_ERROR_CODE=SIGN_IN_REQUIRED\nerror: connect first'}}
        self.assertEqual(normalized_bob_error(event), {
            'type':'bob.error','code':'SIGN_IN_REQUIRED',
        })
        event['item']['status'] = 'completed'
        self.assertIsNone(normalized_bob_error(event))
        event['item']['status'] = 'failed'
        event['item']['aggregated_output'] = 'error: SIGN_IN_REQUIRED was mentioned in prose'
        self.assertIsNone(normalized_bob_error(event))

    def test_sandbox_that_cannot_start_a_command_becomes_typed_event(self):
        event = {'type':'item.completed','item':{'type':'command_execution','status':'failed','command':'echo ok',
                 'aggregated_output':"bwrap: Can't mount proc on /proc: Operation not permitted\n"}}
        self.assertEqual(normalized_bob_error(event), {'type':'bob.error','code':'SANDBOX_BROKEN'})
        event['item']['aggregated_output'] = 'grep: no such file (mentions bwrap: in prose)'
        self.assertIsNone(normalized_bob_error(event))

    def test_jsonl_reader_emits_raw_command_then_typed_bob_error(self):
        async def exercise():
            stream = asyncio.StreamReader()
            stream.feed_data((json.dumps({'type':'item.completed','item':{
                'type':'command_execution','status':'failed',
                'aggregated_output':'BOB_ERROR_CODE=SIGN_IN_REQUIRED\nerror: connect first',
            }})+'\n').encode())
            stream.feed_eof(); events=[]
            async def emit(event): events.append(event)
            await AgentRunner._read_jsonl(stream, 10000, emit)
            self.assertEqual(events[-1], {'type':'bob.error','code':'SIGN_IN_REQUIRED'})
            self.assertEqual(len(events), 2)
        asyncio.run(exercise())

    def test_cumulative_usage_becomes_per_job_estimates_and_handles_reset(self):
        previous = {'input_tokens': 800, 'cached_input_tokens': 500, 'output_tokens': 80}
        current = {'input_tokens': 1100, 'cached_input_tokens': 700, 'output_tokens': 120}
        self.assertEqual(estimate_usage(current, previous), {
            'input_tokens': 300, 'cached_input_tokens': 200, 'output_tokens': 40,
        })
        reset = {'input_tokens': 90, 'cached_input_tokens': 50, 'output_tokens': 12}
        self.assertEqual(estimate_usage(reset, current), reset)

    def test_compact_event_keeps_usage_but_omits_command_arguments_and_large_output(self):
        usage = compact_codex_event({'type': 'turn.completed', 'usage': {
            'input_tokens': 123, 'cached_input_tokens': 45, 'output_tokens': 6,
            'irrelevant': 999,
        }})
        self.assertEqual(usage, {'type': 'turn.completed', 'usage': {
            'input_tokens': 123, 'cached_input_tokens': 45, 'output_tokens': 6,
        }})
        command = compact_codex_event({'type': 'item.completed', 'item': {
            'type': 'command_execution',
            'command': './bob fetch --developer-token super-secret --query account_daily',
            'status': 'completed', 'aggregated_output': 'x' * 100_000,
        }})
        encoded = json.dumps(command).encode()
        self.assertLessEqual(len(encoded), 8 * 1024)
        self.assertEqual(command['item']['tool'], 'bob')
        self.assertEqual(command['item']['subcommand'], 'fetch')
        self.assertNotIn('super-secret', encoded.decode())
        self.assertNotIn('aggregated_output', command['item'])
        self.assertEqual(compact_codex_event({'type':'bob.error','code':'SIGN_IN_REQUIRED'}),
                         {'type':'bob.error','code':'SIGN_IN_REQUIRED'})

    def test_a_plugin_run_keeps_its_command_line_with_file_names_not_paths(self):
        run = compact_codex_event({'type': 'item.completed', 'item': {
            'type': 'mcp_tool_call', 'server': 'bob', 'tool': 'bob_plugin_run', 'status': 'completed',
            'arguments': {'plugin': 'google-ads-dist',
                          'command': 'script --file /data/client/runtime/conversations/c1/workspace/review.py'}}})
        self.assertEqual(run['item']['command_line'], 'script --file review.py')
        fetch = compact_codex_event({'type': 'item.completed', 'item': {
            'type': 'command_execution', 'status': 'completed',
            'command': './bob run google-ads-dist fetch --gaql low.sql --from 2026-12-17 --api-key=abc123 --token xyz'}})
        self.assertEqual(fetch['item']['command_line'],
                         'fetch --gaql low.sql --from 2026-12-17 --api-key [REDACTED] --token [REDACTED]')

    def test_the_turns_plan_is_kept_in_its_event(self):
        plan = {'asked': 'Which bids to change', 'data': 'campaign_daily, 21 days; today\'s bids',
                'approach': 'references/bid-budget-algorithm.md', 'deliver': 'a table, then a proposal'}
        event = compact_codex_event({'type': 'item.completed', 'item': {
            'type': 'mcp_tool_call', 'server': 'bob', 'tool': 'bob_eval', 'status': 'completed', 'arguments': plan}})
        self.assertEqual(event['item']['plan'], plan)
        self.assertEqual(event['item']['label'], 'planning')

    def test_compact_event_redacts_secret_and_path_from_preview(self):
        event = compact_codex_event({'type': 'error', 'message':
                                     'developer_token=abc123 failed at /Users/someone/private/file'})
        self.assertIn('[REDACTED]', event['error'])
        self.assertIn('[path]', event['error'])
        self.assertNotIn('abc123', event['error'])
        self.assertLessEqual(len(redact_event_text('é' * 3000, 2048).encode()), 2048)

    def test_timeout_is_explicit_and_process_group_is_stopped(self):
        async def exercise():
            with tempfile.TemporaryDirectory() as directory:
                executable = os.path.join(directory, 'fake-codex')
                with open(executable, 'w', encoding='utf-8') as handle:
                    handle.write('#!/bin/sh\nsleep 30\n')
                os.chmod(executable, os.stat(executable).st_mode | stat.S_IXUSR)
                runner = AgentRunner(executable=executable)

                async def emit(_event):
                    pass

                with patch.object(AgentRunner, '_hosted_sandbox_available', return_value=True):
                    with self.assertRaisesRegex(RuntimeError, 'agent timed out after 1 seconds'):
                        await runner.run('codex', None, 'test', directory,
                                         type('Policy', (), {'environment': None, 'model': None,
                                                             'timeout_seconds': 1,
                                                             'max_output_bytes': 1000})(),
                                         emit)

        asyncio.run(exercise())

    def test_large_codex_jsonl_event_exceeds_default_stream_line_limit(self):
        async def exercise():
            stream = asyncio.StreamReader(limit=64 * 1024)
            response = 'x' * (128 * 1024)
            stream.feed_data((json.dumps({
                'type': 'item.completed',
                'item': {'type': 'agent_message', 'text': response},
            }) + '\n').encode())
            stream.feed_eof()
            events = []

            async def emit(event):
                events.append(event)

            thread_id, final = await AgentRunner._read_jsonl(
                stream, 2_000_000, emit, 'existing-session'
            )
            self.assertEqual(thread_id, 'existing-session')
            self.assertEqual(final, response)
            self.assertEqual(len(events), 1)

        asyncio.run(exercise())

    def test_a_failed_codex_run_reports_codexs_reason_not_its_stdin_banner(self):
        refusal = json.dumps({'type': 'error', 'status': 400, 'error': {
            'type': 'invalid_request_error', 'message': "The 'gpt-6-luna' model is not supported."}})
        events = '\n'.join(json.dumps(e) for e in ({'type': 'error', 'message': refusal},
                                                    {'type': 'turn.failed', 'error': {'message': refusal}}))
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'events.jsonl').write_text(events + '\n')
            fake = Path(tmp) / 'codex'
            fake.write_text('#!/bin/sh\necho "Reading additional input from stdin..." >&2\n'
                            f'cat "{tmp}/events.jsonl"\nexit 1\n')
            fake.chmod(0o755)
            policy = type('Policy', (), {'timeout_seconds': 10, 'max_output_bytes': 100_000, 'job_id': None})()

            async def emit(_event):
                pass

            with self.assertRaises(RuntimeError) as failed:
                asyncio.run(AgentRunner()._execute([str(fake)], dict(os.environ), tmp, policy, emit, None, None, CodexEvents()))
        self.assertEqual(str(failed.exception), "The 'gpt-6-luna' model is not supported.")

    def test_codex_output_limit_is_still_enforced(self):
        async def exercise():
            stream = asyncio.StreamReader()
            stream.feed_data(b'x' * 100)
            stream.feed_eof()

            async def emit(_event):
                pass

            with self.assertRaisesRegex(RuntimeError, 'agent output limit exceeded'):
                await AgentRunner._read_jsonl(stream, 50, emit)

        asyncio.run(exercise())

    def test_codex_never_bypasses_its_sandbox(self):
        policy = type('Policy', (), {'environment': None, 'model': None})()
        with patch.dict(os.environ, {'BOB_RUNTIME': 'desktop'}), \
                patch.object(AgentRunner, '_hosted_sandbox_available', return_value=True):
            args, _ = codex_command(AgentRunner(executable='codex'), None, 'hi', '/tmp/ws', policy)
        self.assertIn('sandbox_mode="workspace-write"', args)
        self.assertFalse(any('dangerously' in arg for arg in args))

    def test_a_resumed_codex_turn_can_write_the_same_folders_as_the_first(self):
        policy = type('Policy', (), {'environment': {'BOB_STATE_ROOT': '/tmp/bob-state'}, 'model': None})()

        def writable(args):
            setting = next(arg for arg in args if arg.startswith('sandbox_workspace_write.writable_roots='))
            return json.loads(setting.split('=', 1)[1])

        with patch.object(AgentRunner, '_hosted_sandbox_available', return_value=True):
            first, _ = codex_command(AgentRunner(executable='codex'), None, 'hi', '/tmp/ws', policy)
            resumed, _ = codex_command(AgentRunner(executable='codex'), 'thread-1', 'again', '/tmp/ws', policy)
        self.assertIn(os.path.realpath('/tmp/bob-state'), writable(first))
        self.assertEqual(writable(first), writable(resumed))
        self.assertNotIn('--add-dir', resumed)

    def test_codex_refuses_to_run_without_bwrap(self):
        policy = type('Policy', (), {'environment': None, 'model': None})()
        with patch.object(AgentRunner, '_hosted_sandbox_available', return_value=False):
            with self.assertRaisesRegex(RuntimeError, 'sandbox is unavailable'):
                codex_command(AgentRunner(executable='codex'), None, 'hi', '/tmp/ws', policy)

    def test_codex_sessions_from_before_the_sandbox_start_afresh_once(self):
        from server.models import Store
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'metadata.sqlite3')
            store = Store(path)
            stamp = '2026-12-01T00:00:00+00:00'
            store.run('INSERT INTO users (id,email_or_identifier,password_hash,role,status,password_must_change,created_at,last_login_at) VALUES (?,?,?,?,?,?,?,?)', ('u', 'u@example.com', 'h', 'member', 'approved', 0, stamp, None))
            store.run('INSERT INTO client_instances (id,slug,display_name,worker_ref,status,created_at) VALUES (?,?,?,?,?,?)',
                      ('c', 'c', 'C', 'c', 'active', stamp))
            for cid, brain in (('old-codex', 'codex'), ('claude', 'claude')):
                store.run('INSERT INTO conversations (id,user_id,client_instance_id,agent_backend,agent_session_id,'
                          'workspace_id,title,created_at,last_activity_at) VALUES (?,?,?,?,?,?,?,?,?)',
                          (cid, 'u', 'c', brain, 'sess-' + cid, cid, 'Chat', stamp, stamp))
            store.run("DELETE FROM migrations WHERE name='codex-sessions-sandboxed'")  # as before this release
            store.close()
            store = Store(path)
            sessions = {row[0]: row[1] for row in store.all('SELECT id, agent_session_id FROM conversations')}
            self.assertEqual(sessions, {'old-codex': None, 'claude': 'sess-claude'})
            store.run("UPDATE conversations SET agent_session_id='new' WHERE id='old-codex'")
            store.close()
            store = Store(path)  # runs only once
            self.assertEqual(store.one("SELECT agent_session_id FROM conversations WHERE id='old-codex'")[0], 'new')
            store.close()


if __name__ == '__main__':
    unittest.main()
