"""Every tool on Bob's one MCP server, with the plugin it belongs to (None: Bob's own, always offered).

A turn offers only the tools of plugins in its conversation's scope (server.agent_runner.tools_in_scope);
the provenance of saved pages reads it too (bob_memory_save).
"""

BOB_TOOLS = {
    'bob_resolve_dates': None,
    'bob_memory_save': None,
    'bob_plugin_submit': 'plugin-builder',
    'bob_plugin_run': None,     # any uploaded plugin in the conversation (kernel.runtime.cli)
    'bob_make_live': None,      # any plugin's approved proposal (kernel.runtime.make_live)
    'bob_apply': 'google-ads',  # built-in apply commands (today only Google Ads has them)
    'bob_data_catalog': 'google-ads',
    'bob_prepare_data': 'google-ads',
    'bob_analyze': 'google-ads',
    'bob_materialize_exploration': 'google-ads',
    'bob_verify_exploration': 'google-ads',
    'bob_publish_result': 'google-ads',
    'bob_record_decision': 'google-ads',
    'bob_schedule_list': 'scheduler',
    'bob_schedule_create': 'scheduler',
    'bob_schedule_update': 'scheduler',
    'bob_schedule_pause': 'scheduler',
    'bob_schedule_resume': 'scheduler',
    'bob_schedule_run_now': 'scheduler',
    'bob_schedule_delete': 'scheduler',
}
