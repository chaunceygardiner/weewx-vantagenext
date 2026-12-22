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
"""Console-protocol tests: the real BaseWrapper and VantageNext protocol code
runs against a ScriptedWrapper that fakes only the byte-level read/write.
Covers wakeup/ACK/CRC/retry primitives, DMPAFT and DMP archive downloads,
time get/set, and the EEPROM read/write commands."""

import datetime
import io
import locale
import logging
import re
import struct
import time

import pytest

from common import (ACK, BASE_DT, WAKE, ClockConsole, FakeClock, ScriptedWrapper, archive_page,
                    SteeredConsole, archive_record_at, bare_station, clock_station,
                    dmpaft_reads, eeprom_reads, make_archive_b, setup_reads, with_crc)

import vantagenext
from vantagenext import VantageNext, VantageNextConfigurator

import weewx


# ===============================================================================
#                            BaseWrapper primitives
# ===============================================================================

class TestWakeupConsole:

    def test_gentle_wakeup(self):
        port = ScriptedWrapper([WAKE])
        port.wakeup_console()
        assert port.writes == [b'\n']
        assert port.flushes == 0

    def test_rude_wakeup(self):
        # A junk response triggers a flush, then the LF CR arrives.
        port = ScriptedWrapper([b'xx', WAKE])
        port.wakeup_console()
        assert port.flushes == 1

    def test_wakeup_failure(self):
        port = ScriptedWrapper([b'xx', b'yy'] * 3)
        with pytest.raises(weewx.WakeupError):
            port.wakeup_console(max_tries=3)


class TestSendData:

    def test_ack(self):
        port = ScriptedWrapper([ACK])
        port.send_data(b'TEST\n')
        assert port.writes == [b'TEST\n']

    def test_no_ack_raises(self):
        port = ScriptedWrapper([b'\x21'])
        with pytest.raises(weewx.WeeWxIOError):
            port.send_data(b'TEST\n')


class TestSendDataWithCrc16:

    def test_crc_appended_and_acked(self):
        port = ScriptedWrapper([ACK])
        port.send_data_with_crc16(b'\x01\x02')
        assert port.writes == [with_crc(b'\x01\x02')]

    def test_retry_then_ack(self):
        port = ScriptedWrapper([b'\x21', ACK])
        port.send_data_with_crc16(b'\x01\x02')
        assert len(port.writes) == 2

    def test_no_ack_raises_crc_error(self):
        port = ScriptedWrapper([b'\x21'] * 3)
        with pytest.raises(weewx.CRCError):
            port.send_data_with_crc16(b'\x01\x02', max_tries=3)


class TestSendCommand:

    def test_ok_response(self):
        port = ScriptedWrapper([WAKE, b'\n\rOK\n\r21629 15 0 3204 128\n\r'])
        assert port.send_command(b'RXCHECK\n') == [b'21629 15 0 3204 128']

    def test_not_ok_retries_then_raises(self):
        port = ScriptedWrapper([WAKE, b'\n\rERR\n\r'] * 3)
        with pytest.raises(weewx.RetriesExceeded):
            port.send_command(b'RXCHECK\n', max_tries=3)


class TestGetDataWithCrc16:

    def test_good_crc_first_try(self):
        port = ScriptedWrapper([with_crc(b'\x01\x02\x03\x04')])
        assert port.get_data_with_crc16(6) == with_crc(b'\x01\x02\x03\x04')

    def test_prompt_written(self):
        port = ScriptedWrapper([with_crc(b'\x01\x02')])
        port.get_data_with_crc16(4, prompt=ACK)
        assert port.writes == [ACK]

    def test_bad_crc_sends_resend(self):
        good = with_crc(b'\x01\x02\x03\x04')
        corrupt = bytearray(good)
        corrupt[0] ^= 0xFF
        port = ScriptedWrapper([bytes(corrupt), good])
        assert port.get_data_with_crc16(6) == good
        assert port.writes == [b'\x15']  # the resend request

    def test_persistent_bad_crc_raises_crc_error(self):
        good = with_crc(b'\x01\x02\x03\x04')
        corrupt = bytes([good[0] ^ 0xFF]) + good[1:]
        port = ScriptedWrapper([corrupt] * 3)
        with pytest.raises(weewx.CRCError):
            port.get_data_with_crc16(6, max_tries=3)

    def test_timeout_raises_io_error(self):
        port = ScriptedWrapper([weewx.WeeWxIOError('timeout')] * 3)
        with pytest.raises(weewx.WeeWxIOError):
            port.get_data_with_crc16(6, max_tries=3)


# ===============================================================================
#                            DMPAFT archive download
# ===============================================================================

class TestGenDavisArchiveRecords:

    def test_two_full_pages(self):
        times = [BASE_DT + datetime.timedelta(minutes=5 * i) for i in range(10)]
        pages = [
            archive_page(0, [archive_record_at(t, outTemp=700 + i)
                             for i, t in enumerate(times[:5])]),
            archive_page(1, [archive_record_at(t, outTemp=705 + i)
                             for i, t in enumerate(times[5:])]),
        ]
        station = bare_station(archive_interval_=300)
        station.port = ScriptedWrapper(dmpaft_reads(2, 0, pages))
        since_ts = int(BASE_DT.timestamp()) - 1
        records = list(station.genDavisArchiveRecords(since_ts))
        assert len(records) == 10
        assert [r['dateTime'] for r in records] == [int(t.timestamp()) for t in times]
        assert records[0]['outTemp'] == pytest.approx(70.0)
        assert records[9]['outTemp'] == pytest.approx(70.9)
        # The requested start stamp went over the wire, little-endian,
        # followed by its CRC.
        since_tt = time.localtime(since_ts)
        date_stamp = since_tt[2] + (since_tt[1] << 5) + ((since_tt[0] - 2000) << 9)
        time_stamp = since_tt[3] * 100 + since_tt[4]
        assert station.port.writes[2] == with_crc(struct.pack('<HH', date_stamp, time_stamp))
        # Each page was prompted with an ACK.
        assert station.port.writes[3:] == [ACK, ACK]

    def test_start_index_skips_older_records(self):
        times = [BASE_DT + datetime.timedelta(minutes=5 * i) for i in range(5)]
        page = archive_page(0, [archive_record_at(t) for t in times])
        station = bare_station(archive_interval_=300)
        station.port = ScriptedWrapper(dmpaft_reads(1, 2, [page]))
        records = list(station.genDavisArchiveRecords(int(BASE_DT.timestamp()) - 1))
        assert [r['dateTime'] for r in records] == [int(t.timestamp()) for t in times[2:]]

    def test_since_ts_none_dumps_all(self):
        page = archive_page(0, [archive_record_at(BASE_DT)])
        station = bare_station(archive_interval_=300)
        station.port = ScriptedWrapper(dmpaft_reads(1, 0, [page]))
        records = list(station.genDavisArchiveRecords(None))
        assert len(records) == 1
        assert station.port.writes[2] == with_crc(struct.pack('<HH', 0, 0))

    def test_unused_record_ends_dump(self):
        page = archive_page(0, [archive_record_at(BASE_DT),
                                archive_record_at(BASE_DT + datetime.timedelta(minutes=5))])
        station = bare_station(archive_interval_=300)
        # npages claims 2, but the unused slot on page 1 ends the dump early.
        station.port = ScriptedWrapper(dmpaft_reads(2, 0, [page]))
        records = list(station.genDavisArchiveRecords(int(BASE_DT.timestamp()) - 1))
        assert len(records) == 2

    def test_declining_timestamp_ends_dump(self):
        # A record more than max_dst_jump older than the last good one means
        # the logger wrapped; the dump ends.
        old_dt = BASE_DT - datetime.timedelta(seconds=7200 + 300)
        page = archive_page(0, [archive_record_at(BASE_DT), archive_record_at(old_dt)])
        station = bare_station(archive_interval_=300)
        station.port = ScriptedWrapper(dmpaft_reads(1, 0, [page]))
        records = list(station.genDavisArchiveRecords(int(BASE_DT.timestamp()) - 1))
        assert len(records) == 1

    @pytest.mark.parametrize('npages, start_index, returned, said', [
        (512, 0, 0, True),      # the first record is older than the time asked for
        (2, 0, 4, True),        # six of ten outstanding: more than a page
        (2, 0, 5, False),       # five: the wrap can fall anywhere in the last page
        (2, 0, 9, False),
        (2, 2, 2, True),        # the records before the starting index were not promised
        (2, 2, 3, False),
    ])
    def test_a_console_far_short_of_what_it_promised_is_reported(
            self, npages, start_index, returned, said, caplog):
        good = [BASE_DT + datetime.timedelta(minutes=5 * i) for i in range(returned)]
        old = BASE_DT - datetime.timedelta(days=3)
        slots = [old] * start_index + good + [old] * (10 - start_index - returned)
        pages = [archive_page(n, [archive_record_at(t) for t in slots[5 * n:5 * n + 5]])
                 for n in range(2)]
        # A day after the records: the download stopped far short of the present.
        station = bare_station(archive_interval_=300,
                               _now=lambda: BASE_DT.timestamp() + 86400)
        # Only the pages up to the old record are asked for.
        wanted = (start_index + returned) // 5 + 1
        station.port = ScriptedWrapper(dmpaft_reads(npages, start_index, pages[:wanted]))
        with caplog.at_level(logging.INFO):
            records = list(station.genDavisArchiveRecords(int(BASE_DT.timestamp()) - 1))
        assert [r['dateTime'] for r in records] == [int(t.timestamp()) for t in good]
        assert [(r.levelname, r.getMessage()) for r in caplog.records] == ([
            ('ERROR', 'Logger promised %d archive records, but returned %d before its '
                      'timestamps went backwards.' % (npages * 5 - start_index, returned)),
            ('ERROR', 'This is what corrupt logger memory looks like; a console whose clock was '
                      'moved back, or one that replaced another, can look the same.  For how to '
                      'fix it, see https://github.com/weewx/weewx/wiki/Troubleshooting-the-Davis-Vantage-'
                      'station#corrupt-station-memory')] if said else [])

    CORRUPT_LINES = 2

    def test_a_page_more_than_the_logger_holds_reaching_the_present_is_not_reported(
            self, caplog):
        # An Envoy's download at 09:20:15 on 2026-12-20, its logger sound: asked for the records
        # after 09:15, it promised 513 pages from index 4 (2561 records, one more page than it
        # holds), sent the 09:20 record, then its oldest.  Nothing was missing.
        newest = BASE_DT + datetime.timedelta(minutes=5)
        oldest = BASE_DT - datetime.timedelta(days=8, hours=21)
        pages = [archive_page(0, [archive_record_at(oldest)] * 4 + [archive_record_at(newest)]),
                 archive_page(1, [archive_record_at(oldest)] * 5)]
        station = bare_station(archive_interval_=300,
                               _now=lambda: newest.timestamp() + 15)
        station.port = ScriptedWrapper(dmpaft_reads(513, 4, pages))
        with caplog.at_level(logging.INFO):
            records = list(station.genDavisArchiveRecords(int(BASE_DT.timestamp())))
        assert [r['dateTime'] for r in records] == [int(newest.timestamp())]
        assert caplog.records == []

    @pytest.mark.parametrize('age, said', [
        (315, False),     # the first download after the record that is not there
        (450, False),     # between one interval and two
        (600, False),
        (601, True),
        (615, True),      # the next download: a record is missing
    ])
    def test_corrupt_memory_is_reported_once_records_are_missing(self, age, said, caplog):
        # The slot after the newest record stored holds an old stamp, so nothing comes.
        since_ts = int(BASE_DT.timestamp())
        old = BASE_DT - datetime.timedelta(days=3)
        station = bare_station(archive_interval_=300, _now=lambda: since_ts + age)
        station.port = ScriptedWrapper(dmpaft_reads(512, 0, [
            archive_page(0, [archive_record_at(old)] * 5)]))
        with caplog.at_level(logging.INFO):
            assert list(station.genDavisArchiveRecords(since_ts)) == []
        assert len([r for r in caplog.records if r.levelname == 'ERROR']) == (
            self.CORRUPT_LINES if said else 0)

    @pytest.mark.parametrize('gap, said', [
        (300, False),     # the record after the time asked for
        (600, False),
        (601, True),
        (3 * 3600, True),  # three hours of records the console no longer has
    ])
    def test_records_missing_after_the_time_asked_for_are_reported(self, gap, said, caplog):
        # The console sends the present, but its first record is long after the time asked for.
        newest = BASE_DT
        oldest = BASE_DT - datetime.timedelta(days=8, hours=21)
        pages = [archive_page(0, [archive_record_at(oldest)] * 4 + [archive_record_at(newest)]),
                 archive_page(1, [archive_record_at(oldest)] * 5)]
        station = bare_station(archive_interval_=300, _now=lambda: newest.timestamp() + 15)
        station.port = ScriptedWrapper(dmpaft_reads(513, 4, pages))
        with caplog.at_level(logging.INFO):
            records = list(station.genDavisArchiveRecords(int(newest.timestamp()) - gap))
        assert [r['dateTime'] for r in records] == [int(newest.timestamp())]
        assert len([r for r in caplog.records if r.levelname == 'ERROR']) == (
            self.CORRUPT_LINES if said else 0)

    def test_a_first_record_with_no_time_is_reported_when_all_records_are_asked_for(
            self, caplog, monkeypatch):
        # A slot whose date the clock cannot hold has no time, and with no time asked for
        # there is no present to have reached.
        unreadable = make_archive_b(date_stamp=0xFFFE, time_stamp=1400)
        real = vantagenext._archive_datetime
        monkeypatch.setattr(vantagenext, '_archive_datetime',
                            lambda d, t: None if d == 0xFFFE else real(d, t))
        station = bare_station(archive_interval_=300, _now=lambda: BASE_DT.timestamp())
        station.port = ScriptedWrapper(dmpaft_reads(512, 0, [archive_page(0, [unreadable] * 5)]))
        with caplog.at_level(logging.INFO):
            assert list(station.genDavisArchiveRecords(None)) == []
        assert len([r for r in caplog.records if r.levelname == 'ERROR']) == self.CORRUPT_LINES

    def test_the_present_is_measured_when_the_console_is_asked(self, caplog):
        # The download takes a long time: once the pages have come, the host's clock is an hour
        # on, but the console promised only what it held when asked, and the newest of that came.
        newest = BASE_DT
        old = BASE_DT - datetime.timedelta(days=3)
        pages = [archive_page(0, [archive_record_at(old)] * 4 + [archive_record_at(newest)]),
                 archive_page(1, [archive_record_at(old)] * 5)]
        port = ScriptedWrapper(dmpaft_reads(512, 4, pages))
        # The host's time follows the download: 15 s after the record while both pages are
        # still to be read, an hour after it from then on.
        station = bare_station(archive_interval_=300, port=port,
                               _now=lambda: newest.timestamp() + (
                                   15 if len(port.reads) >= len(pages) else 3600))
        with caplog.at_level(logging.INFO):
            assert len(list(station.genDavisArchiveRecords(int(newest.timestamp()) - 300))) == 1
        assert port.reads == []
        assert caplog.records == []

    def test_a_logger_just_cleared_is_not_called_corrupt(self, caplog):
        # An unused slot ends the download, however much was promised.
        station = bare_station(archive_interval_=300)
        station.port = ScriptedWrapper(dmpaft_reads(512, 0, [archive_page(0, [
            archive_record_at(BASE_DT)])]))
        with caplog.at_level(logging.INFO):
            assert len(list(station.genDavisArchiveRecords(int(BASE_DT.timestamp()) - 1))) == 1
        assert caplog.records == []

    def test_dst_jump_backwards_tolerated(self):
        # Up to max_dst_jump (2 hours) backwards is NOT a wrap: it's a DST
        # artifact, and the record is kept.
        back_dt = BASE_DT - datetime.timedelta(seconds=3600)
        page = archive_page(0, [archive_record_at(BASE_DT), archive_record_at(back_dt)])
        station = bare_station(archive_interval_=300)
        station.port = ScriptedWrapper(dmpaft_reads(1, 0, [page]))
        records = list(station.genDavisArchiveRecords(int(BASE_DT.timestamp()) - 1))
        assert len(records) == 2


