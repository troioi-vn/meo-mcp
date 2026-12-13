# OAuth and the Meo consent bridge

## Two credential layers

The gateway separates the credential presented by an MCP client from the
credential used to call Meo:

- **MCP credentials** are opaque access and refresh tokens issued by
  `meo-mcp`. Clients never receive the upstream Sanctum token.
- **Delegated credential** is a narrowly scoped Sanctum personal access token
  issued by Meo after consent. The gateway encrypts it at rest and uses it only
  for upstream Meo requests or revocation.

This separation lets the gateway enforce MCP audience, scope, expiry, rotation,
and revocation without making Meo understand each MCP client's token format.

## Discovery and endpoints

Given an MCP resource of `{PUBLIC_BASE_URL}/mcp`, clients discover OAuth from:

| Endpoint | Purpose |
|----------|---------|
| `/.well-known/oauth-protected-resource/mcp` | Resource identifier, authorization server, and supported scopes |
| `/.well-known/oauth-authorization-server` | Issuer, authorization/token/registration/revocation endpoints, PKCE methods, and scopes |
| `/register` | Dynamic registration for public OAuth clients |
| `/authorize` | Authorization request and redirect into Meo consent |
| `/token` | Authorization-code and refresh-token exchange |
| `/revoke` | Local grant/token revocation with best-effort upstream revocation |
| `/oauth/meo/callback` | Server-side return from Meo's one-time exchange bridge |

