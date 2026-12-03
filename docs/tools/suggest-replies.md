# `ui.suggest_replies`

`ui.suggest_replies` offers the person short replies as buttons under an agent's answer in Studio's chat. It does
nothing else: it reads and changes nothing and needs no approval. The built-in Architect has it; any other agent may
list it. It is in `EAP_ALLOWED_TOOLS` in the deploy manifests (a built-in agent may use it either way).

## Arguments

| name | type | |
| --- | --- | --- |
| `replies` | 1 to 6 strings of 1 to 120 characters | each one a whole reply, written as the person's own message |

```json
{"replies": ["Publish it", "Add an approval step first"]}
```

## Result

```json
{"shown": 2}
```

## In the chat

Studio renders the buttons from the call stored with the run, so they are still there after a reload. They are plain
text (no Markdown or HTML). Clicking one sends exactly its text as the person's next message. They show only under the
latest turn, once it has completed and while a message can be sent; after one is used, or after any newer message, they
are gone. The person can always type something else instead. A suggested reply is never an approval: an action that
needs one still shows its own approval card.

Other clients (AG-UI, the API) see an ordinary tool call and may render it as they like.
