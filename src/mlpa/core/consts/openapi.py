from typing import Any, cast

from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi

from mlpa.core.classes import AssertionAuth, AttestationAuth
from mlpa.core.config import env

SEARCH_SERVICE_TYPES = ("search", "search-dev", "agent-search")
SEARCH_SERVICE_TYPES_SET = set(SEARCH_SERVICE_TYPES)

GUEST_DESCRIPTION = """
Guest tokens for Smart Window users without an account.

**Flow**

1. `GET /verify/v1/guest` with `Accept: application/json` returns
   `{"access_token": "...", "token_type": "Bearer"}`. If Fastly answers with a
   challenge instead, open the same URL in a browser tab and read the token
   from the `/verify/v1/guest/success#access_token=...` redirect.
2. Send the token as `Authorization: Bearer <token>` to `/v1/chat/completions`
   or `/v1/search`, with the usual `service-type`. MLPA maps it to the guest
   pool (`ai` → `ai-guest`) with its own budget. Guests can use `ai`,
   `memories`, `convo-starters`, `search`, `agent` and `agent-search`.
3. When the token expires, chat answers 401 `{"error": 17}`. Call
   `POST /verify/v1/guest/refresh` with the expired token as
   `Authorization: Bearer <token>`, store the new token and retry the request
   once. Refresh is a plain JSON call with no Fastly challenge or browser tab.
   It keeps the guest id (`sub`), so the guest keeps its budget and cap slot.
4. Refresh answers 401 `{"error": 16}` when the token is too old (see
   lifetimes below). Go back to step 1, this gives a new guest id with a new
   budget.

**Lifetimes** (defaults, each env sets its own in infra)

| Setting | Default | Meaning |
|---|---|---|
| `MLPA_GUEST_TOKEN_TTL_SECONDS` | 3600 (60 min) | Token valid for chat until `exp`. |
| `MLPA_GUEST_REFRESH_IDLE_SECONDS` | 63072000 (2 years) | How long a token can stay expired and still be refreshed. Each refresh restarts the clock, so an active guest never has to re-issue. |

Read `exp` from the JWT to refresh ahead of time, or just refresh on 401.
Don't hardcode the TTL, it differs per env.

**Client logic**

Numeric codes are in the top level `error` (`{"error": 17}`). Check them
first, the string messages are for humans and can change. "chat" below means both `/v1/chat/completions`
and `/v1/search`.

| Code | Status | Where | Meaning | Client action |
|---|---|---|---|---|
| 12 | 403 | chat, refresh | Guest cap is full and this guest has no slot. | Sign in with FxA. |
| 15 | 401 / 404 | chat, refresh (401), issue (404) | Guest access is off (kill switch). | Stop guest calls, sign in with FxA. Don't refresh or re-issue. |
| 17 | 401 | chat | Token expired. | Refresh (step 3) and retry once. |
| 16 | 401 | refresh | Token older than the idle timeout. | Issue a new token (step 1). |
| 14 | 400 | chat | This `service-type` isn't available for guests. | Don't call it as a guest. |
| 1 | 429 | chat | This guest's own budget is used up. | Wait `Retry-After`, or sign in. |
| 11 | 429 | chat | Shared budget for all guests is used up. | Wait `Retry-After`, or sign in. |
| 2 | 429 | chat | Rate limit (RPM/TPM). | Wait `Retry-After` (60s). |

Other errors without a numeric code:

| Status | Body | Where | Client action |
|---|---|---|---|
| 401 | `{"detail": "Invalid guest token"}` | chat | Bad signature or not a guest token. Issue a new token. |
| 401 | `{"detail": "Invalid guest token"}` | refresh | Not a guest token or bad signature. Issue a new token. |
| 503 | `{"error": "Guest access is not configured."}` | chat | Server config issue, not a client bug. Retry later. |
| 500 | | refresh | Server or DB problem. Retry later, keep the current token. |

With `"stream": true` the budget and rate limit errors arrive inside the
stream as `data: {"error": N}` instead of an HTTP status.

Guest cap slots are freed by infra cleanup after a token TTL without activity.
Refresh keeps the slot active, or claims a new one if it was freed (403 with
`{"error": 12}` if the cap is full by then).
"""

