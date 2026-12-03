"""`ui.suggest_replies`: the replies Studio's chat shows as buttons under an answer. Pure: no I/O.

The tool itself does nothing: Studio renders the buttons from the call's arguments in the run's stored events (so they
survive a reload), as plain text, and a click sends that text as the person's next message
(`apps/studio/src/components/chat/quickReplies.ts`). Arguments: `eap_schemas.tools.UiSuggestRepliesInput`.
"""

from __future__ import annotations

from typing import Any

from pydantic_ai import RunContext

from eap_runtime import RunDeps, ToolRegistry
from eap_schemas.tools import SUGGEST_REPLIES_TOOL_ID, TOOL_DECLARATIONS, SuggestedReplies


async def suggest_replies(ctx: RunContext[RunDeps], replies: SuggestedReplies) -> dict[str, Any]:
    return {"shown": len(replies)}


def register_suggest_replies_tool(registry: ToolRegistry) -> None:
    registry.register(TOOL_DECLARATIONS[SUGGEST_REPLIES_TOOL_ID], suggest_replies)


__all__ = ["register_suggest_replies_tool", "suggest_replies"]
