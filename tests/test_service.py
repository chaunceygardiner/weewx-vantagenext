# Copyright 2026 by John A Kline <john@johnkline.com>
#
# This program is free software; you can redistribute it and/or
# modify it under the terms of the GNU General Public License
# as published by the Free Software Foundation; either version 2
# of the License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
"""Service-level tests: a REAL weewx.engine.StdEngine loads
VantageNextService as its driver through the same `user.vantagenext`
loader() path production uses, with only the byte-level serial I/O scripted.
Covers the engine wiring, event dispatch (gust injection), the STARTUP
hardware catch-up (DMPAFT records landing in a real sqlite database via
StdArchive), and the engine's main packet loop end to end."""

import os
import sqlite3
import sys
import types

import configobj
import pytest

from common import (ACK, ADV_E, BASE_DT, WAKE, FakeClock, ScriptedAdvantage, ScriptedWrapper,
                    SteeredConsole, advdmp_reads, advtime_reads, archive_page,
                    archive_record_at, dmpaft_reads, make_block, make_combined_frame,
                    make_frame, make_frame_5, make_frame_7, make_frame_10, make_loop1, make_loop2,
                    make_record_2, extras_block, make_record_3, make_record_4, make_record_5,
                    make_record_8, make_record_9, make_stamped_record,
                    means_block, setup_reads, ups_loop_block, waiting_frames)

import vantagenext
from vantagenext import ShortReadIOError, VantageNext, VantageNextService

import weewx
from weewx.engine import StdEngine

import datetime

# The engine imports the driver as 'user.vantagenext', exactly as production
# does.  Alias the already-imported module so that path resolves to the same
# module object (whose _port_factory the tests patch).
_user_pkg = sys.modules.setdefault('user', types.ModuleType('user'))
if not hasattr(_user_pkg, '__path__'):
    setattr(_user_pkg, '__path__', [])
setattr(_user_pkg, 'vantagenext', vantagenext)
sys.modules['user.vantagenext'] = vantagenext

# Driver construction: wakeup, hardware-type query (Pro2), the EEPROM reads.
CONSTRUCTION_READS = [WAKE, ACK, b'\x10'] + setup_reads()[1:]


class EndTest(Exception):
    """Raised from the script to end engine.run() (it is not a WeeWxIOError,
    so no retry machinery swallows it)."""


def make_config(db_file):
    """A minimal but real weewx.conf-shaped config: VantageNext is the
    station driver.  Values are strings, as configobj would deliver them."""
    return configobj.ConfigObj({
        # Where the driver keeps its clock state, as in production: under the
        # archive directory of WEEWX_ROOT.
        'WEEWX_ROOT': os.path.dirname(db_file),
        'Station': {
            'station_type': 'VantageNext',
            'altitude': [11, 'foot'],
            'latitude': '37.431495',
            'longitude': '-122.110937'},
        'VantageNext': {
            'driver': 'user.vantagenext',
            'type': 'serial',
            'port': '/dev/vantage',
            'iss_id': '2'},
        'StdArchive': {
            'archive_delay': '15',
            'record_generation': 'hardware',
            'data_binding': 'wx_binding'},
        'DataBindings': {
            'wx_binding': {
                'database': 'wx_sqlite',
                'manager': 'weewx.manager.DaySummaryManager',
                'table_name': 'archive',
                'schema': 'schemas.wview_extended.schema'}},
        'Databases': {
            'wx_sqlite': {
                'database_name': db_file,
                'database_type': 'SQLite'}},
        'DatabaseTypes': {
            'SQLite': {
                'driver': 'weedb.sqlite',
                'SQLITE_ROOT': 'archive'}},
        'Engine': {
            'Services': {
                'archive_services': '',
                'xtype_services': ''}}})


def make_engine(monkeypatch, tmp_path, extra_reads, archive=False):
    """Stand up a real StdEngine whose VantageNext driver talks to a
    ScriptedWrapper.  Returns (engine, port, db_file)."""
    db_file = str(tmp_path / 'weewx.sdb')
    port = ScriptedWrapper(CONSTRUCTION_READS + list(extra_reads))
    monkeypatch.setattr(VantageNext, '_port_factory', staticmethod(lambda vp_dict: port))
    config = make_config(db_file)
    if archive:
        config['Engine']['Services']['archive_services'] = 'weewx.engine.StdArchive'
    engine = StdEngine(config)
    return engine, port, db_file


