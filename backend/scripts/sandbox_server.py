"""LOCAL SANDBOX TESTING ONLY: run the API with one deliberate PayPal fault. Never deploy this.

  SANDBOX_FAULT=<name> python -m scripts.sandbox_server

  decline       capture is sent with PayPal's negative-testing header, so PayPal itself answers INSTRUMENT_DECLINED
  lost_capture  PayPal really captures, then the response is thrown away (simulated timeout)
  lookup_down   order, capture and refund lookups fail with a simulated 503

The last two faults are injected on this machine; they are not PayPal behaviour.
"""
import json
import os

import httpx
import uvicorn

from app.core.config import PAYPAL_URLS, get_settings
from app.payments import paypal

FAULTS = ("decline", "lost_capture", "lookup_down")


class FaultTransport(httpx.BaseTransport):
    def __init__(self, fault: str, inner: httpx.BaseTransport | None = None):
        self.fault, self.inner = fault, inner or httpx.HTTPTransport()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        capture = request.method == "POST" and path.endswith("/capture")
        if self.fault == "lookup_down" and request.method == "GET":
            return httpx.Response(503, json={}, request=request)
        if self.fault == "decline" and capture:
            request.headers["PayPal-Mock-Response"] = json.dumps({"mock_application_codes": "INSTRUMENT_DECLINED"})
        response = self.inner.handle_request(request)
        if self.fault == "lost_capture" and capture:
            response.read()
            raise httpx.ReadTimeout("simulated: response lost after PayPal processed the capture", request=request)
        return response


def install(fault: str) -> None:
    s = get_settings()
    if s.paypal_env != "sandbox" or s.paypal_base_url != PAYPAL_URLS["sandbox"]:
        raise SystemExit("Refusing to inject faults outside the PayPal sandbox.")
    if fault not in FAULTS:
        raise SystemExit(f"SANDBOX_FAULT must be one of {', '.join(FAULTS)}")
    transport = FaultTransport(fault)
    paypal.get_client = lambda: paypal.PayPalClient(transport=transport)


if __name__ == "__main__":
    install(os.environ.get("SANDBOX_FAULT", ""))
    from app.main import app

    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("PORT", "8000")))
