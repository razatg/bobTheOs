"""Every tool on Bob's one MCP server, with the plugin it belongs to (None: Bob's own, always offered;
"ability:<field>": offered when a plugin in scope declares that package.yaml field, e.g. analysis).

A turn offers only the tools of plugins in its conversation's scope (server.agent_runner.tools_in_scope);
the provenance of saved pages reads it too (bob_memory_save).
"""

BOB_TOOLS = {
    'bob_resolve_dates': None,
    'bob_search': None,
    'bob_memory_save': None,
    'bob_plugin_fetch': 'plugin-builder',
    'bob_plugin_submit': 'plugin-builder',
    'bob_eval': None,           # the turn's plan, before any plugin command
    'bob_plugin_run': None,     # any uploaded plugin in the conversation (kernel.runtime.cli)
    'bob_make_live': None,      # any plugin's approved proposal (kernel.runtime.make_live)
    'bob_data_catalog': 'ability:analysis',   # any plugin with analysis (kernel.runtime.analysis)
    'bob_prepare_data': 'ability:analysis',
    'bob_analyze': 'ability:analysis',
    'bob_materialize_exploration': 'ability:analysis',
    'bob_verify_exploration': 'ability:analysis',
    'bob_publish_result': 'ability:analysis',
    'bob_record_decision': 'ability:analysis',
    'bob_schedule_list': 'scheduler',
    'bob_schedule_create': 'scheduler',
    'bob_schedule_update': 'scheduler',
    'bob_schedule_pause': 'scheduler',
    'bob_schedule_resume': 'scheduler',
    'bob_schedule_run_now': 'scheduler',
    'bob_schedule_delete': 'scheduler',
}
