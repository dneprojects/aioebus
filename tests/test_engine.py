"""Unified engine: passive decode caches values, and explicit active reads are
interleaved at bus idle. Driven by a fake async link (no pytest-asyncio)."""
import asyncio
import contextlib

import pytest

from aioebus.active import ACK, SEND, START, ReadError, WriteUncertain, build_read_frame
from aioebus.engine import EbusEngine, _Active, value_key
from aioebus.frame import crc8, escape
from aioebus.messages import parse_csv
from aioebus.passive import MessageRegistry
from aioebus.poll import PollScheduler
from aioebus.timing import SLOW_ECHO, EchoTiming
from aioebus.transport import (
    FAILED,
    RECEIVED,
    STARTED,
    SYN,
    EnhDecoder,
    encode_received_frame,
    encode_symbol,
)

CSV = """\
type,circuit,level,name,comment,qq,zz,pbsb,id,*name,part,type,divisor/values,unit,comment
*r,elo,,,,,38
r1,,,FlowTemp,,,,b509,0d1800,value,,D2C,,Â°C,,ign,,IGN:1,,,
r1,,,Statenumber,,,,b509,0dab00,value,,UCH,0=kein_bedarf;31=sommer,,
u,bc,,Outsidetemp,,,fe,b516,01,value,,D2B,,Â°C,
"""
REG = MessageRegistry(parse_csv(CSV))
BY = {m.name: m for m in parse_csv(CSV)}
QQ = 0x31


def _slave_wire(hexdata: str) -> bytes:
    sdata = bytes.fromhex(hexdata)
    sn = len(sdata)
    scrc = crc8(escape(bytes((sn,)) + sdata))
    return bytes((ACK, sn)) + sdata + bytes((scrc,))


class _Adapter:
    """Plays the adapter side of ONE active read: STARTED, echo, ACK + slave."""

    def __init__(self, cmd: bytes, slave: bytes):
        self.cmd, self.slave, self.i = cmd, slave, 0
        self._dec = EnhDecoder()

    def on_send(self, sent: bytes) -> bytes:
        out = bytearray()
        for code, data in self._dec.feed(sent):
            if code == START:
                out += encode_symbol(STARTED, data)
            elif code == SEND and self.i < len(self.cmd):
                out += encode_symbol(RECEIVED, self.cmd[self.i])
                self.i += 1
                if self.i == len(self.cmd):
                    for b in self.slave:
                        out += encode_symbol(RECEIVED, b)
        return bytes(out)


class _Link:
    def __init__(self):
        self.q: asyncio.Queue = asyncio.Queue()
        self.adapter: _Adapter | None = None

    async def send(self, data: bytes) -> None:
        if self.adapter is not None:
            resp = self.adapter.on_send(data)
            if resp:
                self.q.put_nowait(resp)

    async def recv(self) -> bytes:
        return await self.q.get()

    def inject(self, data: bytes) -> None:
        self.q.put_nowait(data)


def test_passive_decode_caches():
    async def inner():
        link = _Link()
        eng = EbusEngine(link.send, link.recv, REG)
        task = asyncio.create_task(eng.run())
        link.inject(encode_received_frame(bytes.fromhex("3138b509030d1800740003910100bb00")))
        await asyncio.sleep(0.05)
        assert eng.cache[value_key(BY["FlowTemp"], "FlowTemp")] == 25.0625
        eng.stop()
        link.inject(b"")
        await asyncio.wait_for(task, 1)

    asyncio.run(inner())


class _ArbLossAdapter:
    """On our arbitration START, reply FAILED(winner) then the winner's telegram
    (minus its already-arbitrated first byte) and a closing SYN."""

    def __init__(self, winner: int, rest_hex: str):
        self.winner, self.rest, self._dec = winner, bytes.fromhex(rest_hex), EnhDecoder()
        self.fired = False

    def on_send(self, sent: bytes) -> bytes:
        out = bytearray()
        for code, _data in self._dec.feed(sent):
            if code == START and not self.fired:
                self.fired = True
                out += encode_symbol(FAILED, self.winner)
                for b in self.rest:
                    out += encode_symbol(RECEIVED, b)
                out += encode_symbol(RECEIVED, SYN)
        return bytes(out)


def test_stats_track_connection_and_bus_activity():
    """A decoded bus telegram counts as activity and marks the link connected;
    an unanswered poll is counted as a failed poll."""
    async def inner():
        link = _Link()
        eng = EbusEngine(link.send, link.recv, REG)
        assert eng.stats.connected is False
        task = asyncio.create_task(eng.run())
        link.inject(encode_received_frame(bytes.fromhex("3138b509030d1800740003910100bb00")))
        await asyncio.sleep(0.05)
        assert eng.stats.connected is True
        assert eng.stats.telegrams == 1
        assert eng.stats.last_telegram is not None
        eng.stop()
        link.inject(b"")
        await asyncio.wait_for(task, 1)
        assert eng.stats.connected is False

        msg = BY["Statenumber"]
        sched = PollScheduler([msg], base_interval=10.0)
        eng2 = EbusEngine(link.send, link.recv, REG, scheduler=sched)

        class _FailedDriver:
            error = "timeout waiting for slave"
            lost_to = None
            retryable = False
            ack_fault = None
            accepted = False

        act = _Active(lambda: _FailedDriver(), msg, None)  # future None -> a poll
        act.driver = _FailedDriver()
        eng2._active = act
        await eng2._finish_active()
        assert eng2.stats.polls_failed == 1

    asyncio.run(inner())


def test_arbitration_loss_captures_winner_passively():
    """When our poll loses arbitration, the telegram that won is decoded
    passively (seeded with the winner's address) instead of being discarded."""
    async def inner():
        link = _Link()
        # real outside-temp broadcast 10 fe b509... -> here b516 01 c0 0d (13.75 C);
        # winner 0x10, rest is the telegram without its leading (arbitrated) 0x10
        link.adapter = _ArbLossAdapter(0x10, "feb5160301c00d12")
        eng = EbusEngine(link.send, link.recv, REG)
        eng.ACTIVE_DEADLINE = 0.1  # below the request timeout, so the read starts
        eng.START_MARGIN = 0.0
        task = asyncio.create_task(eng.run())
        rtask = asyncio.create_task(eng.read(BY["Statenumber"], timeout=0.2))
        await asyncio.sleep(0)
        link.inject(encode_symbol(RECEIVED, SYN))  # idle -> our read starts -> loses arbitration
        await asyncio.sleep(0.05)
        assert eng.cache.get(value_key(BY["Outsidetemp"], "Outsidetemp")) == 13.75
        rtask.cancel()
        eng.stop()
        link.inject(b"")
        with contextlib.suppress(asyncio.CancelledError, TimeoutError):
            await asyncio.wait_for(rtask, 0.5)
        await asyncio.wait_for(task, 1)

    asyncio.run(inner())


def test_failed_poll_is_recorded_not_restuck():
    """A poll the device does not answer must update its scheduler timer, so the
    scheduler moves on instead of handing back the same dead register forever
    (which would starve every other register and stall passive decode)."""
    async def inner():
        link = _Link()
        msg = BY["Statenumber"]
        sched = PollScheduler([msg], base_interval=10.0)
        eng = EbusEngine(link.send, link.recv, REG, scheduler=sched)
        key = (msg.zz, msg.name)
        assert sched._items[key].last_update == float("-inf")  # due immediately

        class _FailedDriver:
            error = "timeout waiting for slave"
            lost_to = None
            retryable = False
            ack_fault = None
            accepted = False

        act = _Active(lambda: _FailedDriver(), msg, None)  # future None -> a poll
        act.driver = _FailedDriver()
        eng._active = act
        await eng._finish_active()
        assert sched._items[key].last_update > 0.0  # attempt recorded -> not re-due now

    asyncio.run(inner())


