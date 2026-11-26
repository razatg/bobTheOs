---
name: scheduler
description: "Use when someone wants Bob to do something on a schedule (\"every Monday and Friday at 9 am ...\", \"each weekday ...\", \"next Tuesday at 4 pm ...\", or a message starting /sch), or to list, pause, resume, move, run now or delete a scheduled job."
---

# Scheduler

A scheduled job is a **prompt** that Bob runs at the times its owner chose: some weekdays at one local time,
every week or once. At each time Bob runs the prompt as a normal chat message in the job's own thread, with
the plugins, data and keys its owner has then, and does what it says.

## Make a job

From the message, work out four things:

1. **The prompt:** what Bob should do each time, in the person's words, without the timing. Keep every
   instruction in it, including any change it asks Bob to make ("…and pause ads with CTR under 0.5%").
2. **Days:** "Monday and Friday", "weekdays", "weekends", "daily", or one day.
3. **Time:** one local time ("9 am", "18:30"). The client's timezone applies.
4. **Repeat:** `weekly` (the default: "every …", "each …") or `once` ("next Tuesday", "on Friday", "this
   Thursday").

Then call `bob_schedule_create(prompt, days, local_time, repeat)`.

- **Several days at one time** ("Monday and Friday at 9 am") is one job.
- **Different times** ("Monday 9 am and Friday 5 pm") is one job per time: create each and say so.
- If something is missing or unclear (no time, "sometime next week"), ask one short question and create
  nothing yet.
- A message starting `/sch` is a scheduling request like any other; the prefix is not part of the prompt.

**If the prompt asks Bob to change something** (pause, apply, send, update, delete), the prompt is the
owner's approval for exactly that change on every run. Say so plainly when you confirm, e.g. *"Each run
will make this change on its own: pause ads with CTR under 0.5%."* Anything else a run finds is only
reported, not done.

Confirm in one or two lines: the prompt, the schedule as the tool returns it, and the first run.

## Manage jobs

- `bob_schedule_list`: the person's jobs in this chat.
- `bob_schedule_pause` / `bob_schedule_resume`, `bob_schedule_update(days, local_time)`,
  `bob_schedule_run_now` (runs it now without moving its next time), `bob_schedule_delete` (ask the person
  to confirm, then call again with `confirm=true`).
- With one job in the chat, call without a task id. With several, list them and use the task id only if
  the person's words match one; otherwise ask which.

On a tool error, tell the person its message plainly; never say a job changed when it did not.
