---
id: optimization
title: On-demand tools, resources and grep
description: Keep every app command accessible while reducing catalogue and result traffic.
section: Develop with the SDK
order: 24
revision: 4
parent: integration
previous: local-engines#service
next: runtime-options#options
---

## Discover without losing capabilities {#tools}

Optional [disk storage, performance logs, change subscriptions and API context windows](doc:runtime-options)
extend these facilities without changing their default behavior.

`Registry` remains the source of truth. Direct SDK calls and ordinary MCP tools preserve their
names, arguments, output schemas and policies. `describe()` still returns the complete catalogue.
Immutable `catalogue()` and schema-free `summaries()` snapshots are reused until `add`, `replace`
or `remove` changes the registry; `describe(name)` loads one full definition.

`ToolGateway` exposes five standard callable tools instead of every definition:

| Tool | Purpose |
| --- | --- |
| `cy_tools_search` | Search names/descriptions; omit query to browse every command. Follow nextCursor with the same query. |
| `cy_tools_describe` | Retrieve one complete input/output schema. |
| `cy_tools_call` | Invoke the original command with its arguments and the caller's context. |
| `cy_resources_read` | Read an application resource, manifest or chunk. |
| `cy_resources_grep` | Search registered text resources without loading their entire contents. |

Search and describe never execute app commands. Invocation still validates the original schemas
and applies the original policy, including explicit allow-all. No command is permanently hidden.
Search cursors become invalid after registry changes; restart discovery explicitly.

```cpp
#include <cymcp/mcp.hpp>
#include <cymcp/resources.hpp>

auto commands = std::make_shared<cymcp::Registry>(host_policy);
// Register all application operations on commands.
cymcp::ToolGateway gateway(commands);
cymcp::McpServerOptions options;
options.resources = gateway.resources();
cymcp::McpServer server(*gateway.tools(), "My application", options);
// Keep gateway/commands alive while serving. For an API: config.tools = gateway.tools().
```

API transports and Codex automatically choose this mode when constructed with more than
32 tools. `settings.tool_discovery_threshold` changes the threshold; `settings.deferred_tools=false`
keeps full definitions. Typed options expose `tool_discovery_threshold` (`size_t` maximum disables it).
An explicitly created gateway works with any tool-capable transport. Other native agents retain
their native MCP configuration; the SDK does not invent unsupported CLI tool injection.

## Browse categories {#categories}

Call `cy_tools_search({"view":"categories"})` for category names and function
counts, plus `total_categories` and `total_functions`. Follow `nextCursor` with
the same filters. `category:"inventory"` lists just that category's function
summaries; `query` additionally filters names and descriptions.

Categories use the prefix before the first dot: `inventory.stock.get` belongs
to `inventory`. Names without a nonempty prefix belong to `general`. Category
filters are exact and preserve case. Counts refresh after registry changes and
describe registered functions, not permission to execute them.

## Compose calls with embedded Code Mode {#code-mode}

Enable `CYMCP_BUILD_CODE_MODE=ON` and link `CyMCP::CodeMode`. Pass a
`CodeModeGateway` to the provider or MCP server instead of the ordinary gateway.
It adds `cy_tools_execute({code,input?})` to the five discovery tools. QuickJS-NG
is compiled into the application; there is no Node.js, shell or JavaScript helper
executable to install. Core and Code Mode run on Windows, Linux and Android.

```js
const schema = tools.describe('get_counter');
const current = await tools.call('get_counter', {});
return {value: current.value};
```

The async function body has `input`, `tools.search`, `tools.describe`,
`await tools.call`, `resources.read` and `resources.grep`. Only its returned value
and completed-call count reach the client. A large final result becomes a private
resource. The original Registry still checks permissions and schemas.

Each call gets a fresh VM. Default guards are 64 MiB of VM memory, 256 KiB stack,
five seconds of active JavaScript/bridge time, 1 MiB source and 16 MiB per JSON
transfer. Native handlers cooperate with cancellation; a blocked native handler
cannot be forcibly stopped. There is no ambient filesystem, network or module
loader. This isolates capabilities inside the host, not a separate OS process.

For Codex app-server, enable `app_commands.code_mode` and `attach_to_ai`.
For another supported CLI, enable `code_mode` and local `mcp`, leave
`attach_to_ai` false, then configure the CLI's native MCP connection to the app.
The CLI calls `cy_tools_execute`; the application runs it. Direct tool injection
is available only on supported transports. API providers can receive the same gateway.

## Offer documentation links on demand {#documentation}

Optionally fill `ToolGatewayOptions.documentation`, or
`CodeModeOptions.gateway.documentation`, with `DocumentationLink` entries.
Each entry has `id`, `title`, `uri`, `kind` (`ai` or `app`) and a host-defined
`format`; MIME type, description, language and version are optional.
An empty list disables this feature and keeps the original startup schema.

```json
{"view":"documentation","kind":"ai"}
```

Pass these arguments to `cy_tools_search`, or to `tools.search` in Code Mode.
The response contains paged `documentation`, `total_documents` and `revision`.
Use the same kind/query with each cursor. Queries search metadata, never document
bodies. Links and bodies are absent from initial tool definitions.