APP_DESCRIPTION = """
Authenticates and proxies LLM requests through LiteLLM to enact budgets and
per-user management.

## Error codes

Errors with a known cause carry a numeric code in the top level `error`
(`{"error": 1}`), the same for MLPA, Fastly and the request size check. Check
the code first, the string messages are for humans and can change. With `"stream": true`, errors that
happen after the stream started arrive inside it as `data: {"error": N}`.

| Code | Status | Source | Meaning | Client action |
|---|---|---|---|---|
| 1 | 429 | MLPA | User's own budget is used up. | Wait `Retry-After` (until the budget resets). |
| 2 | 429 | MLPA | User's rate limit (RPM/TPM). | Wait `Retry-After` (60s). |
| 3 | 413 | MLPA | Request body or context window too large. | Send a smaller request. |
| 4 | 403 | MLPA | Signed-in user cap is full, new user rejected. | Don't retry. |
| 5 | 429 | MLPA | Upstream model provider rate limit. | Wait `Retry-After` (60s). |
| 6 | 429 | Fastly | WAF rate limit at the edge. | Back off and retry later. |
| 7 | 406 | Fastly | Reserved for a Fastly block. | Don't retry. |
| 8 | 400 | MLPA | Unknown model name. | Fix the `model`. |
| 9 | 400 | MLPA | Malformed request body. | Fix the request. |
| 10 | 500 | MLPA | Global budget used up. | Wait `Retry-After` (300s). |
| 11 | 429 | MLPA | Shared budget for all guests is used up. | Wait `Retry-After`, or sign in with FxA. |
| 12 | 403 | MLPA | Guest cap is full and this guest has no slot. | Sign in with FxA. |
| 13 | 429 | MLPA | Traffic contract exceeded. | Wait `Retry-After` (next window). |
| 14 | 400 | MLPA | This `service-type` isn't available for this auth method. | Use another service type or auth method. |
| 15 | 401 / 404 | MLPA | Guest access is off (kill switch). | Stop guest calls, sign in with FxA. |
| 16 | 401 | MLPA | Guest token too old to refresh. | Get a new token with `GET /verify/v1/guest`. |
| 17 | 401 | MLPA | FxA or guest token expired. Only expiry, a bad token keeps its string error. | Refresh the token and retry once. Guests use `POST /verify/v1/guest/refresh`. |

See the Guest section for the full guest flow.
"""

