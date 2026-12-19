"""The Razorpay client: the real request code, answered by a stand-in server (no network, no keys)."""
from __future__ import annotations

import asyncio
import base64
import json

import httpx
import pytest

from analyser.frontends.razorpay import Razorpay, RazorpayError


def client(handler, key_id="rzp_test_abc"):
    seen = []

    def record(request: httpx.Request):
        seen.append(request)
        return handler(request)
    return Razorpay(key_id, "s3cret", transport=httpx.MockTransport(record)), seen


def link_json(**over):
    body = {"id": "plink_X1", "short_url": "https://rzp.io/i/X1", "status": "created",
            "amount": 200000, "amount_paid": 0}
    body.update(over)
    return body


def test_creating_a_link_sends_paise_notes_and_auth():
    rp, seen = client(lambda r: httpx.Response(200, json=link_json()))
    link = asyncio.run(rp.create_link(amount_paise=200000, description="StatementSense, 30 days",
                                      reference_id="ss-5-1800000000", expire_by=1800086400,
                                      notes={"tg_id": "5"}))
    assert (link.id, link.short_url, link.status) == ("plink_X1", "https://rzp.io/i/X1", "created")
    req = seen[0]
    assert req.method == "POST" and str(req.url) == "https://api.razorpay.com/v1/payment_links"
    body = json.loads(req.content)
    assert body["amount"] == 200000 and body["currency"] == "INR" and body["notes"] == {"tg_id": "5"}
    assert body["reference_id"] == "ss-5-1800000000" and body["expire_by"] == 1800086400
    assert req.headers["authorization"] == "Basic " + base64.b64encode(b"rzp_test_abc:s3cret").decode()


def test_fetching_reads_status_and_amount_paid():
    rp, seen = client(lambda r: httpx.Response(200, json=link_json(status="paid", amount_paid=200000)))
    link = asyncio.run(rp.fetch_link("plink_X1"))
    assert link.paid and link.amount_paid == 200000
    assert seen[0].method == "GET" and str(seen[0].url).endswith("/payment_links/plink_X1")


def test_a_partly_paid_link_is_not_paid():
    rp, _ = client(lambda r: httpx.Response(200, json=link_json(status="partially_paid", amount_paid=100)))
    assert not asyncio.run(rp.fetch_link("plink_X1")).paid


def test_an_error_from_razorpay_is_raised_without_the_secret():
    rp, _ = client(lambda r: httpx.Response(400, json={"error": {"description": "amount should be minimum 100"}}))
    with pytest.raises(RazorpayError) as e:
        asyncio.run(rp.fetch_link("plink_X1"))
    assert "minimum 100" in str(e.value) and "s3cret" not in str(e.value)


def test_a_network_failure_is_a_razorpay_error():
    def boom(r):
        raise httpx.ConnectError("no route")
    rp, _ = client(boom)
    with pytest.raises(RazorpayError):
        asyncio.run(rp.fetch_link("plink_X1"))


def test_a_strange_link_id_is_never_put_in_the_url():
    rp, seen = client(lambda r: httpx.Response(200, json=link_json()))
    with pytest.raises(RazorpayError):
        asyncio.run(rp.fetch_link("../payments/pay_1"))
    assert not seen


def test_test_mode_is_known_from_the_key():
    assert Razorpay("rzp_test_abc", "s").test_mode and not Razorpay("rzp_live_abc", "s").test_mode


def test_cancelling_a_link_posts_to_its_cancel_address():
    rp, seen = client(lambda r: httpx.Response(200, json=link_json(status="cancelled")))
    link = asyncio.run(rp.cancel_link("plink_X1"))
    assert link.closed and seen[0].method == "POST" and str(seen[0].url).endswith("/payment_links/plink_X1/cancel")
    with pytest.raises(RazorpayError):
        asyncio.run(rp.cancel_link("../x"))
