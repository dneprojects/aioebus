"""Unified protocol engine: passive-first, with active transactions interleaved.

One connection to the adapter, one stream decoder. The engine continuously
assembles and decodes the telegrams other participants put on the bus (passive,
free of charge) and, only when the bus is idle, slips in its own active
transactions -- scheduled polls, explicit reads, or writes. A value seen
passively refreshes the poll scheduler, so broadcast data is never re-polled.

This lets an application get most values for free and spend the scarce
2400-baud bandwidth only on the rest.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, replace

from .acks import EMPTY_ANSWER, NO_ACK, REFUSED, AckFault, CommandKey, fault_of
from .active import (
    CANCEL_ARBITRATION,
    DEFAULT_SOURCE,
    NO_ANSWER,
    NO_ANSWER_TRIES,
    RELEASE_BUS,
    ReadDriver,
    ReadError,
    WriteDriver,
    WriteUncertain,
)
from .frame import (
    BROADCAST,
    SYN,
    FrameError,
    Telegram,
    is_master,
    is_slave,
    parse_telegram,
)
from .messages import MessageDef, label_of
from .meter import BusMeter
from .passive import MessageRegistry, expects_slave
from .poll import PollScheduler
from .scan import (
    IDENT_MSGIDS,
    IDENT_PBSB,
    SCAN_PBSB,
    Identification,
    ScanResult,
    decode_identification,
    decode_scan,
)
from .timing import EchoTiming
from .transport import FAILED, RECEIVED, STARTED, EnhDecoder
from .values import CacheKey, message_key, value_key

_LOGGER = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 6.0  # s a caller waits for one read or write
ACK_FAULTS_KEPT = 200  # the latest failed acknowledgments kept for a diagnostic dump
# yielding to a busy master (EbusEngine.yield_to): our scheduled polls wait while
# it sent at least YIELD_COUNT telegrams in the last YIELD_WINDOW seconds (e.g. a
# gateway reading the whole system), but never longer than YIELD_MAX at a stretch
YIELD_WINDOW = 10.0
YIELD_COUNT = 5
YIELD_MAX = 60.0

_Driver = ReadDriver | WriteDriver
Send = Callable[[bytes], Awaitable[None]]
Recv = Callable[[], Awaitable[bytes]]


async def _unattached_send(_data: bytes) -> None:
    raise OSError("no link attached")


async def _unattached_recv() -> bytes:
    raise OSError("no link attached")


@dataclass(eq=False)  # compared by identity (queue removal)
class _Active:
    make: Callable[[], _Driver]  # builds a fresh driver (they are single-shot)
    msg: MessageDef | None  # message being read/polled (for storing the result)
    future: asyncio.Future | None  # set for explicit read/write requests
    attempts: int = 0
    driver: _Driver | None = None
    started: float = 0.0  # monotonic time the current attempt began
    # a read the slave ACKs but leaves unanswered is tried this often in all
    # (some devices skip the odd answer; a read has no side effect)
    answer_tries: int = 1
    no_answers: int = 0
    expires: float | None = None  # monotonic time the caller stops waiting


@dataclass
class EngineStats:
    """Live counters for the adapter link, meant to be surfaced as the adapter's
    own diagnostic entities (connection, bus activity, poll success)."""

    connected: bool = False  # the stream is up and bytes are arriving
    telegrams: int = 0  # telegrams decoded off the bus passively (free)
    polls_ok: int = 0  # scheduled polls that got an answer
    polls_failed: int = 0  # scheduled polls that stayed unanswered (backed off)
    writes: int = 0  # active writes performed
    yields: int = 0  # times our polls gave way to a busy master (yield_to)
    # telegrams to an address nobody ever acknowledged at (a controller probing
    # empty addresses): no fault, not kept
    probes: int = 0
    last_telegram: float | None = None  # monotonic time of the last bus telegram


@dataclass(frozen=True)
class WriteOutcome:
    """How a :meth:`EbusEngine.write_confirmed` went: ``uncertain`` is set when
    the write went out but was not confirmed (it may have been applied);
    ``read_back`` tells whether the cache now holds the value read from the
    device rather than the written one."""
    uncertain: WriteUncertain | None
    read_back: bool


class EbusEngine:
    """Drive one eBUS adapter connection: passive decode + interleaved actives."""

    MAX_ATTEMPTS = 12  # arbitration retries for an explicit request
    # one transaction (arbitration to final SYN) must finish within this; a bus
    # that never completes it would otherwise hold the engine in the active state
    # forever, starving passive decoding and every later poll
    ACTIVE_DEADLINE = 3.0
    # an explicit request starts only with this much time to spare beyond the
    # deadline, so its last bytes and ACK land before the caller stops waiting
    START_MARGIN = 0.2

    def __init__(
        self,
        send: Send | None = None,
        recv: Recv | None = None,
        registry: MessageRegistry | None = None,
        *,
        scheduler: PollScheduler | None = None,
        qq: int = DEFAULT_SOURCE,
        on_value: Callable[[MessageDef, dict], None] | None = None,
        allow_write: bool = False,
        on_ack_fault: Callable[[AckFault], None] | None = None,
        burst: bool = False,
    ):
        # the link; attach() binds a new one (an EngineRunner does it on reconnect)
        self._attached = send is not None and recv is not None
        self._send: Send = send or _unattached_send
        self._recv: Recv = recv or _unattached_recv
        self.registry = registry if registry is not None else MessageRegistry([])
        self.scheduler = scheduler
        self.qq = qq
        # our command to the adapter in one go once the bus is won (see
        # active.py); off by default: an eBUS Adapter Shield C6 (firmware
        # 20261210) restarted by its watchdog on such bursts
        self.burst = burst
        self._on_value = on_value
        self._allow_write = allow_write
        self._dec = EnhDecoder()
        self._buf = bytearray()  # passive telegram assembly (on-wire bytes)
        self._active: _Active | None = None
        self._queue: deque[_Active] = deque()
        self.cache: dict[CacheKey, object] = {}
        self.stats = EngineStats()
        self.meter = BusMeter()  # bus load and poll rates over the last minute
        # time from each own SEND to its echo (timing.py); measurement only
        self.echo_timing = EchoTiming()
        self._sent_at: float | None = None  # monotonic time of the SEND awaiting its echo
        # other masters' telegrams whose acknowledgment failed: the latest ones,
        # and a callback for each (e.g. to log it); settable after construction
        self.ack_faults: deque[AckFault] = deque(maxlen=ACK_FAULTS_KEPT)
        # commands lost in a row and not delivered since: how often (a command
        # that arrives again leaves; see AckFault.streak)
        self.lost_streaks: dict[CommandKey, int] = {}
        # addresses a device acknowledged at (learned from the bus); another
        # master's telegram nobody acknowledged to any other address probes an
        # empty one and is no fault. A consumer adds the devices it knows (one
        # silent since the start is still a device)
        self.present: set[int] = set()
        # per device (its slave address): monotonic time it last showed it is
        # there (acknowledged a telegram, or sent one as master); a consumer can
        # tell a device gone silent while the link is fine
        self.heard: dict[int, float] = {}
        # masters our scheduled polls give way to while they are busy (YIELD_*);
        # explicit reads and writes are never held
        self.yield_to: set[int] = set()
        self._yield_since: float | None = None
        self.on_ack_fault = on_ack_fault
        self._stop = False
        self.running = False  # run() is pumping the stream
        self._traffic = asyncio.Event()  # set by the first bus symbol
        self._ended = asyncio.Event()  # set when run() ends

    # -- public API ---------------------------------------------------------

    async def run(self) -> None:
        """Main loop until stop() or the link ends; pumps the adapter stream. A
        failure while handling one event fails only the transaction in flight."""
        self.running = True
        self._ended.clear()
        try:
            while not self._stop:
                try:
                    chunk = await self._recv()
                except (OSError, asyncio.IncompleteReadError):
                    break
                if not chunk:
                    break
                self.stats.connected = True
                for code, data in self._dec.feed(chunk):
                    if code == RECEIVED:
                        self._traffic.set()
                    try:
                        await self._on_event(code, data)
                    except OSError:  # sending failed: the link is gone
                        return
                    except Exception as err:  # keep the bus loop alive
                        _LOGGER.exception("eBUS engine: event handling failed")
                        try:
                            await self._abandon_active(f"internal error: {err}")
                        except OSError:  # the cancel could not be sent: link gone
                            return
        finally:
            self.running = False
            self._ended.set()
            self.stats.connected = False
            # the callers of the transaction in flight and of every queued request
            # learn now, not at their timeouts (the queued ones were never sent)
            self._fail_active("connection lost")
            self._fail_queued("connection lost")

    async def wait_for_traffic(self, timeout: float) -> bool:
        """Whether the bus delivers a symbol within ``timeout`` s (a live bus
        streams SYN continuously; silence means no bus power or a dead link).
        Returns early when run() ends meanwhile (the link dropped)."""
        waits = [asyncio.ensure_future(self._traffic.wait()),
                 asyncio.ensure_future(self._ended.wait())]
        try:
            await asyncio.wait(waits, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for w in waits:
                w.cancel()
        return self._traffic.is_set()

    def stop(self) -> None:
        self._stop = True
        self.stats.connected = False

    @property
    def stopped(self) -> bool:
        """stop() was called (until attach() binds a new link)."""
        return self._stop

    def attach(self, send: Send, recv: Recv) -> None:
        """Rebind to a fresh connection (after a reconnect) and reset the stream
        state. The value cache and poll scheduler are kept across reconnects."""
        self._send = send
        self._recv = recv
        self._attached = True
        self._dec = EnhDecoder()
        self._buf.clear()
        self._traffic = asyncio.Event()
        self._ended.clear()  # the next run() is the live one
        self._fail_active("connection lost")
        self._stop = False
        self.stats.connected = False

    def _fail_queued(self, reason: str) -> None:
        while self._queue:
            act = self._queue.popleft()
            if act.future is not None and not act.future.done():
                act.future.set_exception(ReadError(reason))

    def _fail_active(self, reason: str) -> None:
        """Drop the transaction in flight and fail its caller, telling whether a
        write may already have been applied (so it is not blindly retried)."""
        act, self._active = self._active, None
        if act is None:
            return
        drv = act.driver
        if act.future is None:
            # a scheduled poll: back it off like an unanswered one, or it stays the
            # most overdue register and is restarted at every idle bus
            if act.msg is not None and self.scheduler is not None:
                self.scheduler.mark_failure(act.msg, time.monotonic())
                self.stats.polls_failed += 1
            return
        if act.future.done():
            return
        if isinstance(drv, WriteDriver) and drv.accepted:
            self.stats.writes += 1  # the destination ACKed it: applied
            act.future.set_result(True)
        elif isinstance(drv, WriteDriver) and drv.may_have_landed:
            act.future.set_exception(WriteUncertain(f"{reason} after sending"))
        else:
            act.future.set_exception(ReadError(reason))

    async def _abandon_active(self, reason: str) -> None:
        """Fail the transaction in flight on a live link; a START the adapter still
        holds is withdrawn so it cannot win the bus later."""
        act = self._active
        if act is not None and act.driver is not None and act.driver.arbitrating:
            await self._send(CANCEL_ARBITRATION)
        self._fail_active(reason)

    async def read(self, msg: MessageDef, timeout: float = DEFAULT_TIMEOUT,
                   args: dict | None = None) -> dict:
        """Actively read a message as soon as the bus is idle; return its values.
        ``args`` are the values of its request fields, for a read that takes
        some (:attr:`MessageDef.needs_args`, e.g. an index)."""
        if not msg.is_polled_read:
            raise ValueError(f"{msg.name}: not a readable message")
        self._require_addr(msg)
        request = msg.encode(args or {})
        slave = await self._submit(self._read_driver(msg, request), msg, timeout,
                                   answer_tries=NO_ANSWER_TRIES)
        return _decode_answer(msg, request, slave)

    async def read_raw(self, zz: int, pbsb: str, msgid: str,
                       timeout: float = DEFAULT_TIMEOUT) -> bytes:
        """Actively read a register without a definition; return the slave's raw
        answer data (e.g. for the identification reads at runtime)."""
        # malformed arguments fail this call, not later inside the bus loop
        if len(pbsb) != 4:
            raise ValueError(f"{pbsb!r}: PBSB must be 4 hex digits")
        if not is_slave(zz):  # only a slave answers a read
            raise ValueError(f"{zz:#04x}: not a slave address")
        return await self._submit(
            lambda: ReadDriver(zz, pbsb, msgid, self.qq, burst=self.burst), None, timeout,
            answer_tries=NO_ANSWER_TRIES)

    async def scan(self, zz: int, timeout: float = DEFAULT_TIMEOUT) -> ScanResult:
        """Identify the device at an address (0704: manufacturer, id, SW, HW).
        Raises ReadError/TimeoutError when nothing answers there."""
        answer = await self.read_raw(zz, SCAN_PBSB, "", timeout)
        try:
            return decode_scan(answer)
        except ValueError as err:
            raise ReadError(str(err)) from err

    async def read_identification(self, zz: int,
                                  timeout: float = DEFAULT_TIMEOUT) -> Identification | None:
        """The Vaillant extended identification (article/serial) of a device, read
        through the running engine; None when it does not answer these reads (or
        the link dropped meanwhile), so the caller may simply try again later."""
        try:
            parts = [await self.read_raw(zz, IDENT_PBSB, msgid, timeout)
                     for msgid in IDENT_MSGIDS]
        except (ReadError, TimeoutError):
            return None
        return decode_identification(*parts)

    async def write(self, msg: MessageDef, values: dict,
                    timeout: float = DEFAULT_TIMEOUT) -> None:
        """Actively write a message (requires allow_write=True)."""
        if not self._allow_write:
            raise PermissionError("writing is disabled; construct the engine with allow_write=True")
        if msg.direction != "w":  # a passive write (uw) is other masters' to send
            raise ValueError(f"{msg.name}: not a write message")
        zz = self._require_addr(msg)
        payload = msg.encode(values)
        await self._submit(
            lambda: WriteDriver(zz, msg.pbsb, payload, self.qq, burst=self.burst), msg, timeout)

    async def write_confirmed(self, msg: MessageDef, values: dict, *,
                              read_back: MessageDef | None = None,
                              timeout: float = DEFAULT_TIMEOUT) -> WriteOutcome:
        """Write, then read the register back (``read_back``: its read message)
        so the cache holds what the device actually took. When it cannot be read
        back, a confirmed write's values are cached as written, an unconfirmed
        one's not at all. Raises like :meth:`write`, except that a write which
        may have been applied is reported in the outcome (and never retried)."""
        uncertain: WriteUncertain | None = None
        try:
            await self.write(msg, values, timeout)
        except WriteUncertain as err:  # sent, but unconfirmed
            uncertain = err
        if read_back is not None:
            try:
                await self.read(read_back, timeout)  # caches what the device holds
                return WriteOutcome(uncertain, True)
            except (TimeoutError, ReadError, ValueError, OSError) as err:
                _LOGGER.debug("eBUS engine: read-back of %s failed: %s", msg.name, err)
        if uncertain is None:
            self._store_written(msg, values)
        return WriteOutcome(uncertain, False)

    def restore(self, values: Iterable[tuple[CacheKey, object]]) -> None:
        """Seed the value cache with saved values (e.g. after a restart). A value
        of a register the registry no longer has for a device it knows (retired,
        renamed) is dropped; one of a device it does not know is kept, as that
        device may only have missed this scan. A value already read off the bus
        is never overwritten."""
        known = {message_key(m) for m in self.registry.messages}
        devices = {device for device, _name in known}
        for key, value in values:
            if key in self.cache:
                continue  # read off the bus since the start: fresher than saved
            if key[0] not in devices or (key[0], key[1]) in known:
                self.cache[key] = value

    # -- internals ----------------------------------------------------------

    def _read_driver(self, msg: MessageDef, request: bytes) -> Callable[[], ReadDriver]:
        """A builder of read drivers for a message (``request``: id + arguments)."""
        zz = self._require_addr(msg)
        return lambda: ReadDriver(zz, msg.pbsb, "", self.qq, request, burst=self.burst)

    @staticmethod
    def _require_addr(msg: MessageDef) -> int:
        """The message's destination; ValueError unless it is a slave, a master
        or the broadcast."""
        zz = msg.address
        if zz is None or not (is_slave(zz) or is_master(zz) or zz == BROADCAST):
            raise ValueError(f"{msg.name}: no valid destination address")
        return zz

    def _store_written(self, msg: MessageDef, values: dict) -> None:
        """Cache a confirmed write's request values under their read labels."""
        named = msg.request_fields()
        lone = named[0].name if len(named) == 1 else None
        for f in named:
            if f.name in values:
                value = values[f.name]
            elif f.name in (lone, "value") and msg.name in values:
                value = values[msg.name]
            else:
                continue
            self.cache[value_key(msg, label_of(msg.name, f.name))] = value

    async def _submit(self, make: Callable[[], _Driver], msg: MessageDef | None,
                      timeout: float, answer_tries: int = 1):
        if timeout <= self.ACTIVE_DEADLINE + self.START_MARGIN:
            # it could never start (see _next_request): say so instead of timing out
            raise ValueError(f"timeout {timeout} s is shorter than one transaction "
                             f"({self.ACTIVE_DEADLINE + self.START_MARGIN} s)")
        # drivers are pure: building one checks the frame (address, PBSB, id,
        # length) here, so a malformed request fails this call, not the bus loop
        make()
        if self._ended.is_set() or not self._attached:
            # the link is down (until attach() binds a new one): fail at once
            raise ReadError("not connected")
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        act = _Active(make, msg, fut, expires=time.monotonic() + timeout,
                      answer_tries=answer_tries)
        self._queue.append(act)
        try:
            return await asyncio.wait_for(fut, timeout)
        except TimeoutError:
            drv = act.driver
            if self._active is act and isinstance(drv, WriteDriver):
                # the link stalled mid-write: the bus may still take it
                if drv.accepted:
                    return True  # the destination ACKed it: applied
                raise WriteUncertain("no confirmation in time") from None
            raise
        finally:
            # a request the caller gave up on must not go out later (a stale write
            # landing minutes after the user saw it fail)
            if act in self._queue:
                self._queue.remove(act)

    async def _on_event(self, code: int, data: int) -> None:
        if code == RECEIVED:
            self.meter.symbol(data, time.monotonic())
        if self._active is not None:
            drv = self._active.driver
            assert drv is not None  # set before it became the active one
            if drv.arbitrating and code == RECEIVED:
                # the adapter arbitrates only at a later SYN: another master's
                # telegram passing meanwhile is still worth decoding
                self._passive_byte(data)
            if code == RECEIVED and self._sent_at is not None:
                now = time.monotonic()
                self.echo_timing.add(now - self._sent_at, drv.zz, time.time())
                self._sent_at = None
            # feed first: a late ACK still counts (an applied write must not be
            # reported as failed); only then give up a transaction past its time
            if out := drv.feed_events([(code, data)]):
                await self._send(b"".join(out))  # a burst in one write
                # a single SEND mid-telegram: the next symbol is its echo
                single = len(out) == 1 and not drv.done and not drv.arbitrating
                self._sent_at = time.monotonic() if single else None
            if not drv.arbitrating:
                self._buf.clear()  # the bus is decided: what follows is not passive
            if not drv.done and time.monotonic() - self._active.started > self.ACTIVE_DEADLINE:
                if drv.arbitrating:
                    await self._send(CANCEL_ARBITRATION)
                drv.abort("timeout")
            if drv.done:
                await self._finish_active()
            return

        if code == STARTED:
            # a withdrawn arbitration won anyway (its cancel came too late): the
            # bus is ours with nothing to send, so release it at once
            await self._send(RELEASE_BUS)
            return
        if code == FAILED and not self._buf:
            # a withdrawn arbitration lost: the winner's address byte came with
            # it, the rest of its telegram follows
            self._buf.append(data)
            return
        if code != RECEIVED:
            return
        if self._passive_byte(data):
            await self._maybe_start_active()  # bus idle: a good moment to act

    def _passive_byte(self, data: int) -> bool:
        """Assemble passive telegrams; True on a SYN (the bus is idle)."""
        if data != SYN:
            self._buf.append(data)
            return False
        if self._buf:
            self._passive_telegram(bytes(self._buf))
            self._buf.clear()
        return True

    def _passive_telegram(self, raw: bytes) -> None:
        try:
            tg = parse_telegram(raw)
        except FrameError:
            return
        if not tg.master_crc_ok:
            return
        now = time.monotonic()
        self.meter.sent(tg.qq, now)
        if tg.master_ack is not None or tg.master_naks:  # ACK or NAK: someone is there
            self.present.add(tg.zz)
            self.heard[tg.zz] = now
        if is_master(tg.qq):  # a master sending: its device is there
            self.heard[(tg.qq + 5) & 0xFF] = now
        fault = fault_of(tg)
        if fault is not None:
            self._ack_fault(tg, fault)
        elif tg.zz != BROADCAST and self.lost_streaks:
            self._delivered(tg.qq, tg.zz, tg.pbsb, lambda: self._match_name(tg))
        if not tg.crc_ok:
            return
        self.stats.telegrams += 1
        self.stats.last_telegram = now
        if tg.kind != "BC" and is_slave(tg.zz) and tg.slave_crc is None:
            # another master's read of a device went unanswered (NAK or silence)
            self.meter.foreign_unanswered(tg.zz, now)
        elif fault is None and tg.slave_crc is not None and not tg.slave_data:
            # an empty answer: a fault only when the read expects data
            msg = self._match(tg)
            if msg is not None and expects_slave(msg):
                self._record_fault(AckFault(time.time(), tg.qq, tg.zz, tg.pbsb, tg.data,
                                            EMPTY_ANSWER, msg.name))
        if fault == REFUSED:
            return  # the receiver did not take it: no value to show
        try:
            decoded = self.registry.decode(tg)
        except Exception:  # one undecodable telegram, not the bus loop
            _LOGGER.exception("eBUS engine: cannot decode telegram %s", raw.hex())
            return
        if decoded is not None:
            self._store(*decoded)

    def _yielding(self, now: float) -> bool:
        """Hold our scheduled polls while a master in ``yield_to`` is busy; after
        YIELD_MAX of holding one poll goes through (a master that is busy all
        the time must not silence us)."""
        busy = any(self.meter.sent_within(now, qq, YIELD_WINDOW) >= YIELD_COUNT
                   for qq in self.yield_to)
        if not busy:
            self._yield_since = None
            return False
        if self._yield_since is None:
            self._yield_since = now
            self.stats.yields += 1
        if now - self._yield_since > YIELD_MAX:
            self._yield_since = now  # let this one through, then hold again
            return False
        return True

    def _match(self, tg: Telegram) -> MessageDef | None:
        try:
            return self.registry.match(tg)
        except Exception:  # a broken definition: unknown
            return None

    def _match_name(self, tg: Telegram) -> str | None:
        msg = self._match(tg)
        return msg.name if msg is not None else None

    def _ack_fault(self, tg: Telegram, fault: str) -> None:
        """Record another master's telegram whose acknowledgment failed."""
        self._record_fault(AckFault(time.time(), tg.qq, tg.zz, tg.pbsb, tg.data, fault,
                                    self._match_name(tg)))

    def _delivered(self, qq: int, zz: int, pbsb: str, name: Callable[[], str | None]) -> None:
        """A command arrived: its run of losses (if any) ends. The name is looked
        up only when a command of this sender, receiver and command bytes is in
        a run (most telegrams are not)."""
        if any(k[:3] == (qq, zz, pbsb) for k in self.lost_streaks):
            self.lost_streaks.pop((qq, zz, pbsb, name() or ""), None)

    def _record_fault(self, record: AckFault) -> None:
        """Count, keep and report one telegram whose acknowledgment failed."""
        if record.fault == NO_ACK and not record.own and record.zz not in self.present:
            # another master probing an empty address (ours read known
            # registers only): nobody there to fail
            self.stats.probes += 1
            return
        key = (record.qq, record.zz, record.pbsb, record.message or "")
        if record.lost:
            streak = self.lost_streaks.get(key, 0) + 1
            self.lost_streaks[key] = streak
        else:  # it arrived after all
            self.lost_streaks.pop(key, None)
            streak = 0
        record = replace(record, streak=streak)
        if record.ack:  # a missing or empty answer is no acknowledgment fault
            self.meter.ack_fault(record.zz, record.lost, time.monotonic())
        self.ack_faults.append(record)
        _LOGGER.debug("eBUS engine: %s %02x->%02x %s %s (%s)", record.fault, record.qq,
                      record.zz, record.pbsb, record.data.hex(), record.message)
        if self.on_ack_fault is not None:
            try:
                self.on_ack_fault(record)
            except Exception:  # a consumer's bug must not stop the bus
                _LOGGER.exception("eBUS engine: on_ack_fault callback failed")

    def _store(self, msg: MessageDef, values: dict) -> None:
        for field, value in values.items():
            self.cache[value_key(msg, field)] = value
        if self.scheduler is not None:
            self.scheduler.mark_passive(msg, time.monotonic())
        if self._on_value is not None:
            try:
                self._on_value(msg, values)
            except Exception:  # a consumer's bug must not stop the bus
                _LOGGER.exception("eBUS engine: on_value callback failed")

    async def _maybe_start_active(self) -> None:
        if self._active is not None or self._buf:
            return
        act = self._next_request()
        if act is None:
            if self.scheduler is None or self._yielding(time.monotonic()):
                return
            item = self.scheduler.next_due(time.monotonic())
            if item is None:
                return
            msg = item.msg
            try:
                act = _Active(self._read_driver(msg, msg.encode({})), msg, None)
                act.driver = act.make()
            except ValueError:  # a malformed definition: back it off, never crash
                _LOGGER.warning("eBUS engine: cannot poll %s (bad PBSB/id)", msg.name)
                self.scheduler.mark_failure(msg, time.monotonic())
                return
        else:
            act.driver = act.make()
        act.attempts += 1
        act.started = time.monotonic()
        self._sent_at = None  # an echo still awaited from an earlier attempt never comes
        self._active = act
        for sym in act.driver.start():
            await self._send(sym)

    def _next_request(self) -> _Active | None:
        """The next explicit request still worth starting. One whose caller gave up
        is dropped, and so is one that could no longer finish before its caller's
        timeout (a write must never land after the caller saw it fail)."""
        now = time.monotonic()
        while self._queue:
            act = self._queue.popleft()
            if act.future is not None and act.future.done():
                continue
            if (act.expires is not None
                    and act.expires - now < self.ACTIVE_DEADLINE + self.START_MARGIN):
                if act.future is not None:
                    act.future.set_exception(TimeoutError("no time left to run the request"))
                continue
            return act
        return None

    async def _finish_active(self) -> None:
        act = self._active
        self._active = None
        assert act is not None and act.driver is not None
        drv = act.driver
        own_fault = drv.ack_fault
        if (drv.error is None and isinstance(drv, ReadDriver) and act.msg is not None
                and not drv.result and expects_slave(act.msg)):
            # an empty answer to a read that expects data carries no value; treat it
            # like no answer instead of storing None and resetting the backoff
            drv.error = "empty answer"
            own_fault = EMPTY_ANSWER
        if drv.accepted or own_fault == REFUSED:
            self.present.add(drv.zz)
            self.heard[drv.zz] = time.monotonic()
        if own_fault is not None and act.msg is not None:
            # one of our reads or writes of a known register (a scan probing an
            # empty address is no fault)
            self._record_fault(AckFault(time.time(), drv.qq, drv.zz, drv.pbsb, drv.data,
                                        own_fault, act.msg.name, own=True))
        elif self.lost_streaks and act.msg is not None and drv.accepted:
            name = act.msg.name
            self._delivered(drv.qq, drv.zz, drv.pbsb, lambda: name)
        if isinstance(drv, WriteDriver) and drv.error is not None and drv.accepted:
            # the destination ACKed the write, so it is applied; only the tail of
            # the telegram (its answer) failed -- report success, never resend
            drv.error, drv.result = None, True
        values = None
        if drv.error is None and isinstance(drv, ReadDriver) and act.msg is not None:
            try:
                answer = drv.result if isinstance(drv.result, bytes) else b""
                values = _decode_answer(act.msg, drv.request, answer)
            except Exception as err:  # fail this read, not the bus loop
                _LOGGER.exception("eBUS engine: cannot decode the answer to %s", act.msg.name)
                drv.error = f"cannot decode the answer: {err}"
        if drv.error is None:
            if values is not None and act.msg is not None:
                self._store(act.msg, values)
                if act.future is None:  # a scheduled poll, not an explicit read
                    self.stats.polls_ok += 1
                    self._meter_poll(act.msg)
            elif isinstance(drv, WriteDriver):
                self.stats.writes += 1
            if act.future is not None and not act.future.done():
                act.future.set_result(drv.result)
            return
        # We lost the bus to another master: capture ITS telegram passively instead
        # of discarding it. The arbitration consumed only the winner's address byte
        # (reported as drv.lost_to); the rest of its telegram is still arriving, and
        # now that _active is clear those bytes route to the passive buffer -- so
        # seed the buffer with the winner's address and the next SYN decodes the
        # whole telegram (a broadcast, or another master's read incl. the slave part).
        if drv.lost_to is not None and not self._buf:
            self._buf.append(drv.lost_to)
        # error: retry a lost/contended bus (rebuild a fresh driver), else give up
        retryable = drv.retryable
        if isinstance(drv, WriteDriver) and drv.may_have_landed:
            retryable = False  # the whole command went out: a resend could apply it twice
        abandoned = act.future is not None and act.future.done()  # caller gave up
        if isinstance(drv, ReadDriver) and drv.error == NO_ANSWER:
            act.no_answers += 1
            retryable = act.no_answers < act.answer_tries
        if retryable and not abandoned and act.attempts < self.MAX_ATTEMPTS:
            self._queue.appendleft(act)  # make() runs again on the next idle
            return
        if act.future is not None and not act.future.done():
            uncertain = isinstance(drv, WriteDriver) and drv.may_have_landed
            act.future.set_exception((WriteUncertain if uncertain else ReadError)(drv.error))
        elif act.msg is not None and self.scheduler is not None:
            # a poll the device did not answer (NAK/timeout): record the attempt
            # and back it off. Without recording it, its timer stays at zero so it
            # is forever the most-overdue item and the scheduler keeps re-handing
            # the same dead register, starving the rest; the backoff then fades a
            # persistently unanswered register out of the rotation entirely.
            self.scheduler.mark_failure(act.msg, time.monotonic())
            self.stats.polls_failed += 1
            self._meter_poll(act.msg)

    def _meter_poll(self, msg: MessageDef) -> None:
        if msg.address is not None:
            self.meter.poll(msg.address, time.monotonic())


def _decode_answer(msg: MessageDef, request: bytes, answer: bytes) -> dict:
    """A read's values: its answer, and the arguments it was asked with."""
    return msg.decode_labeled(master=request[len(msg.id_bytes):], slave=answer)
