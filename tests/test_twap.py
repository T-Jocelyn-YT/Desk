import asyncio
import json
import threading
from datetime import datetime, timezone
from decimal import Decimal
from email.utils import formatdate
from pathlib import Path

import desk.twap as twap_module

from desk.app import DeskApp
from desk.journal import Journal
from desk.twap import (
    CHANNEL,
    ENV_CHAINLINK_KEY,
    ENV_CLOB_KEY,
    ENV_CLOB_PASSPHRASE,
    ENV_CLOB_SECRET,
    POLYBOLT_URL,
    PROVIDER,
    REASON_AUTH_FAILED,
    REASON_CREDENTIALS_MISSING,
    REASON_DISCONNECTED,
    REASON_DRAINING,
    REASON_POLICY,
    REASON_PROVIDER_REJECTED,
    REASON_RETRY_AFTER,
    REASON_SLOW,
    SYMBOL,
    PriceStreamCredentials,
    ReconnectPlan,
    StreamClosed,
    TwapBook,
    TwapTick,
    _rtds_loop,
    auth_frame,
    decode_full_accuracy,
    load_price_credentials,
    parse_frame,
    plan_reconnect,
    redact_text,
    resolve_open,
    start_rtds,
    subscribe_frame,
    translate_disconnect,
)
from tests.support import Book, FakePorts, clob_info, eth_event, settled_series

WINDOW = 1_700_002_800
FAKE_KEY = "clob-key-test"
FAKE_SECRET = "clob-secret-test"
FAKE_PASS = "clob-pass-test"
FAKE_CHAIN = "chainlink-key-test"
FAKES = (FAKE_KEY, FAKE_SECRET, FAKE_PASS, FAKE_CHAIN)


def _creds() -> PriceStreamCredentials:
    return PriceStreamCredentials(FAKE_KEY, FAKE_SECRET, FAKE_PASS, FAKE_CHAIN)


def _env() -> dict[str, str]:
    return {
        ENV_CLOB_KEY: FAKE_KEY,
        ENV_CLOB_SECRET: FAKE_SECRET,
        ENV_CLOB_PASSPHRASE: FAKE_PASS,
        ENV_CHAINLINK_KEY: FAKE_CHAIN,
    }


def _live(
    price: str,
    timestamp: int,
    *,
    value: float = 1,
    symbol: str = SYMBOL,
    source: str = PROVIDER,
    window: int = 60,
    channel: str = CHANNEL,
) -> str:
    return json.dumps(
        {
            "v": 1,
            "channel": channel,
            "seq": 2,
            "ts": timestamp,
            "payload": {
                "symbol": symbol,
                "value": value,
                "full_accuracy_value": price,
                "timestamp": timestamp,
                "window_seconds": window,
                "source": source,
            },
        }
    )


def _snapshot(rows: list[dict], *, symbol: str = SYMBOL, source: str = PROVIDER, window: int = 60) -> str:
    return json.dumps(
        {
            "v": 1,
            "channel": CHANNEL,
            "seq": 1,
            "ts": WINDOW * 1000,
            "snapshot": True,
            "payload": {
                "symbol": symbol,
                "source": source,
                "window_seconds": window,
                "data": rows,
            },
        }
    )


class ScriptedSocket:
    def __init__(self, items: list[object], stop: threading.Event | None = None) -> None:
        self.items = list(items)
        self.sent: list[str] = []
        self.stop = stop

    async def send(self, payload: str) -> None:
        self.sent.append(payload)

    async def recv(self) -> object:
        if not self.items:
            raise AssertionError("unexpected recv")
        item = self.items.pop(0)
        if item == "STOP":
            if self.stop is not None:
                self.stop.set()
            raise StreamClosed(1006, reason=REASON_DISCONNECTED)
        if isinstance(item, BaseException):
            raise item
        return item

    async def __aenter__(self) -> "ScriptedSocket":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False


def _assert_no_fakes(text: str) -> None:
    for fake in FAKES:
        assert fake not in text


