import asyncio
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from server.models import Store
from server.schedule_tools import ScheduleToolContext, ScheduleTools
from kernel.identity import resources as res
from server.scheduling import (
    ScheduleRepository,
    Scheduler,
    display_schedule,
    next_occurrence,
    next_weekly_occurrence,
    parse_days,
)


class ScheduleTimeTests(unittest.TestCase):
    def test_first_occurrence_uses_local_timezone_and_skips_a_passed_time(self):
        before = datetime(2026, 10, 13, 22, 29, tzinfo=timezone.utc)
        first = next_weekly_occurrence(2, '04:00', 'Asia/Kolkata', before)
        self.assertEqual(first, datetime(2026, 10, 13, 22, 30, tzinfo=timezone.utc))
        after = datetime(2026, 10, 13, 22, 31, tzinfo=timezone.utc)
        following = next_weekly_occurrence(2, '04:00', 'Asia/Kolkata', after)
        self.assertEqual(following, datetime(2026, 10, 20, 22, 30, tzinfo=timezone.utc))

    def test_several_days_run_on_the_nearest_one(self):
        # Wednesday 14 October 2026, 10:00 in Kolkata: Monday-and-Friday next runs Friday, then Monday.
        wednesday = datetime(2026, 10, 14, 4, 30, tzinfo=timezone.utc)
        first = next_occurrence((0, 4), '09:00', 'Asia/Kolkata', wednesday)
        self.assertEqual(first, datetime(2026, 10, 16, 3, 30, tzinfo=timezone.utc))
        self.assertEqual(next_occurrence((0, 4), '09:00', 'Asia/Kolkata', first),
                         datetime(2026, 10, 19, 3, 30, tzinfo=timezone.utc))

    def test_days_are_read_from_plain_words(self):
        self.assertEqual(parse_days('Monday and Friday'), (0, 4))
        self.assertEqual(parse_days('Mon, Wed & Fri'), (0, 2, 4))
        self.assertEqual(parse_days('every Tuesdays'), (1,))
        self.assertEqual(parse_days('weekdays'), (0, 1, 2, 3, 4))
        self.assertEqual(parse_days('daily'), tuple(range(7)))
        self.assertIsNone(parse_days('sometime next week'))
        self.assertEqual(display_schedule('0,4', '09:00', 'Asia/Kolkata'),
                         'Every Monday and Friday at 9:00 AM · Asia/Kolkata')
        self.assertEqual(display_schedule('0,1,2,3,4', '18:30', 'UTC'), 'Every weekday at 6:30 PM · UTC')
        self.assertEqual(display_schedule('2', '16:00', 'UTC', recurring=False), 'Once, next Wednesday at 4:00 PM · UTC')

    def test_nonexistent_dst_time_is_normalized_forward(self):
        reference = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
        result = next_weekly_occurrence(6, '02:30', 'America/New_York', reference)
        self.assertEqual(result, datetime(2026, 3, 8, 7, 30, tzinfo=timezone.utc))


class SchedulePersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / 'metadata.sqlite3')
        timestamp = '2026-10-11T00:00:00+00:00'
        self.store.run('INSERT INTO users (id,email_or_identifier,password_hash,role,status,password_must_change,created_at,last_login_at) VALUES (?,?,?,?,?,?,?,?)',
                       ('owner','owner@example.com','hash','member','approved',0,timestamp,None))
        self.store.run('''INSERT INTO client_instances
          (id,slug,display_name,worker_ref,status,created_at) VALUES (?,?,?,?,?,?)''',
          ('client','client','Client','client','active',timestamp))
        self.store.run('''INSERT INTO client_memberships VALUES (?,?,?,?,?,?)''',
                       ('owner','client','member','approved','owner',timestamp))
        res.enable_package(self.store, 'client', res.SCHEDULER, 'admin')
        res.set_plugin_user(self.store, 'client', res.SCHEDULER, 'owner', True, 'admin')
        self.store.run('''INSERT INTO conversations
          (id,user_id,client_instance_id,resource_id,agent_backend,workspace_id,title,created_at,last_activity_at)
          VALUES (?,?,?,?,?,?,?,?,?)''',
          ('conversation','owner','client',None,'codex','conversation','Chat',timestamp,timestamp))
        self.repo = ScheduleRepository(self.store)

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def create_task(self):
        return self.repo.create(
            client_instance_id='client', owner_user_id='owner',
            conversation_id='conversation', prompt='Which text ads need changes?',
            days=(2,), local_time='04:00', timezone_name='Asia/Kolkata',
        )

    def schedule_tools(self, host_job_id='host-job'):
        return ScheduleTools(ScheduleToolContext(
            metadata_db=self.store.path,
            client_id='client',
            user_id='owner',
            conversation_id='conversation',
            host_job_id=host_job_id,
        ))

    def test_typed_tools_create_and_manage_a_weekly_job(self):
        tools = self.schedule_tools()
        try:
            created = tools.create(
                'Which text ads need changes based on performance?', 'Monday and Friday', '3 am'
            )
            self.assertTrue(created['ok'])
            self.assertEqual(created['task']['prompt'],
                             'Which text ads need changes based on performance?')
            self.assertIn('Every Monday and Friday at 3:00 AM', created['task']['schedule'])
            paused = tools.pause()
            self.assertEqual(paused['action'], 'paused')
            moved = tools.update('Friday', '18:30')
            self.assertIn('Every Friday at 6:30 PM', moved['task']['schedule'])
            resumed = tools.resume()
            self.assertEqual(resumed['action'], 'resumed')
            requested = tools.delete(confirm=False)
            self.assertEqual(requested['action'], 'confirmation_required')
            deleted = tools.delete(confirm=True)
            self.assertEqual(deleted['action'], 'deleted')
            self.assertEqual(tools.list()['tasks'], [])
        finally:
            tools.close()

    def test_typed_tools_refuse_to_guess_when_multiple_jobs_exist(self):
        self.create_task()
        self.repo.create(
            client_instance_id='client', owner_user_id='owner',
            conversation_id='conversation', prompt='What happened last week?',
            days=(1,), local_time='04:00', timezone_name='Asia/Kolkata',
        )
        tools = self.schedule_tools()
        try:
            result = tools.pause()
            self.assertFalse(result['ok'])
            self.assertEqual(result['error']['code'], 'TASK_SELECTION_REQUIRED')
            self.assertEqual(len(result['tasks']), 2)
        finally:
            tools.close()

    def test_run_now_is_marked_for_host_dispatch_and_preserves_deadline(self):
        task = self.create_task()
        deadline = task['next_run_at']
        tools = self.schedule_tools('chat-job')
        try:
            result = tools.run_now(task['id'])
            self.assertTrue(result['ok'])
        finally:
            tools.close()
        run = self.store.one('SELECT * FROM scheduled_runs WHERE task_id=?', (task['id'],))
        self.assertEqual(run['request_job_id'], 'chat-job')
        self.assertEqual(self.repo.get(task['id'])['next_run_at'], deadline)

    def test_typed_tools_need_the_scheduler_tick_or_plugin(self):
        res.set_plugin_user(self.store, 'client', res.SCHEDULER, 'owner', False, 'admin')
        tools = self.schedule_tools()
        try:
            result = tools.create('What happened last week?', 'Tuesday', '04:00')
            self.assertFalse(result['ok'])
            self.assertEqual(result['error']['code'], 'SCHEDULING_PERMISSION_REQUIRED')
            res.set_plugin_user(self.store, 'client', res.SCHEDULER, 'owner', True, 'admin')
            res.disable_package(self.store, 'client', res.SCHEDULER)
            self.assertFalse(tools.create('What happened last week?', 'Tuesday', '04:00')['ok'])
            res.enable_package(self.store, 'client', res.SCHEDULER, 'admin')
            self.assertFalse(tools.create('What happened last week?', 'sometime', '04:00')['ok'])
            self.assertTrue(tools.create('What happened last week?', 'Tuesday', '04:00')['ok'])
        finally:
            tools.close()

    def test_a_one_off_job_is_done_after_its_run(self):
        tools = self.schedule_tools()
        try:
            created = tools.create('Send the month-end summary', 'Friday', '17:00', 'once')
        finally:
            tools.close()
        self.assertTrue(created['task']['schedule'].startswith('Once, next Friday'))
        task_id = created['task']['task_id']
        self.store.run('UPDATE scheduled_tasks SET next_run_at=? WHERE id=?', ('2026-10-06T22:30:00+00:00', task_id))

        async def dispatch(_task, _run):
            return None

        claimed = Scheduler(self.store, dispatch).claim_next_due(datetime(2026, 10, 6, 23, 0, tzinfo=timezone.utc))
        self.assertIsNone(self.repo.get(task_id)['next_run_at'])
        self.repo.finish(claimed[1]['id'], 'completed', 'Sent.')
        self.assertEqual(self.repo.get(task_id)['status'], 'done')

    def test_claim_is_atomic_and_advances_the_recurring_occurrence(self):
        task = self.create_task()
        due = '2026-10-06T22:30:00+00:00'
        self.store.run('UPDATE scheduled_tasks SET next_run_at=? WHERE id=?', (due, task['id']))

        async def dispatch(_task, _run):
            return None

        scheduler = Scheduler(self.store, dispatch)
        claimed = scheduler.claim_next_due(datetime(2026, 10, 6, 23, 30, tzinfo=timezone.utc))
        self.assertIsNotNone(claimed)
        claimed_task, run = claimed
        self.assertEqual(claimed_task['id'], task['id'])
        self.assertEqual(run['scheduled_for'], due)
        self.assertIsNone(scheduler.claim_next_due(datetime(2026, 10, 6, 23, 30, tzinfo=timezone.utc)))
        stored = self.repo.get(task['id'])
        self.assertEqual(stored['status'], 'running')
        self.assertEqual(stored['next_run_at'], '2026-10-13T22:30:00+00:00')

    def test_run_now_preserves_the_recurring_deadline_and_pause_state(self):
        task = self.create_task()
        deadline = task['next_run_at']
        self.repo.pause(task['id'])
        run = self.repo.create_manual_run(task['id'])
        self.assertEqual(run['trigger_type'], 'run_now')
        self.assertEqual(run['return_status'], 'paused')
        self.repo.finish(run['id'], 'completed', 'No action needed.')
        stored = self.repo.get(task['id'])
        self.assertEqual(stored['status'], 'paused')
        self.assertEqual(stored['next_run_at'], deadline)

    def test_occurrence_older_than_grace_period_is_recorded_and_not_dispatched(self):
        task = self.create_task()
        due = '2026-10-06T22:30:00+00:00'
        self.store.run('UPDATE scheduled_tasks SET next_run_at=? WHERE id=?', (due, task['id']))

        async def dispatch(_task, _run):
            return None

        scheduler = Scheduler(self.store, dispatch, grace_hours=6)
        self.assertIsNone(scheduler.claim_next_due(datetime(2026, 10, 8, 0, 0, tzinfo=timezone.utc)))
        skipped = self.store.one('SELECT * FROM scheduled_runs WHERE task_id=?', (task['id'],))
        self.assertEqual(skipped['status'], 'skipped')
        self.assertEqual(skipped['failure_category'], 'missed_grace_period')
        stored = self.repo.get(task['id'])
        self.assertEqual(stored['status'], 'active')
        self.assertEqual(stored['next_run_at'], '2026-10-13T22:30:00+00:00')

    def test_delete_requires_a_recent_confirmation(self):
        task = self.create_task()
        self.assertFalse(self.repo.confirm_delete(task['id']))
        self.repo.request_delete(task['id'])
        self.assertTrue(self.repo.confirm_delete(task['id']))
        self.assertEqual(self.repo.get(task['id'])['status'], 'deleted')

    def test_restart_marks_active_run_interrupted_and_restores_pause_state(self):
        task = self.create_task()
        self.repo.pause(task['id'])
        run = self.repo.create_manual_run(task['id'])

        async def dispatch(_task, _run):
            return None

        Scheduler(self.store, dispatch).recover_interrupted()
        self.assertEqual(self.store.one('SELECT status FROM scheduled_runs WHERE id=?',(run['id'],))['status'],
                         'interrupted')
        self.assertEqual(self.repo.get(task['id'])['status'], 'paused')


if __name__ == '__main__':
    unittest.main()
