from __future__ import annotations

import base64
import json
import logging
import time
import uuid
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import date, datetime
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version
from typing import Annotated, Literal
from urllib.parse import parse_qs, unquote_plus, urlsplit

import structlog
import uvicorn
from mcp.server import MCPServer
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.routes import build_metadata
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.caching import CacheHint
from mcp.server.extension import Extension
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import (
    BlobResourceContents,
    CallToolResult,
    EmbeddedResource,
    ImageContent,
    TextContent,
)
from pydantic import AnyHttpUrl, BaseModel, Field
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Mount, Route

from .config import Settings, get_settings
from .database import make_session_factory
from .meo_api import UPLOAD_MAX_BYTES, MeoApi, MeoApiError
from .oauth import (
    ALLOWED_SCOPES,
    CLIENT_CREDENTIALS_EXTENSION,
    CLIENT_CREDENTIALS_GRANT,
    DEFAULT_SCOPES,
    ClientCredentialsError,
    DatabaseOAuthProvider,
    exchange_client_credentials,
)
from .security import redact_log_event

logger = structlog.get_logger()
request_id_context: ContextVar[str] = ContextVar("request_id", default="unbound")
# One number for the guard, the SDK transport, and nginx `client_max_body_size`.
MAX_REQUEST_BODY_BYTES = 1_048_576
try:
    # `serverInfo` travels in every result's `_meta` under 2026-07-28, so an
    # empty version would be what clients and logs record for this gateway.
    SERVER_VERSION = package_version("meo-mcp")
except PackageNotFoundError:  # pragma: no cover - only when run from a bare checkout
    SERVER_VERSION = "0.0.0"

LANDING_PAGE = """Meo Mai Moi MCP

Pet management for nerds: a secure OAuth gateway for agents that help people
manage pets, care records, sharing, rehoming, messages, groups, and finances.

Meo Mai Moi remains the product and authorization authority. This service is
its Model Context Protocol (MCP) gateway.

Connect an OAuth-capable MCP client to:
{base_url}/mcp

Start safely:
1. Add the remote Streamable HTTP server and authenticate with Meo OAuth.
2. Discover tools and request only the scopes needed for the task.
3. Begin with a read such as list_pets; read targets before consequential writes.

Do not paste bearer tokens manually. OAuth handles authorization and the
gateway enforces narrow scopes, stable targets, and write verification.

Agent skill:
https://github.com/troioi-vn/meo-mcp-skill

Connect a client:
https://github.com/troioi-vn/meo-mcp/blob/main/docs/clients.md

Tool catalog:
https://github.com/troioi-vn/meo-mcp/blob/main/docs/tools.md

Health:
{base_url}/health
"""


COUNTRY_DESCRIPTION = "Two-letter ISO 3166-1 alpha-2 country code, such as VN or GB."
Country = Annotated[str, Field(description=COUNTRY_DESCRIPTION)]
OptionalCountry = Annotated[str | None, Field(description=COUNTRY_DESCRIPTION)]
MEDICAL_RECORD_TYPE_DESCRIPTION = (
    "Free text, 1-100 characters. Prefer the app's own types: Deworming, Checkup,"
    " Neuter/Spay, Symptom, Surgery, Vet Visit, Test Result, X-Ray, Medication, Treatment."
    " Any other short name is allowed."
)
MedicalRecordType = Annotated[str, Field(description=MEDICAL_RECORD_TYPE_DESCRIPTION)]
OptionalMedicalRecordType = Annotated[
    str | None, Field(description=MEDICAL_RECORD_TYPE_DESCRIPTION)
]
BirthMonthYear = Annotated[
    str | None, Field(description="Month of birth as YYYY-MM, such as 2021-07.")
]


class LitterMemberInput(BaseModel):
    """One pet to create as part of a litter. Meo names an unnamed member."""

    name: str | None = None
    sex: Literal["male", "female", "not_specified"] | None = None
    weight_kg: float | None = Field(default=None, ge=0, le=200)


class HabitEntryInput(BaseModel):
    pet_id: int = Field(ge=1)
    value_int: int | None = None


class HelperContactInput(BaseModel):
    type: Literal[
        "telegram",
        "whatsapp",
        "zalo",
        "facebook",
        "instagram",
        "x_twitter",
        "linkedin",
        "tiktok",
        "wechat",
        "viber",
        "line",
        "website",
        "email",
        "other",
    ]
    value: str = Field(min_length=1, max_length=255)


def mcp_protocol_fields(request: Request) -> dict[str, str | None]:
    """Which MCP generation this caller speaks, for the request log.

    2026-07-28 dropped the `initialize` handshake, so every modern request
    carries its own `Mcp-Protocol-Version` and `Mcp-Method`; an older client
    sends neither until it has handshaken.  Logging both is the only way to
    learn what a real client negotiates: no MCP client exposes the handshake to
    the agent running inside it, and nothing else on the wire records it.
    """
    return {
        "mcp_protocol_version": request.headers.get("mcp-protocol-version"),
        "mcp_method": request.headers.get("mcp-method"),
    }


# What a caller with no Authorization header may ask without an account:
# 2026-07-28 `server/discover`, liveness, and the catalogs. The tool catalog is
# already public in docs/tools.md; prompts and resources are advertised but
# empty. None of these reach a tool handler, a grant, or Meo. Everything else
# keeps the 401 challenge that starts OAuth.
#
# Legacy `initialize` is deliberately absent: clients open the browser for OAuth
# only when their first request is refused, and answering it leaves them
# "Connected" with nothing they can call. `notifications/initialized` stays: it
# is a no-op 202 in stateless mode, and refusing it would only surprise a
# client that handshook before sending its token. Slot4Me uses the same list.
# See docs/security.md for the measurements.
ANONYMOUS_DISCOVERY_METHODS = frozenset(
    {
        "notifications/initialized",
        "server/discover",
        "ping",
        "tools/list",
        "prompts/list",
        "resources/list",
        "resources/templates/list",
    }
)


def _reject_constant(name: str) -> None:
    # json.loads accepts NaN and Infinity, which JSON does not.
    raise ValueError(f"not JSON: {name}")


def anonymous_discovery_method(request: Request, body: bytes) -> str | None:
    """The discovery method this request asks for, if it may skip the bearer check.

    Only a POST with no Authorization header at all qualifies. A request that
    sends any credential, valid or not, is judged by the SDK's bearer check
    exactly as before, so an expired token still gets its 401 and the client
    refreshes instead of carrying on half-authenticated. Batches never qualify.
    """
    if request.method != "POST" or "authorization" in request.headers:
        return None
    try:
        # Decode first: json.loads would also accept UTF-16 and UTF-32 bytes.
        message = json.loads(body.decode("utf-8"), parse_constant=_reject_constant)
    # Deep nesting raises RecursionError; either way the bearer check answers.
    except (ValueError, RecursionError):
        return None
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return None
    method = message.get("method")
    # An object or array here is unhashable; it must reach the 401, not a 500.
    if not isinstance(method, str) or method not in ANONYMOUS_DISCOVERY_METHODS:
        return None
    if not isinstance(message.get("params", {}), dict):
        return None
    # A well-formed envelope only: requests carry a string or integer id,
    # the one notification carries none. Anything else gets the challenge.
    request_id = message.get("id")
    if method.startswith("notifications/"):
        return method if "id" not in message else None
    if isinstance(request_id, bool) or not isinstance(request_id, (str, int)):
        return None
    return method


class GuardMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        request.state.request_id = request.headers.get("X-Request-ID", str(uuid.uuid4()))
        started = time.monotonic()
        context_token = request_id_context.set(request.state.request_id)

        try:
            response = await self._guarded_dispatch(request, call_next)
        except Exception:
            logger.exception(
                "http_request_failed",
                request_id=request.state.request_id,
                method=request.method,
                endpoint=request.url.path,
                latency_ms=round((time.monotonic() - started) * 1000, 2),
                **mcp_protocol_fields(request),
            )
            raise
        else:
            response.headers["X-Request-ID"] = request.state.request_id
            logger.info(
                "http_request",
                request_id=request.state.request_id,
                method=request.method,
                endpoint=request.url.path,
                status=response.status_code,
                latency_ms=round((time.monotonic() - started) * 1000, 2),
                **mcp_protocol_fields(request),
            )
            return response
        finally:
            request_id_context.reset(context_token)

    async def _guarded_dispatch(self, request: Request, call_next):

        def error(code: str, message: str, status_code: int) -> JSONResponse:
            return JSONResponse(
                {
                    "error": {
                        "code": code,
                        "message": message,
                        "request_id": request.state.request_id,
                    }
                },
                status_code=status_code,
                headers={"X-Request-ID": request.state.request_id},
            )

        host = request.headers.get("host", "")
        public_host = request.app.state.settings.public_base_url.host
        hostname = urlsplit(f"//{host}").hostname
        loopback_health = request.url.path == "/health" and hostname in {
            "127.0.0.1",
            "localhost",
            "::1",
        }
        if hostname != public_host and not loopback_health:
            return error("invalid_host", "The request Host is not allowed.", 421)

        if request.method in {"POST", "PUT", "PATCH"}:
            is_upload = request.method == "PUT" and request.url.path == "/uploads"
            limit = UPLOAD_MAX_BYTES if is_upload else MAX_REQUEST_BODY_BYTES
            limit_text = "10 MiB" if is_upload else "1 MiB"
            raw_length = request.headers.get("content-length")
            try:
                declared_length = int(raw_length) if raw_length is not None else None
            except ValueError:
                return error("invalid_content_length", "Content-Length must be an integer.", 400)
            if declared_length is not None and declared_length > limit:
                return error("request_too_large", f"The request body exceeds {limit_text}.", 413)
            body = await request.body()
            if len(body) > limit:
                return error("request_too_large", f"The request body exceeds {limit_text}.", 413)
            if request.url.path == "/token":
                form = parse_qs(body.decode("utf-8", errors="replace"), keep_blank_values=True)
                # RFC 6749 refresh requests do not need to repeat the RFC 8707
                # resource indicator.  The refresh token is already bound to a
                # single grant and this gateway issues tokens for one resource,
                # so an omitted value safely inherits that audience.  Keep the
                # exact match for authorization-code exchanges and for a
                # refresh request that does name an audience.
                refresh_without_resource = (
                    form.get("grant_type") == ["refresh_token"] and "resource" not in form
                )
                if not refresh_without_resource and form.get("resource") != [
                    request.app.state.settings.resource
                ]:
                    return JSONResponse(
                        {
                            "error": "invalid_target",
                            "error_description": "The resource parameter must name this MCP endpoint.",
                        },
                        status_code=400,
                        headers={
                            "Cache-Control": "no-store",
                            "Pragma": "no-cache",
                            "X-Request-ID": request.state.request_id,
                        },
                    )
        origin = request.headers.get("origin")
        allowed = request.app.state.settings.allowed_origins
        if origin and origin not in allowed:
            return error("invalid_origin", "The request Origin is not allowed.", 403)
        response = await call_next(request)
        if request.url.path == "/mcp" and response.status_code == 401:
            challenge = response.headers.get("WWW-Authenticate")
            if challenge and "scope=" not in challenge:
                # Advertise the full catalog. Clients such as Cursor mirror this
                # challenge scope into /authorize; a pets:read-only hint locked
                # those clients to the MVP grant. DCR still defaults an omitted
                # registration scope to pets:read, and /authorize still accepts
                # any non-empty subset of ALLOWED_SCOPES.
                response.headers["WWW-Authenticate"] = (
                    f'{challenge}, scope="{" ".join(ALLOWED_SCOPES)}"'
                )
        return response