class TestGenArchiveRecordsRetry:

    def test_error_then_success(self):
        page = archive_page(0, [archive_record_at(BASE_DT)])
        # First attempt: the DMPAFT command gets no ACK.  Second: success.
        reads = [WAKE, b'\x21'] + dmpaft_reads(1, 0, [page])
        station = bare_station(archive_interval_=300)
        station.port = ScriptedWrapper(reads)
        records = list(station.genArchiveRecords(int(BASE_DT.timestamp()) - 1))
        assert len(records) == 1

    def test_max_tries_exceeded(self):
        station = bare_station(archive_interval_=300, max_tries=2)
        station.port = ScriptedWrapper([WAKE, b'\x21', WAKE, b'\x21'])
        with pytest.raises(weewx.RetriesExceeded):
            list(station.genArchiveRecords(int(BASE_DT.timestamp())))


# ===============================================================================
#                            DMP full dump and logger summary
# ===============================================================================

def dmp_reads(pages):
    return [WAKE, ACK] + list(pages)


def full_dump_pages():
    """One page with two real records, then 511 all-unused pages."""
    real = archive_page(0, [
        archive_record_at(BASE_DT, outTemp=700, outHumidity=50, windSpeed=7),
        archive_record_at(BASE_DT + datetime.timedelta(minutes=5),
                          outTemp=710, outHumidity=55, windSpeed=9),
    ])
    return [real] + [archive_page(i, []) for i in range(1, 512)]


class TestGenArchiveDump:

    def test_dump_with_derived_values(self):
        station = bare_station(archive_interval_=300)
        station.port = ScriptedWrapper(dmp_reads(full_dump_pages()))
        records = list(station.genArchiveDump())
        assert len(records) == 2
        assert records[0]['outTemp'] == pytest.approx(70.0)
        # The dump bypasses the engine pipeline, so the driver adds the
        # software-derived types itself.
        for derived in ('dewpoint', 'heatindex', 'windchill'):
            assert derived in records[0]


class TestGenLoggerSummary:

    def test_summary(self):
        station = bare_station(archive_interval_=300)
        station.port = ScriptedWrapper(dmp_reads(full_dump_pages()))
        summary = list(station.genLoggerSummary())
        assert len(summary) == 512 * 5
        page, index, y, mo, d, h, mn, time_ts = summary[0]
        assert (page, index) == (0, 0)
        assert (y + 2000, mo, d, h, mn) == (2026, 7, 10, 14, 0)
        assert time_ts == int(BASE_DT.timestamp())
        # Unused slots decode to Nones.
        assert summary[2] == (0, 2, None, None, None, None, None, None)


# ===============================================================================
#                            Console time
# ===============================================================================

def gettime_response(dt):
    return with_crc(struct.pack('<bbbbbB', dt.second, dt.minute, dt.hour,
                                dt.day, dt.month, dt.year - 1900))


class TestGetTime:

    def test_get_time(self):
        # A console within a second of the host: one GETTIME, and the time
        # handed to weewx.engine is the whole second read plus the average
        # dropped fraction.
        device_dt = datetime.datetime.fromtimestamp(int(time.time()))
        station = bare_station()
        station.port = ScriptedWrapper([WAKE, ACK, gettime_response(device_dt)])
        assert station.getTime() == pytest.approx(device_dt.timestamp() + 0.5, abs=0.2)
        assert station.port.writes[1] == b'GETTIME\n'

    def test_get_time_adjusts_in_dst_window(self):
        # The console read back one hour fast inside a time change window:
        # getTime must hand weewx.engine the corrected time, or the engine
        # would "fix" the clock and shift an hour of data.
        now = datetime.datetime.now()
        device_dt = datetime.datetime.fromtimestamp(int(now.timestamp()) + 3600)
        station = bare_station()
        station.time_change_windows = {
            'test': [(now - datetime.timedelta(minutes=5),
                      now + datetime.timedelta(minutes=5), 3600)]}
        station.port = ScriptedWrapper([WAKE, ACK, gettime_response(device_dt)])
        assert int(station.getTime()) == int(now.timestamp())

    def test_max_retries(self):
        station = bare_station(max_tries=2)
        station.port = ScriptedWrapper([WAKE, ACK, weewx.WeeWxIOError('timeout'),
                                        WAKE, ACK, weewx.WeeWxIOError('timeout')])
        with pytest.raises(weewx.RetriesExceeded):
            station.getConsoleTime()


# 14:30 local on an ordinary day: clear of the jump window and of any DST change.
AFTERNOON = datetime.datetime(2026, 9, 15, 14, 30, 0).timestamp()
# Host clocks started at each twentieth of a second, so every case is tried at
# every phase of the console's tick.
PHASES = [i / 20.0 for i in range(20)]
# A console with a net creep, which is what gives a step a side of the band to
# make for: one that gains 0.2 s a day, and one that loses it.  (Half of it is
# look-ahead, so such a clock is 0.1 s further off center than its error.)
GAINING = {'day_start_jump': 0.2}
LOSING = {'day_start_jump': -0.2}