def test_stuck_transaction_hits_deadline():
    """A transaction the bus never completes (here: no reply to our START) must
    not hold the engine forever: past the deadline it fails like an unanswered
    poll and the engine returns to passive decoding."""
    async def inner():
        link = _Link()  # no adapter: nothing ever answers our START
        msg = BY["Statenumber"]
        sched = PollScheduler([msg], base_interval=10.0)
        eng = EbusEngine(link.send, link.recv, REG, scheduler=sched)
        eng.ACTIVE_DEADLINE = 0.05
        task = asyncio.create_task(eng.run())
        link.inject(encode_symbol(RECEIVED, SYN))  # idle -> the poll starts
        await asyncio.sleep(0.02)
        assert eng._active is not None
        await asyncio.sleep(0.06)
        link.inject(encode_symbol(RECEIVED, SYN))  # next bus event, past the deadline
        await asyncio.sleep(0.02)
        assert eng._active is None
        assert eng.stats.polls_failed == 1
        link.inject(encode_received_frame(bytes.fromhex("3138b509030d1800740003910100bb00")))
        await asyncio.sleep(0.02)
        assert eng.cache[value_key(BY["FlowTemp"], "FlowTemp")] == 25.0625
        eng.stop()
        link.inject(b"")
        await asyncio.wait_for(task, 1)

    asyncio.run(inner())


def test_timed_out_request_is_withdrawn():
    """A request the caller gave up on is removed from the queue, so it is never
    sent later (a write must not land after the caller saw it fail)."""
    async def inner():
        link = _Link()
        eng = EbusEngine(link.send, link.recv, REG)  # not running: nothing is dequeued
        eng.ACTIVE_DEADLINE, eng.START_MARGIN = 0.005, 0.0
        with contextlib.suppress(TimeoutError):
            await eng.read(BY["Statenumber"], timeout=0.01)
        assert not eng._queue

    asyncio.run(inner())


class _AlwaysLoseAdapter:
    """Every START loses arbitration; records when each START was sent."""

    def __init__(self):
        self._dec = EnhDecoder()
        self.starts: list[float] = []

    def on_send(self, sent: bytes) -> bytes:
        out = bytearray()
        for code, _data in self._dec.feed(sent):
            if code == START:
                self.starts.append(asyncio.get_running_loop().time())
                out += encode_symbol(FAILED, 0x10)
        return bytes(out)


def test_abandoned_request_is_not_retried():
    """A request that keeps losing arbitration must stop once its caller timed
    out -- a write may not go out after HA already reported it as failed."""
    async def inner():
        link = _Link()
        link.adapter = adapter = _AlwaysLoseAdapter()
        eng = EbusEngine(link.send, link.recv, REG)
        eng.ACTIVE_DEADLINE = 0.01
        eng.START_MARGIN = 0.0
        eng.MAX_ATTEMPTS = 1000  # retries alone would outlast the caller
        task = asyncio.create_task(eng.run())
        loop = asyncio.get_running_loop()
        rtask = asyncio.create_task(eng.read(BY["Statenumber"], timeout=0.1))
        gave_up: list[float] = []
        rtask.add_done_callback(lambda _t: gave_up.append(loop.time()))
        end = loop.time() + 0.3
        while loop.time() < end:  # a busy bus: idle SYNs keep coming
            link.inject(encode_symbol(RECEIVED, SYN))
            await asyncio.sleep(0.005)
        with contextlib.suppress(TimeoutError):
            await rtask
        assert adapter.starts, "the read never started"
        assert not [t for t in adapter.starts if t > gave_up[0]]
        assert not eng._queue
        eng.stop()
        link.inject(b"")
        await asyncio.wait_for(task, 1)

    asyncio.run(inner())


def test_request_without_time_to_finish_is_not_started():
    """With less time left than one transaction may take, the request fails at
    once instead of starting and possibly landing after the caller gave up."""
    async def inner():
        link = _Link()
        link.adapter = adapter = _AlwaysLoseAdapter()
        eng = EbusEngine(link.send, link.recv, REG)
        eng.ACTIVE_DEADLINE, eng.START_MARGIN = 0.3, 0.1
        task = asyncio.create_task(eng.run())
        rtask = asyncio.create_task(eng.read(BY["Statenumber"], timeout=0.45))
        await asyncio.sleep(0.1)  # queued while the bus is busy: 0.35 s < 0.4 s left
        link.inject(encode_symbol(RECEIVED, SYN))
        try:
            await asyncio.wait_for(rtask, 0.5)  # fails long before its own timeout
        except TimeoutError as err:
            assert "no time left" in str(err)
        assert adapter.starts == []
        eng.stop()
        link.inject(b"")
        await asyncio.wait_for(task, 1)

    asyncio.run(inner())


def test_empty_answer_counts_as_unanswered_poll():
    """A slave answering a read with no data (SN=0) delivers no value: the poll
    is backed off like an unanswered one, nothing None is cached."""
    async def inner():
        link = _Link()
        msg = BY["Statenumber"]
        cmd = build_read_frame(0x38, "b509", "0dab00", QQ)[len(escape(bytes((QQ,)))):]
        link.adapter = _Adapter(cmd, _slave_wire(""))
        sched = PollScheduler([msg], base_interval=10.0)
        eng = EbusEngine(link.send, link.recv, REG, scheduler=sched)
        task = asyncio.create_task(eng.run())
        link.inject(encode_symbol(RECEIVED, SYN))
        await asyncio.sleep(0.05)
        assert eng.stats.polls_failed == 1 and eng.stats.polls_ok == 0
        assert value_key(msg, "Statenumber") not in eng.cache
        assert sched._items[(msg.zz, msg.name)].fails == 1
        eng.stop()
        link.inject(b"")
        await asyncio.wait_for(task, 1)

    asyncio.run(inner())


_Z1 = parse_csv("type,circuit,level,name,comment,qq,zz,pbsb,id,*name,part,type,"
                "divisor/values,unit,comment\n"
                "w,,,Z1DayTemp,,,15,b524,02,temp,,EXP,,Â°C,\n")[0]


def _engine_write(sim_kwargs: dict):
    """Write Z1DayTemp=21.5 through the engine against a simulated bus; returns
    (simulator, engine, exception or None)."""
    from test_active_write import _BusSim

    frame = build_read_frame(0x15, "b524", "", QQ, _Z1.encode({"Z1DayTemp": 21.5}))
    sim = _BusSim(frame, **sim_kwargs)

    async def inner():
        link = _Link()

        class _Wrap:
            _dec = EnhDecoder()

            def on_send(self, data: bytes) -> bytes:
                return b"".join(sim.respond(c, d) for c, d in self._dec.feed(data))

        link.adapter = _Wrap()
        eng = EbusEngine(link.send, link.recv, REG, allow_write=True)
        eng.ACTIVE_DEADLINE = 0.5
        task = asyncio.create_task(eng.run())
        wtask = asyncio.create_task(eng.write(_Z1, {"Z1DayTemp": 21.5}, timeout=1.5))
        await asyncio.sleep(0)
        for _ in range(40):  # idle SYNs keep coming, as on a real bus
            link.inject(encode_symbol(RECEIVED, SYN))
            await asyncio.sleep(0.02)
        err = None
        try:
            await asyncio.wait_for(wtask, 2)
        except Exception as exc:
            err = exc
        eng.stop()
        link.inject(b"")
        await asyncio.wait_for(task, 1)
        return eng, err

    eng, err = asyncio.run(inner())
    return sim, eng, err


