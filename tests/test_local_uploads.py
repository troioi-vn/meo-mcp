import base64
import json
import re
from datetime import timedelta
from uuid import uuid4

import httpx
import pytest
import respx
from sqlalchemy import update

from meo_mcp.config import Settings
from meo_mcp.database import AccessTokenRecord, Base, Grant, make_session_factory
from meo_mcp.main import create_app
from meo_mcp.security import TokenCipher, digest, now

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
PDF = b"%PDF-1.7\n" + b"0" * 64
MEDICAL_URL = "https://app.example.com/api/pets/7/medical-records/41"


async def _app_with_token(tmp_path, scopes: list[str]):
    database_url = f"sqlite+aiosqlite:///{tmp_path / 'uploads.db'}"
    key = base64.urlsafe_b64encode(b"x" * 32).rstrip(b"=").decode()
    settings = Settings(
        database_url=database_url,
        token_encryption_key=key,
        meo_connector_hmac_secret="hmac",
        meo_connector_api_key="key",
    )
    engine, sessions = make_session_factory(database_url)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    grant = Grant(
        id=uuid4(),
        client_id="client",
        subject="42",
        scopes=scopes,
        delegated_token_ciphertext=TokenCipher(key).encrypt("delegated"),
        expires_at=now() + timedelta(days=1),
    )
    async with sessions() as session:
        session.add(grant)
        await session.flush()
        session.add(
            AccessTokenRecord(
                token_hash=digest("access"),
                grant_id=grant.id,
                client_id="client",
                scopes=scopes,
                subject="42",
                resource=settings.resource,
                expires_at=now() + timedelta(hours=1),
            )
        )
        await session.commit()
    return create_app(settings), engine, settings


def _client(app, settings):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=str(settings.public_base_url)
    )