MOCK_DESCRIPTION = """
Mock endpoints for client tests and load tests. They never call a real AI
model. `POST /mock/chat/completions` runs real auth and user lookup,
waits `MOCK_TTFT_MS` (default 200 ms), then answers with a fixed `"mock"`
completion. Streamed chunks come every `MOCK_STREAMING_CHUNK_LATENCY_MS`
(default 50 ms).

## Mock errors

Trigger any MLPA error on demand to test client error handling, without
waiting for a real budget limit or outage. Send the `x-mlpa-mock-error` header
to a mock route and get the same status, body and headers as the real
endpoint.

| Real endpoint | Mock endpoint |
|---|---|
| `POST /v1/chat/completions` | `POST /mock/chat/completions` |
| `GET /verify/v1/guest` | `GET /mock/verify/v1/guest` |
| `POST /verify/v1/guest/refresh` | `POST /mock/verify/v1/guest/refresh` |

Without an error the guest mock routes answer
`{"access_token": "mock-guest-token", "token_type": "Bearer"}`. It's a fake
token, it doesn't touch the guest cap or metrics and chat rejects it. For
scenarios that need a token, get a real one as shown below.

Mock errors work only with `MLPA_MOCK_ERRORS_ENABLED=true` (dev and stage).
It's off by default and in prod. With the flag off MLPA ignores both headers
and the mock routes answer normally.

### Request headers

| Header | Value | Default |
|---|---|---|
| `x-mlpa-mock-error` | a scenario from the tables below | none |
| `x-mlpa-mock-error-after-chunks` | integer, `0` to `2` | `0` |

All other headers (`authorization`, `service-type`, `purpose`, ...) work the
same as on the real endpoint.

### Which scenarios need a token

| Scenarios | Token needed? | What to send |
|---|---|---|
| `4`, `12`, `13`, `14`, `15`, `15-issue`, `16`, `17`, `blocked` | No | Only the `x-mlpa-mock-error` header |
| `1`, `2`, `3`, `5`, `8`, `9`, `10`, `11`, `upstream-<status>`, `html-502`, `hang` | Yes | A full chat request: `authorization`, `service-type`, `content-type: application/json` and a JSON body, plus `x-mlpa-mock-error` |

The first group are errors about the user or the token (expired, capped,
blocked). Real MLPA sends them before it even looks at the message, so the
mock skips the login check too.

The second group are errors that happen while the AI answer is made (budget
used up, rate limit, model down). Real MLPA only gets there after the login
check passed, so the mock checks the login first. Without a valid token,
`service-type` and body you get `422` with `"Field required"` (or `401` for a
bad token) instead of the error you asked for.

**Getting a token without a Firefox account:** call the real guest endpoint
and send the token with `service-type: ai`.

```bash
TOKEN=$(curl -s -H "accept: application/json" "$MLPA/verify/v1/guest" | jq -r .access_token)
```

A Firefox account token works too, same as for the real endpoint.

### How errors arrive: stream vs non-stream

Errors from the first group always come as a normal HTTP status with a JSON
body, also with `"stream": true`.

Errors from the second group depend on `"stream"` in the body:

* `"stream": false`: the HTTP status with a JSON body.
* `"stream": true`: HTTP 200 with `content-type: text/event-stream`, then one
  SSE event with the error. The stream ends there, without `data: [DONE]`.
  This is how the real endpoint behaves, the status is already 200 when the
  answer starts.

Stream with `x-mlpa-mock-error: 1` and `x-mlpa-mock-error-after-chunks: 1`:

```
HTTP/1.1 200 OK
content-type: text/event-stream

data: {"choices":[{"delta":{"content":"mock token 1"}}]}

data: {"error": 1}
```

Read the numeric `error` first. String messages are for humans and can change.
What clients should do for each code is in the error code table at the top.

### Scenarios during the AI answer (token needed)

Only on `POST /mock/chat/completions`. Status and `Retry-After` are for
`"stream": false`. With `"stream": true` it's 200 and `data: {"error": N}`
with no `Retry-After`.

| Scenario | Status | Body | `Retry-After` | Real cause |
|---|---|---|---|---|
| `1` | 429 | `{"error": 1}` | seconds until 00:20 in `LITELLM_TIMEZONE`, same math as prod | The user's budget is used up. |
| `2` | 429 | `{"error": 2}` | `60` | User rate limit (RPM/TPM). |
| `3` | 413 | `{"error": 3}` | none | Request or context window too large. |
| `5` | 429 | `{"error": 5}` | `60` | The AI model provider (e.g. Google) rate limits us. |
| `8` | 400 | `{"error": 8}` | none | Invalid model name. |
| `9` | 400 | `{"error": 9}` | none | Invalid request body. |
| `10` | 500 | `{"error": 10}` | `300` | Global budget for all users used up. |
| `11` | 429 | `{"error": 11}` | `3600` | Shared budget for all guests used up. |

### Scenarios about the user or token (no token needed)

Work on all three mock routes.

| Scenario | Status | Body | `Retry-After` | Real cause | Where prod sends it |
|---|---|---|---|---|---|
| `4` | 403 | `{"error": 4}` | none | Signup cap reached, new user rejected. | chat |
| `12` | 403 | `{"error": 12}` | none | Guest cap full and this guest has no slot. | chat, refresh |
| `13` | 429 | `{"error": 13}` | `60` (prod: seconds until the next window) | Traffic contract exceeded. | chat |
| `14` | 400 | `{"error": 14}` | none | `service-type` not allowed for this auth method (e.g. guests). | chat |
| `15` | 401 | `{"error": 15}` | none | Guest kill switch off. | chat, refresh |
| `15-issue` | 404 | `{"error": 15}` | none | Same kill switch, as `GET /verify/v1/guest` answers it. | guest issue |
| `16` | 401 | `{"error": 16}` | none | Guest token too old to refresh. | refresh |
| `17` | 401 | `{"error": 17}` | none | FxA or guest token expired. | chat |
| `blocked` | 403 | `{"error": "User is blocked."}` | none | User blocked by an admin. | chat |

The mock doesn't check the route, so `17` also works on guest issue. Use the
"Where prod sends it" column to test what clients really get.

### Network and server failure scenarios (token needed)

Only on `POST /mock/chat/completions`.

| Scenario | Response | Real cause |
|---|---|---|
| `upstream-<status>` (e.g. `upstream-502`, `upstream-503`) | Non-stream: that status with `{"error": "Upstream service returned an error"}`. Stream: 200, then `data: {"code": <status>, "error": "Upstream service returned an error"}`. Note the key is `code`, not `error`. | A server behind MLPA or the AI model failed and MLPA has no error code for it. With `after-chunks` it looks like the answer breaks in the middle. |
| `html-502` | 502 with `content-type: text/html` and `<html><body><h1>502 Bad Gateway</h1></body></html>`, also with `"stream": true`. | Load balancer or gateway in front of MLPA fails. The body isn't JSON. |
| `hang` | Waits `MOCK_HANG_SECONDS` (default 120, set per env), then answers normally. | The AI model is very slow or stuck. |

Codes 6 and 7 come from Fastly at the edge, MLPA never sends them, so there's
no mock for them.

### Unknown scenarios

`POST /mock/chat/completions` answers 400 with
`{"error": "Unknown mock scenario, use one of: [...]"}` and the full list.
The guest mock routes ignore unknown scenarios and the token-needed scenarios,
and answer the fake token.

### Examples

```bash
MLPA=https://<mlpa-host>
TOKEN=$(curl -s -H "accept: application/json" "$MLPA/verify/v1/guest" | jq -r .access_token)
BODY='{"model": "mock", "messages": [{"role": "user", "content": "hi"}]}'

# Budget used up, non-stream: 429, {"error": 1}, Retry-After
curl -i -X POST "$MLPA/mock/chat/completions" \\
  -H "authorization: Bearer $TOKEN" -H "service-type: ai" \\
  -H "content-type: application/json" \\
  -H "x-mlpa-mock-error: 1" -d "$BODY"

# Rate limit after 2 streamed chunks: 200, 2 chunks, data: {"error": 2}
curl -N -X POST "$MLPA/mock/chat/completions" \\
  -H "authorization: Bearer $TOKEN" -H "service-type: ai" \\
  -H "content-type: application/json" \\
  -H "x-mlpa-mock-error: 2" -H "x-mlpa-mock-error-after-chunks: 2" \\
  -d '{"model": "mock", "stream": true, "messages": [{"role": "user", "content": "hi"}]}'

# Global budget used up: 500, {"error": 10}, Retry-After: 300
curl -i -X POST "$MLPA/mock/chat/completions" \\
  -H "authorization: Bearer $TOKEN" -H "service-type: ai" \\
  -H "content-type: application/json" \\
  -H "x-mlpa-mock-error: 10" -d "$BODY"

# Token expired, no token needed: 401, {"error": 17}
curl -i -X POST "$MLPA/mock/chat/completions" -H "x-mlpa-mock-error: 17"

# Guest refresh, token too old: 401, {"error": 16}
curl -i -X POST "$MLPA/mock/verify/v1/guest/refresh" -H "x-mlpa-mock-error: 16"

# Guest issue with guests off: 404, {"error": 15}
curl -i "$MLPA/mock/verify/v1/guest" -H "x-mlpa-mock-error: 15-issue"
```
"""