def test_engine_write_to_slave_completes_after_answer():
    """The path Home Assistant uses: a write through the engine is reported done
    only after the slave answered; its closing ACK/SYN echoes are harmless."""
    from test_active_write import _answer

    sim, eng, err = _engine_write({"answers": [_answer("")]})
    assert err is None and eng.stats.writes == 1 and sim.answered == 1
    assert sim.commands == 1 and sim.sent[-2:] == [ACK, SYN]


def test_engine_accepted_write_with_broken_tail_is_sent_once():
    # ACKed = applied; a garbled echo of our NAK afterwards is a "collision" the
    # engine would otherwise retry -- re-sending the setpoint up to 12 times
    from test_active_write import _answer

    sim, eng, err = _engine_write({"answers": [_answer("", crc=0x12)], "nak_echo": 0x12})
    assert err is None and eng.stats.writes == 1
    assert sim.commands == 1


def test_engine_write_colliding_on_its_last_byte_is_sent_once():
    # the whole command was on the bus: it may have landed -- say so, never resend
    sim, _eng, err = _engine_write({"last_echo": 0x12})
    assert isinstance(err, WriteUncertain)
    assert sim.commands == 1 and sim.starts == 1


class _EchoOnly:
    """Echoes what we send and wins every arbitration, nothing else; the test
    injects the destination's replies itself (to delay or drop them)."""

    def __init__(self):
        self._dec = EnhDecoder()
        self.sent: list[int] = []
        self.starts = 0

    def on_send(self, data: bytes) -> bytes:
        out = bytearray()
        for code, value in self._dec.feed(data):
            if code == START:
                self.starts += 1
                out += encode_symbol(STARTED, value)
            elif code == SEND:
                self.sent.append(value)
                out += encode_symbol(RECEIVED, value)
        return bytes(out)


def test_engine_late_ack_still_counts():
    """An ACK arriving after the deadline means the write was applied: success,
    not 'timeout' (a caller would otherwise retry an applied setpoint)."""
    frame = build_read_frame(0x15, "b524", "", QQ, _Z1.encode({"Z1DayTemp": 21.5}))

    async def inner():
        link = _Link()
        link.adapter = adapter = _EchoOnly()
        eng = EbusEngine(link.send, link.recv, REG, allow_write=True)
        eng.ACTIVE_DEADLINE = 0.05
        eng.START_MARGIN = 0.0
        task = asyncio.create_task(eng.run())
        wtask = asyncio.create_task(eng.write(_Z1, {"Z1DayTemp": 21.5}, timeout=1.0))
        await asyncio.sleep(0)
        link.inject(encode_symbol(RECEIVED, SYN))
        await asyncio.sleep(0.02)
        assert len(adapter.sent) == len(frame) - 1  # the whole command is out
        await asyncio.sleep(0.1)  # past the deadline, then the ACK arrives
        link.inject(encode_symbol(RECEIVED, ACK))
        await asyncio.wait_for(wtask, 1)
        assert eng.stats.writes == 1 and adapter.starts == 1
        eng.stop()
        link.inject(b"")
        await asyncio.wait_for(task, 1)

    asyncio.run(inner())


def test_reconnect_mid_write_fails_the_caller_at_once():
    async def inner():
        link = _Link()
        link.adapter = _EchoOnly()
        eng = EbusEngine(link.send, link.recv, REG, allow_write=True)
        task = asyncio.create_task(eng.run())
        wtask = asyncio.create_task(eng.write(_Z1, {"Z1DayTemp": 21.5}, timeout=5.0))
        await asyncio.sleep(0)
        link.inject(encode_symbol(RECEIVED, SYN))
        await asyncio.sleep(0.02)  # command sent, waiting for the ACK
        eng.attach(link.send, link.recv)  # the supervisor reconnected
        with pytest.raises(WriteUncertain):
            await asyncio.wait_for(wtask, 0.5)  # not the full 5 s
        eng.stop()
        link.inject(b"")
        await asyncio.wait_for(task, 1)

    asyncio.run(inner())


def test_read_raw_returns_the_answer_bytes():
    async def inner():
        link = _Link()
        cmd = build_read_frame(0x38, "b509", "24", QQ)[len(escape(bytes((QQ,)))):]
        link.adapter = _Adapter(cmd, _slave_wire("00414243"))
        eng = EbusEngine(link.send, link.recv, REG)
        eng.ACTIVE_DEADLINE = 1.0
        task = asyncio.create_task(eng.run())
        rtask = asyncio.create_task(eng.read_raw(0x38, "b509", "24", timeout=2))
        await asyncio.sleep(0)
        link.inject(encode_symbol(RECEIVED, SYN))
        assert await asyncio.wait_for(rtask, 2) == bytes.fromhex("00414243")
        assert eng.cache == {}  # no definition, nothing cached
        eng.stop()
        link.inject(b"")
        await asyncio.wait_for(task, 1)

    asyncio.run(inner())


def test_read_raw_without_an_answer_fails_the_call_not_the_engine():
    async def inner():
        link = _Link()
        cmd = build_read_frame(0x38, "b509", "24", QQ)[len(escape(bytes((QQ,)))):]
        link.adapter = _Adapter(cmd, b"\xff")  # NAK, the repeat goes unanswered
        eng = EbusEngine(link.send, link.recv, REG)
        eng.ACTIVE_DEADLINE = 0.3
        task = asyncio.create_task(eng.run())
        rtask = asyncio.create_task(eng.read_raw(0x38, "b509", "24", timeout=2))
        await asyncio.sleep(0)
        link.inject(encode_symbol(RECEIVED, SYN))
        with pytest.raises((ReadError, TimeoutError)):
            await asyncio.wait_for(rtask, 3)
        assert not task.done()
        eng.stop()
        link.inject(b"")
        await asyncio.wait_for(task, 1)

    asyncio.run(inner())


@pytest.mark.parametrize("zz,pbsb,msgid", [(0x38, "b5", "24"), (0x38, "b5091", "24"),
                                           (0x38, "b509", "2x"), (0x138, "b509", "24"),
                                           (0x38, "b509", "00" * 17)])
def test_read_raw_rejects_malformed_arguments_before_the_bus(zz, pbsb, msgid):
    eng = EbusEngine(None, None, REG)
    with pytest.raises(ValueError):
        asyncio.run(eng.read_raw(zz, pbsb, msgid))
    assert not eng._queue  # never queued for the bus loop


def test_read_refuses_a_write_message():
    eng = EbusEngine(None, None, REG)
    with pytest.raises(ValueError):
        asyncio.run(eng.read(_Z1))


def test_active_read_interleaved():
    async def inner():
        link = _Link()
        msg = BY["Statenumber"]
        cmd = build_read_frame(0x38, "b509", "0dab00", QQ)[len(escape(bytes((QQ,)))):]
        link.adapter = _Adapter(cmd, _slave_wire("1f"))  # 0x1f -> "sommer"
        eng = EbusEngine(link.send, link.recv, REG)
        eng.ACTIVE_DEADLINE = 1.0  # below the request timeout, so the read starts
        task = asyncio.create_task(eng.run())
        rtask = asyncio.create_task(eng.read(msg, timeout=2))
        await asyncio.sleep(0)                      # let the read enqueue
        link.inject(encode_symbol(RECEIVED, SYN))   # bus idle -> engine starts the read
        result = await asyncio.wait_for(rtask, 2)
        assert result == {"Statenumber": "sommer"}
        assert eng.cache[value_key(msg, "Statenumber")] == "sommer"
        eng.stop()
        link.inject(b"")
        await asyncio.wait_for(task, 1)

    asyncio.run(inner())