class TestEngineWiring:

    def test_engine_loads_driver_as_console(self, monkeypatch, tmp_path):
        engine, port, _ = make_engine(monkeypatch, tmp_path, [])
        assert isinstance(engine.console, VantageNextService)
        assert engine.console.hardware_name == 'Vantage Pro2'
        assert engine.console.iss_id == 2
        # The driver-as-service bound its callbacks through the real engine.
        assert any(cb.__name__ == 'new_loop_packet'
                   for cb in engine.callbacks[weewx.NEW_LOOP_PACKET])
        engine.shutDown()

    def test_gust_injection_through_dispatch(self, monkeypatch, tmp_path):
        engine, port, _ = make_engine(monkeypatch, tmp_path, [])
        engine.dispatchEvent(weewx.Event(weewx.STARTUP))

        T = 1794744100                              # 100 s into a five-minute period
        packet = {'dateTime': T, 'windSpeed': 5.0, 'windDir': 90.0}
        engine.dispatchEvent(weewx.Event(weewx.NEW_LOOP_PACKET, packet=packet))
        assert packet['windGust'] == 5.0
        assert packet['windGustDir'] == 90.0

        packet = {'dateTime': T + 2, 'windSpeed': 3.0, 'windDir': 180.0}
        engine.dispatchEvent(weewx.Event(weewx.NEW_LOOP_PACKET, packet=packet))
        assert packet['windGust'] == 5.0  # the archive period's max survives

        packet = {'dateTime': T + 300, 'windSpeed': 3.0, 'windDir': 180.0}
        engine.dispatchEvent(weewx.Event(weewx.NEW_LOOP_PACKET, packet=packet))
        assert packet['windGust'] == 3.0  # a new period starts fresh
        # The driver takes no part in WeeWX's own end of the period.
        assert not any(cb.__name__ == 'end_archive_period'
                       for cb in engine.callbacks.get(weewx.END_ARCHIVE_PERIOD, []))
        engine.shutDown()

    def test_the_first_packet_of_a_period_does_not_carry_the_gust_of_the_one_before(
            self, monkeypatch, tmp_path):
        # A Davis console, whose packets carry the host's time.  WeeWX
        # announces a period's end only after the next period's first packet
        # has been through the driver's gust bookkeeping, so that packet's
        # own time has to start the maximum afresh.  A period's last second
        # is its own; the console's archive interval is five minutes.
        engine, port, _ = make_engine(monkeypatch, tmp_path, [])
        engine.dispatchEvent(weewx.Event(weewx.STARTUP))
        E = 1794744000                                  # ends a five-minute period

        def gust(ts, speed, direction):
            packet = {'dateTime': ts, 'windSpeed': speed, 'windDir': direction}
            engine.dispatchEvent(weewx.Event(weewx.NEW_LOOP_PACKET, packet=packet))
            return packet['windGust'], packet['windGustDir']
        assert gust(E - 4, 12.0, 90.0) == (12.0, 90.0)
        assert gust(E - 2, 5.0, 100.0) == (12.0, 90.0)
        assert gust(E, 31.0, 270.0) == (31.0, 270.0)       # the period's last second
        assert gust(E + 2, 5.0, 180.0) == (5.0, 180.0)     # the next period: not 31
        # WeeWX's announcement comes after that packet, and must not wipe it:
        # its 5 is still the period's highest when a 3 follows.
        engine.dispatchEvent(weewx.Event(weewx.END_ARCHIVE_PERIOD))
        assert gust(E + 4, 3.0, 190.0) == (5.0, 180.0)
        assert gust(E + 6, 7.0, 200.0) == (7.0, 200.0)
        assert gust(E + 300, 3.0, 10.0) == (7.0, 200.0)
        assert gust(E + 301, 3.0, 10.0) == (3.0, 10.0)
        # A calm first packet has no gust and no direction left from before.
        assert gust(E + 601, 0.0, None) == (0.0, None)
        # A jump of several periods at once starts afresh too.
        assert gust(E + 2000, 1.0, 20.0) == (1.0, 20.0)
        engine.shutDown()

    def test_a_clock_stepped_back_across_a_boundary_does_not_lose_the_periods_gust(
            self, monkeypatch, tmp_path):
        # The host's clock is stepped back two seconds just after a period
        # began: a packet is dated in the period before, and the next in
        # the new one again.  The new period's gust, already recorded, stays.
        engine, port, _ = make_engine(monkeypatch, tmp_path, [])
        engine.dispatchEvent(weewx.Event(weewx.STARTUP))
        E = 1794744000

        def gust(ts, speed, direction):
            packet = {'dateTime': ts, 'windSpeed': speed, 'windDir': direction}
            engine.dispatchEvent(weewx.Event(weewx.NEW_LOOP_PACKET, packet=packet))
            return packet['windGust'], packet['windGustDir']
        assert gust(E - 1, 20.0, 80.0) == (20.0, 80.0)
        assert gust(E + 1, 30.0, 90.0) == (30.0, 90.0)        # the new period
        assert gust(E - 1, 2.0, 100.0) == (30.0, 90.0)        # dated back: nothing changes
        assert gust(E + 1, 3.0, 110.0) == (30.0, 90.0)        # and forward again: not afresh
        assert gust(E + 301, 4.0, 120.0) == (4.0, 120.0)
        engine.shutDown()

    def test_a_clock_that_was_ahead_and_is_corrected_starts_the_gust_afresh(
            self, monkeypatch, tmp_path):
        # The clock that dates the packets is three hours ahead, and is then
        # set right.  Every packet after that is dated in an earlier period:
        # held to the period of the wrong time, the 40 would stand as the
        # gust for three hours.  More than one whole period back, the gust
        # starts afresh at the packet's own period, and goes on from there.
        engine, port, _ = make_engine(monkeypatch, tmp_path, [])
        engine.dispatchEvent(weewx.Event(weewx.STARTUP))
        E = 1794744000

        def gust(ts, speed, direction):
            packet = {'dateTime': ts, 'windSpeed': speed, 'windDir': direction}
            engine.dispatchEvent(weewx.Event(weewx.NEW_LOOP_PACKET, packet=packet))
            return packet['windGust'], packet['windGustDir']
        assert gust(E + 10801, 40.0, 80.0) == (40.0, 80.0)    # three hours ahead
        assert gust(E + 1, 5.0, 90.0) == (5.0, 90.0)          # corrected: afresh
        assert gust(E + 3, 3.0, 100.0) == (5.0, 90.0)
        assert gust(E + 301, 2.0, 110.0) == (2.0, 110.0)      # and each period after
        # Exactly one period back is the step across a boundary: not afresh.
        assert gust(E + 300, 9.0, 120.0) == (9.0, 120.0)      # counted in the latest period
        assert gust(E + 301, 1.0, 130.0) == (9.0, 120.0)
        # Two periods back is a correction.
        assert gust(E - 1, 1.0, 140.0) == (1.0, 140.0)
        engine.shutDown()


