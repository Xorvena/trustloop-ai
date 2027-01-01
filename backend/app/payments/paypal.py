"""PayPal REST client (OAuth 2.0 + Orders v2 + webhook signature verification). Backend-only: the secret never leaves here.

Endpoints used (PayPal REST, sandbox base https://api-m.sandbox.paypal.com):
  POST /v1/oauth2/token                          client_credentials
  POST /v2/checkout/orders                       create order (intent CAPTURE), PayPal-Request-Id for idempotency
  POST /v2/checkout/orders/{id}/capture          capture approved order, PayPal-Request-Id for idempotency
  GET  /v2/checkout/orders/{id}                  look up an order to reconcile an uncertain capture
  GET  /v2/payments/captures/{id}                 capture status (also reflects refunds)
  GET  /v2/payments/refunds/{id}                  one refund (there is no "list the refunds of a capture" call)
  POST /v1/notifications/verify-webhook-signature  verify webhook authenticity
"""
import json
import time
from decimal import Decimal

import httpx

from app.core.config import get_settings
from app.core.errors import ServiceError


class PayPalError(Exception):
    def __init__(self, status: int, body: dict | str):
        super().__init__(f"PayPal HTTP {status}")
        self.status, self.body = status, body

    @property
    def issues(self) -> list[str]:
        if isinstance(self.body, dict):
            return [d.get("issue", "") for d in self.body.get("details", [])]
        return []


class PayPalNotSent(PayPalError):
    """The request never left this server (no access token), so nothing can have happened at PayPal."""


class VerificationUnavailable(Exception):
    """PayPal could not tell us whether a webhook is genuine. Retryable; NOT the same as an invalid signature."""


class PayPalClient:
    def __init__(self, transport: httpx.BaseTransport | None = None):
        s = get_settings()
        if not (s.paypal_client_id and s.paypal_client_secret):
            raise ServiceError(503, "paypal_not_configured", "PayPal sandbox credentials are not configured on the server.")
        self._s = s
        self._http = httpx.Client(base_url=s.paypal_base_url, timeout=20.0, transport=transport)
        self._token: str | None = None
        self._exp = 0.0

    def _auth(self) -> str:
        if self._token and time.time() < self._exp - 30:
            return self._token
        try:
            r = self._http.post("/v1/oauth2/token", data={"grant_type": "client_credentials"},
                                auth=(self._s.paypal_client_id, self._s.paypal_client_secret))
            if r.status_code != 200:
                raise PayPalNotSent(r.status_code, "oauth failed")
            j = r.json()
            self._token, self._exp = j["access_token"], time.time() + int(j.get("expires_in", 300))
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            raise PayPalNotSent(0, f"oauth failed: {type(exc).__name__}") from exc
        return self._token

    def _req(self, method: str, path: str, *, json: dict | None = None, request_id: str | None = None,
             extra_headers: dict | None = None, content: bytes | None = None) -> dict:
        headers = {"Authorization": f"Bearer {self._auth()}", "Content-Type": "application/json", **(extra_headers or {})}
        if request_id:
            headers["PayPal-Request-Id"] = request_id
        try:
            r = self._http.request(method, path, json=json, content=content, headers=headers)
        except httpx.HTTPError as exc:
            raise PayPalError(0, f"network error: {type(exc).__name__}") from exc
        try:
            body = r.json() if r.content else {}
        except ValueError as exc:
            raise PayPalError(r.status_code, "unreadable response") from exc
        if r.status_code >= 400:
            raise PayPalError(r.status_code, body)
        return body

    def create_order(self, *, reference_id: str, amount: Decimal, currency: str, description: str, request_id: str) -> dict:
        # NOTE: no `payment_source`. An order created with payment_source.paypal is restricted to the PayPal wallet, which breaks the
        # "Debit or Credit Card" button of the JS SDK. `application_context` is funding-agnostic.
        payload = {"intent": "CAPTURE", "purchase_units": [{
            "reference_id": reference_id, "custom_id": reference_id, "description": description[:127],
            "amount": {"currency_code": currency, "value": f"{amount:.2f}"}}],
            "application_context": {"shipping_preference": "NO_SHIPPING", "user_action": "PAY_NOW"}}
        return self._req("POST", "/v2/checkout/orders", json=payload, request_id=request_id)

    def capture_order(self, order_id: str, request_id: str) -> dict:
        return self._req("POST", f"/v2/checkout/orders/{order_id}/capture", json={}, request_id=request_id,
                         extra_headers={"Prefer": "return=representation"})

    def get_order(self, order_id: str) -> dict:
        return self._req("GET", f"/v2/checkout/orders/{order_id}")

    def get_capture(self, capture_id: str) -> dict:
        return self._req("GET", f"/v2/payments/captures/{capture_id}")

    def get_refund(self, refund_id: str) -> dict:
        return self._req("GET", f"/v2/payments/refunds/{refund_id}")

    def verify_webhook(self, headers: dict, raw_event: bytes) -> bool:
        """`raw_event` is the exact request body (already known to be one JSON object). It is embedded byte for byte: re-serialising
        it could change what PayPal signed. False = PayPal says it is not genuine; VerificationUnavailable = could not ask."""
        h = {k.lower(): v for k, v in headers.items()}
        if not self._s.paypal_webhook_id:
            raise ServiceError(503, "webhook_not_configured", "PAYPAL_WEBHOOK_ID is not configured; refusing unverified webhooks.")
        try:
            fields = {"auth_algo": h["paypal-auth-algo"], "cert_url": h["paypal-cert-url"], "transmission_id": h["paypal-transmission-id"],
                      "transmission_sig": h["paypal-transmission-sig"], "transmission_time": h["paypal-transmission-time"],
                      "webhook_id": self._s.paypal_webhook_id}
        except KeyError:
            return False
        body = json.dumps(fields).encode()[:-1] + b', "webhook_event": ' + raw_event + b"}"
        try:
            result = self._req("POST", "/v1/notifications/verify-webhook-signature", content=body)
        except PayPalError as exc:
            if exc.status in (400, 422) and not isinstance(exc, PayPalNotSent):
                return False  # PayPal rejected the signature data itself
            raise VerificationUnavailable(f"HTTP {exc.status}") from exc
        status = result.get("verification_status")
        if status not in ("SUCCESS", "FAILURE"):
            raise VerificationUnavailable("unexpected verification response")
        return status == "SUCCESS"


def get_client() -> PayPalClient:  # overridable in tests via dependency/monkeypatch
    return PayPalClient()
