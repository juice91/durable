# Operations as cards

A Bot (an agent with the `operations.propose` tool) can ask for a change that a person would otherwise make in Studio:
it proposes the change, the platform writes a **card** that says exactly what would happen, and a person approves or denies the
card. The Bot never makes the change and never writes the card.

## What a Bot may propose

| Operation | Tier | What the card says |
|---|---|---|
| `agent.publish` | 2 | the draft's changes against the published version, who it affects, what it newly grants and widens; cannot be undone, but an earlier version can be restored |
| `workflow.archive` | 2 | the schedules it pauses and the workflows that call it; runs that are active make it fail |
| `run.cancel` | 2 | the run, what cancelling does and that it cannot be undone |
| `architect.set_up` | 1 | the model the built-in agents will use and what is created |
| `secret.set_tags` | 1 | the old and new tags of one stored secret; the value is not read and no server restarts; set the old tags again to undo |
| `secret.delete` | 3 | where the secret is used (what you may read, and how many more uses you may not), that whatever refers to it fails, and that it cannot be undone: a person stores it again. The person types the secret's name to confirm. The platform refuses while a managed MCP server, a connection, a webhook trigger or an OAuth client uses it (`secret_in_use`) |
| `webhook.enable` | 3 | what a signed delivery will start: the workflow and its version (or "latest"), the preset, the names of the secrets that verify it, the payload schema, the input map, the limits and the tolerance; warns about side effects without a person's approval. The person types the trigger's name to confirm; an approver who may not grant a secret the trigger uses cannot approve it (`grant_approval_required`) |
| `webhook.update` | 3 | the field-by-field change (masked and bounded) to a trigger's name, description, version, preset config, tolerance, actions or limits, and, when it changes what the trigger grants, that an enabled trigger returns to disabled until a person enables it again. The person types the trigger's name to confirm |
| `kb.document_upload` | 2 | the knowledge base, the document key and type (PDF, plain text, Markdown or JSON), whether it creates the document or replaces its current version, the size limit, and that an ingest run starts (embedding costs model calls). You never send the content: the person uploads a file in Studio and picks it on the card, and the platform reads it once when they approve and then discards the upload. A file that is not theirs, of another type, empty, or over the knowledge base's limit is refused before anything is claimed |
| `mcp_server.connect` | 3 | the host the platform will call, the headers it will send (names only) and that its tools become available to agents given the server. You name the headers; the person picks a stored secret for each when they approve, so no credential passes through the Bot. At most 7 headers; the URL must be a plain https URL the outbound policy allows (`url_refused`). The person types the server's name to confirm |
| `mcp_server.install` | 3 | a catalog entry: for a package, the image it starts as a managed server and each variable it declares (the plain values you gave, and which ones are secrets the person types into a masked field when they approve; a value you send for a secret variable is refused as `secret_value_refused`); for a remote, its host and a pick of a stored secret for each header. The person types the server's name to confirm; an entry withdrawn from the catalog since the card was written makes the card stale |

A tier 1 or 2 operation is offered by default. The agent's spec narrows or names the offer with an optional section:

```json
{ "tools": ["operations.propose"], "operations": { "allow": ["agent.*", "run.cancel"] } }
```

Entries are an operation id or a `prefix.*` pattern (at most 50). `"allow": []` offers nothing. The deployment must also allow
the tool in `EAP_ALLOWED_TOOLS`, and the Architect can never grant it to an agent it drafts.

