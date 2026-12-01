"""PolyBolt reader for the Chainlink ETH/USD 60-second TWAP.

Socket: wss://ws-live-v2.polymarket.com/ws
Channel: price.crypto.twap
Symbol: ethusd
Window: 60 seconds
Provider: chainlink

`full_accuracy_value` is a decimal string. It is not an E18 integer, and the
float `value` is not used when the decimal string is present. The client does
not send a text ping. The server sends WebSocket pings; the client library
answers pongs.

CLOB API credentials and the Chainlink API key are read from the environment
only. They are never derived from a wallet key, passed to the CLOB client, or
written to a log.
"""

from __future__ import annotations

import json
import random
import secrets
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import timezone
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime

from desk.limits import BOUNDARY_GRACE_MS, WINDOW_SECONDS


POLYBOLT_URL = "wss://ws-live-v2.polymarket.com/ws"
CHANNEL = "price.crypto.twap"
SYMBOL = "ethusd"
PROVIDER = "chainlink"
PRICE_WINDOW_SECONDS = 60

ENV_CLOB_KEY = "DESK_CLOB_API_KEY"
ENV_CLOB_SECRET = "DESK_CLOB_SECRET"
ENV_CLOB_PASSPHRASE = "DESK_CLOB_PASSPHRASE"
ENV_CHAINLINK_KEY = "DESK_CHAINLINK_API_KEY"

REASON_CREDENTIALS_MISSING = "polybolt_credentials_missing"
REASON_AUTH_FAILED = "polybolt_auth_failed"
REASON_AUTH_UNAVAILABLE = "polybolt_auth_unavailable"
REASON_AUTH_REQUIRED = "polybolt_auth_required"
REASON_CHAINLINK_KEY = "polybolt_chainlink_key_required"
REASON_PROVIDER_REQUIRED = "polybolt_provider_required"
REASON_PROVIDER_REJECTED = "polybolt_provider_rejected"
REASON_BAD_FILTER = "polybolt_bad_filter"
REASON_POLICY = "polybolt_policy"
REASON_DRAINING = "polybolt_draining"
REASON_SLOW = "polybolt_slow_consumer"
REASON_DISCONNECTED = "polybolt_disconnected"
REASON_RETRY_AFTER = "polybolt_retry_after"

_REASONS = frozenset(
    {
        "",
        REASON_CREDENTIALS_MISSING,
        REASON_AUTH_FAILED,
        REASON_AUTH_UNAVAILABLE,
        REASON_AUTH_REQUIRED,
        REASON_CHAINLINK_KEY,
        REASON_PROVIDER_REQUIRED,
        REASON_PROVIDER_REJECTED,
        REASON_BAD_FILTER,
        REASON_POLICY,
        REASON_DRAINING,
        REASON_SLOW,
        REASON_DISCONNECTED,
        REASON_RETRY_AFTER,
    }
)

# Errors that mean the request or the credentials must be fixed before another
# attempt. The connection is left alone by the server; we stop retrying.
_PARK_ERRORS = {
    "auth_invalid": REASON_AUTH_FAILED,
    "bad_filter": REASON_BAD_FILTER,
    "provider_required": REASON_PROVIDER_REQUIRED,
    "sub_limit": REASON_POLICY,
    "rate_limited": REASON_POLICY,
    "auth_attempts": REASON_POLICY,
}

# Errors that leave the connection open and are retried with backoff.
_RETRY_ERRORS = {
    "auth_unavailable": REASON_AUTH_UNAVAILABLE,
    "auth_required": REASON_AUTH_REQUIRED,
    "chainlink_key_required": REASON_CHAINLINK_KEY,
}

_BACKOFF_START = 1.0
_BACKOFF_CAP = 30.0
_MISSING_POLL_SECONDS = 5.0
_PARK_POLL_SECONDS = 1.0


class TwapParseError(ValueError):
    pass


@dataclass(frozen=True)
class TwapTick:
    price: Decimal
    timestamp_ms: int
    symbol: str = SYMBOL


@dataclass(frozen=True)
class PriceStreamCredentials:
    """CLOB API credentials plus the Chainlink API key. Not a wallet key."""

    clob_key: str
    clob_secret: str
    clob_passphrase: str
    chainlink_key: str