class TestKeepClock:
    """The driver against ClockConsole, which keeps time as the Envoys were
    measured to.  clock_drift_secs and day_start_jump default to 0 here, so
    the ideal error is 0 and "off center" is simply the error."""

    def test_reported_error_is_unbiased(self):
        # GETTIME drops the fraction; the error reported to weewx.engine must
        # not read low by it.
        reported = []
        for phase in PHASES:
            clock = FakeClock(AFTERNOON + phase)
            # A threshold this wide keeps every reading a single GETTIME.
            station = clock_station(clock, ClockConsole(clock, 0.30), clock_recenter_threshold=5.0)
            reported.append(station.getTime() - clock.now())
            assert station.port.gettimes == 1
        assert sum(reported) / len(reported) == pytest.approx(0.30, abs=0.03)

    def test_centered_clock_costs_one_gettime(self):
        clock = FakeClock(AFTERNOON)
        station = clock_station(clock, ClockConsole(clock, 0.30))
        station.getTime()
        assert station.port.gettimes == 1

    def test_far_side_step_is_exact_at_every_phase(self):
        # 1.45 s fast, on a console that gains, against a threshold of 1.2: two
        # whole seconds back, across the band.  The console keeps its tick, so the error
        # afterwards is 1.45 - 2 exactly -- unless the driver let the
        # console's second change between choosing the time and sending it.
        for phase in PHASES:
            clock = FakeClock(AFTERNOON + phase)
            console = ClockConsole(clock, 1.45)
            station = clock_station(clock, console, **GAINING)
            reported = station.getTime() - clock.now()
            assert len(console.sets) == 1, phase
            assert console.error == pytest.approx(-0.55, abs=1e-6), phase
            assert reported == pytest.approx(-0.55, abs=0.01), phase

    def test_the_options_decide_which_side(self):
        # 2.05 s fast.  A console that gains is sent right across the band,
        # three seconds back (to the center would be two).  One that LOSES is
        # already heading back across it: one second, to stay on this side
        # (to the center would again be two).
        for phase in PHASES:
            clock = FakeClock(AFTERNOON + phase)
            console = ClockConsole(clock, 2.05)
            clock_station(clock, console, **GAINING).getTime()
            assert console.error == pytest.approx(-0.95, abs=1e-6), phase
            clock = FakeClock(AFTERNOON + phase)
            console = ClockConsole(clock, 1.85)
            clock_station(clock, console, **LOSING).getTime()
            assert console.error == pytest.approx(0.85, abs=1e-6), phase

    def test_slow_clock_steps_forward(self):
        for phase in PHASES:
            clock = FakeClock(AFTERNOON + phase)
            console = ClockConsole(clock, -1.45)
            clock_station(clock, console, **LOSING).getTime()
            assert console.error == pytest.approx(0.55, abs=1e-6), phase

    def test_inside_threshold_is_left_alone(self):
        # Close enough to the threshold to be worth measuring, but inside it.
        # Measuring takes up to a second: the time reported must be the
        # console's time when getTime returns, not when it was called.
        measured = 0
        for phase in PHASES:
            clock = FakeClock(AFTERNOON + phase)
            console = ClockConsole(clock, 1.10)
            station = clock_station(clock, console)
            reported = station.getTime() - clock.now()
            assert console.sets == [], phase
            if console.gettimes > 1:
                measured += 1
                assert reported == pytest.approx(1.10, abs=0.01), phase
        # A few phases read low enough on the first GETTIME to need no more.
        assert measured >= 15

    def test_lost_ack_is_retried_without_a_second_step(self):
        # The console acted on the set but its ACK was lost, twice, on a line
        # slow enough that the retries run into the end of the second.
        for phase in PHASES:
            clock = FakeClock(AFTERNOON + phase)
            console = ClockConsole(clock, 1.45, io_secs=0.08, lose_set_acks=2)
            clock_station(clock, console, **GAINING).getTime()
            assert len(console.sets) == 3, phase
            assert console.error == pytest.approx(-0.55, abs=1e-6), phase

    def test_a_set_never_straddles_the_consoles_second(self, caplog):
        # Line speeds and lost ACKs chosen so that, somewhere in the sweep, a
        # retry comes due in the last moments of the console's second.  The
        # time sent must still be right when the console acts on it: the
        # error afterwards is exact, and the check after the set agrees.
        with caplog.at_level('WARNING'):
            for io_ms in range(40, 125, 5):
                for lost in (1, 2, 3):
                    for phase in PHASES:
                        clock = FakeClock(AFTERNOON + phase)
                        console = ClockConsole(clock, 1.45, io_secs=io_ms / 1000.0,
                                               lose_set_acks=lost)
                        clock_station(clock, console, **GAINING).getTime()
                        assert console.error == pytest.approx(-0.55, abs=1e-6), (io_ms, lost, phase)
        assert 'After the clock set' not in caplog.text

    def test_the_year_byte_is_unsigned(self):
        # 2028 - 1900 = 128, one more than a signed byte holds.  Read the
        # clock and set it, in 2028.
        clock = FakeClock(datetime.datetime(2028, 3, 1, 14, 30, 0, 250000).timestamp())
        console = ClockConsole(clock, 1.45)
        station = clock_station(clock, console, **GAINING)
        assert station.getTime() - clock.now() == pytest.approx(-0.55, abs=0.01)
        assert console.error == pytest.approx(-0.55, abs=1e-6)
        assert datetime.datetime.fromtimestamp(console.sets[0]).year == 2028

    def test_a_failed_read_back_does_not_undo_the_set(self, caplog):
        # The set was made; the console then goes quiet.  getTime still
        # reports, the step is still logged, and the clock is not set again
        # an hour later on the strength of a set that "failed".
        clock = FakeClock(AFTERNOON)
        console = ClockConsole(clock, 1.45, mute_after_set=True)
        station = clock_station(clock, console, max_tries=2, **GAINING)
        with caplog.at_level('INFO'):
            assert station.getTime() - clock.now() == pytest.approx(-0.55, abs=0.01)
        assert 'could not be read back' in caplog.text
        assert 'Clock stepped -2 s' in caplog.text
        console.mute_after_set = False
        console.error = 2.45
        clock.sleep(3600)
        station.getTime()
        assert len(console.sets) == 1

    def test_the_guard_is_armed_by_the_attempt(self):
        # A set that ran out of retries may well have been made -- here the
        # console acted on every try and only the ACKs were lost.
        clock = FakeClock(AFTERNOON)
        console = ClockConsole(clock, 1.45, lose_set_acks=2)
        station = clock_station(clock, console, max_tries=2)
        with pytest.raises(weewx.RetriesExceeded):
            station.getTime()
        tries = len(console.sets)
        console.error = 2.45
        clock.sleep(3600)
        station.getTime()
        assert len(console.sets) == tries

    def test_dst_correction_reaches_get_time(self):
        # Inside a time change window the console reads an hour out, and
        # every reading getTime takes must be corrected, on the clock getTime
        # itself runs on.
        clock = FakeClock(AFTERNOON)
        console = ClockConsole(clock, 3600.30)
        station = clock_station(clock, console)
        now = datetime.datetime.fromtimestamp(AFTERNOON)
        station.time_change_windows = {
            'test': [(now - datetime.timedelta(minutes=5),
                      now + datetime.timedelta(minutes=5), 3600)]}
        assert station.getTime() - clock.now() == pytest.approx(0.30, abs=0.5)
        assert console.sets == []

    def test_set_time_says_what_it_did(self):
        clock = FakeClock(AFTERNOON)
        station = clock_station(clock, ClockConsole(clock, 0.80))
        assert station.setTime() == 'Clock stepped -1 s: error +0.80 -> -0.20 s.'
        assert station.setTime().startswith('Not set: the clock is -0.20 s from the center')
        midnight = datetime.datetime(2026, 9, 15, 0, 0, 0).timestamp()
        clock = FakeClock(midnight + 180.25)
        station = clock_station(clock, ClockConsole(clock, 5.0), day_start_jump=3.6)
        assert station.setTime().startswith('Not set: in the 600 seconds after midnight')

    def test_a_link_that_fails_mid_reading_raises_in_fallback(self):
        # The steered check keeps the first poll's reading, coarse, when a
        # later poll fails; FALLBACK does not, since a coarse reading from a
        # link that has just died would be acted on: the holdoff armed and
        # SETTIME sent down it.  The error leaves getTime, nothing armed.
        clock = FakeClock(AFTERNOON)
        console = ClockConsole(clock, 2.0)
        station = clock_station(clock, console, max_tries=2)
        holdoff = station._next_unforced_set_ts
        console.fail_gettimes_from = console.gettimes + 2    # the entry poll and the first answer
        with pytest.raises(weewx.RetriesExceeded):
            station.getTime()
        assert console.sets == [] and station._next_unforced_set_ts == holdoff

    def test_set_retries_exceeded(self):
        # The set's RetriesExceeded leaves getTime, as any I/O error past the
        # retries does: StdTimeSynch catches it; StdArchive's one ask, before
        # the first LOOP batch, does not, and weewxd restarts rather than run
        # on a console whose clock it could not check.
        clock = FakeClock(AFTERNOON)
        console = ClockConsole(clock, 1.45, lose_set_acks=9)
        station = clock_station(clock, console, max_tries=2)
        with pytest.raises(weewx.RetriesExceeded):
            station.getTime()

    def test_coarse_reading_is_timid(self):
        # Writes as slow as a WeatherLinkIP's: no second boundary can be
        # pinned down, so the error is good to +-0.5 s.  At 1.60 s off, some
        # phases read as low as 1.1: inside the threshold for all the driver
        # knows.  It acts only on a reading that is beyond it for certain,
        # and then a step to the center never leaves the clock further out.
        acted = 0
        for phase in PHASES:
            clock = FakeClock(AFTERNOON + phase)
            console = ClockConsole(clock, 1.60, reply_secs=0.75)
            clock_station(clock, console).getTime()
            acted += len(console.sets)
            assert abs(console.error) <= 1.60 + 1e-6, (phase, console.error)
        assert 0 < acted < len(PHASES)

    def test_coarse_reading_inside_threshold_is_left_alone(self):
        for phase in PHASES:
            clock = FakeClock(AFTERNOON + phase)
            console = ClockConsole(clock, 1.15, reply_secs=0.75)
            clock_station(clock, console).getTime()
            assert console.sets == [], phase

    def test_coarse_step_goes_to_the_center(self):
        # A coarse reading is good to half a second and says nothing about
        # where in its second the console is, so the whole second the set
        # names is the wrong one now and then: from 2.40 the step of -2
        # lands at 0.4, or a whole second either side of it -- never
        # further out than it started.  (Through a WeatherLinkIP, as
        # measured: the answer lands about three quarters of a second after
        # the console stamps it.)
        landings = set()
        for phase in PHASES:
            clock = FakeClock(AFTERNOON + phase)
            console = ClockConsole(clock, 2.40, reply_secs=0.75)
            clock_station(clock, console).getTime()
            assert len(console.sets) == 1, phase
            assert abs(console.error - 0.4) <= 1.0 + 1e-6, (phase, console.error)
            assert abs(console.error) < 2.40, (phase, console.error)
            landings.add(round(console.error, 1))
        assert 0.4 in landings

    def test_unforced_sets_are_rate_limited(self):
        clock = FakeClock(AFTERNOON)
        console = ClockConsole(clock, 1.45)
        station = clock_station(clock, console)
        station.getTime()
        assert len(console.sets) == 1
        # An hour on the console is somehow far out again: no set, no polling.
        clock.sleep(3600)
        console.error = 2.45
        polls = console.gettimes
        station.getTime()
        assert len(console.sets) == 1
        assert console.gettimes == polls + 1
        # The engine's backstop is not held back...
        station.setTime()
        assert len(console.sets) == 2
        # ...and nor is the driver once the interval has passed.
        console.error = 2.45
        clock.sleep(VantageNext.CLOCK_MIN_SET_INTERVAL + 60)
        station.getTime()
        assert len(console.sets) == 3

    def test_the_hours_after_a_step_are_quiet(self, caplog):
        # A far-side step leaves the clock most of a threshold off center, on
        # purpose.  For the 20 hours in which it may not be set again, that
        # is not grounds for saying so every hour, still less for blaming
        # clock_drift_secs and day_start_jump.
        for phase in PHASES:
            clock = FakeClock(AFTERNOON + phase)
            console = ClockConsole(clock, -1.25)
            station = clock_station(clock, console, **LOSING)
            station.getTime()
            assert console.error == pytest.approx(0.75, abs=1e-6), phase
            caplog.clear()
            with caplog.at_level('INFO'):
                for unused_hour in range(3):
                    clock.sleep(3600)
                    polls = console.gettimes
                    station.getTime()
                    assert console.gettimes == polls + 1, phase
            assert caplog.text.count('Clock is about') == 3, phase
            # One GETTIME is whole seconds: the line says how far to trust it,
            # or two of them 50 ms apart reading a second apart look like a fault.
            assert caplog.text.count('one reading, good to +-0.5 s; threshold') == 3, phase
            assert 'leaving it alone' not in caplog.text, phase
            assert 'do not describe' not in caplog.text, phase

    def test_a_clock_far_out_again_after_a_set_is_reported(self, caplog):
        # Beyond the threshold for certain an hour after being set: that IS
        # worth saying: the console is not doing what its drift says.
        clock = FakeClock(AFTERNOON)
        console = ClockConsole(clock, 1.45)
        station = clock_station(clock, console)
        station.getTime()
        clock.sleep(3600)
        console.error = 2.45
        with caplog.at_level('INFO'):
            station.getTime()
        assert 'leaving it alone' in caplog.text
        assert 'one reading, good to +-0.5 s; threshold' in caplog.text
        assert 'not keeping to its drift' in caplog.text

    def test_a_measurement_holds_for_the_rest_of_the_day(self):
        # Just inside the threshold, and near enough to it that one reading
        # cannot tell: worth measuring once.  The distance does not move until
        # the midnight jump, so for the rest of the day each check is a single
        # GETTIME -- and after midnight the question is worth asking again.
        measured = set()
        for phase in PHASES:
            clock = FakeClock(AFTERNOON + phase)
            console = ClockConsole(clock, 1.15)
            station = clock_station(clock, console)
            station.getTime()
            if console.gettimes > 1:
                measured.add(phase)
            # On the hour exactly: each GETTIME moves the fake host clock a
            # few ms, and a phase must not creep across a second boundary.
            for hour in range(1, 10):                       # to 23:30
                clock.t = AFTERNOON + phase + hour * 3600
                polls = console.gettimes
                station.getTime()
                assert console.gettimes == polls + 1, phase
            clock.t = AFTERNOON + phase + 10 * 3600         # 00:30 tomorrow
            polls = console.gettimes
            station.getTime()
            assert (console.gettimes > polls + 1) == (phase in measured), phase
            assert console.sets == [], phase
        assert len(measured) >= 15

    @pytest.mark.parametrize('day', [(2026, 11, 1), (2027, 3, 14)])
    def test_the_hold_ends_at_the_next_midnight_on_a_dst_day(self, day):
        # A 25-hour day and a 23-hour one: "tomorrow" is the next midnight,
        # not 24 hours on.
        measured = 0
        for phase in PHASES:
            clock = FakeClock(datetime.datetime(*day, 14, 30).timestamp() + phase)
            console = ClockConsole(clock, 1.15)
            station = clock_station(clock, console)
            station.getTime()
            if console.gettimes == 1:
                continue
            measured += 1
            clock.t = datetime.datetime(*day, 23, 30).timestamp() + phase
            polls = console.gettimes
            station.getTime()
            assert console.gettimes == polls + 1, phase
            tomorrow = datetime.date(*day) + datetime.timedelta(days=1)
            clock.t = datetime.datetime.combine(tomorrow, datetime.time(0, 30)).timestamp() + phase
            polls = console.gettimes
            station.getTime()
            assert console.gettimes > polls + 1, phase
        assert measured >= 15

    def test_the_evening_after_a_step_is_quiet(self):
        # A step at 00:15 lands the clock on the far side of the band, where
        # one reading often looks beyond the 0.7 that calls for a
        # measurement.  The step was measured: nothing more is to be learned
        # before midnight, so the evening after the 20-hour hold ends is as
        # quiet as the day before it.
        start = datetime.datetime(2026, 9, 15, 0, 15).timestamp()
        remeasured = 0
        for phase in PHASES:
            clock = FakeClock(start + phase)
            # A console that really does gain 0.2 s at midnight: FALLBACK
            # learns from its readings, so they must agree with GAINING.
            # (Not a quarter-second, so no pair holds it: an invalid one, and
            # the console makes the jump it was built with.)
            console = SteeredConsole(clock, 1.20, 0.0, GAINING['day_start_jump'],
                                     pair=(0xF0, 0x00))
            station = clock_station(clock, console, **GAINING)
            station.getTime()
            assert console.error == pytest.approx(-0.80, abs=1e-6), phase
            for hour in range(1, 24):                       # to 23:15
                clock.t = start + phase + hour * 3600
                polls = console.gettimes
                station.getTime()
                assert console.gettimes == polls + 1, phase
            clock.t = start + phase + 24 * 3600             # 00:15 tomorrow
            polls = console.gettimes
            station.getTime()
            remeasured += console.gettimes > polls + 1
            assert len(console.sets) == 1, phase
        # Where one reading looks beyond 0.7, tomorrow measures again.
        assert remeasured >= 5

    @pytest.mark.parametrize('failure', ['retries exceeded', 'read back wrong'])
    def test_a_step_that_failed_is_measured_again_before_midnight(self, failure):
        # A step at 00:15 that did not happen, or did not land where it was
        # sent: where the clock stands is not known, so the evening after the
        # 20-hour hold ends measures it again rather than waiting for
        # tomorrow -- even where one reading would call it within reach.
        start = datetime.datetime(2026, 9, 15, 0, 15).timestamp()
        for phase in PHASES:
            clock = FakeClock(start + phase)
            if failure == 'retries exceeded':
                console = ClockConsole(clock, 1.45, ignore_sets=True, lose_set_acks=9)
                station = clock_station(clock, console, max_tries=2, **GAINING)
                with pytest.raises(weewx.RetriesExceeded):
                    station.getTime()
            else:
                console = ClockConsole(clock, 1.45, ignore_sets=True)
                station = clock_station(clock, console, **GAINING)
                station.getTime()
            assert console.error == 1.45, phase
            console.ignore_sets = False
            console.lose_set_acks = 0
            clock.t = start + phase + 20 * 3600 + 900           # 20:30
            station.getTime()
            assert console.error == pytest.approx(-0.55, abs=1e-6), phase

    def test_a_clock_beyond_its_threshold_for_certain_is_measured_anyway(self):
        # Measured inside its threshold, then an hour later out by more than
        # one reading can explain: the console is not doing what its options
        # say, and it is stepped now rather than tomorrow.
        for phase in PHASES:
            clock = FakeClock(AFTERNOON + phase)
            console = ClockConsole(clock, 1.15)
            station = clock_station(clock, console)
            station.getTime()
            clock.sleep(3600)
            console.error = 2.45
            station.getTime()
            assert len(console.sets) == 1, phase
            assert abs(console.error) <= 0.5, phase

    def test_set_time_centers(self):
        # Forced: to the center, however little it is off.
        for phase in PHASES:
            clock = FakeClock(AFTERNOON + phase)
            console = ClockConsole(clock, 0.80)
            clock_station(clock, console).setTime()
            assert console.error == pytest.approx(-0.20, abs=1e-6), phase

    def test_set_time_leaves_a_centered_clock_alone(self):
        clock = FakeClock(AFTERNOON)
        console = ClockConsole(clock, 0.30)
        clock_station(clock, console).setTime()
        assert console.sets == []

    def test_centers_on_the_sawtooth(self):
        # Drift -3.6 s/day, jump +3.6: at 14:30 the ideal error is
        # 1.8 - 3.6 * 14.5/24 = -0.375.  A clock showing +1.2 is 1.575 off
        # center: two seconds back.
        for phase in PHASES:
            clock = FakeClock(AFTERNOON + phase)
            console = ClockConsole(clock, 1.20)
            station = clock_station(clock, console, clock_drift_secs=-3.6, day_start_jump=3.6)
            station.getTime()
            assert console.error == pytest.approx(-0.80, abs=1e-6), phase

    def test_nothing_is_decided_while_the_jump_may_be_in_progress(self):
        midnight = datetime.datetime(2026, 9, 15, 0, 0, 0).timestamp()
        clock = FakeClock(midnight + 180.25)
        console = ClockConsole(clock, 5.0)
        station = clock_station(clock, console, clock_drift_secs=-3.6, day_start_jump=3.6)
        station.getTime()
        station.setTime()
        assert console.sets == []
        clock.sleep(VantageNext.CLOCK_JUMP_WINDOW)
        station.getTime()
        assert len(console.sets) == 1

    def test_noop_in_dst_window(self):
        clock = FakeClock(AFTERNOON)
        console = ClockConsole(clock, 5.0)
        station = clock_station(clock, console)
        now = datetime.datetime.fromtimestamp(AFTERNOON)
        station.time_change_windows = {
            'test': [(now - datetime.timedelta(minutes=5),
                      now + datetime.timedelta(minutes=5), 3600)]}
        station.getTime()
        station.setTime()
        assert console.sets == []

    def test_a_set_that_did_not_take_is_reported(self, caplog):
        clock = FakeClock(AFTERNOON)
        console = ClockConsole(clock, 1.45, ignore_sets=True)
        with caplog.at_level('WARNING'):
            clock_station(clock, console).getTime()
        assert 'After the clock set the console reads' in caplog.text