What the Bot is told about these operations is in [What a Bot is told](supervision.md#what-a-bot-is-told): it learns the list
from `operations__find`, not from a fixed text, so a new operation reaches it without a change to what every Bot is told.

## The two tools

- `operations__find(query)` lists what this run may propose, with each operation's arguments. It changes nothing.
- `operations__propose(operation, args, why)` proposes one change. `why` is the Bot's own reason (at most 500 characters);
  the card shows it apart, headed "The Bot says". A call that could not succeed (an unknown target, a right nobody has,
  invalid arguments) opens no card: the Bot reads why and changes the proposal.

A proposal always waits for a person, whatever the agent's `approvals` say. A run nobody started (a schedule, a webhook), an
evaluation and a loop body ask no one: the proposal is denied at once. A conversation has at most 3 open proposals and a run
at most 10.

## The card and its approval

The platform writes the card from facts it reads through the same services Studio uses. It appears in the approvals inbox and
in chat; the approval item's `summary` holds the whole card as plain text, so a client that draws no cards still shows the
truth, and `card_hash` is the value an approval sends back. The checks, in order, write nothing when one refuses:

1. the approver may approve on the Bot's agent (the existing [approval rule](../iam.md#approvals));
2. a **tier 3** card is approved only by an interactive person (below) who is the person the run acts for, and within an
   hour of the card (403 `tier3_needs_person`; a card past its hour is 409 `card_not_open`). This runs before every check
   that follows, so a caller that is not that person learns nothing about the card;
3. the request carries the card's `card_hash` (409 `card_required`);
4. a card that asks for input is approved by a caller that can draw its fields: Studio and the Bot app, over REST (409
   `approve_in_studio` with the approval's Studio link for MCP `approvals.decide` and AG-UI `resume[]`);
5. an operation that acts on "me" is approved by the person the run acts for;
6. the approver has the operation's own right on the target, and for a publish the right to grant what it grants;
7. what the change depends on is the same as when the card was written (409 `changed_since_card`: the proposal is closed as
   stale, the Bot is told why and may propose again);
8. the inputs are the card's (below).

The change is made once, in the approver's own request and with their identity, and an `operation.<id>` row is written to the
audit log. Denying a card needs only the first check.

## How long a card lives

A card lives as long as the agent's approval timeout (24 hours unless the agent sets another), and a tier 3 card for one
hour at most. The card's expiry is also the deadline of the call that proposed it: the run stops waiting then and the call is
denied as timed out, so a one-hour card does not hold a run for a day. When several calls wait in one response, the wait of
all of them ends at the earliest expiry. A card answered after its expiry is refused (409 `card_not_open`) and nothing is
changed.

## Tier 3 and the interactive person

A tier 3 operation changes who can reach the platform or what leaves it (for example enabling a public webhook, deleting a
secret, connecting an MCP server). It is offered to a Bot only when its spec's `operations.allow` names it exactly, never by a
`prefix.*` pattern or by default. Its card lives for one hour, whatever the agent's approval timeout, and the run stops waiting
at that time. Only an **interactive person** approves it: a `user` whose sign-in the identity plug-in declares
`interactive` ([What a plug-in declares](../iam.md#what-a-plug-in-declares)), who is the person the run acts for. A personal
API key (even its owner's), a chat product's grant token, a run, a service and a webhook are never one, so a key that holds
the `approvals:own` scope can approve tiers 1 and 2 and gets 403 `tier3_needs_person` for tier 3. Every tier 3 operation also
asks the person to type the target's name (`confirm_name`), so a click is not enough.

## Input fields

A card may ask the approver for something the Bot never has: a **masked secret**, a **pick** of a stored secret, a **typed
name** to confirm, some **text** or a **file**. The card lists the fields (at most 8) and the approver fills them in Studio or
the Bot app. A value:

- travels once, in the body of the REST approve request (`inputs`, a map of field name to text, at most 8192 characters
  each), and is handed to the one service that stores it. It is never in an event, a proposal, an audit row, a log line, an
  AG-UI payload, an MCP tool argument or an answer; a refusal or failure message that repeats it is cleared of it;
- is checked against the card's fields, never against what the Bot sent: a missing required field is 422 `input_required`,
  an unknown one `input_unknown`, a wrong one `input_invalid` (the answer names the field and the reason, never the value). A
  typed name must equal the target's name shown on the card (Unicode-normalised, outer spaces ignored, case kept);
- is never kept: a failed change is final and a new proposal asks for the value again;
- cannot be sent by `approvals.decide`, by an AG-UI resume entry or with a denial (422 `inputs_on_denial`).

A Bot proposing such an operation names what it wants changed; it never supplies the value, and a value it puts in its
arguments where the card asks the person is refused.

## In Studio

The approvals inbox, its sheet and the chat draw the card with one renderer, apart from anything a model draws: its own border
and the label "Platform card", the title, the target (a link only to a Studio route), the changes as before and after (with a
notice and a link when there are more than shown), what happens, what the card grants and what it widens, warnings, how to
undo it, who asked and for whom, tier and expiry, and the Bot's reason in a block headed "The Bot says". Every field is drawn
as text. Approve sends the card's hash; it is disabled when the card says an admin must approve what it grants. If the card is
out of date (409 `changed_since_card`) or was never shown in full (409 `card_required`), the card says why and is read again.
A card that asks for input draws its fields under the card, in a block headed "What you supply (the Bot never sees it)":

- a **masked secret** is a password-type box that Studio reads only at the moment you approve. Its value is not kept in the
  page's state, its markup, browser storage or any cache, it is sent once in the approve request, and the box is emptied when
  the card is answered or closed (a refused approve keeps what you typed so you can fix it);
- a **pick** of a stored secret lists the secrets' names only;
- a **file** is uploaded as soon as you choose it, through the same route as a chat attachment, and the card sends only its
  id. A file of a type the card does not accept, empty, or over its size limit is refused on the card before any upload;
- a **typed name** must match the target's name before Approve turns on (capitals count; outer spaces are ignored). A tier 3
  card says "Only the signed-in person this Bot acts for can approve this" and when it expires, in place of its tier number.

Approve stays off until every required field is filled. A refusal of the approve says why in words and leaves the card where
it is: `tier3_needs_person` (sign in as the person the Bot acts for), `approve_in_studio` (open the card in Approvals),
`input_required` and `input_invalid` (fix the field), `input_unknown` and `card_not_open` (the card changed or closed: it is
read again). A chat that decides through its stream cannot carry the values, so there the card links to Approvals and Approve
is off; Deny works as before.

A client that knows no cards (the AG-UI interrupt's `message`, `approvals.list`) shows the approval's `summary`, which holds
the whole card as plain text.

## What the Bot reads back

Only `{status, code, message, ids}`: `succeeded`, `failed`, `refused` or `outcome_unknown`. Never the object or a value. If the
platform lost track of a change in progress (a crash after the approval), the result is `outcome_unknown` after two minutes:
the platform never runs it again by itself and the Bot is told to check the current state before proposing again.

## Handing work to the Architect

A Bot with the tool that hands a workflow problem to the Architect ([Supervision](supervision.md#handing-a-problem-to-the-architect))
reads the next step as a proposal: when the Architect revised a published agent the workflow runs, the report's `proposals`
lists the `agent.publish` proposal to send, and when the Architect is not set up, the refusal names `architect.set_up`.