class TestTimeSynch:
    """weewx.engine's real StdTimeSynch against the driver's clock keeping."""

    def make_engine(self, monkeypatch, tmp_path, c0, clock_check='14400'):
        db_file = str(tmp_path / 'weewx.sdb')
        port = ScriptedWrapper(CONSTRUCTION_READS)
        monkeypatch.setattr(VantageNext, '_port_factory', staticmethod(lambda vp_dict: port))
        config = make_config(db_file)
        config['StdTimeSynch'] = {'clock_check': clock_check, 'max_drift': '5'}
        config['StdArchive']['archive_interval'] = '600.0'   # to_int, as StdArchive parses it
        config['Engine']['Services']['prep_services'] = 'weewx.engine.StdTimeSynch'
        engine = StdEngine(config)
        # From here on the console keeps time, on a clock the test owns; the
        # engine computes its clock error from the same clock.  It loses 3.31
        # s a day and holds a 3.25 s jump: c0 off the center of that.
        clock = FakeClock(datetime.datetime(2026, 9, 15, 14, 30, 0, 250000).timestamp())
        error = VantageNext.ideal_clock_error(14.5 * 3600, -3.31) + c0
        console = SteeredConsole(clock, error, -3.31, 3.25)
        engine.console.port = console
        engine.console._now = clock.now
        engine.console._sleep = clock.sleep
        monkeypatch.setattr(weewx.engine.time, 'time', clock.now)
        return engine, console

    def test_the_driver_steers_and_the_engine_never_sets(self, monkeypatch, tmp_path, caplog):
        engine, console = self.make_engine(monkeypatch, tmp_path, 0.8)
        with caplog.at_level('INFO'):
            engine.dispatchEvent(weewx.Event(weewx.STARTUP))
            for unused_hour in range(4 * 24):
                engine.dispatchEvent(weewx.Event(weewx.PRE_LOOP))
                console.clock.sleep(3600)
        assert console.sets == []
        assert console.jump_writes
        # The engine's clock_check reached the driver, and the decisions are
        # made in the evening slot it sizes.
        assert engine.console.clock_check == 14400
        assert engine.console.engine_archive_interval == 600
        assert engine.console.engine_archive_delay == 15
        # Under hardware record generation the batch is the console's interval.
        assert engine.console.record_generation == 'hardware'
        assert engine.console._loop_batch_interval() == engine.console.archive_interval
        assert all(18 <= datetime.datetime.fromtimestamp(t).hour < 23
                   for t, unused_jump in console.jump_writes)
        assert 'Clock error is' in caplog.text
        # What it learned is where production keeps it: the archive directory.
        state = vantagenext.ClockState.load(str(tmp_path / 'archive' / 'vantagenext' / 'clock.json'))
        assert state.state == vantagenext.ClockState.STEERING
        assert state.drift == pytest.approx(-3.31, abs=0.02)
        monkeypatch.undo()
        engine.shutDown()

    def test_a_clock_check_too_long_for_the_day_is_warned(self, monkeypatch, tmp_path, caplog):
        # One check must land in every day's decision slot.  The longest
        # interval that does is the limit; past it the driver warns at
        # startup, naming the limit, and never refuses to start.
        with caplog.at_level('WARNING'):
            engine, unused_console = self.make_engine(monkeypatch, tmp_path, 0.0, clock_check='86400')
        console = engine.console
        limit = console._clock_check_limit()
        # 23:30 less 00:10, less the console's LOOP batch and the slack.
        assert limit == 84600 - 600 - (console.archive_interval + 15) - 600
        assert 'clock_check of 86400 s in weewx.conf is more than the driver can steer the clock with' in caplog.text
        assert 'allows %d s at most' % limit in caplog.text
        # The slot arithmetic the limit is about: at the limit the slot opens
        # as the midnight window ends and the latest a check can land is the
        # deadline; one second more and the opening cannot move earlier, so
        # a check can land past it.
        deadline, window = VantageNext.JUMP_NO_WRITE_AFTER, VantageNext.CLOCK_JUMP_WINDOW
        for check, fits in ((limit, True), (limit + 1, False)):
            console.clock_check = check
            opens = console._decision_opens(console._now())
            assert opens == window
            assert (opens + check + console._check_lead() <= deadline) == fits
        # The warning's own condition, on the same console: at the limit,
        # none; one second over, warned -- over ethernet too, whose clock is
        # steered from the same evening decision (3.3).
        for check, ethernet, warned in ((limit, False, False), (limit + 1, False, True),
                                        (limit, True, False), (86400, True, True)):
            console.clock_check, console._ethernet = check, ethernet
            caplog.clear()
            with caplog.at_level('WARNING'):
                assert console._warn_if_clock_check_too_long() == warned
            assert ('clock_check' in caplog.text) == warned
        monkeypatch.undo()
        engine.shutDown()

    def test_engine_backstop_centers(self, monkeypatch, tmp_path):
        # Far beyond max_drift: the engine calls setTime, the driver steps to
        # the center, and nothing is set again on the next check.
        engine, console = self.make_engine(monkeypatch, tmp_path, 7.45)
        engine.dispatchEvent(weewx.Event(weewx.STARTUP))
        assert len(console.sets) == 1
        assert abs(console.error - VantageNext.ideal_clock_error(14.5 * 3600, -3.31)) <= 0.6
        polls = console.gettimes
        console.clock.sleep(14400)                         # the engine's next check
        engine.dispatchEvent(weewx.Event(weewx.PRE_LOOP))
        assert console.gettimes > polls     # the engine did check again
        assert len(console.sets) == 1
        monkeypatch.undo()
        engine.shutDown()


class TestStartupCatchup:

    def test_dmpaft_records_reach_the_database(self, monkeypatch, tmp_path):
        # STARTUP makes StdArchive create the database and catch up from the
        # console: genStartupRecords -> genArchiveRecords -> DMPAFT.  BASE_DT
        # is in the past, so the records pass StdArchive's not-in-the-future
        # check.
        times = [BASE_DT + datetime.timedelta(minutes=5 * i) for i in range(3)]
        page = archive_page(0, [
            archive_record_at(t, outTemp=700 + i, outHumidity=50, windSpeed=7,
                              wind_samples=100)
            for i, t in enumerate(times)])
        engine, port, db_file = make_engine(monkeypatch, tmp_path,
                                            dmpaft_reads(1, 0, [page]), archive=True)
        engine.dispatchEvent(weewx.Event(weewx.STARTUP))
        engine.shutDown()

        with sqlite3.connect(db_file) as conn:
            rows = conn.execute(
                'SELECT dateTime, usUnits, interval, outTemp, windSpeed'
                ' FROM archive ORDER BY dateTime').fetchall()
        assert [(r[0], r[1], r[2]) for r in rows] == \
            [(int(t.timestamp()), weewx.US, 5) for t in times]
        assert [r[3] for r in rows] == pytest.approx([70.0, 70.1, 70.2])
        assert [r[4] for r in rows] == [7.0, 7.0, 7.0]

    def test_empty_console_leaves_database_empty(self, monkeypatch, tmp_path):
        # A console with no new records: DMPAFT answers zero pages.
        engine, port, db_file = make_engine(monkeypatch, tmp_path,
                                            dmpaft_reads(0, 0, []), archive=True)
        engine.dispatchEvent(weewx.Event(weewx.STARTUP))
        engine.shutDown()

        with sqlite3.connect(db_file) as conn:
            count = conn.execute('SELECT COUNT(*) FROM archive').fetchone()[0]
        assert count == 0


class TestEngineRun:

    def test_main_loop_end_to_end(self, monkeypatch, tmp_path):
        # engine.run(): STARTUP, then the packet loop.  The script serves two
        # LOOP packets, then a short read (which must END the batch cleanly
        # and lead straight into a new LOOP batch — the fork's recovery),
        # then ends the test from the second batch.
        loop_reads = [
            WAKE, ACK,                       # batch 1: wakeup, LOOP 200
            make_loop1(outTemp=700, windSpeed=5, windDir=90, dayRain=100),
            make_loop1(outTemp=710, windSpeed=3, windDir=180, dayRain=100),
            ShortReadIOError('Expected 99 chars; got 37'),
            WAKE, ACK,                       # batch 2 starts immediately
            EndTest(),
        ]
        engine, port, _ = make_engine(monkeypatch, tmp_path, loop_reads)

        received = []
        engine.bind(weewx.NEW_LOOP_PACKET, lambda event: received.append(event.packet))
        with pytest.raises(EndTest):
            engine.run()

        assert len(received) == 2
        assert received[0]['outTemp'] == pytest.approx(70.0)
        assert received[1]['outTemp'] == pytest.approx(71.0)
        # The driver's own service injected the running gust into each packet.
        assert received[0]['windGust'] == 5.0
        assert received[1]['windGust'] == 5.0
        assert received[1]['windGustDir'] == 90.0
        # The rain delta across the two packets is zero, not None.
        assert received[1]['rain'] == 0.0
        # The short read left its mark, and a second batch was requested.
        assert engine.console.on_bad_read is True
        assert port.writes.count(b'LOOP 200\n') == 2