def _auth_and_subscribe(sent: list[str]) -> tuple[dict, dict]:
    assert len(sent) == 2
    assert sent[0] != "PING"
    assert sent[1] != "PING"
    auth = json.loads(sent[0])
    subscribe = json.loads(sent[1])
    assert auth["op"] == "auth"
    assert isinstance(auth["rid"], str) and auth["rid"]
    assert auth["auth"] == {"apiKey": FAKE_KEY, "secret": FAKE_SECRET, "passphrase": FAKE_PASS}
    assert auth["chainlink_api_key"] == FAKE_CHAIN
    assert subscribe["op"] == "subscribe"
    assert subscribe["subscriptions"][0]["channel"] == "price.crypto.twap"
    filters = subscribe["subscriptions"][0]["filter"]
    assert isinstance(filters, dict)
    assert filters == {"symbol": "ethusd", "window_seconds": 60, "provider": "chainlink"}
    return auth, subscribe


def test_decimal_full_accuracy_is_not_scaled_as_e18():
    assert decode_full_accuracy("1800.5") == Decimal("1800.5")
    precise = "1800.123456789012345678"
    assert decode_full_accuracy(precise) == Decimal(precise)
    legacy = "1800000000000000000000"
    assert decode_full_accuracy(legacy) == Decimal(legacy)
    assert decode_full_accuracy(legacy) != Decimal("1800")


def test_parse_prefers_the_decimal_string_and_ignores_other_traffic():
    start_ms = WINDOW * 1000
    ticks = parse_frame(_live("1800.5", start_ms, value=1))
    assert len(ticks) == 1
    assert ticks[0].price == Decimal("1800.5")
    assert ticks[0].symbol == "ethusd"
    assert ticks[0].price != Decimal("1")

    precise = "1800.123456789012345678"
    precise_ticks = parse_frame(_live(precise, start_ms, value=1800.12))
    assert precise_ticks[0].price == Decimal(precise)

    legacy = parse_frame(_live("1800000000000000000000", start_ms, value=1800))
    assert legacy[0].price == Decimal("1800000000000000000000")
    assert legacy[0].price != Decimal("1800")

    display_only = json.dumps(
        {
            "v": 1,
            "channel": CHANNEL,
            "seq": 2,
            "ts": start_ms,
            "payload": {
                "symbol": "ethusd",
                "value": 1800.5,
                "timestamp": start_ms,
                "window_seconds": 60,
                "source": "chainlink",
            },
        }
    )
    assert parse_frame(display_only) == []
    assert parse_frame("") == []
    assert parse_frame("PING") == []
    assert parse_frame(_live("1800.5", start_ms, symbol="btcusd")) == []
    assert parse_frame(_live("1800.5", start_ms, symbol="eth/usd")) == []
    assert parse_frame(_live("1800.5", start_ms, channel="price.crypto")) == []
    assert parse_frame(_live("1800.5", start_ms, window=30)) == []
    assert parse_frame(_live("1800.5", start_ms, source="pyth")) == []
    assert parse_frame(_live("1800.5", start_ms, source="binance")) == []


def test_snapshot_rows_seed_the_book_and_a_later_tick_updates_spot_only():
    start_ms = WINDOW * 1000
    frame = _snapshot(
        [
            {"timestamp": start_ms, "value": 1, "full_accuracy_value": "1800.5"},
            {"timestamp": start_ms + 1000, "value": 1, "full_accuracy_value": "1801.25"},
        ]
    )
    ticks = parse_frame(frame)
    book = TwapBook()
    for tick in ticks:
        book.observe(tick)
    assert book.open_price(WINDOW) == Decimal("1800.5")
    assert book.spot() == Decimal("1801.25")
    assert parse_frame(_snapshot([])) == []

    fresh = TwapBook()
    fresh.observe(TwapTick(Decimal("1000"), start_ms + 60_000))
    assert fresh.spot() == Decimal("1000")
    assert fresh.open_price(WINDOW) is None
    fresh.observe(TwapTick(Decimal("1001"), start_ms + 4_000))
    fresh.observe(TwapTick(Decimal("1002"), start_ms + 1_000))
    assert fresh.open_price(WINDOW) == Decimal("1002")
    assert fresh.close_price(WINDOW + 900) is None
    fresh.observe(TwapTick(Decimal("1003"), (WINDOW + 900) * 1000 + 500))
    assert fresh.close_price(WINDOW + 900) == Decimal("1003")
    fresh.observe(TwapTick(Decimal("1004"), (WINDOW + 900) * 1000 + 10_000))
    assert fresh.close_price(WINDOW + 900) == Decimal("1003")


