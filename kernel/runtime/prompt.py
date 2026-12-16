"""Per-turn scope text: which packages and resources this conversation can use."""

from __future__ import annotations

from kernel.runtime.workspace import ScopePackage

OFF_SCOPE = "BOB_OFF_SCOPE"


def sources_note(packages: list[ScopePackage]) -> str:
    """One line per package in scope, so Bob picks the right one without the user naming it."""
    if not packages:
        return "No plugin resources are available to this user. Say so and suggest asking their Admin.\n\n"
    lines = ["Plugins and resources in this conversation (pick by the question; the user need not name one):"]
    for package in packages:
        names = ", ".join(f"{r.name} ({r.permission}{', focus' if r.focus else ''})" for r in package.resources)
        how = f"bob_plugin_run tool, plugin {package.name}, or ./bob <command> on stored data"
        lines.append(f"- {package.name} [{how}]: {package.use_when.strip()} Resources: {names}.")
    lines.append("When a question spans plugins, use each that applies, keep their numbers separate and compare "
                 "only at a grain both share; say when sources cannot be joined.")
    return "\n".join(lines) + "\n\n"


def conversation_prompt(prompt: str, packages: list[ScopePackage], *, continuity: str = "",
                        media_instruction: str = "", off_scope_sentinel: str = OFF_SCOPE, focus: str = "",
                        permission: str = "read") -> str:
    """The per-turn wrapper around the user's message. `focus`: the resource picked in the chat."""
    focused = (f"Focus of this chat: {focus} (permission {permission}). Use it whenever the question does not name "
               "another resource listed here; a name in the message that is not listed does not change it.\n\n"
               if focus else "")
    return (
        "You are Bob for this client's workspace only. Answer questions about the resources below and their "
        f"data. If the user asks for unrelated general knowledge, reply with {off_scope_sentinel} followed by one "
        "short sentence refusing as out of scope.\n\n"
        "Follow AGENTS.md: use the plugins' skills and run their commands as it describes. Every number you report "
        "must come from a command you ran, or be worked out from its results. Changes go live "
        "only through bob_make_live, after the user approved the exact changes shown; keep approval hashes internal and report each change's receipt.\n\n"
        "When the user says a blocker was fixed, or asks to retry, check it again now with the relevant command; "
        "do not repeat an earlier failure from memory.\n\n"
        + focused + sources_note(packages) + continuity + media_instruction
        + "Return user-facing Markdown directly.\n\n"
        + f"User message:\n{prompt}"
    )