# ===============================================================================
#                            EEPROM reads
# ===============================================================================

class TestGetEEPROMValue:

    def test_read_value(self):
        station = bare_station()
        station.port = ScriptedWrapper(eeprom_reads(struct.pack('<h', -123)))
        assert station._getEEPROM_value(0x4D, '<h') == (-123,)
        assert station.port.writes[0] == b'EEBRD 4D 2\n'

    def test_retry_wakes_console(self):
        # The first try skips the wakeup (the console is likely awake); a
        # failure inserts one before the retry.
        station = bare_station()
        station.port = ScriptedWrapper([b'\x21', WAKE] + eeprom_reads(b'\x2a'))
        assert station._getEEPROM_value(0x2C) == (42,)

    def test_retries_exceeded(self):
        station = bare_station(max_tries=2)
        station.port = ScriptedWrapper([b'\x21', WAKE, b'\x21'])
        with pytest.raises(weewx.RetriesExceeded):
            station._getEEPROM_value(0x2C)


class TestSetupViaProtocol:

    def test_full_setup(self):
        station = bare_station()
        station.port = ScriptedWrapper(setup_reads(unit_bits=0, setup_bits=0x10))
        station._setup()
        # WeeWX's startup never asks where the wind cup is kept ...
        assert b'VER\n' not in station.port.writes
        assert b'EEBRD C3 1\n' not in station.port.writes
        assert station.rain_bucket_type == 1
        # ... and leaves it to be found when weectl first asks.
        station.port.reads += ver_reads(b'Oct 29 2019') + eeprom_reads(b'\x03')
        assert station.wind_cup_size == 'other'
        assert station.port.writes[-2:] == [b'VER\n', b'EEBRD C3 1\n']
        assert station.archive_interval == 300
        assert station.altitude == 11

    def test_determines_hardware_when_unknown(self):
        station = bare_station(hardware_type=None)
        # After the wakeup: the WRD command ACK, the hardware byte, then the
        # five EEPROM reads.
        station.port = ScriptedWrapper([WAKE, ACK, b'\x10'] + setup_reads()[1:])
        station._setup()
        assert station.hardware_type == 16
        assert station.port.writes[1] == b'WRD\x12\x4d\n'

    def test_guesses_iss_id_from_wind_transmitter(self):
        station = bare_station(iss_id=None)
        transmitter_data = bytearray(16)
        transmitter_data[4] = 4  # channel 3, type 4 = wind
        reads = setup_reads() + eeprom_reads(b'\x04', b'\x00', bytes(transmitter_data))
        station.port = ScriptedWrapper(reads)
        station._setup()
        assert station.iss_id == 3


class TestDetermineHardware:

    def test_retry_then_success(self):
        station = bare_station(hardware_type=None)
        station.port = ScriptedWrapper([b'\x21', ACK, b'\x11'])
        assert station._determine_hardware() == 17

    def test_failure_raises(self):
        station = bare_station(hardware_type=None, max_tries=2)
        station.port = ScriptedWrapper([b'\x21', b'\x21'])
        with pytest.raises(weewx.WeeWxIOError):
            station._determine_hardware()


# ===============================================================================
#                            EEPROM writes (console setters)
# ===============================================================================

def ver_reads(date):
    """Script a VER exchange answered with the firmware `date`."""
    return [WAKE, b'\n\rOK\n\r' + date + b'\n\r']


def nver_reads(version):
    """Script an NVER exchange answered with the firmware `version`."""
    return [WAKE, b'\n\rOK\n\r' + version + b'\n\r']


# A console that does not answer a command, three tries running.
NO_ANSWER = [WAKE, b''] * 3


