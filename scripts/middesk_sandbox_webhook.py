"""Expose and register only the QC Middesk sandbox webhook for local testing."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import ipaddress
import os
import re
from getpass import getpass
from pathlib import Path
from secrets import token_hex
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, UUID, uuid5

import httpx
from fastapi import FastAPI, Request, Response

WEBHOOK_PATH = "/api/v1/webhooks/middesk/sandbox"
EVENTS = ("business.created", "business.updated", "order.updated", "tin.retried")
MIDDESK_SANDBOX_URL = "https://api-sandbox.middesk.com/v1"
BACKEND = "http://127.0.0.1:8184"
GATEWAY_PORT = 8766
MAX_BODY = 1_000_000
ENV_PATH = Path(__file__).resolve().parents[1] / ".env"
DATABASE_URL = "postgresql+asyncpg://qc:qc@127.0.0.1:55484/qc_middesk_sandbox"
DATABASE_URL_SYNC = "postgresql+psycopg://qc:qc@127.0.0.1:55484/qc_middesk_sandbox"
OPERATOR_EMAIL = "middesk-operator@example.test"
FIXTURE_EMAIL = "middesk-fixture@example.com"
FILE_NAME = "Middesk Sandbox Test"
FIXTURE_PROFILE_ID = uuid5(NAMESPACE_URL, "qc-middesk-sandbox/profile")


def configure() -> None:
    if ENV_PATH.exists():
        raise ValueError(f"{ENV_PATH} already exists. Edit the Middesk sandbox fields there.")
    api_key = getpass("Middesk test API key (mk_test…): ").strip()
    if not re.fullmatch(r"mk_test_[A-Za-z0-9_-]{4,}", api_key):
        raise ValueError("Enter a Middesk test API key from the sandbox credentials page.")

    with ENV_PATH.open("x", encoding="utf-8") as env:
        env.write(
            f"DATABASE_URL={DATABASE_URL}\n"
            f"DATABASE_URL_SYNC={DATABASE_URL_SYNC}\n"
            "MIDDESK_SANDBOX_ENABLED=true\n"
            f"MIDDESK_SANDBOX_PROFILE_IDS={FIXTURE_PROFILE_ID}\n"
            f"MIDDESK_SANDBOX_API_KEY={api_key}\n"
            f"MIDDESK_SANDBOX_WEBHOOK_SECRET={token_hex(32)}\n"
            "EMAIL_MARKETING_ENABLED=false\n"
            "RESOURCE_NURTURE_ENABLED=false\n"
            "BEDROCK_ENABLED=false\n"
        )
    print(f"Sandbox configuration saved in {ENV_PATH}")


async def seed() -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.enums import Role
    from app.models import ApplicationProfile, Bucket, Client, PublicUnderwritingIntake, User
    from app.models.legal_acceptance import LegalAcceptance
    from app.services.user_acknowledgment import current_versions, is_current

    def fixture_id(name: str) -> UUID:
        return uuid5(NAMESPACE_URL, f"qc-middesk-sandbox/{name}")

    engine = create_async_engine(DATABASE_URL)
    try:
        async with async_sessionmaker(engine)() as db, db.begin():
            intake_id = fixture_id("intake")
            prior_intake = await db.get(PublicUnderwritingIntake, intake_id)
            if prior_intake is None:
                owner = User(
                    id=fixture_id("operator"),
                    email=OPERATOR_EMAIL,
                    name="Sandbox Operator",
                    role=Role.SUPER_ADMIN,
                    phone="+12025550100",
                )
                client = Client(id=fixture_id("client"), name=FILE_NAME, email=FIXTURE_EMAIL)
                bucket = Bucket(
                    id=fixture_id("bucket"),
                    name=FILE_NAME,
                    client_name=FILE_NAME,
                    bucket_type="main_street_intake",
                    created_by_id=owner.id,
                )
                intake = PublicUnderwritingIntake(
                    id=intake_id,
                    client_id=client.id,
                    bucket_id=bucket.id,
                    token_hash=token_hex(32),
                    variant="main_street",
                    full_name=FILE_NAME,
                    email=client.email,
                    business_name=FILE_NAME,
                    status="collecting",
                    outcome_status="screening",
                    client_contact_suppressed=True,
                    source_kind="house",
                    assigned_underwriter_user_id=owner.id,
                )
                profile = ApplicationProfile(
                    id=FIXTURE_PROFILE_ID,
                    intake_id=intake.id,
                    client_id=client.id,
                    primary_bucket_id=bucket.id,
                    vertical="main_street",
                    underwriting_status="underwriting",
                )
                for row in (owner, client, bucket, intake, profile):
                    db.add(row)
                    await db.flush()
            else:
                owner = await db.get(User, fixture_id("operator"))
                if owner and owner.email == OPERATOR_EMAIL and not owner.phone:
                    owner.phone = "+12025550100"
                if prior_intake.email == "middesk-fixture@example.test":
                    prior_intake.email = FIXTURE_EMAIL
                client = await db.get(Client, fixture_id("client"))
                if client and client.email == "middesk-fixture@example.test":
                    client.email = FIXTURE_EMAIL
            # Give only the fictional operator a marked onboarding fixture.
            acknowledgment = await db.get(LegalAcceptance, fixture_id("local-qa-acknowledgment"))
            if not is_current(acknowledgment):
                if acknowledgment:
                    for field, value in current_versions().items():
                        setattr(acknowledgment, field, value)
                else:
                    db.add(
                        LegalAcceptance(
                            id=fixture_id("local-qa-acknowledgment"),
                            user_id=fixture_id("operator"),
                            user_agent="QC synthetic localhost QA fixture",
                            **current_versions(),
                        )
                    )
    finally:
        await engine.dispose()
    print(f"Open http://127.0.0.1:3184/files/{intake_id}?section=evidence")


async def worker() -> None:
    from app.config import get_settings
    from app.services.middesk_monitoring import drain_due
    from app.services.middesk_sandbox import drain_pending
    from app.services.middesk_sandbox_client import configuration_error

    if get_settings().database_url != DATABASE_URL:
        raise ValueError(
            "The local worker requires the dedicated loopback Middesk sandbox database."
        )
    reason = configuration_error()
    if reason:
        raise ValueError(reason)
    print("Processing webhook receipts and due checks for the localhost sandbox. Ctrl+C to stop.", flush=True)
    loop = asyncio.get_running_loop()
    next_check = loop.time()
    while True:
        await drain_pending(poll_pending=False)
        if loop.time() >= next_check:
            await drain_due()
            next_check = loop.time() + 60
        await asyncio.sleep(3)


gateway = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)


@gateway.post(WEBHOOK_PATH)
async def forward_webhook(request: Request) -> Response:
    if request.url.query:
        return Response(status_code=400)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY:
            return Response(status_code=413)
        body.extend(chunk)
    headers = {"content-type": "application/json"}
    signature = request.headers.get("x-middesk-signature-256")
    if signature:
        headers["x-middesk-signature-256"] = signature
    try:
        async with httpx.AsyncClient(timeout=12, trust_env=False) as client:
            response = await client.post(
                BACKEND + WEBHOOK_PATH, content=bytes(body), headers=headers
            )
    except httpx.RequestError:
        return Response(status_code=503)
    # The upstream only returns receipt state. Suppress all error bodies.
    return Response(
        content=response.content if response.is_success else b"",
        media_type="application/json",
        status_code=response.status_code,
    )


def public_callback_url(value: str) -> str:
    url = urlsplit(value)
    host = url.hostname or ""
    if (
        url.scheme != "https"
        or url.path != WEBHOOK_PATH
        or url.query
        or url.fragment
        or url.username
        or url.password
        or url.port not in (None, 443)
        or "." not in host
        or host.endswith((".localhost", ".local", ".internal"))
    ):
        raise ValueError(f"Use the public HTTPS URL ending in {WEBHOOK_PATH}.")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return value
    raise ValueError("Use the public HTTPS hostname for the callback.")


def probe(client: httpx.Client, url: str, secret: str) -> None:
    body = b'{"object":"event","id":"sandbox-probe","type":"qc.sandbox_probe","data":{"object":{}}}'
    headers = {"Content-Type": "application/json"}
    unsigned = client.post(url, content=body, headers=headers)
    if unsigned.status_code != 403:
        raise ValueError(
            f"The unsigned callback probe expected HTTP 403 and received {unsigned.status_code}."
        )
    headers["X-Middesk-Signature-256"] = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    signed = client.post(url, content=body, headers=headers)
    if signed.status_code != 200 or signed.json() != {"received": True, "ignored": True}:
        raise ValueError(
            "The signed callback probe did not reach the configured QC sandbox receiver."
        )


def register(url: str) -> None:
    from dotenv import dotenv_values

    values = {**dotenv_values(ENV_PATH), **os.environ}
    key = values.get("MIDDESK_SANDBOX_API_KEY") or ""
    secret = values.get("MIDDESK_SANDBOX_WEBHOOK_SECRET") or ""
    if not re.fullmatch(r"mk_test_[A-Za-z0-9_-]{4,}", key) or len(secret) < 32:
        raise ValueError(
            "Run configure first and restart the QC sandbox backend with those settings."
        )

    callback = public_callback_url(url)
    with httpx.Client(timeout=15, trust_env=False) as client:
        probe(client, callback, secret)
        auth = {"Authorization": f"Bearer {key}"}
        for page in range(1, 101):
            listing = client.get(
                f"{MIDDESK_SANDBOX_URL}/webhooks",
                headers=auth,
                params={"page": page, "per_page": 100},
            )
            if listing.status_code != 200:
                raise ValueError(
                    f"Middesk sandbox could not list webhooks (HTTP {listing.status_code})."
                )
            hooks = listing.json()["data"]
            for hook in hooks:
                if hook.get("url") == callback:
                    if hook.get("disabled_at") or set(hook.get("enabled_events", [])) != set(
                        EVENTS
                    ):
                        raise ValueError(
                            "This URL already exists with different settings. Review it in Middesk sandbox."
                        )
                    print(
                        f"Existing sandbox webhook {hook['id']}. Confirm its first signed delivery in QC."
                    )
                    return
            if len(hooks) < 100:
                break
        else:
            raise ValueError("Could not check all sandbox webhooks for a duplicate URL.")

        result = client.post(
            f"{MIDDESK_SANDBOX_URL}/webhooks",
            headers=auth,
            json={
                "url": callback,
                "enabled_events": list(EVENTS),
                "secret": secret,
                "include": "identifiers",
            },
        )
        if result.status_code != 201:
            raise ValueError(
                f"Middesk sandbox did not register the webhook (HTTP {result.status_code})."
            )
        hook_id = result.json()["id"]
        print(f"Registered sandbox webhook {hook_id} at {callback}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "configure", help="Enter the test API key without echo and generate a webhook secret"
    )
    commands.add_parser("seed", help="Create the fictional test file in the loopback sandbox DB")
    commands.add_parser(
        "worker", help="Process only Middesk events in the dedicated local sandbox DB"
    )
    commands.add_parser(
        "serve", help="Run the loopback proxy that accepts only the sandbox callback"
    )
    registration = commands.add_parser(
        "register", help="Probe and register the public Middesk sandbox callback"
    )
    registration.add_argument("https_callback")
    args = parser.parse_args()
    try:
        if args.command == "configure":
            configure()
        elif args.command == "seed":
            asyncio.run(seed())
        elif args.command == "worker":
            asyncio.run(worker())
        elif args.command == "serve":
            import uvicorn

            uvicorn.run(gateway, host="127.0.0.1", port=GATEWAY_PORT, access_log=False)
        else:
            register(args.https_callback)
    except (ValueError, OSError, KeyError) as exc:
        parser.exit(1, f"Sandbox setup stopped: {exc}\n")
    except httpx.RequestError:
        parser.exit(
            1, "Sandbox setup stopped because the callback or Middesk sandbox was unreachable.\n"
        )


if __name__ == "__main__":
    main()