async def _stop(eng, link, task):
    eng.stop()
    link.inject(b"")
    await asyncio.wait_for(task, 1)


def test_undecodable_telegram_does_not_stop_the_engine(monkeypatch):
    async def inner():
        link = _Link()
        eng = EbusEngine(link.send, link.recv, MessageRegistry(parse_csv(CSV)))
        real = eng.registry.decode
        calls = []

        def decode(tg):
            calls.append(tg)
            if len(calls) == 1:
                raise ValueError("broken definition")
            return real(tg)

        monkeypatch.setattr(eng.registry, "decode", decode)
        task = asyncio.create_task(eng.run())
        frame = encode_received_frame(bytes.fromhex("3138b509030d1800740003910100bb00"))
        link.inject(frame)
        link.inject(frame)
        await asyncio.sleep(0.05)
        assert not task.done()
        assert eng.cache[value_key(BY["FlowTemp"], "FlowTemp")] == 25.0625
        await _stop(eng, link, task)

    asyncio.run(inner())


def test_failing_value_callback_does_not_stop_the_engine():
    def boom(msg, values):
        raise RuntimeError("consumer bug")

    async def inner():
        link = _Link()
        eng = EbusEngine(link.send, link.recv, REG, on_value=boom)
        task = asyncio.create_task(eng.run())
        link.inject(encode_received_frame(bytes.fromhex("3138b509030d1800740003910100bb00")))
        await asyncio.sleep(0.05)
        assert not task.done()
        assert eng.cache[value_key(BY["FlowTemp"], "FlowTemp")] == 25.0625
        await _stop(eng, link, task)

    asyncio.run(inner())


def test_unexpected_error_fails_only_the_request_in_flight(monkeypatch):
    async def inner():
        link = _Link()
        link.adapter = _EchoOnly()
        eng = EbusEngine(link.send, link.recv, REG)
        task = asyncio.create_task(eng.run())
        rtask = asyncio.create_task(eng.read(BY["Statenumber"], timeout=5.0))
        await asyncio.sleep(0)
        link.inject(encode_symbol(RECEIVED, SYN))  # the read starts and sends
        await asyncio.sleep(0.02)

        async def broken():
            raise RuntimeError("bug")

        monkeypatch.setattr(eng, "_finish_active", broken)
        link.inject(b"".join(encode_symbol(RECEIVED, b) for b in _slave_wire("1f")))
        with pytest.raises(ReadError, match="internal error"):
            await asyncio.wait_for(rtask, 1)  # at once, not after 5 s
        monkeypatch.undo()
        link.inject(encode_received_frame(bytes.fromhex("3138b509030d1800740003910100bb00")))
        await asyncio.sleep(0.05)
        assert not task.done()  # the loop runs on and still decodes
        assert eng.cache[value_key(BY["FlowTemp"], "FlowTemp")] == 25.0625
        await _stop(eng, link, task)

    asyncio.run(inner())


def test_link_end_fails_the_request_in_flight_at_once():
    async def inner():
        link = _Link()
        link.adapter = _EchoOnly()
        eng = EbusEngine(link.send, link.recv, REG, allow_write=True)
        task = asyncio.create_task(eng.run())
        wtask = asyncio.create_task(eng.write(_Z1, {"Z1DayTemp": 21.5}, timeout=5.0))
        await asyncio.sleep(0)
        link.inject(encode_symbol(RECEIVED, SYN))
        await asyncio.sleep(0.02)  # the whole command is out, no ACK yet
        link.inject(b"")  # EOF: run() ends, no reconnect yet
        await asyncio.wait_for(task, 1)
        with pytest.raises(WriteUncertain):
            await asyncio.wait_for(wtask, 0.5)  # not the full 5 s
        assert not eng.stats.connected

    asyncio.run(inner())


def test_send_failure_ends_the_loop_and_fails_the_request():
    async def inner():
        link = _Link()

        async def send(data):
            raise ConnectionResetError("gone")

        eng = EbusEngine(send, link.recv, REG)
        task = asyncio.create_task(eng.run())
        rtask = asyncio.create_task(eng.read(BY["Statenumber"], timeout=5.0))
        await asyncio.sleep(0)
        link.inject(encode_symbol(RECEIVED, SYN))  # START cannot be sent
        await asyncio.wait_for(task, 1)  # run() ends like on a receive error
        assert not eng.stats.connected
        with pytest.raises(ReadError):
            await asyncio.wait_for(rtask, 0.5)

    asyncio.run(inner())


def test_malformed_requests_fail_the_call_not_the_loop():
    eng = EbusEngine(None, None, REG, allow_write=True)
    long = parse_csv("type,circuit,level,name,comment,qq,zz,pbsb,id\n"
                     "w,,,Big,,,15,b524,02000000,a,,ULG,,,,b,,ULG,,,,"
                     "c,,ULG,,,,d,,ULG,,,\n")[0]
    with pytest.raises(ValueError):  # 4 id + 16 data bytes > 16
        asyncio.run(eng.write(long, {"a": 0, "b": 0, "c": 0, "d": 0}))
    bad = parse_csv("type,circuit,level,name,comment,qq,zz,pbsb,id\n"
                    "r,,,Bad,,,15,b5,01,value,,UCH,,,\n")[0]
    with pytest.raises(ValueError):
        asyncio.run(eng.read(bad))
    with pytest.raises(ValueError, match="shorter than one transaction"):
        asyncio.run(eng.read(BY["Statenumber"], timeout=1.0))
    assert not eng._queue


class _SilentArbitration:
    """Swallows every START (the adapter waits for a free SYN slot); records the
    symbols the host sends."""

    def __init__(self):
        self._dec = EnhDecoder()
        self.events: list[tuple[int, int]] = []

    def on_send(self, data: bytes) -> bytes:
        self.events += self._dec.feed(data)
        return b""


def test_arbitration_past_its_deadline_is_withdrawn():
    async def inner():
        link = _Link()
        link.adapter = adapter = _SilentArbitration()
        eng = EbusEngine(link.send, link.recv, REG)
        eng.ACTIVE_DEADLINE, eng.START_MARGIN = 0.05, 0.0
        task = asyncio.create_task(eng.run())
        rtask = asyncio.create_task(eng.read(BY["Statenumber"], timeout=1.0))
        await asyncio.sleep(0)
        link.inject(encode_symbol(RECEIVED, SYN))
        await asyncio.sleep(0.1)
        link.inject(encode_symbol(RECEIVED, SYN))  # an event past the deadline
        await asyncio.sleep(0.02)
        assert adapter.events[0] == (START, QQ)
        assert (START, SYN) in adapter.events  # START with SYN cancels it
        rtask.cancel()
        with contextlib.suppress(ReadError, asyncio.CancelledError):
            await rtask
        await _stop(eng, link, task)

    asyncio.run(inner())


def test_telegram_passing_while_arbitrating_is_decoded():
    async def inner():
        link = _Link()
        link.adapter = _SilentArbitration()
        eng = EbusEngine(link.send, link.recv, REG)
        task = asyncio.create_task(eng.run())
        rtask = asyncio.create_task(eng.read(BY["Statenumber"], timeout=5.0))
        await asyncio.sleep(0)
        link.inject(encode_symbol(RECEIVED, SYN))  # START goes out, not yet won
        await asyncio.sleep(0.01)
        # another master's telegram in the slot before our arbitration
        link.inject(encode_received_frame(bytes.fromhex("3138b509030d1800740003910100bb00")))
        await asyncio.sleep(0.05)
        assert eng.cache[value_key(BY["FlowTemp"], "FlowTemp")] == 25.0625
        rtask.cancel()
        with contextlib.suppress(ReadError, asyncio.CancelledError):
            await rtask
        await _stop(eng, link, task)

    asyncio.run(inner())