TAGS_METADATA = [
    {"name": "Health", "description": "Health check endpoints."},
    {"name": "Metrics", "description": "Prometheus metrics endpoints."},
    {
        "name": "App Attest",
        "description": "iOS App Attest verification flow: (1) GET /verify/challenge to obtain a challenge, "
        "(2) POST /verify/attest with a JWT containing the attestation object. "
        "Use the attested key for subsequent requests to /v1/chat/completions with use-app-attest header.",
    },
    {
        "name": "Play Integrity",
        "description": "Endpoints for verifying Play Integrity payloads.",
    },
    {
        "name": "Guest",
        "description": GUEST_DESCRIPTION,
    },
    {"name": "LiteLLM", "description": "Endpoints for interacting with LiteLLM."},
    {"name": "Mock", "description": MOCK_DESCRIPTION},
    {
        "name": "User Management",
        "description": "Endpoints for managing user blocking status and budgets.",
    },
    {
        "name": "Privacy Filter",
        "description": "Endpoints for interacting with the Privacy Filter.",
    },
]

CHAT_COMPLETION_DESCRIPTION = """
Authorize first using App Attest, Play Integrity, FxA, or dev tier.

**Headers:**

- **Authorization** (required): Bearer token — FxA OAuth token, Play Integrity MLPA token, App Attest JWT, or guest token (see the Guest section).
- **service-type** (required): One of the keys in env.user_feature_budget — used for tracking and budget.
- **purpose** (required for ai/ai-dev/mochi-dev/memories/memories-dev/agent-dev): One of `chat`, `title-generation`, `convo-starters-sidebar` for AI; `memory-generation` for memories; omit for s2s. For `agent-dev`, use `monitor` or `research`.
- **x-dev-authorization** (required for ai-dev/memories-dev/mochi-dev/agent-dev): Experimentation token; also requires FxA in Authorization. Dev service types return 401 without it.
- **use-app-attest**: Set to `true` for iOS App Attest.
- **use-play-integrity**: Set to `true` for Android Play Integrity.
"""


