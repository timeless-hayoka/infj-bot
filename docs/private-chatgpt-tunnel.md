# Private ChatGPT tunnel

This stdio gateway is intentionally separate from the general-purpose DRIFT MCP server. The default tool is drift_health. Set DRIFT_MCP_MEMORY_READ=1 only for a dedicated, reviewed memory corpus explicitly authorized for ChatGPT. Memory writes, commands, autonomy and inference are not exposed. The gateway uses the local authenticated Compose adapter; it cannot choose arbitrary upstream hosts or follow redirects.

1. Start the private Compose adapter following docs/private-adapter-compose.md, using an isolated state volume for the initial trial.
2. Install the project's Python dependencies into a local virtual environment (python -m pip install -e .). Keep DRIFT_PLUGIN_TOKEN in the local environment, matching the adapter; set DRIFT_PORT if not 8000.
3. Create or reuse a tunnel in https://platform.openai.com/settings/organization/tunnels and a restricted runtime API key with Tunnels Read + Use. Associate the intended ChatGPT workspace where supported.
4. Install the official tunnel-client from https://github.com/openai/tunnel-client/releases/latest and run tunnel-client help quickstart. Enter the runtime key locally as CONTROL_PLANE_API_KEY, never in Git or chat.
5. Configure a local stdio profile using your actual tunnel ID and absolute virtualenv Python path:

```sh
tunnel-client init --sample sample_mcp_stdio_local --profile drift-private --tunnel-id "$DRIFT_TUNNEL_ID" --mcp-command "/absolute/path/to/.venv/bin/python -m drift.core.private_mcp"
tunnel-client doctor --profile drift-private --explain
tunnel-client run --profile drift-private
```

6. In ChatGPT web, Plugins > + > Add custom MCP server > Tunnel, if enabled for your plan/workspace. Select the authorized tunnel, review the tools and create the private connection. Call drift_health first. Do not enable memory reads until the target corpus is approved.
7. If ChatGPT custom MCP access is unavailable, the Responses API can use the tunnel_id directly subject to API permissions and billing.

CI validates actual MCP stdio initialization, exact tool allowlist, authenticated health, rejected wrong token, denied unknown tool, input bounds and retrieval of a synthetic marker persisted across container recreation. A successful CI run is not evidence of a live OpenAI tunnel or ChatGPT invocation.

## Readiness and HTTP 429

The private route is ChatGPT → tunnel client → `drift.core.private_mcp` → the loopback Compose adapter. The general gateway and HTTP MCP bridge have separate ingress limits. Their 429 responses distinguish token refill, daily quota, queue pressure, per-tool limits and the autonomy interval. Respect `Retry-After` and avoid automatically replaying tool calls with side effects.

`drift_health` checks the authenticated adapter response without initializing memory, invoking a model or debiting inference quota. The tunnel client's `/readyz` checks client readiness. Neither check exercises a ChatGPT tool invocation. The private MCP wrapper retries an explicit adapter 429 only when a valid `Retry-After` fits within five seconds of total waiting, with at most three attempts. Longer waits and missing or invalid headers produce a sanitized rate-limit error. Adapter diagnostics contain the fixed route, HTTP status and attempt. Startup probes poll for connection failures or 503 and report other statuses immediately. The trial reports local HTTP status and lifecycle events without publishing the tunnel client's raw runtime log. A 429 from ChatGPT or the tunnel control plane is outside the adapter retry path.

Pull requests targeting `anchor` or the private MCP branch can run preflight without tunnel credentials. The live job still requires the dedicated branch, explicit launch, protected environment and restricted credentials.

## Project-scoped memory reads

The internal cloud adapter accepts `POST /projects/{project}/memory/search`
with `{"query":"release status","limit":5}` and the project's bearer token.
It returns active records from that project's DRIFT memory store. Project
tokens authorize one project and do not authorize the legacy operator
`/memory/search` endpoint.

Configure `DRIFT_PROJECT_MEMORY` as a deployment environment variable. Each
entry names a dedicated directory and the environment variable holding its
token. The directory must already contain `unified_memory.db` and
`chroma.sqlite3` written by the project's DRIFT instance. Use separate,
operator-controlled directories and unique secrets for each project.

```json
{
  "alder": {
    "directory": "/data/drift-projects/alder",
    "token_env": "DRIFT_ALDER_READ_TOKEN"
  }
}
```

Projects that have no entry are unavailable. Existing unscoped data is not
copied into a project store. This endpoint grants access by project, so
everyone holding the same project token has the same read access.