def test_open_resolution_does_not_wait_for_price_to_beat():
    assert resolve_open(Decimal("10"), Decimal("9"), Decimal("8")) == Decimal("10")
    assert resolve_open(None, Decimal("9"), Decimal("8")) == Decimal("9")
    assert resolve_open(None, None, Decimal("8")) == Decimal("8")
    assert resolve_open(None, None, None) is None


def test_auth_and_subscribe_frames_match_the_wire_protocol():
    rendered = subscribe_frame("s1")
    frame = json.loads(rendered)
    assert POLYBOLT_URL == "wss://ws-live-v2.polymarket.com/ws"
    assert frame["op"] == "subscribe"
    assert frame["rid"] == "s1"
    subscription = frame["subscriptions"][0]
    assert subscription["channel"] == "price.crypto.twap"
    assert isinstance(subscription["filter"], dict)
    assert subscription["filter"] == {
        "symbol": "ethusd",
        "window_seconds": 60,
        "provider": "chainlink",
    }
    assert "eth/usd" not in rendered
    assert '"filter":"' not in rendered

    auth = json.loads(auth_frame(_creds(), "a1"))
    assert auth == {
        "op": "auth",
        "rid": "a1",
        "auth": {"apiKey": FAKE_KEY, "secret": FAKE_SECRET, "passphrase": FAKE_PASS},
        "chainlink_api_key": FAKE_CHAIN,
    }
    assert "PING" not in rendered
    assert "PING" not in auth_frame(_creds(), "a1")


def test_reconnect_plan_matches_the_close_codes():
    draws: list[tuple[float, float]] = []

    def uniform(low: float, high: float) -> float:
        draws.append((low, high))
        return high

    plan = plan_reconnect(StreamClosed(1006), base=1, uniform=uniform, now=0)
    assert draws[-1] == (0, 1)
    assert plan.delay == 1
    assert plan.park is False
    assert plan.reason == REASON_DISCONNECTED
    assert plan.next_base == 2
    plan = plan_reconnect(StreamClosed(1006), base=plan.next_base, uniform=uniform, now=0)
    assert draws[-1] == (0, 2)
    assert plan.next_base == 4
    plan = plan_reconnect(StreamClosed(1006), base=30, uniform=uniform, now=0)
    assert draws[-1] == (0, 30)
    assert plan.next_base == 30

    plan = plan_reconnect(StreamClosed(4002), base=4, uniform=uniform, now=0)
    assert draws[-1] == (0, 2)
    assert plan.delay == 4
    assert plan.reason == REASON_SLOW
    assert plan.park is False
    assert plan.next_base == 8

    draws.clear()
    plan = plan_reconnect(StreamClosed(4003), base=16, uniform=uniform, now=0)
    assert draws == [(0, 10)]
    assert plan == ReconnectPlan(10, REASON_DRAINING, False, 1)

    plan = plan_reconnect(StreamClosed(4001), base=1, uniform=uniform, now=0)
    assert plan.park is True
    assert plan.reason == REASON_AUTH_FAILED
    plan = plan_reconnect(StreamClosed(4008), base=1, uniform=uniform, now=0)
    assert plan.park is True
    assert plan.reason == REASON_POLICY

    plan = plan_reconnect(
        StreamClosed(http_status=429, retry_after="4"),
        base=8,
        uniform=lambda low, high: 0.25,
        now=0,
    )
    assert plan.delay == 4.25
    assert plan.reason == REASON_RETRY_AFTER
    assert plan.park is False
    assert plan.next_base == 1

    header = formatdate(5, usegmt=True)
    plan = plan_reconnect(
        StreamClosed(http_status=503, retry_after=header),
        base=8,
        uniform=lambda low, high: 0,
        now=0,
    )
    assert plan.delay == 5
    assert plan.reason == REASON_RETRY_AFTER


