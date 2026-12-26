// What the documentation site shows, and where. Sources are paths under the repository's docs/ folder; a page is
// published only when it is listed here (design notes and maintainer documents stay on GitHub, and links to them
// point there). `slug` is the URL under /docs/ ("" is the documentation home).

const page = (source, slug, label) => ({ source, slug, label });

export const NAV = [
  {
    label: "Getting started",
    items: [
      page("overview.md", "", "Overview"),
      page("comparison.md", "comparison", "Comparison"),
      page("quickstart-compose.md", "quickstart", "Quick start"),
      page("demo.md", "demo", "Demo"),
      page("admin-account.md", "admin-account", "Admin account"),
      page("expose.md", "expose", "Expose Studio and the API"),
    ],
  },
  {
    label: "Concepts",
    items: [
      page("concepts/architecture.md", "concepts/architecture", "How Durable works"),
      page("concepts/durable-execution.md", "concepts/durable-execution", "Durable execution"),
      page("workflows/proving-durability.md", "concepts/proving-durability", "Proving durability"),
      page("concurrency.md", "concepts/concurrency", "Concurrent edits"),
    ],
  },
  {
    label: "Agents",
    items: [
      page("guides/agents.md", "guides/agents", "Agents"),
      page("agents/agent-tools.md", "guides/agents-as-tools", "Agents as tools"),
      page("memory/shared-memory.md", "guides/shared-memory", "Shared memory"),
      page("agents/run-subscriptions.md", "guides/run-subscriptions", "Run subscriptions"),
      page("agents/supervision.md", "guides/supervision", "Supervision (Bots)"),
      page("agents/operations.md", "guides/operations", "Operations as cards"),
      page("architect.md", "guides/architect", "Architect"),
      page("architect-format.md", "reference/architect-format", "Architect formats"),
      page("evals.md", "guides/eval-rules", "Eval rules"),
    ],
  },
  {
    label: "Workflows",
    items: [
      page("guides/workflows.md", "guides/workflows", "Workflows"),
      page("workflows/loops.md", "guides/workflow-loops", "Loops"),
      page("workflows/sleep.md", "guides/workflow-sleep", "Sleep steps"),
      page("workflows/sub-workflows.md", "guides/sub-workflows", "Sub-workflows"),
      page("workflows/deadlines.md", "guides/workflow-deadlines", "Deadlines and timeouts"),
      page("workflows/authoring.md", "guides/workflow-authoring", "Authoring conventions"),
      page("workflows/templates.md", "guides/workflow-templates", "Templates"),
      page("workflows/import.md", "guides/workflow-import", "Import from n8n and Dify"),
      page("guides/schedules.md", "guides/schedules", "Schedules"),
      page("guides/approvals.md", "guides/approvals", "Approvals"),
      page("webhooks.md", "guides/webhooks", "Inbound webhooks"),
    ],
  },
  {
    label: "Knowledge and connections",
    items: [
      page("guides/knowledge-bases.md", "guides/knowledge-bases", "Knowledge bases"),
      page("knowledge-import.md", "guides/knowledge-import", "Import a directory"),
      page("knowledge/images.md", "guides/knowledge-images", "Images"),
      page("knowledge/originals.md", "guides/knowledge-originals", "Document originals"),
      page("connections.md", "guides/connections", "Connections"),
      page("providers/github.md", "guides/github-source", "GitHub source"),
      page("mcp-servers.md", "guides/mcp-servers", "MCP servers"),
      page("mcp-control.md", "guides/mcp-control", "Operate over MCP"),
      page("guides/connect-mcp-clients.md", "guides/connect-mcp-clients", "Connect ChatGPT and Claude"),
      page("external-access.md", "guides/external-agents", "External agents"),
      page("connected-accounts.md", "guides/connected-accounts", "Connected accounts"),
      page("ag-ui.md", "guides/ag-ui", "AG-UI frontends"),
    ],
  },
  {
    label: "Operate",
    items: [
      page("iam.md", "guides/identity-and-access", "Identity and access"),
      page("secrets.md", "guides/secrets", "Secrets"),
      page("guides/model-providers.md", "guides/model-providers", "Model providers"),
      page("providers/anthropic-models.md", "guides/anthropic-models", "Anthropic models"),
      page("providers/cloudflare.md", "guides/cloudflare-workers-ai", "Cloudflare Workers AI"),
      page("guides/observability.md", "guides/observability", "Observability"),
      page("observability/external-traces.md", "guides/external-traces", "External traces"),
    ],
  },
  {
    label: "Reference",
    items: [
      page("configuration.md", "reference/configuration", "Configuration"),
      page("configuration-tuning.md", "reference/configuration-tuning", "Tuning settings"),
      {
        label: "Built-in tools",
        collapsed: true,
        items: [
          page("tools/index.md", "reference/tools", "All tools"),
          page("tools/guarded-tool-calls.md", "reference/tools/guarded-tool-calls", "How a tool call is guarded"),
          page("tools/http-request.md", "reference/tools/http-request", "http.request"),
          page("tools/http-request-unsafe.md", "reference/tools/http-request-unsafe", "http.request_unsafe"),
          page("tools/feed-parse.md", "reference/tools/feed-parse", "feed.parse"),
          page("tools/html-extract.md", "reference/tools/html-extract", "html.extract"),
          page("tools/json-query.md", "reference/tools/json-query", "json.query"),
          page("tools/text-check.md", "reference/tools/text-check", "text.check"),
          page("tools/workflow-history.md", "reference/tools/workflow-history", "workflow.history"),
          page("tools/clock.md", "reference/tools/clock", "clock"),
        ],
      },
      {
        label: "Integrations: Bluesky",
        collapsed: true,
        items: [page("tools/atproto-richtext.md", "reference/tools/atproto-richtext", "atproto.richtext")],
      },
      // Replaced by the pages generated from the API's OpenAPI schema (scripts/openapi.mjs).
      { api: true, label: "HTTP API", collapsed: true },
    ],
  },
  {
    label: "Contributing",
    items: [
      page("contributing.md", "contributing", "Contributing"),
      page("api-layering.md", "contributing/api-layering", "API layering"),
      page("ci.md", "contributing/ci", "CI"),
    ],
  },
];

/** Every listed page, in navigation order. */
export function pages(items = NAV) {
  return items.flatMap((item) => (item.items ? pages(item.items) : item.source ? [item] : []));
}

/** The route of a page below the site's base path, e.g. "docs/quickstart/". */
export function route(slug) {
  return slug ? `docs/${slug}/` : "docs/";
}

/** Starlight's sidebar; `apiPages` are the generated API reference pages. */
export function sidebar(apiPages = [], items = NAV) {
  return items.flatMap((item) => {
    if (item.api) {
      return apiPages.length ? [{ label: item.label, collapsed: true, items: apiPages.map((p) => ({ label: p.label, slug: `docs/${p.slug}` })) }] : [];
    }
    if (item.items) return [{ label: item.label, collapsed: item.collapsed ?? false, items: sidebar(apiPages, item.items) }];
    return [{ label: item.label, slug: item.slug ? `docs/${item.slug}` : "docs" }];
  });
}
