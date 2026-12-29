"""Per-attempt EC2 identity for private drafts. Never cache or persist either token."""

import asyncio
import json
import logging
import os
import re
from contextlib import closing
from datetime import UTC, datetime, timedelta

import boto3
import httpx
from botocore.config import Config
from botocore.exceptions import ClientError
from botocore.loaders import Loader
from botocore.session import Session
from botocore.utils import METADATA_BASE_URL, InstanceMetadataFetcher, get_environ_proxies
from pydantic import SecretStr

from app.services.concierge.claude_api import Decision

_REGION = "us-east-1"
_AUDIENCE = "https://api.anthropic.com"
_IDS = {
    "federation_rule_id": r"fdrl_[A-Za-z0-9_-]{1,100}",
    "organization_id": r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}",
    "service_account_id": r"svac_[A-Za-z0-9_-]{1,100}",
    "workspace_id": r"wrkspc_[A-Za-z0-9_-]{1,100}",
}
_UNAVAILABLE = Decision("", 0, "unavailable")
_INVALID = Decision("", 0, "invalid_auth")


def target(cfg) -> dict[str, str] | None:
    """Only validated, non-secret routing IDs may enter the exchange."""
    if not getattr(cfg, "concierge_claude_wif_enabled", False):
        return None
    if getattr(cfg, "concierge_claude_api_key", None):
        return None
    ids = {k: getattr(cfg, "concierge_claude_wif_" + k, "") for k in _IDS}
    if all(type(v) is str and re.fullmatch(_IDS[k], v) for k, v in ids.items()):
        return ids
    return None


def configured(cfg) -> bool:
    """Static grant check only. Reading budget health must never contact a provider."""
    if getattr(cfg, "concierge_claude_wif_enabled", False):
        return target(cfg) is not None
    if any(getattr(cfg, "concierge_claude_wif_" + k, "") for k in _IDS):
        return False  # Partial or mixed setup must not silently use an old key.
    key = getattr(cfg, "concierge_claude_api_key", None)
    value = key.get_secret_value() if isinstance(key, SecretStr) else ""
    return 0 < len(value) <= 512 and all("!" <= ch <= "~" for ch in value)


def _assertion() -> str:
    # SDK debug logs can include raw STS responses. IMDS must never traverse a proxy.
    if any(
        logging.getLogger("botocore." + name).isEnabledFor(logging.DEBUG)
        for name in ("auth", "endpoint", "parsers", "utils")
    ) or get_environ_proxies(METADATA_BASE_URL):
        raise ValueError
    role = InstanceMetadataFetcher(
        timeout=1,
        num_attempts=1,
        base_url=METADATA_BASE_URL,
        config={"ec2_metadata_v1_disabled": True},
    ).retrieve_iam_role_credentials()
    if not all(role.get(k) for k in ("access_key", "secret_key", "token", "role_name")):
        raise ValueError

    # Use only IMDSv2 session credentials and the installed SDK service model.
    # A normal default session also consults user profiles and ~/.aws/models.
    session = Session()
    settings = session.get_component("config_store")
    for name, value in {
        "config_file": os.devnull,
        "credentials_file": os.devnull,
        "profile": None,
        "region": _REGION,
        "defaults_mode": "standard",
        "csm_enabled": False,
        "sts_regional_endpoints": "regional",
    }.items():
        settings.set_config_variable(name, value)
    session.register_component(
        "data_loader",
        Loader(extra_search_paths=[Loader.BUILTIN_DATA_PATH], include_default_search_paths=False),
    )
    aws = boto3.Session(
        botocore_session=session,
        aws_access_key_id=role["access_key"],
        aws_secret_access_key=role["secret_key"],
        aws_session_token=role["token"],
        region_name=_REGION,
    )
    client = aws.client(
        "sts",
        region_name=_REGION,
        endpoint_url="https://sts.us-east-1.amazonaws.com",
        verify=True,
        config=Config(
            signature_version="v4",
            connect_timeout=1,
            read_timeout=2,
            retries={"total_max_attempts": 1, "mode": "standard"},
            proxies={},
            ignore_configured_endpoint_urls=True,
            use_fips_endpoint=False,
            use_dualstack_endpoint=False,
        ),
    )
    with closing(client) as sts:
        response = sts.get_web_identity_token(
            Audience=[_AUDIENCE], SigningAlgorithm="RS256", DurationSeconds=900
        )
    jwt = response["WebIdentityToken"]
    if (
        not isinstance(jwt, str)
        or len(jwt) > 16_384
        or not re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", jwt)
        or response["Expiration"] <= datetime.now(UTC) + timedelta(seconds=10)
    ):
        raise ValueError
    return jwt


async def acquire(cfg) -> SecretStr | Decision:
    """One exchange per committed hold. Failure before inference costs zero."""
    ids = target(cfg)
    if not ids:
        return _INVALID
    try:
        async with asyncio.timeout(8):
            assertion = await asyncio.to_thread(_assertion)
            async with (
                httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=3) as client,
                client.stream(
                    "POST",
                    _AUDIENCE + "/v1/oauth/token",
                    headers={"accept-encoding": "identity"},
                    json={
                        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                        "assertion": assertion,
                        **ids,
                    },
                ) as response,
            ):
                if response.status_code in (400, 401, 403):
                    return _INVALID
                if response.status_code == 429:
                    return Decision("", 0, "limited")
                if (
                    response.status_code != 200
                    or response.headers.get("content-encoding", "identity").lower() != "identity"
                ):
                    return _UNAVAILABLE
                raw = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(raw) + len(chunk) > 16_384:
                        return _UNAVAILABLE
                    raw.extend(chunk)
                data = json.loads(raw)
                token = data["access_token"]
                if (
                    data["token_type"].lower() != "bearer"
                    or type(data["expires_in"]) is not int
                    or data["expires_in"] <= 10
                    or type(token) is not str
                    or not token
                    or token == assertion
                ):
                    return _UNAVAILABLE
                return SecretStr(token)
    except ClientError as error:
        if error.response.get("ResponseMetadata", {}).get("HTTPStatusCode") in (401, 403):
            return _INVALID
        return _UNAVAILABLE
    except Exception:
        # Never log or propagate SDK responses, token bodies, or exception text.
        return _UNAVAILABLE