def test_poll_failing_internally_is_backed_off(monkeypatch):
    async def inner():
        link = _Link()
        link.adapter = _EchoOnly()
        import time
        sched = PollScheduler([BY["Statenumber"]], base_interval=1.0)
        for item in sched._items.values():  # due now (monotonic starts near 0 on CI)
            item.last_update = time.monotonic() - 10
        eng = EbusEngine(link.send, link.recv, REG, scheduler=sched)
        task = asyncio.create_task(eng.run())

        def broken(self, code, data):
            raise RuntimeError("bug")

        monkeypatch.setattr(type(eng.registry), "decode", lambda self, tg: None)
        from aioebus.active import _CommandDriver
        monkeypatch.setattr(_CommandDriver, "_step", broken)
        for _ in range(5):
            link.inject(encode_symbol(RECEIVED, SYN))
            await asyncio.sleep(0.01)
        assert eng.stats.polls_failed == 1  # failed once, then backed off:
        assert sched.next_due(time.monotonic()) is None  # not restarted at every idle bus
        await _stop(eng, link, task)

    asyncio.run(asyncio.wait_for(inner(), 5))  # a restart loop must fail, not hang


def test_accepted_write_succeeds_when_the_link_ends():
    async def inner():
        link = _Link()
        link.adapter = _EchoOnly()
        eng = EbusEngine(link.send, link.recv, REG, allow_write=True)
        task = asyncio.create_task(eng.run())
        wtask = asyncio.create_task(eng.write(_Z1, {"Z1DayTemp": 21.5}, timeout=5.0))
        await asyncio.sleep(0)
        link.inject(encode_symbol(RECEIVED, SYN))
        await asyncio.sleep(0.02)
        link.inject(encode_symbol(RECEIVED, ACK))  # applied; the answer never comes
        await asyncio.sleep(0.02)
        link.inject(b"")
        await asyncio.wait_for(task, 1)
        await asyncio.wait_for(wtask, 0.5)  # success, not WriteUncertain
        assert eng.stats.writes == 1

    asyncio.run(inner())


def test_stray_started_releases_the_bus():
    async def inner():
        link = _Link()
        link.adapter = adapter = _SilentArbitration()
        eng = EbusEngine(link.send, link.recv, REG)
        task = asyncio.create_task(eng.run())
        link.inject(encode_symbol(STARTED, QQ))  # a late win nobody waits for
        await asyncio.sleep(0.02)
        assert adapter.events == [(SEND, SYN)]
        await _stop(eng, link, task)

    asyncio.run(inner())


def test_read_identification_through_the_engine(monkeypatch):
    # the four b509 reads concatenate to the serial (see scan.decode_identification)
    parts = {"24": b"\x0021261300", "25": b"\x0010045478", "26": b"\x00<<0101234", "27": b"\x00N5"}
    calls = []

    async def read_raw(zz, pbsb, msgid, timeout=6.0):
        calls.append((zz, pbsb, msgid))
        return parts[msgid]

    eng = EbusEngine(None, None, REG)
    monkeypatch.setattr(eng, "read_raw", read_raw)
    ident = asyncio.run(eng.read_identification(0x15))
    assert ident is not None and ident.article == "0010045478" and ident.year == 2026
    assert calls == [(0x15, "b509", m) for m in ("24", "25", "26", "27")]

    async def silent(zz, pbsb, msgid, timeout=6.0):
        raise ReadError("no answer from slave")

    monkeypatch.setattr(eng, "read_raw", silent)
    assert asyncio.run(eng.read_identification(0x15)) is None


def test_wait_for_traffic_and_running_flag():
    async def inner():
        link = _Link()
        eng = EbusEngine(link.send, link.recv, REG)
        assert not eng.running
        assert not await eng.wait_for_traffic(0.01)  # not running: nothing arrives
        task = asyncio.create_task(eng.run())
        await asyncio.sleep(0)
        assert eng.running
        link.inject(encode_symbol(RECEIVED, SYN))
        assert await eng.wait_for_traffic(1)
        await _stop(eng, link, task)
        assert not eng.running

    asyncio.run(inner())


def test_scan_through_the_engine():
    async def inner():
        link = _Link()
        cmd = build_read_frame(0x08, "0704", "", QQ)[len(escape(bytes((QQ,)))):]
        link.adapter = _Adapter(cmd, _slave_wire("b5484d55303009025103"))
        eng = EbusEngine(link.send, link.recv, REG)
        task = asyncio.create_task(eng.run())
        stask = asyncio.create_task(eng.scan(0x08, timeout=4))
        await asyncio.sleep(0)
        link.inject(encode_symbol(RECEIVED, SYN))
        scan = await asyncio.wait_for(stask, 4)
        assert (scan.ident, scan.sw, scan.hw) == ("HMU00", "0902", "5103")
        await _stop(eng, link, task)

    asyncio.run(inner())


def test_explicit_read_tries_again_when_the_answer_is_skipped():
    # the slave ACKs the read but stays silent (the bus goes idle); a read has no
    # side effect, so it is tried again instead of failing the caller
    async def inner():
        link = _Link()
        link.adapter = adapter = _EchoOnly()
        eng = EbusEngine(link.send, link.recv, REG)
        task = asyncio.create_task(eng.run())
        rtask = asyncio.create_task(eng.read_raw(0x38, "b509", "24", timeout=4))
        await asyncio.sleep(0)
        link.inject(encode_symbol(RECEIVED, SYN))
        await asyncio.sleep(0.02)  # command echoed
        link.inject(encode_symbol(RECEIVED, ACK) + encode_symbol(RECEIVED, SYN))
        await asyncio.sleep(0.02)
        assert not rtask.done()  # not given up after one silent answer
        link.inject(encode_symbol(RECEIVED, SYN))  # idle: the second try starts
        await asyncio.sleep(0.02)
        link.inject(b"".join(encode_symbol(RECEIVED, b) for b in _slave_wire("00414243")))
        assert await asyncio.wait_for(rtask, 4) == bytes.fromhex("00414243")
        assert adapter.starts == 2
        await _stop(eng, link, task)

    asyncio.run(inner())


def test_engine_accepted_write_without_answer_is_sent_once():
    sim, eng, err = _engine_write({"idle_after_ack": True})
    assert err is None and sim.commands == 1


def test_engine_write_is_never_resent_after_a_timeout():
    # the whole command went out, then silence (no ACK): it may have landed, so
    # the engine says so and never sends it again (unlike a lost arbitration)
    sim, _eng, err = _engine_write({"cmd_replies": ()})
    assert isinstance(err, WriteUncertain)
    assert sim.commands == 1


def test_link_end_fails_the_queued_requests_at_once():
    async def inner():
        link = _Link()
        link.adapter = _EchoOnly()
        eng = EbusEngine(link.send, link.recv, REG)
        task = asyncio.create_task(eng.run())
        first = asyncio.create_task(eng.read_raw(0x38, "b509", "24", timeout=5))
        second = asyncio.create_task(eng.read_raw(0x38, "b509", "25", timeout=5))
        await asyncio.sleep(0)
        link.inject(encode_symbol(RECEIVED, SYN))  # the first starts, the second waits
        await asyncio.sleep(0.02)
        link.inject(b"")  # the link ends
        for req in (first, second):
            with pytest.raises(ReadError):
                await asyncio.wait_for(req, 0.5)  # not the full 5 s
        await asyncio.wait_for(task, 1)
        # while it is down, a new request fails at once instead of queueing
        with pytest.raises(ReadError, match="not connected"):
            await asyncio.wait_for(eng.read_raw(0x38, "b509", "24", timeout=5), 0.5)
        eng.attach(link.send, link.recv)  # reconnected: requests queue again
        task = asyncio.create_task(eng.run())
        req = asyncio.create_task(eng.read_raw(0x38, "b509", "24", timeout=5))
        await asyncio.sleep(0.02)
        assert not req.done()
        req.cancel()
        await _stop(eng, link, task)

    asyncio.run(inner())