SEARCH_DESCRIPTION = """
Web search proxied to Exa via LiteLLM. Authorize the same way as /v1/chat/completions.

**Headers:**

- **Authorization** (required): Bearer token — FxA OAuth token, Play Integrity MLPA token, App Attest JWT, or guest token (see the Guest section).
- **service-type**: `search` by default; use `search-dev` for experiments. Search has its own budget pool and no `purpose` header.
- **x-dev-authorization** (required for search-dev): Experimentation token; also requires FxA in Authorization.

**Required body fields:** `query` (string) and `max_results` (integer, 1-10).

**Optional Exa filters:**

- **includeDomains** (array of strings): Restrict results to the specified domains.
- **excludeDomains** (array of strings): Exclude results from the specified domains.
- **startPublishedDate** (string): Return results published after this ISO 8601 timestamp.
- **category** (string): Focus the search on a category, such as `news`.

Send filters at the top level of the JSON body. Omitted or null filters are not sent to Exa.

**Example:**

```json
{
  "query": "Firefox browser news",
  "max_results": 5,
  "includeDomains": ["mozilla.org"],
  "excludeDomains": ["example.org"],
  "startPublishedDate": "2026-01-01T00:00:00Z",
  "category": "news"
}
```
"""

# Success (200) response docs for the proxied LiteLLM endpoints. The chat endpoint
# returns either a JSON chat completion or an SSE stream depending on `stream`.
CHAT_COMPLETION_SUCCESS_RESPONSE: dict[int | str, dict[str, Any]] = {
    200: {
        "description": (
            "OpenAI-compatible chat completion. Returns a JSON completion object, or "
            "a `text/event-stream` of SSE chunks when `stream` is `true`."
        ),
        "content": {
            "application/json": {},
            "text/event-stream": {},
        },
    }
}

