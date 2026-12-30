from tests.test_security_and_integrations import pay_flow


def _captured(ctx):
    p, order = pay_flow(ctx)
    oid = order.json()["paypal_order_id"]
    assert ctx.c.post("/api/payments/capture", headers=ctx.h, json={"paypal_order_id": oid}).status_code == 200
    return p, f"CAP{oid}"


def _event(eid, capture_id, etype="PAYMENT.CAPTURE.REFUNDED"):
    return {"id": eid, "event_type": etype, "resource": {"id": f"REFUND-{eid}", "links": [
        {"rel": "up", "href": f"https://api-m.sandbox.paypal.com/v2/payments/captures/{capture_id}"}]}}


def _status(ctx, p):
    return ctx.c.get(f"/api/transactions/{p['id']}", headers=ctx.h).json()["payment_status"]


def test_partial_then_full_refund_then_reversal_never_goes_backwards(ctx, fake_pp):
    p, cap = _captured(ctx)
    send = lambda e: ctx.c.post("/api/payments/webhook", json=e)
    fake_pp.refund_status = "PARTIALLY_REFUNDED"
    assert send(_event("WH-1", cap)).status_code == 200 and _status(ctx, p) == "PARTIALLY_REFUNDED"
    fake_pp.refund_status = "REFUNDED"
    assert send(_event("WH-2", cap)).status_code == 200 and _status(ctx, p) == "REFUNDED"
    assert send(_event("WH-3", cap, "PAYMENT.CAPTURE.REVERSED")).status_code == 200
    assert send(_event("WH-4", cap)).status_code == 200 and _status(ctx, p) == "REVERSED"


def test_refund_for_unknown_capture_is_redelivered(ctx, fake_pp):
    for _ in range(2):  # not stored as processed, so it is never "duplicate_ignored"
        assert ctx.c.post("/api/payments/webhook", json=_event("WH-9", "NOPE")).status_code == 503 