def test_read_with_arguments_sends_and_decodes_them():
    msg = parse_csv("type,circuit,level,name,comment,qq,zz,pbsb,id,*name,part,type\n"
                    "r,,,Errorhistory,,,38,b509,11,index,m,UCH,,,,error,,UIN\n")[0]
    request = msg.encode({"index": 3})
    cmd = build_read_frame(0x38, "b509", "", QQ, request)[1:]

    async def inner():
        link = _Link()
        link.adapter = _Adapter(cmd, _slave_wire("2a00"))
        eng = EbusEngine(link.send, link.recv, REG)
        task = asyncio.create_task(eng.run())
        rtask = asyncio.create_task(eng.read(msg, args={"index": 3}))
        await asyncio.sleep(0)
        link.inject(encode_symbol(RECEIVED, SYN))
        values = await asyncio.wait_for(rtask, 2)
        assert values == {"Errorhistory index": 3, "Errorhistory error": 42}
        await _stop(eng, link, task)

    asyncio.run(inner())


def test_only_valid_destinations_and_active_writes_are_sent():
    eng = EbusEngine(None, None, REG, allow_write=True)
    hdr = "type,circuit,level,name,comment,qq,zz,pbsb,id\n"
    passive = parse_csv(hdr + "uw,,,Passive,,,15,b509,0e,value,,UCH,,,\n")[0]
    with pytest.raises(ValueError, match="not a write"):
        asyncio.run(eng.write(passive, {"value": 1}))
    to_syn = parse_csv(hdr + "w,,,Bad,,,aa,b509,0e,value,,UCH,,,\n")[0]
    with pytest.raises(ValueError, match="destination"):
        asyncio.run(eng.write(to_syn, {"value": 1}))
    for zz in (0xAA, 0xA9, 0x10, 0xFE, 0x100):
        with pytest.raises(ValueError, match="slave"):
            asyncio.run(eng.read_raw(zz, "0704", ""))
    assert not eng._queue


# -- write and read back, restore, a missing or silent link ----------------

_SET = parse_csv("type,circuit,level,name,comment,qq,zz,pbsb,id\n"
                 "w,,,Z1DayTemp,,,15,b524,02,value,,D2C,,,\n"
                 "r,,,Z1DayTemp,,,15,b524,01,value,,D2C,,,\n")


def _confirmed(write_error=None, read_error=None, read_value=None):
    """write_confirmed with the bus calls replaced: (outcome, cache)."""
    eng = EbusEngine(allow_write=True)
    write, read = _SET
    key = value_key(read, "Z1DayTemp")

    async def fake_write(msg, values, timeout):
        if write_error is not None:
            raise write_error

    async def fake_read(msg, timeout):
        assert msg is read
        if read_error is not None:
            raise read_error
        eng.cache[key] = read_value

    eng.write, eng.read = fake_write, fake_read
    outcome = asyncio.run(eng.write_confirmed(write, {"Z1DayTemp": 21.5}, read_back=read))
    return outcome, eng.cache.get(key, "unset")


def test_write_confirmed_shows_what_the_device_took():
    outcome, cached = _confirmed(read_value=21.0)
    assert outcome.read_back and outcome.uncertain is None and cached == 21.0


def test_write_confirmed_without_read_back_caches_the_written_value():
    outcome, cached = _confirmed(read_error=ReadError("no answer from slave"))
    assert not outcome.read_back and cached == 21.5
    eng = EbusEngine(allow_write=True)

    async def fake_write(msg, values, timeout):
        pass

    eng.write = fake_write
    outcome = asyncio.run(eng.write_confirmed(_SET[0], {"value": 20}))  # no read message
    assert not outcome.read_back and eng.cache == {value_key(_SET[0], "Z1DayTemp"): 20}


def test_unconfirmed_write_is_reported_and_never_cached_as_written():
    uncertain = WriteUncertain("collision: echo mismatch")
    outcome, cached = _confirmed(write_error=uncertain, read_value=21.5)
    assert outcome.uncertain is uncertain and outcome.read_back and cached == 21.5
    outcome, cached = _confirmed(write_error=uncertain, read_error=TimeoutError())
    assert outcome.uncertain is uncertain and not outcome.read_back and cached == "unset"


def test_failed_write_raises_and_reads_nothing_back():
    with pytest.raises(ReadError, match="NAK"):
        _confirmed(write_error=ReadError("command NAKed by slave"))


def test_restore_drops_retired_registers_of_known_devices_only():
    eng = EbusEngine(registry=REG)
    eng.restore([(("38", "FlowTemp", "FlowTemp"), 40.5),
                 (("38", "Retired", "Retired"), 1),  # device known, register gone
                 (("18", "FlowTemp", "FlowTemp"), 38.0)])  # device missed this scan
    assert eng.cache == {("38", "FlowTemp", "FlowTemp"): 40.5,
                         ("18", "FlowTemp", "FlowTemp"): 38.0}


def test_an_engine_without_a_link_fails_requests_at_once():
    eng = EbusEngine(registry=REG)
    with pytest.raises(ReadError, match="not connected"):
        asyncio.run(eng.read(BY["FlowTemp"]))
    asyncio.run(eng.run())  # ends at once: nothing to pump
    assert not eng.running and not eng.stats.connected


def test_a_silent_link_ends_the_run_and_fails_the_waiting_caller():
    async def inner():
        link = _Link()
        silent = asyncio.Event()

        async def recv():
            await silent.wait()
            raise TimeoutError  # what Link.recv raises after RECV_TIMEOUT

        eng = EbusEngine(link.send, recv, REG)
        task = asyncio.create_task(eng.run())
        read = asyncio.create_task(eng.read(BY["FlowTemp"]))
        await asyncio.sleep(0.01)
        silent.set()
        await asyncio.wait_for(task, 1)
        with pytest.raises(ReadError, match="connection lost"):
            await read
        assert not eng.stats.connected

    asyncio.run(inner())


# -- real frames as an adapter stream ---------------------------------------


_FRAME_CSV = """\
type,circuit,level,name,comment,qq,zz,pbsb,id,*name,part,type,divisor/values,unit,comment
*r,elo,,,,,38,,
r1,,,FlowTemp,flow temperature,,,b509,0d1800,value,,D2C,,°C,,ign,,IGN:1,,,
r,,,ModulationDesired,modulation setpoint,,,b509,0d2e00,value,,SIN,10,%,
r1,,,Statenumber,status number,,,b509,0dab00,value,,UCH,0=kein_bedarf;31=sommer,,
"""


_FRAME_REGISTRY = MessageRegistry(parse_csv(_FRAME_CSV))


_FRAMES = [
    ("3138b509030d1800740003910100bb00", ("FlowTemp", 25.0625)),
    ("3138b509030d2e004e000271022b00", ("ModulationDesired", 62.5)),
    ("3138b509030dab001f00011f8400", ("Statenumber", "sommer")),
]