CyDoc reader routes, Markdown, HTML, PDF, OpenAPI and custom formats are supported
as typed links. The index does not parse or fetch these formats. `readable:true`
means the URI is an authorized registered resource: explicitly read it with
`cy_resources_read`. Other URLs require a client reader. For offline AI reading,
the host can expose text or a machine-readable CyDoc export as a resource.

Chat Lab accepts `app_commands.documentation` with `enabled:true` and `entries`.
Each entry uses `id`, `title`, `uri`, `kind` and `format`, plus optional `mimeType`,
`description`, `language` and `version`. The enabled index selects the discovery
gateway even when `deferred_tools` is false. Use `enabled:false` to disable it.
The supplied `chat-documentation.json` has illustrative file paths to replace.

## Read only the data needed {#resources}

`ResourceRegistry` belongs to `CyMCP::Core`; it also works without MCP or HTTP. Register a
`Resource` with URI, name, MIME type, byte size and a bounded read callback over an **immutable
host snapshot**. No filesystem or network is implicitly exposed. Resource reads have their own
policy (`resources.read`, arguments containing the requested URI), cancellation and ownership checks.

MCP advertises `resources/list`, `resources/read` and an empty template catalogue only when
`McpServerOptions.resources` is supplied. Listing resources does not read their contents.
Small contents are returned directly; larger contents return a JSON manifest
(`type: cymcp.resource.v1`) with `firstUri`, original MIME type, size and chunk size.
Read firstUri and follow `_meta["com.cymcp/chunk"].nextUri` until eof. Text chunks preserve UTF-8;
binary chunks use standard base64. Never treat an excerpt as a full result.

Gateway results over 16 KiB become private resource handles; MCP also includes a standard
`resource_link`. Read with native resources/read or cy_resources_read. Defaults are 32 KiB per
chunk, 64 MiB retained bytes, 128 results and five-minute retention; all are host-configurable.
Results are not listed publicly and are bound to `CallContext.principal`. The host must assign
separate principals for callers that must be isolated. Replacing a registered snapshot invalidates
its old chunk URIs. Expiry or LRU eviction returns ResourceNotFound; it never reruns a command.

A result larger than the retained byte budget remains inline without truncation or re-execution.
To keep arbitrarily large datasets bounded, expose them as host-backed snapshot resources or
paginated application commands from the start. The gateway cannot remove memory already
allocated by a handler returning a large JSON object. Ordinary unwrapped tools keep their original
structured output; the gateway does not violate their outputSchema by substituting a handle.

## Cache and compatibility {#cache}

MCP tools/list and resources/list have revision-bound cursors (64 entries per page by default).
`McpClient::list_tools()` still aggregates every page; `list_tools_page()` reads just one.
An absent nextCursor ends pagination; empty cursors are accepted from other implementations.
`get_tool(name)` uses advertised `cymcp/tools/get` when supported and falls back to full discovery
for older peers. The extension is optional; the five gateway tools use ordinary MCP tool calls.

Client caches are private per instance and keyed by method plus all parameters. Only discovery,
schema lookup and resource reads with positive server ttlMs are cached. Defaults: 256 entries,
16 MiB serialized data and a maximum 30-second TTL. Zero TTL or zero local limits disables caching.
Tools/call and errors are never cached. No background polling occurs. Changes may remain cached
until TTL: use clear_cache() for an immediate refresh after known external changes. Reconnect,
close and received catalogue/resource change notifications invalidate the cache. A tool error also
clears it, without retrying the operation. `cache_stats()` reports hits, misses and retained bytes.

## Fast text search {#grep}

Native `cy_resources_grep` scans registered text incrementally with literal matching and
optional ASCII ignore-case. Set `uri` to search one public snapshot or your private
retained result; omitting it searches public resources only. Results include line
numbers, byte offsets and `readUri`. `limit` is 1–100 matches per page, default 50;
`context_lines` is 0–5, default 0. Excerpts are bounded to 512 UTF-8 bytes.
Continue with the same options and `cursor:nextCursor`. Binary resources are skipped
in a global search and rejected when selected explicitly. No filesystem is traversed.

## Filter a command result before receiving it {#result-grep}

```json
{"name":"diagnostics.get_logs","arguments":{},"grep":{"text":"ERROR","context_lines":2}}
```

Pass this object to `cy_tools_call`. The command runs once, then its result is
retained privately and searched before sending matching lines to the agent.
Strings are searched as raw text; other results use indented JSON. Page through
`cy_resources_grep` with the returned `resource.uri` and the same options, not by
calling the command again. The full retained result remains available until expiry.
If retention/filtering fails after execution, `ResultFilterFailed` reports that the
command already completed. Do not retry a write to recover its output.

In Code Mode, use `await tools.call(name,args,{grep:{text:'ERROR',context_lines:2}})`.
Filtering happens before the VM transfer guard. Include context when relevant values
are on neighboring lines; an excerpt does not preserve arbitrary JSON relationships.

For workspace files, `CyMCP::Platform` offers an optional **ripgrep** adapter:

