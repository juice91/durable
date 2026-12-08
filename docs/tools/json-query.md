# `json.query`

`json.query` runs a [JMESPath](https://jmespath.org) expression over any JSON value and returns `{result}`. It is
pure, needs no approval, and is in `EAP_ALLOWED_TOOLS` and the Architect's tool list.

## Arguments

| name | type | |
| --- | --- | --- |
| `data` | any JSON, at most 1 MiB | the value to query, usually `{"$ref": "steps.<id>.output"}` or a `$template` object |
| `expression` | string, at most 500 characters | JMESPath |

## Result

`{"result": <value>}`. A path that matches nothing is `{"result": null}`. Errors are `{error: {code, message}}`:

- `expression_invalid`: the expression does not parse, or a function got a value of the wrong type;
- `result_too_large`: the result is over 256 KiB; select less.

## Examples

| expression | meaning |
| --- | --- |
| `items[].title` | a projection: every title |
| `items[?id=='c3'] \| [0]` | a filter, then the first match (or `null`) |
| `(items[?id=='c3'] \| [0]) \|\| items[0]` | the match, else the first item |
| `{links: feed[].post.record.embed.external.uri, n: length(feed)}` | a multiselect hash |

## Scope inside filters

JMESPath resolves a name inside a filter `[?...]`, and on the right-hand side of a projection, against the element
being visited, never against the data's top level. A sibling key of the list is therefore invisible there:

```
data:       {"seen": ["u1", "u3"], "items": [{"uri": "u1"}, {"uri": "u2"}, {"uri": "u3"}]}

items[?!contains(seen, uri)]          wrong: `seen` is null inside the filter, so nothing is excluded (no error)
items[?!contains(root().seen, uri)]   right: [{"uri": "u2"}]
```

`root()` is the one extension to standard JMESPath: no arguments, it returns the whole `data` the expression runs
over, from anywhere in the expression (a filter, a projection, a multiselect hash, after a pipe). With an argument,
or in any other misuse, the expression is `expression_invalid`. Without `root()` there is no way to reach the top
level from inside a filter, and a `$template` cannot put a list into an expression (placeholders are scalars).

`http.request`'s `response_query` runs this same engine, so there `root()` is the whole JSON body (after
`drop_response_paths`). The 500-character expression limit and the 256 KiB result cap are unchanged.

To put a value from an earlier step into an expression use a `$template` input:
`{"expression": {"$template": "items[?id=='{{ steps.pick.output.picks.0 }}'] | [0]"}}`.