An unauthenticated MCP request returns `401` with a `WWW-Authenticate` header
whose `resource_metadata` parameter points to the path-scoped protected-resource
document. The exception is anonymous discovery, on by default: with no
`Authorization` header, a well-formed `ping` or catalog request reaches the SDK,
which answers `200` (`202` for `notifications/initialized`). The handshakes,
`initialize` and `server/discover`, always get the challenge, because that
refusal is what makes a client start OAuth. A `200` can still carry a JSON-RPC
error, such as `-32602` for a `2026-07-28` `tools/list` with an empty `_meta`;
check the body for `error` before treating discovery as successful. A request that fails the encoding or JSON-RPC
envelope checks in [security.md](security.md#anonymous-discovery), such as a
`tools/list` without an `id`, still gets the `401` challenge. With `ANONYMOUS_DISCOVERY_ENABLED=false`, those
requests get the `401` challenge too.

The challenge advertises the full `scopes_supported` catalog so clients that
mirror the `WWW-Authenticate` `scope` parameter into `/authorize` (notably
Cursor) can obtain a complete grant in one consent. DCR also defaults an omitted
registration scope to that same catalog, because authorize rejects scopes the
client was not registered with. Clients that pass an explicit non-empty scope
subset at registration or authorize keep that subset; `/authorize` never invents
scopes beyond the request.

### Client ID Metadata Documents: deliberately deferred

Revision 2026-07-28 deprecates Dynamic Client Registration in favour of Client
ID Metadata Documents, where the `client_id` is an HTTPS URL the authorization
server fetches to learn the client's metadata. This gateway has not adopted
CIMD, and that is a decision rather than an oversight.

DCR still works, no client has dropped it, and CIMD is independent of every
other part of the 2026-07-28 adoption: it touches registration only, and
nothing in the transport, tool, or scope surface depends on it. Adopting it
means a metadata cache with its own TTL and staleness policy, RFC 9207 `iss` on
authorization responses, `client_id_metadata_document_supported` in our own
authorization-server metadata, and a nullable client origin threaded through
Meo's consent screen, since a DCR client has no document to have an origin
from. That is real work with no user waiting on it.

Revisit when a real client fails to register, or when a spec revision removes
DCR outright rather than deprecating it.

## Authorization-code flow

```text
client          meo-mcp                         Meo
  │ discover + dynamic registration              │
  │───────────────▶│                              │
  │ /authorize: resource, scope, state, S256 PKCE │
  │───────────────▶│                              │
  │                │ signed, expiring request ref │
  │                ├──────── /mcp-connect ───────▶│
  │                │             user approves/denies
  │                │◀──── callback + one-time exchange code
  │                ├──── authenticated exchange ─▶│
  │                │◀──── user id + Sanctum PAT ──┤
  │◀── exact registered redirect + OAuth code ────│
  │ /token: code, verifier, exact resource         │
  │───────────────▶│                              │
  │◀──── opaque access token + rotating refresh ──│
```

Detailed behavior:

1. Dynamic registration accepts only public clients using
   `token_endpoint_auth_method=none`. At least one redirect URI is required;
   client secrets are rejected and never persisted.
2. The authorization request must use the exact MCP resource audience, the
   non-empty, duplicate-free subset of current scopes, and an S256 PKCE challenge. Redirect matching is
   exact against registered metadata.
3. The gateway persists a ten-minute authorization request and redirects the
   browser to Meo's `/mcp-connect` page with an HMAC-signed, expiring reference.
4. Meo displays the client name and requested scopes. Any verified, non-banned
   signed-in account may approve. Denial is single-use too.
5. Approval creates a Sanctum token with only the abilities mapped from those
   scopes and a five-minute, single-use exchange code. The exchange endpoints
   are server-to-server and authenticated with the configured connector key.
6. The gateway exchanges the code, encrypts the delegated token, creates a
   grant, and sends a five-minute OAuth authorization code to the client's exact
   redirect URI.
7. `/token` verifies the authorization-code exchange's PKCE verifier, client,
   redirect, scope, and exact `resource` parameter before issuing opaque MCP
   credentials. Refresh requests may omit `resource` and retain the refresh
   token's already-bound MCP audience; if they supply it, it must be exact.

## Client-credentials flow for headless agents

An agent with no browser (a server, a scheduled job, an agent host such as
OpenClaw) cannot complete the consent redirect. For those, the gateway
implements the official ext-auth extension
`io.modelcontextprotocol/oauth-client-credentials` with client secrets.

The credential is a Meo **agent client**: the user creates it on Meo's
Developer page, chooses its scopes and an optional expiry, and is shown a
`meo_ac_...` client id and a `meo_agent_...` secret once. Meo stores only the
secret's SHA-256 digest. The gateway never stores the secret: it forwards it
to Meo for the exchange and drops it. It does keep the client id on the grant
and the access token it issues, as it does for every OAuth client, so logs and
revocation can name the agent.

```text
agent                          meo-mcp                        Meo
  │ POST /token                    │                             │
  │ grant_type=client_credentials  │                             │
  │ resource, [scope], client auth │                             │
  │───────────────────────────────▶│ POST /api/mcp-auth/agent-token (connector key)
  │                                ├────────────────────────────▶│ check secret, account,
  │                                │                             │ expiry, scope subset
  │                                │◀── user id, scopes, Sanctum token (≤ 1 hour)
  │◀── opaque access token, no refresh token ──────────────────────│
```

1. Client authentication is `client_secret_basic` or `client_secret_post`,
   never both. `resource` must name this MCP endpoint, as for every grant.
2. An omitted `scope` means every scope the agent client holds; a requested
   scope outside that set is `invalid_scope`. Retired scopes
   (`RETIRED_SCOPES` in `oauth.py`) are left out of the grant. A client holding
   only retired scopes gets `invalid_scope`; create a new agent client with a
   supported scope.
3. Meo mints a fresh Sanctum token that expires within an hour, and never
   after the agent client itself. The gateway stores it encrypted on a grant
   that expires with it and issues an access token that cannot outlive it.
4. No refresh token is issued: the agent repeats the exchange when its token
   expires. Every refusal from Meo is `invalid_client` (or `invalid_scope`), so
   the response does not say which part of the credential was wrong.
5. Revoking the agent client in Meo deletes every token minted for it, so the
   agent's next tool call fails at once even if its access token is unexpired.

Exchanges succeed only when both flags are on: `AGENT_CLIENTS_ENABLED=true`
here and `MCP_AGENT_CLIENTS_ENABLED=true` in Meo. Discovery follows the
gateway flag alone: with it on, `client_credentials` appears in
`grant_types_supported` and the extension under `capabilities.extensions` in
an authenticated `server/discover`, whatever Meo says. If only the gateway flag is on, every
exchange gets `invalid_client`, so turn Meo's flag on first and the
gateway's second. Repeated `client_id`, `client_secret` or `scope` parameters
are `invalid_request`.

`private_key_jwt` assertions are not supported yet. Add them when an agent
needs a credential that never leaves its host.

## Current scope mapping

| MCP scope | Consent meaning | Delegated Sanctum ability | Used by |
|-----------|-----------------|----------------------------|---------|
| `pets:read` | View the user's pet profiles and public pet-type reference data | `pets:read` (legacy PAT: `read`) | Pet list/find/detail, pet types, overview |
| `health:read` | View weight, vaccination, and medical history for accessible pets | `health:read` (legacy PAT: `read`) | Health list/detail tools, overview |
| `habits:read` | View habit configuration, entries, and summaries | `habits:read` (legacy PAT: `read`) | Habit list/detail/day/heatmap tools |
| `microchips:read` | View pet microchip identity records | `microchips:read` (legacy PAT: `read`) | Microchip list/detail tools |
| `sharing:read` | View pet collaborators, eligible suggestions, and invitations | `sharing:read` (legacy PAT: `read`) | Pet-sharing, suggestion, invitation list/preview tools |
| `placement:read` | View open placement opportunities and role-shaped request/response state | `placement:read` (legacy PAT: `read`) | Placement opportunity, detail, viewer-context, and owner response tools |
| `placement:write` | Create and manage placement requests, responses, transfers, and finalization | `placement:write` (legacy PAT: `create`/`update`/`delete`) | Guarded placement lifecycle tools |
| `helpers:read` | Browse public helpers and view helper profiles available to the caller | `helpers:read` (legacy PAT: `read`) | Public/private helper reads and location options |
| `helpers:write` | Create and manage the caller's helper profiles and photos | `helpers:write` (legacy PAT: `create`/`update`/`delete`) | Guarded helper lifecycle and photo tools |
| `messages:read` | View the caller's chats, message bodies, and unread count without creating read receipts | `messages:read` (legacy PAT: `read`) | Chat, message, and unread-count tools |
| `messages:write` | Open placement chats, send/remove messages, mark read, and leave chats | `messages:write` (legacy PAT: `create`/`update`/`delete`) | Guarded direct messaging tools |
| `pets:write` | Create and edit manageable pet profiles | `pet:write` (legacy PAT: `create`/`update`) | Pet create/update, paired with `pets:read` |
| `health:write` | Add and edit manageable weight, vaccination, and medical records | `health:write` (legacy PAT: `create`/`update`) | Health create/update, paired with `health:read` |
| `habits:write` | Create and manage habits and daily entries | `habits:write` (legacy PAT: `create`/`update`/`delete`) | Habit writes, paired with `habits:read` |
| `microchips:write` | Add, correct, and remove microchip records | `microchips:write` (legacy PAT: `create`/`update`/`delete`) | Microchip writes, paired with `microchips:read` |
| `sharing:write` | Manage pet collaborators and invitation lifecycle | `sharing:write` (legacy PAT: `create`/`update`/`delete`) | Pet-sharing writes, paired with `sharing:read` |

Pet-photo reads and writes use `pets:read` and `pets:write`; photos are part of
the pet profile domain and do not introduce a broader media scope.

The complete tool-level mapping is in [tools.md](tools.md). Adding a scope
requires coordinated gateway OAuth metadata, tool enforcement, Meo consent
copy, and Sanctum abilities. Clients request a non-empty subset without
duplicates; each tool enforces its own scope requirement. A scope must not be
advertised before a tool needs it.

## Lifetimes and persistence

| Item | Lifetime | Storage behavior |
|------|----------|------------------|
| Consent/authorization request | 10 minutes | Database record; consumed once |
| Meo exchange code | 5 minutes | One-time upstream cache entry; only its SHA-256 digest is the lookup key |
| MCP authorization code | 5 minutes | Only a SHA-256 digest is stored; consumed once |
| MCP access token | 1 hour | Only a SHA-256 digest is stored |
| Grant and refresh capability | At most 90 days | Grant expiry caps every rotated refresh token |
| Delegated Sanctum token | Grant lifetime or earlier revocation | AES-256-GCM ciphertext at rest |
| Agent-client grant and its Sanctum token | At most 1 hour, never past the agent client's expiry | Same ciphertext storage; no refresh token |

Refresh tokens rotate on every successful use. Reusing a consumed refresh token
is treated as replay: the entire refresh family, all access tokens for the grant,
and the grant itself are revoked locally before the gateway attempts upstream
Sanctum revocation. Explicitly revoking either an access or refresh token also
revokes the whole grant. Upstream revocation is best-effort; local revocation
does not depend on Meo being reachable.

Retired scopes are dropped whenever a code or refresh token is exchanged, so an
older grant keeps its remaining scopes. If none remain, the exchange returns
`invalid_grant` and the user must authorize again.

## Failure and reconnect behavior

Expired, consumed, audience-mismatched, or scope-escalating credentials fail
without revealing stored values. If Meo rejects the delegated token, clients
receive a structured tool error instructing them to reconnect rather than the
upstream response body. See [errors.md](errors.md) for stable machine-readable
contracts.