```cpp
#include <cymcp/search.hpp>

cymcp::FileSearchOptions search_options;
search_options.root = host_selected_folder; // Explicit host/user choice.
// search_options.ripgrep = trusted_rg_executable; // Otherwise resolves rg from PATH.
cymcp::FileSearch search(search_options);
search.add_to(*commands); // workspace.grep and workspace.read; also discoverable through gateway.
```

The host supplies a trusted ripgrep executable separately; the SDK neither bundles nor downloads it.
Regex uses its default Rust engine. Arguments are passed directly without a shell or rg config.
`workspace.grep` accepts pattern, regex (default true), ignore_case, glob and include_ignored
(default false). Hidden files are included; Git metadata and symlinks are excluded. Default ignore
rules remain active unless include_ignored is enabled or an explicit file glob overrides them.
This root scope is not an OS sandbox
against another process changing the filesystem concurrently; use host isolation for untrusted trees.

Pages contain up to 100 matching lines by default, path/line/byteOffset and bounded UTF-8 excerpts.
`truncated` and lineBytes identify longer lines; workspace.read retrieves the full text in ranges.
Continue a search with **cursor only**; each returned cursor replaces the previous one. Search
processes are owned, cancellable, limited to eight concurrent searches and expire after 60 idle
seconds. Non-UTF-8 matches skipped by this text adapter are counted in skippedNonUtf8.
Process/line limits fail explicitly instead of silently discarding results.

`workspace.read` accepts a relative path, offset, length (1–65536 bytes) and optional revision.
Follow nextOffset with the same revision to detect file changes. Reads preserve UTF-8 boundaries;
binary/non-UTF-8 content is rejected. No writes or directories outside the chosen root are exposed.
The registry's host policy still decides whether either command may be invoked.

## Try in Chat Lab {#example}

The default two counter commands stay unchanged. In a private JSON configuration supplied with
`--config`, enable compact exposure and optionally choose a read-only workspace:

```json
{
  "app_commands": {
    "deferred_tools": true,
    "workspace": {"root": "./sample-workspace"}
  }
}
```

Choose an existing folder. Optional workspace.ripgrep specifies its trusted executable. A workspace
is never configured automatically. Compact exposure applies to MCP and direct supported AI tools;
the JSON SDK endpoint retains original command names. Both paths share the same registry/policy.

## Protocol references {#references}

The implementation follows MCP [tools](https://modelcontextprotocol.io/specification/2026-07-28/server/tools),
[resources](https://modelcontextprotocol.io/specification/2026-07-28/server/resources),
[caching](https://modelcontextprotocol.io/specification/2026-07-28/server/utilities/caching) and
[pagination](https://modelcontextprotocol.io/specification/2026-07-28/server/utilities/pagination).
Chunk manifests and targeted lookup are optional CyMCPSDK conventions, not mandatory MCP methods.

## Follow tool discovery {#tool-map}

Read this graph from search to schema to invocation. The call retains the original command's
permissions. A large result may become a private resource handle; read its chunks or search
registered text snapshots without rerunning the operation. For ordinary small results, use the
returned JSON directly.

```graph
{"id":"tool-discovery","controls":"minimal","nodes":[{"id":"search","title":"cy_tools_search","description":"Find an operation by name or description, without executing it.","x":20,"y":20,"outputs":[{"id":"tool","label":"Tool name","type":"string"}],"href":"doc:optimization#tools"},{"id":"describe","title":"cy_tools_describe","description":"Load the full input and output schema of the selected operation.","x":320,"y":20,"inputs":[{"id":"tool","label":"Tool name","type":"string"}],"outputs":[{"id":"schema","label":"Schema","type":"object"}],"href":"doc:optimization#tools"},{"id":"call","title":"cy_tools_call","description":"Invoke the original operation. The registry validates arguments and applies the host policy before its handler runs.","x":620,"y":20,"inputs":[{"id":"schema","label":"Valid arguments","type":"object"}],"outputs":[{"id":"result","label":"Result / handle","type":"object"}],"href":"doc:operations#request-flow"},{"id":"read","title":"cy_resources_read","description":"Read a large result through its private resource URI. Follow firstUri and nextUri until eof; an expired handle never repeats a mutation.","x":620,"y":250,"inputs":[{"id":"resource","label":"Resource URI","type":"string"}],"href":"doc:optimization#resources"},{"id":"grep","title":"cy_resources_grep","description":"Search registered text snapshots. This native search does not traverse workspace files.","x":320,"y":250,"inputs":[{"id":"resource","label":"Text snapshot","type":"string"}],"href":"doc:optimization#grep"}],"links":[{"from":["search","tool"],"to":["describe","tool"]},{"from":["describe","schema"],"to":["call","schema"]},{"from":["call","result"],"to":["read","resource"]},{"from":["call","result"],"to":["grep","resource"]}]}
```

The graph starts in reading mode, so the mouse wheel scrolls the manual. **Explore graph**
enables panning and zooming; **Escape** leaves exploration. **Text view: nodes and connections**
offers the same explanations and documentation links as a searchable list. Enlarge inside the
reader when labels are too small. The [resource guide](doc:optimization#resources) remains the
reference for private handles and chunk ownership.