class ClientCredentialsExtension(Extension):
    """Advertises the ext-auth client_credentials flow in server capabilities."""

    identifier = CLIENT_CREDENTIALS_EXTENSION


def single_form_value(form: dict[str, list[str]], name: str) -> str | None:
    """RFC 6749 3.2: a token request parameter must not repeat."""
    values = form.get(name)
    if values is None:
        return None
    if len(values) != 1:
        raise ClientCredentialsError("invalid_request", f"Repeated parameter: {name}.", 400)
    return values[0]


def client_credentials_from(request: Request, form: dict[str, list[str]]) -> tuple[str, str]:
    """RFC 6749 2.3.1: HTTP Basic or form fields, never both."""
    header = request.headers.get("authorization", "")
    in_form = "client_id" in form or "client_secret" in form
    if header.lower().startswith("basic "):
        if in_form:
            raise ClientCredentialsError(
                "invalid_request", "Use one client authentication method.", 400
            )
        try:
            decoded = base64.b64decode(header[6:].strip(), validate=True).decode()
            raw_id, raw_secret = decoded.split(":", 1)
        except (ValueError, UnicodeDecodeError) as exc:
            raise ClientCredentialsError(
                "invalid_client", "Client authentication failed.", 401
            ) from exc
        return unquote_plus(raw_id), unquote_plus(raw_secret)
    client_id = single_form_value(form, "client_id") or ""
    client_secret = single_form_value(form, "client_secret") or ""
    if not client_id or not client_secret:
        raise ClientCredentialsError("invalid_client", "Client authentication failed.", 401)
    return client_id, client_secret


