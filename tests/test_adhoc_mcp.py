import argparse
import tempfile
import unittest
import datetime as dt
from pathlib import Path
from unittest.mock import patch

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from dataclasses import asdict

from kernel.runtime import analysis as kernel_analysis
from kernel.runtime.analysis import AnalysisToolError
from lib.bob.mcp.server import bob_publish_result


def step(name, request, **args):
    """One step of Google's `analysis` command, as its run answers it."""
    try:
        return plugin_steps.STEPS[name](request, argparse.Namespace(**args))
    except AnalysisError as exc:
        return {"ok": False, "error": {"code": "ANALYSIS_FAILED", "message": str(exc)}}


class PluginState:
    """The account's data folder a run of Google's analysis command keeps its handles in."""

    def __enter__(self):
        self.directory = tempfile.TemporaryDirectory()
        self.patch = patch.object(plugin_steps, "STATE_ROOT", Path(self.directory.name))
        self.patch.start()
        return self

    def __exit__(self, *exc):
        self.patch.stop()
        self.directory.cleanup()

    def prepare(self, source):
        handle = "dataset-" + "0" * 32
        plugin_steps._save(handle, {"prepared": asdict(source)})
        return handle


def prepared(rows, dataset="adgroup_network_period"):
    return PreparedDataset(
        handle="dataset-1",
        spec=DATASETS[dataset],
        start="2026-09-01",
        end="2026-09-07",
        primary_goal="installs",
        rows=tuple(rows),
    )














class MCPHandshakeTests(unittest.TestCase):
    def test_stdio_server_lists_only_approved_tools(self):
        async def exercise():
            root = Path(__file__).resolve().parents[1]
            params = StdioServerParameters(
                command=str(root / ".venv" / "bin" / "python"),
                args=["-m", "lib.bob.mcp.server"],
                cwd=root,
            )
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = await session.list_tools()
                    self.assertEqual({tool.name for tool in tools.tools}, {
                        "bob_resolve_dates", "bob_search", "bob_memory_save", "bob_plugin_fetch", "bob_plugin_submit", "bob_eval", "bob_plugin_run", "bob_make_live", "bob_data_catalog", "bob_prepare_data",
                        "bob_analyze", "bob_materialize_exploration", "bob_verify_exploration", "bob_publish_result", "bob_record_decision",
                        "bob_schedule_list", "bob_schedule_create", "bob_schedule_update",
                        "bob_schedule_pause", "bob_schedule_resume", "bob_schedule_run_now",
                        "bob_schedule_delete",
                    })
        anyio.run(exercise)


if __name__ == "__main__":
    unittest.main()