# ===============================================================================
#                 type = advantage, with a real WeeWX engine
# ===============================================================================

def adv_frame(epoch, **overrides):
    make = make_loop1 if epoch % 4 == 0 else make_loop2
    return make_frame(make(**overrides), epoch)


def record_5_at(epoch):
    """A protocol 5 record, as a console that says 7 sends: ID 2 the ISS,
    heard in full; no finer radiation or UV."""
    return make_record_5(archive_record_at(datetime.datetime.fromtimestamp(epoch), outTemp=700,
                                           wind_samples=114),
                         make_block(vantagenext.record_block), 300, 300, 300,
                         {2: (1, 114, 114, 0)}, means_block(), epoch)


def adv_record(epoch, **overrides):
    return make_stamped_record(
        archive_record_at(datetime.datetime.fromtimestamp(epoch), **overrides), epoch)


class TestAdvantage:
    """A real StdEngine, StdArchive and StdTimeSynch against a scripted
    advantage console: what WeeWX does with packets and records that carry
    the console's own time."""

    E = ADV_E            # 2026-11-15 12:00:00 UTC, the end of an archive interval

    def make_engine(self, monkeypatch, tmp_path, now, reads, timesynch=None, archive=True,
                    last_stamp=None, console_protocol=1):
        db_file = str(tmp_path / 'weewx.sdb')
        port = ScriptedAdvantage(CONSTRUCTION_READS + list(reads), console_protocol)
        monkeypatch.setattr(VantageNext, '_port_factory', staticmethod(lambda vp_dict: port))
        config = make_config(db_file)
        config['VantageNext'].update({'type': 'advantage', 'host': 'console1',
                                      'loop_request': '3'})
        if archive:
            config['Engine']['Services']['archive_services'] = 'weewx.engine.StdArchive'
        if timesynch:
            config['StdTimeSynch'] = timesynch
            config['Engine']['Services']['prep_services'] = 'weewx.engine.StdTimeSynch'
        # The host's clock, the engine's and the driver's, is the test's.
        clock = FakeClock(now)
        monkeypatch.setattr(weewx.engine.time, 'time', clock.now)
        engine = StdEngine(config)
        engine.console._now = clock.now
        engine.console.protocol._last_stamp = last_stamp
        port.writes.clear()
        return engine, port, clock, db_file

    @staticmethod
    def rows(db_file, sql='SELECT dateTime, outTemp FROM archive ORDER BY dateTime'):
        with sqlite3.connect(db_file) as conn:
            return conn.execute(sql).fetchall()

    @staticmethod
    def requests(port):
        return [w for w in port.writes if w != b'\n']

    def test_startup(self, monkeypatch, tmp_path, caplog):
        # The time, the catch-up, the time again, then LOOP.
        E = self.E
        now = E + 1.3
        engine, port, clock, db_file = self.make_engine(
            monkeypatch, tmp_path, now,
            [WAKE] + advtime_reads(now + 0.02)                                  # StdTimeSynch
            + advdmp_reads([adv_record(E - 300, outTemp=700), adv_record(E, outTemp=710)])
            + [WAKE] + advtime_reads(now + 0.02)                                # StdArchive
            + [WAKE, ACK, adv_frame(E + 2), EndTest()],
            timesynch={'clock_check': '14400', 'max_drift': '5'})
        with caplog.at_level('INFO'), pytest.raises(EndTest):
            engine.run()
        monkeypatch.undo()
        assert self.requests(port) == [b'ADVTIME\n', b'ADVDMP 0 512\n', b'ADVTIME\n',
                                       b'ADVLOOP 3 200\n']
        assert self.rows(db_file) == [(E - 300, pytest.approx(70.0)), (E, pytest.approx(71.0))]
        assert 'Clock error is 0.02 seconds (positive is fast)' in caplog.text
        assert engine.console._clock is None
        assert not os.path.exists(str(tmp_path / 'archive' / 'vantagenext'))

    def test_protocol_2_through_the_engine(self, monkeypatch, tmp_path):
        # A console that says 2: the catch-up lands 80-byte records with the
        # block's values, and every LOOP packet has both Davis packets' fields
        # and the block's, one a beat, with the running gust from LOOP2's
        # wind speed.
        E = self.E
        now = E - 10.0
        recs = [make_record_2(archive_record_at(datetime.datetime.fromtimestamp(t), outTemp=700,
                                                outHumidity=46),
                              make_block(vantagenext.record_block, outHumidity=456 + n,
                                         windSpeed=104), t)
                for n, t in enumerate((E - 600, E - 300))]
        frames = [make_combined_frame(make_loop1(outTemp=700, windSpeed=0, monthRain=123),
                                      make_loop2(outTemp=700, windSpeed=s, windGust10=9),
                                      make_block(vantagenext.loop_block, outHumidity=456,
                                                 dewpoint=252), t)
                  for t, s in ((E - 8, 6), (E - 6, 11), (E - 4, 7))]
        engine, port, clock, db_file = self.make_engine(
            monkeypatch, tmp_path, now,
            advdmp_reads(recs) + [WAKE] + advtime_reads(now) + [WAKE, ACK] + frames
            + [EndTest()], console_protocol=2)
        seen = []
        engine.bind(weewx.NEW_LOOP_PACKET, lambda event: seen.append(dict(event.packet)))
        with pytest.raises(EndTest):
            engine.run()
        monkeypatch.undo()
        assert self.requests(port) == [b'ADVDMP 0 512 4\n', b'ADVTIME\n', b'ADVLOOP 4 200\n']
        assert self.rows(db_file, 'SELECT dateTime, outHumidity, windSpeed FROM archive '
                                  'ORDER BY dateTime') == [
            (E - 600, pytest.approx(45.6), pytest.approx(10.4)),
            (E - 300, pytest.approx(45.7), pytest.approx(10.4))]
        assert [p['dateTime'] for p in seen] == [E - 8, E - 6, E - 4]
        assert [p['windSpeed'] for p in seen] == [6.0, 11.0, 7.0]
        assert [p['windGust'] for p in seen] == [6.0, 11.0, 11.0]
        for p in seen:
            assert p['outHumidity'] == pytest.approx(45.6) and p['dewpoint'] == pytest.approx(25.2)
            assert p['monthRain'] == pytest.approx(1.23) and p['windGust10'] == 9.0

    def test_protocol_3_through_the_engine(self, monkeypatch, tmp_path):
        # A console that says 3: the catch-up lands 86-byte records.  The
        # first covers 85 s after a restart of the receiver, with more
        # packets than were due in them at any ISS ID: stored as 100, where a
        # whole interval's packets would make it about a third.  The second
        # was made at a 60-minute interval and is stored as one.  The third's
        # ISS changed ID inside it: no reception figure.  LOOP is protocol 2's.
        E = self.E
        now = E - 10.0

        def rec(t, listened, interval_secs, iss_secs, samples):
            return make_record_3(
                archive_record_at(datetime.datetime.fromtimestamp(t), outTemp=700,
                                  wind_samples=samples),
                make_block(vantagenext.record_block, outHumidity=456), listened,
                interval_secs, iss_secs, t)
        recs = [rec(E - 900, 85, 300, 85, 40), rec(E - 600, 3600, 3600, 3600, 0),
                rec(E - 300, 300, 300, 0x7fff, 60)]
        frame = make_combined_frame(make_loop1(outTemp=700), make_loop2(outTemp=700),
                                    make_block(vantagenext.loop_block, outHumidity=456), E - 8)
        engine, port, clock, db_file = self.make_engine(
            monkeypatch, tmp_path, now,
            advdmp_reads(recs) + [WAKE] + advtime_reads(now) + [WAKE, ACK, frame, EndTest()],
            console_protocol=3)
        seen = []
        engine.bind(weewx.NEW_LOOP_PACKET, lambda event: seen.append(event.packet['dateTime']))
        with pytest.raises(EndTest):
            engine.run()
        monkeypatch.undo()
        assert self.requests(port) == [b'ADVDMP 0 512 12\n', b'ADVTIME\n', b'ADVLOOP 4 200\n']
        assert self.rows(db_file, 'SELECT dateTime, interval, rxCheckPercent, outHumidity '
                                  'FROM archive ORDER BY dateTime') == [
            (E - 900, 5, 100.0, pytest.approx(45.6)),
            (E - 600, 60, 0.0, pytest.approx(45.6)),
            (E - 300, 5, None, pytest.approx(45.6))]
        assert seen == [E - 8]

    def test_protocol_4_through_the_engine(self, monkeypatch, tmp_path):
        # A console that says 4: the catch-up lands 142-byte records, and the
        # reception figure stored is the console's own count for the ISS (ID
        # 2 here), not the wind samples over the packets due.  The second
        # record's list of stations changed inside its interval (a dash for
        # the ISS's listening time): it has a figure all the same.  In the
        # third the ISS was not yet found: none.  Each station's own figure
        # reaches the services, and is stored where the database has a column
        # for it (ID 3 here) and passed by where it has none (ID 4).
        E = self.E
        now = E - 10.0

        def rec(t, iss_secs, samples, stations):
            return make_record_4(
                archive_record_at(datetime.datetime.fromtimestamp(t), outTemp=700,
                                  wind_samples=samples),
                make_block(vantagenext.record_block, outHumidity=456), 300, 300, iss_secs,
                stations, t)
        recs = [rec(E - 900, 300, 114, {2: (1, 57, 114, 0), 3: (4, 84, 112, 2),
                                        4: (4, 110, 110, 0)}),
                rec(E - 600, 0x7fff, 100, {2: (1, 38, 38, 0), 3: (4, 0, 0, 0)}),
                rec(E - 300, 300, 0, {2: (1, 0, 0, 0), 3: (4, 28, 112, 0)})]
        frame = make_combined_frame(make_loop1(outTemp=700), make_loop2(outTemp=700),
                                    make_block(vantagenext.loop_block, outHumidity=456), E - 8)
        engine, port, clock, db_file = self.make_engine(
            monkeypatch, tmp_path, now,
            advdmp_reads(recs) + [WAKE] + advtime_reads(now) + [WAKE, ACK, frame, EndTest()],
            console_protocol=4)
        # The column, as "weectl database add-column" adds it; WeeWX reads a
        # table's columns when it opens it, so, as after the restart that
        # follows, they are read again.
        manager = engine.db_binder.get_manager('wx_binding', initialize=True)
        manager.add_column('rxCheckPercentId3', 'REAL')
        manager.sqlkeys = manager.connection.columnsOf(manager.table_name)
        seen = []
        engine.bind(weewx.NEW_ARCHIVE_RECORD, lambda event: seen.append(
            (event.record['dateTime'], event.record.get('rxCheckPercentId4'))))
        with pytest.raises(EndTest):
            engine.run()
        monkeypatch.undo()
        assert self.requests(port) == [b'ADVDMP 0 512 28\n', b'ADVTIME\n', b'ADVLOOP 4 200\n']
        assert self.rows(db_file, 'SELECT dateTime, interval, rxCheckPercent, '
                                  'rxCheckPercentId3 FROM archive ORDER BY dateTime') == [
            (E - 900, 5, 50.0, 75.0), (E - 600, 5, 100.0, None), (E - 300, 5, None, 25.0)]
        assert seen == [(E - 900, 100.0), (E - 600, None), (E - 300, None)]

    def test_protocol_5_through_the_engine(self, monkeypatch, tmp_path):
        # A console that says 5: the catch-up lands 150-byte records with
        # the finer radiation mean stored in place of the Davis 60, and the
        # Davis UV where the block's UV is a dash.  The second record has no finer values: the Davis
        # ones.  The finer high reaches the services; WeeWX's schema has no
        # column for it.  LOOP is asked for with 36, and its packets carry
        # the finer radiation.
        E = self.E
        now = E - 10.0

        def rec(t, means):
            return make_record_5(
                archive_record_at(datetime.datetime.fromtimestamp(t), outTemp=700,
                                  wind_samples=114, radiation=60, highRadiation=63, UV=34,
                                  highUV=40),
                make_block(vantagenext.record_block, outHumidity=456), 300, 300, 300,
                {2: (1, 114, 114, 0)}, means_block(*means), t)
        recs = [rec(E - 600, (595, 0x7fff, 633, 0x7fff)), rec(E - 300, ())]
        davis = dict(outTemp=700, radiation=60, UV=34)
        frame = make_frame_5(make_loop1(**davis), make_loop2(**davis),
                             make_block(vantagenext.loop_block, outHumidity=456),
                             598, 0x7fff, E - 8)
        engine, port, clock, db_file = self.make_engine(
            monkeypatch, tmp_path, now,
            advdmp_reads(recs) + [WAKE] + advtime_reads(now) + [WAKE, ACK, frame, EndTest()],
            console_protocol=5)
        records, packets = [], []
        engine.bind(weewx.NEW_ARCHIVE_RECORD, lambda event: records.append(
            (event.record['dateTime'], event.record.get('highRadiation'),
             event.record.get('highUV'))))
        engine.bind(weewx.NEW_LOOP_PACKET, lambda event: packets.append(
            (event.packet['dateTime'], event.packet.get('radiation'), event.packet.get('UV'))))
        with pytest.raises(EndTest):
            engine.run()
        monkeypatch.undo()
        assert self.requests(port) == [b'ADVDMP 0 512 60\n', b'ADVTIME\n', b'ADVLOOP 36 200\n']
        assert self.rows(db_file, 'SELECT dateTime, radiation, UV FROM archive '
                                  'ORDER BY dateTime') == [
            (E - 600, 59.5, pytest.approx(3.4)), (E - 300, 60.0, pytest.approx(3.4))]
        assert records == [(E - 600, 63.3, pytest.approx(4.0)), (E - 300, 63.0, pytest.approx(4.0))]
        assert packets == [(E - 8, 59.8, pytest.approx(3.4))]

    def test_protocol_7_through_the_engine(self, monkeypatch, tmp_path):
        # A console that says 7: LOOP is asked for with 100, and the record
        # the console sends for the period has the UPS's values added by
        # WeeWX from the period's packets, as the driver registered them:
        # the last runtime, charge and voltage known (the packet stamped E,
        # which knows none, is not one), and on battery at any time.  The
        # catch-up record has none.  consBatteryVoltage is stored; WeeWX's
        # schema has no column for the three new ones, which reach the
        # services.
        E = self.E
        now = E - 10.0
        ups = {E - 8: (1350, 900, 1000, 0), E - 6: (1290, 600, 800, 1),
               E - 4: (1340, 540, 810, 0), E - 2: (1341, 530, 812, 0),
               E: (0x7fff,) * 4, E + 2: (1360, 999, 999, 0)}
        frames = [make_frame_7(make_loop1(outTemp=700), make_loop2(outTemp=700),
                               make_block(vantagenext.loop_block), 0x7fff, 0x7fff,
                               ups.get(stamp, ups[E + 2]), stamp)
                  for stamp in range(E - 8, E + 17, 2)]
        engine, port, clock, db_file = self.make_engine(
            monkeypatch, tmp_path, now,
            advdmp_reads([record_5_at(E - 300)])                                # the catch-up
            + [WAKE] + advtime_reads(now)
            + [WAKE, ACK] + frames
            + advdmp_reads([record_5_at(E)])
            + [WAKE, ACK, EndTest()],
            console_protocol=7)
        records = []
        engine.bind(weewx.NEW_ARCHIVE_RECORD, lambda event: records.append(
            tuple(event.record.get(k) for k in ('dateTime', 'consBatteryVoltage', 'upsRuntime',
                                                'upsCharge', 'upsOnBattery'))))
        with pytest.raises(EndTest):
            engine.run()
        monkeypatch.undo()
        assert self.requests(port) == [b'ADVDMP 0 512 60\n', b'ADVTIME\n', b'ADVLOOP 100 200\n',
                                       b'ADVDMP %d 512 60\n' % (E - 300),
                                       b'ADVLOOP 100 200 %d\n' % (E + 16)]
        assert records == [(E - 300, None, None, None, None),
                           (E, 13.41, 3180, pytest.approx(81.2), 1)]
        assert self.rows(db_file, 'SELECT dateTime, consBatteryVoltage FROM archive '
                                  'ORDER BY dateTime') == [(E - 300, None), (E, 13.41)]

    def test_protocol_8_through_the_engine(self, monkeypatch, tmp_path):
        # A console that says 8: a record WeeWX was not running for is stored
        # with the extra stations a Davis record has no room for, in the
        # columns WeeWX's schema has for them.
        E = self.E
        now = E - 10.0

        def rec(t, extras):
            return make_record_8(
                archive_record_at(datetime.datetime.fromtimestamp(t), outTemp=700,
                                  wind_samples=114),
                make_block(vantagenext.record_block, extraTemp1=655), 300, 300, 300,
                {2: (1, 114, 114, 0)}, means_block(), extras, t)
        recs = [rec(E - 600, extras_block({4: 701, 7: -5}, {3: 451, 7: 999})),
                rec(E - 300, extras_block())]
        engine, port, clock, db_file = self.make_engine(
            monkeypatch, tmp_path, now,
            advdmp_reads(recs) + [WAKE] + advtime_reads(now) + [WAKE, ACK, EndTest()],
            console_protocol=8)
        with pytest.raises(EndTest):
            engine.run()
        monkeypatch.undo()
        assert self.requests(port) == [b'ADVDMP 0 512 188\n', b'ADVTIME\n', b'ADVLOOP 100 200\n']
        assert self.rows(db_file, 'SELECT dateTime, extraTemp1, extraTemp4, extraTemp5, '
                                  'extraTemp7, extraHumid3, extraHumid7 FROM archive '
                                  'ORDER BY dateTime') == [
            (E - 600, 65.5, 70.1, None, -0.5, 45.1, 99.9),
            (E - 300, 65.5, None, None, None, None, None)]

    def test_protocol_9_through_the_engine(self, monkeypatch, tmp_path):
        # A console that says 9.  The record WeeWX was not running for has
        # the six fields the console sent with it.  The record of the period
        # WeeWX heard has each field the console sent, and each it sent as a
        # dash filled in by WeeWX from the period's packets, as with
        # protocol 7: a dash is no key in the record, never a None.
        E = self.E
        now = E - 10.0

        def rec(t, *blocks):
            return make_record_9(make_record_8(
                archive_record_at(datetime.datetime.fromtimestamp(t), outTemp=700,
                                  wind_samples=114),
                make_block(vantagenext.record_block), 300, 300, 300,
                {2: (1, 114, 114, 0)}, means_block(), extras_block(), t),
                ups_loop_block(*blocks))
        frames = [make_frame_7(make_loop1(outTemp=700, txBatteryStatus=2), make_loop2(outTemp=700),
                               make_block(vantagenext.loop_block, THSW=300), 0x7fff, 0x7fff,
                               (1341, 530, 812, 1 if stamp == E - 6 else 0), stamp)
                  for stamp in range(E - 8, E + 17, 2)]
        engine, port, clock, db_file = self.make_engine(
            monkeypatch, tmp_path, now,
            advdmp_reads([rec(E - 300, (5460, 1920, 1000, 1), -123, 4)])        # the catch-up
            + [WAKE] + advtime_reads(now)
            + [WAKE, ACK] + frames
            + advdmp_reads([rec(E, (0x7fff, 2000, 0x7fff, 0x7fff), 250, 0x7fff)])
            + [WAKE, ACK, EndTest()],
            console_protocol=9)
        names = ('dateTime', 'consBatteryVoltage', 'upsRuntime', 'upsCharge', 'upsOnBattery',
                 'THSW', 'txBatteryStatus')
        records = []
        engine.bind(weewx.NEW_ARCHIVE_RECORD, lambda event: records.append(
            tuple(event.record.get(k) for k in names)))
        with pytest.raises(EndTest):
            engine.run()
        monkeypatch.undo()
        assert self.requests(port) == [b'ADVDMP 0 512 508\n', b'ADVTIME\n', b'ADVLOOP 100 200\n',
                                       b'ADVDMP %d 512 508\n' % (E - 300),
                                       b'ADVLOOP 100 200 %d\n' % (E + 16)]
        assert records == [
            (E - 300, 54.6, 11520, 100.0, 1, pytest.approx(-12.3), 4),
            # The runtime and THSW are the record's; the rest are the packets'.
            (E, 13.41, 12000, pytest.approx(81.2), 1, 25.0, 2)]
        assert self.rows(db_file, 'SELECT dateTime, consBatteryVoltage, txBatteryStatus '
                                  'FROM archive ORDER BY dateTime') == [
            (E - 300, 54.6, 4.0), (E, 13.41, 2.0)]

    def test_protocol_10_through_the_engine(self, monkeypatch, tmp_path):
        # A console that says 10: LOOP is asked for with 228 and the records
        # as with protocol 9.  The record of the period WeeWX heard has the
        # last weekRain and calendarYearRain known in it, from its packets;
        # the record WeeWX was not running for has neither.  Its rain is the
        # console's own, and the packets' is the day's.
        E = self.E
        now = E - 10.0
        totals = {E - 8: (150, 1538), E - 6: (0, 1538), E - 4: (2, 1540),
                  E: (0x7fffffff, 0x7fffffff)}

        def rec(t):
            return make_record_9(make_record_8(
                archive_record_at(datetime.datetime.fromtimestamp(t), outTemp=700,
                                  wind_samples=114),
                make_block(vantagenext.record_block), 300, 300, 300,
                {2: (1, 114, 114, 0)}, means_block(), extras_block(), t), ups_loop_block())
        frames = [make_frame_10(
            make_frame_7(make_loop1(outTemp=700, dayRain=5), make_loop2(outTemp=700, dayRain=5),
                         make_block(vantagenext.loop_block), 0x7fff, 0x7fff, (0x7fff,) * 4, stamp),
            *totals.get(stamp, (2, 1540))) for stamp in range(E - 8, E + 17, 2)]
        engine, port, clock, db_file = self.make_engine(
            monkeypatch, tmp_path, now,
            advdmp_reads([rec(E - 300)])                                        # the catch-up
            + [WAKE] + advtime_reads(now)
            + [WAKE, ACK] + frames
            + advdmp_reads([rec(E)])
            + [WAKE, ACK, EndTest()],
            console_protocol=10)
        records, packets = [], []
        engine.bind(weewx.NEW_ARCHIVE_RECORD, lambda event: records.append(
            tuple(event.record.get(k) for k in ('dateTime', 'weekRain', 'calendarYearRain'))))
        engine.bind(weewx.NEW_LOOP_PACKET, lambda event: packets.append(
            tuple(event.packet[k] for k in ('weekRain', 'calendarYearRain', 'rain'))))
        with pytest.raises(EndTest):
            engine.run()
        monkeypatch.undo()
        assert self.requests(port) == [b'ADVDMP 0 512 508\n', b'ADVTIME\n', b'ADVLOOP 228 200\n',
                                       b'ADVDMP %d 512 508\n' % (E - 300),
                                       b'ADVLOOP 228 200 %d\n' % (E + 16)]
        assert packets[:5] == [(1.5, 15.38, None), (0.0, 15.38, 0.0), (0.02, 15.4, 0.0),
                               (0.02, 15.4, 0.0), (None, None, 0.0)]
        assert records == [(E - 300, None, None), (E, 0.02, 15.4)]

    def test_one_interval_end_to_end(self, monkeypatch, tmp_path):
        # The frame stamped E is in the period ending E; the frame stamped
        # E + 2 ends it; the frame stamped E + 16 breaks the LOOP for the
        # download; LOOP resumes from that stamp.
        E = self.E
        now = E - 10.0
        temps = {E: 800, E + 2: 900}            # the period's high, and the next period's
        frames = [adv_frame(stamp, outTemp=temps.get(stamp, 700))
                  for stamp in range(E - 8, E + 17, 2)]
        engine, port, clock, db_file = self.make_engine(
            monkeypatch, tmp_path, now,
            advdmp_reads([adv_record(E - 300, outTemp=700)])                   # the catch-up
            + [WAKE] + advtime_reads(now)
            + [WAKE, ACK] + frames
            + advdmp_reads([adv_record(E, outTemp=700)])
            + [WAKE, ACK, EndTest()])
        ended = []
        engine.bind(weewx.END_ARCHIVE_PERIOD,
                    lambda event: ended.append((event.packet['dateTime'], event.end)))
        with pytest.raises(EndTest):
            engine.run()
        monkeypatch.undo()
        assert ended == [(E + 2, E)]
        assert self.requests(port) == [b'ADVDMP 0 512\n', b'ADVTIME\n', b'ADVLOOP 3 200\n',
                                       b'ADVDMP %d 512\n' % (E - 300),
                                       b'ADVLOOP 3 200 %d\n' % (E + 16)]
        assert self.rows(db_file) == [(E - 300, pytest.approx(70.0)), (E, pytest.approx(70.0))]
        # The record stamped E took its LOOP highs from the period ending E:
        # the 80.0 of the frame stamped E, and not the 90.0 of E + 2.
        assert self.rows(db_file, 'SELECT max FROM archive_day_outTemp') == [(pytest.approx(80.0),)]

    @staticmethod
    def accumulator_of(archive, stop):
        """StdArchive's accumulator for the period ending at stop.  WeeWX 5.6
        keeps one for each period still collecting (periods.open, by stop
        time); before it there were two, the current one and the one before."""
        if hasattr(archive, 'periods'):
            return archive.periods.open[stop]
        return [a for a in (archive.old_accumulator, archive.accumulator)
                if a is not None and a.timespan.stop == stop][0]

    def test_a_gust_is_counted_in_one_archive_period(self, monkeypatch, tmp_path):
        # A 31 mph gust in the frame stamped E, the last of its period, and
        # 5 mph after.  The running gust the driver adds to each packet starts
        # afresh with the frame stamped E + 2, the first of the next period:
        # that packet does not carry the 31, and the next period's high does
        # not hold it.
        E = self.E
        now = E - 10.0
        speeds = {E - 4: 12, E: 31, E + 2: 8, E + 300: 9}
        stamps = list(range(E - 8, E + 17, 2))
        after = [E + 298, E + 300, E + 302]                      # a second boundary, by a jump
        engine, port, clock, db_file = self.make_engine(
            monkeypatch, tmp_path, now,
            advdmp_reads([adv_record(E - 300)])
            + [WAKE] + advtime_reads(now)
            + [WAKE, ACK] + [adv_frame(s, windSpeed=speeds.get(s, 5)) for s in stamps]
            + advdmp_reads([adv_record(E, windSpeed=5)])
            + [WAKE, ACK] + [adv_frame(s, windSpeed=speeds.get(s, 5)) for s in after]
            + [EndTest()])
        seen = {}

        def note(event):
            seen[event.packet['dateTime'] - E] = (event.packet['windSpeed'],
                                                  event.packet['windGust'])
        engine.bind(weewx.NEW_LOOP_PACKET, note)
        archive = [s for s in engine.service_obj if isinstance(s, weewx.engine.StdArchive)][0]
        with pytest.raises(EndTest):
            engine.run()
        monkeypatch.undo()
        assert seen[-8] == (5.0, 5.0) and seen[-4] == (12.0, 12.0) and seen[-2] == (5.0, 12.0)
        assert seen[0] == (31.0, 31.0)
        assert seen[2] == (8.0, 8.0)                              # not 31
        # ... and that frame's own 8 stays the period's highest, through
        # WeeWX's announcement of the period's end, which follows it.
        assert seen[4] == (5.0, 8.0) and seen[16] == (5.0, 8.0) and seen[298] == (5.0, 8.0)
        assert seen[300] == (9.0, 9.0) and seen[302] == (5.0, 5.0)
        # WeeWX's own accumulator for the period (E, E + 300]: its gust high
        # is that period's 9, where the 31 of the period before would be.
        period = self.accumulator_of(archive, E + 300)
        assert period.timespan.stop == E + 300
        assert period['windGust'].max == 9.0

    def test_a_replay_across_two_archive_boundaries(self, monkeypatch, tmp_path, caplog):
        # After an outage the driver asks from the last stamp it received,
        # 12:03:06, and the console replays to 12:11:00: 237 frames, the
        # first 200 at once.  WeeWX last stored the record stamped E; the
        # console has since committed E + 300 and E + 600.
        E = self.E
        first = list(range(E + 188, E + 588, 2))                  # one request's 200
        second = list(range(E + 318, E + 662, 2))                 # what the next brings
        temps = {E + 200: 800, E + 400: 950}

        def frames(stamps):
            return [adv_frame(stamp, outTemp=temps.get(stamp, 700)) for stamp in stamps]
        read_1 = [s for s in first if s <= E + 316]               # to the break
        read_2 = [s for s in second if s <= E + 616]
        engine, port, clock, db_file = self.make_engine(
            monkeypatch, tmp_path, E + 186.4,
            advdmp_reads([adv_record(E, outTemp=700)])                         # the catch-up
            + [WAKE] + advtime_reads(E + 186.4)
            + [WAKE, ACK] + frames(read_1)
            # The download's wake-up reads past the 135 frames still unread.
            + waiting_frames(frames(s for s in first if s > E + 316))
            + advdmp_reads([adv_record(E + 300, outTemp=700), adv_record(E + 600, outTemp=700)])
            + [WAKE, ACK] + frames(read_2)
            + waiting_frames(frames(s for s in second if s > E + 616))
            + advdmp_reads([])
            + [WAKE, ACK, EndTest()],
            last_stamp=E + 186)

        def outage_over(event):
            clock.t = max(clock.t, E + 661.0)
        engine.bind(weewx.NEW_LOOP_PACKET, outage_over)
        with caplog.at_level('INFO'), pytest.raises(EndTest):
            engine.run()
        monkeypatch.undo()
        assert len(read_1) == 65 and len(first) - len(read_1) == 135
        assert self.requests(port) == [
            b'ADVDMP 0 512\n', b'ADVTIME\n',
            b'ADVLOOP 3 200 %d\n' % (E + 186),
            b'ADVDMP %d 512\n' % E,
            b'ADVLOOP 3 200 %d\n' % (E + 316),
            b'ADVDMP %d 512\n' % (E + 600),
            b'ADVLOOP 3 200 %d\n' % (E + 616)]
        # Each wake-up was one newline, and nothing was flushed or logged
        # as an error.
        assert port.writes.count(b'\n') == 7 and port.flushes == 0
        assert [r.getMessage() for r in caplog.records if r.levelname in ('ERROR', 'WARNING')] == []
        assert [row[0] for row in self.rows(db_file)] == [E, E + 300, E + 600]
        # The record stamped E + 300 has its LOOP high, 80.0 at E + 200.  The
        # record stamped E + 600 was stored before its packets were replayed,
        # so the 95.0 at E + 400 is not in the day's high.
        assert self.rows(db_file, 'SELECT max FROM archive_day_outTemp') == [(pytest.approx(80.0),)]

    def test_a_clock_check_past_max_drift_sets_nothing_and_warns(self, monkeypatch, tmp_path,
                                                                  caplog):
        # The console's clock reads 7 s fast and it reports it is not
        # synchronized.  clock_check is a day: nothing is steered, so no
        # warning about steering either.
        now = self.E + 19.0
        with caplog.at_level('INFO'):
            engine, port, clock, db_file = self.make_engine(
                monkeypatch, tmp_path, now,
                ([WAKE] + advtime_reads(now + 7.0, synchronized=False)) * 2,
                timesynch={'clock_check': '86400', 'max_drift': '5'}, archive=False)
            engine.dispatchEvent(weewx.Event(weewx.STARTUP))
        monkeypatch.undo()
        engine.shutDown()
        assert self.requests(port) == [b'ADVTIME\n', b'ADVTIME\n']
        clock_lines = [(r.levelname, r.getMessage()) for r in caplog.records
                       if 'lock' in r.getMessage()]
        assert clock_lines == [
            ('WARNING', 'Clock: the advantage console reports that its clock is not '
                        'synchronized.'),
            ('INFO', 'Clock error is 7.00 seconds (positive is fast)'),
            ('WARNING', 'Clock: not set.  An advantage console keeps its own clock; it reads '
                        '+7.00 s against this host (the console reports its clock NOT '
                        'synchronized).  Check the time service on whichever is wrong.')]
        assert engine.console.clock_check == 86400