def _engine_decodes(chunks: list[bytes]) -> list[tuple[str, object]]:
    """Feed adapter chunks to an engine (no writes); the values it decoded."""
    import asyncio

    from aioebus.engine import EbusEngine

    got: list[tuple[str, object]] = []

    async def inner():
        queue: asyncio.Queue = asyncio.Queue()
        for chunk in [*chunks, b""]:
            queue.put_nowait(chunk)

        async def send(_data: bytes) -> None:
            raise AssertionError("a passive engine sends nothing")

        eng = EbusEngine(send, queue.get, _FRAME_REGISTRY,
                         on_value=lambda m, v: got.append((m.name, next(iter(v.values())))))
        await asyncio.wait_for(eng.run(), 2)

    asyncio.run(inner())
    return got


def test_engine_decodes_real_frames():
    stream = [encode_received_frame(bytes.fromhex(raw)) for raw, _ in _FRAMES]
    assert _engine_decodes(stream) == [exp for _, exp in _FRAMES]


def test_decoding_survives_fragmentation():
    # feed the whole stream one byte at a time; the stateful decoder must not care
    stream = b"".join(encode_received_frame(bytes.fromhex(r)) for r, _ in _FRAMES)
    assert _engine_decodes([stream[i:i + 1] for i in range(len(stream))]) == [
        exp for _, exp in _FRAMES]


def test_another_masters_unanswered_read_is_counted():
    # the gateway (f1) reads the controller (15), which ACKs but never answers;
    # an answered read is not counted
    from aioebus.frame import crc8
    head = bytes.fromhex("f115b52406020000003600")
    lost = head + bytes([crc8(head), 0x00])

    async def inner():
        link = _Link()
        eng = EbusEngine(link.send, link.recv, REG)
        task = asyncio.create_task(eng.run())
        link.inject(encode_received_frame(lost))
        link.inject(encode_received_frame(bytes.fromhex("3138b509030d1800740003910100bb00")))
        await asyncio.sleep(0.05)
        assert eng.meter.unanswered_per_minute(eng.stats.last_telegram) is not None
        assert len(eng.meter._unanswered) == 1
        assert eng.meter.utilization(eng.stats.last_telegram) > 0
        eng.stop()
        link.inject(b"")
        await asyncio.wait_for(task, 1)

    asyncio.run(inner())


def test_scheduled_polls_give_way_to_a_busy_master():
    from aioebus.engine import YIELD_COUNT, YIELD_MAX, YIELD_WINDOW
    eng = EbusEngine()
    assert not eng._yielding(100.0)  # nobody to yield to
    eng.yield_to = {0xF1}
    for i in range(YIELD_COUNT):  # the gateway reads the system: a burst
        eng.meter.sent(0xF1, 100.0 + i)
    assert eng._yielding(100.0 + YIELD_COUNT)
    assert eng.stats.yields == 1
    # held at most YIELD_MAX: then one poll goes through, and it holds again
    busy_until = 100.0 + YIELD_COUNT + YIELD_MAX + 1
    for t in range(int(100 + YIELD_COUNT), int(busy_until) + 1):
        eng.meter.sent(0xF1, float(t))
    assert not eng._yielding(busy_until)
    assert eng._yielding(busy_until + 0.5)
    # quiet again: polls go on
    assert not eng._yielding(busy_until + YIELD_WINDOW + 1)


def _stalled_write(ack: bool):
    """A write whose link stalls after the command went out (no more bytes, so
    the engine's own deadline never runs): the caller's timeout ends it."""
    async def inner():
        link = _Link()
        link.adapter = _EchoOnly()
        eng = EbusEngine(link.send, link.recv, REG, allow_write=True)
        eng.ACTIVE_DEADLINE = 0.1
        eng.START_MARGIN = 0.0
        task = asyncio.create_task(eng.run())
        wtask = asyncio.create_task(eng.write(_Z1, {"Z1DayTemp": 21.5}, timeout=0.3))
        await asyncio.sleep(0)
        link.inject(encode_symbol(RECEIVED, SYN))
        await asyncio.sleep(0.02)  # the command is out
        if ack:
            link.inject(encode_symbol(RECEIVED, ACK))
        err = None
        try:
            await asyncio.wait_for(wtask, 1)
        except Exception as exc:
            err = exc
        eng.stop()
        link.inject(b"")
        await asyncio.wait_for(task, 1)
        return err

    return asyncio.run(inner())


def test_a_write_cut_off_by_a_stalled_link_is_uncertain():
    # it may still land: "failed" would invite a resend
    assert isinstance(_stalled_write(ack=False), WriteUncertain)


def test_a_write_acked_before_the_link_stalled_is_applied():
    assert _stalled_write(ack=True) is None


def test_the_winner_of_a_withdrawn_arbitration_is_still_decoded():
    # our cancelled START lost after all: FAILED carries the winner's first byte
    async def inner():
        link = _Link()
        eng = EbusEngine(link.send, link.recv, REG)
        task = asyncio.create_task(eng.run())
        tg = bytes.fromhex("1038b509030d1800740003910100bb00")
        tg = tg[:8] + bytes((crc8(escape(tg[:8])),)) + tg[9:]  # master CRC for qq 0x10
        out = encode_symbol(FAILED, tg[0])
        for b in tg[1:]:
            out += encode_symbol(RECEIVED, b)
        link.inject(out + encode_symbol(RECEIVED, SYN))
        await asyncio.sleep(0.05)
        assert eng.cache[value_key(BY["FlowTemp"], "FlowTemp")] == 25.0625
        eng.stop()
        link.inject(b"")
        await asyncio.wait_for(task, 1)

    asyncio.run(inner())


def test_restore_never_overwrites_a_value_read_since_the_start():
    eng = EbusEngine(registry=REG)
    eng.cache[("38", "FlowTemp", "FlowTemp")] = 41.0  # off the bus already
    eng.restore([(("38", "FlowTemp", "FlowTemp"), 40.5)])
    assert eng.cache == {("38", "FlowTemp", "FlowTemp"): 41.0}


# -- the command in one burst once the bus is won ---------------------------


class _Recording(_Link):
    """A link that also keeps each write the engine makes."""

    def __init__(self):
        super().__init__()
        self.writes: list[bytes] = []

    async def send(self, data: bytes) -> None:
        self.writes.append(data)
        await super().send(data)


def test_the_command_goes_to_the_adapter_in_one_write():
    cmd = build_read_frame(0x38, "b509", "0d1800", QQ)

    async def inner():
        link = _Recording()
        link.adapter = _Adapter(cmd[1:], _slave_wire("910100"))
        eng = EbusEngine(link.send, link.recv, REG, burst=True)
        eng.ACTIVE_DEADLINE, eng.START_MARGIN = 0.5, 0.0
        task = asyncio.create_task(eng.run())
        rtask = asyncio.create_task(eng.read(BY["FlowTemp"], timeout=1.0))
        await asyncio.sleep(0)
        link.inject(encode_symbol(RECEIVED, SYN))  # idle: the read starts
        assert (await asyncio.wait_for(rtask, 1))["FlowTemp"] == 25.0625
        sends = [[d for c, d in EnhDecoder().feed(w) if c == SEND] for w in link.writes]
        assert list(cmd[1:]) in sends  # ZZ..CRC in one write, not byte by byte
        eng.stop()
        link.inject(b"")
        await asyncio.wait_for(task, 1)

    asyncio.run(inner())


class _EchoesStop(_Adapter):
    """Echoes only the first bytes of the command, then the link goes quiet."""

    def __init__(self, cmd: bytes, echoed: int):
        super().__init__(cmd, b"")
        self.echoed = echoed

    def on_send(self, sent: bytes) -> bytes:
        out = bytearray()
        for code, data in self._dec.feed(sent):
            if code == START:
                out += encode_symbol(STARTED, data)
            elif code == SEND and self.i < self.echoed:
                out += encode_symbol(RECEIVED, self.cmd[self.i])
                self.i += 1
        return bytes(out)