@dataclass(frozen=True)
class StreamClosed(Exception):
    """A price-socket close or a terminal ack, without credential text."""

    code: int | None = None
    http_status: int | None = None
    retry_after: str | None = None
    reason: str | None = None
    park: bool = False


@dataclass(frozen=True)
class ReconnectPlan:
    delay: float
    reason: str
    park: bool
    next_base: float


class _Pace:
    def __init__(self) -> None:
        self.base = _BACKOFF_START


def load_price_credentials(
    env: Mapping[str, str] | None = None,
) -> PriceStreamCredentials | None:
    """Read the four price-stream values from the environment.

    Returns None when any value is missing or blank. The values are not logged.
    """

    source = env if env is not None else _environ()
    clob_key = str(source.get(ENV_CLOB_KEY, "")).strip()
    clob_secret = str(source.get(ENV_CLOB_SECRET, "")).strip()
    clob_passphrase = str(source.get(ENV_CLOB_PASSPHRASE, "")).strip()
    chainlink_key = str(source.get(ENV_CHAINLINK_KEY, "")).strip()
    if not clob_key or not clob_secret or not clob_passphrase or not chainlink_key:
        return None
    return PriceStreamCredentials(
        clob_key=clob_key,
        clob_secret=clob_secret,
        clob_passphrase=clob_passphrase,
        chainlink_key=chainlink_key,
    )


def redact_text(text: str, credentials: PriceStreamCredentials | None) -> str:
    """Replace credential values in a log line. Short-circuits when unset."""

    if credentials is None or text == "":
        return text
    cleaned = text
    for value in (
        credentials.clob_key,
        credentials.clob_secret,
        credentials.clob_passphrase,
        credentials.chainlink_key,
    ):
        if value:
            cleaned = cleaned.replace(value, "[redacted]")
    return cleaned


def auth_frame(credentials: PriceStreamCredentials, rid: str) -> str:
    body = {
        "op": "auth",
        "rid": rid,
        "auth": {
            "apiKey": credentials.clob_key,
            "secret": credentials.clob_secret,
            "passphrase": credentials.clob_passphrase,
        },
        "chainlink_api_key": credentials.chainlink_key,
    }
    return json.dumps(body, separators=(",", ":"))


def subscribe_frame(rid: str = "s1") -> str:
    body = {
        "op": "subscribe",
        "rid": rid,
        "subscriptions": [
            {
                "channel": CHANNEL,
                "filter": {
                    "symbol": SYMBOL,
                    "window_seconds": PRICE_WINDOW_SECONDS,
                    "provider": PROVIDER,
                },
            }
        ],
    }
    return json.dumps(body, separators=(",", ":"))


def decode_full_accuracy(raw: object) -> Decimal:
    """Decode PolyBolt `full_accuracy_value` as an exact decimal string.

    The legacy RTDS E18 divisor is not applied. An integer string stays that
    integer. A float `value` is never accepted here.
    """

    if not isinstance(raw, str):
        raise TwapParseError("full_accuracy_value must be a decimal string")
    text = raw.strip()
    if text == "" or text.lower() in {
        "nan",
        "inf",
        "+inf",
        "-inf",
        "infinity",
        "+infinity",
        "-infinity",
        "snan",
    }:
        raise TwapParseError("full_accuracy_value must be a finite decimal")
    try:
        price = Decimal(text)
    except InvalidOperation as exc:
        raise TwapParseError("full_accuracy_value must be a finite decimal") from exc
    if not price.is_finite():
        raise TwapParseError("full_accuracy_value must be a finite decimal")
    return price


def parse_frame(raw: object) -> list[TwapTick]:
    """Parse one PolyBolt data envelope into ETH/USD 60-second Chainlink ticks.

    Snapshot `payload.data` rows are seeded in order. A live update is one
    point. Other channels, symbols, windows, and sources are ignored.
    """

    message = _json_object(raw)
    if message is None or "op" in message:
        return []
    if message.get("v") != 1 or message.get("channel") != CHANNEL:
        return []
    payload = message.get("payload")
    if not isinstance(payload, dict):
        return []
    symbol = payload.get("symbol")
    if not isinstance(symbol, str) or symbol.lower() != SYMBOL:
        return []
    if payload.get("window_seconds") != PRICE_WINDOW_SECONDS:
        return []
    if payload.get("source") != PROVIDER:
        return []
    if message.get("snapshot") is True:
        rows = payload.get("data")
        if not isinstance(rows, list):
            return []
        ticks: list[TwapTick] = []
        for row in rows:
            tick = _tick_from_row(row, batch_source=PROVIDER)
            if tick is not None:
                ticks.append(tick)
        return ticks
    tick = _tick_from_row(payload, batch_source=PROVIDER)
    return [] if tick is None else [tick]


