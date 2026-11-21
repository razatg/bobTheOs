"""The per-turn scope wrapper for a package conversation, built from the package's own description."""

from __future__ import annotations

PACKAGE_OFF_SCOPE = "BOB_OFF_SCOPE"


def package_prompt(prompt: str, *, resource_name: str, package_name: str, use_when: str, permission: str,
                   continuity: str = "", media_instruction: str = "", off_scope_sentinel: str = PACKAGE_OFF_SCOPE) -> str:
    return (
        f"You are Bob for this workspace only. This conversation is about the resource '{resource_name}' "
        f"from the package '{package_name}'. The package is for: {use_when}\n"
        "Answer questions about this resource and its data. If the user asks for unrelated general "
        f"knowledge, reply with {off_scope_sentinel} followed by one short sentence refusing as out of scope.\n\n"
        "Follow AGENTS.md. Use the package skill and run its scripts only through ./bob run. Every number "
        "you report must come from a command you ran. Scheduling and other packages are not available in this "
        "conversation.\n\n"
        f"Permission on this resource: {permission}. This package can only read data.\n\n"
        + continuity + media_instruction
        + "Return user-facing Markdown directly.\n\n"
        + f"User message:\n{prompt}\n\nAUTHORITATIVE CURRENT RESOURCE: {resource_name} ({package_name})."
    )