def test_a_burst_cut_off_by_the_bus_ends_and_passive_decoding_goes_on():
    # the bus cut the telegram off (no more echoes, then a SYN): the attempt
    # ends as a collision and the engine decodes the bus passively again
    cmd = build_read_frame(0x38, "b509", "0dab00", QQ)

    async def inner():
        link = _Link()
        link.adapter = _EchoesStop(cmd[1:], echoed=2)
        msg = BY["Statenumber"]
        eng = EbusEngine(link.send, link.recv, REG, burst=True,
                         scheduler=PollScheduler([msg], base_interval=10.0))
        eng.ACTIVE_DEADLINE = 0.05
        task = asyncio.create_task(eng.run())
        link.inject(encode_symbol(RECEIVED, SYN))  # idle: the poll starts
        await asyncio.sleep(0.02)
        assert eng._active is not None  # waiting for the missing echoes
        link.inject(encode_symbol(RECEIVED, SYN))  # the bus went idle: cut off
        await asyncio.sleep(0.02)
        assert eng._active is None
        link.inject(encode_received_frame(bytes.fromhex("3138b509030d1800740003910100bb00")))
        await asyncio.sleep(0.02)
        assert eng.cache[value_key(BY["FlowTemp"], "FlowTemp")] == 25.0625
        eng.stop()
        link.inject(b"")
        await asyncio.wait_for(task, 1)

    asyncio.run(inner())


class _GarbledEcho(_EchoOnly):
    """Echoes the second command byte wrong (the bus garbled it)."""

    def on_send(self, data: bytes) -> bytes:
        out = bytearray()
        for code, value in self._dec.feed(data):
            if code == START:
                self.starts += 1
                out += encode_symbol(STARTED, value)
            elif code == SEND:
                self.sent.append(value)
                bad = len(self.sent) == 2
                out += encode_symbol(RECEIVED, value ^ 0x01 if bad else value)
        return bytes(out)


def test_a_burst_write_with_a_garbled_echo_is_uncertain_not_resent():
    # the whole command was with the adapter: it may have landed, so it is not
    # sent again blindly
    async def inner():
        link = _Link()
        link.adapter = adapter = _GarbledEcho()
        eng = EbusEngine(link.send, link.recv, REG, allow_write=True, burst=True)
        eng.ACTIVE_DEADLINE, eng.START_MARGIN = 0.5, 0.0
        task = asyncio.create_task(eng.run())
        wtask = asyncio.create_task(eng.write(_Z1, {"Z1DayTemp": 21.5}, timeout=1.0))
        await asyncio.sleep(0)
        link.inject(encode_symbol(RECEIVED, SYN))
        with pytest.raises(WriteUncertain):
            await asyncio.wait_for(wtask, 1)
        assert adapter.starts == 1
        eng.stop()
        link.inject(b"")
        await asyncio.wait_for(task, 1)

    asyncio.run(inner())


def test_by_default_each_byte_waits_for_its_echo():
    cmd = build_read_frame(0x38, "b509", "0d1800", QQ)

    async def inner():
        link = _Recording()
        link.adapter = _Adapter(cmd[1:], _slave_wire("910100"))
        eng = EbusEngine(link.send, link.recv, REG)
        eng.ACTIVE_DEADLINE, eng.START_MARGIN = 0.5, 0.0
        task = asyncio.create_task(eng.run())
        rtask = asyncio.create_task(eng.read(BY["FlowTemp"], timeout=1.0))
        await asyncio.sleep(0)
        link.inject(encode_symbol(RECEIVED, SYN))
        assert (await asyncio.wait_for(rtask, 1))["FlowTemp"] == 25.0625
        sends = [[d for c, d in EnhDecoder().feed(w) if c == SEND] for w in link.writes]
        assert max(len(s) for s in sends) <= 2  # one command byte per write (ACK+SYN at the end)
        eng.stop()
        link.inject(b"")
        await asyncio.wait_for(task, 1)

    asyncio.run(inner())


# -- echo timing (measurement only) ------------------------------------------


class _SlowLink(_Link):
    """Answers the ``slow``-th write only after ``delay`` seconds."""

    def __init__(self, slow: int, delay: float):
        super().__init__()
        self.slow, self.delay, self.n = slow, delay, 0

    async def send(self, data: bytes) -> None:
        assert self.adapter is not None
        self.n += 1
        resp = self.adapter.on_send(data)
        if not resp:
            return
        if self.n == self.slow:
            asyncio.get_running_loop().call_later(self.delay, self.q.put_nowait, resp)
        else:
            self.q.put_nowait(resp)


def _timed_read(link: _Link, *, burst: bool = False) -> EbusEngine:
    async def inner() -> EbusEngine:
        eng = EbusEngine(link.send, link.recv, REG, burst=burst)
        eng.ACTIVE_DEADLINE, eng.START_MARGIN = 0.5, 0.0
        task = asyncio.create_task(eng.run())
        rtask = asyncio.create_task(eng.read(BY["FlowTemp"], timeout=1.0))
        await asyncio.sleep(0)
        link.inject(encode_symbol(RECEIVED, SYN))
        assert (await asyncio.wait_for(rtask, 1))["FlowTemp"] == 25.0625
        eng.stop()
        link.inject(b"")
        await asyncio.wait_for(task, 1)
        return eng

    return asyncio.run(inner())


def test_each_own_byte_is_timed_from_send_to_echo():
    cmd = build_read_frame(0x38, "b509", "0d1800", QQ)
    link = _Link()
    link.adapter = _Adapter(cmd[1:], _slave_wire("910100"))
    timing = _timed_read(link).echo_timing
    assert timing.count == len(cmd) - 1  # ZZ..CRC; the closing ACK+SYN pair is not timed
    assert timing.slow == 0 and timing.mean is not None and timing.mean < SLOW_ECHO


def test_a_slow_echo_is_counted_and_kept():
    cmd = build_read_frame(0x38, "b509", "0d1800", QQ)
    link = _SlowLink(slow=3, delay=0.05)  # START, ZZ, then PB waits
    link.adapter = _Adapter(cmd[1:], _slave_wire("910100"))
    timing = _timed_read(link).echo_timing
    assert timing.count == len(cmd) - 1
    assert timing.slow == 1 and timing.longest >= 0.05
    dump = timing.as_dict()
    assert dump["slow"] == 1 and dump["max_ms"] >= 50
    assert [r["zz"] for r in dump["recent_slow"]] == ["38"]


def test_a_slow_arbitration_is_not_timed():
    # waiting for the bus is no gap inside our telegram
    cmd = build_read_frame(0x38, "b509", "0d1800", QQ)
    link = _SlowLink(slow=1, delay=0.05)  # the START
    link.adapter = _Adapter(cmd[1:], _slave_wire("910100"))
    timing = _timed_read(link).echo_timing
    assert timing.count == len(cmd) - 1 and timing.slow == 0


def test_a_burst_is_not_timed():
    cmd = build_read_frame(0x38, "b509", "0d1800", QQ)
    link = _Link()
    link.adapter = _Adapter(cmd[1:], _slave_wire("910100"))
    assert _timed_read(link, burst=True).echo_timing.count == 0


def test_echo_timing_dump_is_rounded():
    t = EchoTiming()
    assert t.as_dict()["mean_ms"] is None
    t.add(0.0041234, 0x08, 1.0)
    t.add(0.0301234, 0x15, 2.0)
    d = t.as_dict()
    assert d == {"count": 2, "mean_ms": 17.12, "max_ms": 30.12, "slow": 1, "slow_ms": 20.0,
                 "recent_slow": [{"at": 2.0, "ms": 30.12, "zz": "15"}]}
