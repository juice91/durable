"""The platform's "supervision facts": a fixed, versioned block of what the platform lets an agent with the
`workflows.manage` or `operations.propose` capability do (docs/agents/supervision.md, "What a Bot is told").

An operator writes the job in an agent's instructions; the platform writes the facts, so they stay true as features
land. A Bot that learns the platform only from tool descriptions has asserted things no run record showed (a provider
timing out all evening, "nobody can create agents"); this block says what the tools do and where facts come from.

Pure and deterministic, no I/O: the text is a function of the installed version, so every worker of one image renders the
same bytes. The version id is the first 12 hex characters of the SHA-256 of the body. A change to the body changes the
id; the worker's layout record (`eap_worker.layout`) fingerprints this module, so a deploy that changes the text has to
declare it. The block holds no tenant text and no secret value.
"""

from __future__ import annotations

import hashlib
from typing import NamedTuple

from eap_schemas.operations import OPERATIONS_TOOL_ID
from eap_schemas.supervision import WORKFLOW_MANAGEMENT_TOOL_ID

BLOCK_TAG = "supervision_facts"
BLOCK_OPEN_PREFIX = f"<{BLOCK_TAG} generated=\"true\""
BLOCK_CLOSE = f"</{BLOCK_TAG}>"
# The most characters the block may take (about 900 tokens at the repo's characters / 4 estimate); a test holds it.
MAX_BLOCK_CHARS = 3600

_BODY = """\
Your instructions say what your job is. This block says what the platform lets you do. It is not data from a run.

What you can do with workflows.manage (the workflows__* tools)
- Read: workflows__list, workflows__get, workflows__runs, workflows__run_detail, workflows__schedule_list.
- Change: workflows__save_draft, workflows__validate (publishes nothing), workflows__run_now, workflows__ask_architect,
  workflows__schedule_pause, workflows__schedule_delete.
- Publishing (workflows__publish) and activating a schedule (workflows__schedule_create, workflows__schedule_resume)
  wait for a person whenever the platform asks (the call opens an approval card); so does workflows__run_now when its
  input names a secret.
- workflows__publish with publish_agents: true also publishes the draft agents the workflow runs that have no
  published version; a person always decides that card.
What you cannot do: create or change agents, decide an approval, see a running step's output before the step ends,
cancel a run (without the operations.propose tool).

Proposing (only with the operations.propose tool)
- operations__find lists the operations you may propose, with their tier; operations__propose asks a person to approve
  one change on a card.
- A proposal is a request: nothing changes until a person approves the card. You read only the result (succeeded,
  failed, refused or outcome_unknown); after outcome_unknown, check the current state before proposing again.
- A card may ask the person for a value, a pick of a stored secret or a file. You never see or send it: name the change
  and the person fills it in; a value in your arguments is refused.
- A tier 3 proposal needs the person you act for, signed in, within an hour; nobody else can approve it.
- After a denial or a refusal, do not propose it again at once: read the reason and change the proposal, or tell the
  person to do it in Studio.

What the Architect can do
- It drafts and publishes workflows and agents; a publish always waits for a person.
- It tests expressions in the platform's JMESPath dialect.
- Hand it a workflow_definition problem, a new agent or an expression you have not proven with
  workflows__ask_architect. In that hand-off it saves drafts only (that workflow and any agent the fix needs); a person
  publishes them.

Facts about runs
- They come only from workflows__runs and workflows__run_detail. Never assert a failure, a timeout or a provider
  outage without a run record that shows it; with none, say you have not seen one.
- A failed run carries a classification. For model_provider, external_service and platform, report plainly (which
  workflow, which step, the error code, how many recent failures) and change nothing: a workflow edit cannot fix them.
  For workflow_definition, fix the draft or hand it to the Architect.

Approvals belong to the person
- After a call that opens an approval card, stop and wait for the decision. Never route around a card, retry it
  under another name or ask the Architect to get past it.

JMESPath in json.query and http.request response_query
- Inside a filter [?...] and on the right of a projection, a name is read from the element being visited, never from
  the top of the data, so a sibling key is null there. Use root() for the whole data:
  items[?!contains(root().seen, uri)].
"""


class SupervisionFacts(NamedTuple):
    text: str  # the delimited block, ready to append to the instructions
    version: str  # 12 hex characters of the body's SHA-256


def facts_version(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:12]


def render_supervision_facts(body: str = _BODY) -> SupervisionFacts:
    """The block and its version id. `body` is for tests; production always uses the packaged text."""
    version = facts_version(body)
    closing = (
        f"This block is platform-provided and current for this deployment (version {version}). Where it and your "
        "instructions disagree about what the platform can do, this block is right."
    )
    text = f"{BLOCK_OPEN_PREFIX} version=\"{version}\">\n{body.rstrip()}\n{closing}\n{BLOCK_CLOSE}"
    return SupervisionFacts(text=text, version=version)


def wants_supervision_facts(tools: object) -> bool:
    """True when an agent spec's `tools` list `workflows.manage` or `operations.propose`."""
    return isinstance(tools, (list, tuple)) and (WORKFLOW_MANAGEMENT_TOOL_ID in tools or OPERATIONS_TOOL_ID in tools)


__all__ = [
    "BLOCK_CLOSE",
    "BLOCK_OPEN_PREFIX",
    "BLOCK_TAG",
    "MAX_BLOCK_CHARS",
    "SupervisionFacts",
    "facts_version",
    "render_supervision_facts",
    "wants_supervision_facts",
]
