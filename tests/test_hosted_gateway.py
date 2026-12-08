"""Phase 1 gateway tests; the agent process is replaced with a deterministic fake."""
import os
import json
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]

from packages.google_ads import web as google_ads
from tests.google_fixtures import add_google_account, configure_google_app, connect_google, grant

class FakeRunner:
    def __init__(self):
        self.calls = []
    async def run(self, backend, session_id, prompt, workspace, policy, emit, cancel_event=None):
        user_prompt = prompt.split('User message:\n', 1)[1] if 'User message:\n' in prompt else prompt
        self.calls.append({
            'backend': backend,
            'session_id': session_id,
            'prompt': prompt,
            'user_prompt': user_prompt,
            'workspace': str(workspace),
            'environment': dict(policy.environment or {}),
        })
        await emit({'type':'thread.started','thread_id':session_id or 'thread-one'})
        await emit({'type':'command','message':'fake bob command'})
        return (session_id or 'thread-one', f'Bob received: {user_prompt}')

class ChatMediaRunner(FakeRunner):
    def __init__(self, filename, payload):
        self.filename=filename
        self.payload=payload
        self.calls=[]

    async def run(self, backend, session_id, prompt, workspace, policy, emit, cancel_event=None):
        output=Path(workspace)/'.chat-media'/self.filename
        output.parent.mkdir(parents=True,exist_ok=True)
        output.write_bytes(self.payload)
        await emit({'type':'thread.started','thread_id':session_id or 'media-thread'})
        return session_id or 'media-thread', (
            'Here it is again.\n\n'
            f'[[chat-media:{self.filename}|Generated media]]'
        )

class ChatFilesRunner(FakeRunner):
    """Hands over several files in one reply."""
    def __init__(self, files):
        self.files=files
        self.calls=[]

    async def run(self, backend, session_id, prompt, workspace, policy, emit, cancel_event=None):
        self.calls.append({'prompt':prompt})
        for name,payload in self.files.items():
            output=Path(workspace)/'.chat-media'/name
            output.parent.mkdir(parents=True,exist_ok=True)
            output.write_bytes(payload)
        await emit({'type':'thread.started','thread_id':session_id or 'files-thread'})
        markers='\n'.join(f'[[chat-media:{name}|{name}]]' for name in self.files)
        return session_id or 'files-thread', f'Here are the cities. Open the CSV in Excel.\n\n{markers}'

class FetchRunner(FakeRunner):
    async def run(self, backend, session_id, prompt, workspace, policy, emit, cancel_event=None):
        await emit({'type':'bob.error','code':'GOOGLE_AUTH_REQUIRED'})
        raise RuntimeError('Google Ads authorization is required')

class BrokenSandboxRunner(FakeRunner):
    async def run(self, backend, session_id, prompt, workspace, policy, emit, cancel_event=None):
        await emit({'type':'bob.error','code':'SANDBOX_BROKEN'})
        return session_id or 'sandbox-thread', 'I can only see a truncated preview; please upload the CSV again.'

class UnrelatedFetchFailureRunner(FakeRunner):
    async def run(self, backend, session_id, prompt, workspace, policy, emit, cancel_event=None):
        await emit({'type':'item.completed','item':{'type':'command_execution','command':'./bob fetch --query account_daily && git push && printf write apply','status':'failed'}})
        raise RuntimeError('query file is invalid')

class OffScopeRunner(FakeRunner):
    async def run(self, backend, session_id, prompt, workspace, policy, emit, cancel_event=None):
        user_prompt = prompt.split('User message:\n', 1)[1] if 'User message:\n' in prompt else prompt
        self.calls.append({
            'backend': backend,
            'session_id': session_id,
            'prompt': prompt,
            'user_prompt': user_prompt,
            'workspace': str(workspace),
            'environment': dict(policy.environment or {}),
        })
        await emit({'type':'command','message':'fake bob command'})
        return (session_id or 'thread-one', '[[BOB_OUT_OF_SCOPE]] Outside Bob scope.')

class TimeoutRunner(FakeRunner):
    async def run(self, *args, **kwargs):
        raise RuntimeError('agent timed out after 600 seconds')

class SlowRunner(FakeRunner):
    async def run(self, *args, **kwargs):
        import asyncio
        await asyncio.sleep(.25)
        return await super().run(*args, **kwargs)

class UsageRunner(FakeRunner):
    async def run(self, backend, session_id, prompt, workspace, policy, emit, cancel_event=None):
        self.calls.append({'backend':backend,'session_id':session_id,'prompt':prompt,
                           'workspace':str(workspace),'environment':dict(policy.environment or {})})
        cumulative = 1100 if session_id else 600
        await emit({'type':'thread.started','thread_id':session_id or 'usage-thread'})
        await emit({'type':'turn.completed','usage':{
            'input_tokens':cumulative,'cached_input_tokens':cumulative // 2,'output_tokens':100,
        },'large_ignored_field':'x' * 100_000})
        return (session_id or 'usage-thread', 'Usage response')

class CustomAnalysisRunner(FakeRunner):
    async def run(self, backend, session_id, prompt, workspace, policy, emit, cancel_event=None):
        await emit({'type':'thread.started','thread_id':session_id or 'analysis-thread'})
        await emit({'type':'item.completed','item':{
            'type':'mcp_tool_call','server':'bob','tool':'bob_data_catalog','status':'completed',
            'arguments':{},
        }})
        await emit({'type':'item.completed','item':{
            'type':'mcp_tool_call','server':'bob','tool':'bob_analyze','status':'completed',
            'arguments':{'analysis_name':'Ad-group CPM anomalies','operations':['private']},
        }})
        return (session_id or 'analysis-thread', 'Two ad groups need review.')

class SchedulingRunner(FakeRunner):
    """Plays Bob with the Scheduler skill: reads the message and calls the matching schedule tool."""
    async def run(self, backend, session_id, prompt, workspace, policy, emit, cancel_event=None):
        from lib.bob.mcp.server import (
            bob_schedule_create, bob_schedule_pause, bob_schedule_resume, bob_schedule_run_now,
        )
        user_prompt = prompt.split('User message:\n', 1)[1] if 'User message:\n' in prompt else prompt
        self.calls.append({'prompt':prompt,'user_prompt':user_prompt,'environment':dict(policy.environment or {})})
        await emit({'type':'thread.started','thread_id':session_id or 'schedule-thread'})
        words = user_prompt.casefold()
        if 'scheduled ·' in words:
            return (session_id or 'schedule-thread', 'Paused 2 ads with CTR under 0.5%. Nothing else changed.')
        with patch.dict(os.environ, policy.environment or {}, clear=False):
            if words.startswith('every day'):
                tool, result = 'bob_schedule_create', bob_schedule_create('Summarise yesterday', 'daily', '9 am')
            elif words.startswith('every'):
                tool, result = 'bob_schedule_create', bob_schedule_create(
                    'Which ads have CTR under 0.5%? Pause them.', 'Monday and Friday', '3 am')
            elif words.startswith('pause'):
                tool, result = 'bob_schedule_pause', bob_schedule_pause(self.task_id)
            elif words.startswith('resume'):
                tool, result = 'bob_schedule_resume', bob_schedule_resume(self.task_id)
            else:
                tool, result = 'bob_schedule_run_now', bob_schedule_run_now(self.task_id)
        await emit({'type':'item.completed','item':{
            'type':'mcp_tool_call','server':'bob','tool':tool,'status':'completed','arguments':{},
        }})
        if not result.get('ok'):
            return (session_id or 'schedule-thread', result['error']['message'])
        self.task_id = getattr(self, 'task_id', '') or result['task']['task_id']
        return (session_id or 'schedule-thread', f"{result['action']}: {result['task']['schedule']}")

