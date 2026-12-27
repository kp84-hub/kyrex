# Public document pilot

Disabled by default. Only enable on an isolated test Browser Host after reviewing
the public URL list. The normal cloud Compose file works without the renderer.
The example targets Linux x86-64 with AVX2. No Windows or phone changes.

## Routing

Set KYREX_BLOOD_PUBLIC_URLS in the existing private host environment to a
comma-separated list of exact public HTTPS URLs, including the path (use /
for the root), without spaces. Use public articles that return HTML directly.
Never include account pages, signed links, internal documents or state-changing
GET endpoints. No wildcard, port, query string, fragment or embedded credentials.
For example, use https://example.org/ for an initial single-document check.
The existing Bot and host allowlists must also authorize the destination.

The operator accepts one to four exact navigate/read pairs. Every operation
must be authorized before the batch starts. The host fetches unique documents
concurrently and retains request order, with an equal share of the response
budget per source. All other tasks continue through their original driver.
The host checks DNS answers and pins a public IPv4 address with TLS hostname
verification. It sends no user headers or cookies and refuses redirects.

Only HTML up to 120,000 bytes is sent over a local Unix socket to the
networkless renderer. Each invocation runs the versioned Blood CLI with
scripts disabled. The renderer has no browser profiles, host credentials or
Docker socket. Treat all returned Markdown as untrusted page evidence.
The pilot uses an offline, empty Chromium context for dynamic documents,
unavailable rendering or insufficient content. The host fulfills document,
same-origin script and stylesheet GETs only. External resources and API
requests are blocked. Complex sites should stay off the pilot list.
A fallback may read a public document twice. HTTP errors, TLS validation
failures and nonpublic addresses stop the batch.

## Staging and rollback

Use the same private environment file as the running host. Validate the
configuration before starting services. Recreating the agent interrupts
active tasks, so wait for the host to be idle.

```sh
docker compose --env-file "$HOST_ENV" -f browser-host/docker-compose.cloud.yml \
  -f browser-host/docker-compose.blood.yml --profile cloud config -q
docker compose --env-file "$HOST_ENV" -f browser-host/docker-compose.cloud.yml \
  -f browser-host/docker-compose.blood.yml --profile cloud up -d --build blood agent
```

Ask Kyrex to read a listed page. Compare the cited source and key facts
with a normal Chromium read. Inspect the agent's engine, outcome and
elapsed_ms logs. These events omit page content and URLs. Renderer times
include initial retrieval. Chromium fallback time is additional.
To disable, clear the list and recreate the agent with the original Compose
file. Stop the blood service using the overlay. Keep the profiles volume.

## Validation

The Check isolated public browser reads workflow runs the policy tests,
validates Compose, verifies the release archive against the pinned digest and upstream
SHA256SUMS, and compares offline fixtures on one runner. It measures five
samples per fixture, including process and IPC costs for Blood and using
a warm Chromium page. Markdown and visible text are different outputs.
This is a compatibility and extraction check, not an end-to-end speed claim.
Use representative public pages to compare latency, completeness, citations
and fallback frequency before expanding the list.