def create_app(settings: Settings | None = None) -> Starlette:
    settings = settings or get_settings()
    # httpx logs complete request URLs at INFO. Keep transport diagnostics at
    # WARNING so sensitive URL material cannot enter normal application logs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    structlog.configure(
        processors=[redact_log_event, structlog.processors.JSONRenderer()],
        wrapper_class=structlog.make_filtering_bound_logger(
            getattr(logging, settings.log_level.upper(), logging.INFO)
        ),
        logger_factory=structlog.stdlib.LoggerFactory(),
    )
    engine, sessions = make_session_factory(settings.database_url)
    provider = DatabaseOAuthProvider(sessions, settings)
    api = MeoApi(sessions, settings)
    public_host = settings.public_base_url.host
    # One copy for the SDK's routes and for the metadata we serve ourselves.
    registration_options = ClientRegistrationOptions(
        enabled=True, valid_scopes=ALLOWED_SCOPES, default_scopes=DEFAULT_SCOPES
    )
    revocation_options = RevocationOptions(enabled=True)
    server = MCPServer(
        "Meo Mai Moi",
        version=SERVER_VERSION,
        instructions=(
            "Read and safely update Meo Mai Moi pets, health history, habits, photos, "
            "microchips, pet sharing, placement opportunities, helper profiles, messages, "
            "groups, finances, notifications, self profile, and invitations. "
            "Resolve names to stable IDs, read targets before updates, preserve the returned "
            "version, and reuse an idempotency key only for an exact write retry."
        ),
        auth_server_provider=provider,
        auth=AuthSettings(
            issuer_url=settings.issuer,
            resource_server_url=settings.resource,
            # load_access_token already refuses other audiences; the SDK check
            # is a second, independent gate.
            validate_token_resource=True,
            required_scopes=[],
            client_registration_options=registration_options,
            revocation_options=revocation_options,
        ),
        # The catalog is the same for every caller and only changes on deploy,
        # so a client may hold it for an hour. Keep the scope private: nothing
        # here varies by grant, but a shared intermediary caching an authorized
        # response buys us nothing worth reasoning about.
        cache_hints={"tools/list": CacheHint(ttl_ms=3_600_000, scope="private")},
        extensions=[ClientCredentialsExtension()] if settings.agent_clients_enabled else None,
    )

    read_annotations = {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    }
    create_annotations = {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    }
    update_annotations = {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": True,
        "openWorldHint": True,
    }

    def tool_result(result: dict) -> CallToolResult:
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(result, separators=(",", ":")))],
            structuredContent=result,
            isError=False,
        )

    def tool_error(exc: MeoApiError) -> CallToolResult:
        return CallToolResult(
            content=[
                TextContent(
                    type="text", text=json.dumps(exc.payload, separators=(",", ":"), sort_keys=True)
                )
            ],
            structuredContent={"error": exc.payload},
            isError=True,
        )

    async def call(operation, *args, **kwargs) -> CallToolResult:
        try:
            return tool_result(await operation(*args, **kwargs))
        except MeoApiError as exc:
            upstream_status = exc.payload.get("upstream_status")
            if isinstance(upstream_status, int) and upstream_status >= 500:
                logger.error(
                    "meo_upstream_error",
                    request_id=request_id_context.get(),
                    error_kind=exc.payload.get("code"),
                    upstream_status=upstream_status,
                )
            return tool_error(exc)

    @server.tool(annotations=read_annotations)
    async def list_pets() -> CallToolResult:
        """List the authenticated user's pets with basic profiles and photo URLs."""
        return await call(api.list_pets)

    @server.tool(annotations=read_annotations)
    async def find_pets(name: str | None = None, species: str | None = None) -> CallToolResult:
        """Find pet candidates by partial name and/or exact species before targeted work."""
        return await call(api.find_pets, name, species)

    @server.tool(annotations=read_annotations)
    async def get_pet(pet_id: int) -> CallToolResult:
        """Get a narrowed pet profile using an explicit stable pet ID."""
        return await call(api.get_pet, pet_id)

    @server.tool(annotations=read_annotations)
    async def list_pet_types() -> CallToolResult:
        """List supported species and pet-care capability flags."""
        return await call(api.list_pet_types)

    @server.tool(annotations=read_annotations)
    async def list_pet_categories(pet_type_id: int, search: str | None = None) -> CallToolResult:
        """List visible category options for one exact pet type."""
        return await call(api.list_pet_categories, pet_type_id, search)

    @server.tool(annotations=create_annotations)
    async def create_pet_category(
        name: str,
        pet_type_id: int,
        idempotency_key: str,
        description: str | None = None,
    ) -> CallToolResult:
        """Create one pending category option after checking exact type/name duplicates."""
        return await call(api.create_pet_category, name, pet_type_id, idempotency_key, description)

    @server.tool(annotations=read_annotations)
    async def list_weights(pet_id: int, page: int = 1) -> CallToolResult:
        """List one pet's paginated weight history."""
        return await call(api.list_weights, pet_id, page)

    @server.tool(annotations=read_annotations)
    async def get_weight(pet_id: int, weight_id: int) -> CallToolResult:
        """Get one explicit weight record belonging to a pet."""
        return await call(api.get_weight, pet_id, weight_id)

    @server.tool(annotations=read_annotations)
    async def list_vaccinations(
        pet_id: int,
        page: int = 1,
        status: Literal["active", "overdue", "completed", "all"] = "active",
    ) -> CallToolResult:
        """List a pet's vaccinations by lifecycle status.

        Prefer status=overdue for incomplete renewals past due. Trust the
        authoritative is_overdue boolean; do not infer overdue from local time.
        """
        return await call(api.list_vaccinations, pet_id, page, status)

    @server.tool(annotations=read_annotations)
    async def get_vaccination(pet_id: int, vaccination_id: int) -> CallToolResult:
        """Get one explicit vaccination record belonging to a pet."""
        return await call(api.get_vaccination, pet_id, vaccination_id)

    @server.tool(annotations=read_annotations)
    async def list_medical_records(
        pet_id: int, page: int = 1, record_type: str | None = None
    ) -> CallToolResult:
        """List a pet's medical history, optionally filtered by record type."""
        return await call(api.list_medical_records, pet_id, page, record_type)

    @server.tool(annotations=read_annotations)
    async def get_medical_record(pet_id: int, record_id: int) -> CallToolResult:
        """Get one explicit medical record belonging to a pet."""
        return await call(api.get_medical_record, pet_id, record_id)

    @server.tool(annotations=read_annotations)
    async def get_pets_overview(
        name: str | None = None,
        species: str | None = None,
        only_with_upcoming_vaccination: bool = False,
        sort_by: Literal["name", "next_vaccination_due_at", "next_birthday_at"] = "name",
        sort_order: Literal["asc", "desc"] = "asc",
    ) -> CallToolResult:
        """Compare pets with birthday context, active vaccinations, and recent weights."""
        return await call(
            api.get_pets_overview,
            name,
            species,
            only_with_upcoming_vaccination,
            sort_by,
            sort_order,
        )

    @server.tool(annotations=create_annotations)
    async def create_pet(
        name: str,
        species: str,
        country: Country,
        idempotency_key: str,
        sex: Literal["male", "female", "not_specified", "unknown"] | None = None,
        birth_date: date | None = None,
        birth_month_year: BirthMonthYear = None,
        age_months: int | None = None,
        description: str | None = None,
        category_ids: list[int] | None = None,
        allow_duplicate: bool = False,
    ) -> CallToolResult:
        """Create a pet after exact duplicate checks; use one key per distinct intent."""
        return await call(
            api.create_pet,
            name,
            species,
            country,
            idempotency_key,
            sex,
            birth_date,
            birth_month_year,
            age_months,
            description,
            category_ids,
            allow_duplicate,
        )

    @server.tool(annotations=update_annotations)
    async def update_pet(
        pet_id: int,
        base_version: str,
        idempotency_key: str,
        name: str | None = None,
        species: str | None = None,
        sex: Literal["male", "female", "not_specified", "unknown"] | None = None,
        birth_date: date | None = None,
        birth_month_year: BirthMonthYear = None,
        age_months: int | None = None,
        description: str | None = None,
        category_ids: list[int] | None = None,
    ) -> CallToolResult:
        """Update an explicit pet using the version returned by get_pet."""
        return await call(
            api.update_pet,
            pet_id,
            base_version,
            idempotency_key,
            name,
            species,
            sex,
            birth_date,
            birth_month_year,
            age_months,
            description,
            category_ids,
        )

    @server.tool(annotations=update_annotations)
    async def update_pet_status(
        pet_id: int,
        status: Literal["active", "lost", "deceased"],
        expected_name: str,
        expected_status: str,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Change one exact pet's lifecycle status after matching its name, status, and version."""
        return await call(
            api.update_pet_status,
            pet_id,
            status,
            expected_name,
            expected_status,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def delete_pet(
        pet_id: int,
        expected_name: str,
        expected_status: str,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Permanently delete one exact pet after matching its name, status, and version."""
        return await call(
            api.delete_pet,
            pet_id,
            expected_name,
            expected_status,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=create_annotations)
    async def add_weight(
        pet_id: int,
        weight_kg: float,
        record_date: date,
        idempotency_key: str,
    ) -> CallToolResult:
        """Add one dated weight to an explicit pet and verify the created record."""
        return await call(api.add_weight, pet_id, weight_kg, record_date, idempotency_key)

    @server.tool(annotations=update_annotations)
    async def update_weight(
        pet_id: int,
        weight_id: int,
        base_version: str,
        idempotency_key: str,
        weight_kg: float | None = None,
        record_date: date | None = None,
    ) -> CallToolResult:
        """Update an explicit weight using the version returned by get_weight."""
        return await call(
            api.update_weight,
            pet_id,
            weight_id,
            base_version,
            idempotency_key,
            weight_kg,
            record_date,
        )

    @server.tool(annotations=update_annotations)
    async def delete_weight(
        pet_id: int,
        weight_id: int,
        expected_weight_kg: float,
        expected_record_date: date,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Permanently delete one exact weight after matching its value, date, and version."""
        return await call(
            api.delete_weight,
            pet_id,
            weight_id,
            expected_weight_kg,
            expected_record_date,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=create_annotations)
    async def add_vaccination(
        pet_id: int,
        vaccine_name: str,
        administered_at: date,
        idempotency_key: str,
        due_at: date | None = None,
        notes: str | None = None,
    ) -> CallToolResult:
        """Add one vaccination to an explicit pet and verify the created record."""
        return await call(
            api.add_vaccination,
            pet_id,
            vaccine_name,
            administered_at,
            idempotency_key,
            due_at,
            notes,
        )

    @server.tool(annotations=update_annotations)
    async def update_vaccination(
        pet_id: int,
        vaccination_id: int,
        base_version: str,
        idempotency_key: str,
        vaccine_name: str | None = None,
        administered_at: date | None = None,
        due_at: date | None = None,
        notes: str | None = None,
    ) -> CallToolResult:
        """Update an explicit vaccination using the version returned by get_vaccination."""
        return await call(
            api.update_vaccination,
            pet_id,
            vaccination_id,
            base_version,
            idempotency_key,
            vaccine_name,
            administered_at,
            due_at,
            notes,
        )

    @server.tool(annotations=update_annotations)
    async def delete_vaccination(
        pet_id: int,
        vaccination_id: int,
        expected_vaccine_name: str,
        expected_administered_at: date,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Delete one exact vaccination while preserving linked finance history."""
        return await call(
            api.delete_vaccination,
            pet_id,
            vaccination_id,
            expected_vaccine_name,
            expected_administered_at,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def renew_vaccination(
        pet_id: int,
        vaccination_id: int,
        expected_vaccine_name: str,
        expected_administered_at: date,
        vaccine_name: str,
        administered_at: date,
        base_version: str,
        idempotency_key: str,
        due_at: date | None = None,
        notes: str | None = None,
    ) -> CallToolResult:
        """Complete one exact active vaccination and create its dated successor atomically."""
        return await call(
            api.renew_vaccination,
            pet_id,
            vaccination_id,
            expected_vaccine_name,
            expected_administered_at,
            vaccine_name,
            administered_at,
            base_version,
            idempotency_key,
            due_at,
            notes,
        )

    @server.tool(annotations=update_annotations)
    async def create_vaccination_photo_upload(
        pet_id: int,
        vaccination_id: int,
        expected_photo_id: int | None,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Upload a local image as the photo of an exact versioned vaccination.

        Returns a short-lived single-use ticket and a curl command. Send the
        file with it, outside the model; the PUT response is the verified record.
        """
        return await call(
            api.create_vaccination_photo_upload,
            pet_id,
            vaccination_id,
            expected_photo_id,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def upload_vaccination_photo_from_url(
        pet_id: int,
        vaccination_id: int,
        expected_photo_id: int | None,
        base_version: str,
        source_url: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Replace the previewed vaccination photo from one guarded public HTTPS image."""
        return await call(
            api.upload_vaccination_photo_from_url,
            pet_id,
            vaccination_id,
            expected_photo_id,
            base_version,
            source_url,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def delete_vaccination_photo(
        pet_id: int,
        vaccination_id: int,
        photo_id: int,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Permanently delete the exact photo attached to a versioned vaccination."""
        return await call(
            api.delete_vaccination_photo,
            pet_id,
            vaccination_id,
            photo_id,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=create_annotations)
    async def add_medical_record(
        pet_id: int,
        record_type: MedicalRecordType,
        record_date: date,
        idempotency_key: str,
        description: str | None = None,
        vet_name: str | None = None,
    ) -> CallToolResult:
        """Add one dated medical event to an explicit pet and verify it."""
        return await call(
            api.add_medical_record,
            pet_id,
            record_type,
            record_date,
            idempotency_key,
            description,
            vet_name,
        )

    @server.tool(annotations=update_annotations)
    async def update_medical_record(
        pet_id: int,
        record_id: int,
        base_version: str,
        idempotency_key: str,
        record_type: OptionalMedicalRecordType = None,
        record_date: date | None = None,
        description: str | None = None,
        vet_name: str | None = None,
    ) -> CallToolResult:
        """Update an explicit medical record using its read version."""
        return await call(
            api.update_medical_record,
            pet_id,
            record_id,
            base_version,
            idempotency_key,
            record_type,
            record_date,
            description,
            vet_name,
        )

    @server.tool(annotations=update_annotations)
    async def delete_medical_record(
        pet_id: int,
        record_id: int,
        expected_record_type: Annotated[
            str,
            Field(
                description="The record's current type; case and surrounding whitespace are ignored."
            ),
        ],
        expected_record_date: date,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Delete one exact medical record while preserving linked finance history."""
        return await call(
            api.delete_medical_record,
            pet_id,
            record_id,
            expected_record_type,
            expected_record_date,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=create_annotations)
    async def create_medical_record_photo_upload(
        pet_id: int, record_id: int, base_version: str, idempotency_key: str
    ) -> CallToolResult:
        """Upload a local image to an exact versioned medical record.

        Returns a short-lived single-use ticket and a curl command. Send the
        file with it, outside the model; the PUT response is the verified record.
        """
        return await call(
            api.create_medical_record_photo_upload, pet_id, record_id, base_version, idempotency_key
        )

    @server.tool(annotations=create_annotations)
    async def upload_medical_record_photo_from_url(
        pet_id: int,
        record_id: int,
        base_version: str,
        source_url: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Append one guarded public HTTPS image to an exact medical record."""
        return await call(
            api.upload_medical_record_photo_from_url,
            pet_id,
            record_id,
            base_version,
            source_url,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def delete_medical_record_photo(
        pet_id: int,
        record_id: int,
        photo_id: int,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Permanently delete one exact photo from a versioned medical record."""
        return await call(
            api.delete_medical_record_photo,
            pet_id,
            record_id,
            photo_id,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=read_annotations)
    async def get_litter(litter_id: int) -> CallToolResult:
        """Read one litter with the members the caller is allowed to see."""
        return await call(api.get_litter, litter_id)

    @server.tool(annotations=create_annotations)
    async def create_litter(
        pet_type_id: int,
        country: Country,
        members: list[LitterMemberInput],
        idempotency_key: str,
        name: str | None = None,
        description: str | None = None,
        state: str | None = None,
        city_id: int | None = None,
        birthday: str | None = None,
        birthday_precision: Literal["day", "month", "year", "unknown"] | None = None,
        group_id: int | None = None,
    ) -> CallToolResult:
        """Create a litter and every member pet in one transaction."""
        return await call(
            api.create_litter,
            pet_type_id,
            country,
            [member.model_dump(exclude_none=True) for member in members],
            idempotency_key,
            name,
            description,
            state,
            city_id,
            birthday,
            birthday_precision,
            group_id,
        )

    @server.tool(annotations=update_annotations)
    async def rename_litter(
        litter_id: int,
        name: str,
        expected_current_name: str,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Rename an exact litter after confirming its current name and version."""
        return await call(
            api.rename_litter,
            litter_id,
            name,
            expected_current_name,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def separate_pet_from_litter(
        litter_id: int,
        pet_id: int,
        expected_litter_name: str,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Detach one pet from a litter; the pet is kept, the litter may dissolve."""
        return await call(
            api.separate_pet_from_litter,
            litter_id,
            pet_id,
            expected_litter_name,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def split_up_litter(
        litter_id: int, expected_litter_name: str, idempotency_key: str
    ) -> CallToolResult:
        """Dissolve a litter, detaching every member. No pet is deleted."""
        return await call(api.split_up_litter, litter_id, expected_litter_name, idempotency_key)

    @server.tool(annotations=read_annotations)
    async def list_habits() -> CallToolResult:
        """List visible habit trackers with narrowed configuration."""
        return await call(api.list_habits)

    @server.tool(annotations=read_annotations)
    async def get_habit(habit_id: int) -> CallToolResult:
        """Get one explicit habit and its concurrency version."""
        return await call(api.get_habit, habit_id)

    @server.tool(annotations=read_annotations)
    async def get_habit_heatmap(
        habit_id: int, weeks: int = 52, end_date: date | None = None
    ) -> CallToolResult:
        """Read bounded daily summary values for one habit."""
        return await call(api.get_habit_heatmap, habit_id, weeks, end_date)

    @server.tool(annotations=read_annotations)
    async def get_habit_pet_summary(
        habit_id: int, weeks: int = 4, end_date: date | None = None
    ) -> CallToolResult:
        """Per-pet rollup for one habit: who is up to date and who has lapsed."""
        return await call(api.get_habit_pet_summary, habit_id, weeks, end_date)

    @server.tool(annotations=read_annotations)
    async def get_habit_day_entries(habit_id: int, entry_date: date) -> CallToolResult:
        """Read editable per-pet entries for an explicit habit date."""
        return await call(api.get_habit_day_entries, habit_id, entry_date)

    @server.tool(annotations=create_annotations)
    async def create_habit(
        name: str,
        value_type: Literal["yes_no", "integer_scale"],
        pet_ids: list[int],
        idempotency_key: str,
        timezone: str | None = None,
        scale_min: int | None = None,
        scale_max: int | None = None,
        day_summary_mode: Literal[
            "average_scored_pets", "average_all_pets", "sum"
        ] = "average_scored_pets",
        share_with_coowners: bool = False,
        reminder_enabled: bool = False,
        reminder_time: str | None = None,
        reminder_weekdays: list[int] | None = None,
    ) -> CallToolResult:
        """Create and verify a habit for explicit owned pet IDs."""
        return await call(
            api.create_habit,
            name,
            value_type,
            pet_ids,
            idempotency_key,
            timezone,
            scale_min,
            scale_max,
            day_summary_mode,
            share_with_coowners,
            reminder_enabled,
            reminder_time,
            reminder_weekdays,
        )

    @server.tool(annotations=update_annotations)
    async def update_habit(
        habit_id: int,
        base_version: str,
        idempotency_key: str,
        name: str | None = None,
        timezone: str | None = None,
        scale_min: int | None = None,
        scale_max: int | None = None,
        day_summary_mode: Literal["average_scored_pets", "average_all_pets", "sum"] | None = None,
        share_with_coowners: bool | None = None,
        reminder_enabled: bool | None = None,
        reminder_time: str | None = None,
        reminder_weekdays: list[int] | None = None,
        pet_ids: list[int] | None = None,
    ) -> CallToolResult:
        """Update and verify an explicit habit using its read version."""
        return await call(
            api.update_habit,
            habit_id,
            base_version,
            idempotency_key,
            name,
            timezone,
            scale_min,
            scale_max,
            day_summary_mode,
            share_with_coowners,
            reminder_enabled,
            reminder_time,
            reminder_weekdays,
            pet_ids,
        )

    @server.tool(annotations=update_annotations)
    async def save_habit_day_entries(
        habit_id: int,
        entry_date: date,
        entries: list[HabitEntryInput],
        idempotency_key: str,
    ) -> CallToolResult:
        """Upsert explicit per-pet values for one habit date and verify them."""
        return await call(
            api.save_habit_day_entries,
            habit_id,
            entry_date,
            [entry.model_dump() for entry in entries],
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def archive_habit(
        habit_id: int, base_version: str, idempotency_key: str
    ) -> CallToolResult:
        """Archive and verify an explicit habit using its read version."""
        return await call(api.archive_habit, habit_id, base_version, idempotency_key)

    @server.tool(annotations=update_annotations)
    async def restore_habit(
        habit_id: int, base_version: str, idempotency_key: str
    ) -> CallToolResult:
        """Restore and verify an explicit archived habit using its read version."""
        return await call(api.restore_habit, habit_id, base_version, idempotency_key)

    @server.tool(annotations=update_annotations)
    async def delete_habit(
        habit_id: int, base_version: str, idempotency_key: str
    ) -> CallToolResult:
        """Permanently delete an explicit habit and verify its absence."""
        return await call(api.delete_habit, habit_id, base_version, idempotency_key)

    @server.tool(annotations=read_annotations)
    async def list_pet_photos(pet_id: int) -> CallToolResult:
        """List one pet's photos and the pet concurrency version."""
        return await call(api.list_pet_photos, pet_id)

    @server.tool(annotations=create_annotations)
    async def create_pet_photo_upload(
        pet_id: int, base_version: str, idempotency_key: str
    ) -> CallToolResult:
        """Upload a local image as the new primary photo of an exact versioned pet.

        Returns a short-lived single-use ticket and a curl command. Send the
        file with it, outside the model; the PUT response is the verified photos.
        """
        return await call(api.create_pet_photo_upload, pet_id, base_version, idempotency_key)

    @server.tool(annotations=create_annotations)
    async def upload_pet_photo_from_url(
        pet_id: int,
        base_version: str,
        source_url: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Attach a validated public HTTPS image and verify the photo."""
        return await call(
            api.upload_pet_photo_from_url,
            pet_id,
            base_version,
            source_url,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def set_primary_pet_photo(
        pet_id: int,
        photo_id: int,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Set an explicit attached photo as primary and verify it."""
        return await call(
            api.set_primary_pet_photo, pet_id, photo_id, base_version, idempotency_key
        )

    @server.tool(annotations=update_annotations)
    async def delete_pet_photo(
        pet_id: int,
        photo_id: int,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Delete an explicit attached photo and verify its absence."""
        return await call(api.delete_pet_photo, pet_id, photo_id, base_version, idempotency_key)

    @server.tool(annotations=read_annotations)
    async def list_microchips(pet_id: int, page: int = 1) -> CallToolResult:
        """List one pet's paginated microchip records."""
        return await call(api.list_microchips, pet_id, page)

    @server.tool(annotations=read_annotations)
    async def get_microchip(pet_id: int, microchip_id: int) -> CallToolResult:
        """Get one explicit microchip record and its concurrency version."""
        return await call(api.get_microchip, pet_id, microchip_id)

    @server.tool(annotations=create_annotations)
    async def add_microchip(
        pet_id: int,
        chip_number: str,
        idempotency_key: str,
        issuer: str | None = None,
        implanted_at: date | None = None,
    ) -> CallToolResult:
        """Add and verify a microchip without finance authority."""
        return await call(
            api.add_microchip,
            pet_id,
            chip_number,
            idempotency_key,
            issuer,
            implanted_at,
        )

    @server.tool(annotations=update_annotations)
    async def update_microchip(
        pet_id: int,
        microchip_id: int,
        base_version: str,
        idempotency_key: str,
        chip_number: str | None = None,
        issuer: str | None = None,
        implanted_at: date | None = None,
    ) -> CallToolResult:
        """Update and verify an explicit microchip using its read version."""
        return await call(
            api.update_microchip,
            pet_id,
            microchip_id,
            base_version,
            idempotency_key,
            chip_number,
            issuer,
            implanted_at,
        )

    @server.tool(annotations=update_annotations)
    async def delete_microchip(
        pet_id: int,
        microchip_id: int,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Delete a microchip, preserve linked finance data, and verify absence."""
        return await call(
            api.delete_microchip,
            pet_id,
            microchip_id,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=read_annotations)
    async def get_pet_sharing(pet_id: int) -> CallToolResult:
        """Read active collaborators, caller permissions, and sharing version."""
        return await call(api.get_pet_sharing, pet_id)

    @server.tool(annotations=read_annotations)
    async def list_pet_relationship_suggestions(pet_id: int) -> CallToolResult:
        """List stable known-user candidates eligible for direct pet sharing."""
        return await call(api.list_pet_relationship_suggestions, pet_id)

    @server.tool(annotations=read_annotations)
    async def list_pet_invitations(pet_id: int) -> CallToolResult:
        """List pending bearer invitation links for one explicitly owned pet."""
        return await call(api.list_pet_invitations, pet_id)

    @server.tool(annotations=read_annotations)
    async def preview_pet_invitation(invitation: str) -> CallToolResult:
        """Preview a supplied invitation token or link without echoing it."""
        return await call(api.preview_pet_invitation, invitation)

    @server.tool(annotations=update_annotations)
    async def add_pet_collaborator(
        pet_id: int,
        user_id: int,
        relationship_type: Literal["owner", "editor", "viewer"],
        sharing_base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Grant a freshly suggested stable user a role and verify it."""
        return await call(
            api.add_pet_collaborator,
            pet_id,
            user_id,
            relationship_type,
            sharing_base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def change_pet_collaborator_role(
        pet_id: int,
        user_id: int,
        relationship_type: Literal["owner", "editor", "viewer"],
        sharing_base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Change an explicit collaborator role at a known sharing version."""
        return await call(
            api.change_pet_collaborator_role,
            pet_id,
            user_id,
            relationship_type,
            sharing_base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def remove_pet_collaborator(
        pet_id: int,
        user_id: int,
        sharing_base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Remove one explicit collaborator and verify access is absent."""
        return await call(
            api.remove_pet_collaborator,
            pet_id,
            user_id,
            sharing_base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def create_pet_invitation(
        pet_id: int,
        relationship_type: Literal["owner", "editor", "viewer"],
        sharing_base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Create and verify a role-specific bearer invitation link."""
        return await call(
            api.create_pet_invitation,
            pet_id,
            relationship_type,
            sharing_base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def revoke_pet_invitation(
        pet_id: int,
        invitation_id: int,
        invitation_base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Revoke one explicit pending invitation and verify its absence."""
        return await call(
            api.revoke_pet_invitation,
            pet_id,
            invitation_id,
            invitation_base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def accept_pet_invitation(
        invitation: str,
        expected_pet_name: str,
        expected_relationship_type: Literal["owner", "editor", "viewer"],
        invitation_base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Accept after fresh pet/role preview and authority-side version check."""
        return await call(
            api.accept_pet_invitation,
            invitation,
            expected_pet_name,
            expected_relationship_type,
            invitation_base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def decline_pet_invitation(
        invitation: str,
        expected_pet_name: str,
        expected_relationship_type: Literal["owner", "editor", "viewer"],
        invitation_base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Decline after fresh pet/role preview and authority-side version check."""
        return await call(
            api.decline_pet_invitation,
            invitation,
            expected_pet_name,
            expected_relationship_type,
            invitation_base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def leave_shared_pet(
        pet_id: int,
        sharing_base_version: str,
        expected_relationship_types: list[str],
        idempotency_key: str,
    ) -> CallToolResult:
        """Leave only when the fresh relationship set exactly matches expectation."""
        return await call(
            api.leave_shared_pet,
            pet_id,
            sharing_base_version,
            expected_relationship_types,
            idempotency_key,
        )

    @server.tool(annotations=read_annotations)
    async def list_placement_opportunities(
        request_type: Literal["permanent", "foster_free", "foster_paid", "pet_sitting"]
        | None = None,
        country: OptionalCountry = None,
        city: str | None = None,
        pet_type_id: int | None = None,
    ) -> CallToolResult:
        """Find open placement opportunities using optional care and location filters."""
        return await call(
            api.list_placement_opportunities, request_type, country, city, pet_type_id
        )

    @server.tool(annotations=read_annotations)
    async def get_placement_request(placement_request_id: int) -> CallToolResult:
        """Read one placement request and the authenticated viewer's role and actions."""
        return await call(api.get_placement_request, placement_request_id)

    @server.tool(annotations=read_annotations)
    async def list_placement_responses(placement_request_id: int) -> CallToolResult:
        """List responses for a placement request owned by the authenticated user."""
        return await call(api.list_placement_responses, placement_request_id)

    @server.tool(annotations=read_annotations)
    async def search_helper_profiles(
        country: OptionalCountry = None,
        city: str | None = None,
        request_type: Literal["permanent", "foster_free", "foster_paid", "pet_sitting"]
        | None = None,
        pet_type_id: int | None = None,
        search: str | None = None,
    ) -> CallToolResult:
        """Search approved public helper profiles without private contact or address fields."""
        return await call(
            api.search_helper_profiles,
            country,
            city,
            request_type,
            pet_type_id,
            search,
        )

    @server.tool(annotations=read_annotations)
    async def get_public_helper_profile(helper_profile_id: int) -> CallToolResult:
        """Read one approved public helper profile without private contact details."""
        return await call(api.get_public_helper_profile, helper_profile_id)

    @server.tool(annotations=read_annotations)
    async def list_my_helper_profiles() -> CallToolResult:
        """List helper profiles visible to the authenticated user, including own private fields."""
        return await call(api.list_my_helper_profiles)

    @server.tool(annotations=read_annotations)
    async def get_helper_profile(helper_profile_id: int) -> CallToolResult:
        """Read one helper profile visible to the authenticated user."""
        return await call(api.get_helper_profile, helper_profile_id)

    @server.tool(annotations=read_annotations)
    async def list_helper_location_options(
        country: OptionalCountry = None, search: str | None = None
    ) -> CallToolResult:
        """List countries or search cities for helper-profile and placement filtering."""
        return await call(api.list_helper_location_options, country, search)

    @server.tool(annotations=create_annotations)
    async def create_helper_city_option(
        name: str,
        country: Country,
        idempotency_key: str,
        description: str | None = None,
    ) -> CallToolResult:
        """Create one helper city option after checking exact country/name duplicates."""
        return await call(
            api.create_helper_city_option, name, country, idempotency_key, description
        )

    @server.tool(annotations=read_annotations)
    async def list_chats() -> CallToolResult:
        """List the authenticated user's chats with narrowed participants and unread counts."""
        return await call(api.list_chats)

    @server.tool(annotations=read_annotations)
    async def get_chat(chat_id: int) -> CallToolResult:
        """Read one explicit chat visible to the authenticated user."""
        return await call(api.get_chat, chat_id)

    @server.tool(annotations=read_annotations)
    async def list_chat_messages(
        chat_id: int, cursor: str | None = None, limit: int = 50
    ) -> CallToolResult:
        """List messages without creating a read receipt; paginate with the returned cursor."""
        return await call(api.list_chat_messages, chat_id, cursor, limit)

    @server.tool(annotations=read_annotations)
    async def get_unread_message_count() -> CallToolResult:
        """Get the authenticated user's total unread message count."""
        return await call(api.get_unread_message_count)

    @server.tool(annotations=read_annotations)
    async def list_groups() -> CallToolResult:
        """List groups the caller belongs to with role, member, and pet counts."""
        return await call(api.list_groups)

    @server.tool(annotations=read_annotations)
    async def get_group_overview(group_id: int) -> CallToolResult:
        """Read one explicit group with narrowed members, roles, pets, and version."""
        return await call(api.get_group_overview, group_id)

    @server.tool(annotations=read_annotations)
    async def list_group_member_suggestions(group_id: int) -> CallToolResult:
        """List known-user candidates before an explicit group membership write."""
        return await call(api.list_group_member_suggestions, group_id)

    @server.tool(annotations=read_annotations)
    async def list_group_invitations(group_id: int) -> CallToolResult:
        """List pending bearer invitations for one explicitly managed group."""
        return await call(api.list_group_invitations, group_id)

    @server.tool(annotations=read_annotations)
    async def preview_group_invitation(invitation: str) -> CallToolResult:
        """Preview a group bearer invitation without placing its token in an upstream URL."""
        return await call(api.preview_group_invitation, invitation)

    @server.tool(annotations=create_annotations)
    async def create_group(
        name: str,
        pet_ids: list[int],
        idempotency_key: str,
        allow_duplicate: bool = False,
    ) -> CallToolResult:
        """Create and verify a named group with explicit initial pet IDs."""
        return await call(api.create_group, name, pet_ids, idempotency_key, allow_duplicate)

    @server.tool(annotations=update_annotations)
    async def update_group(
        group_id: int, base_version: str, name: str, idempotency_key: str
    ) -> CallToolResult:
        """Rename one exact group from the version returned by get_group_overview."""
        return await call(api.update_group, group_id, base_version, name, idempotency_key)

    @server.tool(annotations=update_annotations)
    async def delete_group(
        group_id: int,
        base_version: str,
        expected_group_name: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Permanently delete a versioned group whose exact name matches."""
        return await call(
            api.delete_group,
            group_id,
            base_version,
            expected_group_name,
            idempotency_key,
        )

    @server.tool(annotations=create_annotations)
    async def add_group_member(
        group_id: int,
        user_id: int,
        role: Literal["admin", "member"],
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Grant one freshly suggested stable user an explicit group role."""
        return await call(
            api.add_group_member, group_id, user_id, role, base_version, idempotency_key
        )

    @server.tool(annotations=update_annotations)
    async def update_group_member_role(
        group_id: int,
        user_id: int,
        role: Literal["admin", "member"],
        expected_current_role: Literal["admin", "member"],
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Change one exact member role after matching its fresh current role."""
        return await call(
            api.update_group_member_role,
            group_id,
            user_id,
            role,
            expected_current_role,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def remove_group_member(
        group_id: int,
        user_id: int,
        expected_current_role: Literal["admin", "member"],
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Remove one exact member after matching its fresh current role."""
        return await call(
            api.remove_group_member,
            group_id,
            user_id,
            expected_current_role,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def leave_group(
        group_id: int,
        expected_caller_role: Literal["admin", "member"],
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Leave one exact group after matching the caller's fresh role."""
        return await call(
            api.leave_group,
            group_id,
            expected_caller_role,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=create_annotations)
    async def add_group_pets(
        group_id: int,
        pet_ids: list[int],
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Assign explicit freshly readable pets to one versioned group."""
        return await call(api.add_group_pets, group_id, pet_ids, base_version, idempotency_key)

    @server.tool(annotations=update_annotations)
    async def remove_group_pet(
        group_id: int,
        pet_id: int,
        expected_pet_name: str,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Remove one exact named pet from a versioned group."""
        return await call(
            api.remove_group_pet,
            group_id,
            pet_id,
            expected_pet_name,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=create_annotations)
    async def create_group_invitation(
        group_id: int,
        role: Literal["admin", "member"],
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Create and verify one role-specific bearer invitation for an exact group."""
        return await call(
            api.create_group_invitation, group_id, role, base_version, idempotency_key
        )

    @server.tool(annotations=update_annotations)
    async def revoke_group_invitation(
        group_id: int,
        invitation_id: int,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Revoke one exact pending group invitation and verify its absence."""
        return await call(
            api.revoke_group_invitation,
            group_id,
            invitation_id,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def accept_group_invitation(
        invitation: str,
        expected_group_name: str,
        expected_role: Literal["admin", "member"],
        invitation_base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Accept only after an exact fresh group/role invitation preview."""
        return await call(
            api.accept_group_invitation,
            invitation,
            expected_group_name,
            expected_role,
            invitation_base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def decline_group_invitation(
        invitation: str,
        expected_group_name: str,
        expected_role: Literal["admin", "member"],
        invitation_base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Decline only after an exact fresh group/role invitation preview."""
        return await call(
            api.decline_group_invitation,
            invitation,
            expected_group_name,
            expected_role,
            invitation_base_version,
            idempotency_key,
        )

    @server.tool(annotations=read_annotations)
    async def list_currencies() -> CallToolResult:
        """List supported finance currency codes, symbols, and minor-unit precision."""
        return await call(api.list_currencies)

    @server.tool(annotations=read_annotations)
    async def list_ledgers(archived: bool = False) -> CallToolResult:
        """List the caller's accessible active or archived finance ledgers."""
        return await call(api.list_ledgers, archived)

    @server.tool(annotations=read_annotations)
    async def get_ledger_overview(ledger_id: int) -> CallToolResult:
        """Aggregate one ledger's detail, totals, configuration, members, pets, and trend."""
        return await call(api.get_ledger_overview, ledger_id)

    @server.tool(annotations=read_annotations)
    async def list_ledger_member_suggestions(ledger_id: int) -> CallToolResult:
        """List known-user candidates before an explicit ledger membership write."""
        return await call(api.list_ledger_member_suggestions, ledger_id)

    @server.tool(annotations=read_annotations)
    async def list_ledger_invitations(ledger_id: int) -> CallToolResult:
        """List pending bearer invitations for one explicitly managed ledger."""
        return await call(api.list_ledger_invitations, ledger_id)

    @server.tool(annotations=read_annotations)
    async def list_ledger_transactions(
        ledger_id: int,
        page: int = 1,
        per_page: int = 25,
        date_from: date | None = None,
        date_to: date | None = None,
        transaction_type: Literal["income", "expense"] | None = None,
        account_id: int | None = None,
        category_id: int | None = None,
        pet_id: int | None = None,
        creator_id: int | None = None,
        search: str | None = None,
    ) -> CallToolResult:
        """Page and filter transactions in one explicit accessible ledger."""
        return await call(
            api.list_ledger_transactions,
            ledger_id,
            page,
            per_page,
            date_from,
            date_to,
            transaction_type,
            account_id,
            category_id,
            pet_id,
            creator_id,
            search,
        )

    @server.tool(annotations=read_annotations)
    async def get_ledger_transaction(ledger_id: int, transaction_id: int) -> CallToolResult:
        """Read one exact transaction and whether an authority-held receipt exists."""
        return await call(api.get_ledger_transaction, ledger_id, transaction_id)

    @server.tool(annotations=read_annotations)
    async def inspect_ledger_transaction_receipt(
        ledger_id: int, transaction_id: int
    ) -> CallToolResult:
        """Inspect one bounded private receipt after an exact transaction preview."""
        try:
            result, content, mime = await api.inspect_ledger_transaction_receipt(
                ledger_id, transaction_id
            )
        except MeoApiError as exc:
            return tool_error(exc)
        items: list[TextContent | ImageContent | EmbeddedResource] = [
            TextContent(type="text", text=json.dumps(result, separators=(",", ":")))
        ]
        if content is not None and mime is not None:
            encoded = base64.b64encode(content).decode("ascii")
            if mime.startswith("image/"):
                items.append(ImageContent(type="image", data=encoded, mimeType=mime))
            else:
                items.append(
                    EmbeddedResource(
                        type="resource",
                        resource=BlobResourceContents(
                            uri=(f"meo-receipt://ledger/{ledger_id}/transaction/{transaction_id}"),
                            mimeType=mime,
                            blob=encoded,
                        ),
                    )
                )
        return CallToolResult(content=items, structuredContent=result, isError=False)

    @server.tool(annotations=read_annotations)
    async def list_pet_finance_transactions(pet_id: int, page: int = 1) -> CallToolResult:
        """List finance transactions linked to one pet across accessible ledgers."""
        return await call(api.list_pet_finance_transactions, pet_id, page)

    @server.tool(annotations=read_annotations)
    async def preview_ledger_invitation(invitation: str) -> CallToolResult:
        """Preview a ledger bearer invitation without placing its token in an upstream URL."""
        return await call(api.preview_ledger_invitation, invitation)

    @server.tool(annotations=create_annotations)
    async def create_ledger(
        title: str,
        currency_code: str,
        idempotency_key: str,
        allow_duplicate: bool = False,
    ) -> CallToolResult:
        """Create and verify a ledger with an explicit currency code."""
        return await call(api.create_ledger, title, currency_code, idempotency_key, allow_duplicate)

    @server.tool(annotations=update_annotations)
    async def update_ledger(
        ledger_id: int,
        base_version: str,
        title: str,
        idempotency_key: str,
        currency_code: str | None = None,
    ) -> CallToolResult:
        """Rename one exact ledger from the version returned by get_ledger_overview."""
        return await call(
            api.update_ledger, ledger_id, base_version, title, idempotency_key, currency_code
        )

    @server.tool(annotations=update_annotations)
    async def archive_ledger(
        ledger_id: int, base_version: str, idempotency_key: str
    ) -> CallToolResult:
        """Archive one exact versioned ledger and verify its archived state."""
        return await call(api.archive_ledger, ledger_id, base_version, idempotency_key)

    @server.tool(annotations=update_annotations)
    async def restore_ledger(
        ledger_id: int, base_version: str, idempotency_key: str
    ) -> CallToolResult:
        """Restore one exact archived ledger and verify it is active again."""
        return await call(api.restore_ledger, ledger_id, base_version, idempotency_key)

    @server.tool(annotations=update_annotations)
    async def delete_ledger(
        ledger_id: int,
        base_version: str,
        expected_title: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Permanently delete an unused versioned ledger whose exact title matches."""
        return await call(
            api.delete_ledger, ledger_id, base_version, expected_title, idempotency_key
        )

    @server.tool(annotations=create_annotations)
    async def add_ledger_member(
        ledger_id: int,
        user_id: int,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Add one freshly suggested stable user as an equal ledger member."""
        return await call(api.add_ledger_member, ledger_id, user_id, base_version, idempotency_key)

    @server.tool(annotations=update_annotations)
    async def remove_ledger_member(
        ledger_id: int,
        user_id: int,
        expected_user_name: str,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Remove one exact ledger member after a versioned name preview."""
        return await call(
            api.remove_ledger_member,
            ledger_id,
            user_id,
            expected_user_name,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def leave_ledger(
        ledger_id: int, base_version: str, idempotency_key: str
    ) -> CallToolResult:
        """Leave one exact ledger after a versioned overview preview."""
        return await call(api.leave_ledger, ledger_id, base_version, idempotency_key)

    @server.tool(annotations=create_annotations)
    async def add_ledger_pet(
        ledger_id: int,
        pet_id: int,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Assign one exact manageable pet ID to a versioned ledger."""
        return await call(api.add_ledger_pet, ledger_id, pet_id, base_version, idempotency_key)

    @server.tool(annotations=update_annotations)
    async def remove_ledger_pet(
        ledger_id: int,
        pet_id: int,
        expected_pet_name: str,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Remove one exact manual pet assignment after a versioned name preview."""
        return await call(
            api.remove_ledger_pet,
            ledger_id,
            pet_id,
            expected_pet_name,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def link_ledger_group(
        ledger_id: int,
        group_id: int,
        base_version: str,
        idempotency_key: str,
        import_pets: bool = False,
        sync_group_pets: bool = False,
    ) -> CallToolResult:
        """Link one exact group to a versioned ledger with optional pet import/sync."""
        return await call(
            api.link_ledger_group,
            ledger_id,
            group_id,
            base_version,
            idempotency_key,
            import_pets,
            sync_group_pets,
        )

    @server.tool(annotations=update_annotations)
    async def unlink_ledger_group(
        ledger_id: int, base_version: str, idempotency_key: str
    ) -> CallToolResult:
        """Unlink the group from one exact versioned ledger."""
        return await call(api.unlink_ledger_group, ledger_id, base_version, idempotency_key)

    @server.tool(annotations=create_annotations)
    async def create_ledger_invitation(
        ledger_id: int, base_version: str, idempotency_key: str
    ) -> CallToolResult:
        """Create a bearer invitation for one exact versioned ledger."""
        return await call(api.create_ledger_invitation, ledger_id, base_version, idempotency_key)

    @server.tool(annotations=update_annotations)
    async def revoke_ledger_invitation(
        ledger_id: int,
        invitation_id: int,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Revoke one exact pending ledger invitation and verify its absence."""
        return await call(
            api.revoke_ledger_invitation,
            ledger_id,
            invitation_id,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def accept_ledger_invitation(
        invitation: str,
        expected_ledger_title: str,
        invitation_base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Accept only after an exact fresh ledger invitation preview."""
        return await call(
            api.accept_ledger_invitation,
            invitation,
            expected_ledger_title,
            invitation_base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def decline_ledger_invitation(
        invitation: str,
        expected_ledger_title: str,
        invitation_base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Decline only after an exact fresh ledger invitation preview."""
        return await call(
            api.decline_ledger_invitation,
            invitation,
            expected_ledger_title,
            invitation_base_version,
            idempotency_key,
        )

    @server.tool(annotations=create_annotations)
    async def create_ledger_account(
        ledger_id: int,
        name: str,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Create and verify one account on an exact versioned ledger."""
        return await call(api.create_ledger_account, ledger_id, name, base_version, idempotency_key)

    @server.tool(annotations=update_annotations)
    async def update_ledger_account(
        ledger_id: int,
        account_id: int,
        name: str,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Rename one exact ledger account from its current version."""
        return await call(
            api.update_ledger_account,
            ledger_id,
            account_id,
            name,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def archive_ledger_account(
        ledger_id: int,
        account_id: int,
        expected_archived: bool,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Toggle archive on one exact account after matching expected_archived."""
        return await call(
            api.archive_ledger_account,
            ledger_id,
            account_id,
            expected_archived,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=create_annotations)
    async def create_ledger_category(
        ledger_id: int,
        name: str,
        applies_to: Literal["income", "expense", "both"],
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Create and verify one category on an exact versioned ledger."""
        return await call(
            api.create_ledger_category,
            ledger_id,
            name,
            applies_to,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def update_ledger_category(
        ledger_id: int,
        category_id: int,
        base_version: str,
        idempotency_key: str,
        name: str | None = None,
        applies_to: Literal["income", "expense", "both"] | None = None,
    ) -> CallToolResult:
        """Update one exact ledger category from its current version."""
        return await call(
            api.update_ledger_category,
            ledger_id,
            category_id,
            base_version,
            idempotency_key,
            name,
            applies_to,
        )

    @server.tool(annotations=update_annotations)
    async def archive_ledger_category(
        ledger_id: int,
        category_id: int,
        expected_archived: bool,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Toggle archive on one exact category after matching expected_archived."""
        return await call(
            api.archive_ledger_category,
            ledger_id,
            category_id,
            expected_archived,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=create_annotations)
    async def create_ledger_transaction(
        ledger_id: int,
        account_id: int,
        transaction_type: Literal["income", "expense"],
        amount: str,
        occurred_on: str,
        base_version: str,
        idempotency_key: str,
        category_id: int | None = None,
        description: str | None = None,
        pet_ids: list[int] | None = None,
    ) -> CallToolResult:
        """Create and verify one ledger transaction from a versioned ledger preview."""
        return await call(
            api.create_ledger_transaction,
            ledger_id,
            account_id,
            transaction_type,
            amount,
            occurred_on,
            base_version,
            idempotency_key,
            category_id,
            description,
            pet_ids,
        )

    @server.tool(annotations=update_annotations)
    async def update_ledger_transaction(
        ledger_id: int,
        transaction_id: int,
        base_version: str,
        idempotency_key: str,
        account_id: int | None = None,
        category_id: int | None = None,
        transaction_type: Literal["income", "expense"] | None = None,
        amount: str | None = None,
        occurred_on: str | None = None,
        description: str | None = None,
        pet_ids: list[int] | None = None,
    ) -> CallToolResult:
        """Update one exact ledger transaction from its current version."""
        return await call(
            api.update_ledger_transaction,
            ledger_id,
            transaction_id,
            base_version,
            idempotency_key,
            account_id,
            category_id,
            transaction_type,
            amount,
            occurred_on,
            description,
            pet_ids,
        )

    @server.tool(annotations=update_annotations)
    async def delete_ledger_transaction(
        ledger_id: int,
        transaction_id: int,
        expected_type: Literal["income", "expense"],
        expected_amount: str,
        expected_occurred_on: str,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Delete one exact transaction after matching type, amount, and date."""
        return await call(
            api.delete_ledger_transaction,
            ledger_id,
            transaction_id,
            expected_type,
            expected_amount,
            expected_occurred_on,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def create_ledger_transaction_receipt_upload(
        ledger_id: int,
        transaction_id: int,
        expected_has_receipt: bool,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Upload a local JPEG, PNG, WebP or PDF receipt to an exact versioned transaction.

        Returns a short-lived single-use ticket and a curl command. Send the
        file with it, outside the model; the PUT response is the verified transaction.
        """
        return await call(
            api.create_ledger_transaction_receipt_upload,
            ledger_id,
            transaction_id,
            expected_has_receipt,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def upload_ledger_transaction_receipt_from_url(
        ledger_id: int,
        transaction_id: int,
        expected_has_receipt: bool,
        base_version: str,
        source_url: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Add or replace one receipt from a bounded public HTTPS image or PDF."""
        return await call(
            api.upload_ledger_transaction_receipt_from_url,
            ledger_id,
            transaction_id,
            expected_has_receipt,
            base_version,
            source_url,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def delete_ledger_transaction_receipt(
        ledger_id: int,
        transaction_id: int,
        expected_has_receipt: bool,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Delete one exact versioned receipt and verify its absence."""
        return await call(
            api.delete_ledger_transaction_receipt,
            ledger_id,
            transaction_id,
            expected_has_receipt,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=read_annotations)
    async def get_notification_inbox(
        limit: int = 20, include_notifications: bool = True
    ) -> CallToolResult:
        """Read bounded bell notifications and unread bell/message counts without mutation."""
        return await call(api.get_notification_inbox, limit, include_notifications)

    @server.tool(annotations=read_annotations)
    async def get_notification_preferences() -> CallToolResult:
        """Read per-event email, in-app, and Telegram delivery preferences."""
        return await call(api.get_notification_preferences)

    @server.tool(annotations=read_annotations)
    async def get_my_profile() -> CallToolResult:
        """Read a narrowed self profile, account state, storage, and weight summary."""
        return await call(api.get_my_profile)

    @server.tool(annotations=read_annotations)
    async def list_owner_weights(page: int = 1) -> CallToolResult:
        """Page the caller's own body-weight history."""
        return await call(api.list_owner_weights, page)

    @server.tool(annotations=read_annotations)
    async def get_account_invitation_summary() -> CallToolResult:
        """Read sent onboarding invitations and their lifecycle totals."""
        return await call(api.get_account_invitation_summary)

    @server.tool(annotations=update_annotations)
    async def mark_notification_read(notification_id: int, idempotency_key: str) -> CallToolResult:
        """Mark one exact notification read without executing any action."""
        return await call(api.mark_notification_read, notification_id, idempotency_key)

    @server.tool(annotations=update_annotations)
    async def mark_all_notifications_read(
        expected_unread_count: int, idempotency_key: str
    ) -> CallToolResult:
        """Mark only the previewed unread notification set read."""
        return await call(api.mark_all_notifications_read, expected_unread_count, idempotency_key)

    @server.tool(annotations=update_annotations)
    async def update_notification_preference(
        notification_type: str,
        expected_email_enabled: bool,
        expected_in_app_enabled: bool,
        expected_telegram_enabled: bool,
        email_enabled: bool,
        in_app_enabled: bool,
        telegram_enabled: bool,
        idempotency_key: str,
    ) -> CallToolResult:
        """Change one notification type from an exact current delivery state."""
        return await call(
            api.update_notification_preference,
            notification_type,
            expected_email_enabled,
            expected_in_app_enabled,
            expected_telegram_enabled,
            email_enabled,
            in_app_enabled,
            telegram_enabled,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def update_my_profile_name(
        name: str, base_version: str, idempotency_key: str
    ) -> CallToolResult:
        """Change only the caller's display name from a versioned profile read."""
        return await call(api.update_my_profile_name, name, base_version, idempotency_key)

    @server.tool(annotations=update_annotations)
    async def update_my_locale(
        locale: str, base_version: str, idempotency_key: str
    ) -> CallToolResult:
        """Change the caller's locale to one of Meo's current supported options."""
        return await call(api.update_my_locale, locale, base_version, idempotency_key)

    @server.tool(annotations=update_annotations)
    async def upload_my_avatar_from_url(
        source_url: str, base_version: str, idempotency_key: str
    ) -> CallToolResult:
        """Replace the caller's avatar from one bounded public HTTPS image."""
        return await call(api.upload_my_avatar_from_url, source_url, base_version, idempotency_key)

    @server.tool(annotations=update_annotations)
    async def delete_my_avatar(
        expected_avatar_url: str, base_version: str, idempotency_key: str
    ) -> CallToolResult:
        """Permanently delete the exact avatar from a versioned profile read."""
        return await call(api.delete_my_avatar, expected_avatar_url, base_version, idempotency_key)

    @server.tool(annotations=read_annotations)
    async def get_owner_weight(owner_weight_id: int) -> CallToolResult:
        """Read one exact owner-weight record and its editable version."""
        return await call(api.get_owner_weight, owner_weight_id)

    @server.tool(annotations=create_annotations)
    async def create_owner_weight(
        weight_kg: float, record_date: date, idempotency_key: str
    ) -> CallToolResult:
        """Record one dated body-weight measurement for the caller."""
        return await call(api.create_owner_weight, weight_kg, record_date, idempotency_key)

    @server.tool(annotations=update_annotations)
    async def update_owner_weight(
        owner_weight_id: int,
        base_version: str,
        idempotency_key: str,
        weight_kg: float | None = None,
        record_date: date | None = None,
    ) -> CallToolResult:
        """Correct one exact owner-weight record at a known version."""
        return await call(
            api.update_owner_weight,
            owner_weight_id,
            base_version,
            idempotency_key,
            weight_kg,
            record_date,
        )

    @server.tool(annotations=update_annotations)
    async def delete_owner_weight(
        owner_weight_id: int,
        expected_weight_kg: float,
        expected_record_date: date,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Delete one exact owner-weight record after date and value preview."""
        return await call(
            api.delete_owner_weight,
            owner_weight_id,
            expected_weight_kg,
            expected_record_date,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=create_annotations)
    async def create_account_invitation(
        idempotency_key: str,
        email: str | None = None,
        expires_at: datetime | None = None,
        allow_duplicate: bool = False,
    ) -> CallToolResult:
        """Create and verify one generic or email-targeted onboarding invitation."""
        return await call(
            api.create_account_invitation,
            idempotency_key,
            email,
            expires_at,
            allow_duplicate,
        )

    @server.tool(annotations=update_annotations)
    async def revoke_account_invitation(
        invitation_id: int,
        expected_target_email: str | None,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Revoke one exact pending onboarding invitation at a known version."""
        return await call(
            api.revoke_account_invitation,
            invitation_id,
            expected_target_email,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=create_annotations)
    async def create_placement_request(
        pet_id: int,
        expected_pet_name: str,
        request_type: Literal["permanent", "foster_free", "foster_paid", "pet_sitting"],
        start_date: date,
        idempotency_key: str,
        end_date: date | None = None,
        notes: str | None = None,
        expires_at: date | None = None,
    ) -> CallToolResult:
        """Create one explicit pet placement request and verify its stable ID."""
        return await call(
            api.create_placement_request,
            pet_id,
            expected_pet_name,
            request_type,
            start_date,
            idempotency_key,
            end_date,
            notes,
            expires_at,
        )

    @server.tool(annotations=read_annotations)
    async def list_placement_questions(placement_request_id: int) -> CallToolResult:
        """List the Q&A for a listing; moderators also see pending and hidden."""
        return await call(api.list_placement_questions, placement_request_id)

    @server.tool(annotations=create_annotations)
    async def ask_placement_question(
        placement_request_id: int,
        asker_name: str,
        question: str,
        asker_email: str | None = None,
    ) -> CallToolResult:
        """Ask a public question about a listing; it stays unpublished until answered."""
        return await call(
            api.ask_placement_question, placement_request_id, asker_name, question, asker_email
        )

    @server.tool(annotations=update_annotations)
    async def answer_placement_question(
        question_id: int, answer: str, idempotency_key: str
    ) -> CallToolResult:
        """Answer one question, which is what publishes it to the listing."""
        return await call(api.answer_placement_question, question_id, answer, idempotency_key)

    @server.tool(annotations=update_annotations)
    async def approve_placement_question(question_id: int, idempotency_key: str) -> CallToolResult:
        """Publish one question without answering it."""
        return await call(api.approve_placement_question, question_id, idempotency_key)

    @server.tool(annotations=update_annotations)
    async def hide_placement_question(question_id: int, idempotency_key: str) -> CallToolResult:
        """Hide one published question from the public listing."""
        return await call(api.hide_placement_question, question_id, idempotency_key)

    @server.tool(annotations=update_annotations)
    async def unhide_placement_question(question_id: int, idempotency_key: str) -> CallToolResult:
        """Restore one hidden question to the public listing."""
        return await call(api.unhide_placement_question, question_id, idempotency_key)

    @server.tool(annotations=read_annotations)
    async def translate_placement_question(question_id: int) -> CallToolResult:
        """Translate one already published question and answer pair."""
        return await call(api.translate_placement_question, question_id)

    @server.tool(annotations=update_annotations)
    async def cancel_placement_request(
        placement_request_id: int,
        expected_pet_id: int,
        expected_pet_name: str,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Cancel an open listing; Meo also rejects every outstanding response."""
        return await call(
            api.cancel_placement_request,
            placement_request_id,
            expected_pet_id,
            expected_pet_name,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def reopen_placement_request(
        placement_request_id: int,
        expected_pet_id: int,
        expected_pet_name: str,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Re-open a cancelled or expired listing, clearing an elapsed expiry."""
        return await call(
            api.reopen_placement_request,
            placement_request_id,
            expected_pet_id,
            expected_pet_name,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def delete_placement_request(
        placement_request_id: int,
        expected_pet_id: int,
        expected_pet_name: str,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Permanently delete an owned placement request after an exact fresh preview."""
        return await call(
            api.delete_placement_request,
            placement_request_id,
            expected_pet_id,
            expected_pet_name,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=create_annotations)
    async def respond_to_placement_request(
        placement_request_id: int,
        expected_pet_name: str,
        idempotency_key: str,
        helper_profile_id: int | None = None,
        message: str | None = None,
        phone_number: str | None = None,
    ) -> CallToolResult:
        """Offer to take an exact pet; omit the profile for a quick response."""
        return await call(
            api.respond_to_placement_request,
            placement_request_id,
            expected_pet_name,
            idempotency_key,
            helper_profile_id,
            message,
            phone_number,
        )

    @server.tool(annotations=update_annotations)
    async def accept_placement_response(
        placement_request_id: int,
        response_id: int,
        expected_helper_name: str,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Accept an exact owner-reviewed response and begin its handover lifecycle."""
        return await call(
            api.accept_placement_response,
            placement_request_id,
            response_id,
            expected_helper_name,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def reject_placement_response(
        placement_request_id: int,
        response_id: int,
        expected_helper_name: str,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Reject an exact owner-reviewed placement response."""
        return await call(
            api.reject_placement_response,
            placement_request_id,
            response_id,
            expected_helper_name,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def cancel_placement_response(
        placement_request_id: int, response_id: int, base_version: str, idempotency_key: str
    ) -> CallToolResult:
        """Cancel the caller's explicit current placement response."""
        return await call(
            api.cancel_placement_response,
            placement_request_id,
            response_id,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def confirm_pet_transfer(
        placement_request_id: int, transfer_id: int, base_version: str, idempotency_key: str
    ) -> CallToolResult:
        """Confirm receipt for the caller's exact pending pet handover."""
        return await call(
            api.confirm_pet_transfer,
            placement_request_id,
            transfer_id,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def reject_pet_transfer(
        placement_request_id: int, transfer_id: int, base_version: str, idempotency_key: str
    ) -> CallToolResult:
        """Reject the caller's exact pending pet handover."""
        return await call(
            api.reject_pet_transfer,
            placement_request_id,
            transfer_id,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def cancel_pet_transfer(
        placement_request_id: int, transfer_id: int, base_version: str, idempotency_key: str
    ) -> CallToolResult:
        """Cancel the caller's exact initiated pending pet handover."""
        return await call(
            api.cancel_pet_transfer,
            placement_request_id,
            transfer_id,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def finalize_temporary_placement(
        placement_request_id: int,
        expected_pet_id: int,
        expected_pet_name: str,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """End an active temporary placement after an exact owner preview."""
        return await call(
            api.finalize_temporary_placement,
            placement_request_id,
            expected_pet_id,
            expected_pet_name,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=create_annotations)
    async def create_helper_profile(
        country: Country,
        city_ids: list[int],
        phone_number: str,
        experience: str,
        has_pets: bool,
        has_children: bool,
        request_types: list[Literal["permanent", "foster_free", "foster_paid", "pet_sitting"]],
        idempotency_key: str,
        state: str | None = None,
        address: str | None = None,
        zip_code: str | None = None,
        offer: str | None = None,
        contact_details: list[HelperContactInput] | None = None,
        pet_type_ids: list[int] | None = None,
    ) -> CallToolResult:
        """Create and verify one private helper profile using stable location IDs."""
        contacts = [item.model_dump() for item in contact_details or []]
        return await call(
            api.create_helper_profile,
            country,
            city_ids,
            phone_number,
            experience,
            has_pets,
            has_children,
            request_types,
            idempotency_key,
            state,
            address,
            zip_code,
            offer,
            contacts,
            pet_type_ids,
        )

    @server.tool(annotations=update_annotations)
    async def update_helper_profile(
        helper_profile_id: int,
        base_version: str,
        idempotency_key: str,
        country: OptionalCountry = None,
        city_ids: list[int] | None = None,
        phone_number: str | None = None,
        experience: str | None = None,
        has_pets: bool | None = None,
        has_children: bool | None = None,
        request_types: list[Literal["permanent", "foster_free", "foster_paid", "pet_sitting"]]
        | None = None,
        state: str | None = None,
        address: str | None = None,
        zip_code: str | None = None,
        offer: str | None = None,
        contact_details: list[HelperContactInput] | None = None,
        pet_type_ids: list[int] | None = None,
        status: Literal["private", "public"] | None = None,
    ) -> CallToolResult:
        """Update selected fields on one exact helper profile and version."""
        changes = {
            "country": country,
            "city_ids": city_ids,
            "phone_number": phone_number,
            "experience": experience,
            "has_pets": has_pets,
            "has_children": has_children,
            "request_types": request_types,
            "state": state,
            "address": address,
            "zip_code": zip_code,
            "offer": offer,
            "contact_details": [item.model_dump() for item in contact_details]
            if contact_details is not None
            else None,
            "pet_type_ids": pet_type_ids,
            "status": status,
        }
        return await call(
            api.update_helper_profile, helper_profile_id, base_version, idempotency_key, **changes
        )

    @server.tool(annotations=update_annotations)
    async def archive_helper_profile(
        helper_profile_id: int, base_version: str, idempotency_key: str
    ) -> CallToolResult:
        """Archive one exact helper profile when it has no placement responses."""
        return await call(
            api.archive_helper_profile, helper_profile_id, base_version, idempotency_key
        )

    @server.tool(annotations=update_annotations)
    async def restore_helper_profile(
        helper_profile_id: int, base_version: str, idempotency_key: str
    ) -> CallToolResult:
        """Restore one exact archived helper profile as private."""
        return await call(
            api.restore_helper_profile, helper_profile_id, base_version, idempotency_key
        )

    @server.tool(annotations=update_annotations)
    async def delete_helper_profile(
        helper_profile_id: int, base_version: str, idempotency_key: str
    ) -> CallToolResult:
        """Permanently delete one exact unused helper profile and its photos."""
        return await call(
            api.delete_helper_profile, helper_profile_id, base_version, idempotency_key
        )

    @server.tool(annotations=create_annotations)
    async def upload_helper_profile_photo_from_url(
        helper_profile_id: int, source_url: str, base_version: str, idempotency_key: str
    ) -> CallToolResult:
        """Import one bounded public HTTPS image into an exact helper profile."""
        return await call(
            api.upload_helper_profile_photo_from_url,
            helper_profile_id,
            source_url,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def set_primary_helper_profile_photo(
        helper_profile_id: int, photo_id: int, base_version: str, idempotency_key: str
    ) -> CallToolResult:
        """Make one exact existing helper-profile photo primary."""
        return await call(
            api.set_primary_helper_profile_photo,
            helper_profile_id,
            photo_id,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def delete_helper_profile_photo(
        helper_profile_id: int, photo_id: int, base_version: str, idempotency_key: str
    ) -> CallToolResult:
        """Permanently delete one exact helper-profile photo."""
        return await call(
            api.delete_helper_profile_photo,
            helper_profile_id,
            photo_id,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=create_annotations)
    async def open_placement_chat(
        placement_request_id: int,
        recipient_user_id: int,
        expected_recipient_name: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Open or find a direct chat with an exact placement counterparty."""
        return await call(
            api.open_placement_chat,
            placement_request_id,
            recipient_user_id,
            expected_recipient_name,
            idempotency_key,
        )

    @server.tool(annotations=create_annotations)
    async def send_chat_message(
        chat_id: int, expected_recipient_user_id: int, content: str, idempotency_key: str
    ) -> CallToolResult:
        """Send one replay-safe text message to an exact chat counterparty."""
        return await call(
            api.send_chat_message, chat_id, expected_recipient_user_id, content, idempotency_key
        )

    @server.tool(annotations=create_annotations)
    async def send_chat_image_from_url(
        chat_id: int, expected_recipient_user_id: int, source_url: str, idempotency_key: str
    ) -> CallToolResult:
        """Send one bounded public HTTPS image to an exact chat counterparty."""
        return await call(
            api.send_chat_image_from_url,
            chat_id,
            expected_recipient_user_id,
            source_url,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def mark_chat_read(
        chat_id: int, base_version: str, idempotency_key: str
    ) -> CallToolResult:
        """Explicitly advance the caller's read receipt for one chat."""
        return await call(api.mark_chat_read, chat_id, base_version, idempotency_key)

    @server.tool(annotations=update_annotations)
    async def delete_own_message(
        chat_id: int,
        message_id: int,
        expected_content: str,
        base_version: str,
        idempotency_key: str,
    ) -> CallToolResult:
        """Soft-delete one exact own message after matching its current content."""
        return await call(
            api.delete_own_message,
            chat_id,
            message_id,
            expected_content,
            base_version,
            idempotency_key,
        )

    @server.tool(annotations=update_annotations)
    async def leave_chat(
        chat_id: int, expected_recipient_user_id: int, base_version: str, idempotency_key: str
    ) -> CallToolResult:
        """Leave one exact direct chat after a fresh participant preview."""
        return await call(
            api.leave_chat, chat_id, expected_recipient_user_id, base_version, idempotency_key
        )

    async def health(_: Request) -> Response:
        # The version is here so "did my deploy land?" is answerable from
        # outside the host.  Without it the only way to tell one build from
        # another is SSH, which the person asking usually does not have.
        return JSONResponse({"status": "ok", "version": SERVER_VERSION})

    async def landing(_: Request) -> Response:
        return PlainTextResponse(
            LANDING_PAGE.format(base_url=str(settings.public_base_url).rstrip("/")),
            headers={"Cache-Control": "public, max-age=300"},
        )

    async def protected_resource(_: Request) -> Response:
        return JSONResponse(
            {
                "resource": settings.resource,
                "authorization_servers": [str(settings.issuer)],
                "scopes_supported": ALLOWED_SCOPES,
            }
        )

    async def meo_callback(request: Request) -> Response:
        raw_request_id = request.query_params.get("request_id", "")
        try:
            redirect = await provider.complete_meo_callback(
                raw_request_id,
                request.query_params.get("code"),
                request.query_params.get("error"),
            )
            return RedirectResponse(redirect, status_code=303)
        except Exception as exc:
            try:
                safe_request_id = str(uuid.UUID(raw_request_id))
            except (ValueError, AttributeError):
                safe_request_id = "invalid"
            logger.error(
                "oauth_callback_failed",
                request_id=safe_request_id,
                error_type=type(exc).__name__,
            )
            return JSONResponse({"error": "authorization_failed"}, status_code=400)

    mcp_app = server.streamable_http_app(
        json_response=True,
        stateless_http=True,
        max_request_body_size=MAX_REQUEST_BODY_BYTES,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[public_host, f"{public_host}:*"],
            allowed_origins=settings.allowed_origins,
        ),
    )

    # The SDK wraps its transport in RequireAuthMiddleware. Anonymous discovery
    # goes to the same transport without that wrapper; no auth context is bound,
    # so even a tool handler reached this way could not get a delegated token.
    unauthenticated_transport = StreamableHTTPASGIApp(server.session_manager)

    class McpEndpoint:
        """/mcp: anonymous discovery to the bare transport, the rest to the SDK."""

        async def __call__(self, scope, receive, send) -> None:
            request = Request(scope, receive)
            body = await request.body() if request.method == "POST" else b""
            method = (
                anonymous_discovery_method(request, body)
                if settings.anonymous_discovery_enabled
                else None
            )
            sent = False

            async def replay():
                nonlocal sent
                if sent:
                    return await receive()
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}

            if method is None:
                await mcp_app(scope, replay if request.method == "POST" else receive, send)
                return
            logger.info(
                "anonymous_discovery",
                request_id=request_id_context.get(),
                mcp_method=method,
            )
            await unauthenticated_transport(scope, replay, send)

    metadata = build_metadata(
        AnyHttpUrl(settings.issuer),
        None,
        registration_options,
        revocation_options,
    )
    if settings.agent_clients_enabled:
        metadata.grant_types_supported = [
            *(metadata.grant_types_supported or []),
            CLIENT_CREDENTIALS_GRANT,
        ]
    metadata_body = metadata.model_dump(mode="json", exclude_none=True)

    # GET only: OPTIONS falls through to the SDK's CORS handling under Mount.
    async def authorization_server_metadata(_: Request) -> Response:
        return JSONResponse(metadata_body, headers={"Cache-Control": "public, max-age=3600"})

    token_error_headers = {"Cache-Control": "no-store", "Pragma": "no-cache"}

    class TokenEndpoint:
        """POST /token: client_credentials here, every other grant to the SDK.

        The body is read once and replayed, so the SDK handler sees the
        request exactly as the client sent it.
        """

        async def __call__(self, scope, receive, send) -> None:
            request = Request(scope, receive)
            body = await request.body()
            form = parse_qs(body.decode("utf-8", errors="replace"), keep_blank_values=True)
            if not settings.agent_clients_enabled or form.get("grant_type") != [
                CLIENT_CREDENTIALS_GRANT
            ]:
                sent = False

                async def replay():
                    nonlocal sent
                    if sent:
                        return await receive()
                    sent = True
                    return {"type": "http.request", "body": body, "more_body": False}

                await mcp_app(scope, replay, send)
                return

            response = await self.client_credentials(request, form)
            await response(scope, receive, send)

        async def client_credentials(self, request: Request, form) -> Response:
            basic = request.headers.get("authorization", "").lower().startswith("basic ")
            try:
                client_id, client_secret = client_credentials_from(request, form)
                raw_scope = single_form_value(form, "scope")
                scopes = raw_scope.split() if raw_scope is not None else None
                issued = await exchange_client_credentials(
                    provider, client_id, client_secret, scopes
                )
            except ClientCredentialsError as exc:
                logger.info("client_credentials_refused", error=exc.error)
                headers = dict(token_error_headers)
                if exc.status_code == 401 and basic:
                    headers["WWW-Authenticate"] = 'Basic realm="meo-mcp"'
                return JSONResponse(
                    {"error": exc.error, "error_description": exc.description},
                    status_code=exc.status_code,
                    headers=headers,
                )
            return JSONResponse(
                issued.model_dump(mode="json", exclude_none=True), headers=token_error_headers
            )

    upload_statuses = {
        "upload_ticket_invalid": 401,
        "upload_ticket_expired": 401,
        "authorization_inactive": 401,
        "scope_required": 403,
        "upload_content_invalid": 415,
        "validation_error": 422,
        "target_mismatch": 409,
        "concurrency_conflict": 409,
        "idempotency_conflict": 409,
    }

    async def upload(request: Request) -> Response:
        """PUT /uploads: the second half of a create_*_upload tool call.

        The ticket rides in the Authorization header, never the URL, so it
        stays out of access logs. The sealed MCP token is re-validated here
        and bound as the auth context, so every scope and grant check runs
        exactly as it would inside the tool.
        """

        def failure(exc: MeoApiError) -> JSONResponse:
            payload = exc.payload
            status = upload_statuses.get(payload.get("code"))
            if status is None:
                upstream = payload.get("upstream_status")
                if isinstance(upstream, int) and 400 <= upstream < 500:
                    status = upstream
                else:
                    status = 502 if payload.get("retryable") else 400
            return JSONResponse({"error": payload}, status_code=status)

        header = request.headers.get("authorization", "")
        scheme, _, value = header.partition(" ")
        try:
            if scheme.lower() != "bearer":
                raise MeoApiError(
                    {
                        "code": "upload_ticket_invalid",
                        "message": "Send the upload ticket as a Bearer token.",
                        "retryable": False,
                    }
                )
            ticket = api.open_upload_ticket(value.strip())
            access = await provider.load_access_token(ticket["token"])
            if access is None:
                raise MeoApiError(
                    {
                        "code": "authorization_inactive",
                        "message": "Authorization is no longer active. Reconnect Meo Mai Moi.",
                        "retryable": False,
                    }
                )
            content = await request.body()
            bound = auth_context_var.set(AuthenticatedUser(access))
            try:
                result = await api.complete_upload(ticket, content)
            finally:
                auth_context_var.reset(bound)
        except MeoApiError as exc:
            return failure(exc)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @asynccontextmanager
    async def lifespan(_: Starlette):
        async with server.session_manager.run():
            yield
        await engine.dispose()

    app = Starlette(
        routes=[
            Route("/", landing),
            Route("/health", health),
            Route("/.well-known/oauth-protected-resource", protected_resource),
            Route("/.well-known/oauth-protected-resource/mcp", protected_resource),
            Route("/oauth/meo/callback", meo_callback),
            Route(
                "/.well-known/oauth-authorization-server",
                authorization_server_metadata,
                methods=["GET"],
            ),
            Route("/token", TokenEndpoint(), methods=["POST"]),
            Route("/uploads", upload, methods=["PUT"]),
            Route("/mcp", McpEndpoint()),
            Mount("/", mcp_app),
        ],
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.add_middleware(GuardMiddleware)
    return app


def run() -> None:
    uvicorn.run(
        "meo_mcp.main:create_app", factory=True, host="0.0.0.0", port=8020, proxy_headers=True
    )