def parse_control(raw: object) -> dict | None:
    """Return a control ack with secret fields removed, or None for a data frame."""

    message = _json_object(raw)
    if message is None:
        return None
    op = message.get("op")
    if not isinstance(op, str) or op == "":
        return None
    code = message.get("code")
    provider = message.get("provider")
    channel = message.get("channel")
    status = message.get("status")
    rid = message.get("rid")
    return {
        "op": op,
        "code": code if isinstance(code, str) else None,
        "provider": provider if isinstance(provider, str) else None,
        "channel": channel if isinstance(channel, str) else None,
        "status": status if isinstance(status, int) and not isinstance(status, bool) else None,
        "rid": rid if isinstance(rid, str) else None,
    }


def plan_reconnect(
    closed: StreamClosed,
    *,
    base: float,
    uniform: Callable[[float, float], float],
    now: float,
) -> ReconnectPlan:
    """Choose the next wait from the close code.

    1006 and ordinary drops use full jitter: uniform(0, backoff), backoff
    starts at 1s and doubles, capped at 30s. 4002 uses equal jitter:
    backoff/2 + uniform(0, backoff/2), with the same growth. 4003 waits
    uniform(0, 10). 429 and 503 wait Retry-After plus uniform(0, 1). 4001 and
    4008 do not retry.
    """

    reason = closed.reason
    code = closed.code
    if closed.park or code == 4001 or reason == REASON_AUTH_FAILED:
        return ReconnectPlan(0.0, reason or REASON_AUTH_FAILED, True, base)
    if code == 4008 or reason in {REASON_POLICY, REASON_BAD_FILTER, REASON_PROVIDER_REQUIRED}:
        return ReconnectPlan(0.0, reason or REASON_POLICY, True, base)
    if code == 4003:
        return ReconnectPlan(float(uniform(0.0, 10.0)), REASON_DRAINING, False, _BACKOFF_START)
    capped = min(max(base, _BACKOFF_START), _BACKOFF_CAP)
    grown = min(max(base, _BACKOFF_START) * 2.0, _BACKOFF_CAP)
    if code == 4002:
        half = capped / 2.0
        delay = half + float(uniform(0.0, half))
        return ReconnectPlan(delay, REASON_SLOW, False, grown)
    if closed.http_status in (429, 503):
        retry = retry_after_seconds(closed.retry_after, now)
        if retry is None:
            delay = float(uniform(0.0, capped))
            return ReconnectPlan(delay, REASON_RETRY_AFTER, False, grown)
        return ReconnectPlan(retry + float(uniform(0.0, 1.0)), REASON_RETRY_AFTER, False, _BACKOFF_START)
    delay = float(uniform(0.0, capped))
    mapped = reason or REASON_DISCONNECTED
    if code == 1006:
        mapped = REASON_DISCONNECTED
    return ReconnectPlan(delay, mapped, False, grown)


def retry_after_seconds(value: str | None, now: float) -> float | None:
    """Parse a Retry-After delta or HTTP date. None when the header is unusable."""

    if value is None:
        return None
    text = value.strip()
    if text == "":
        return None
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        moment = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return max(0.0, moment.timestamp() - now)


def translate_disconnect(exc: BaseException) -> StreamClosed | None:
    """Map a socket failure onto a close plan. Exception text is discarded."""

    if isinstance(exc, StreamClosed):
        return exc
    status, retry_after = _http_status(exc)
    if status in (429, 503):
        return StreamClosed(http_status=status, retry_after=retry_after, reason=REASON_RETRY_AFTER)
    code = _close_code(exc)
    if code is not None:
        return StreamClosed(code)
    return None


