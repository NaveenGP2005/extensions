# MCP tool server extension

This extension declares that an agentic workload discovers and calls tools from
an [MCP](https://modelcontextprotocol.io/) server. The initial release supports
the **Streamable HTTP** transport only. Stdio is intentionally deferred because
it has different process-lifecycle and configuration requirements.

## Usage

The following condition declares the MCP Registry server and the tools the
workload calls. `auth` records the mode an adapter must support; it does not
store credentials or perform authentication.

```yaml
kind: rc.tool_server
interface:
  type: streamable_http
  server: io.example/search
  tools: [search, fetch]
  auth: bearer
configuration:
  env:
    - property: url
      name: SEARCH_MCP_URL
      required: true
    - property: token
      name: SEARCH_MCP_TOKEN
      sensitive: true
```

The corresponding Profile condition is:

```yaml
apiVersion: runtimeconditions.io/v1alpha1
kind: RuntimeConditionsProfile
metadata:
  name: support-agent
workload:
  uri: https://example.com/support-agent
extensions:
  - https://runtimeconditions.io/extensions/rc/mcp/0.1.0/runtimeconditions.extension.yaml:0.1.0
conditions:
  - name: search-server
    kind: rc.tool_server
    interface:
      type: streamable_http
      server: io.example/search
      tools: [search, fetch]
      auth: bearer
    configuration:
      env:
        - property: url
          name: SEARCH_MCP_URL
          required: true
        - property: token
          name: SEARCH_MCP_TOKEN
          sensitive: true
```

## Fields

- `server` is required and names the server in the MCP Registry, not its URL.
  It must be 3–200 characters and match
  `^[a-zA-Z0-9.-]+/[a-zA-Z0-9._-]+$`.
- `tools` is optional. Omit it when the workload may call any tool. When
  present, it is a nonempty list of unique names matching
  `^[A-Za-z0-9_.-]{1,128}$`; an empty list is invalid.
- `auth` is optional: `none` means the client connects without authentication;
  `bearer` means it sets a static bearer token or Authorization header; and
  `oauth` means it uses an SDK OAuth client provider. Omission leaves the mode
  unspecified, not necessarily `none`.

The optional `configuration` maps settings to environment variables read by
the workload; it does not contain an endpoint URL or credentials. Use `env`
for one list, as above, or `alternatives` for two or more alternative lists
of `env` mappings. The supported properties are `url` and `token`; token
mappings must have `sensitive: true`. The names are chosen by the workload,
not prescribed by the MCP SDK. An adapter supplies the connection details and
decides how to provision authentication and enforce any tool allowlist.

## Scope

This release covers Streamable HTTP. Stdio is deferred because it requires
separate process and configuration semantics; it can be added in a later
release without changing this release's meaning.