async def _call(client: httpx.AsyncClient, name: str, arguments: dict):
    response = await client.post(
        "/mcp",
        headers={"Authorization": "Bearer access", "Accept": "application/json"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    assert response.status_code == 200
    return response.json()["result"]


def _medical(photos=None):
    return {
        "data": {
            "id": 41,
            "record_type": "X-Ray",
            "record_date": "2026-11-29",
            "description": None,
            "vet_name": None,
            "photos": photos or [],
            "updated_at": "m1",
        }
    }


PHOTO = {"id": 61, "url": "https://cdn.example/x.jpg", "thumb_url": None, "medium_url": None}


async def _medical_ticket(client) -> dict:
    result = await _call(
        client,
        "create_medical_record_photo_upload",
        {"pet_id": 7, "record_id": 41, "base_version": "m1", "idempotency_key": "xray-1"},
    )
    assert result["isError"] is False, result
    return result["structuredContent"]["upload"]


async def _put(client, upload: dict, content: bytes, **headers):
    return await client.put("/uploads", content=content, headers={**upload["headers"], **headers})


@pytest.mark.asyncio
async def test_local_medical_photo_upload_attaches_and_verifies(tmp_path) -> None:
    app, engine, settings = await _app_with_token(tmp_path, ["health:read", "health:write"])
    with respx.mock:
        respx.get(MEDICAL_URL).mock(
            side_effect=[
                httpx.Response(200, json=_medical()),
                httpx.Response(200, json=_medical()),
                httpx.Response(200, json=_medical([PHOTO])),
            ]
        )
        attach = respx.post(f"{MEDICAL_URL}/photos").mock(
            return_value=httpx.Response(200, json=_medical([PHOTO]))
        )
        async with app.router.lifespan_context(app), _client(app, settings) as client:
            upload = await _medical_ticket(client)
            # The claimed type is ignored; the bytes decide.
            response = await _put(client, upload, JPEG, **{"Content-Type": "text/plain"})

    assert upload["method"] == "PUT"
    assert upload["url"] == f"{settings.issuer}/uploads"
    assert upload["headers"]["Authorization"].startswith("Bearer meo_upl_")
    assert "access" not in upload["headers"]["Authorization"]
    assert upload["curl"].startswith("curl -sS --fail-with-body -T <file> ")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["verified"] is True
    assert body["photo"]["id"] == 61
    request = attach.calls[0].request
    assert request.headers["Idempotency-Key"] == "xray-1"
    assert request.headers["Authorization"] == "Bearer delegated"
    assert re.search(rb'filename="photo-[0-9a-f]{16}\.jpg"', request.content)
    assert b"Content-Type: image/jpeg" in request.content
    await engine.dispose()


@pytest.mark.asyncio
async def test_upload_rejects_unsniffable_content_before_meo(tmp_path) -> None:
    app, engine, settings = await _app_with_token(tmp_path, ["health:read", "health:write"])
    with respx.mock:
        respx.get(MEDICAL_URL).mock(return_value=httpx.Response(200, json=_medical()))
        attach = respx.post(f"{MEDICAL_URL}/photos")
        async with app.router.lifespan_context(app), _client(app, settings) as client:
            upload = await _medical_ticket(client)
            pdf = await _put(client, upload, PDF, **{"Content-Type": "image/jpeg"})
            empty = await _put(client, upload, b"")

    assert pdf.status_code == 415
    assert pdf.json()["error"]["code"] == "upload_content_invalid"
    assert empty.status_code == 415
    assert not attach.called
    await engine.dispose()


@pytest.mark.asyncio
async def test_upload_ticket_must_be_valid_current_and_still_authorized(
    tmp_path, monkeypatch
) -> None:
    app, engine, settings = await _app_with_token(tmp_path, ["health:read", "health:write"])
    with respx.mock:
        respx.get(MEDICAL_URL).mock(return_value=httpx.Response(200, json=_medical()))
        attach = respx.post(f"{MEDICAL_URL}/photos")
        async with app.router.lifespan_context(app), _client(app, settings) as client:
            upload = await _medical_ticket(client)
            missing = await client.put("/uploads", content=JPEG)
            mcp_token = await client.put(
                "/uploads", content=JPEG, headers={"Authorization": "Bearer access"}
            )
            ticket = upload["headers"]["Authorization"]
            tampered = await client.put(
                "/uploads", content=JPEG, headers={"Authorization": ticket[:-4] + "AAAA"}
            )
            later = now() + timedelta(minutes=16)
            with monkeypatch.context() as patch:
                patch.setattr("meo_mcp.meo_api.now", lambda: later)
                expired = await _put(client, upload, JPEG)
            async with engine.begin() as connection:
                await connection.execute(update(Grant).values(revoked_at=now()))
            revoked = await _put(client, upload, JPEG)

    assert [r.status_code for r in (missing, mcp_token, tampered, expired, revoked)] == [401] * 5
    assert missing.json()["error"]["code"] == "upload_ticket_invalid"
    assert mcp_token.json()["error"]["code"] == "upload_ticket_invalid"
    assert tampered.json()["error"]["code"] == "upload_ticket_invalid"
    assert expired.json()["error"]["code"] == "upload_ticket_expired"
    assert revoked.json()["error"]["code"] == "authorization_inactive"
    assert not attach.called
    await engine.dispose()


@pytest.mark.asyncio
async def test_create_upload_needs_the_write_scope(tmp_path) -> None:
    app, engine, settings = await _app_with_token(tmp_path, ["health:read"])
    with respx.mock:
        respx.get(MEDICAL_URL).mock(return_value=httpx.Response(200, json=_medical()))
        async with app.router.lifespan_context(app), _client(app, settings) as client:
            result = await _call(
                client,
                "create_medical_record_photo_upload",
                {"pet_id": 7, "record_id": 41, "base_version": "m1", "idempotency_key": "k"},
            )

    assert result["isError"] is True
    assert result["structuredContent"]["error"]["code"] == "scope_required"
    await engine.dispose()


@pytest.mark.asyncio
async def test_upload_body_may_reach_ten_mib_but_not_more(tmp_path) -> None:
    app, engine, settings = await _app_with_token(tmp_path, ["health:read", "health:write"])
    with respx.mock:
        respx.get(MEDICAL_URL).mock(return_value=httpx.Response(200, json=_medical()))
        attach = respx.post(f"{MEDICAL_URL}/photos")
        async with app.router.lifespan_context(app), _client(app, settings) as client:
            upload = await _medical_ticket(client)
            too_big = await _put(client, upload, JPEG + b"\x00" * (10 * 1024 * 1024))

    assert too_big.status_code == 413
    assert too_big.json()["error"]["code"] == "request_too_large"
    assert not attach.called
    await engine.dispose()


@pytest.mark.asyncio
async def test_local_pdf_receipt_upload(tmp_path) -> None:
    app, engine, settings = await _app_with_token(tmp_path, ["finance:read", "finance:write"])
    url = "https://app.example.com/api/ledgers/11/transactions/31"

    def transaction(has_receipt: bool) -> dict:
        return {
            "data": {
                "id": 31,
                "ledger_id": 11,
                "account_id": 7,
                "type": "expense",
                "amount": "4.25",
                "amount_minor": 425,
                "occurred_on": "2026-11-05",
                "has_receipt": has_receipt,
                "updated_at": "t1",
            }
        }

    with respx.mock:
        respx.get(url).mock(
            side_effect=[
                httpx.Response(200, json=transaction(False)),
                httpx.Response(200, json=transaction(False)),
                httpx.Response(200, json=transaction(True)),
            ]
        )
        attach = respx.post(f"{url}/receipt").mock(
            return_value=httpx.Response(201, json={"data": True})
        )
        async with app.router.lifespan_context(app), _client(app, settings) as client:
            created = await _call(
                client,
                "create_ledger_transaction_receipt_upload",
                {
                    "ledger_id": 11,
                    "transaction_id": 31,
                    "expected_has_receipt": False,
                    "base_version": "t1",
                    "idempotency_key": "receipt-1",
                },
            )
            upload = created["structuredContent"]["upload"]
            response = await _put(client, upload, PDF)

    assert "application/pdf" in upload["accepted_content_types"]
    assert response.status_code == 200, response.text
    assert response.json()["transaction"]["has_receipt"] is True
    request = attach.calls[0].request
    assert re.search(rb'filename="receipt-[0-9a-f]{16}\.pdf"', request.content)
    assert b'name="expected_has_receipt"\r\n\r\n0' in request.content
    assert json.loads(created["content"][0]["text"])["kind"] == "ledger_transaction_receipt"
    await engine.dispose()


@pytest.mark.asyncio
async def test_upload_exact_retry_replays_and_a_different_file_conflicts(tmp_path) -> None:
    app, engine, settings = await _app_with_token(tmp_path, ["health:read", "health:write"])
    with respx.mock:
        respx.get(MEDICAL_URL).mock(
            side_effect=[httpx.Response(200, json=_medical())]
            + [httpx.Response(200, json=_medical([PHOTO]))] * 2
            + [httpx.Response(200, json=_medical([PHOTO]))] * 2
            + [httpx.Response(200, json=_medical([PHOTO]))]
        )
        attach = respx.post(f"{MEDICAL_URL}/photos").mock(
            side_effect=[
                httpx.Response(200, json=_medical([PHOTO])),
                httpx.Response(200, json=_medical([PHOTO])),
                httpx.Response(
                    409,
                    json={"data": {"code": "idempotency_conflict"}},
                ),
            ]
        )
        async with app.router.lifespan_context(app), _client(app, settings) as client:
            upload = await _medical_ticket(client)
            first = await _put(client, upload, JPEG)
            retry = await _put(client, upload, JPEG)
            other = await _put(client, upload, JPEG + b"\x01")

    assert first.status_code == 200, first.text
    assert retry.status_code == 200, retry.text
    assert retry.json()["photo"]["id"] == first.json()["photo"]["id"] == 61
    assert other.status_code == 409, other.text
    assert other.json()["error"]["code"] == "idempotency_conflict"
    keys = {call.request.headers["Idempotency-Key"] for call in attach.calls}
    assert keys == {"xray-1"}
    await engine.dispose()