class GatewayTests(unittest.TestCase):
    def test_answers_are_agent_verified_without_a_gateway_gate_or_retry(self):
        import time
        from unittest.mock import AsyncMock
        from server.app import scope_wrapped_prompt
        csrf = self.bootstrap()
        for raw, expected in (
            ('Here is a draft video concept with three scenes.', 'Here is a draft video concept with three scenes.'),
            (json.dumps({'answer': 'Draft copy for review.', 'claims': [],
                         'plans': [{'path': 'not-saved.yaml', 'kind': 'copy'}]}), 'Draft copy for review.'),
            ('```json\n' + json.dumps({'answer': 'CPI is 999.', 'claims': []}) + '\n```', 'CPI is 999.'),
        ):
            with self.subTest(raw=raw):
                conversation = self.client.post('/api/conversations', headers={'X-CSRF-Token': csrf}).json()['id']
                self.app.state.runner.run = AsyncMock(return_value=('test-thread', raw))
                sent = self.client.post(f'/api/conversations/{conversation}/messages',
                    headers={'X-CSRF-Token': csrf}, json={'content': 'Review the campaign draft'})
                for _ in range(100):
                    job = self.client.get('/api/jobs/' + sent.json()['job_id']).json()
                    if job['status'] not in ('queued', 'running'):
                        break
                    time.sleep(.01)
                self.assertEqual(job['status'], 'completed')
                messages = self.client.get(f'/api/conversations/{conversation}').json()['messages']
                self.assertEqual(messages[-1]['content'], expected)
                self.assertEqual(self.app.state.runner.run.await_count, 1)
                self.assertIsNone(self.app.state.store.one(
                    "SELECT payload FROM job_events WHERE job_id=? AND event_type='answer_check'", (job['id'],)))
        prompt = scope_wrapped_prompt('Review the draft')
        self.assertNotIn('ANSWER CONTRACT', prompt)
        self.assertIn('Fix recoverable tool failures', prompt)

    def test_goals_survive_hosted_profile_regeneration(self):
        from packages.google_ads.web import account_settings
        from lib.bob.platform.core import load_profile
        csrf = self.bootstrap()
        store = self.app.state.store
        client_id = store.one('SELECT id FROM client_instances')['id']
        user_id = store.one('SELECT id FROM users WHERE role="admin"')['id']
        base = f'/api/admin/clients/{client_id}/packages/google-ads/accounts'
        refused = self.client.post(base, headers={'X-CSRF-Token': csrf}, json={'customer_id': '1234567890'})
        self.assertEqual(refused.status_code, 409, refused.text)
        self.client.put(f'/api/admin/clients/{client_id}/packages/google-ads/enabled', headers={'X-CSRF-Token': csrf}, json={'enabled': True})
        created = self.client.post(base, headers={'X-CSRF-Token': csrf},
                                   json={'customer_id': '1234567890', 'account_name': 'Example'})
        self.assertEqual(created.status_code, 200, created.text)
        account = created.json()['id']
        configured = self.client.patch(f'{base}/{account}', headers={'X-CSRF-Token': csrf},
            json={'primary_goal': 'installs', 'currency': 'inr', 'cac_ceiling': 75, 'bid_budget_change_pct': 5})
        self.assertEqual(configured.status_code, 200, configured.text)
        renamed = self.client.patch(f'{base}/{account}',
            headers={'X-CSRF-Token': csrf}, json={'account_name': 'Renamed', 'customer_id': '1234567890', 'is_active': True})
        self.assertEqual(renamed.status_code, 200, renamed.text)
        preserved = renamed.json()
        self.assertEqual((preserved['primary_goal'], preserved['currency'], preserved['cac_ceiling'],
                          preserved['bid_budget_change_pct'], preserved['campaign_goal_type']),
                         ('installs', 'INR', 75, 5, 'app_installs'))
        updated = self.client.patch(f'{base}/{account}',
            headers={'X-CSRF-Token': csrf}, json={'customer_id': '1234567890', 'is_active': True})
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json()['account_name'], 'Renamed')
        goals = {'objective': 'Grow efficiently', 'targets': {'cpi': 40},
                 'usual_approach': {'cac_reference': 75, 'typical_change_pct': 5, 'preferred_wait_days': 14},
                 'priority_order': ['monthly budget', 'efficiency', 'volume'], 'review_date': '2026-12-31'}
        saved = self.client.put(f'{base}/{account}/goals', headers={'X-CSRF-Token': csrf}, json=goals)
        self.assertEqual(saved.status_code, 200, saved.text)
        root = Path(self.tmp.name) / 'runtime-goals'
        root.mkdir()
        for _ in range(2):
            settings = account_settings(store, user_id, client_id)['1234567890']
            packages = root / 'packages.json'
            packages.write_text(json.dumps({'google-ads': {'resources': {'Renamed': str(root)}, 'resource_info': {
                'Renamed': {'external_id': '1234567890', 'settings': settings}}}}))
            with patch.dict(os.environ, {'BOB_PACKAGES_FILE': str(packages)}):
                profile = load_profile()
            self.assertEqual((profile['google_ads_customer_id'], profile['account_name']), ('1234567890', 'Renamed'))
            self.assertEqual(profile['goals']['priority_order'], goals['priority_order'])
            self.assertEqual(profile['goals']['targets'], {'cpi': 40})
            self.assertEqual(profile['goals']['usual_approach'], goals['usual_approach'])
            self.assertEqual((profile['primary_goal'], profile['cac_ceiling']), ('installs', 75))

        from packages.google_ads.apply.goals import with_goal_aliases
        profile['goals']['usual_approach']['typical_change_pct'] = 15
        self.assertEqual(with_goal_aliases(profile)['bid_budget_change_pct'], 15)

    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.db=str(Path(self.tmp.name)/'metadata.sqlite3')
        self.workspace=str(Path(self.tmp.name)/'workspace')
        self.env=patch.dict(os.environ, {'BOB_METADATA_DB':self.db,'BOB_STATE_ROOT':self.workspace,'BOB_SECRET_ROOT':str(Path(self.tmp.name)/'secrets'),'ADMIN_BOOTSTRAP_SECRET':'test-bootstrap','ADMIN_IDENTIFIER':'','ADMIN_PASSWORD':''}, clear=False)
        self.env.start()
        from server.app import app
        self.app=app; self.client=TestClient(app); self.client.__enter__(); self.app.state.runner=FakeRunner()
    def tearDown(self):
        self.client.__exit__(None,None,None); self.env.stop(); self.tmp.cleanup()
    def create_client(self, admin_csrf, payload):
        """Create a client, then add its Google Ads accounts and give the first user read access (as Admin would)."""
        payload=dict(payload); accounts=payload.pop('accounts',[]); mcc_id=payload.pop('mcc_id',''); mcc_name=payload.pop('mcc_name','')
        h={'X-CSRF-Token':admin_csrf}
        created=self.client.post('/api/admin/clients',headers=h,json=payload)
        if created.status_code!=200: return created
        client_id=created.json()['client']['id']; owner=created.json()['user']['id']
        if accounts or mcc_id or mcc_name:
            self.client.put(f'/api/admin/clients/{client_id}/packages/google-ads/enabled',headers=h,json={'enabled':True})
        for account in accounts:
            added=self.client.post(f'/api/admin/clients/{client_id}/packages/google-ads/accounts',headers=h,json=account)
            self.assertEqual(added.status_code,200,added.text)
            self.client.post(f'/api/admin/clients/{client_id}/resources/{added.json()["id"]}/grants',headers=h,json={'user_id':owner,'permission':'read'})
        if mcc_id or mcc_name:
            self.client.put(f'/api/admin/clients/{client_id}/packages/google-ads/manager-account',headers=h,json={'mcc_id':mcc_id,'mcc_name':mcc_name})
        return created
    def configure_google(self, admin_csrf, payload):
        """Save the Google Ads app settings and, when given, the client's MCC."""
        h={'X-CSRF-Token':admin_csrf}
        app_settings={k:payload[k] for k in ('developer_token','client_id','client_secret','oauth_client_json') if k in payload}
        response=self.client.put('/api/admin/packages/google-ads/app',headers=h,json=app_settings)
        if response.status_code!=200 or not payload.get('mcc_id'): return response
        client_id=payload.get('client_instance_id') or self.app.state.store.one('SELECT id FROM client_instances ORDER BY created_at LIMIT 1')['id']
        return self.client.put(f'/api/admin/clients/{client_id}/packages/google-ads/manager-account',headers=h,json={'mcc_id':payload['mcc_id'],'mcc_name':payload.get('mcc_name','')})
    def bootstrap(self):
        r=self.client.post('/auth/bootstrap',json={'secret':'test-bootstrap','identifier':'admin','password':'a-secure-password','client_name':'Test Client'})
        self.assertEqual(r.status_code,200,r.text); return r.json()['csrf']

    def test_user_response_hides_internal_steps_but_allows_explicit_technical_help(self):
        from server.app import sanitize_user_response
        internal='''I will retrieve the spend.\n```sh\n./bob fetch --query campaign_daily\n```\n[Ownly W35 Analysis](/data/client/runtime/conversations/demo/workspace/wiki/1112223333/analyses/ownly-w35.md)\nCSV: wiki/1112223333/action-items/plan.csv\nInternal: wiki/1112223333/action-items/plan.yaml\nSee /data/client/logs/pull-log.jsonl.'''
        shown=sanitize_user_response(internal,customer_id='111-222-3333')
        self.assertNotIn('./bob',shown)
        self.assertNotIn('/data/client',shown)
        self.assertIn('I will retrieve the spend.',shown)
        self.assertIn('[[artifact:wiki/1112223333/analyses/ownly-w35.md|Ownly W35 Analysis]]',shown)
        self.assertIn('[[artifact:wiki/1112223333/action-items/plan.csv|Plan]]',shown)
        self.assertNotIn('plan.yaml',shown)
        blocked=sanitize_user_response('wiki/9998887777/secret.md',customer_id='1112223333')
        self.assertEqual(blocked,'[artifact unavailable]')
        nested=sanitize_user_response(
            '[Open review]( [[artifact:wiki/1112223333/creative-runs/run-1/index.md|Index]])',
            customer_id='1112223333',
        )
        self.assertEqual(nested,'[[artifact:wiki/1112223333/creative-runs/run-1/index.md|Open review]]')
        generic=sanitize_user_response(
            '[[ARTIFACT: wiki/1112223333/creative-runs/run-1/index.md|Review]]',
            customer_id='1112223333',
        )
        self.assertEqual(generic,'[[artifact:wiki/1112223333/creative-runs/run-1/index.md|Review]]')
        technical=sanitize_user_response(internal,technical=True)
        self.assertNotIn('/data/client',technical)
        self.assertIn('./bob fetch',technical)
    def test_plan_links_use_readable_review_and_approval_hashes_stay_internal(self):
        from server.app import STATE_ROOT, sanitize_user_response
        review = STATE_ROOT / 'wiki' / '1112223333' / 'action-items' / 'plan.review.csv'
        review.parent.mkdir(parents=True, exist_ok=True)
        review.write_text('campaign_id,proposed_target_cpa\n1,110\n')
        digest = 'a' * 64
        answer = ('Ready for your approval.\n'
                  '[Plan](/data/client/wiki/1112223333/action-items/plan.yaml)\n'
                  f'Validated approval hash:\n`{digest}`\n')
        shown = sanitize_user_response(answer, customer_id='1112223333')
        self.assertIn('Ready for your approval.', shown)
        self.assertIn('[[artifact:wiki/1112223333/action-items/plan.review.csv|Review proposal and results]]', shown)
        self.assertNotIn('artifact unavailable', shown)
        self.assertNotIn(digest, shown)
        self.assertNotIn('approval hash', shown)
        self.assertEqual(sanitize_user_response('[Plan](wiki/1112223333/action-items/plan.yaml)',
                                               customer_id='9998887777'), '[artifact unavailable]')
        self.assertIn(digest, sanitize_user_response(answer, customer_id='1112223333', technical=True))

    def test_health_and_bootstrap_login(self):
        self.assertEqual(self.client.get('/api/health').json()['status'],'ok')
        csrf=self.bootstrap(); self.assertTrue(csrf)
        self.assertTrue(self.client.get('/auth/session').json()['authenticated'])
        self.client.post('/auth/logout',headers={'X-CSRF-Token':csrf})
        self.assertFalse(self.client.get('/auth/session').json()['authenticated'])

    def test_admin_data_explorer_is_read_only_and_blocks_sensitive_paths(self):
        csrf=self.bootstrap()
        raw=Path(self.workspace)/'runtime'/'conversations'/'demo'/'state'/'garf'/'outputs'/'raw'/'demo.csv'
        raw.parent.mkdir(parents=True,exist_ok=True); raw.write_text('asset_id,asset_name\n1,Headline\n')
        listed=self.client.get('/api/admin/data-explorer?kind=raw',headers={'X-CSRF-Token':csrf})
        self.assertEqual(listed.status_code,200,listed.text); self.assertTrue(any(x['path'].endswith('demo.csv') for x in listed.json()['files']))
        shown=self.client.get('/api/admin/data-explorer/file?path='+str(raw.relative_to(self.workspace)),headers={'X-CSRF-Token':csrf})
        self.assertEqual(shown.json()['content'],'asset_id,asset_name\n1,Headline\n')
        secret=Path(self.workspace)/'secrets'/'x.txt'; secret.parent.mkdir(); secret.write_text('nope')
        self.assertEqual(self.client.get('/api/admin/data-explorer/file?path=secrets/x.txt',headers={'X-CSRF-Token':csrf}).status_code,404)

    def test_chat_upload_is_persistent_attached_and_materialized_for_bob(self):
        csrf=self.bootstrap()
        png=b'\x89PNG\r\n\x1a\n'+b'validated-image-bytes'
        uploaded=self.client.post(
            '/api/assets?filename=campaign-reference.png',
            headers={'X-CSRF-Token':csrf,'Content-Type':'image/png'},content=png,
        )
        self.assertEqual(uploaded.status_code,200,uploaded.text)
        asset=uploaded.json()
        self.assertEqual(asset['name'],'campaign-reference.png')
        self.assertEqual(asset['media_type'],'image/png')
        stored=self.app.state.store.one('SELECT * FROM client_assets WHERE id=?',(asset['id'],))
        from server.app import STATE_ROOT
        self.assertTrue((STATE_ROOT/stored['storage_relpath']).is_file())

        conversation=self.client.post('/api/conversations',headers={'X-CSRF-Token':csrf}).json()['id']
        sent=self.client.post(
            f'/api/conversations/{conversation}/messages',headers={'X-CSRF-Token':csrf},
            json={'content':'Review this creative','attachment_ids':[asset['id']]},
        )
        self.assertEqual(sent.status_code,200,sent.text)
        import time; time.sleep(.05)
        shown=self.client.get(f'/api/conversations/{conversation}').json()['messages'][0]
        self.assertEqual(shown['attachments'],[asset])
        call=self.app.state.runner.calls[-1]
        self.assertIn('campaign-reference.png (image/png',call['prompt'])
        materialized=Path(call['workspace'])/'.attachments'/sent.json()['message_id']/asset['id']/'original.png'
        self.assertEqual(materialized.read_bytes(),png)
        downloaded=self.client.get(asset['download_url'])
        self.assertEqual(downloaded.content,png)
        self.assertIn('campaign-reference.png',downloaded.headers['content-disposition'])

    def test_an_attached_zip_reaches_bob_under_its_own_name(self):
        csrf=self.bootstrap()
        import io, zipfile
        buffer=io.BytesIO()
        with zipfile.ZipFile(buffer,'w') as bundle:
            bundle.writestr('dv360/pacing.py','print(1)\n')
        uploaded=self.client.post('/api/assets?filename=dv360.zip',headers={'X-CSRF-Token':csrf},content=buffer.getvalue())
        self.assertEqual(uploaded.status_code,200,uploaded.text)
        asset=uploaded.json()
        conversation=self.client.post('/api/conversations',headers={'X-CSRF-Token':csrf}).json()['id']
        sent=self.client.post(f'/api/conversations/{conversation}/messages',headers={'X-CSRF-Token':csrf},
                              json={'content':'I want to create a plugin','attachment_ids':[asset['id']]})
        self.assertEqual(sent.status_code,200,sent.text)
        import time
        for _ in range(100):
            job=self.client.get(f"/api/jobs/{sent.json()['job_id']}").json()
            if job['status'] not in ('queued','running'): break
            time.sleep(.02)
        self.assertEqual(job['status'],'completed',job)
        call=self.app.state.runner.calls[-1]
        self.assertIn('dv360.zip (application/zip',call['prompt'])
        materialized=Path(call['workspace'])/'.attachments'/sent.json()['message_id']/asset['id']/'dv360.zip'
        self.assertEqual(materialized.read_bytes(),buffer.getvalue())

    def test_generated_image_becomes_an_assistant_attachment(self):
        csrf=self.bootstrap()
        self.app.state.runner=ChatMediaRunner('master.png',b'\x89PNG\r\n\x1a\nimage-bytes')
        conversation=self.client.post('/api/conversations',headers={'X-CSRF-Token':csrf}).json()['id']
        sent=self.client.post(
            f'/api/conversations/{conversation}/messages',headers={'X-CSRF-Token':csrf},
            json={'content':'Show the generated creative'},
        )
        self.assertEqual(sent.status_code,200,sent.text)
        import time; time.sleep(.05)
        messages=self.client.get(f'/api/conversations/{conversation}').json()['messages']
        reply=messages[-1]
        self.assertEqual(reply['role'],'assistant')
        self.assertNotIn('chat-media:',reply['content'])
        self.assertEqual(len(reply['attachments']),1)
        asset=reply['attachments'][0]
        self.assertEqual(asset['media_type'],'image/png')
        self.assertEqual(self.client.get(asset['download_url']).content,b'\x89PNG\r\n\x1a\nimage-bytes')
        self.assertEqual(
            self.client.get(f'/api/conversations/{conversation}').json()['messages'][-1]['attachments'],
            [asset],
        )

    def test_generated_video_becomes_an_assistant_attachment(self):
        csrf=self.bootstrap()
        self.app.state.runner=ChatMediaRunner('master.mp4',b'\x00\x00\x00\x18ftypisomvideo-bytes')
        conversation=self.client.post('/api/conversations',headers={'X-CSRF-Token':csrf}).json()['id']
        sent=self.client.post(
            f'/api/conversations/{conversation}/messages',headers={'X-CSRF-Token':csrf},
            json={'content':'Show the generated video'},
        )
        self.assertEqual(sent.status_code,200,sent.text)
        import time; time.sleep(.05)
        attachment=self.client.get(f'/api/conversations/{conversation}').json()['messages'][-1]['attachments'][0]
        self.assertEqual(attachment['media_type'],'video/mp4')

    def test_a_csv_and_a_chart_are_handed_over_as_downloads(self):
        csrf=self.bootstrap()
        csv=b'city,bucket,spend\nPune,A,1200\n'
        self.app.state.runner=ChatFilesRunner({'cities.csv':csv,'chart.png':b'\x89PNG\r\n\x1a\nimage-bytes'})
        conversation=self.client.post('/api/conversations',headers={'X-CSRF-Token':csrf}).json()['id']
        sent=self.client.post(
            f'/api/conversations/{conversation}/messages',headers={'X-CSRF-Token':csrf},
            json={'content':'Give me the city table as a file'},
        )
        self.assertEqual(sent.status_code,200,sent.text)
        import time; time.sleep(.05)
        reply=self.client.get(f'/api/conversations/{conversation}').json()['messages'][-1]
        self.assertNotIn('chat-media:',reply['content'])
        self.assertEqual([a['media_type'] for a in reply['attachments']],['text/csv','image/png'])
        self.assertEqual(self.client.get(reply['attachments'][0]['download_url']).content,csv)
        self.assertIn('CSV',self.app.state.runner.calls[-1]['prompt'])   # Bob is told it can hand over a CSV

    def test_generated_media_rejects_an_unsafe_marker_path(self):
        csrf=self.bootstrap()
        self.app.state.runner=ChatMediaRunner('../outside.png',b'\x89PNG\r\n\x1a\nimage-bytes')
        conversation=self.client.post('/api/conversations',headers={'X-CSRF-Token':csrf}).json()['id']
        sent=self.client.post(
            f'/api/conversations/{conversation}/messages',headers={'X-CSRF-Token':csrf},
            json={'content':'Show the generated creative'},
        )
        self.assertEqual(sent.status_code,200,sent.text)
        import time; time.sleep(.05)
        reply=self.client.get(f'/api/conversations/{conversation}').json()['messages'][-1]
        self.assertEqual(reply['attachments'],[])
        self.assertNotIn('chat-media:',reply['content'])
        self.assertIn('could not be attached',reply['content'])

    def test_chat_bundle_renders_assistant_media_inline_without_autoplay(self):
        js=Path('server/static/app.js').read_text()
        css=Path('server/static/styles.css').read_text()
        self.assertIn("role==='assistant'",js)
        self.assertIn("video.controls=true",js)
        self.assertIn("video.preload='metadata'",js)
        self.assertNotIn('video.autoplay=true',js)
        self.assertIn('.attachment-card.inline-image',css)
        self.assertIn('.attachment-card.inline-video',css)

    def test_chat_upload_rejects_unsupported_content_and_cross_user_reuse(self):
        admin_csrf=self.bootstrap()
        for name,content in (('payload.exe',b'MZ binary'),('data.csv',b'a,b\n\x00\xff\n'),('fake.zip',b'not a zip')):
            invalid=self.client.post(f'/api/assets?filename={name}',headers={'X-CSRF-Token':admin_csrf},content=content)
            self.assertEqual(invalid.status_code,400,(name,invalid.text))
        self.assertEqual(self.app.state.store.one('SELECT COUNT(*) n FROM client_assets')['n'],0)
        # Working files people hand Bob: scripts, notes, data and zips, checked by content.
        for name,content,media in (('pacing.py',b'print(1)\n','text/x-python'),('notes.md',b'# Notes\n','text/markdown'),
                                   ('plugin.zip',b'PK\x03\x04rest','application/zip')):
            stored=self.client.post(f'/api/assets?filename={name}',headers={'X-CSRF-Token':admin_csrf},content=content)
            self.assertEqual((stored.status_code,stored.json()['media_type']),(200,media),stored.text)
        self.app.state.store.run('DELETE FROM client_assets')

        png=b'\x89PNG\r\n\x1a\n'+b'admin-owned'
        owned=self.client.post(
            '/api/assets?filename=admin.png',headers={'X-CSRF-Token':admin_csrf},content=png,
        ).json()
        second=self.client.post(
            '/api/assets?filename=second.png',headers={'X-CSRF-Token':admin_csrf},content=png,
        ).json()
        admin_conversation=self.client.post(
            '/api/conversations',headers={'X-CSRF-Token':admin_csrf},
        ).json()['id']
        too_many=self.client.post(
            f'/api/conversations/{admin_conversation}/messages',headers={'X-CSRF-Token':admin_csrf},
            json={'content':'Use both','attachment_ids':[owned['id'],second['id']]},
        )
        self.assertEqual(too_many.status_code,400,too_many.text)
        invite=self.client.post('/api/admin/invites',headers={'X-CSRF-Token':admin_csrf},json={}).json()['code']
        member=self.client.post('/auth/invite/redeem',json={
            'code':invite,'identifier':'asset-member','password':'another-secure-password',
        })
        member_csrf=member.json()['csrf']
        self.assertEqual(self.client.get(owned['download_url']).status_code,404)
        conversation=self.client.post('/api/conversations',headers={'X-CSRF-Token':member_csrf}).json()['id']
        reused=self.client.post(
            f'/api/conversations/{conversation}/messages',headers={'X-CSRF-Token':member_csrf},
            json={'content':'Use this file','attachment_ids':[owned['id']]},
        )
        self.assertEqual(reused.status_code,404,reused.text)

    def test_account_info_is_the_editable_about_page(self):
        from server.app import ensure_account_info
        csrf=self.bootstrap(); s=self.app.state.store
        client_id=s.one('SELECT id FROM client_instances')['id']
        add_google_account(s,'%s'%client_id,'account-info','1234567890','Demand account',active=1)
        ensure_account_info(client_id,'123-456-7890','Demand account')
        shown=self.client.get('/api/artifacts/1234567890/About.md')
        self.assertEqual(shown.status_code,200,shown.text)
        self.assertTrue(shown.json()['editable'])
        self.assertTrue(shown.json()['content'].startswith('# Account Info: Demand account'))
        updated='# Account Info\n\n- FTU means first-time user for this account.\n'
        saved=self.client.put('/api/artifacts/1234567890/About.md',headers={'X-CSRF-Token':csrf},json={'content':updated})
        self.assertEqual(saved.status_code,200,saved.text)
        self.assertEqual(self.client.get('/api/artifacts/1234567890/About.md').json()['content'],updated)
        self.assertEqual(self.client.get('/api/account-knowledge?customer_id=1234567890').status_code,404)

    def test_admin_can_readd_orphaned_user(self):
        csrf=self.bootstrap(); s=self.app.state.store
        client_id=s.one('SELECT id FROM client_instances')['id']; orphan='orphan@example.com'
        s.run('INSERT INTO users (id,email_or_identifier,password_hash,role,status,password_must_change,created_at,last_login_at) VALUES (?,?,?,?,?,?,?,?)',('orphan-id',orphan,'old-hash','member','approved',0,'2026-01-01T00:00:00+00:00',None))
        response=self.client.post(f'/api/admin/clients/{client_id}/users',headers={'X-CSRF-Token':csrf},json={'identifier':orphan,'password':'a-new-secure-password'})
        self.assertEqual(response.status_code,200,response.text)
        self.assertTrue(response.json()['reused_orphan'])
        self.assertIsNotNone(s.one('SELECT 1 FROM client_memberships WHERE user_id=? AND client_instance_id=?',('orphan-id',client_id)))

    def test_selected_account_prompt_has_compact_knowledge_rule(self):
        from server.app import scope_wrapped_prompt
        prompt=scope_wrapped_prompt('What does GSR2Net mean?',client_instance_id='client-one',account_customer_id='1234567890')
        self.assertIn('First search for an existing selected-account artifact/report',prompt)
        self.assertIn('./bob search',prompt)
        self.assertIn('Reuse and link matching current work',prompt)
        self.assertLess(prompt.index('./bob search'), prompt.index('./bob brief'))
        self.assertNotIn('client KT',prompt)
        self.assertIn('AUTHORITATIVE CURRENT ACCOUNT:',prompt)
        self.assertNotIn('MANAGEMENT',prompt)
        self.assertIn('Ask when a material account meaning is ambiguous',prompt)
        self.assertIn('Respect explicit campaign exclusions',prompt)
        self.assertIn('Do not repeat a prior failure solely from native-thread context',prompt)

    def test_admin_observability_is_lightweight_and_reads_history(self):
        csrf=self.bootstrap()
        with patch.dict(os.environ, {'BOB_THREAD_HANDOFF_INPUT_TOKENS':'5000000'}):
            live=self.client.get('/api/admin/observability',headers={'X-CSRF-Token':csrf})
        self.assertEqual(live.status_code,200,live.text)
        self.assertEqual(live.json()['active_job'],None)
        self.assertEqual(live.json()['thread_handoff'],{'input_tokens':5000000,'source':'environment'})
        updated=self.client.patch('/api/admin/runtime-settings',headers={'X-CSRF-Token':csrf},json={'thread_handoff_input_tokens':7500000})
        self.assertEqual(updated.status_code,200,updated.text)
        self.assertEqual(updated.json(),{'input_tokens':7500000,'source':'admin'})
        self.assertEqual(self.app.state.store.thread_handoff_override(),7500000)
        rejected=self.client.patch('/api/admin/runtime-settings',headers={'X-CSRF-Token':csrf},json={'thread_handoff_input_tokens':-1})
        self.assertEqual(rejected.status_code,400,rejected.text)
        from server import app as app_module
        with patch.object(app_module,'runtime_log_path',return_value=Path(self.workspace)/'logs'/'bob-runtime.jsonl'):
            log=Path(self.workspace)/'logs'/'bob-runtime.jsonl'; log.parent.mkdir(parents=True,exist_ok=True)
            day=datetime.now(timezone.utc).date().isoformat()
            log.write_text(json.dumps({'ts':f'{day}T10:00:00+00:00','event':'job_resource_summary','job_id':'job-a','status':'failed','peak_bytes':123,'oom_kill_count':1})+'\n')
            history=self.client.get(f'/api/admin/observability/history?from={day}&to={day}',headers={'X-CSRF-Token':csrf})
        self.assertEqual(history.status_code,200,history.text); self.assertEqual(history.json()[0]['job_id'],'job-a')

    def test_agent_info_is_dynamic(self):
        self.bootstrap()
        from kernel.identity.resources import create_resource
        store = self.app.state.store
        create_resource(store, store.one('SELECT id FROM client_instances')['id'], 'google-ads', 'Demo Account',
                        store.one('SELECT id FROM users')['id'], external_id='1234567890')
        info = self.client.get('/api/agent-info')
        self.assertEqual(info.status_code, 200, info.text)
        self.assertEqual(info.json()['client_name'], 'Test Client')
        self.assertEqual(info.json()['account_name'], 'Demo Account')
        self.assertEqual(info.json()['model'], 'CODEX / gpt-5.6-luna')
        self.assertEqual(info.json()['name'], 'BOB')
        self.assertEqual((info.json()['role'], info.json()['specialty']), ('THE GROWTH GUY', 'ALL THINGS GROWTH'))
        self.assertEqual(info.json()['photo_url'], '/static/assets/bob-agent-card.png')
        self.assertIn('.-""""""""-.', info.json()['ascii'])
    def test_invite_authorization_and_conversation_resume(self):
        csrf=self.bootstrap()
        invite=self.client.post('/api/admin/invites',headers={'X-CSRF-Token':csrf},json={}).json()['code']
        redeemed=self.client.post('/auth/invite/redeem',json={'code':invite,'identifier':'member','password':'another-secure-password'})
        self.assertEqual(redeemed.status_code,200,redeemed.text)
        member_csrf=redeemed.json()['csrf']; member_id=self.app.state.store.one('SELECT id FROM users WHERE email_or_identifier=?',('member',))['id']
        client_id=self.app.state.store.one('SELECT id FROM client_instances')['id']; stamp='2026-08-31T00:00:00+00:00'
        self.app.state.store.run('INSERT INTO google_ads_connections VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',('connection',member_id,client_id,None,None,'secret:refresh','scope','connected',stamp,None,stamp,stamp))
        conversation=self.client.post('/api/conversations',headers={'X-CSRF-Token':member_csrf}).json()['id']
        job=self.client.post(f'/api/conversations/{conversation}/messages',headers={'X-CSRF-Token':member_csrf},json={'content':'hello'}).json()['job_id']
        import time; time.sleep(.05)
        events=self.client.get(f'/api/jobs/{job}/events').text
        self.assertIn('COMPLETED',events); self.assertNotIn('Bob received: hello',events)
        data=self.client.get(f'/api/conversations/{conversation}').json()
        self.assertEqual(data['conversation']['agent_session_id'],'thread-one')
        self.assertIn('Bob received: hello',data['messages'][-1]['content'])
        self.assertIn('You are Bob for this workspace only.', self.app.state.runner.calls[0]['prompt'])
        self.assertIn('Google Ads connection: connected',self.app.state.runner.calls[0]['prompt'])

    def test_token_threshold_retires_thread_and_next_job_gets_bounded_handoff(self):
        csrf=self.bootstrap(); self.app.state.runner=UsageRunner()
        self.app.state.store.set_thread_handoff_override(1000)
        with patch.dict(os.environ, {'BOB_THREAD_HANDOFF_INPUT_TOKENS':'999999999'}):
            conversation=self.client.post('/api/conversations',headers={'X-CSRF-Token':csrf}).json()['id']
            first=self.client.post(f'/api/conversations/{conversation}/messages',headers={'X-CSRF-Token':csrf},json={'content':'first report'}).json()['job_id']
            import time; time.sleep(.05)
            first_job=self.client.get(f'/api/jobs/{first}').json()
            first_conversation=self.client.get(f'/api/conversations/{conversation}').json()['conversation']
            self.assertEqual(first_job['input_tokens_estimate'],600)
            self.assertEqual(first_conversation['agent_session_id'],'usage-thread')
            self.assertEqual(first_conversation['thread_input_tokens_estimate'],600)

            second=self.client.post(f'/api/conversations/{conversation}/messages',headers={'X-CSRF-Token':csrf},json={'content':'second report'}).json()['job_id']
            time.sleep(.05)
            second_job=self.client.get(f'/api/jobs/{second}').json()
            retired=self.client.get(f'/api/conversations/{conversation}').json()['conversation']
            self.assertEqual(second_job['input_tokens_estimate'],500)
            self.assertIsNone(retired['agent_session_id'])
            self.assertEqual(retired['thread_input_tokens_estimate'],0)
            sessions=self.client.get('/api/admin/codex-sessions',headers={'X-CSRF-Token':csrf}).json()
            second_session=next(item for item in sessions if item['job_id']==second)
            self.assertEqual(second_session['agent_session_id'],'usage-thread')

            third=self.client.post(f'/api/conversations/{conversation}/messages',headers={'X-CSRF-Token':csrf},json={'content':'third report'}).json()['job_id']
            time.sleep(.05)
            third_job=self.client.get(f'/api/jobs/{third}').json()
            self.assertEqual(third_job['input_tokens_estimate'],600)
            call=self.app.state.runner.calls[-1]
            self.assertIsNone(call['session_id'])
            self.assertIn('CONTINUITY FROM THE PREVIOUS CODEX THREAD',call['prompt'])
            self.assertIn('User: first report',call['prompt'])
            self.assertIn('Assistant: Usage response',call['prompt'])
            self.assertLessEqual(len(call['prompt'].split('User message:\n',1)[0].encode()),15 * 1024)

            stored_events=self.client.get(f'/api/admin/codex-sessions/{third}/events',headers={'X-CSRF-Token':csrf}).json()
            usage_event=next(event for event in stored_events if event['payload'].get('type')=='turn.completed')
            self.assertEqual(usage_event['payload']['usage']['input_tokens'],600)
            self.assertNotIn('large_ignored_field',usage_event['payload'])
            terminal=stored_events[-1]['payload']
            self.assertNotIn('response',terminal)
            self.assertIn('message_id',terminal)

    def test_invite_redeem_grants_all_active_client_accounts_as_read(self):
        admin_csrf=self.bootstrap(); s=self.app.state.store
        client_id=s.one('SELECT id FROM client_instances')['id']
        created='2026-08-31T00:00:00+00:00'
        add_google_account(s,client_id,'one','1111111111','First account',active=1)
        add_google_account(s,client_id,'two','2222222222','Second account',active=1)
        add_google_account(s,client_id,'off','3333333333','Inactive account',active=0)
        invite=self.client.post('/api/admin/invites',headers={'X-CSRF-Token':admin_csrf},json={'max_uses':2}).json()['code']
        redeemed=self.client.post('/auth/invite/redeem',json={'code':invite,'identifier':'member@example.com','password':'another-secure-password'})
        self.assertEqual(redeemed.status_code,200,redeemed.text)
        self.assertEqual(redeemed.json()['redirect'],'chat')
        uid=s.one('SELECT id FROM users WHERE email_or_identifier=?',('member@example.com',))['id']
        access=s.all('SELECT resource_id AS account_id,permission FROM resource_grants WHERE user_id=? ORDER BY resource_id',(uid,))
        self.assertEqual([(x['account_id'],x['permission']) for x in access],[('one','read'),('two','read')])
        self.assertEqual([x['account_name'] for x in self.client.get('/api/accounts').json()],['First account','Second account'])
        second=self.client.post('/auth/invite/redeem',json={'code':invite,'identifier':'second@example.com','password':'another-secure-password'})
        self.assertEqual(second.status_code,200,second.text)
        third=self.client.post('/auth/invite/redeem',json={'code':invite,'identifier':'third@example.com','password':'another-secure-password'})
        self.assertEqual(third.status_code,400)

    def test_failed_job_has_explicit_error_and_central_runtime_log(self):
        csrf=self.bootstrap(); self.app.state.runner=TimeoutRunner()
        conversation=self.client.post('/api/conversations',headers={'X-CSRF-Token':csrf}).json()['id']
        job=self.client.post(f'/api/conversations/{conversation}/messages',headers={'X-CSRF-Token':csrf},json={'content':'run a report'}).json()['job_id']
        import time; time.sleep(.05)
        events=self.client.get(f'/api/jobs/{job}/events').text
        self.assertIn('FAILED',events); self.assertIn('agent timed out after 600 seconds',events)
        stored=self.client.get(f'/api/jobs/{job}').json()
        self.assertEqual(stored['error'],'agent timed out after 600 seconds')
        log=(Path(self.db).parent/'logs'/'bob-runtime.jsonl').read_text()
        self.assertIn('job_failed',log); self.assertIn(job,log)
    def test_csrf_and_workspace_isolation(self):
        self.bootstrap(); self.assertEqual(self.client.post('/api/conversations').status_code,403)
        # A path traversal cannot escape the configured wiki root.
        from server.app import safe_wiki_path
        with self.assertRaises(Exception): safe_wiki_path('../outside')

    def test_bob_state_paths_follow_persistent_client_root(self):
        script = (
            "from lib.bob.platform.core import STATE_ROOT, ACCOUNTS_DIR, PROCESSED_DIR, account_wiki_dir; "
            "print(STATE_ROOT); print(ACCOUNTS_DIR); print(PROCESSED_DIR); "
            "print(account_wiki_dir('123-456-7890'))"
        )
        env = dict(os.environ, BOB_STATE_ROOT=self.workspace)
        paths = subprocess.check_output(
            [sys.executable, "-c", script], cwd=ROOT, env=env, text=True
        ).splitlines()
        workspace = Path(self.workspace).resolve()
        self.assertEqual(paths, [
            str(workspace),
            str(workspace / '.bob' / 'accounts'),
            str(workspace / 'data' / 'processed'),
            str(workspace / 'wiki' / '1234567890'),
        ])

    def test_codex_prompt_uses_conversation_account_not_typed_account(self):
        from server.app import prompt_for_selected_account
        s=self.app.state.store; admin_csrf=self.bootstrap(); client_id=s.one('SELECT id FROM client_instances')['id']
        add_google_account(s,client_id,'primary','1112223333','Primary Account',active=1)
        add_google_account(s,client_id,'secondary','4445556666','Secondary Account',active=1)
        row={'resource_id':'primary','client_instance_id':client_id}
        internal=prompt_for_selected_account(s,row,'What happened in Secondary Account?')
        self.assertEqual(internal,'What happened in another account?')

    def test_admin_google_config_and_user_oauth_connection(self):
        admin_csrf=self.bootstrap()
        configured=self.configure_google(admin_csrf,{
            'developer_token':'dev-token','mcc_id':'123-456-7890',
            'oauth_client_json':{'web':{'client_id':'client-id','client_secret':'client-secret'}}})
        self.assertEqual(configured.status_code,200,configured.text)
        self.assertEqual(configured.json()['mcc_id'],'1234567890')
        self.assertNotIn('dev-token',configured.text)
        invite=self.client.post('/api/admin/invites',headers={'X-CSRF-Token':admin_csrf},json={}).json()['code']
        member=self.client.post('/auth/invite/redeem',json={'code':invite,'identifier':'member@example.com','password':'another-secure-password'})
        member_csrf=member.json()['csrf']
        self.assertFalse(self.client.get('/auth/session').json()['google_connected'])
        start=self.client.post('/api/packages/google-ads/oauth/start',headers={'X-CSRF-Token':member_csrf})
        self.assertEqual(start.status_code,200,start.text)
        query=parse_qs(urlparse(start.json()['authorization_url']).query)
        self.assertEqual(query['scope'],['https://www.googleapis.com/auth/adwords'])
        self.assertEqual(query['access_type'],['offline'])
        # The address registered in Google Cloud; the package-style path is served too.
        self.assertTrue(query['redirect_uri'][0].endswith('/api/google-ads/oauth/callback'),query['redirect_uri'])
        from server import app as app_module
        with patch('packages.google_ads.web.exchange_code',return_value={'refresh_token':'user-refresh','scope':'https://www.googleapis.com/auth/adwords'}):
            callback=self.client.get('/api/google-ads/oauth/callback',params={'code':'auth-code','state':query['state'][0]})
        self.assertEqual(callback.status_code,200,callback.text)
        self.assertTrue(self.client.get('/auth/session').json()['google_connected'])
        connection=self.app.state.store.one('SELECT * FROM google_ads_connections')
        self.assertEqual(connection['status'],'connected')
        self.assertEqual(self.app.state.secrets.get(connection['refresh_token_ref']),'user-refresh')
        from server.app import prepare_conversation_runtime
        from packages.google_ads.web import write_runtime_config
        client_id=self.app.state.store.one('SELECT id FROM client_instances')['id']
        _, runtime_state = prepare_conversation_runtime('test-conversation')
        runtime_path=write_runtime_config(self.app.state.store,self.app.state.secrets,connection['user_id'],client_id,runtime_state)
        runtime_text=Path(runtime_path).read_text()
        self.assertIn('refresh_token: "user-refresh"',runtime_text)
        # B3: the config lives under the secret store, never in the conversation's folders.
        self.assertTrue(Path(runtime_path).is_relative_to(self.app.state.secrets.root))
        conversation=runtime_state.parent
        self.assertEqual([p for p in conversation.rglob('*') if 'google-ads' in p.name and p.suffix=='.yaml'],[])
        self.assertNotIn('user-refresh',''.join(p.read_text(errors='ignore') for p in conversation.rglob('*') if p.is_file() and not p.is_symlink()))
        self.assertIn('use_proto_plus: true',runtime_text)
        self.assertNotIn('dev-token',configured.text)
        # Accounts reach commands through the conversation's packages file, never a copy in its folders.
        self.assertEqual(list(conversation.rglob('accounts.json')), [])

    def test_google_config_exists_only_while_its_job_runs(self):
        csrf=self.bootstrap(); s=self.app.state.store
        client_id=s.one('SELECT id FROM client_instances')['id']; user_id=s.one('SELECT id FROM users')['id']
        configure_google_app(s,self.app.state.secrets)
        connect_google(s,user_id,client_id,refresh_ref=self.app.state.secrets.put('job-refresh'))
        seen={}
        class ConfigRunner(FakeRunner):
            async def run(inner, backend, session_id, prompt, workspace, policy, emit, cancel_event=None):
                path=Path(policy.environment['BOB_GOOGLE_ADS_RUNTIME_CONFIG'])
                seen.update(path=path, during=path.exists(), workspace=Path(workspace))
                return await FakeRunner.run(inner, backend, session_id, prompt, workspace, policy, emit, cancel_event)
        self.app.state.runner=ConfigRunner()
        conversation=self.client.post('/api/conversations',headers={'X-CSRF-Token':csrf}).json()['id']
        sent=self.client.post(f'/api/conversations/{conversation}/messages',headers={'X-CSRF-Token':csrf},json={'content':'hello'})
        self.assertEqual(sent.status_code,200,sent.text)
        import time
        for _ in range(100):
            if seen and not seen['path'].exists(): break
            time.sleep(.05)
        self.assertTrue(seen['during'])
        self.assertFalse(seen['path'].exists())
        self.assertFalse(seen['path'].is_relative_to(seen['workspace'].parent))
        leaked=[p for p in seen['workspace'].parent.rglob('*') if p.is_file() and not p.is_symlink()
                and 'job-refresh' in p.read_text(errors='ignore')]
        self.assertEqual(leaked,[])

    def test_admin_can_require_user_google_reauthorization(self):
        admin_csrf=self.bootstrap(); s=self.app.state.store
        client_id=s.one('SELECT id FROM client_instances')['id']
        added=self.client.post(f'/api/admin/clients/{client_id}/users',headers={'X-CSRF-Token':admin_csrf},json={
            'identifier':'renew@example.com','password':'renew-password'})
        self.assertEqual(added.status_code,200,added.text)
        user_id=added.json()['user']['id']; refresh_ref=self.app.state.secrets.put('old-refresh-token')
        s.run('INSERT INTO google_ads_connections VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',(
            'renew-connection',user_id,client_id,None,None,refresh_ref,
            'https://www.googleapis.com/auth/adwords','connected',None,None,
            '2026-09-25T00:00:00+00:00','2026-09-25T00:00:00+00:00'))
        required=self.client.post(f'/api/admin/clients/{client_id}/packages/google-ads/users/{user_id}/reauth',headers={'X-CSRF-Token':admin_csrf})
        self.assertEqual(required.status_code,200,required.text)
        self.assertEqual(required.json()['google_status'],'reauth_required')
        connection=s.one('SELECT status,last_error,refresh_token_ref FROM google_ads_connections WHERE id=?',('renew-connection',))
        self.assertEqual(connection['status'],'reauth_required')
        self.assertIn('administrator',connection['last_error'])
        self.assertEqual(self.app.state.secrets.get(connection['refresh_token_ref']),'old-refresh-token')
        state_root=Path(self.tmp.name)/'reauth-runtime'; stale=state_root/'.bob'/'runtime'/f'google-ads-{user_id}.yaml'
        stale.parent.mkdir(parents=True); stale.write_text('refresh_token: old-refresh-token\n')
        from packages.google_ads.web import write_runtime_config
        self.assertIsNone(write_runtime_config(s,self.app.state.secrets,user_id,client_id,state_root))
        self.assertFalse(stale.exists())
        self.client.post('/auth/login',json={'identifier':'renew@example.com','password':'renew-password'})
        self.assertFalse(self.client.get('/auth/session').json()['google_connected'])

    def test_new_user_gets_selected_account_context_before_google_connection(self):
        admin_csrf=self.bootstrap(); s=self.app.state.store
        client_id=s.one('SELECT id FROM client_instances')['id']
        add_google_account(s,client_id,'hopr-account','3906165648','Hopr',active=1)
        added=self.client.post(f'/api/admin/clients/{client_id}/users',headers={'X-CSRF-Token':admin_csrf},json={
            'identifier':'new-hopr-user@example.com','password':'new-hopr-password'})
        user_id=added.json()['user']['id']
        self.client.post(f'/api/admin/clients/{client_id}/resources/hopr-account/grants',headers={'X-CSRF-Token':admin_csrf},json={'user_id':user_id,'permission':'read'})
        state_root=Path(self.tmp.name)/'new-user-runtime'
        from packages.google_ads.web import write_runtime_config
        self.assertIsNone(write_runtime_config(s,self.app.state.secrets,user_id,client_id,state_root))
        from packages.google_ads.web import account_settings
        self.assertIn('3906165648',account_settings(s,user_id,client_id))   # the account and its settings, before sign-in

    def test_admin_account_permission_grant_and_revoke(self):
        admin_csrf=self.bootstrap(); s=self.app.state.store
        client_id=s.one('SELECT id FROM client_instances')['id']
        account_id='account-one'; add_google_account(s,client_id,account_id,'1112223333','Demo Demand',active=1)
        invite=self.client.post('/api/admin/invites',headers={'X-CSRF-Token':admin_csrf},json={}).json()['code']
        member=self.client.post('/auth/invite/redeem',json={'code':invite,'identifier':'member','password':'another-secure-password'})
        uid=s.one('SELECT id FROM users WHERE email_or_identifier=?',('member',))['id']
        admin_login=self.client.post('/auth/login',json={'identifier':'admin','password':'a-secure-password'})
        admin_csrf=admin_login.json()['csrf']
        grant=self.client.post(f'/api/admin/clients/{client_id}/resources/{account_id}/grants',headers={'X-CSRF-Token':admin_csrf},json={'user_id':uid,'permission':'read_write'})
        self.assertEqual(grant.status_code,200,grant.text)
        self.assertEqual(s.one('SELECT permission FROM resource_grants WHERE user_id=? AND resource_id=?',(uid,account_id))['permission'],'read_write')
        rejected=self.client.post(f'/api/admin/clients/{client_id}/resources/{account_id}/grants',headers={'X-CSRF-Token':admin_csrf},json={'user_id':uid,'permission':'mutate'})
        self.assertEqual(rejected.status_code,400)
        revoke=self.client.delete(f'/api/admin/clients/{client_id}/resources/{account_id}/grants/{uid}',headers={'X-CSRF-Token':admin_csrf})
        self.assertEqual(revoke.status_code,200,revoke.text)
        self.assertIsNone(s.one('SELECT 1 FROM resource_grants WHERE user_id=? AND resource_id=?',(uid,account_id)))

    def test_conversation_runtime_materializes_image_files_without_code_symlinks(self):
        from server import app as app_module

        runtime_root = Path(self.workspace)
        workspace = runtime_root / 'runtime' / 'conversations' / 'sandbox-safe' / 'workspace'
        (workspace / 'garf').mkdir(parents=True, exist_ok=True)
        # Reproduce the layout created by earlier releases so upgrades also
        # prove that stale writable-to-read-only symlinks are replaced.
        (workspace / '.agents').symlink_to(app_module.ROOT / '.agents', target_is_directory=True)
        (workspace / 'bob').symlink_to(app_module.ROOT / 'bob')
        (workspace / 'garf' / 'queries').symlink_to(app_module.ROOT / 'packages' / 'google_ads' / 'queries', target_is_directory=True)

        with patch.object(app_module, 'STATE_ROOT', runtime_root):
            prepared, state_root = app_module.prepare_conversation_runtime('sandbox-safe')

        self.assertEqual(prepared, workspace)
        # B4: AGENTS.md and skills come from kernel.runtime.workspace (see test_packages).
        self.assertFalse((app_module.ROOT / '.agents').exists())  # no repo-level skills copy; chats copy their own
        self.assertFalse((prepared / 'garf' / 'queries').is_symlink())
        self.assertFalse((prepared / 'bob').is_symlink())
        self.assertTrue(os.access(prepared / 'bob', os.X_OK))
        self.assertIn(str(app_module.ROOT / 'bob'), (prepared / 'bob').read_text())
        self.assertTrue((prepared / '.bob').is_symlink())
        self.assertEqual((prepared / '.bob').resolve(), (state_root / '.bob').resolve())
        self.assertFalse((prepared / 'logs').exists())
        self.assertTrue((state_root / 'logs').is_symlink())

    def test_customer_artifacts_list_one_creative_run_and_keep_media_directly_viewable(self):
        admin_csrf = self.bootstrap()
        store = self.app.state.store
        client_id = store.one('SELECT id FROM client_instances')['id']
        demand_id = 'artifact-demand'
        supply_id = 'artifact-supply'
        add_google_account(store,client_id,demand_id,'1112223333','Demo Demand',active=1)
        add_google_account(store,client_id,supply_id,'9998887777','Demo Supply',active=1)
        invite = self.client.post('/api/admin/invites', headers={'X-CSRF-Token':admin_csrf}, json={}).json()['code']
        redeemed = self.client.post('/auth/invite/redeem', json={
            'code': invite, 'identifier': 'artifact-user', 'password': 'artifact-password-123'
        })
        member_csrf = redeemed.json()['csrf']
        user_id = store.one('SELECT id FROM users WHERE email_or_identifier=?', ('artifact-user',))['id']
        from server import app as app_module
        runtime_root = Path(self.workspace)
        demand_root = runtime_root / 'clients' / client_id / 'wiki' / '1112223333'
        supply_root = runtime_root / 'clients' / client_id / 'wiki' / '9998887777'
        (demand_root / 'action-items').mkdir(parents=True)
        supply_root.mkdir(parents=True)
        (demand_root / 'Index.md').write_text(
            '# Demo Demand Wiki\n\n[Bid/Budget Plan](action-items/bid-budget.csv)\n'
        )
        (demand_root / 'action-items' / 'bid-budget.csv').write_text('campaign_id,action\n1,increase_bid\n')
        (demand_root / 'action-items' / 'bid-budget.yaml').write_text('status: proposed\n')
        (demand_root / 'action-items' / 'suggestions.json').write_text('[{"id":1}]\n')
        (demand_root / 'action-items' / 'batch.txt').write_text('internal prompt\n')
        (demand_root / 'design').mkdir()
        (demand_root / 'design' / 'DESIGN.md').write_text('# Design\n')
        (demand_root / 'design' / 'DESIGN_STRATEGY.md').write_text('# Strategy\n')
        run=demand_root/'creative-runs'/'run-001'; (run/'outputs').mkdir(parents=True); (run/'references').mkdir(); (run/'details').mkdir()
        (run/'outputs'/'static-1-v1.png').write_bytes(b'\x89PNG\r\n\x1a\noutput')
        (run/'references'/'source.png').write_bytes(b'\x89PNG\r\n\x1a\nsource')
        (run/'manifest.json').write_text('{}')
        (run/'index.md').write_text('# Internal run\n')
        (run/'details'/'static-1-v1.md').write_text('# Generation details\n\nPrompt record\n')
        (supply_root / 'secret.md').write_text('# Supply only\n')

        with patch.object(app_module, 'STATE_ROOT', runtime_root):
            conversation = self.client.post('/api/conversations', headers={'X-CSRF-Token':member_csrf}).json()
            index = self.client.get('/api/artifacts', params={'conversation_id':conversation['id']})
            self.assertEqual(index.status_code, 200, index.text)
            paths = [artifact['path'] for artifact in index.json()]
            self.assertEqual(paths, [
                '1112223333/Index.md',
                '1112223333/creative-runs/run-001/index.md',
                '1112223333/action-items/bid-budget.csv',
                '1112223333/design/DESIGN.md',
                '1112223333/design/DESIGN_STRATEGY.md',
                '9998887777/secret.md',  # B4: a conversation sees every resource the user may open
            ])
            csv_page = self.client.get('/api/artifacts/1112223333/action-items/bid-budget.csv')
            self.assertEqual(csv_page.status_code, 200, csv_page.text)
            self.assertEqual(csv_page.json()['type'], 'csv')
            self.assertIn('increase_bid', csv_page.json()['content'])
            download = self.client.get('/api/artifacts/1112223333/action-items/bid-budget.csv?download=1')
            self.assertEqual(download.status_code, 200, download.text)
            self.assertIn('attachment', download.headers['content-disposition'])
            for internal_name in ('bid-budget.yaml', 'suggestions.json', 'batch.txt'):
                hidden = self.client.get(f'/api/artifacts/1112223333/action-items/{internal_name}')
                self.assertEqual(hidden.status_code, 404, hidden.text)
            self.assertEqual(self.client.get('/api/artifacts/1112223333/creative-runs/run-001/manifest.json').status_code,404)
            run_page=self.client.get('/api/artifacts/1112223333/creative-runs/run-001/index.md')
            self.assertEqual(run_page.status_code,200,run_page.text)
            self.assertEqual(run_page.json()['type'],'markdown')
            detail_page=self.client.get('/api/artifacts/1112223333/creative-runs/run-001/details/static-1-v1.md')
            self.assertEqual(detail_page.status_code,200,detail_page.text)
            self.assertEqual(detail_page.json()['type'],'markdown')
            self.assertIn('Prompt record',detail_page.json()['content'])
            self.assertNotIn(
                '1112223333/creative-runs/run-001/details/static-1-v1.md', paths
            )
            reference=self.client.get('/api/artifacts/1112223333/creative-runs/run-001/references/source.png')
            self.assertEqual(reference.status_code,200,reference.text)
            self.assertEqual(reference.json()['type'],'image')
            image=self.client.get('/api/artifacts/1112223333/creative-runs/run-001/outputs/static-1-v1.png')
            self.assertEqual(image.json()['type'],'image')
            self.assertIn('?raw=1',image.json()['media_url'])
            design=self.client.get('/api/artifacts/1112223333/design/DESIGN.md').json()
            self.assertTrue(design['editable'])
            saved=self.client.put('/api/artifacts/1112223333/design/DESIGN.md',headers={'X-CSRF-Token':member_csrf},json={'content':'# Updated Design\n'})
            self.assertEqual(saved.status_code,200,saved.text)
            self.assertEqual((demand_root/'design'/'DESIGN.md').read_text(),'# Updated Design\n')
            supply = self.client.get('/api/artifacts/9998887777/secret.md')
            self.assertEqual(supply.status_code, 200, supply.text)
            self.assertIn('# Supply only', supply.json()['content'])
            legacy = self.client.get('/api/wiki')
            self.assertIn('9998887777/secret.md', [page['path'] for page in legacy.json()])

    def test_video_storyboard_run_is_editable_and_video_is_viewable(self):
        csrf = self.bootstrap()
        store = self.app.state.store
        client_id = store.one('SELECT id FROM client_instances')['id']
        add_google_account(store,client_id,'video-account','1234567890','Video account',active=1)
        from server import app as app_module
        runtime_root = Path(self.workspace)
        run = runtime_root / 'clients' / client_id / 'wiki' / '1234567890' / 'creative-runs' / 'video-run-001'
        (run / 'outputs').mkdir(parents=True)
        (run / 'index.md').write_text('<!-- bob-video-storyboard -->\n# Video storyboard\n')
        (run / 'outputs' / 'master-9x16-v1.mp4').write_bytes(b'video')
        with patch.object(app_module, 'STATE_ROOT', runtime_root):
            storyboard = self.client.get('/api/artifacts/1234567890/creative-runs/video-run-001/index.md')
            self.assertEqual(storyboard.status_code, 200, storyboard.text)
            self.assertTrue(storyboard.json()['editable'])
            saved = self.client.put(
                '/api/artifacts/1234567890/creative-runs/video-run-001/index.md',
                headers={'X-CSRF-Token': csrf}, json={'content': '<!-- bob-video-storyboard -->\n# Revised\n'},
            )
            self.assertEqual(saved.status_code, 200, saved.text)
            video = self.client.get('/api/artifacts/1234567890/creative-runs/video-run-001/outputs/master-9x16-v1.mp4')
            self.assertEqual(video.status_code, 200, video.text)
            self.assertEqual(video.json()['type'], 'video')
            self.assertIn('?raw=1', video.json()['media_url'])

    def test_the_old_gemini_key_becomes_creative_studios_connection(self):
        from server.app import migrate_creative_configs
        from kernel.identity.connections import connection
        self.bootstrap(); store=self.app.state.store
        client_id=store.one('SELECT id FROM client_instances')['id']
        ref=self.app.state.secrets.put('gemini-secret-value')
        store.run("INSERT INTO client_creative_configs (client_instance_id,provider,api_key_ref,image_model,created_at,updated_at) VALUES (?,?,?,?,?,?)",
                  (client_id,'gemini',ref,'','2026-01-01','2026-01-01'))
        migrate_creative_configs(store)
        self.assertEqual(connection(store,client_id,'creative-studio').secrets,{'api_key':ref})
        self.assertEqual(self.client.get(f'/api/admin/clients/{client_id}/creative-config').status_code,404)

    def test_set_me_up_in_chat_goes_to_bob_not_a_sign_in_link(self):
        admin_csrf=self.bootstrap()
        self.configure_google(admin_csrf,{
            'developer_token':'dev-token','client_id':'client-id','client_secret':'client-secret','mcc_id':'1234567890'})
        client_id=self.app.state.store.one('SELECT id FROM client_instances')['id']
        add_google_account(self.app.state.store,client_id,'setup-account','1234567890','Setup Account',active=1)
        invite=self.client.post('/api/admin/invites',headers={'X-CSRF-Token':admin_csrf},json={}).json()['code']
        member=self.client.post('/auth/invite/redeem',json={'code':invite,'identifier':'setup-user','password':'another-secure-password'})
        member_csrf=member.json()['csrf']; conversation=self.client.post('/api/conversations',headers={'X-CSRF-Token':member_csrf}).json()['id']
        response=self.client.post(f'/api/conversations/{conversation}/messages',headers={'X-CSRF-Token':member_csrf},json={'content':'Connect the Google Ads read access for this client.'})
        self.assertEqual(response.status_code,200,response.text)
        self.assertIsNotNone(response.json()['job_id'])  # sign-in lives in the Agent Info panel, not the chat
        self.assertEqual(self.app.state.store.one('SELECT COUNT(*) n FROM oauth_transactions')['n'],0)

    def test_queries_without_google_auth_can_use_saved_context(self):
        admin_csrf=self.bootstrap(); invite=self.client.post('/api/admin/invites',headers={'X-CSRF-Token':admin_csrf},json={}).json()['code']
        member=self.client.post('/auth/invite/redeem',json={'code':invite,'identifier':'no-auth-user','password':'another-secure-password'})
        member_csrf=member.json()['csrf']; conversation=self.client.post('/api/conversations',headers={'X-CSRF-Token':member_csrf}).json()['id']
        response=self.client.post(f'/api/conversations/{conversation}/messages',headers={'X-CSRF-Token':member_csrf},json={'content':'What happened last week?'})
        self.assertEqual(response.status_code,200,response.text)
        self.assertIsNotNone(response.json()['job_id'])
        import time; time.sleep(.05)
        messages=self.client.get(f'/api/conversations/{conversation}').json()['messages']
        self.assertEqual(messages[-1]['role'],'assistant')
        self.assertEqual(self.app.state.runner.calls[-1]['environment'].get('BOB_ACCOUNT_PERMISSION'),'read')

    def test_environment_provisions_super_admin_without_browser_setup(self):
        from server.app import provision_environment_admin
        from server.models import Store
        path=Path(self.tmp.name)/'provision.sqlite3'
        with patch.dict(os.environ, {'ADMIN_IDENTIFIER':'superadmin','ADMIN_PASSWORD':'BobAdmin-2026!','ADMIN_CLIENT_NAME':'Demo MCC'}):
            store=Store(path)
            provision_environment_admin(store)
            user=store.one('SELECT * FROM users')
            self.assertEqual(user['email_or_identifier'],'superadmin')
            self.assertEqual(user['role'],'admin')
        self.assertEqual(store.one('SELECT display_name FROM client_instances')['display_name'],'Demo MCC')
        store.close()

    def test_admin_can_create_an_additional_client(self):
        csrf=self.bootstrap()
        response=self.client.post('/api/admin/clients',headers={'X-CSRF-Token':csrf},json={'name':'Alpha','slug':'alpha','identifier':'owner@alpha.com','password':'alpha-owner-password','scheduling_timezone':'Europe/London'})
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(response.json()['client']['slug'],'alpha')
        self.assertEqual(response.json()['client']['scheduling_timezone'],'Europe/London')
        clients=self.client.get('/api/admin/clients')
        self.assertEqual(clients.status_code,200,clients.text)
        self.assertIn('Alpha',[client['display_name'] for client in clients.json()])
        alpha=next(client for client in clients.json() if client['display_name']=='Alpha')
        self.assertEqual(alpha['scheduling_timezone'],'Europe/London')

    def test_super_admin_creates_client_and_client_sets_up_in_chat(self):
        admin_csrf=self.bootstrap()
        config=self.configure_google(admin_csrf,{
            'developer_token':'dev-token','client_id':'client-id','client_secret':'client-secret','mcc_id':'1234567890'})
        self.assertEqual(config.status_code,200,config.text)
        created=self.create_client(admin_csrf,{
            'name':'Beta','slug':'beta','identifier':'owner@beta.com','password':'beta-owner-password',
            'accounts':[{'account_name':'Beta Demand','customer_id':'111-111-1111'}]})
        self.assertEqual(created.status_code,200,created.text)
        client_login=self.client.post('/auth/login',json={'identifier':'owner@beta.com','password':'beta-owner-password'})
        self.assertEqual(client_login.status_code,200,client_login.text)
        client_csrf=client_login.json()['csrf']
        conversation=self.client.post('/api/conversations',headers={'X-CSRF-Token':client_csrf}).json()['id']
        google=next(p for p in self.client.get('/api/packages').json() if p['name']=='google-ads')
        self.assertEqual(google['sign_in']['label'],'auth required')
        response=self.client.post(google['sign_in']['start'],headers={'X-CSRF-Token':client_csrf},params={'return_path':f'/?conversation={conversation}'})
        self.assertEqual(response.status_code,200,response.text)
        self.assertIn('https://accounts.google.com/o/oauth2/v2/auth',response.json()['authorization_url'])
        state=parse_qs(urlparse(response.json()['authorization_url']).query)['state'][0]
        from server import app as app_module
        with patch('packages.google_ads.web.exchange_code',return_value={'refresh_token':'beta-refresh','scope':'https://www.googleapis.com/auth/adwords'}):
            callback=self.client.get('/api/packages/google-ads/oauth/callback',params={'code':'auth-code','state':state})
        self.assertEqual(callback.status_code,200,callback.text)
        self.assertTrue(self.client.get('/auth/session').json()['google_connected'])
        messages=self.client.get(f'/api/conversations/{conversation}').json()['messages']
        self.assertEqual(messages[-1]['content'],"You’re all set, mate. Your Google Ads account is connected. What would you like to check first?")
        google=next(p for p in self.client.get('/api/packages').json() if p['name']=='google-ads')
        self.assertNotIn('sign_in',google)

    def test_multi_client_admin_console_is_client_scoped(self):
        admin_csrf=self.bootstrap()
        configured=self.configure_google(admin_csrf,{
            'developer_token':'global-dev-token','client_id':'bob-client-id','client_secret':'bob-client-secret'})
        self.assertEqual(configured.status_code,200,configured.text)
        created=self.create_client(admin_csrf,{
            'name':'Alpha','slug':'alpha','mcc_name':'Alpha MCC','mcc_id':'222-222-2222',
            'identifier':'owner@alpha.com','password':'alpha-owner-password',
            'accounts':[{'account_name':'Demo Demand','customer_id':'123-456-7890'},
                        {'account_name':'Demo Brand','customer_id':'987-654-3210'}]})
        self.assertEqual(created.status_code,200,created.text)
        client_id=created.json()['client']['id']
        detail=self.client.get(f'/api/admin/clients/{client_id}',headers={'X-CSRF-Token':admin_csrf})
        self.assertEqual(detail.status_code,200,detail.text)
        payload=detail.json()
        self.assertNotIn('mcc_id',payload['client'])
        self.assertEqual(sorted(r['external_id'] for r in payload['resources'] if r['package_name']=='google-ads'),['1234567890','9876543210'])
        google=self.client.get(f'/api/admin/clients/{client_id}/packages/google-ads',headers={'X-CSRF-Token':admin_csrf}).json()
        self.assertEqual(google['manager_account'],{'mcc_id':'2222222222','mcc_name':'Alpha MCC'})
        owner_id=next(u['id'] for u in payload['users'] if u['email_or_identifier']=='owner@alpha.com')
        permissions=self.app.state.store.all('''SELECT a.external_id AS customer_id,ua.permission FROM resource_grants ua
          JOIN resources a ON a.id=ua.resource_id WHERE ua.user_id=? ORDER BY a.external_id''',(owner_id,))
        self.assertEqual([(x['customer_id'],x['permission']) for x in permissions],[('1234567890','read'),('9876543210','read')])
        users=self.client.get(f'/api/admin/users?client_instance_id={client_id}',headers={'X-CSRF-Token':admin_csrf})
        self.assertEqual([u['email_or_identifier'] for u in users.json()],['admin','owner@alpha.com'])
        app_test=self.client.post('/api/admin/packages/google-ads/app/test',headers={'X-CSRF-Token':admin_csrf})
        self.assertEqual(app_test.status_code,200,app_test.text)
        self.assertEqual(app_test.json()['status'],'ready_for_user_authorization')

    def test_admin_ui_contains_main_navigation_and_client_screens(self):
        html=(Path('server/static/index.html')).read_text()
        js=(Path('server/static/app.js')).read_text()
        for label in ('DASHBOARD','CLIENTS'):
            self.assertIn(label,html)
        self.assertNotIn('GOOGLE ADS APP',html)
        self.assertNotIn('MCC',html)
        self.assertIn('>SESSIONS<', html)
        self.assertIn('admin-codex-sessions', html)
        for screen in ('admin-dashboard','admin-clients'):
            self.assertIn(screen,html)
        self.assertNotIn('creative-config',js)
        for section in ('OVERVIEW','RESOURCES','USERS & ACCESS'):
            self.assertIn(section,js)
        self.assertNotIn('mcc_',js)
        self.assertIn('GENERATE INVITE CODE',js)
        self.assertIn('MAXIMUM PEOPLE',js)
        self.assertIn("client_instance_id:selectedClientId",js)
        self.assertIn('read-only access to all active accounts',js)
        google_admin=(Path('packages/google_ads/static/admin.js')).read_text()
        for label in ('TEST APPLICATION','MANAGER ACCOUNT','ADD ACCOUNT','GOALS','global','client'):
            self.assertIn(label,google_admin)
        self.assertIn('REQUIRE REAUTH',js)
        self.assertIn("data-client-section=\"packages\"",js)
        self.assertIn('USE FOR THIS CLIENT',(Path('server/static/packages.js')).read_text())
        self.assertIn("$('#admin').classList.add('active')",js)
        self.assertIn("document.querySelector('aside').hidden=true",js)
        self.assertNotIn('client_accounts',Path('server/schema.sql').read_text())
        self.assertIn('ARTIFACTS', html)
        self.assertIn('data-tab="jtbd"', html)
        self.assertIn('id="jtbd"', html)
        self.assertIn('/api/jtbd', js)
        self.assertIn('Can schedule', js)
        self.assertIn('Scheduling timezone', html)
        self.assertIn('scheduling_timezone', js)
        self.assertIn('/events`', js)
        self.assertIn('/api/artifacts', js)
        self.assertIn('/static/app.js?v=64', html)
        self.assertIn('Bob is moving mountains…', js)
        self.assertIn("itemType==='agent_message'&&type==='item.completed'&&text", js)
        self.assertIn('update.durable', js)
        self.assertIn('id="asset-upload"', html)
        self.assertIn('aria-label="Add attachment"', html)
        self.assertIn('data-upload-kind="image"', html)
        self.assertIn('data-upload-kind="video"', html)
        self.assertIn("fetch(`/api/assets?filename=", js)
        self.assertIn("kind==='video'?'.mp4,video/mp4'", js)
        self.assertNotIn('SAVE GEMINI KEY', js)   # the key is Creative Studio's connection (PLUGINS tab)
        self.assertNotIn('creative-image-model', js)
        self.assertIn("page.type==='image'", js)
        self.assertIn('artifactSaveTimer', js)
        self.assertIn('DOWNLOAD THREAD', html)
        self.assertIn('/api/admin/runtime-settings', js)
        self.assertIn('Aggregate processed input tokens', js)
        self.assertIn('cached_input_tokens_estimate', js)
        self.assertIn('runtime_settings',Path('server/schema.sql').read_text())
        self.assertIn('artifact:wiki\\/', js)
        self.assertNotIn('originalAddWithRelativeWiki', js)
        self.assertNotIn('originalAddWithArtifactPaths', js)
        self.assertNotIn('renderClientSectionWithoutManagement', js)
        self.assertNotIn('renderClientSectionWithInvite', js)
        self.assertNotIn('client_role', js)
        self.assertNotIn('refreshQuestionBank', js)
        self.assertNotIn('HEY BOB, SET ME UP', js)
        self.assertEqual(js.count('function renderQuestionBank('),1)
        self.assertEqual(js.count('function renderClientSection('),1)
        self.assertIn('/api/admin/users/${userId}/password',js)
        self.assertIn('artifact-chat-link', js)
        self.assertNotIn('loadWiki()', js)
        self.assertIn('watchJob', js)
        self.assertIn('USER QUESTION', js)
        self.assertIn('user_prompt', js)
        self.assertIn('/api/jobs/${jid}', js)
        self.assertIn('RECONNECTING', js)
        self.assertIn('/api/conversations/${conversation}/active-job', js)
        self.assertNotIn('STOP JOB', html)
        self.assertIn('press Esc to stop', js)
        self.assertIn('cancelActiveJob', js)
        self.assertIn('safeActivityText', js)
        self.assertIn('job-activity', js)
        self.assertIn('state.retries<=5', js)
        self.assertIn('appendActivity', js)
        self.assertIn('pagehide', js)
        self.assertIn("'conversation_id':cid",Path('server/app.py').read_text())
        self.assertIn('create_resource_conversation',Path('server/app.py').read_text())
        self.assertIn('await load(result.conversation_id)',js)
        self.assertIn('await setupAgentPanel();await loadArtifacts()',js)
        self.assertEqual(js.count('function setupAgentPanel('),1)

    def test_browser_shell_and_app_bundle_always_revalidate(self):
        shell=self.client.get('/')
        bundle=self.client.get('/static/app.js?v=64')
        self.assertEqual(shell.status_code,200,shell.text)
        self.assertEqual(bundle.status_code,200,bundle.text)
        self.assertIn('/static/app.js?v=64',shell.text)
        self.assertEqual(shell.headers.get('cache-control'),'no-cache, must-revalidate')
        self.assertEqual(bundle.headers.get('cache-control'),'no-cache, must-revalidate')

    def test_user_cancel_terminates_job_and_records_terminal_state(self):
        csrf=self.bootstrap(); self.app.state.runner=SlowRunner()
        conversation=self.client.post('/api/conversations',headers={'X-CSRF-Token':csrf}).json()['id']
        job=self.client.post(f'/api/conversations/{conversation}/messages',headers={'X-CSRF-Token':csrf},json={'content':'long report'}).json()['job_id']
        import time; time.sleep(.05)
        cancelled=self.client.post(f'/api/jobs/{job}/cancel',headers={'X-CSRF-Token':csrf})
        self.assertEqual(cancelled.status_code,200,cancelled.text)
        deadline=time.time()+1
        stored=self.client.get(f'/api/jobs/{job}').json()
        while stored['status'] not in {'cancelled','failed','completed'} and time.time()<deadline:
            time.sleep(.02)
            stored=self.client.get(f'/api/jobs/{job}').json()
        self.assertEqual(stored['status'],'cancelled')
        self.assertIn('CANCELLED',self.client.get(f'/api/jobs/{job}/events').text)
        # Let the deliberately slow fake runner unwind before TestClient closes
        # the SQLite connection during teardown.
        time.sleep(.4)

    def test_admin_can_inspect_each_jobs_native_session(self):
        csrf=self.bootstrap()
        conversation=self.client.post('/api/conversations',headers={'X-CSRF-Token':csrf}).json()['id']
        job=self.client.post(f'/api/conversations/{conversation}/messages',headers={'X-CSRF-Token':csrf},json={'content':'hello'}).json()['job_id']
        import time; time.sleep(.05)
        sessions=self.client.get('/api/admin/codex-sessions',headers={'X-CSRF-Token':csrf})
        self.assertEqual(sessions.status_code,200,sessions.text)
        self.assertEqual(sessions.json()[0]['job_id'],job)
        self.assertEqual(sessions.json()[0]['agent_session_id'],'thread-one')
        self.assertEqual(sessions.json()[0]['user_prompt'],'hello')
        events=self.client.get(f'/api/admin/codex-sessions/{job}/events',headers={'X-CSRF-Token':csrf})
        self.assertEqual(events.status_code,200,events.text)
        self.assertEqual(events.json()[0]['event_type'],'status')
        self.assertEqual(events.json()[1]['event_type'],'agent')
        self.assertEqual(events.json()[1]['payload']['type'],'thread.started')
        self.assertEqual(events.json()[1]['payload']['thread_id'],'thread-one')

    def test_admin_can_download_the_native_codex_thread(self):
        csrf=self.bootstrap()
        conversation=self.client.post('/api/conversations',headers={'X-CSRF-Token':csrf}).json()['id']
        job=self.client.post(f'/api/conversations/{conversation}/messages',headers={'X-CSRF-Token':csrf},json={'content':'hello'}).json()['job_id']
        import time; time.sleep(.05)
        codex_root=Path(self.tmp.name)/'codex'; thread=codex_root/'sessions'/'2026'/'09'/'29'/'rollout-thread-one.jsonl'
        thread.parent.mkdir(parents=True); thread.write_text('{"type":"thread.started","thread_id":"thread-one"}\n{"type":"event_msg"}\n')
        with patch.dict(os.environ,{'CODEX_HOME':str(codex_root)}):
            download=self.client.get(f'/api/admin/codex-sessions/{job}/thread-download',headers={'X-CSRF-Token':csrf})
        self.assertEqual(download.status_code,200,download.text)
        self.assertEqual(download.content,thread.read_bytes())
        self.assertEqual(download.headers['content-type'],'application/x-ndjson')
        self.assertIn('codex-thread-thread-one.jsonl',download.headers['content-disposition'])
        self.client.post('/auth/logout',headers={'X-CSRF-Token':csrf})
        self.assertEqual(self.client.get(f'/api/admin/codex-sessions/{job}/thread-download').status_code,401)

    def test_admin_can_reset_a_completed_native_session_without_deleting_chat(self):
        csrf=self.bootstrap()
        conversation=self.client.post('/api/conversations',headers={'X-CSRF-Token':csrf}).json()['id']
        job=self.client.post(f'/api/conversations/{conversation}/messages',headers={'X-CSRF-Token':csrf},json={'content':'hello'}).json()['job_id']
        import time; time.sleep(.05)
        reset=self.client.post(f'/api/admin/codex-sessions/{job}/reset',headers={'X-CSRF-Token':csrf})
        self.assertEqual(reset.status_code,200,reset.text)
        self.assertEqual(reset.json(),{'ok':True,'conversation_id':conversation})
        stored=self.client.get(f'/api/conversations/{conversation}').json()
        self.assertIsNone(stored['conversation']['agent_session_id'])
        self.assertEqual(stored['conversation']['thread_input_tokens_estimate'],0)
        self.assertEqual(len(stored['messages']),2)
        fresh=self.client.post(f'/api/conversations/{conversation}/messages',headers={'X-CSRF-Token':csrf},json={'content':'start again'}).json()['job_id']
        time.sleep(.05)
        self.assertEqual(self.app.state.runner.calls[-1]['session_id'],None)
        self.assertNotIn('CONTINUITY FROM THE PREVIOUS CODEX THREAD',self.app.state.runner.calls[-1]['prompt'])
        self.assertFalse(self.client.get(f'/api/conversations/{conversation}').json()['conversation']['fresh_start_pending'])

    def test_admin_can_filter_custom_analysis_and_view_user_facing_conversation(self):
        csrf=self.bootstrap(); self.app.state.runner=CustomAnalysisRunner()
        conversation=self.client.post('/api/conversations',headers={'X-CSRF-Token':csrf}).json()['id']
        job=self.client.post(f'/api/conversations/{conversation}/messages',headers={'X-CSRF-Token':csrf},
                             json={'content':'Find unusual ad groups'}).json()['job_id']
        import time; time.sleep(.05)
        sessions=self.client.get('/api/admin/codex-sessions',headers={'X-CSRF-Token':csrf})
        self.assertEqual(sessions.status_code,200,sessions.text)
        item=next(row for row in sessions.json() if row['job_id']==job)
        self.assertEqual(item['analysis_name'],'Ad-hoc analysis')
        events=self.client.get(f'/api/admin/codex-sessions/{job}/events',headers={'X-CSRF-Token':csrf}).json()
        marker=next(event for event in events if event['event_type']=='custom_analysis')
        self.assertEqual(marker['payload'],{'analysis_name':'Ad-hoc analysis','phase':'identified'})
        self.app.state.store.run(
            'INSERT INTO messages (id,conversation_id,role,content,status,created_at) VALUES (?,?,?,?,?,?)',
            ('earlier-message',conversation,'user','Earlier unrelated chat','completed','2000-01-01T00:00:00+00:00'),
        )
        shown=self.client.get(f'/api/admin/codex-sessions/{job}/conversation',headers={'X-CSRF-Token':csrf})
        self.assertEqual(shown.status_code,200,shown.text)
        self.assertEqual([message['role'] for message in shown.json()['messages']],['user','assistant'])
        self.assertNotIn('Earlier unrelated chat',shown.text)
        self.assertNotIn('operations',shown.text)
        self.client.post('/auth/logout',headers={'X-CSRF-Token':csrf})
        self.assertEqual(self.client.get(f'/api/admin/codex-sessions/{job}/conversation').status_code,401)

    def test_active_job_blocks_duplicate_prompt_and_is_discoverable(self):
        csrf=self.bootstrap(); self.app.state.runner=SlowRunner()
        conversation=self.client.post('/api/conversations',headers={'X-CSRF-Token':csrf}).json()['id']
        first=self.client.post(f'/api/conversations/{conversation}/messages',headers={'X-CSRF-Token':csrf},json={'content':'slow report'})
        self.assertEqual(first.status_code,200,first.text)
        job_id=first.json()['job_id']
        active=self.client.get(f'/api/conversations/{conversation}/active-job')
        self.assertEqual(active.status_code,200,active.text)
        self.assertEqual(active.json()['id'],job_id)
        duplicate=self.client.post(f'/api/conversations/{conversation}/messages',headers={'X-CSRF-Token':csrf},json={'content':'duplicate report'})
        self.assertEqual(duplicate.status_code,409,duplicate.text)
        import time; time.sleep(.35)
        self.assertEqual(self.client.get(f'/api/conversations/{conversation}/active-job').json(),None)

    def test_google_ads_manager_account_accepts_dashed_nine_digit_mcc(self):
        csrf=self.bootstrap()
        clients=self.client.get('/api/admin/clients',headers={'X-CSRF-Token':csrf}).json()
        client_id=clients[0]['id']
        self.assertNotIn('mcc_id',clients[0])
        base=f'/api/admin/clients/{client_id}/packages/google-ads/manager-account'
        response=self.client.put(base,headers={'X-CSRF-Token':csrf},json={'mcc_name':'Demo MCC','mcc_id':'12-345-6789'})
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(response.json()['mcc_id'],'123456789')
        self.assertEqual(self.client.put(base,headers={'X-CSRF-Token':csrf},json={'mcc_id':'123'}).status_code,400)

    def test_admin_validates_and_updates_client_scheduling_timezone(self):
        csrf=self.bootstrap()
        client=self.client.get('/api/admin/clients',headers={'X-CSRF-Token':csrf}).json()[0]
        updated=self.client.patch(f'/api/admin/clients/{client["id"]}',headers={'X-CSRF-Token':csrf},json={
            'name':client['display_name'],'slug':client['slug'],'scheduling_timezone':'America/New_York'})
        self.assertEqual(updated.status_code,200,updated.text)
        self.assertEqual(updated.json()['scheduling_timezone'],'America/New_York')
        detail=self.client.get(f'/api/admin/clients/{client["id"]}',headers={'X-CSRF-Token':csrf}).json()
        self.assertEqual(detail['client']['scheduling_timezone'],'America/New_York')
        invalid=self.client.patch(f'/api/admin/clients/{client["id"]}',headers={'X-CSRF-Token':csrf},json={
            'name':client['display_name'],'slug':client['slug'],'scheduling_timezone':'Mars/Olympus'})
        self.assertEqual(invalid.status_code,400,invalid.text)
        self.assertIn('valid IANA timezone',invalid.text)

    def test_focus_switch_keeps_the_thread_and_its_history(self):
        admin_csrf=self.bootstrap()
        created=self.create_client(admin_csrf,{
            'name':'Alpha','slug':'alpha','identifier':'owner@alpha.com','password':'alpha-owner-password',
            'accounts':[{'account_name':'Demand','customer_id':'111-111-1111'},
                        {'account_name':'Supply','customer_id':'222-222-2222'}]})
        self.assertEqual(created.status_code,200,created.text)
        login=self.client.post('/auth/login',json={'identifier':'owner@alpha.com','password':'alpha-owner-password'})
        csrf=login.json()['csrf']
        accounts={row['account_name']:row['id'] for row in self.client.get('/api/accounts').json()}
        source=self.client.post('/api/conversations',headers={'X-CSRF-Token':csrf}).json()['id']
        self.app.state.store.run('''UPDATE conversations SET agent_session_id=?,workspace_id=?,title=? WHERE id=?''',
                                 ('demand-thread','demand-workspace','Demand history',source))
        self.app.state.store.run('INSERT INTO messages (id,conversation_id,role,content,status,created_at) VALUES (?,?,?,?,?,?)',
                                 ('demand-message',source,'user','Keep this demand context','completed','2026-09-13T00:00:00+00:00'))

        switched=self.client.post(f'/api/conversations/{source}/account',headers={'X-CSRF-Token':csrf},
                                  json={'account_id':accounts['Supply']})
        self.assertEqual(switched.status_code,200,switched.text)
        target=switched.json()
        # B5: every resource is in scope, so changing the focus keeps the thread and its history.
        self.assertEqual((target['conversation_id'],target['created'],target['account_id']),(source,False,accounts['Supply']))
        source_row=self.app.state.store.one('SELECT resource_id,agent_session_id,workspace_id,title FROM conversations WHERE id=?',(source,))
        self.assertEqual(tuple(source_row),(accounts['Supply'],'demand-thread','demand-workspace','Demand history'))
        self.assertEqual(self.client.get(f'/api/conversations/{source}').json()['messages'][0]['content'],'Keep this demand context')
        info=self.client.get('/api/agent-info',params={'conversation_id':source})
        self.assertEqual(info.status_code,200,info.text)
        self.assertEqual(info.json()['account_name'],'Supply')

    def test_account_switch_is_rejected_while_the_loaded_conversation_has_a_running_job(self):
        admin_csrf=self.bootstrap(); self.app.state.runner=SlowRunner()
        created=self.create_client(admin_csrf,{
            'name':'Alpha','slug':'alpha','identifier':'owner@alpha.com','password':'alpha-owner-password',
            'accounts':[{'account_name':'Demand','customer_id':'111-111-1111'},
                        {'account_name':'Supply','customer_id':'222-222-2222'}]})
        login=self.client.post('/auth/login',json={'identifier':'owner@alpha.com','password':'alpha-owner-password'})
        csrf=login.json()['csrf']
        accounts={row['account_name']:row['id'] for row in self.client.get('/api/accounts').json()}
        source=self.client.post('/api/conversations',headers={'X-CSRF-Token':csrf}).json()['id']
        job=self.client.post(f'/api/conversations/{source}/messages',headers={'X-CSRF-Token':csrf},json={'content':'slow report'})
        self.assertEqual(job.status_code,200,job.text)
        blocked=self.client.post(f'/api/conversations/{source}/account',headers={'X-CSRF-Token':csrf},json={'account_id':accounts['Supply']})
        self.assertEqual(blocked.status_code,409,blocked.text)
        import time; time.sleep(.4)

    def test_different_conversations_get_isolated_account_runtime(self):
        admin_csrf=self.bootstrap()
        configured=self.configure_google(admin_csrf,{
            'developer_token':'dev-token','client_id':'client-id','client_secret':'client-secret','mcc_id':'1234567890'})
        self.assertEqual(configured.status_code,200,configured.text)
        created=self.create_client(admin_csrf,{
            'name':'Alpha','slug':'alpha','identifier':'owner@alpha.com','password':'alpha-owner-password',
            'accounts':[{'account_name':'Demand','customer_id':'111-111-1111'},
                        {'account_name':'Supply','customer_id':'222-222-2222'}]})
        self.assertEqual(created.status_code,200,created.text)
        login=self.client.post('/auth/login',json={'identifier':'owner@alpha.com','password':'alpha-owner-password'})
        csrf=login.json()['csrf']
        from server import app as app_module
        with patch('packages.google_ads.web.exchange_code',return_value={'refresh_token':'user-refresh','scope':'https://www.googleapis.com/auth/adwords'}):
            start=self.client.post('/api/packages/google-ads/oauth/start',headers={'X-CSRF-Token':csrf})
            state=parse_qs(urlparse(start.json()['authorization_url']).query)['state'][0]
            callback=self.client.get('/api/packages/google-ads/oauth/callback',params={'code':'auth-code','state':state})
        self.assertEqual(callback.status_code,200,callback.text)
        one=self.client.post('/api/conversations',headers={'X-CSRF-Token':csrf}).json()
        client_id=created.json()['client']['id']
        demand=self.app.state.store.one('SELECT id FROM resources WHERE client_instance_id=? AND name=?',(client_id,'Demand'))['id']
        supply=self.app.state.store.one('SELECT id FROM resources WHERE client_instance_id=? AND name=?',(client_id,'Supply'))['id']
        demand_conversation=self.client.post(f"/api/conversations/{one['id']}/account",headers={'X-CSRF-Token':csrf},json={'account_id':demand}).json()['conversation_id']
        two=self.client.post('/api/conversations',headers={'X-CSRF-Token':csrf}).json()
        supply_conversation=self.client.post(f"/api/conversations/{two['id']}/account",headers={'X-CSRF-Token':csrf},json={'account_id':supply}).json()['conversation_id']
        job1=self.client.post(f"/api/conversations/{demand_conversation}/messages",headers={'X-CSRF-Token':csrf},json={'content':'hello demand'}).json()['job_id']
        job2=self.client.post(f"/api/conversations/{supply_conversation}/messages",headers={'X-CSRF-Token':csrf},json={'content':'hello supply'}).json()['job_id']
        import time; time.sleep(.05)
        self.client.get(f'/api/jobs/{job1}/events')
        self.client.get(f'/api/jobs/{job2}/events')
        self.assertEqual(len(self.app.state.runner.calls),2)
        envs=[call['environment'] for call in self.app.state.runner.calls[-2:]]
        workspaces=[call['workspace'] for call in self.app.state.runner.calls[-2:]]
        self.assertNotEqual(workspaces[0], workspaces[1])
        from kernel.runtime.cli import conversation_resource
        chosen=[conversation_resource('google-ads',environment=env)['external_id'] for env in envs]
        self.assertEqual(sorted(chosen),['1111111111','2222222222'])   # each chat's commands use its own account

    def test_client_users_only_see_and_select_permitted_accounts(self):
        admin_csrf=self.bootstrap()
        created=self.create_client(admin_csrf,{
            'name':'Alpha','slug':'alpha','identifier':'owner@alpha.com','password':'alpha-owner-password',
            'accounts':[{'account_name':'Demo Demand','customer_id':'123-456-7890'},
                        {'account_name':'Demo Brand','customer_id':'987-654-3210'}]})
        self.assertEqual(created.status_code,200,created.text)
        client_id=created.json()['client']['id']
        added=self.client.post(f'/api/admin/clients/{client_id}/users',headers={'X-CSRF-Token':admin_csrf},json={
            'identifier':'analyst@alpha.com','password':'analyst-password-123'})
        self.assertEqual(added.status_code,200,added.text)
        detail=self.client.get(f'/api/admin/clients/{client_id}',headers={'X-CSRF-Token':admin_csrf}).json()
        owner_id=next(u['id'] for u in detail['users'] if u['email_or_identifier']=='owner@alpha.com')
        analyst_id=next(u['id'] for u in detail['users'] if u['email_or_identifier']=='analyst@alpha.com')
        demand_id=next(a['id'] for a in detail['resources'] if a['name']=='Demo Demand')
        brand_id=next(a['id'] for a in detail['resources'] if a['name']=='Demo Brand')
        self.client.delete(f'/api/admin/clients/{client_id}/resources/{brand_id}/grants/{owner_id}',headers={'X-CSRF-Token':admin_csrf})
        self.client.post(f'/api/admin/clients/{client_id}/resources/{brand_id}/grants',headers={'X-CSRF-Token':admin_csrf},json={'user_id':analyst_id,'permission':'read'})
        owner=self.client.post('/auth/login',json={'identifier':'owner@alpha.com','password':'alpha-owner-password'})
        owner_csrf=owner.json()['csrf']
        owner_accounts=self.client.get('/api/accounts').json()
        self.assertEqual([a['account_name'] for a in owner_accounts],['Demo Demand'])
        self.client.post('/auth/logout',headers={'X-CSRF-Token':owner_csrf})
        analyst_login=self.client.post('/auth/login',json={'identifier':'analyst@alpha.com','password':'analyst-password-123'})
        analyst_csrf=analyst_login.json()['csrf']
        analyst_accounts=self.client.get('/api/accounts').json()
        self.assertEqual([a['account_name'] for a in analyst_accounts],['Demo Brand'])
        conversation=self.client.post('/api/conversations',headers={'X-CSRF-Token':analyst_csrf}).json()
        self.assertEqual(conversation['resource_id'],brand_id)
        blocked=self.client.post(f"/api/conversations/{conversation['id']}/account",headers={'X-CSRF-Token':analyst_csrf},json={'account_id':demand_id})
        self.assertEqual(blocked.status_code,404,blocked.text)
        self.client.post('/auth/logout',headers={'X-CSRF-Token':analyst_csrf})
        owner_login=self.client.post('/auth/login',json={'identifier':'owner@alpha.com','password':'alpha-owner-password'})
        owner_csrf=owner_login.json()['csrf']
        owner_conversation=self.client.post('/api/conversations',headers={'X-CSRF-Token':owner_csrf}).json()
        selected=self.client.get('/api/conversations/'+owner_conversation['id']).json()['conversation']['resource_id']
        self.assertEqual(selected,demand_id)

    def test_read_user_can_use_saved_context_without_google_auth(self):
        admin_csrf=self.bootstrap(); s=self.app.state.store
        client_id=s.one('SELECT id FROM client_instances')['id']; stamp='2026-08-31T00:00:00+00:00'
        add_google_account(s,client_id,'saved-account','1234567890','Saved account',active=1)
        added=self.client.post(f'/api/admin/clients/{client_id}/users',headers={'X-CSRF-Token':admin_csrf},json={
            'identifier':'reader@example.com','password':'reader-password'})
        self.assertEqual(added.status_code,200,added.text)
        user_id=s.one('SELECT id FROM users WHERE email_or_identifier=?',('reader@example.com',))['id']
        grant=self.client.post(f'/api/admin/clients/{client_id}/resources/saved-account/grants',headers={'X-CSRF-Token':admin_csrf},json={'user_id':user_id,'permission':'read'})
        self.assertEqual(grant.status_code,200,grant.text)
        login=self.client.post('/auth/login',json={'identifier':'reader@example.com','password':'reader-password'})
        self.assertEqual(login.status_code,200,login.text); csrf=login.json()['csrf']
        self.assertEqual([a['account_name'] for a in self.client.get('/api/accounts').json()],['Saved account'])
        conversation=self.client.post('/api/conversations',headers={'X-CSRF-Token':csrf}).json()
        job=self.client.post(f"/api/conversations/{conversation['id']}/messages",headers={'X-CSRF-Token':csrf},json={'content':'What is in the saved wiki?'})
        self.assertEqual(job.status_code,200,job.text); self.assertIsNotNone(job.json()['job_id'])
        import time; time.sleep(.05)
        events=self.client.get(f"/api/jobs/{job.json()['job_id']}/events").text
        self.assertIn('COMPLETED',events)
        call=self.app.state.runner.calls[-1]
        self.assertEqual(call['environment'].get('BOB_ACCOUNT_PERMISSION'),'read')
        self.assertNotIn('BOB_GOOGLE_ADS_RUNTIME_CONFIG',call['environment'])
        self.assertIn('Account permission: read',call['prompt'])
        self.assertIn('Google Ads connection: not connected',call['prompt'])

    def test_turn_whose_shell_cannot_start_gets_the_fixed_reply(self):
        admin_csrf=self.bootstrap(); s=self.app.state.store
        client_id=s.one('SELECT id FROM client_instances')['id']
        add_google_account(s,client_id,'sandbox-account','1234567890','Sandbox account',active=1)
        added=self.client.post(f'/api/admin/clients/{client_id}/users',headers={'X-CSRF-Token':admin_csrf},json={'identifier':'sandbox-reader@example.com','password':'reader-password'})
        user_id=added.json()['user']['id']
        self.client.post(f'/api/admin/clients/{client_id}/resources/sandbox-account/grants',headers={'X-CSRF-Token':admin_csrf},json={'user_id':user_id,'permission':'read'})
        csrf=self.client.post('/auth/login',json={'identifier':'sandbox-reader@example.com','password':'reader-password'}).json()['csrf']
        self.app.state.runner=BrokenSandboxRunner()
        conversation=self.client.post('/api/conversations',headers={'X-CSRF-Token':csrf}).json()
        response=self.client.post(f"/api/conversations/{conversation['id']}/messages",headers={'X-CSRF-Token':csrf},json={'content':'Add a column to the CSV you shared'})
        self.assertIsNotNone(response.json()['job_id'])
        import time; time.sleep(.1)
        from server.app import SANDBOX_BROKEN_REPLY
        messages=self.client.get(f"/api/conversations/{conversation['id']}").json()['messages']
        self.assertEqual(messages[-1]['content'],SANDBOX_BROKEN_REPLY)
        # The Admin sees it without SSH: the turn's error in Sessions, and the dashboard state.
        from server.app import SANDBOX_BROKEN_ERROR
        admin_csrf=self.client.post('/auth/login',json={'identifier':'admin','password':'a-secure-password'}).json()['csrf']
        job=next(j for j in self.client.get('/api/admin/codex-sessions',headers={'X-CSRF-Token':admin_csrf}).json() if j['job_id']==response.json()['job_id'])
        self.assertEqual(job['error'],SANDBOX_BROKEN_ERROR)
        live=self.client.get('/api/admin/observability',headers={'X-CSRF-Token':admin_csrf}).json()
        self.assertEqual(live['state'],'SANDBOX BROKEN')
        self.assertIn('could not run shell commands',live['diagnosis'])

    def test_live_fetch_without_google_auth_gets_setup_handoff(self):
        admin_csrf=self.bootstrap(); s=self.app.state.store
        client_id=s.one('SELECT id FROM client_instances')['id']; stamp='2026-08-31T00:00:00+00:00'
        add_google_account(s,client_id,'fetch-account','1234567890','Fetch account',active=1)
        added=self.client.post(f'/api/admin/clients/{client_id}/users',headers={'X-CSRF-Token':admin_csrf},json={'identifier':'fetch-reader@example.com','password':'reader-password'})
        self.assertEqual(added.status_code,200,added.text)
        user_id=s.one('SELECT id FROM users WHERE email_or_identifier=?',('fetch-reader@example.com',))['id']
        grant=self.client.post(f'/api/admin/clients/{client_id}/resources/fetch-account/grants',headers={'X-CSRF-Token':admin_csrf},json={'user_id':user_id,'permission':'read'})
        self.assertEqual(grant.status_code,200,grant.text)
        login=self.client.post('/auth/login',json={'identifier':'fetch-reader@example.com','password':'reader-password'})
        csrf=login.json()['csrf']; self.app.state.runner=FetchRunner()
        conversation=self.client.post('/api/conversations',headers={'X-CSRF-Token':csrf}).json()
        response=self.client.post(f"/api/conversations/{conversation['id']}/messages",headers={'X-CSRF-Token':csrf},json={'content':'What happened last week?'})
        self.assertIsNotNone(response.json()['job_id'])
        import time; time.sleep(.1)
        messages=self.client.get(f"/api/conversations/{conversation['id']}").json()['messages']
        self.assertEqual(messages[-1]['content'],google_ads.SETUP_HANDOFF)
        job=self.client.get(f"/api/jobs/{response.json()['job_id']}").json()
        self.assertEqual(job['status'],'completed')
        events=s.all('SELECT payload FROM job_events WHERE job_id=?',(response.json()['job_id'],))
        self.assertTrue(any(json.loads(event['payload'])=={'type':'bob.error','code':'GOOGLE_AUTH_REQUIRED'} for event in events))

    def test_live_fetch_with_forced_reauth_gets_reconnect_handoff(self):
        admin_csrf=self.bootstrap(); s=self.app.state.store
        self.configure_google(admin_csrf,{
            'developer_token':'dev-token','client_id':'client-id','client_secret':'client-secret'})
        client_id=s.one('SELECT id FROM client_instances')['id']; stamp='2026-08-31T00:00:00+00:00'
        add_google_account(s,client_id,'reauth-account','1234567890','Fetch account',active=1)
        added=self.client.post(f'/api/admin/clients/{client_id}/users',headers={'X-CSRF-Token':admin_csrf},json={'identifier':'reauth-reader@example.com','password':'reader-password'})
        user_id=added.json()['user']['id']
        self.client.post(f'/api/admin/clients/{client_id}/resources/reauth-account/grants',headers={'X-CSRF-Token':admin_csrf},json={'user_id':user_id,'permission':'read'})
        refresh_ref=self.app.state.secrets.put('expired-refresh-token')
        s.run('INSERT INTO google_ads_connections VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',('reauth-reader',user_id,client_id,None,None,refresh_ref,'scope','reauth_required',None,'Reauthorization requested by an administrator',stamp,stamp))
        login=self.client.post('/auth/login',json={'identifier':'reauth-reader@example.com','password':'reader-password'})
        csrf=login.json()['csrf']; self.app.state.runner=FetchRunner()
        conversation=self.client.post('/api/conversations',headers={'X-CSRF-Token':csrf}).json()
        response=self.client.post(f"/api/conversations/{conversation['id']}/messages",headers={'X-CSRF-Token':csrf},json={'content':'What happened last week?'})
        import time; time.sleep(.1)
        messages=self.client.get(f"/api/conversations/{conversation['id']}").json()['messages']
        self.assertEqual(messages[-1]['content'],google_ads.REAUTH_HANDOFF)

    def test_command_name_does_not_turn_unrelated_failure_into_google_setup(self):
        csrf=self.bootstrap(); self.app.state.runner=UnrelatedFetchFailureRunner()
        conversation=self.client.post('/api/conversations',headers={'X-CSRF-Token':csrf}).json()['id']
        response=self.client.post(f'/api/conversations/{conversation}/messages',headers={'X-CSRF-Token':csrf},json={'content':'check saved performance'})
        import time; time.sleep(.05)
        job=self.client.get(f"/api/jobs/{response.json()['job_id']}").json()
        self.assertEqual(job['status'],'failed')
        self.assertEqual(job['error'],'query file is invalid')

    def test_membership_status_password_and_removed_role_have_separate_apis(self):
        admin_csrf=self.bootstrap(); s=self.app.state.store
        client_id=s.one('SELECT id FROM client_instances')['id']
        rejected=self.client.post(f'/api/admin/clients/{client_id}/users',headers={'X-CSRF-Token':admin_csrf},json={
            'identifier':'reader@example.com','password':'reader-password','client_role':'management'})
        self.assertEqual(rejected.status_code,422,rejected.text)
        added=self.client.post(f'/api/admin/clients/{client_id}/users',headers={'X-CSRF-Token':admin_csrf},json={
            'identifier':'reader@example.com','password':'reader-password'})
        self.assertEqual(added.status_code,200,added.text); uid=added.json()['user']['id']
        mixed=self.client.patch(f'/api/admin/clients/{client_id}/users/{uid}',headers={'X-CSRF-Token':admin_csrf},json={
            'status':'approved','password':'changed-reader-password'})
        self.assertEqual(mixed.status_code,422,mixed.text)
        suspended=self.client.patch(f'/api/admin/clients/{client_id}/users/{uid}',headers={'X-CSRF-Token':admin_csrf},json={'status':'suspended'})
        self.assertEqual(suspended.status_code,200,suspended.text)
        self.assertEqual(s.one('SELECT status FROM client_memberships WHERE user_id=? AND client_instance_id=?',(uid,client_id))['status'],'suspended')
        self.assertEqual(s.one('SELECT status FROM users WHERE id=?',(uid,))['status'],'approved')
        reset=self.client.post(f'/api/admin/users/{uid}/password',headers={'X-CSRF-Token':admin_csrf},json={'password':'changed-reader-password'})
        self.assertEqual(reset.status_code,200,reset.text)
        login=self.client.post('/auth/login',json={'identifier':'reader@example.com','password':'changed-reader-password'})
        self.assertEqual(login.status_code,200,login.text)

    def test_obvious_generic_prompt_is_blocked_before_codex(self):
        csrf=self.bootstrap()
        invite=self.client.post('/api/admin/invites',headers={'X-CSRF-Token':csrf},json={}).json()['code']
        redeemed=self.client.post('/auth/invite/redeem',json={'code':invite,'identifier':'member','password':'another-secure-password'})
        member_csrf=redeemed.json()['csrf']
        member_id=self.app.state.store.one('SELECT id FROM users WHERE email_or_identifier=?',('member',))['id']; client_id=self.app.state.store.one('SELECT id FROM client_instances')['id']; stamp='2026-08-31T00:00:00+00:00'
        self.app.state.store.run('INSERT INTO google_ads_connections VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',('connection',member_id,client_id,None,None,'secret:refresh','scope','connected',stamp,None,stamp,stamp))
        conversation=self.client.post('/api/conversations',headers={'X-CSRF-Token':member_csrf}).json()['id']
        response=self.client.post(f'/api/conversations/{conversation}/messages',headers={'X-CSRF-Token':member_csrf},json={'content':'explain lambda in python'})
        self.assertEqual(response.status_code,200,response.text)
        self.assertIsNone(response.json()['job_id'])
        self.assertIn('outside this Bob workspace', response.json()['immediate_response'])
        self.assertEqual(self.app.state.runner.calls, [])

    def test_admin_can_change_own_password(self):
        csrf=self.bootstrap()
        wrong=self.client.post('/api/profile/password',headers={'X-CSRF-Token':csrf},json={'current_password':'wrong-password','new_password':'new-admin-password-123'})
        self.assertEqual(wrong.status_code,403)
        changed=self.client.post('/api/profile/password',headers={'X-CSRF-Token':csrf},json={'current_password':'a-secure-password','new_password':'new-admin-password-123'})
        self.assertEqual(changed.status_code,200,changed.text)
        self.client.post('/auth/logout',headers={'X-CSRF-Token':csrf})
        login=self.client.post('/auth/login',json={'identifier':'admin','password':'new-admin-password-123'})
        self.assertEqual(login.status_code,200,login.text)

    def test_codex_out_of_scope_reply_teaches_exact_prompt_cache(self):
        self.app.state.runner = OffScopeRunner()
        csrf=self.bootstrap()
        invite=self.client.post('/api/admin/invites',headers={'X-CSRF-Token':csrf},json={}).json()['code']
        redeemed=self.client.post('/auth/invite/redeem',json={'code':invite,'identifier':'member','password':'another-secure-password'})
        member_csrf=redeemed.json()['csrf']
        member_id=self.app.state.store.one('SELECT id FROM users WHERE email_or_identifier=?',('member',))['id']; client_id=self.app.state.store.one('SELECT id FROM client_instances')['id']; stamp='2026-08-31T00:00:00+00:00'
        self.app.state.store.run('INSERT INTO google_ads_connections VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',('connection',member_id,client_id,None,None,'secret:refresh','scope','connected',stamp,None,stamp,stamp))
        conversation=self.client.post('/api/conversations',headers={'X-CSRF-Token':member_csrf}).json()['id']
        prompt = 'tell me about middleware layers'
        first=self.client.post(f'/api/conversations/{conversation}/messages',headers={'X-CSRF-Token':member_csrf},json={'content':prompt})
        self.assertEqual(first.status_code,200,first.text)
        import time; time.sleep(.05)
        self.client.get(f"/api/jobs/{first.json()['job_id']}/events")
        from server.app import learned_offscope_path
        learned = json.loads(learned_offscope_path().read_text())
        self.assertIn(prompt, learned)
        second=self.client.post(f'/api/conversations/{conversation}/messages',headers={'X-CSRF-Token':member_csrf},json={'content':prompt})
        self.assertEqual(second.status_code,200,second.text)
        self.assertIsNone(second.json()['job_id'])
        self.assertIn('outside this Bob workspace', second.json()['immediate_response'])
        self.assertEqual(len(self.app.state.runner.calls), 1)

    def _send(self, conversation, csrf, content):
        import time
        sent=self.client.post(f'/api/conversations/{conversation}/messages',headers={'X-CSRF-Token':csrf},
                              json={'content':content})
        self.assertEqual(sent.status_code,200,sent.text)
        for _ in range(100):
            if self.client.get(f"/api/jobs/{sent.json()['job_id']}").json()['status'] in ('completed','failed'):
                break
            time.sleep(.02)
        return self.client.get(f'/api/conversations/{conversation}').json()['messages'][-1]['content']

    def test_scheduler_plugin_schedules_any_prompt_for_ticked_users(self):
        import time
        self.app.state.runner=SchedulingRunner()
        admin_csrf=self.bootstrap(); s=self.app.state.store
        client_id=s.one('SELECT id FROM client_instances')['id']
        s.run('UPDATE client_instances SET scheduling_timezone=? WHERE id=?',('America/New_York',client_id))
        invite=self.client.post('/api/admin/invites',headers={'X-CSRF-Token':admin_csrf},json={}).json()['code']
        member=self.client.post('/auth/invite/redeem',json={
            'code':invite,'identifier':'scheduler@example.com','password':'another-secure-password'})
        self.assertEqual(member.status_code,200,member.text)
        member_id=s.one('SELECT id FROM users WHERE email_or_identifier=?',('scheduler@example.com',))['id']
        # Not ticked yet: Scheduler is not in the chat, and its tools refuse.
        member_csrf=member.json()['csrf']
        conversation=self.client.post('/api/conversations',headers={'X-CSRF-Token':member_csrf}).json()['id']
        refused=self._send(conversation,member_csrf,'Every Monday and Friday at 3 am, pause ads with CTR under 0.5%')
        self.assertIn('Your Admin needs to give you Scheduler',refused)
        self.assertNotIn('scheduler',self.app.state.runner.calls[-1]['environment'].get('BOB_SCOPE_PACKAGES',''))
        # The Admin switches Scheduler on and ticks the member (Users & Access).
        admin_csrf=self.client.post('/auth/login',json={'identifier':'admin','password':'a-secure-password'}).json()['csrf']
        base=f'/api/admin/clients/{client_id}'
        h={'X-CSRF-Token':admin_csrf}
        self.assertEqual(self.client.put(f'{base}/packages/scheduler/enabled',headers=h,json={'enabled':True}).status_code,200)
        ticked=self.client.put(f'{base}/packages/scheduler/users/{member_id}',headers=h,json={'allowed':True})
        self.assertEqual(ticked.status_code,200,ticked.text)
        self.assertIn('scheduler',[p['name'] for p in self.client.get(base,headers=h).json()['plugin_access']])
        member_csrf=self.client.post('/auth/login',json={'identifier':'scheduler@example.com',
                                                         'password':'another-secure-password'}).json()['csrf']
        made=self._send(conversation,member_csrf,'Every Monday and Friday at 3 am, pause ads with CTR under 0.5%')
        self.assertEqual(made,'created: Every Monday and Friday at 3:00 AM · America/New_York')
        self.assertIn('scheduler',self.app.state.runner.calls[-1]['environment']['BOB_SCOPE_PACKAGES'])
        self.assertTrue((Path(self.app.state.runner.calls[-1]['environment'].get('BOB_PACKAGES_FILE','x')).parent.parent
                         /'workspace'/'.agents'/'skills'/'scheduler'/'SKILL.md').exists())
        self._send(conversation,member_csrf,'pause it')
        self.assertEqual(self.client.get('/api/jtbd').json()[0]['status'],'paused')
        # Run now: the prompt runs in the job's own thread, as its owner, with the prompt as approval.
        self._send(conversation,member_csrf,'run it now')
        for _ in range(100):
            scheduled_run=s.one('SELECT * FROM scheduled_runs ORDER BY created_at DESC LIMIT 1')
            if scheduled_run and scheduled_run['status']=='completed':
                break
            time.sleep(.02)
        self.assertEqual(scheduled_run['status'],'completed')
        self.assertEqual(scheduled_run['summary'],'Paused 2 ads with CTR under 0.5%. Nothing else changed.')
        run_prompt=self.app.state.runner.calls[-1]['prompt']
        self.assertIn('SCHEDULED ·',run_prompt)
        self.assertIn('approval for the changes it explicitly asks for',run_prompt)
        thread=s.one('SELECT c.* FROM conversations c JOIN scheduled_tasks t ON t.conversation_id=c.id WHERE t.id=?',
                     (scheduled_run['task_id'],))
        self.assertEqual(thread['kind'],'scheduled')
        self.assertIn('now runs in its own thread',self.client.get(f'/api/conversations/{conversation}').json()['messages'][-1]['content'])
        # A second job, active: paused jobs list last.
        self._send(conversation,member_csrf,'every day at 9 am, summarise yesterday')
        jobs=self.client.get('/api/jtbd').json()
        self.assertEqual([(j['schedule'].split(' at')[0],j['status']) for j in jobs],
                         [('Every day','active'),('Every Monday and Friday','paused')])
        self.assertEqual(jobs[1]['conversation_id'],thread['id'])
        # Another member sees the jobs but not what they found.
        self.client.post('/auth/invite/redeem',json={'code':invite,'identifier':'viewer@example.com',
                                                      'password':'viewer-secure-password'})
        seen=self.client.get('/api/jtbd').json()
        self.assertEqual(len(seen),2)
        self.assertIsNone(seen[1]['conversation_id'])
        self.assertIn('Only its owner and Admins',seen[1]['runs'][0]['summary'])
        # Untick the owner: their jobs no longer run.
        h={'X-CSRF-Token':self.client.post('/auth/login',json={'identifier':'admin','password':'a-secure-password'}).json()['csrf']}
        self.client.put(f'{base}/packages/scheduler/users/{member_id}',headers=h,json={'allowed':False})
        task=s.one("SELECT * FROM scheduled_tasks WHERE status='active'")
        run=dict(s.one("SELECT * FROM scheduled_runs LIMIT 1")) | {'id':'r2','scheduled_for':task['next_run_at']}
        s.run('''INSERT INTO scheduled_runs (id,task_id,trigger_type,scheduled_for,claimed_at,status,return_status,created_at)
          VALUES ('r2',?,'scheduled',?,?,'claimed','active',?)''',(task['id'],task['next_run_at'],task['next_run_at'],task['next_run_at']))
        from server.app import dispatch_scheduled_task
        import asyncio
        asyncio.run(dispatch_scheduled_task(self.app,dict(task),run))
        self.assertEqual(s.one("SELECT status,failure_category FROM scheduled_runs WHERE id='r2'")[1],'scheduler_access')

if __name__=='__main__': unittest.main()