class TwapBook:
    """Latest spot, plus a boundary print captured from the same stream.

    A tick is the window open only when its timestamp falls in the grace
    interval that starts at the window boundary. A later mid-window tick
    updates the spot and does not become the open. This is what lets
    pricing proceed when Gamma has not published `priceToBeat`, without
    treating an arbitrary later print as the open.
    """

    def __init__(self, grace_ms: int = BOUNDARY_GRACE_MS) -> None:
        self.grace_ms = grace_ms
        self._lock = threading.Lock()
        self._latest: TwapTick | None = None
        self._opens: dict[int, TwapTick] = {}
        self._closes: dict[int, TwapTick] = {}
        self._stream_reason = ""

    def observe(self, tick: TwapTick) -> None:
        with self._lock:
            if self._latest is None or tick.timestamp_ms >= self._latest.timestamp_ms:
                self._latest = tick
            window_start = (tick.timestamp_ms // 1000 // WINDOW_SECONDS) * WINDOW_SECONDS
            for start in (window_start, window_start + WINDOW_SECONDS):
                self._capture(self._opens, start, tick)
            previous = window_start - WINDOW_SECONDS
            for end in (window_start, window_start + WINDOW_SECONDS, previous + WINDOW_SECONDS):
                self._capture(self._closes, end, tick)

    def _capture(self, store: dict[int, TwapTick], boundary: int, tick: TwapTick) -> None:
        start_ms = boundary * 1000
        if not (start_ms <= tick.timestamp_ms <= start_ms + self.grace_ms):
            return
        current = store.get(boundary)
        if current is None or tick.timestamp_ms < current.timestamp_ms:
            store[boundary] = tick

    def spot(self) -> Decimal | None:
        with self._lock:
            if self._latest is None:
                return None
            return self._latest.price

    def open_price(self, window_start: int) -> Decimal | None:
        with self._lock:
            tick = self._opens.get(window_start)
            return None if tick is None else tick.price

    def close_price(self, window_end: int) -> Decimal | None:
        with self._lock:
            tick = self._closes.get(window_end)
            return None if tick is None else tick.price

    def set_stream_reason(self, reason: str) -> None:
        """Record a non-secret price-stream status. Other text is ignored."""

        if reason not in _REASONS:
            return
        with self._lock:
            self._stream_reason = reason

    def stream_reason(self) -> str:
        with self._lock:
            return self._stream_reason


def resolve_open(
    price_to_beat: Decimal | None,
    prior_final: Decimal | None,
    stream_open: Decimal | None,
) -> Decimal | None:
    """Official open, then the prior window's official close, then the stream.

    Returns as soon as any source is present. Callers do not wait on Gamma.
    """

    if price_to_beat is not None:
        return price_to_beat
    if prior_final is not None:
        return prior_final
    return stream_open


def run_rtds(book: TwapBook, stop: threading.Event) -> None:
    """Blocking reconnect loop. Run it on a daemon thread."""

    import asyncio

    asyncio.run(_rtds_loop(book, stop))


async def _rtds_loop(
    book: TwapBook,
    stop: threading.Event,
    *,
    connect: Callable | None = None,
    sleep: Callable | None = None,
    uniform: Callable[[float, float], float] | None = None,
    env: Mapping[str, str] | None = None,
    now: Callable[[], float] | None = None,
) -> None:
    pace = _Pace()
    announced_missing = False
    draw = uniform if uniform is not None else random.uniform
    while not stop.is_set():
        credentials = load_price_credentials(env)
        if credentials is None:
            book.set_stream_reason(REASON_CREDENTIALS_MISSING)
            if not announced_missing:
                _say("PolyBolt polybolt_credentials_missing", None)
                announced_missing = True
            await _sleep(_MISSING_POLL_SECONDS, sleep)
            continue
        announced_missing = False
        try:
            connector = connect if connect is not None else _default_connect
            connection = connector(
                POLYBOLT_URL,
                open_timeout=15,
                close_timeout=5,
                ping_interval=None,
                ping_timeout=None,
            )
            async with connection as socket:
                await _run_connection(socket, book, stop, credentials, pace)
        except Exception as exc:
            if _stop_requested(stop, exc):
                return
            await _after_failure(book, stop, credentials, pace, exc, draw, sleep, now)
        else:
            if stop.is_set():
                return
            await _after_failure(
                book,
                stop,
                credentials,
                pace,
                StreamClosed(1006, reason=REASON_DISCONNECTED),
                draw,
                sleep,
                now,
            )


def start_rtds(book: TwapBook) -> tuple[threading.Thread, threading.Event]:
    stop = threading.Event()
    if load_price_credentials() is None:
        book.set_stream_reason(REASON_CREDENTIALS_MISSING)
    thread = threading.Thread(target=run_rtds, args=(book, stop), name="polybolt", daemon=True)
    thread.start()
    return thread, stop


async def _run_connection(
    socket: object,
    book: TwapBook,
    stop: threading.Event,
    credentials: PriceStreamCredentials,
    pace: _Pace,
) -> None:
    auth_sends = 0
    if not await _authenticate(socket, book, stop, credentials, pace):
        return
    auth_sends = 1
    await _send(socket, subscribe_frame(_new_rid("s")))
    accepted: bool | None = None
    pending: list[TwapTick] = []
    while not stop.is_set():
        raw = await _recv(socket)
        if stop.is_set():
            return
        control = parse_control(raw)
        if control is None:
            if accepted is False:
                continue
            ticks = parse_frame(raw)
            if not ticks:
                continue
            if accepted is None:
                pending.extend(ticks)
                continue
            for tick in ticks:
                book.observe(tick)
            book.set_stream_reason("")
            continue
        op = control["op"]
        if op == "subscribed":
            channel = control["channel"]
            if channel not in (None, CHANNEL):
                continue
            provider = control["provider"]
            if provider is not None and provider != PROVIDER:
                accepted = False
                pending.clear()
                book.set_stream_reason(REASON_PROVIDER_REJECTED)
                continue
            accepted = True
            for tick in pending:
                book.observe(tick)
            pending.clear()
            book.set_stream_reason("")
            continue
        if op != "error":
            continue
        code = control["code"]
        if code == "auth_required" and auth_sends < 2:
            await _send(socket, auth_frame(credentials, _new_rid("a")))
            auth_sends += 1
            await _send(socket, subscribe_frame(_new_rid("s")))
            accepted = None
            pending.clear()
            book.set_stream_reason(REASON_AUTH_REQUIRED)
            continue
        if code in _PARK_ERRORS:
            book.set_stream_reason(_PARK_ERRORS[code])
            raise StreamClosed(
                code=4001 if code == "auth_invalid" else (4008 if code in {"sub_limit", "rate_limited", "auth_attempts"} else None),
                reason=_PARK_ERRORS[code],
                park=True,
            )
        if code in _RETRY_ERRORS:
            book.set_stream_reason(_RETRY_ERRORS[code])
            raise StreamClosed(reason=_RETRY_ERRORS[code], park=False)
        # Unknown error acks leave the connection open. The body is not logged.


async def _authenticate(
    socket: object,
    book: TwapBook,
    stop: threading.Event,
    credentials: PriceStreamCredentials,
    pace: _Pace,
) -> bool:
    """Send one auth frame and wait for authed. False when stop is set."""

    await _send(socket, auth_frame(credentials, _new_rid("a")))
    while not stop.is_set():
        raw = await _recv(socket)
        if stop.is_set():
            return False
        control = parse_control(raw)
        if control is None:
            continue
        op = control["op"]
        if op == "authed":
            pace.base = _BACKOFF_START
            return True
        if op != "error":
            continue
        code = control["code"]
        if code in _PARK_ERRORS:
            book.set_stream_reason(_PARK_ERRORS[code])
            raise StreamClosed(
                code=4001 if code == "auth_invalid" else None,
                reason=_PARK_ERRORS[code],
                park=True,
            )
        if code in _RETRY_ERRORS:
            book.set_stream_reason(_RETRY_ERRORS[code])
            raise StreamClosed(reason=_RETRY_ERRORS[code], park=False)
    return False


async def _after_failure(
    book: TwapBook,
    stop: threading.Event,
    credentials: PriceStreamCredentials | None,
    pace: _Pace,
    exc: BaseException,
    uniform: Callable[[float, float], float],
    sleep: Callable | None,
    now: Callable[[], float] | None,
) -> None:
    if stop.is_set():
        return
    closed = translate_disconnect(exc)
    if closed is None:
        closed = StreamClosed(1006, reason=REASON_DISCONNECTED)
        label = type(exc).__name__
    elif closed.code is not None:
        label = str(closed.code)
    elif closed.http_status is not None:
        label = str(closed.http_status)
    else:
        label = type(exc).__name__
    moment = time.time() if now is None else float(now())
    plan = plan_reconnect(closed, base=pace.base, uniform=uniform, now=moment)
    pace.base = plan.next_base
    book.set_stream_reason(plan.reason)
    _say(f"PolyBolt reconnect {plan.reason} {label}", credentials)
    if plan.park:
        await _wait_until_stopped(stop, sleep)
        return
    await _sleep(plan.delay, sleep)


def _tick_from_row(row: object, *, batch_source: str | None) -> TwapTick | None:
    if not isinstance(row, dict):
        return None
    source = row.get("source", batch_source)
    if source != PROVIDER:
        return None
    symbol = row.get("symbol")
    if symbol is not None and (not isinstance(symbol, str) or symbol.lower() != SYMBOL):
        return None
    if "window_seconds" in row and row.get("window_seconds") != PRICE_WINDOW_SECONDS:
        return None
    if "full_accuracy_value" not in row:
        return None
    try:
        price = decode_full_accuracy(row.get("full_accuracy_value"))
        timestamp_ms = _timestamp_ms(row["timestamp"])
    except (TwapParseError, KeyError, TypeError, ValueError):
        return None
    if price <= 0:
        return None
    return TwapTick(price=price, timestamp_ms=timestamp_ms, symbol=SYMBOL)


def _timestamp_ms(value: object) -> int:
    if isinstance(value, bool):
        raise TwapParseError("timestamp")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        digits = text[1:] if text.startswith("-") else text
        if text != "" and digits.isdigit():
            return int(text)
    raise TwapParseError("timestamp")


def _json_object(raw: object) -> dict | None:
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if text == "":
        return None
    try:
        message = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(message, dict):
        return None
    return message


def _http_status(exc: BaseException) -> tuple[int | None, str | None]:
    response = getattr(exc, "response", None)
    if response is not None:
        status = getattr(response, "status_code", None)
        if isinstance(status, int) and not isinstance(status, bool):
            return status, _header(getattr(response, "headers", None), "Retry-After")
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return status, _header(getattr(exc, "headers", None), "Retry-After")
    return None, None


def _header(headers: object, name: str) -> str | None:
    if headers is None:
        return None
    getter = getattr(headers, "get", None)
    if getter is None:
        return None
    value = getter(name)
    if value is None:
        value = getter(name.lower())
    if value is None:
        return None
    return str(value)


def _close_code(exc: BaseException) -> int | None:
    if "ConnectionClosed" not in type(exc).__name__:
        return None
    received = getattr(exc, "rcvd", None)
    if received is None:
        return 1006
    code = getattr(received, "code", None)
    if isinstance(code, int) and not isinstance(code, bool):
        return code
    return 1006


def _new_rid(prefix: str) -> str:
    return prefix + secrets.token_hex(4)


def _environ() -> Mapping[str, str]:
    import os

    return os.environ


def _default_connect(url: str, **kwargs: object):
    import websockets

    return websockets.connect(url, **kwargs)


def _say(message: str, credentials: PriceStreamCredentials | None) -> None:
    print(redact_text(message, credentials), flush=True)


def _stop_requested(stop: threading.Event, _exc: BaseException) -> bool:
    return stop.is_set()


async def _send(socket: object, payload: str) -> None:
    await socket.send(payload)  # type: ignore[attr-defined]


async def _recv(socket: object) -> object:
    return await socket.recv()  # type: ignore[attr-defined]


async def _sleep(seconds: float, sleep: Callable | None) -> None:
    if sleep is None:
        import asyncio

        await asyncio.sleep(seconds)
        return
    result = sleep(seconds)
    if result is not None:
        await result


async def _wait_until_stopped(stop: threading.Event, sleep: Callable | None) -> None:
    while not stop.is_set():
        await _sleep(_PARK_POLL_SECONDS, sleep)
