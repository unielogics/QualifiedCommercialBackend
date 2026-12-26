"""Prevent mutable API reads from being reused by browsers or proxies.

The UI owns short-lived state through React Query. HTTP caching underneath it
is harmful: a conversation can poll successfully while receiving the same old
response until the user reloads the page. Applying the rule at the API boundary
keeps every current and future message endpoint protected without relying on
each router author to remember a header.
"""

from __future__ import annotations


class PrivateApiCacheMiddleware:
    """Protect API reads and contact-bearing resource/application POST responses."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (
            scope.get("type") != "http"
            or (scope.get("method", "").upper() != "GET" and not scope.get("path", "").startswith(
                ("/api/v1/public/resources/", "/api/v1/public/business/")))
            or not scope.get("path", "").startswith("/api/v1")
        ):
            await self.app(scope, receive, send)
            return

        async def send_no_store(message):
            if (message.get("type") == "http.response.start"
                    and scope["path"].startswith("/api/v1/public/mail-assets/v1/")
                    and message.get("status") == 200
                    and (b"content-type", b"image/png") in message.get("headers", [])):
                # Immutable shared artwork carries no client data.
                await send(message)
                return
            if message.get("type") == "http.response.start":
                headers = [
                    (key, value)
                    for key, value in message.get("headers", [])
                    if key.lower() != b"cache-control"
                ]
                headers.append((b"cache-control", b"private, no-store"))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_no_store)