def test_library_close_and_http_status_map_without_keeping_exception_text():
    class CloseFrame:
        code = 4003
        reason = FAKE_SECRET

    class ConnectionClosedError(Exception):
        def __init__(self) -> None:
            super().__init__(f"received close {FAKE_SECRET}")
            self.rcvd = CloseFrame()

    closed = translate_disconnect(ConnectionClosedError())
    assert closed is not None
    assert closed.code == 4003
    assert FAKE_SECRET not in repr(closed.reason)
    plan = plan_reconnect(closed, base=4, uniform=lambda low, high: 1.5, now=0)
    assert plan.reason == REASON_DRAINING
    assert plan.delay == 1.5
    assert plan.park is False

    class Response:
        status_code = 503
        headers = {"Retry-After": "2"}

    class InvalidStatus(Exception):
        def __init__(self) -> None:
            super().__init__(f"HTTP 503 {FAKE_SECRET}")
            self.response = Response()

    refused = translate_disconnect(InvalidStatus())
    assert refused is not None
    assert refused.http_status == 503
    assert refused.retry_after == "2"
    assert FAKE_SECRET not in str(refused.reason)


def test_redact_removes_credential_values_from_a_reconnect_line():
    text = redact_text(
        f"PolyBolt reconnect {REASON_DISCONNECTED} RuntimeError {FAKE_SECRET}",
        _creds(),
    )
    assert FAKE_SECRET not in text
    assert "[redacted]" in text
    book = TwapBook()
    book.set_stream_reason(REASON_AUTH_FAILED)
    book.set_stream_reason(FAKE_SECRET)
    assert book.stream_reason() == REASON_AUTH_FAILED


