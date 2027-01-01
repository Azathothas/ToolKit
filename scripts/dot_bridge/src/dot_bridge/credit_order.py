# SPDX-License-Identifier: 0BSD
"""Explicit startup policy for gateway generation requests."""

from .errors import ValidationError


def add_arguments(parser, *, managed=False):
    parser.add_argument(
        "--codex-cap",
        metavar="TOKENS|PERCENT",
        help="Stop admitting new ordered Codex turns after this many reported tokens, or when a usage window reaches this percentage. Resets on gateway start.",
    )
    parser.add_argument(
        "--credit-order" if managed else "--credits",
        metavar="ORDER",
        help="Try dot, codex, dot,codex or codex,dot in order on usage refusals. Codex requires --allow-codex-credits.",
    )
    parser.add_argument(
        "--credits-for",
        action="append",
        metavar="MODEL=ORDER",
        help="Override the credit order for one model. Repeat for more models. Append :OTHERMODEL to name a replacement on the second credit.",
    )


def parse(credits, overrides, consent):
    if overrides is not None and not isinstance(overrides, (tuple, list)):
        raise ValidationError("Use --credits-for MODEL=ORDER.")
    orders = {}

    def add(model, value):
        order, sep, alternate = value.partition(":") if isinstance(value, str) else ("", "", "")
        if order not in ("dot", "codex", "dot,codex", "codex,dot") or (
            sep and (not model or "," not in order or not alternate or any(c.isspace() or c in ",=" for c in alternate))
        ):
            raise ValidationError("Choose dot, codex, dot,codex or codex,dot for the credit order.")
        if "codex" in order and consent is not True:
            raise ValidationError("This credit order requires --allow-codex-credits at startup.")
        orders[model] = tuple((credit, alternate if i else "") for i, credit in enumerate(order.split(",")))

    if credits is not None:
        add("", credits)
    for entry in overrides or ():
        model, sep, value = entry.partition("=") if isinstance(entry, str) else ("", "", "")
        if model == "*":
            raise ValidationError("The wildcard denotes the default credit order. Use a model name with --credits-for.")
        if not sep or not model or model in orders or any(c.isspace() for c in model):
            raise ValidationError("Use --credits-for MODEL=ORDER once per model.")
        add(model, value)
    return orders


def ordered_worker(settings):
    """Recognize an explicit worker order. Only a running gateway can authorize spending."""
    return bool(settings.get("mode", "worker") == "worker" and (settings.get("credits") or settings.get("credits_for")))


def cap_value(value):
    if value is None:
        return None, None
    if isinstance(value, str):
        number = value.removesuffix("%")
        if number.isascii() and number.isdecimal():
            try:
                amount = int(number)
            except ValueError as exc:
                raise ValidationError("Token count too long. Use a smaller --codex-cap.") from exc
            if number == value:
                return amount, None
            if amount <= 100:
                return None, amount
    raise ValidationError("Use --codex-cap with a nonnegative token count or 0% to 100%.")


class Run:
    """Process-local counters. Never turn a saved policy into permission."""

    def __init__(self, orders, cap):
        import threading

        self.lock = threading.Lock()
        self.orders = orders
        self.cap = cap
        self.maximum, self.percent = cap_value(cap)
        self.tokens = 0
        self.closed = self.maximum == 0 or self.percent == 0
        self.models = {}

    def count(self, tokens):
        with self.lock:
            if tokens is not None:
                self.tokens += tokens
            if self.maximum is not None and (tokens is None or self.tokens >= self.maximum):
                self.closed = True

    def check_window(self, snapshot):
        from .quota_cache import full_windows

        windows, _ = full_windows(snapshot)
        if windows.keys() != {"five_hour", "weekly"} or any(
            w["used_percent"] >= self.percent for w in windows.values()
        ):
            with self.lock:
                self.closed = True

    def note(self, model, credit, reason, *, paid=True):
        from datetime import UTC, datetime

        with self.lock:
            prior = self.models.get(model)
            order = self.orders.get(model, self.orders.get("", (("dot", ""),)))
            previous = prior["current"] if prior else order[0][0]
            preferred = order[0][0]
            source = preferred if credit != preferred else previous
            change = (
                dict(billing=credit, fallback_from=source, fallback_reason=reason)
                if paid and source != credit
                else None
            )
            if model is None or prior and (not paid or previous == credit and reason in ("preferred", prior["reason"])):
                return change
            self.models[model] = dict(
                current=credit,
                reason=reason,
                since=prior["since"] if prior and previous == credit else datetime.now(UTC).isoformat(),
            )
            return change

    def snapshot(self):
        with self.lock:
            return dict(
                orders={
                    model or "*": ",".join(c + (":" + m if m else "") for c, m in order)
                    for model, order in self.orders.items()
                },
                models=self.models.copy(),
                tokens=self.tokens,
                cap=self.cap,
                closed=self.closed,
            )