class TestWindCupLocation:
    """Where the wind cup type is read and written follows the rule in the
    driver's comment: a Vue 0xC3, an original Vantage Pro 0x2B, else the
    firmware's date, and its version for a date in 2011 or 2012."""

    @pytest.mark.parametrize('date', [b'Oct 29 2019', b'Jan 22 2018', b'Jan  1 2013'])
    def test_newer_firmware_reads_0xc3(self, date):
        station = bare_station()
        station.port = ScriptedWrapper(ver_reads(date) + eeprom_reads(b'\x03'))
        assert station.wind_cup_type == 3
        assert station.port.writes[1] == b'VER\n'
        assert b'EEBRD C3 1\n' in station.port.writes
        assert b'NVER\n' not in station.port.writes

    @pytest.mark.parametrize('date, bits, expected', [
        (b'Feb 18 2010', 0x0A, 2),   # 1.90 by one source; bit 3 set: large
        (b'Jan 13 2009', 0x12, 1),   # 1.90 by the other; bit 3 clear: small
        (b'May  5 2005', 0x08, 2),   # Davis pads the day with a space
    ])
    def test_older_firmware_reads_0x2b_bit_3(self, date, bits, expected):
        station = bare_station()
        station.port = ScriptedWrapper(ver_reads(date) + eeprom_reads(bytes([bits])))
        assert station.wind_cup_type == expected
        assert b'EEBRD 2B 1\n' in station.port.writes
        assert b'EEBRD C3 1\n' not in station.port.writes

    @pytest.mark.parametrize('date, asks_version', [
        (b'Dec 31 2010', False),
        (b'Jan  1 2011', True),
        (b'Dec 31 2012', True),
        (b'Jan  1 2013', False),
    ])
    def test_the_version_is_asked_only_for_2011_and_2012(self, date, asks_version):
        station = bare_station()
        reads = (ver_reads(date) + (nver_reads(b'3.00') if asks_version else [])
                 + eeprom_reads(b'\x0B'))
        station.port = ScriptedWrapper(reads)
        station.wind_cup_type
        assert (b'NVER\n' in station.port.writes) == asks_version

    @pytest.mark.parametrize('version, at', [(b'3.00', b'C3'), (b'3.12', b'C3'),
                                             (b'1.90', b'2B'), (b'1.95', b'2B')])
    def test_firmware_from_2011_or_2012_goes_by_its_version(self, version, at):
        station = bare_station()
        station.port = ScriptedWrapper(ver_reads(b'Jul 10 2012') + nver_reads(version)
                                       + eeprom_reads(b'\x0B'))
        station.wind_cup_type
        assert b'EEBRD ' + at + b' 1\n' in station.port.writes

    @pytest.mark.parametrize('nver, error', [
        (NO_ANSWER, weewx.RetriesExceeded),
        (nver_reads(b'n/a'), weewx.WeeWxIOError),
    ])
    def test_firmware_from_2011_or_2012_without_a_version_is_not_guessed(self, nver, error):
        station = bare_station()
        station.port = ScriptedWrapper(ver_reads(b'Mar  3 2011') + nver)
        with pytest.raises(error):
            station.setWindCupType(2)
        assert not any(w.startswith(b'EEB') for w in station.port.writes)
        assert station._wind_cup_at is None

    def test_an_original_vantage_pro_reads_0x2b_without_asking(self):
        station = bare_station(model_type=1)
        station.port = ScriptedWrapper(eeprom_reads(b'\x08'))
        assert station.wind_cup_size == 'large'
        assert b'VER\n' not in station.port.writes
        assert b'EEBRD 2B 1\n' in station.port.writes

    def test_a_failed_exchange_is_tried_again_not_taken_for_old_firmware(self):
        # One bad exchange on a 3.88 console: the retry answers, and 0xC3 it is.
        station = bare_station()
        station.port = ScriptedWrapper([WAKE, b''] + ver_reads(b'Oct 29 2019')
                                       + eeprom_reads(b'\x03'))
        assert station.wind_cup_type == 3
        assert b'EEBRD C3 1\n' in station.port.writes

    def test_a_console_not_answering_is_not_guessed(self):
        station = bare_station()
        station.port = ScriptedWrapper(NO_ANSWER)
        with pytest.raises(weewx.RetriesExceeded):
            station.setWindCupType(2)
        assert not any(w.startswith(b'EEB') for w in station.port.writes)
        assert station._wind_cup_at is None   # asked again next time

    def test_a_date_that_is_no_date_is_not_guessed(self):
        station = bare_station()
        station.port = ScriptedWrapper(ver_reads(b'Smarch 1 2020'))
        with pytest.raises(weewx.WeeWxIOError, match='not a date'):
            station.setWindCupType(2)
        assert not any(w.startswith(b'EEB') for w in station.port.writes)
        assert station._wind_cup_at is None

    def test_the_date_is_read_in_any_locale(self):
        # Davis writes English month names; strptime's %b would follow the
        # locale weectl runs in, and a German one has no 'Oct' or 'May'.
        saved = locale.setlocale(locale.LC_TIME)
        try:
            locale.setlocale(locale.LC_TIME, 'de_DE.utf8')
        except locale.Error:
            pytest.skip('no German locale installed')
        try:
            assert vantagenext.firmware_date(b'Oct 29 2019') == datetime.date(2019, 10, 29)
            assert vantagenext.firmware_date(b'May  5 2005') == datetime.date(2005, 5, 5)
        finally:
            locale.setlocale(locale.LC_TIME, saved)

    def test_vue_reads_0xc3_without_asking(self):
        station = bare_station(hardware_type=17)
        station.port = ScriptedWrapper(eeprom_reads(b'\x02'))
        assert station.wind_cup_size == 'large'
        assert b'VER\n' not in station.port.writes

    def test_the_firmware_is_asked_once(self):
        station = bare_station()
        station.port = ScriptedWrapper(ver_reads(b'Jan 22 2018') + eeprom_reads(b'\x03', b'\x03'))
        assert station.wind_cup_type == 3
        assert station.wind_cup_size == 'other'
        assert station.port.writes.count(b'VER\n') == 1

    @pytest.mark.parametrize('code, old_bits, new_bits', [
        (2, 0x12, 0x1A),   # large: bit 3 set, the rest kept
        (1, 0x1A, 0x12),   # small: bit 3 cleared, the rest kept
    ])
    def test_older_firmware_writes_0x2b_bit_3(self, code, old_bits, new_bits):
        station = bare_station()
        reads = (ver_reads(b'Feb 18 2010') + eeprom_reads(bytes([old_bits])) + [ACK, ACK, ACK]
                 + setup_reads(setup_bits=new_bits) + eeprom_reads(bytes([new_bits])))
        station.port = ScriptedWrapper(reads)
        station.setWindCupType(code)
        assert b'EEBWR 2B 01\n' in station.port.writes
        assert with_crc(bytes([new_bits])) in station.port.writes
        assert b'NEWSETUP\n' in station.port.writes
        assert not any(w.startswith(b'EEBWR C3') for w in station.port.writes)

    @pytest.mark.parametrize('date, kept, message', [
        (b'Oct 29 2019', b'\x03', 'read back as 3 after writing 2'),   # 0xC3 still other
        (b'Feb 18 2010', b'\x12', 'read back as 1 after writing 2'),   # 0x2B bit 3 still small
    ])
    def test_a_write_the_console_did_not_keep_is_an_error(self, date, kept, message):
        station = bare_station()
        reads = (ver_reads(date) + eeprom_reads(kept) + [ACK, ACK, ACK]
                 + setup_reads(setup_bits=0x12) + eeprom_reads(kept))
        station.port = ScriptedWrapper(reads)
        with pytest.raises(weewx.WeeWxIOError, match=message):
            station.setWindCupType(2)

    def test_older_firmware_refuses_other(self):
        station = bare_station()
        station.port = ScriptedWrapper(ver_reads(b'May  5 2005'))
        with pytest.raises(weewx.ViolatedPrecondition, match="no 'other' wind cup"):
            station.setWindCupType(3)
        assert not any(w.startswith(b'EEBWR') for w in station.port.writes)

    def test_weectl_says_why_other_is_refused(self, capsys):
        station = bare_station()
        station.port = ScriptedWrapper(ver_reads(b'Feb 18 2010'))
        VantageNextConfigurator.set_wind_cup(station, 3, True)
        captured = capsys.readouterr()
        assert 'Unable to set new wind cup type.' in captured.out
        assert "no 'other' wind cup type" in captured.err
        assert not any(w.startswith(b'EEBWR') for w in station.port.writes)

    @pytest.mark.parametrize('reads, reason', [
        (NO_ANSWER, 'Max retries'),
        (ver_reads(b'Smarch 1 2020'), 'not a date'),
    ])
    def test_weectl_says_why_when_the_firmware_cannot_be_read(self, capsys, reads, reason):
        station = bare_station()
        station.port = ScriptedWrapper(reads)
        with pytest.raises(SystemExit) as exited:
            VantageNextConfigurator.set_wind_cup(station, 2, True)
        assert exited.value.code == 1
        captured = capsys.readouterr()
        assert 'Unable to set new wind cup type.' in captured.out
        assert reason in captured.err
        assert not any(w.startswith(b'EEB') for w in station.port.writes)

    def test_weectl_says_when_a_write_was_not_kept(self, capsys):
        station = bare_station()
        reads = (ver_reads(b'Oct 29 2019') + eeprom_reads(b'\x03') + eeprom_reads(b'\x03')
                 + [ACK, ACK, ACK] + setup_reads(setup_bits=0x12) + eeprom_reads(b'\x03'))
        station.port = ScriptedWrapper(reads)
        # A failure: exit status 1, and no later setter is run.
        with pytest.raises(SystemExit) as exited:
            VantageNextConfigurator.set_wind_cup(station, 2, True)
        assert exited.value.code == 1
        captured = capsys.readouterr()
        assert 'read back as 3 after writing 2' in captured.err
        assert "weectl device --info" in captured.err
        assert 'Wind cup type set to' not in captured.out

    @pytest.mark.parametrize('replies', [
        NO_ANSWER * 3,                       # VER, NVER, then VER for the wind cup
        [WAKE, b'\n\rOK\n\r'] * 3,           # each answered with a bare OK
    ], ids=['no-answer', 'bare-ok'])
    def test_info_carries_on_when_the_firmware_does_not_answer(self, monkeypatch, replies):
        # --info prints <Unavailable> for what the console will not say, and
        # the wind cup is one of those now that it asks the firmware.
        station = bare_station(archive_interval_=300, altitude=11,
                               altitude_vt=weewx.units.ValueTuple(11, 'foot', 'group_altitude'),
                               altitude_unit='foot', rain_bucket_size='0.01 inches',
                               rain_year_start=10, barometer_unit='inHg',
                               temperature_unit='degree_F', rain_unit='inch',
                               wind_unit='mile_per_hour')
        station.port = ScriptedWrapper(replies)

        def unavailable(*args):
            # Any I/O error, not only retries running out: an answer cut
            # short raises a plain WeeWxIOError.
            raise weewx.WeeWxIOError('no answer')
        for name in ('getStnInfo', 'getDayJump', 'getStnTransmitters', 'getRX', 'getBarData'):
            monkeypatch.setattr(station, name, unavailable)
        monkeypatch.setattr(station, 'getConsoleTime', lambda: 'now')
        monkeypatch.setattr(station, 'getStnCalibration', lambda: dict.fromkeys(
            ('wind', 'inTemp', 'inHumid', 'outTemp', 'outHumid'), 0))
        out = io.StringIO()
        VantageNextConfigurator.show_info(station, dest=out)
        assert re.search(r'Wind cup type: +<Unavailable>', out.getvalue())
        assert 'OFFSETS:' in out.getvalue()   # and the report went on

    def test_info_shows_humidity_offsets_as_percentages_and_only_the_report(self, monkeypatch,
                                                                            capsys):
        station = bare_station(archive_interval_=300, altitude=11,
                               altitude_vt=weewx.units.ValueTuple(11, 'foot', 'group_altitude'),
                               altitude_unit='foot', rain_bucket_size='0.01 inches',
                               rain_year_start=10, barometer_unit='inHg',
                               temperature_unit='degree_F', rain_unit='inch',
                               wind_unit='mile_per_hour')
        station.port = ScriptedWrapper(NO_ANSWER * 3)

        def unavailable(*args):
            raise weewx.WeeWxIOError('no answer')
        for name in ('getStnInfo', 'getDayJump', 'getRX', 'getBarData', 'getConsoleTime'):
            monkeypatch.setattr(station, name, unavailable)
        transmitters = [dict(transmitter_type='none', retransmit='N', repeater=None,
                             listen='inactive') for unused in range(8)]
        transmitters[2] = dict(transmitter_type='temp_hum', retransmit='N', repeater=None,
                               listen='active', temp=1, hum=1)
        monkeypatch.setattr(station, 'getStnTransmitters', lambda: transmitters)
        monkeypatch.setattr(station, 'getStnCalibration', lambda: dict(
            wind=0, inTemp=0.0, inHumid=1, outTemp=0.0, outHumid=-3, extraTemp1=-0.5,
            extraHumid1=-2))
        out = io.StringIO()
        VantageNextConfigurator.show_info(station, dest=out)
        assert ('      Inside Humidity:              +1 %\n'
                '      Outside Temperature:          +0.0 F\n'
                '      Outside Humidity:             -3 %\n'
                '      Extra Temperature 1:          -0.5 F\n'
                '      Extra Humidity 1:             -2 %\n') in out.getvalue()
        # The report is all that is printed, and all of it goes where it was
        # sent: no line of progress on the standard output.
        assert out.getvalue().startswith('Davis Vantage EEPROM settings:\n')
        assert capsys.readouterr().out == ''

    def test_info_shows_a_transmitter_of_no_known_type(self, monkeypatch):
        # As getStnTransmitters names a type the console's table gives as 13:
        # the row is printed, and the report goes on past it.
        station = bare_station(archive_interval_=300, altitude=11,
                               altitude_vt=weewx.units.ValueTuple(11, 'foot', 'group_altitude'),
                               altitude_unit='foot', rain_bucket_size='0.01 inches',
                               rain_year_start=10, barometer_unit='inHg',
                               temperature_unit='degree_F', rain_unit='inch',
                               wind_unit='mile_per_hour')
        station.port = ScriptedWrapper(NO_ANSWER * 3)

        def unavailable(*args):
            raise weewx.WeeWxIOError('no answer')
        for name in ('getStnInfo', 'getDayJump', 'getRX', 'getBarData', 'getConsoleTime'):
            monkeypatch.setattr(station, name, unavailable)
        transmitters = [dict(transmitter_type='none', retransmit='N', repeater=None,
                             listen='inactive') for unused in range(8)]
        transmitters[1] = dict(transmitter_type='iss', retransmit='N', repeater=None,
                               listen='active')
        transmitters[5] = dict(transmitter_type='unknown 13', retransmit='N', repeater=None,
                               listen='active')
        monkeypatch.setattr(station, 'getStnTransmitters', lambda: transmitters)
        monkeypatch.setattr(station, 'getStnCalibration', lambda: dict.fromkeys(
            ('wind', 'inTemp', 'inHumid', 'outTemp', 'outHumid'), 0))
        out = io.StringIO()
        VantageNextConfigurator.show_info(station, dest=out)
        assert re.search(r'(?m)^ +6 +active +N +NONE +unknown 13 *$', out.getvalue())
        assert re.search(r'(?m)^ +2 +active +N +NONE +iss *$', out.getvalue())
        assert 'OFFSETS:' in out.getvalue()

    @pytest.mark.parametrize('error, raised', [
        (weewx.WeeWxIOError('no answer'), False), (KeyboardInterrupt(), True),
        (TypeError('not five figures'), True)])
    def test_info_leaves_out_the_reception_only_when_the_console_does_not_answer(
            self, monkeypatch, error, raised):
        # An I/O error leaves the section out and the report goes on.  Nothing
        # else is caught: an interrupt stops the report, and a fault shows.
        station = bare_station(archive_interval_=300, altitude=11,
                               altitude_vt=weewx.units.ValueTuple(11, 'foot', 'group_altitude'),
                               altitude_unit='foot', rain_bucket_size='0.01 inches',
                               rain_year_start=10, barometer_unit='inHg',
                               temperature_unit='degree_F', rain_unit='inch',
                               wind_unit='mile_per_hour')
        station.port = ScriptedWrapper(NO_ANSWER * 3)

        def unavailable(*args):
            raise weewx.WeeWxIOError('no answer')

        def reception():
            raise error
        for name in ('getStnInfo', 'getDayJump', 'getStnTransmitters', 'getBarData',
                     'getConsoleTime', 'getStnCalibration'):
            monkeypatch.setattr(station, name, unavailable)
        monkeypatch.setattr(station, 'getRX', reception)
        out = io.StringIO()
        if raised:
            with pytest.raises(type(error)):
                VantageNextConfigurator.show_info(station, dest=out)
        else:
            VantageNextConfigurator.show_info(station, dest=out)
            assert 'RECEPTION STATS' not in out.getvalue()
            assert 'OFFSETS:' in out.getvalue()

    @pytest.mark.parametrize('uses, code, zone_row, offset_row', [
        ('ZONE_CODE', 4, '4 (GMT-08:00) Pacific Time, Tijuana', 'N/A'),
        ('ZONE_CODE', 0, '0 (GMT-12:00) Eniwetok, Kwajalein', 'N/A'),
        ('ZONE_CODE', 18, '18 (GMT) Greenwich Mean Time, Dublin, Edinburgh, Lisbon, London',
         'N/A'),
        ('ZONE_CODE', 46, '46 (GMT+12:00) Wellington, Auckland', 'N/A'),
        ('ZONE_CODE', 47, '47', 'N/A'),            # not in the console's table
        ('ZONE_CODE', 255, '255', 'N/A'),
        ('GMT_OFFSET', 4, 'N/A', '-8.0 hours'),    # the code is not in use
    ])
    def test_info_names_the_time_zone_beside_its_code(self, monkeypatch, uses, code, zone_row,
                                                      offset_row):
        station = bare_station(archive_interval_=300, altitude=11,
                               altitude_vt=weewx.units.ValueTuple(11, 'foot', 'group_altitude'),
                               altitude_unit='foot', rain_bucket_size='0.01 inches',
                               rain_year_start=10, barometer_unit='inHg',
                               temperature_unit='degree_F', rain_unit='inch',
                               wind_unit='mile_per_hour')
        station.port = ScriptedWrapper(NO_ANSWER * 3)

        def unavailable(*args):
            raise weewx.WeeWxIOError('no answer')
        for name in ('getDayJump', 'getStnTransmitters', 'getRX', 'getBarData',
                     'getConsoleTime', 'getStnCalibration'):
            monkeypatch.setattr(station, name, unavailable)
        monkeypatch.setattr(station, 'getStnInfo', lambda: (
            37.4, -122.1, 'AUTO', 'N/A', uses, code, -8.0, 'LAST'))
        out = io.StringIO()
        VantageNextConfigurator.show_info(station, dest=out)
        assert ('      Time zone code:               %s\n'
                '      GMT offset:                   %s\n' % (zone_row, offset_row)
                ) in out.getvalue()

    def test_the_time_zone_table_is_the_consoles(self):
        # 47 presets, in the console's order: west to east, each named with
        # its offset as the console's setup screen shows it.
        zones = vantagenext.TIME_ZONES
        assert len(zones) == 47
        offsets = []
        for name in zones:
            found = re.fullmatch(r'\(GMT(?:([+-])(\d\d):(\d\d))?\) \S.*', name)
            assert found, name
            sign, hours, minutes = found.groups()
            offsets.append(0 if sign is None
                           else (1 if sign == '+' else -1) * (int(hours) * 60 + int(minutes)))
        assert offsets == sorted(offsets)
        assert offsets[0] == -720 and offsets[-1] == 720 and offsets[13] == -210
        # Zones that share an offset are told apart only by their names:
        # each begins as the console's does, so two swapped fail here.
        begins = {6: 'Central Time', 7: 'Mexico City', 8: 'Central America',
                  9: 'Bogota', 10: 'Eastern Time', 11: 'Atlantic Time', 12: 'Caracas',
                  14: 'Brasilia', 15: 'Buenos Aires', 18: 'Greenwich Mean Time',
                  19: 'Monrovia', 20: 'Berlin', 21: 'Paris', 22: 'Prague', 23: 'Athens',
                  24: 'Cairo', 25: 'Eastern Europe', 26: 'Harare', 27: 'Israel',
                  28: 'Baghdad', 29: 'Moscow', 37: 'Beijing', 38: 'Hong Kong',
                  40: 'Adelaide', 41: 'Darwin', 42: 'Brisbane', 43: 'Hobart', 45: 'Fiji',
                  46: 'Wellington'}
        shared = {code for code in range(47)
                  if offsets.count(offsets[code]) > 1}
        assert shared == set(begins)
        for code, name in begins.items():
            assert zones[code].split(') ', 1)[1].startswith(name), code

    def test_set_tz_code_names_the_zone_it_set(self, monkeypatch, capsys):
        station = bare_station()
        station.port = ScriptedWrapper([ACK, ACK, ACK, ACK])
        monkeypatch.setattr(station, 'getStnInfo', lambda: (
            37.4, -122.1, 'AUTO', 'N/A', 'ZONE_CODE', 10, -5.0, 'LAST'))
        VantageNextConfigurator.set_tz_code(station, 10)
        assert capsys.readouterr().out.endswith(
            'Set time zone code to 10 (GMT-05:00) Eastern Time\n')

    @pytest.mark.parametrize('coarse, said', [(False, False), (True, True)])
    def test_info_says_when_the_clock_is_steered_from_whole_second_readings(self, monkeypatch,
                                                                            tmp_path, coarse, said):
        station = bare_station(archive_interval_=300, altitude=11,
                               altitude_vt=weewx.units.ValueTuple(11, 'foot', 'group_altitude'),
                               altitude_unit='foot', rain_bucket_size='0.01 inches',
                               rain_year_start=10, barometer_unit='inHg',
                               temperature_unit='degree_F', rain_unit='inch',
                               wind_unit='mile_per_hour')
        station.port = ScriptedWrapper(NO_ANSWER * 3)

        def unavailable(*args):
            raise weewx.WeeWxIOError('no answer')
        for name in ('getStnInfo', 'getStnTransmitters', 'getRX', 'getBarData', 'getConsoleTime',
                     'getStnCalibration'):
            monkeypatch.setattr(station, name, unavailable)
        monkeypatch.setattr(station, 'getDayJump', lambda: 2.25)
        state = vantagenext.ClockState(2.25, 1791000000.0, vantagenext.ClockState.STEERING)
        state.drift, state.coarse = -2.41, coarse
        path = str(tmp_path / 'clock.json')
        state.save(path)
        out = io.StringIO()
        VantageNextConfigurator.show_info(station, dest=out, clock_path=path)
        assert re.search(r"Driver's clock state: +STEERING", out.getvalue())
        assert ('from whole-second readings (ethernet)' in out.getvalue()) == said

    @pytest.mark.parametrize('calibration', ['raises', 'inconsistent'])
    def test_info_carries_on_without_the_time_or_the_calibration(self, monkeypatch, calibration):
        # GETTIME and the calibration table can fail too: each is reported
        # <Unavailable> and the rest of the report is printed.  A table that
        # fails its own consistency check comes back as None.
        station = bare_station(archive_interval_=300, altitude=11,
                               altitude_vt=weewx.units.ValueTuple(11, 'foot', 'group_altitude'),
                               altitude_unit='foot', rain_bucket_size='0.01 inches',
                               rain_year_start=10, barometer_unit='inHg',
                               temperature_unit='degree_F', rain_unit='inch',
                               wind_unit='mile_per_hour')
        station.port = ScriptedWrapper(NO_ANSWER * 3)

        def unavailable(*args):
            raise weewx.WeeWxIOError('no answer')
        for name in ('getStnInfo', 'getDayJump', 'getStnTransmitters', 'getRX', 'getBarData',
                     'getConsoleTime'):
            monkeypatch.setattr(station, name, unavailable)
        monkeypatch.setattr(station, 'getStnCalibration',
                            unavailable if calibration == 'raises' else lambda: None)
        out = io.StringIO()
        VantageNextConfigurator.show_info(station, dest=out)
        assert re.search(r'Onboard time: +<Unavailable>', out.getvalue())
        assert re.search(r'OFFSETS: +<Unavailable>', out.getvalue())

    @pytest.mark.parametrize('command, getter', [(b'VER', 'getFirmwareDate'),
                                                 (b'NVER', 'getFirmwareVersion')])
    def test_an_ok_with_nothing_after_it_is_an_io_error(self, command, getter):
        station = bare_station()
        station.port = ScriptedWrapper([WAKE, b'\n\rOK\n\r'])
        with pytest.raises(weewx.WeeWxIOError, match='answered %s with nothing' % command.decode()):
            getattr(station, getter)()

    @pytest.mark.parametrize('answer', [b'', b'1 2 three 4 5\n\r', b'1 2 3\n\r'])
    def test_an_rxcheck_answer_that_is_not_five_numbers_is_an_io_error(self, answer):
        station = bare_station()
        station.port = ScriptedWrapper([WAKE, b'\n\rOK\n\r' + answer])
        with pytest.raises(weewx.WeeWxIOError):
            station.getRX()

    def test_a_bardata_answer_cut_short_is_an_io_error(self):
        station = bare_station()
        station.port = ScriptedWrapper([WAKE, b'\n\rOK\n\rBAR 29908\n\rELEVATION 11\n\r'])
        with pytest.raises(weewx.WeeWxIOError, match='BARDATA'):
            station.getBarData()

    def test_weectl_says_why_when_the_firmware_answers_nothing(self, capsys):
        station = bare_station()
        station.port = ScriptedWrapper([WAKE, b'\n\rOK\n\r'])
        # A failure: exit status 1, and no later setter is run.
        with pytest.raises(SystemExit) as exited:
            VantageNextConfigurator.set_wind_cup(station, 2, True)
        assert exited.value.code == 1
        captured = capsys.readouterr()
        assert 'Unable to set new wind cup type.' in captured.out
        assert 'answered VER with nothing' in captured.err

    def test_weectl_reports_the_code_the_console_kept_without_reading_it_again(self, capsys,
                                                                              caplog):
        station = bare_station()
        reads = (ver_reads(b'Oct 29 2019') + eeprom_reads(b'\x03') + eeprom_reads(b'\x03')
                 + [ACK, ACK, ACK] + setup_reads(setup_bits=0x12) + eeprom_reads(b'\x02'))
        station.port = ScriptedWrapper(reads)   # nothing scripted after the read-back
        with caplog.at_level(logging.INFO):
            VantageNextConfigurator.set_wind_cup(station, 2, True)
        captured = capsys.readouterr()
        assert 'Wind cup type set to 2 (large).' in captured.out
        assert captured.err == ''
        assert 'Wind cup type set to 2 (large)' in caplog.text   # and logged