SEARCH_SUCCESS_RESPONSE: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Search results returned from the Exa search backend.",
        "content": {"application/json": {}},
    }
}


def customize_openapi(app: FastAPI, tags_metadata: list[dict]) -> None:
    """Add AttestationAuth and AssertionAuth schemas to OpenAPI docs."""

    def _openapi() -> dict[str, Any]:
        if app.openapi_schema:
            return app.openapi_schema
        openapi_schema = get_openapi(
            title=app.title,
            version=app.version,
            description=app.description,
            routes=app.routes,
            tags=tags_metadata,
        )
        schemas = openapi_schema.setdefault("components", {}).setdefault("schemas", {})
        attest_schema = AttestationAuth.model_json_schema()
        attest_schema["description"] = "JWT payload for POST /verify/attest"
        schemas["AttestationAuth"] = attest_schema
        assert_schema = AssertionAuth.model_json_schema()
        assert_schema["description"] = (
            "JWT payload for POST /v1/chat/completions with use-app-attest"
        )
        schemas["AssertionAuth"] = assert_schema

        paths = openapi_schema.setdefault("paths", {})
        post_chat = paths.get("/v1/chat/completions", {}).get("post", {})
        post_search = paths.get("/v1/search", {}).get("post", {})
        if post_chat:
            params = post_chat.setdefault("parameters", [])
            chat_service_types = [
                st
                for st in env.client_service_types
                if st not in SEARCH_SERVICE_TYPES_SET
            ]
            purpose_required = (
                [
                    st
                    for st in env.client_service_types
                    if env.service_type_requires_purpose(st) and "search" not in st
                ]
                if env.MLPA_REQUIRE_PURPOSE_HEADER
                else []
            )
            param_descriptions = {
                "service-type": "Service type for tracking and budget. Use ai-dev, memories-dev, mochi-dev, or agent-dev for experiments (higher limits).",
                "purpose": (
                    "Purpose for Prometheus and product tracking. "
                    + (
                        "Required for " + f"{', '.join(purpose_required)}. "
                        if purpose_required
                        else "Optional (validated if provided). "
                    )
                    + "AI: chat, title-generation, convo-starters-sidebar. "
                    + "Agent-dev: monitor or research. "
                    + "Memories: memory-generation. Omit or leave empty for s2s, s2s-android."
                ),
                "x-dev-authorization": "Required for ai-dev/memories-dev/mochi-dev/agent-dev. Experimentation token; also requires Authorization (FxA). Without it, dev service types return 401.",
                "authorization": "Bearer token: FxA OAuth, Play Integrity MLPA token, or App Attest JWT.",
                "use-app-attest": "Optional. Set to true for iOS App Attest; Authorization must contain AssertionAuth JWT.",
                "use-qa-certificates": "Optional. For App Attest QA/sandbox testing.",
                "use-play-integrity": "Optional. Set to true for Android Play Integrity; Authorization contains MLPA token from /verify/play.",
            }
            for p in params:
                name = p.get("name")
                if name in param_descriptions:
                    p["description"] = param_descriptions[name]
                if name == "service-type":
                    p["schema"] = {
                        "type": "string",
                        "enum": chat_service_types,
                        "title": "Service-Type",
                    }

        if post_search:
            params = post_search.setdefault("parameters", [])
            for p in params:
                if p.get("name") == "service-type":
                    p["description"] = (
                        "Service type for search requests. Use search-dev for "
                        "experiments; it requires x-dev-authorization."
                    )
                    p["schema"] = {
                        "type": "string",
                        "enum": list(SEARCH_SERVICE_TYPES),
                        "default": "search",
                        "title": "Service-Type",
                    }
                elif p.get("name") == "x-dev-authorization":
                    p["description"] = (
                        "Required when service-type is search-dev. Experimentation "
                        "token; also requires Authorization (FxA)."
                    )

        app.openapi_schema = openapi_schema
        return app.openapi_schema

    app.openapi = cast(Any, _openapi)
