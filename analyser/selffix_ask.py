"""Asking Claude for a self-fix (selffix.py) within the owner's limits: rupees and minutes for one statement.

The owner, 25 Dec 2026: Haiku first, with little money; what it leaves goes to Sonnet; never more than Rs 35 a statement.
A call is made only when even its worst price fits, so the limits are never passed, not by a rupee."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

from analyser.selffix import LimitReached

log = logging.getLogger(__name__)

HAIKU, BIGGER = "claude-haiku-5-5", "claude-sonnet-5-6"
HAIKU_INR = 5.0  # what Haiku may use of it
TOTAL_INR = 35.0  # the most one statement may cost, whoever answers
WAIT_SECONDS = 290  # the customer waits 5 minutes at most
HAIKU_SECONDS = 150  # so that Sonnet still has its turn (about 30 seconds a try)
SHORTEST_CALL = 25  # with less time than this left, no new call is started
RETRY_AFTER = 3  # seconds
USD_INR = 95.0  # on the high side, so the limits hold
MAX_OUT = {HAIKU: 16000, BIGGER: 12000}
LONG_PROMPT = 100_000  # tokens: Haiku costs five times as much above it


def price(model: str, tokens_in: int, tokens_out: int) -> float:
    """In rupees (platform.claude.com pricing page, 25 Dec 2026)."""
    a, b = (2.0, 10.0) if model == BIGGER else (0.5, 2.5) if tokens_in > LONG_PROMPT else (0.1, 0.5)
    return (tokens_in * a + tokens_out * b) / 1e6 * USD_INR


@dataclass
class Purse:
    """One statement's money and time. purse.ask and purse.bigger are what selffix.solve is given."""
    client: object
    clock: object = time.monotonic
    inr: float = 0.0
    by_model: dict = field(default_factory=dict)  # model -> [calls, rupees]
    started: float | None = None
    on_call: object = None  # called before each question: the customer is told that it takes longer
    sleep: object = time.sleep

    def ask(self, system: str, schema: dict, messages: list) -> str | None:
        return self._call(HAIKU, system, schema, messages)

    def bigger(self, system: str, schema: dict, messages: list) -> str | None:
        return self._call(BIGGER, system, schema, messages)

    @property
    def calls(self) -> int:
        return sum(n for n, _ in self.by_model.values())

    def _call(self, model: str, system: str, schema: dict, messages: list) -> str | None:
        for attempt in range(2):  # a busy moment at Anthropic's end must not send the statement to the owner
            if attempt:
                self.sleep(RETRY_AFTER)
            response = self._once(model, system, schema, messages)
            if response is None:
                continue
            if response.stop_reason != "end_turn":  # too long, or refused: another try or the bigger model may do it
                raise LimitReached(f"the answer stopped early ({response.stop_reason})")
            return next((b.text for b in response.content if b.type == "text"), None)
        return None

    def _once(self, model: str, system: str, schema: dict, messages: list):
        if self.started is None:
            self.started = self.clock()
        left = (HAIKU_SECONDS if model == HAIKU else WAIT_SECONDS) - (self.clock() - self.started)
        used = self.by_model.setdefault(model, [0, 0.0])
        size = len(system.encode()) + sum(len(m["content"].encode()) for m in messages)
        worst = price(model, size // 2, MAX_OUT[model])  # two characters a token: more than it ever is
        if left < SHORTEST_CALL:
            raise LimitReached("the time is used up")
        if self.inr + worst > TOTAL_INR or (model == HAIKU and used[1] + worst > HAIKU_INR):
            raise LimitReached(f"the money for {model} is used up")
        if self.on_call:
            try:
                self.on_call()
            except Exception:  # noqa: BLE001, S110 - a message that could not be sent must never stop the reading
                pass
        cost = worst  # a call that fails may still be charged
        client = self.client.with_options(max_retries=0) if hasattr(self.client, "with_options") else self.client
        try:
            response = client.messages.create(
                model=model, max_tokens=MAX_OUT[model], system=system, messages=messages, timeout=left,
                output_config={"effort": "medium", "format": {"type": "json_schema", "schema": schema}})
            cost = price(model, response.usage.input_tokens or 0, response.usage.output_tokens or 0)
        except Exception as e:  # noqa: BLE001 - no credit, no network: the statement goes to the owner as before
            if getattr(e, "status_code", None):  # Anthropic answered with an error: not charged
                cost = 0.0
            log.warning("self-fix: no answer from %s (%s)", model, type(e).__name__)
            return None
        finally:
            self.inr += cost
            used[0] += 1
            used[1] += cost
        return response