class TestSetters:

    def test_set_dst_on(self):
        station = bare_station()
        station.port = ScriptedWrapper([ACK] * 4)
        station.setDST('on')
        assert station.port.writes == [b'EEBWR 12 01\n', with_crc(b'\x01'),
                                       b'EEBWR 13 01\n', with_crc(b'\x01')]

    def test_set_dst_auto(self):
        station = bare_station()
        station.port = ScriptedWrapper([ACK] * 2)
        station.setDST('auto')
        assert station.port.writes == [b'EEBWR 12 01\n', with_crc(b'\x00')]

    def test_set_dst_invalid(self):
        station = bare_station()
        with pytest.raises(weewx.ViolatedPrecondition):
            station.setDST('sometimes')

    def test_set_tz_code(self):
        station = bare_station()
        station.port = ScriptedWrapper([ACK] * 4)
        station.setTZcode(16)
        assert station.port.writes == [b'EEBWR 16 01\n', with_crc(b'\x00'),
                                       b'EEBWR 11 01\n', with_crc(b'\x10')]

    def test_set_tz_offset(self):
        station = bare_station()
        station.port = ScriptedWrapper([ACK] * 4)
        station.setTZoffset(-800)
        assert station.port.writes == [b'EEBWR 16 01\n', with_crc(b'\x01'),
                                       b'EEBWR 14 02\n', with_crc(struct.pack('<h', -800))]

    def test_set_wind_cup_type(self):
        station = bare_station()
        # VER (3.88's date), read old bits (0x02), write new, NEWSETUP, a
        # full _setup pass, then 0xC3 read back for the log and for the size.
        reads = (ver_reads(b'Oct 29 2019') + eeprom_reads(b'\x02') + [ACK, ACK, ACK] + setup_reads()
                 + eeprom_reads(b'\x03', b'\x03'))
        station.port = ScriptedWrapper(reads)
        station.setWindCupType(3)
        assert b'EEBWR C3 01\n' in station.port.writes
        assert with_crc(b'\x03') in station.port.writes  # (0x02 & 0xFC) | 3
        assert b'NEWSETUP\n' in station.port.writes
        assert station.wind_cup_size == 'other'

    def test_set_bucket_type(self):
        station = bare_station()
        reads = eeprom_reads(b'\x10') + [ACK, ACK, ACK] + setup_reads(setup_bits=0x20)
        station.port = ScriptedWrapper(reads)
        station.setBucketType(2)
        assert with_crc(b'\x20') in station.port.writes  # (0x10 & 0xCF) | (2 << 4)
        assert station.rain_bucket_type == 2

    def test_set_rain_year_start(self):
        station = bare_station()
        reads = [ACK, ACK] + setup_reads(rain_year_start=7)
        station.port = ScriptedWrapper(reads)
        station.setRainYearStart(7)
        assert station.port.writes[0] == b'EEBWR 2C 01\n'
        assert station.rain_year_start == 7

    def test_set_latitude(self):
        station = bare_station()
        station.port = ScriptedWrapper([ACK, ACK, ACK])
        station.setLatitude(37.4)
        # 374 tenths of a degree, little-endian int16.
        assert station.port.writes[1] == with_crc(struct.pack('<h', 374))

    def test_set_longitude_negative(self):
        station = bare_station()
        station.port = ScriptedWrapper([ACK, ACK, ACK])
        station.setLongitude(-122.1)
        assert station.port.writes[1] == with_crc(struct.pack('<h', -1221))

    def test_set_latitude_out_of_range(self):
        station = bare_station()
        with pytest.raises(weewx.ViolatedPrecondition):
            station.setLatitude(91.0)

    def test_set_archive_interval_validates(self):
        station = bare_station()
        with pytest.raises(weewx.ViolatedPrecondition):
            station.setArchiveInterval(90)

    def test_set_calibration_wind_dir(self):
        station = bare_station()
        station.port = ScriptedWrapper([ACK, ACK])
        station.setCalibrationWindDir(-30)
        assert station.port.writes == [b'EEBWR 4D 02\n', with_crc(struct.pack('<h', -30))]

    def test_set_calibration_out_temp(self):
        station = bare_station()
        station.port = ScriptedWrapper([ACK, ACK])
        station.setCalibrationTemp('outTemp', -1.5)
        assert station.port.writes == [b'EEBWR 34 01\n', with_crc(struct.pack('b', -15))]

    def test_set_calibration_in_temp_writes_complement(self):
        station = bare_station()
        station.port = ScriptedWrapper([ACK, ACK])
        station.setCalibrationTemp('inTemp', 1.5)
        payload = struct.pack('b', 15) + struct.pack('B', ~15 & 0xFF)
        assert station.port.writes == [b'EEBWR 32 02\n', with_crc(payload)]

    def test_set_calibration_humid(self):
        station = bare_station()
        station.port = ScriptedWrapper([ACK, ACK])
        station.setCalibrationHumid('outHumid', 5)
        assert station.port.writes == [b'EEBWR 45 01\n', with_crc(struct.pack('b', 5))]

    def test_set_transmitter_type(self):
        station = bare_station()
        # Read usetx (0x01), write the channel pair, write usetx, NEWSETUP,
        # then a full _setup pass.
        reads = eeprom_reads(b'\x01') + [ACK, ACK, ACK, ACK, ACK] + setup_reads()
        station.port = ScriptedWrapper(reads)
        station.setTransmitterType(5, 3, 2, 4, 'B')
        # Channel 5's two bytes live at 0x19 + 4*2 = 0x21.
        assert b'EEBWR 21 02\n' in station.port.writes
        # type 3 in the low nibble, repeater B (code 9) in the high nibble;
        # temp 2 stored origin 0, hum 4 in the high nibble.
        assert with_crc(struct.pack('<BB', 3 | (9 << 4), (4 << 4) | 1)) in station.port.writes
        # usetx gains channel 5's bit.
        assert with_crc(struct.pack('>B', 0x01 | (1 << 4))) in station.port.writes

    def test_set_retransmit_channel(self):
        station = bare_station()
        reads = [ACK, ACK, ACK] + setup_reads()
        station.port = ScriptedWrapper(reads)
        station.setRetransmit(3)
        # 0x18 takes the ID number itself (Davis spec: 0=off, 1=ID1, ...),
        # not a bitmask (which would be 0x04 here and would program ID 4).
        assert with_crc(b'\x03') in station.port.writes

    def test_set_temp_logging(self):
        station = bare_station()
        station.port = ScriptedWrapper([ACK, ACK, ACK])
        station.setTempLogging('LAST')
        assert station.port.writes[0] == b'EEBWR FFC 01\n'
        assert station.port.writes[1] == with_crc(b'\x01')


