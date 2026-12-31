"""The Hermes Agent harness: one process per session, launched through ``hermes acp``.

Hermes Agent is a self-served ACP agent: ``hermes acp`` is an ACP projection of
the operator's Hermes profile gateway -- it imports ``connect_gateway`` and never
builds its own execution owner -- so a session joins the running gateway and the
operator's memory, skills and configured model come along. The gateway must be
running: the Hermes desktop app starts it, ``hermes gateway`` otherwise.
"""

from __future__ import annotations

import asyncio
import functools

from kiro_crew import acp_tool_gate
from kiro_crew.acp import launch as launch_mod
from kiro_crew.acp.harness.base import ProcessAdapter, SpawnContext, SpawnPlan
from kiro_crew.agent_sdk.backends import ACP_BACKEND_HERMES


class HermesLaunch(ProcessAdapter):
    """The per-process adapter ``AcpClient`` launches for a Hermes session."""

    backend = ACP_BACKEND_HERMES

    async def resolve_spawn(self, ctx: SpawnContext) -> SpawnPlan:
        """Refuse-then-mask preflight, then resolve the binary and the launch plan.

        The child authenticates itself through the profile's own files
        (``~/.hermes/config.yaml``, ``~/.hermes/.env``) and reaches the gateway
        over a local websocket, so no per-session credential travels on the
        launch and no config file is written for it.
        """
        hidden = await launch_mod._run_preflight_bounded(
            launch_mod._sandbox_preflight, self.backend, ctx.sandbox_mode
        )
        _bin, argv, spawn_label, stderr_label = await launch_mod.resolve_self_served_launch(
            self.backend
        )
        command = await asyncio.to_thread(
            launch_mod.self_served_command, self.backend, _bin, ctx.session._extra_env
        )
        argv = [*command, *argv[1:]]
        return SpawnPlan(
            argv=argv,
            spawn_label=spawn_label,
            stderr_label=stderr_label,
            extra_hidden_dirs=hidden,
            extra_expose_files=acp_tool_gate.adapter_expose_files(self.backend, hidden),
            wrap_child=functools.partial(launch_mod.wrap_harness_session, self.backend),
        )

    def apply_spawn_env(
        self,
        env: dict[str, str],
        *,
        spawned_binary: str | None = None,
    ) -> None:
        """The child finds the profile gateway through ``~/.hermes`` itself."""
        return None