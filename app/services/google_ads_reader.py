"""Google Ads REST v26 reporting only. No mutations, arbitrary GAQL or client URLs."""

import json
import re
from datetime import date
from types import SimpleNamespace

import httpx
from google.oauth2 import service_account

_TOKEN = "https://oauth2.googleapis.com/token"
_SCOPE = "https://www.googleapis.com/auth/adwords"
_METRICS = "metrics.cost_micros, metrics.clicks, metrics.impressions"
_CUSTOMER = "customer.id, customer.time_zone, customer.currency_code"
_QUERIES = {
    "control": (
        f"{_CUSTOMER}, customer.tracking_url_template, customer.final_url_suffix",
        "customer",
    ),
    "daily": (f"{_CUSTOMER}, segments.date", "customer"),
    "campaign": (
        "customer.id, segments.date, campaign.id, campaign.advertising_channel_type, "
        "campaign.final_url_suffix, campaign.tracking_url_template",
        "campaign",
    ),
    "ads": (
        "customer.id, segments.date, campaign.id, ad_group.id, ad_group.final_url_suffix, "
        "ad_group.tracking_url_template, ad_group_ad.ad.id, ad_group_ad.ad.final_urls, "
        "ad_group_ad.ad.final_mobile_urls, ad_group_ad.ad.final_url_suffix, "
        "ad_group_ad.ad.tracking_url_template",
        "ad_group_ad",
    ),
}


class Unavailable(Exception):
    """Static diagnostics only. Never include OAuth or API response bodies."""


def require(condition):
    if not condition:
        raise Unavailable


def _object(items):
    obj = dict(items)
    require(len(obj) == len(items))
    return obj


def _post(client, url, limit, **kwargs):
    with client.stream("POST", url, **kwargs) as response:
        if response.status_code in (401, 403):
            raise Unavailable("access")
        if response.status_code == 429:
            raise Unavailable("quota")
        require(response.status_code == 200)
        content = bytearray()
        for chunk in response.iter_bytes():
            require(len(content) + len(chunk) <= limit)
            content.extend(chunk)
        return bytes(content)


def _token(client, config):
    # Pin the identity and the OAuth endpoint independently of JSON key contents.
    # Do not load user, delegated, external account, or arbitrary endpoint configs.
    email = config.google_ads_service_account_email
    require(re.fullmatch(r"[a-z0-9-]+@[a-z0-9-]+\.iam\.gserviceaccount\.com", email))
    raw = config.google_ads_service_account_json.get_secret_value()
    require(0 < len(raw) <= 32_768)
    key = json.loads(raw, object_pairs_hook=_object)
    require(key["type"] == "service_account" and key["client_email"] == email)
    require(
        key["token_uri"] == _TOKEN
        and key.get("universe_domain", "googleapis.com") == "googleapis.com"
    )
    creds = service_account.Credentials.from_service_account_info(
        {
            field: key[field]
            for field in ("type", "client_email", "token_uri", "private_key_id", "private_key")
        },
        scopes=[_SCOPE],
    )

    def exchange(url, method, body, headers, **kwargs):
        require(method == "POST" and url == _TOKEN)
        data = _post(client, _TOKEN, 65536, content=body, headers=headers)
        return SimpleNamespace(status=200, data=data, headers={})

    creds.refresh(exchange)
    require(isinstance(creds.token, str) and 0 < len(creds.token) < 16384)
    return creds.token


def _rows(client, account, auth, report, start, end):
    require(re.fullmatch(r"[0-9]{10}", account) and int(account))
    require(type(start) is date and type(end) is date and start <= end)
    fields, resource = _QUERIES[report]
    query = (
        f"SELECT {fields}, {_METRICS} FROM {resource} "
        f"WHERE segments.date BETWEEN '{start.isoformat()}' AND '{end.isoformat()}'"
    )
    if report == "ads":
        query += " AND campaign.advertising_channel_type = 'SEARCH'"
    body = {"query": query}
    url = f"https://googleads.googleapis.com/v26/customers/{account}/googleAds:search"
    rows, pages = [], set()
    while True:
        raw = _post(client, url, 24_000_000, json=body, headers={"Authorization": "Bearer " + auth})
        page = json.loads(raw, object_pairs_hook=_object)
        require(isinstance(page, dict) and "error" not in page)
        batch = page.get("results", [])
        require(isinstance(batch, list) and len(batch) <= 10_000)
        for row in batch:
            require(row["customer"]["id"] == account)
        rows.extend(batch)
        require(len(rows) <= 50_000)
        token = page.get("nextPageToken")
        if not token:
            return rows
        require(
            isinstance(token, str) and len(token) <= 8192 and token not in pages and len(pages) < 10
        )
        pages.add(token)
        body["pageToken"] = token


def _customer(rows):
    require(len(rows) == 1)
    customer = rows[0]["customer"]
    require(customer["timeZone"] == "America/New_York" and customer["currencyCode"] == "USD")
    return rows[0]


def fetch_reports(config, start, end):
    """One coherent pull. Segmentation omits zero-only days, so request explicit controls."""
    account = config.google_ads_customer_id
    require(re.fullmatch(r"[0-9]{10}", account) and int(account))
    with httpx.Client(timeout=20, follow_redirects=False, trust_env=False) as client:
        auth = _token(client, config)

        def report(name, first=start, last=end):
            return _rows(client, account, auth, name, first, last)

        control = _customer(report("control"))
        daily = report("daily")
        campaigns = report("campaign")
        ads = report("ads")
        observed = {row["segments"]["date"] for row in daily}
        for ordinal in range(start.toordinal(), end.toordinal() + 1):
            day = date.fromordinal(ordinal)
            if day.isoformat() not in observed:
                # No inferred zero from an absent row. The unsegmented single-day
                # customer query must explicitly report all three native metrics.
                row = _customer(report("control", day, day))
                daily.append({**row, "segments": {"date": day.isoformat()}})
        return control, daily, campaigns, ads