def test_missing_credentials_stay_paper_with_no_spot(tmp_path, capsys, monkeypatch):
    book = TwapBook()
    stop = threading.Event()
    connects: list[str] = []
    sleeps: list[float] = []

    def connect(url, **kwargs):
        connects.append(url)
        raise AssertionError("connect")

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        stop.set()

    asyncio.run(
        _rtds_loop(
            book,
            stop,
            connect=connect,
            sleep=sleep,
            env={ENV_CLOB_KEY: FAKE_KEY, ENV_CLOB_SECRET: " ", ENV_CLOB_PASSPHRASE: FAKE_PASS},
        )
    )
    assert connects == []
    assert sleeps == [5]
    assert book.spot() is None
    assert book.open_price(WINDOW) is None
    assert book.stream_reason() == REASON_CREDENTIALS_MISSING

    ports = FakePorts()
    event = eth_event(WINDOW, condition="condition-current")
    ports.events[event["slug"]] = event
    ports.clob["condition-current"] = clob_info()
    ports.books["token-up"] = Book([{"price": "0.20", "size": "20"}])
    ports.books["token-down"] = Book([{"price": "0.90", "size": "20"}])
    ports.settled = settled_series(WINDOW)
    moment = datetime.fromtimestamp(WINDOW + 900 - 120, tz=timezone.utc)
    app = DeskApp(ports, Journal(tmp_path), twap=book, freeze_file=tmp_path / "FREEZE")
    app.startup(moment)
    app.tick(moment)
    assert not (tmp_path / "fills.jsonl").exists()
    beat = json.loads((tmp_path / "heartbeat.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert beat["mode"] == "paper"
    assert beat["has_spot"] is False
    assert beat["has_open"] is False
    assert beat["spot_reason"] == REASON_CREDENTIALS_MISSING
    captured = capsys.readouterr()
    text = captured.out + captured.err + (tmp_path / "heartbeat.jsonl").read_text(encoding="utf-8")
    _assert_no_fakes(text)
    assert REASON_CREDENTIALS_MISSING in text
    for name in (ENV_CLOB_KEY, ENV_CLOB_SECRET, ENV_CLOB_PASSPHRASE, ENV_CHAINLINK_KEY):
        monkeypatch.delenv(name, raising=False)
    assert load_price_credentials() is None


def test_auth_failure_does_not_retry_or_print_the_credential(capsys, tmp_path):
    stop = threading.Event()
    socket = ScriptedSocket(
        [json.dumps({"op": "error", "code": "auth_invalid", "detail": FAKE_SECRET})],
        stop,
    )
    opens: list[str] = []

    def connect(url, **kwargs):
        opens.append(url)
        assert kwargs["ping_interval"] is None
        assert kwargs["ping_timeout"] is None
        if len(opens) > 1:
            raise AssertionError("retried a rejected login")
        return socket

    async def sleep(seconds: float) -> None:
        stop.set()

    book = TwapBook()
    asyncio.run(_rtds_loop(book, stop, connect=connect, sleep=sleep, env=_env(), uniform=lambda low, high: high))
    assert opens == [POLYBOLT_URL]
    assert len(socket.sent) == 1
    assert json.loads(socket.sent[0])["op"] == "auth"
    assert book.spot() is None
    assert book.stream_reason() == REASON_AUTH_FAILED
    journal = Journal(tmp_path)
    journal.heartbeat(
        {
            "type": "heartbeat",
            "ts": "2026-12-01T00:00:00+00:00",
            "mode": "paper",
            "market": "",
            "cash": "50",
            "realized_pnl": "0",
            "halted": False,
            "halt_reason": "",
            "has_spot": book.spot() is not None,
            "has_open": False,
            "spot_reason": book.stream_reason(),
            "has_sigma": False,
            "fee_rate": "",
            "fee_exponent": "",
            "min_shares": "",
            "sigma_windows": 0,
            "detail": FAKE_SECRET,
        }
    )
    captured = capsys.readouterr()
    text = captured.out + captured.err + (tmp_path / "heartbeat.jsonl").read_text(encoding="utf-8")
    _assert_no_fakes(text)
    assert REASON_AUTH_FAILED in text
    assert "Traceback" not in text


def test_drain_reconnects_authenticates_and_resubscribes(capsys, tmp_path):
    stop = threading.Event()
    start_ms = WINDOW * 1000
    first = ScriptedSocket(
        [
            json.dumps({"op": "authed", "rid": "a1"}),
            json.dumps(
                {
                    "op": "subscribed",
                    "channel": CHANNEL,
                    "rid": "s1",
                    "provider": "chainlink",
                }
            ),
            _live("1800.5", start_ms, value=1),
            StreamClosed(4003),
        ]
    )
    second = ScriptedSocket(
        [
            json.dumps({"op": "authed", "rid": "a2"}),
            json.dumps(
                {
                    "op": "subscribed",
                    "channel": CHANNEL,
                    "rid": "s2",
                    "provider": "chainlink",
                }
            ),
            _live("1801.25", start_ms + 1000, value=9),
            StreamClosed(4001),
        ]
    )
    sockets = [first, second]
    opens: list[tuple[str, object]] = []
    sleeps: list[float] = []

    def connect(url, **kwargs):
        opens.append((url, kwargs.get("ping_interval")))
        return sockets.pop(0)

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) > 1:
            stop.set()

    book = TwapBook()
    asyncio.run(
        _rtds_loop(
            book,
            stop,
            connect=connect,
            sleep=sleep,
            env=_env(),
            uniform=lambda low, high: 3.25 if high == 10 else high,
        )
    )
    assert [item[0] for item in opens] == [POLYBOLT_URL, POLYBOLT_URL]
    assert all(item[1] is None for item in opens)
    assert sockets == []
    _auth_and_subscribe(first.sent)
    _auth_and_subscribe(second.sent)
    assert book.open_price(WINDOW) == Decimal("1800.5")
    assert book.spot() == Decimal("1801.25")
    assert sleeps[0] == 3.25
    assert book.stream_reason() == REASON_AUTH_FAILED
    captured = capsys.readouterr()
    text = captured.out + captured.err
    _assert_no_fakes(text)
    assert REASON_DRAINING in text
    assert "PING" not in text
    source = Path(twap_module.__file__).read_text(encoding="utf-8")
    assert '"PING"' not in source
    assert "'PING'" not in source
    journal = Journal(tmp_path)
    journal.heartbeat(
        {
            "type": "heartbeat",
            "ts": "2026-12-01T00:00:00+00:00",
            "mode": "paper",
            "market": "",
            "cash": "50",
            "realized_pnl": "0",
            "halted": False,
            "halt_reason": "",
            "has_spot": True,
            "has_open": True,
            "spot_reason": book.stream_reason(),
            "has_sigma": False,
            "fee_rate": "",
            "fee_exponent": "",
            "min_shares": "",
            "sigma_windows": 0,
        }
    )
    logged = (tmp_path / "heartbeat.jsonl").read_text(encoding="utf-8")
    _assert_no_fakes(logged)


def test_wrong_provider_and_policy_close_are_not_used(capsys):
    stop = threading.Event()
    socket = ScriptedSocket(
        [
            json.dumps({"op": "authed", "rid": "a1"}),
            json.dumps({"op": "subscribed", "channel": CHANNEL, "provider": "pyth", "rid": "s1"}),
            _live("1800.5", WINDOW * 1000, value=1800.5),
            "STOP",
        ],
        stop,
    )

    def connect(url, **kwargs):
        return socket

    book = TwapBook()
    asyncio.run(_rtds_loop(book, stop, connect=connect, sleep=lambda seconds: None, env=_env()))
    assert book.spot() is None
    assert book.stream_reason() == REASON_PROVIDER_REJECTED
    _auth_and_subscribe(socket.sent)
    captured = capsys.readouterr()
    _assert_no_fakes(captured.out + captured.err)

    stop = threading.Event()
    policy = ScriptedSocket(
        [json.dumps({"op": "authed", "rid": "a1"}), StreamClosed(4008)],
        stop,
    )
    opens: list[int] = []

    def connect_policy(url, **kwargs):
        opens.append(1)
        if len(opens) > 1:
            raise AssertionError("retried a policy close")
        return policy

    async def sleep(seconds: float) -> None:
        stop.set()

    book = TwapBook()
    asyncio.run(_rtds_loop(book, stop, connect=connect_policy, sleep=sleep, env=_env()))
    assert opens == [1]
    assert book.spot() is None
    assert book.stream_reason() == REASON_POLICY


def test_retry_after_is_honored_on_connect(capsys):
    stop = threading.Event()
    sleeps: list[float] = []

    class Rejected:
        async def __aenter__(self):
            raise StreamClosed(http_status=429, retry_after="4")

        async def __aexit__(self, exc_type, exc, tb):
            return False

    def connect(url, **kwargs):
        return Rejected()

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        stop.set()

    book = TwapBook()
    asyncio.run(
        _rtds_loop(
            book,
            stop,
            connect=connect,
            sleep=sleep,
            env=_env(),
            uniform=lambda low, high: 0.5,
            now=lambda: 0,
        )
    )
    assert sleeps == [4.5]
    assert book.spot() is None
    assert book.stream_reason() == REASON_RETRY_AFTER
    captured = capsys.readouterr()
    _assert_no_fakes(captured.out + captured.err)
    assert "429" in captured.out


def test_exception_text_is_redacted_on_reconnect(capsys):
    stop = threading.Event()

    def connect(url, **kwargs):
        raise RuntimeError(f"socket failed {FAKE_SECRET}")

    async def sleep(seconds: float) -> None:
        stop.set()

    env = dict(_env())
    env[ENV_CLOB_KEY] = "PolyBolt"
    book = TwapBook()
    asyncio.run(_rtds_loop(book, stop, connect=connect, sleep=sleep, env=env))
    captured = capsys.readouterr()
    assert FAKE_SECRET not in captured.out
    assert FAKE_SECRET not in captured.err
    assert "PolyBolt reconnect" not in captured.out
    assert "[redacted] reconnect" in captured.out
    assert "RuntimeError" in captured.out
    assert book.stream_reason() == REASON_DISCONNECTED


def test_start_marks_missing_credentials_without_opening_a_socket(monkeypatch):
    monkeypatch.setattr("desk.twap.run_rtds", lambda book, stop: None)
    for name in (ENV_CLOB_KEY, ENV_CLOB_SECRET, ENV_CLOB_PASSPHRASE, ENV_CHAINLINK_KEY):
        monkeypatch.delenv(name, raising=False)
    book = TwapBook()
    _thread, stop = start_rtds(book)
    stop.set()
    assert book.stream_reason() == REASON_CREDENTIALS_MISSING
    assert book.spot() is None