# ===============================================================================
#                            Console info commands
# ===============================================================================

class TestInfoCommands:

    def test_get_rx(self):
        station = bare_station()
        station.port = ScriptedWrapper([WAKE, b'\n\rOK\n\r21629 15 0 3204 128\n\r'])
        assert station.getRX() == (21629, 15, 0, 3204, 128)

    def test_get_bar_data(self):
        response = (b'\n\rOK\n\rBAR 29775\n\rELEVATION 27\n\rDEW POINT 56\n\r'
                    b'VIRTUAL TEMP 63\n\rC 29\n\rR 1001\n\rBARCAL 20\n\r'
                    b'GAIN 1533\n\rOFFSET 18110\n\r')
        station = bare_station()
        station.port = ScriptedWrapper([WAKE, response])
        bardata = station.getBarData()
        assert bardata == pytest.approx((29.775, 27.0, 56.0, 63.0, 2.9, 1.001,
                                         0.02, 1533.0, 18110.0))

    def test_get_firmware(self):
        station = bare_station()
        station.port = ScriptedWrapper([WAKE, b'\n\rOK\n\rApr 20 2015\n\r'])
        assert station.getFirmwareDate() == b'Apr 20 2015'

    def test_get_stn_info(self):
        station = bare_station()
        station.port = ScriptedWrapper(eeprom_reads(
            struct.pack('<2h', 374, -1221),  # lat, lon
            b'\x00',                         # auto DST
            b'\x00',                         # DST off
            b'\x00',                         # zone code in use
            b'\x10',                         # zone code 16
            struct.pack('<h', -800),         # gmt offset
            b'\x00'))                        # temperature logging AVERAGE
        info = station.getStnInfo()
        assert info == (37.4, -122.1, 'AUTO', 'OFF', 'ZONE_CODE', 16, -8.0, 'AVERAGE')

    def test_get_stn_transmitters(self):
        transmitter_data = bytearray(16)
        transmitter_data[0] = 0                    # channel 1: iss
        transmitter_data[2] = 3 | (9 << 4)         # channel 2: temp_hum via repeater B
        transmitter_data[3] = (4 << 4) | 1         # hum 4, temp 2 (origin 0)
        for channel in range(3, 9):
            transmitter_data[(channel - 1) * 2] = 10  # none
        station = bare_station()
        station.port = ScriptedWrapper(eeprom_reads(b'\x03', b'\x02', bytes(transmitter_data)))
        transmitters = station.getStnTransmitters()
        assert transmitters[0] == {'transmitter_type': 'iss', 'repeater': None,
                                   'listen': 'active', 'retransmit': 'N'}
        assert transmitters[1] == {'transmitter_type': 'temp_hum', 'repeater': 'B',
                                   'listen': 'active', 'retransmit': 'Y',
                                   'temp': 2, 'hum': 4}
        assert transmitters[2]['transmitter_type'] == 'none'
        assert transmitters[2]['listen'] == 'inactive'

    def test_get_stn_transmitters_names_a_type_it_does_not_know(self):
        # Types 11 to 15 have no name.  The entry is read, and so are the
        # seven beside it: channel 2's ISS is still there to be found.
        transmitter_data = bytearray(16)
        transmitter_data[0] = 13 | (8 << 4)        # channel 1: type 13, repeater A
        transmitter_data[1] = 0xFF
        transmitter_data[2] = 0                    # channel 2: iss
        transmitter_data[4] = 15                   # channel 3: type 15
        for channel in range(4, 9):
            transmitter_data[(channel - 1) * 2] = 10  # none
        station = bare_station()
        station.port = ScriptedWrapper(eeprom_reads(b'\x03', b'\x00', bytes(transmitter_data)))
        transmitters = station.getStnTransmitters()
        assert transmitters[0] == {'transmitter_type': 'unknown 13', 'repeater': 'A',
                                   'listen': 'active', 'retransmit': 'N'}
        assert transmitters[1] == {'transmitter_type': 'iss', 'repeater': None,
                                   'listen': 'active', 'retransmit': 'N'}
        assert transmitters[2]['transmitter_type'] == 'unknown 15'
        assert [t['transmitter_type'] for t in transmitters[3:]] == ['none'] * 5

    def test_get_stn_transmitters_retransmit_id_3(self):
        # 0x18 holds the retransmit ID number, not a bitmask.  Value 3 means
        # channel 3 retransmits; a bitmask decode would misreport channels 1
        # and 2 as retransmitting.  (Value 2, above, cannot tell the two
        # interpretations apart.)
        transmitter_data = bytearray(16)
        for channel in range(2, 9):
            transmitter_data[(channel - 1) * 2] = 10  # none
        station = bare_station()
        station.port = ScriptedWrapper(eeprom_reads(b'\x01', b'\x03', bytes(transmitter_data)))
        transmitters = station.getStnTransmitters()
        assert [t['retransmit'] for t in transmitters] == [
            'N', 'N', 'Y', 'N', 'N', 'N', 'N', 'N']

    def test_get_stn_calibration(self):
        values = [0] * 27
        values[0] = 5      # inTemp: 0.5 F
        values[1] = ~5     # inTemp complement
        values[2] = 12     # outTemp: 1.2 F
        values[19] = 3     # outHumid: 3%
        station = bare_station()
        station.port = ScriptedWrapper(eeprom_reads(struct.pack('<27bh', *(values + [-3]))))
        cal = station.getStnCalibration()
        assert cal['inTemp'] == pytest.approx(0.5)
        assert cal['outTemp'] == pytest.approx(1.2)
        assert cal['outHumid'] == 3
        assert cal['wind'] == -3

    def test_get_stn_calibration_inconsistent_returns_none(self):
        values = [0] * 27
        values[0] = 5
        values[1] = 5  # NOT the ones' complement
        station = bare_station()
        station.port = ScriptedWrapper(eeprom_reads(struct.pack('<27bh', *(values + [0]))))
        assert station.getStnCalibration() is None


# ===============================================================================
#                            Full construction
# ===============================================================================

