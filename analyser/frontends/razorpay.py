"""Razorpay Payment Links: make a link for one person, and ask whether it was paid.

The bot asks Razorpay (polling) instead of receiving webhooks, so the server needs no public address.
Docs: https://razorpay.com/docs/api/payments/payment-links/  (amounts are in paise; test mode allows
only 30 links per business, so the bot reuses a person's open link).
"""
from __future__ import annotations

import re
from dataclasses import dataclass

import httpx

API = "https://api.razorpay.com/v1"
LINK_ID = re.compile(r"plink_[A-Za-z0-9]{1,40}")


class RazorpayError(Exception):
    """Razorpay could not be reached or refused the call. The message never holds the key secret."""


@dataclass(frozen=True)
class PaymentLink:
    id: str
    short_url: str
    status: str  # created, partially_paid, paid, expired, cancelled
    amount: int  # paise
    amount_paid: int

    @property
    def paid(self) -> bool:
        return self.status == "paid" and self.amount_paid >= self.amount

    @property
    def closed(self) -> bool:
        return self.status in ("expired", "cancelled")


class Razorpay:
    def __init__(self, key_id: str, key_secret: str, transport: httpx.AsyncBaseTransport | None = None):
        self._auth = (key_id, key_secret)
        self._transport = transport
        self.test_mode = key_id.startswith("rzp_test_")

    async def _call(self, method: str, path: str, body: dict | None = None) -> dict:
        try:
            async with httpx.AsyncClient(base_url=API, auth=self._auth, timeout=20,
                                         transport=self._transport) as http:
                r = await http.request(method, path, json=body)
        except httpx.HTTPError as e:
            raise RazorpayError(f"Razorpay unreachable: {type(e).__name__}") from None
        if r.status_code >= 400:
            try:
                why = r.json().get("error", {}).get("description", "")
            except ValueError:
                why = ""
            raise RazorpayError(f"Razorpay said {r.status_code}: {why}".strip())
        return r.json()

    @staticmethod
    def _link(d: dict) -> PaymentLink:
        return PaymentLink(id=d["id"], short_url=d.get("short_url", ""), status=d.get("status", ""),
                           amount=int(d.get("amount") or 0), amount_paid=int(d.get("amount_paid") or 0))

    async def create_link(self, *, amount_paise: int, description: str, reference_id: str,
                          expire_by: int, notes: dict[str, str]) -> PaymentLink:
        body = {"amount": amount_paise, "currency": "INR", "accept_partial": False,
                "description": description, "reference_id": reference_id, "expire_by": expire_by,
                "notify": {"sms": False, "email": False}, "reminder_enable": False, "notes": notes}
        return self._link(await self._call("POST", "/payment_links", body))

    async def cancel_link(self, link_id: str) -> PaymentLink:
        """Close an unpaid link so it can no longer be paid. Razorpay refuses once it is paid."""
        if not LINK_ID.fullmatch(link_id):
            raise RazorpayError("not a payment link id")
        return self._link(await self._call("POST", f"/payment_links/{link_id}/cancel"))

    async def fetch_link(self, link_id: str) -> PaymentLink:
        if not LINK_ID.fullmatch(link_id):
            raise RazorpayError("not a payment link id")
        return self._link(await self._call("GET", f"/payment_links/{link_id}"))