class TestInit:

    def test_config_parsing(self, monkeypatch):
        # Everything a [VantageNext] stanza provides arrives as strings.
        port = ScriptedWrapper([WAKE, ACK, b'\x10'] + setup_reads()[1:])
        monkeypatch.setattr(VantageNext, '_port_factory', staticmethod(lambda vp_dict: port))
        station = VantageNext(
            type='serial', port='/dev/vantage', max_tries='5', iss_id='2',
            model_type='2', loop_request='1')
        assert station.max_tries == 5
        assert station.iss_id == 2
        assert station.hardware_name == 'Vantage Pro2'
        assert station.pkt_count == 0
        assert station.on_bad_read is False
        # No unforced clock set in the first half hour of a process.
        assert station._next_unforced_set_ts == pytest.approx(
            time.time() + VantageNext.CLOCK_STARTUP_HOLDOFF, abs=5)
        # The console's jump is read at the first clock check, not here.
        assert station._clock is None

    @pytest.mark.parametrize('connection, ethernet', [
        (dict(type='serial', port='/dev/vantage'), False),
        (dict(type='ethernet', host='weatherlinkip'), True),
        (dict(type='Ethernet', host='weatherlinkip'), True),
        (dict(connection_type='ethernet', host='weatherlinkip'), True),
        (dict(port='/dev/vantage'), False),
    ])
    def test_the_connection_type_decides_whether_the_clock_is_steered(self, monkeypatch,
                                                                        connection, ethernet):
        port = ScriptedWrapper([WAKE, ACK, b'\x10'] + setup_reads()[1:])
        monkeypatch.setattr(VantageNext, '_port_factory', staticmethod(lambda vp_dict: port))
        station = VantageNext(iss_id='2', **connection)
        assert station._ethernet is ethernet
        # GETTIME's time on the wire: eight bytes of ten bits at the port's
        # rate, 19200 for a WeatherLinkIP's serial side and by default.
        assert station._gettime_wire_secs == pytest.approx(8 * 10 / 19200)

    def test_the_wire_time_follows_the_ports_baudrate(self, monkeypatch):
        port = ScriptedWrapper([WAKE, ACK, b'\x10'] + setup_reads()[1:])
        port.baudrate = 9600
        monkeypatch.setattr(VantageNext, '_port_factory', staticmethod(lambda vp_dict: port))
        station = VantageNext(type='serial', port='/dev/vantage', baudrate='9600', iss_id='2')
        assert station._gettime_wire_secs == pytest.approx(8 * 10 / 9600)

    def test_a_serial_port_refuses_a_baudrate_that_is_not_positive(self):
        with pytest.raises(weewx.ViolatedPrecondition):
            vantagenext.SerialWrapper('/dev/null', 0, 4, 1.2, 0.5)

    def test_the_retired_clock_options_are_obsolete_and_ignored(self, monkeypatch, caplog):
        port = ScriptedWrapper([WAKE, ACK, b'\x10'] + setup_reads()[1:])
        monkeypatch.setattr(VantageNext, '_port_factory', staticmethod(lambda vp_dict: port))
        with caplog.at_level('WARNING'):
            station = VantageNext(type='serial', port='/dev/vantage', iss_id='2',
                                  clock_drift_secs='-3.84', day_start_jump='4.21',
                                  clock_recenter_threshold='0.9')
        for option in ('clock_drift_secs', 'day_start_jump', 'clock_recenter_threshold'):
            assert 'The %s option in weewx.conf is obsolete and IGNORED' % option in caplog.text
        assert station.clock_drift_secs == 0.0 and station.day_start_jump == 0.0
        assert station.clock_recenter_threshold == VantageNext.CLOCK_FALLBACK_THRESHOLD

    def test_obsolete_clock_options_warn_and_are_ignored(self, monkeypatch, caplog):
        port = ScriptedWrapper([WAKE, ACK, b'\x10'] + setup_reads()[1:])
        monkeypatch.setattr(VantageNext, '_port_factory', staticmethod(lambda vp_dict: port))
        with caplog.at_level('WARNING'):
            station = VantageNext(type='serial', port='/dev/vantage', iss_id='2',
                                  set_time_padding='0.17', time_set_goal='2.0')
        assert 'set_time_padding option in weewx.conf is obsolete' in caplog.text
        assert 'time_set_goal option in weewx.conf is obsolete' in caplog.text
        assert not hasattr(station, 'set_time_padding')
        assert not hasattr(station, 'time_set_goal')
        assert station.clock_recenter_threshold == pytest.approx(1.2)

    def test_auto_dst_windows(self, monkeypatch):
        port = ScriptedWrapper([WAKE, ACK, b'\x10'] + setup_reads()[1:])
        monkeypatch.setattr(VantageNext, '_port_factory', staticmethod(lambda vp_dict: port))
        station = VantageNext(type='serial', port='/dev/vantage', iss_id='1')
        # America/Los_Angeles observes DST, so windows were derived from the
        # OS timezone database — roughly ten years' worth, starting now.
        assert station.time_change_windows
        this_year = datetime.datetime.now().year
        assert all(int(year) >= this_year for year in station.time_change_windows)
        assert any(int(year) >= this_year + 9 for year in station.time_change_windows)

    def test_no_iss_id_configured_guesses_from_transmitters(self, monkeypatch):
        # iss_id is optional: when absent, _setup guesses it from the
        # transmitter table (regression: the startup log of a None iss_id
        # used '%d', producing a logging error on every start).
        transmitter_data = bytearray(16)
        transmitter_data[4] = 4  # channel 3, type 4 = wind
        port = ScriptedWrapper([WAKE, ACK, b'\x10'] + setup_reads()[1:]
                               + eeprom_reads(b'\x04', b'\x00', bytes(transmitter_data)))
        monkeypatch.setattr(VantageNext, '_port_factory', staticmethod(lambda vp_dict: port))
        station = VantageNext(type='serial', port='/dev/vantage')
        assert station.iss_id == 3

    def test_a_console_whose_rain_collector_code_has_no_collector_starts(self, monkeypatch,
                                                                         caplog):
        # The whole constructor, as WeeWX runs it: bits 4 and 5 of the setup
        # byte hold 3.  It raised KeyError here, and WeeWX did not start.
        transmitter_data = bytearray(16)
        port = ScriptedWrapper([WAKE, ACK, b'\x10'] + setup_reads(setup_bits=0x30)[1:]
                               + eeprom_reads(b'\x01', b'\x00', bytes(transmitter_data)))
        monkeypatch.setattr(VantageNext, '_port_factory', staticmethod(lambda vp_dict: port))
        with caplog.at_level(logging.INFO, logger='vantagenext'):
            station = VantageNext(type='serial', port='/dev/vantage')
        assert (station.rain_bucket_type, station.rain_bucket_size) == (3, 'unknown')
        errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert errors == ["The rain collector code of the console is 3, which is none the "
                          "driver knows (0, 1 or 2).  Rain is left out of what is read from it "
                          "while it holds that code."]

    def test_info_shows_a_rain_collector_code_with_no_collector(self, monkeypatch):
        station = bare_station(archive_interval_=300, altitude=11,
                               altitude_vt=weewx.units.ValueTuple(11, 'foot', 'group_altitude'),
                               altitude_unit='foot', rain_bucket_size='unknown',
                               rain_year_start=10, barometer_unit='inHg',
                               temperature_unit='degree_F', rain_unit='inch',
                               wind_unit='mile_per_hour')
        station.port = ScriptedWrapper(NO_ANSWER * 3)

        def unavailable(*args):
            raise weewx.WeeWxIOError('no answer')
        for name in ('getStnInfo', 'getDayJump', 'getStnTransmitters', 'getRX', 'getBarData',
                     'getConsoleTime'):
            monkeypatch.setattr(station, name, unavailable)
        monkeypatch.setattr(station, 'getStnCalibration', lambda: dict.fromkeys(
            ('wind', 'inTemp', 'inHumid', 'outTemp', 'outHumid'), 0))
        out = io.StringIO()
        VantageNextConfigurator.show_info(station, dest=out)
        assert re.search(r'(?m)^ +Rain bucket type: +unknown$', out.getvalue())
        assert 'OFFSETS:' in out.getvalue()

    def test_the_obsolete_options_are_warned_about_before_a_port_that_cannot_be_made(
            self, caplog):
        # A broken connection stops the driver at startup; the warnings about
        # options it ignores are logged first, so they are not lost with it.
        with caplog.at_level(logging.INFO, logger='vantagenext'):
            with pytest.raises(weewx.UnsupportedFeature):
                VantageNext(type='Serail', port='/dev/vantage', dst_periods={},
                            clock_drift_secs='-2.0')
        lines = [r.getMessage() for r in caplog.records]
        assert [line.split(' option')[0].split(' section')[0] for line in lines
                if 'obsolete' in line] == ['The [[dst_periods]]', 'The clock_drift_secs']
        assert lines[-1] == 'type               : serail (weewx.conf)'

    def test_every_option_is_logged_at_startup_with_where_it_came_from(self, monkeypatch,
                                                                         caplog):
        # The real _port_factory runs; only the serial port it makes is scripted.
        transmitter_data = bytearray(16)
        transmitter_data[4] = 4  # channel 3, type 4 = wind
        port = ScriptedWrapper([WAKE, ACK, b'\x10'] + setup_reads()[1:]
                               + eeprom_reads(b'\x04', b'\x00', bytes(transmitter_data)))
        monkeypatch.setattr(vantagenext, 'SerialWrapper', lambda *args: port)
        with caplog.at_level(logging.INFO, logger='vantagenext'):
            VantageNext(type='serial', port='/dev/vantage', timeout='6', max_tries='5',
                        loop_request='1')
        lines = [r.getMessage() for r in caplog.records]
        first = lines.index('Driver version is %s' % vantagenext.DRIVER_VERSION)
        assert lines[first + 1:first + 11] == [
            'type               : serial (weewx.conf)',
            'port               : /dev/vantage (weewx.conf)',
            'baudrate           : 19200 (default)',
            'timeout            : 6.0 s (weewx.conf)',
            'wait_before_retry  : 1.2 s (default)',
            'command_delay      : 0.5 s (default)',
            'max_tries          : 5 (weewx.conf)',
            'iss_id             : read from the console (default)',
            'model_type         : 2 (default)',
            'loop_request       : 1 (weewx.conf)',
        ]
        assert lines[first + 11] == 'time change windows derived from the OS timezone database'
        assert 'ISS ID is 3' in lines
        assert 'Hardware name: Vantage Pro2' in lines

    @staticmethod
    def _guessed_iss_id(monkeypatch, use_tx, station_list):
        port = ScriptedWrapper(
            [WAKE, ACK, b'\x10'] + setup_reads()[1:]
            + eeprom_reads(bytes([use_tx]), b'\x00', bytes(station_list)))
        monkeypatch.setattr(VantageNext, '_port_factory',
                            staticmethod(lambda vp_dict: port))
        return VantageNext(type='serial', port='/dev/vantage').iss_id

    def test_guess_skips_channels_the_console_is_not_listening_to(self, monkeypatch):
        # An unconfigured channel's type nibble can read 0, and
        # transmitter_type_dict[0] is 'iss' -- so a free channel below the
        # real ISS used to win the guess, gauging rxCheckPercent against a
        # transmitter that is not the ISS.  Here channel 1 reads as an 'iss'
        # but its USETX listen bit is clear, so channel 2 must win.
        station_list = bytearray(16)
        station_list[0] = 0     # channel 1, type 0 -> decodes as 'iss'
        station_list[2] = 0     # channel 2, type 0 -> the real ISS
        assert self._guessed_iss_id(monkeypatch, 0b010, station_list) == 2

    def test_guess_matches_this_sites_console(self, monkeypatch):
        # The transmitter table read off a real Envoy: channel 1 unused and
        # not listened to, the ISS on channel 2, a temp/hum station on 3.
        # Also the regression for indexing the guess by CHANNEL: filtering
        # the station list down to the listening channels compacts it, which
        # would return 1 here -- the very answer the listen check exists to
        # avoid.
        assert self._guessed_iss_id(
            monkeypatch, 6,
            [10, 255, 0, 255, 3, 16, 10, 255,
             10, 255, 10, 255, 10, 255, 10, 255]) == 2

    def test_guess_falls_back_to_one_when_nothing_is_listened_to(self, monkeypatch):
        station_list = bytearray(16)
        station_list[2] = 0     # channel 2 would be an ISS, but USETX is 0
        assert self._guessed_iss_id(monkeypatch, 0, station_list) == 1

    def test_dst_periods_ignored_with_warning(self, monkeypatch, caplog):
        # A leftover [[dst_periods]] section is NOT honored (a stale table
        # would silently lose the protection one day); the driver derives the
        # windows anyway and nags the user to delete the section.
        port = ScriptedWrapper([WAKE, ACK, b'\x10'] + setup_reads()[1:])
        monkeypatch.setattr(VantageNext, '_port_factory', staticmethod(lambda vp_dict: port))
        station = VantageNext(
            type='serial', port='/dev/vantage', iss_id='1',
            dst_periods={'2026': ['2026-03-08 02:00:00', '2026-11-01 02:00:00']})
        assert list(station.time_change_windows.keys()) != ['2026']
        assert any(int(year) >= datetime.datetime.now().year + 9
                   for year in station.time_change_windows)
        assert 'obsolete and IGNORED' in caplog.text

    @pytest.mark.parametrize('model_type', ['3', 'None'])
    def test_bad_model_type_raises(self, model_type):
        with pytest.raises(weewx.UnsupportedFeature, match=r'Unknown model_type \(%s\)'
                           % model_type):
            VantageNext(type='serial', port='/dev/vantage', model_type=model_type)

    @pytest.mark.parametrize('loop_request', ['0', '4', '7', 'None'])
    def test_a_loop_request_outside_1_to_3_is_refused_at_startup(self, monkeypatch,
                                                                  loop_request):
        opened = []

        class Port:
            def openPort(self):
                opened.append(self)
        monkeypatch.setattr(VantageNext, '_port_factory', staticmethod(lambda vp_dict: Port()))
        for station_type in ('serial', 'advantage'):
            with pytest.raises(weewx.UnsupportedFeature,
                               match=r'loop_request must be 1, 2 or 3 \(weewx.conf says %s\)'
                               % loop_request):
                VantageNext(type=station_type, port='/dev/vantage', host='console1',
                            loop_request=loop_request)
        # Refused before the port is opened: nothing is asked of a console.
        assert opened == []