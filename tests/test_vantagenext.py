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
"""Hermetic tests for the VantageNext driver.  No console hardware is needed;
LOOP and archive packets are built as raw byte buffers and the serial port is
faked.  Run from the repo root with the WeeWX venv's Python:

    /home/weewx/weewx-venv/bin/python -m pytest tests
"""

import datetime
import itertools
import logging
import socket
import struct

import pytest

from common import (DST_PERIODS, archive_stamps, bare_station, make_archive_b,
                    make_loop1, make_loop2)

import vantagenext
from vantagenext import VantageNext, VantageNextConfigurator, ShortReadIOError

import weewx


# ===============================================================================
#                            Fake ports
# ===============================================================================

class FakeLoopPort:
    """Fakes the port for LOOP streaming: read(99) pops scripted responses,
    each either a packet's bytes or an exception to raise."""

    wait_before_retry = 0.0
    timeout = vantagenext.MIN_READ_TIMEOUT

    def __init__(self, responses):
        self.responses = list(responses)
        self.writes = []
        self.queued = 0
        self.calls = []

    def wakeup_console(self, max_tries=3):
        pass

    def send_data(self, data):
        self.writes.append(data)

    def queued_bytes(self):
        # What is waiting when a read begins: `queued`, an int for every read
        # or a list taken one per read; an exception in it is raised.
        self.calls.append('queued_bytes')
        q = self.queued.pop(0) if isinstance(self.queued, list) else self.queued
        if isinstance(q, Exception):
            raise q
        return q

    def read(self, chars=1):
        self.calls.append('read')
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeEEPROMPort:
    """Fakes the port for _setup(): answers EEBRD commands from a dict keyed
    by EEPROM address."""

    def __init__(self, eeprom):
        self.eeprom = eeprom
        self.last_command = None

    def wakeup_console(self, max_tries=3):
        pass

    def send_data(self, data):
        self.last_command = data

    def get_data_with_crc16(self, nbytes, prompt=None, max_tries=3):
        assert self.last_command.startswith(b'EEBRD ')
        address = int(self.last_command.split()[1], 16)
        value_bytes = self.eeprom[address]
        assert len(value_bytes) == nbytes - 2
        # The caller drops the last two bytes, so the CRC needn't be real.
        return value_bytes + b'\x00\x00'


# ===============================================================================
#                            DST machinery
# ===============================================================================

class TestComposeTimeChangeWindows:

    def test_windows(self):
        windows = VantageNext.compose_time_change_windows(DST_PERIODS)
        assert sorted(windows.keys()) == ['2022', '2023', '2024']
        spring, fall = windows['2022']
        # Config-supplied windows assume a 1-hour shift (the third element).
        assert spring == (datetime.datetime(2022, 3, 13, 1, 55, 0),
                          datetime.datetime(2022, 3, 13, 3, 5, 0), 3600)
        assert fall == (datetime.datetime(2022, 11, 6, 0, 55, 0),
                        datetime.datetime(2022, 11, 6, 2, 5, 0), 3600)

    def test_malformed_date_skipped(self):
        periods = dict(DST_PERIODS)
        periods['2025'] = ['garbage', '2025-11-02 02:00:00']
        windows = VantageNext.compose_time_change_windows(periods)
        assert '2025' not in windows
        assert sorted(windows.keys()) == ['2022', '2023', '2024']

    def test_malformed_first_entry_skipped(self):
        # Regression: a bad first entry used to raise NameError.
        windows = VantageNext.compose_time_change_windows({'2025': ['garbage', 'trash']})
        assert windows == {}

    def test_wrong_length_skipped(self):
        windows = VantageNext.compose_time_change_windows({'2025': ['2025-03-09 02:00:00']})
        assert windows == {}


class TestDeriveTimeChangeWindows:

    @staticmethod
    def derive(start_dt, end_dt):
        return VantageNext.derive_time_change_windows(
            int(start_dt.timestamp()), int(end_dt.timestamp()))

    def test_matches_the_manual_table(self):
        # The strongest possible check: for the years the manual table
        # covers, the OS-derived windows must be IDENTICAL to the ones
        # compose_time_change_windows builds from [[dst_periods]].
        derived = self.derive(datetime.datetime(2022, 1, 1),
                              datetime.datetime(2024, 12, 31))
        assert derived == VantageNext.compose_time_change_windows(DST_PERIODS)

    def test_2026_windows(self):
        derived = self.derive(datetime.datetime(2026, 1, 1),
                              datetime.datetime(2026, 12, 31))
        assert derived == {'2026': [
            (datetime.datetime(2026, 3, 8, 1, 55), datetime.datetime(2026, 3, 8, 3, 5), 3600),
            (datetime.datetime(2026, 11, 1, 0, 55), datetime.datetime(2026, 11, 1, 2, 5), 3600),
        ]}

    def test_no_dst_timezone_yields_no_windows(self, set_tz):
        set_tz('UTC')
        derived = self.derive(datetime.datetime(2026, 1, 1),
                              datetime.datetime(2026, 12, 31))
        assert derived == {}

    def test_half_hour_shift_adapts_window_width(self, set_tz):
        # Lord Howe Island's DST shift is 30 minutes, so its windows are
        # 5 + 30 + 5 = 40 minutes wide (the US windows are 70) and carry an
        # 1800-second shift for adjust_for_dst.
        set_tz('Australia/Lord_Howe')
        derived = self.derive(datetime.datetime(2026, 1, 1),
                              datetime.datetime(2026, 12, 31))
        all_windows = [w for ws in derived.values() for w in ws]
        assert len(all_windows) == 2
        for start, end, shift in all_windows:
            assert end - start == datetime.timedelta(minutes=40)
            assert shift == 1800


class TestInTimeChangeWindow:

    WINDOWS = VantageNext.compose_time_change_windows(DST_PERIODS)

    # In a window, inTimeChangeWindow returns the window's shift magnitude
    # in seconds (truthy); outside, None.
    @pytest.mark.parametrize('when, expected', [
        # Spring forward, 2022-03-13 02:00.
        (datetime.datetime(2022, 3, 13, 1, 54, 0), None),
        (datetime.datetime(2022, 3, 13, 1, 59, 0), 3600),
        (datetime.datetime(2022, 3, 13, 2, 10, 0), 3600),
        (datetime.datetime(2022, 3, 13, 3, 0, 0), 3600),
        (datetime.datetime(2022, 3, 13, 3, 4, 59), 3600),
        (datetime.datetime(2022, 3, 13, 3, 6, 0), None),
        # Fall back, 2023-11-05 02:00.
        (datetime.datetime(2023, 11, 5, 0, 54, 0), None),
        (datetime.datetime(2023, 11, 5, 0, 59, 0), 3600),
        (datetime.datetime(2023, 11, 5, 1, 10, 0), 3600),
        (datetime.datetime(2023, 11, 5, 2, 0, 0), 3600),
        (datetime.datetime(2023, 11, 5, 2, 4, 59), 3600),
        (datetime.datetime(2023, 11, 5, 2, 6, 0), None),
    ])
    def test_boundaries(self, when, expected):
        assert VantageNext.inTimeChangeWindow(self.WINDOWS, when) == expected


class TestAdjustForDst:

    # The third argument is the active window's shift magnitude in seconds
    # (from inTimeChangeWindow), or None when outside a window.
    NOW = datetime.datetime(2023, 11, 5, 1, 10, 0)

    def test_identical_time_untouched(self):
        ts = int(self.NOW.timestamp())
        assert VantageNext.adjust_for_dst(self.NOW, ts, None) == ts
        assert VantageNext.adjust_for_dst(self.NOW, ts, 3600) == ts

    def test_one_hour_slow(self):
        ts = int(self.NOW.timestamp()) - 3602
        assert VantageNext.adjust_for_dst(self.NOW, ts, None) == ts
        assert VantageNext.adjust_for_dst(self.NOW, ts, 3600) == ts + 3600

    def test_one_hour_fast(self):
        ts = int(self.NOW.timestamp()) + 3602
        assert VantageNext.adjust_for_dst(self.NOW, ts, None) == ts
        assert VantageNext.adjust_for_dst(self.NOW, ts, 3600) == ts - 3600

    def test_half_hour_shift(self):
        # A 30-minute zone (Lord Howe Island) corrects by its own shift...
        ts = int(self.NOW.timestamp()) + 1802
        assert VantageNext.adjust_for_dst(self.NOW, ts, 1800) == ts - 1800
        ts = int(self.NOW.timestamp()) - 1802
        assert VantageNext.adjust_for_dst(self.NOW, ts, 1800) == ts + 1800
        # ...and a 1-hour error is OUTSIDE its tolerance band.
        ts = int(self.NOW.timestamp()) + 3602
        assert VantageNext.adjust_for_dst(self.NOW, ts, 1800) == ts

    def test_none_datetime_passes_through(self):
        # Regression: a corrupt archive timestamp (None) used to raise TypeError
        # inside a time change window.
        assert VantageNext.adjust_for_dst(self.NOW, None, 3600) is None
        assert VantageNext.adjust_for_dst(self.NOW, None, None) is None


class TestClockCentering:
    """The arithmetic of "Keeping the console clock"."""

    def test_ideal_error_is_a_centered_sawtooth(self):
        # Losing 3.6 s a day: 1.8 fast just after the jump, right at noon,
        # 1.8 slow just before the next one.
        assert VantageNext.ideal_clock_error(0, -3.6) == pytest.approx(1.8)
        assert VantageNext.ideal_clock_error(43200, -3.6) == pytest.approx(0.0)
        assert VantageNext.ideal_clock_error(86400, -3.6) == pytest.approx(-1.8)
        # A console that GAINS time is held the other way up.
        assert VantageNext.ideal_clock_error(0, 3.6) == pytest.approx(-1.8)
        # A console that neither drifts nor jumps should simply be right.
        assert VantageNext.ideal_clock_error(30000, 0.0) == 0.0

    def test_off_center_looks_half_a_days_creep_ahead(self):
        # On the ideal curve, but gaining a net 0.6 s a day.
        assert VantageNext.clock_off_center(0.0, 43200, -3.6, 4.2) == pytest.approx(0.3)
        assert VantageNext.clock_off_center(1.0, 43200, -3.6, 3.6) == pytest.approx(1.0)
        # A 25-hour day drifts 0.15 s more before its jump, a 23-hour day less.
        assert VantageNext.clock_off_center(0.0, 43200, -3.6, 3.6, 90000) == pytest.approx(-0.075)
        assert VantageNext.clock_off_center(0.0, 43200, -3.6, 3.6, 82800) == pytest.approx(0.075)

    def test_a_days_creep_is_for_its_real_length(self):
        assert VantageNext.day_creep(-3.6, 3.6) == pytest.approx(0.0)
        assert VantageNext.day_creep(-3.6, 3.6, 90000) == pytest.approx(-0.15)
        assert VantageNext.day_creep(-3.6, 3.6, 82800) == pytest.approx(0.15)

    @pytest.mark.parametrize('day, hours', [
        ((2026, 11, 1), 25), ((2027, 3, 14), 23), ((2026, 10, 7), 24), ((2026, 11, 2), 24)])
    def test_day_length(self, day, hours):
        for hour in (0, 1, 3, 12, 23):
            t = datetime.datetime(*day, hour, 30).timestamp()
            assert vantagenext.day_length(t) == hours * 3600

    @pytest.mark.parametrize('off_center, threshold, precise, forced, creep, step', [
        # Inside the threshold: nothing.
        (1.19, 1.2, True, False, 0.6, 0), (-1.19, 1.2, True, False, -0.6, 0),
        # Beyond it on the side the creep pushes toward, the usual case: across
        # the band, 0.3 short of the trigger on the side the creep comes from.
        (1.25, 1.2, True, False, 0.6, -2), (-1.25, 1.2, True, False, -0.6, 2),
        (1.95, 1.2, True, False, 0.6, -2), (2.15, 1.2, True, False, 0.6, -3),
        # Beyond it on the OTHER side: crossing the band would land the clock
        # next to the trigger it is already heading for.  One second, not two.
        (1.25, 1.2, True, False, -0.27, -1), (-1.25, 1.2, True, False, 0.6, 1),
        (2.15, 1.2, True, False, -0.27, -2),
        # No creep to speak of, so no such side: to the center.  (Each of
        # these would step differently if its creep's sign were honored: -3,
        # -1 and +3.)
        (2.15, 1.2, True, False, 0.05, -2), (1.75, 1.2, True, False, -0.05, -2),
        (-2.15, 1.2, True, False, -0.01, 2),
        # A threshold of exactly 1.0: 1.05 - 2 would land ON the far trigger.
        (1.05, 1.0, True, False, 0.6, -1), (1.35, 1.0, True, False, 0.6, -2),
        # The tightest threshold still steps a whole second, from either side.
        (0.75, 0.7, True, False, 0.6, -1), (-0.75, 0.7, True, False, 0.6, 1),
        # Coarse: only when beyond the threshold for certain, then to the center.
        (1.65, 1.2, False, False, 0.6, 0), (1.75, 1.2, False, False, 0.6, -2),
        (-2.6, 1.2, False, False, 0.6, 3),
        # Forced: to the center, from anywhere.
        (0.4, 1.2, True, True, 0.6, 0), (0.6, 1.2, True, True, 0.6, -1),
        (-0.6, 1.2, False, True, 0.6, 1), (3599.7, 1.2, True, True, 0.6, -3600),
    ])
    def test_clock_step(self, off_center, threshold, precise, forced, creep, step):
        assert VantageNext.clock_step(off_center, threshold, precise, forced, creep) == step

    @pytest.mark.parametrize('threshold', [0.7, 0.8, 1.0, 1.2, 2.0])
    @pytest.mark.parametrize('creep', [0.6, -0.27])
    def test_every_step_lands_on_the_side_the_creep_comes_from(self, threshold, creep):
        # From anywhere beyond the threshold, on either side: a real step,
        # landing inside the band within a second of `reach` from the center,
        # on the side that gives the creep the whole band to cross.
        reach = threshold - VantageNext.CLOCK_LANDING_GUARD
        for hundredths in range(int(threshold * 100) + 1, 600):
            for off_center in (hundredths / 100.0, -hundredths / 100.0):
                step = VantageNext.clock_step(off_center, threshold, True, False, creep)
                landed = off_center + step
                assert step != 0, off_center
                if creep > 0:
                    assert -reach - 1e-9 <= landed < -reach + 1 + 1e-9, (off_center, step)
                else:
                    assert reach - 1 - 1e-9 <= landed <= reach + 1e-9, (off_center, step)
                assert abs(landed) < threshold, (off_center, step)

    # Drift and jump (s/day) as measured on seven consoles, 2026-09.
    FLEET = [(-2.00, 1.99), (-3.31, 4.00), (-3.26, 3.03), (-3.13, 3.26),
             (-3.55, 4.00), (-3.39, 4.01), (-3.70, 4.26)]

    @staticmethod
    def simulate(drift, jump, threshold, days=120):
        """Hourly checks of a console that drifts and jumps as configured,
        with a little noise on the jump and on the reading.  Returns the
        worst error seen and the (day, step) of every set."""
        import random
        rnd = random.Random(1)
        error = -drift / 2.0 - jump
        worst, sets = 0.0, []
        for day in range(days):
            error += jump + rnd.gauss(0, 0.08)
            for hour in range(24):
                secs = hour * 3600 + 1800
                now_error = error + drift * secs / 86400.0
                if day >= 10:
                    worst = max(worst, abs(now_error))
                off_center = VantageNext.clock_off_center(
                    now_error + rnd.gauss(0, 0.02), secs, drift, jump)
                step = VantageNext.clock_step(off_center, threshold, True, False, drift + jump)
                if step:
                    error += step
                    sets.append((day, step))
            error += drift
        return worst, sets

    @pytest.mark.parametrize('threshold', [0.7, 0.8, 1.0, 1.2])
    def test_fleet_never_bounces(self, threshold):
        # A step must not land where noise can trip the far trigger.  No set
        # is undone by one the other way within a week; a console with a
        # creep worth the name only ever steps against it; none sets twice
        # in a day; and there are no more sets than the creep accounts for.
        # Without CLOCK_LANDING_GUARD a threshold of exactly 1.0 fails this.
        for drift, jump in self.FLEET:
            worst, sets = self.simulate(drift, jump, threshold)
            days = [day for day, unused_step in sets]
            assert len(days) == len(set(days)), (drift, jump, sets)
            assert not any(b[0] - a[0] <= 7 and (a[1] < 0) != (b[1] < 0)
                           for a, b in zip(sets, sets[1:])), (drift, jump, sets)
            if abs(drift + jump) > 0.1:
                assert all((step < 0) == (drift + jump > 0) for unused_day, step in sets), (drift, jump, sets)
            assert len(sets) <= 120 * abs(drift + jump) + 3, (drift, jump, len(sets))
            # Half the sawtooth, the threshold, and half a day's creep either side.
            assert worst <= -drift / 2.0 + threshold + abs(drift + jump) + 0.3, (drift, jump, worst)


# ===============================================================================
#                            Decoders
# ===============================================================================

class TestDecoders:

    def test_decode_rain_buckets(self):
        assert vantagenext._decode_rain({'r': 100, 'bucket_type': 0}, 'r') == pytest.approx(1.0)
        assert vantagenext._decode_rain({'r': 100, 'bucket_type': 1}, 'r') == pytest.approx(0.78740157)
        assert vantagenext._decode_rain({'r': 100, 'bucket_type': 2}, 'r') == pytest.approx(0.393700787)

    def test_decode_rain_dashed_and_unknown_bucket(self):
        assert vantagenext._decode_rain({'r': 0xFFFF, 'bucket_type': 0}, 'r') is None
        assert vantagenext._decode_rain({'r': 100, 'bucket_type': 9}, 'r') is None
        assert vantagenext._decode_rain({'r': 100, 'bucket_type': 3}, 'r') is None

    def test_decode_rain_says_nothing_of_a_code_with_no_collector(self, caplog):
        # It is asked for every rain value of every packet; the line is
        # _set_rain_bucket's, said once.
        with caplog.at_level(logging.DEBUG, logger='vantagenext'):
            for code in (3, 9):
                assert vantagenext._decode_rain({'r': 100, 'bucket_type': code}, 'r') is None
        assert caplog.records == []

    def test_decode_windspeed_by_packet_type(self):
        assert vantagenext._decode_windSpeed_H({'w': 5, 'packet_type': 0}, 'w') == 5.0
        assert vantagenext._decode_windSpeed_H({'w': 0xFF, 'packet_type': 0}, 'w') is None
        assert vantagenext._decode_windSpeed_H({'w': 55, 'packet_type': 1}, 'w') == pytest.approx(5.5)
        assert vantagenext._decode_windSpeed_H({'w': 0xFFFF, 'packet_type': 1}, 'w') is None

    def test_archive_datetime(self):
        dt = datetime.datetime(2026, 7, 10, 14, 30)
        date_stamp, time_stamp = archive_stamps(dt)
        assert vantagenext._archive_datetime(date_stamp, time_stamp) == int(dt.timestamp())

    def test_loop_date_dashed(self):
        assert vantagenext._loop_date({'d': 0xFFFF}, 'd') is None


# ===============================================================================
#                            LOOP packet unpacking
# ===============================================================================

class TestUnpackLoopPacket:

    def test_basic_fields(self):
        station = bare_station()
        pkt = station._unpackLoopPacket(make_loop1(outTemp=725, barometer=29921,
                                                   outHumidity=45, windSpeed=7)[:95])
        assert pkt['usUnits'] == weewx.US
        assert pkt['outTemp'] == pytest.approx(72.5)
        assert pkt['barometer'] == pytest.approx(29.921)
        assert pkt['outHumidity'] == 45.0
        assert pkt['windSpeed'] == 7.0

    def test_rain_delta_sequence(self):
        station = bare_station()
        # First packet: no baseline yet.
        pkt = station._unpackLoopPacket(make_loop1(dayRain=100)[:95])
        assert pkt['rain'] is None
        # Second: 1.5" - 1.0" = 0.5".
        pkt = station._unpackLoopPacket(make_loop1(dayRain=150)[:95])
        assert pkt['rain'] == pytest.approx(0.5)
        # Third: dashed dayRain.  Regression: used to raise KeyError.  The
        # baseline must be kept so the gap's rain is not lost.
        pkt = station._unpackLoopPacket(make_loop1(dayRain=0xFFFF)[:95])
        assert 'dayRain' not in pkt
        assert pkt['rain'] is None
        assert station.save_day_rain == pytest.approx(1.5)
        # Fourth: 1.8" - 1.5" = 0.3", capturing rain across the dashed packet.
        pkt = station._unpackLoopPacket(make_loop1(dayRain=180)[:95])
        assert pkt['rain'] == pytest.approx(0.3)
        # Fifth: day rollover (counter reset): no delta, new baseline.
        pkt = station._unpackLoopPacket(make_loop1(dayRain=20)[:95])
        assert pkt['rain'] is None
        assert station.save_day_rain == pytest.approx(0.2)

    def test_vue_skips_extra_sensors(self):
        station = bare_station(hardware_type=17)
        pkt = station._unpackLoopPacket(make_loop1(outTemp=725, soilMoist1=50)[:95])
        assert pkt['outTemp'] == pytest.approx(72.5)
        assert 'soilMoist1' not in pkt

    def test_sunrise_sunset(self):
        station = bare_station()
        pkt = station._unpackLoopPacket(make_loop1(sunrise=545, sunset=2001)[:95])
        start_of_day = vantagenext.startOfDay(pkt['dateTime'])
        assert pkt['sunrise'] == start_of_day + 5 * 3600 + 45 * 60
        assert pkt['sunset'] == start_of_day + 20 * 3600 + 1 * 60

    def test_a_sunrise_or_sunset_the_day_does_not_have_is_left_out(self):
        # A console sends 0xFFFF for it, where the sun does not rise or does
        # not set that day; either can be missing without the other.  00:00 is
        # a time.
        station = bare_station()
        pkt = station._unpackLoopPacket(make_loop1(sunrise=0xffff, sunset=0xffff, outTemp=125)[:95])
        assert 'sunrise' not in pkt and 'sunset' not in pkt
        assert pkt['outTemp'] == pytest.approx(12.5)
        pkt = station._unpackLoopPacket(make_loop1(sunrise=1158, sunset=0xffff)[:95])
        start_of_day = vantagenext.startOfDay(pkt['dateTime'])
        assert pkt['sunrise'] == start_of_day + 11 * 3600 + 58 * 60
        assert 'sunset' not in pkt
        pkt = station._unpackLoopPacket(make_loop1(sunrise=0xffff, sunset=0)[:95])
        assert 'sunrise' not in pkt
        assert pkt['sunset'] == vantagenext.startOfDay(pkt['dateTime'])

    def test_unknown_packet_type_raises(self):
        station = bare_station()
        buf = bytearray(make_loop1()[:95])
        buf[4] = 9
        with pytest.raises(weewx.WeeWxIOError):
            station._unpackLoopPacket(bytes(buf))


# ===============================================================================
#                            LOOP streaming (genDavisLoopPackets)
# ===============================================================================

class TestGenDavisLoopPackets:

    def test_yields_packets(self):
        station = bare_station()
        station.port = FakeLoopPort([make_loop1(outTemp=700), make_loop1(outTemp=710)])
        packets = list(station.genDavisLoopPackets(2))
        assert len(packets) == 2
        assert packets[0]['outTemp'] == pytest.approx(70.0)
        assert packets[1]['outTemp'] == pytest.approx(71.0)
        assert station.pkt_count == 2
        assert station.port.writes == [b'LOOP 2\n']

    def test_short_read_ends_batch_cleanly(self):
        # The fork's short-read recovery: a truncated read ENDS the generator
        # (no exception), so the caller can immediately start a new batch
        # instead of suffering WeeWX's 60-second restart.
        station = bare_station()
        station.port = FakeLoopPort([make_loop1(outTemp=700),
                                     ShortReadIOError('Expected 99 chars; got 37')])
        packets = list(station.genDavisLoopPackets(5))
        assert len(packets) == 1
        assert station.on_bad_read is True
        # A good packet on the next batch clears the flag.
        station.port = FakeLoopPort([make_loop1(outTemp=705)])
        packets = list(station.genDavisLoopPackets(1))
        assert len(packets) == 1
        assert station.on_bad_read is False

    def test_crc_error_retries_then_succeeds(self):
        station = bare_station()
        corrupt = bytearray(make_loop1(outTemp=700))
        corrupt[10] ^= 0xFF  # break the CRC
        station.port = FakeLoopPort([bytes(corrupt), make_loop1(outTemp=700)])
        packets = list(station.genDavisLoopPackets(1))
        assert len(packets) == 1
        assert packets[0]['outTemp'] == pytest.approx(70.0)

    def test_max_tries_exceeded_raises(self):
        station = bare_station(max_tries=2)
        corrupt = bytearray(make_loop1())
        corrupt[10] ^= 0xFF
        station.port = FakeLoopPort([bytes(corrupt), bytes(corrupt)])
        with pytest.raises(weewx.RetriesExceeded):
            list(station.genDavisLoopPackets(1))

    def test_loop2_request_sends_lps(self):
        station = bare_station(loop_request=2)
        station.port = FakeLoopPort([])
        list(station.genDavisLoopPackets(0))
        assert station.port.writes == [b'LPS 2 0\n']


# ===============================================================================
#                            Archive packet unpacking
# ===============================================================================

class TestUnpackArchivePacket:

    def test_basic_record(self):
        station = bare_station(archive_interval_=300)
        dt = datetime.datetime(2026, 7, 10, 14, 30)
        date_stamp, time_stamp = archive_stamps(dt)
        record = station._unpackArchivePacket(make_archive_b(
            date_stamp=date_stamp, time_stamp=time_stamp,
            outTemp=725, rain=5, wind_samples=100, windSpeed=7))
        assert record['dateTime'] == int(dt.timestamp())
        assert record['usUnits'] == weewx.US
        assert record['interval'] == 5
        assert record['outTemp'] == pytest.approx(72.5)
        assert record['rain'] == pytest.approx(0.05)
        assert record['windSpeed'] == 7.0
        assert record['rxCheckPercent'] == pytest.approx(100.0 * 100 / (960.0 * 5 / 41))

    def test_vue_skips_extra_sensors(self):
        station = bare_station(archive_interval_=300, hardware_type=17)
        dt = datetime.datetime(2026, 7, 10, 14, 30)
        date_stamp, time_stamp = archive_stamps(dt)
        record = station._unpackArchivePacket(make_archive_b(
            date_stamp=date_stamp, time_stamp=time_stamp, outTemp=725, soilMoist1=50))
        assert 'soilMoist1' not in record

    def test_rev_a_discriminator(self):
        station = bare_station(archive_interval_=300)
        dt = datetime.datetime(2026, 7, 10, 14, 30)
        date_stamp, time_stamp = archive_stamps(dt)
        raw = bytearray(make_archive_b(date_stamp=date_stamp, time_stamp=time_stamp))
        raw[42] = 0xFF  # rev A
        record = station._unpackArchivePacket(bytes(raw))
        assert record['dateTime'] == int(dt.timestamp())
        raw[42] = 0x42  # neither rev
        with pytest.raises(weewx.UnknownArchiveType):
            station._unpackArchivePacket(bytes(raw))

    def test_dst_adjustment_applied_in_window(self, monkeypatch):
        # A record read back one hour fast during the time change window is
        # corrected.  The window is pinned around "now" and the decoded
        # timestamp faked, so the test is deterministic.
        station = bare_station(archive_interval_=300)
        now = datetime.datetime.now()
        station.time_change_windows = {
            'test': [(now - datetime.timedelta(minutes=5),
                      now + datetime.timedelta(minutes=5), 3600)]}
        fast_ts = int(now.timestamp()) + 3600
        monkeypatch.setattr(vantagenext, '_archive_datetime', lambda d, t: fast_ts)
        record = station._unpackArchivePacket(make_archive_b())
        assert record['dateTime'] == fast_ts - 3600

    def test_corrupt_timestamp_in_window_returns_none(self, monkeypatch):
        # Regression: a None timestamp inside the window used to raise
        # TypeError in adjust_for_dst; it must come back as None so
        # genDavisArchiveRecords' existing None check ends the dump.
        station = bare_station(archive_interval_=300)
        now = datetime.datetime.now()
        station.time_change_windows = {
            'test': [(now - datetime.timedelta(minutes=5),
                      now + datetime.timedelta(minutes=5), 3600)]}
        monkeypatch.setattr(vantagenext, '_archive_datetime', lambda d, t: None)
        record = station._unpackArchivePacket(make_archive_b())
        assert record['dateTime'] is None


# ===============================================================================
#                            _setup EEPROM decoding
# ===============================================================================

def make_eeprom(unit_bits=0, setup_bits=0, wind_cup=1, rain_year_start=10,
                archive_interval_minutes=5, altitude=11):
    return {
        0x29: bytes([unit_bits]),
        0x2B: bytes([setup_bits]),
        0xC3: bytes([wind_cup]),
        0x2C: bytes([rain_year_start]),
        0x2D: bytes([archive_interval_minutes]),
        0x0F: struct.pack('<h', altitude),
    }


class TestSetup:

    def test_decodes_eeprom(self):
        station = bare_station()
        station.port = FakeEEPROMPort(make_eeprom(unit_bits=0, setup_bits=0x10))
        station._setup()
        assert station.rain_bucket_type == 1
        assert station.rain_bucket_size == '0.2 mm'
        assert station.archive_interval == 300
        assert station.rain_year_start == 10
        assert station.altitude == 11
        assert station.barometer_unit == 'inHg'

    BUCKET_LINE = ("The rain collector code of the console is 3, which is none the driver "
                   "knows (0, 1 or 2).  Rain is left out of what is read from it while it "
                   "holds that code.")

    def test_a_rain_collector_code_with_no_collector_does_not_stop_the_driver(self, caplog):
        # Regression: bits 4 and 5 of 0x2B can hold 3, which has no collector,
        # and the name lookup raised KeyError at startup.
        station = bare_station()
        station.port = FakeEEPROMPort(make_eeprom(setup_bits=0x30))
        with caplog.at_level(logging.INFO, logger='vantagenext'):
            station._setup()
        assert station.rain_bucket_type == 3
        assert station.rain_bucket_size == 'unknown'
        said = [r for r in caplog.records if 'rain collector' in r.getMessage()]
        assert [(r.levelno, r.getMessage()) for r in said] == [(logging.ERROR, self.BUCKET_LINE)]
        # The rest of the setup was read all the same.
        assert station.archive_interval == 300 and station.rain_year_start == 10
        caplog.clear()
        # Rain is left out of what the station then decodes, and nothing else.
        packet = station._unpackLoopPacket(make_loop1(dayRain=100, outTemp=725)[:95])
        assert [k for k in packet if k.lower().endswith('rain') or k == 'rainRate'] == ['rain']
        assert packet['rain'] is None and packet['outTemp'] == 72.5
        record = station._unpackArchivePacket(make_archive_b(rain=3, outTemp=725))
        assert 'rain' not in record and 'rainRate' not in record
        assert record['outTemp'] == 72.5
        # Said once, at the setup: not again for any rain value of any packet
        # or record.
        for unused in range(50):
            station._unpackLoopPacket(make_loop1(dayRain=100)[:95])
        assert [r.getMessage() for r in caplog.records] == []

    @pytest.mark.parametrize('code, name', [(0, '0.01 inches'), (1, '0.2 mm'), (2, '0.1 mm')])
    def test_a_known_rain_collector_code_says_nothing(self, caplog, code, name):
        station = bare_station()
        station.port = FakeEEPROMPort(make_eeprom(setup_bits=code << 4))
        with caplog.at_level(logging.INFO, logger='vantagenext'):
            station._setup()
        assert (station.rain_bucket_type, station.rain_bucket_size) == (code, name)
        assert [r for r in caplog.records if 'rain collector' in r.getMessage()] == []

    def test_wind_cup_zero_reports_unknown(self):
        # Regression: wind cup bits of 0 (0xC3 holding no type) used to raise
        # KeyError and kill the driver.
        station = bare_station(_wind_cup_at=0xC3)
        station.port = FakeEEPROMPort(make_eeprom(wind_cup=0))
        assert station.wind_cup_type == 0
        assert station.wind_cup_size == 'unknown'


# ===============================================================================
#                            Configurator
# ===============================================================================

class TestConfigurator:

    def test_set_wind_cup_rejects_invalid_code(self, capsys):
        # Regression: an invalid code used to raise KeyError before validation.
        class StationStub:
            hardware_type = 16
            wind_cup_type = 3
            wind_cup_size = 'other'
        VantageNextConfigurator.set_wind_cup(StationStub(), 0, True)
        captured = capsys.readouterr()
        assert 'Invalid wind cup code 0' in captured.err


# ===============================================================================
#                            LOOP2 packet unpacking
# ===============================================================================

class TestUnpackLoop2Packet:

    def test_loop2_fields(self):
        station = bare_station()
        pkt = station._unpackLoopPacket(make_loop2(
            outTemp=725, dewpoint=55, heatindex=80, windchill=68, THSW=78,
            windSpeed2=55, windSpeed10=62, windGust10=9, altimeter=29921,
            pressure=29800, hourRain=10, rain24=250, dayRain=100)[:95])
        assert pkt['outTemp'] == pytest.approx(72.5)
        assert pkt['dewpoint'] == 55.0
        assert pkt['heatindex'] == 80.0
        assert pkt['windchill'] == 68.0
        assert pkt['THSW'] == 78.0
        # LOOP2 encodes the wind averages in tenths, unlike LOOP1.
        assert pkt['windSpeed2'] == pytest.approx(5.5)
        assert pkt['windSpeed10'] == pytest.approx(6.2)
        assert pkt['windGust10'] == 9.0
        assert pkt['altimeter'] == pytest.approx(29.921)
        assert pkt['pressure'] == pytest.approx(29.8)
        assert pkt['hourRain'] == pytest.approx(0.1)
        assert pkt['rain24'] == pytest.approx(2.5)

    def test_loop2_dashed_values(self):
        station = bare_station()
        pkt = station._unpackLoopPacket(make_loop2(
            dewpoint=255, windSpeed2=0xFFFF, windGust10=0xFFFF, dayRain=100)[:95])
        assert 'dewpoint' not in pkt
        assert 'windSpeed2' not in pkt
        assert 'windGust10' not in pkt

    def test_loop2_negative_one_degree_not_dashed(self):
        # The dash value for these signed fields is exactly 255; the old
        # `& 0xff` test also swallowed a legitimate -1 F reading.
        station = bare_station()
        pkt = station._unpackLoopPacket(make_loop2(
            dewpoint=-1, heatindex=-1, windchill=-1, THSW=-1, dayRain=100)[:95])
        assert pkt['dewpoint'] == -1.0
        assert pkt['heatindex'] == -1.0
        assert pkt['windchill'] == -1.0
        assert pkt['THSW'] == -1.0

    # Three LOOP2 packets from a real Vantage console, captured
    # 2026-11-22 with no ISS set up and then as it found one.  Bytes 18-25 are
    # windSpeed10, windSpeed2, windGust10 and windGustDir10.
    NO_ISS = bytes.fromhex(  # 21:40:44: 7FFF 7FFF 00FF FFFF
        '4c4f4f1401ff7f0000ff7fffff7fffffff7fff7fff7fff00ffffff7fff7fff00ffffffff00ff00ff00'
        '0000ffff7f0000ffff0200000000002000020002fdffeeff000000000000ff000612020817112f0102'
        '02ff7fff7fff7fff7fff7fff7f0a0dc235')
    ISS_FOUND = bytes.fromhex(  # 21:42:21: 7FFF 7FFF 0000 FFFF
        '4c4f4f1401ff7f9475a6023aff7f00ffb400ff7fff7f0000ffffff7fff7fff00ffffffff00ff00ff00'
        '0000ffff7f0000ffff0200000000002000020002fdffeeff8b7588759475ff02071202080111310102'
        '02ff7fff7fff7fff7fff7fff7f0a0dbeb3')
    ISS_FOUND_LATER = bytes.fromhex(  # 21:42:45: 7FFF 7FFF 0000 0168
        '4c4f4f1401ff7f9475a6023abc0200ffff7fff7fff7f00006801ff7fff7fff00ffffffff004600ff00'
        '0000ffff7f0000ffff0200000000002000020002fdffeeff8b7588759475ff02071202080111310102'
        '02ff7fff7fff7fff7fff7fff7f0a0dd190')

    def test_captured_packets_are_whole(self):
        for packet in (self.NO_ISS, self.ISS_FOUND, self.ISS_FOUND_LATER):
            assert len(packet) == 99
            assert vantagenext.crc16(packet) == 0

    def test_no_iss_wind_values_are_dashed(self):
        # Decoded as readings these were 3276.7 mph, 255 mph and 65535 degrees.
        pkt = bare_station()._unpackLoopPacket(self.NO_ISS[:95])
        for name in ('windSpeed10', 'windSpeed2', 'windGust10', 'windGustDir10'):
            assert name not in pkt

    def test_wind_values_after_the_iss_is_found(self):
        # The averages stay dashed for about a minute; the gust is a real 0,
        # and its direction is dashed at first, then sent as 360 with the gust
        # still 0.
        station = bare_station()
        pkt = station._unpackLoopPacket(self.ISS_FOUND[:95])
        assert 'windSpeed10' not in pkt
        assert 'windSpeed2' not in pkt
        assert pkt['windGust10'] == 0.0
        assert 'windGustDir10' not in pkt
        pkt = station._unpackLoopPacket(self.ISS_FOUND_LATER[:95])
        assert 'windSpeed10' not in pkt
        assert 'windSpeed2' not in pkt
        assert pkt['windGust10'] == 0.0
        assert pkt['windGustDir10'] == 0


# ===============================================================================
#                            Decode map details
# ===============================================================================

class TestLoopMapDetails:

    def decode(self, name, raw, packet_type=0):
        return vantagenext._loop_map[name]({name: raw, 'packet_type': packet_type}, name)

    def test_wind_dir(self):
        assert self.decode('windDir', 180) == 180.0
        assert self.decode('windDir', 360) == 0.0  # 360 means north
        assert self.decode('windDir', 0) is None   # 0 means dashed
        assert self.decode('windDir', 0x7fff) is None
        # Not a direction, so no reading.
        for raw in (361, 0xFFFF):
            for packet_type in (0, 1):
                assert self.decode('windDir', raw, packet_type) is None

    def test_cons_battery_voltage(self):
        assert self.decode('consBatteryVoltage', 512) == pytest.approx(3.0)

    def test_wind_gust10(self):
        # Whole mph in a 16-bit field.  A console with no ISS sends 0x00FF,
        # and 0xFFFF is dashed too (an older decoder let it through as 65535
        # mph).
        assert self.decode('windGust10', 254, packet_type=1) == 254.0
        assert self.decode('windGust10', 0xFF, packet_type=1) is None
        assert self.decode('windGust10', 0xFFFF, packet_type=1) is None

    def test_wind_gust_dir10(self):
        assert self.decode('windGustDir10', 90, packet_type=1) == 90.0
        assert self.decode('windGustDir10', 360, packet_type=1) == 0
        for dash in (0, 361, 0x7FFF, 0xFFFF):
            assert self.decode('windGustDir10', dash, packet_type=1) is None

    def test_loop2_wind_averages(self):
        for name in ('windSpeed10', 'windSpeed2'):
            assert self.decode(name, 55, packet_type=1) == pytest.approx(5.5)
            assert self.decode(name, 0x7FFF, packet_type=1) is None
            assert self.decode(name, 0xFFFF, packet_type=1) is None

    def test_extra_temp_offset_and_dash(self):
        assert self.decode('extraTemp1', 90) == 0.0
        assert self.decode('extraTemp1', 160) == 70.0
        assert self.decode('extraTemp1', 0xFF) is None

    def test_uv_and_radiation(self):
        assert self.decode('UV', 25) == pytest.approx(2.5)
        assert self.decode('UV', 0xFF) is None
        assert self.decode('radiation', 700) == 700.0
        assert self.decode('radiation', 0x7fff) is None

    def test_barometer_zero_is_none(self):
        assert self.decode('barometer', 0) is None

    def test_storm_start_date(self):
        # 2026-07-10: day in bits 7-11, month in the top 4 bits, year-2000 in
        # the low 7 bits.
        raw = 26 | (10 << 7) | (7 << 12)
        expected = int(datetime.datetime(2026, 7, 10).timestamp())
        assert self.decode('stormStart', raw) == expected
        assert self.decode('stormStart', 0xFFFF) is None

    def test_leaf_wet_3_and_4_always_none(self):
        # Davis says leafWet3/4 are not supported and must be ignored.
        assert self.decode('leafWet3', 25) is None
        assert self.decode('leafWet4', 25) is None


class TestArchiveMapDetails:

    def decode(self, name, raw):
        return vantagenext._archive_map[name]({name: raw}, name)

    def test_out_temp_sentinels(self):
        assert self.decode('outTemp', 725) == pytest.approx(72.5)
        assert self.decode('outTemp', 0x7fff) is None
        assert self.decode('highOutTemp', 725) == pytest.approx(72.5)
        assert self.decode('highOutTemp', -32768) is None
        assert self.decode('lowOutTemp', 725) == pytest.approx(72.5)
        assert self.decode('lowOutTemp', 0x7fff) is None

    def test_et(self):
        assert self.decode('ET', 5) == pytest.approx(0.005)

    def test_wind_dir_sectors(self):
        assert self.decode('windDir', 4) == 90.0  # sectors of 22.5 degrees
        assert self.decode('windDir', 0xFF) is None
        # A compass point is 0-15: anything else is no reading, not 360 to
        # 5,715 degrees.
        for name in ('windDir', 'windGustDir'):
            assert self.decode(name, 0) == 0.0
            assert self.decode(name, 15) == 337.5
            for raw in (16, 25, 0xFE, 0xFF):
                assert self.decode(name, raw) is None

    def test_wind_samples_zero_is_none(self):
        assert self.decode('wind_samples', 0) is None
        assert self.decode('wind_samples', 100) == 100.0


# ===============================================================================
#                            Utility functions
# ===============================================================================

class TestRxCheck:

    def test_model_2(self):
        # VP2: expected packets = 960 * interval / (41 + iss_id - 1).
        assert vantagenext._rxcheck(2, 5, 1, 100) == pytest.approx(100.0 * 100 / (960.0 * 5 / 41))

    def test_model_1(self):
        expected = float(5 * 60) / 2.5 - float(5 * 60) / 50.0
        assert vantagenext._rxcheck(1, 5, 1, 100) == pytest.approx(100.0 * 100 / expected)

    def test_clamped_at_100(self):
        assert vantagenext._rxcheck(2, 5, 1, 100000) == 100.0

    def test_unknown_model(self):
        assert vantagenext._rxcheck(3, 5, 1, 100) is None


class TestHardwareName:

    def test_names(self):
        assert bare_station(hardware_type=16, model_type=1).hardware_name == 'Vantage Pro'
        assert bare_station(hardware_type=16, model_type=2).hardware_name == 'Vantage Pro2'
        assert bare_station(hardware_type=17).hardware_name == 'Vantage Vue'
        with pytest.raises(weewx.UnsupportedFeature):
            bare_station(hardware_type=99).hardware_name


class TestPortFactory:

    def test_serial(self):
        port = VantageNext._port_factory({'type': 'serial', 'port': '/dev/vantage',
                                          'baudrate': '19200', 'timeout': '4'})
        assert isinstance(port, vantagenext.SerialWrapper)
        assert port.port == '/dev/vantage'
        assert port.baudrate == 19200
        assert port.timeout == 5.0          # the configured 4 is raised to MIN_READ_TIMEOUT

    def test_ethernet(self):
        port = VantageNext._port_factory({'type': 'ethernet', 'host': '1.2.3.4',
                                          'tcp_port': '22222', 'tcp_send_delay': '0.5'})
        assert isinstance(port, vantagenext.EthernetWrapper)
        assert port.host == '1.2.3.4'
        assert port.port == 22222

    def test_default_is_serial(self):
        port = VantageNext._port_factory({'port': '/dev/vantage'})
        assert isinstance(port, vantagenext.SerialWrapper)

    def test_connection_type_keyword(self):
        # The __main__ utility and the class docstring use connection_type;
        # weewx.conf uses type.  Both must work.
        port = VantageNext._port_factory({'connection_type': 'serial',
                                          'port': '/dev/vantage'})
        assert isinstance(port, vantagenext.SerialWrapper)

    def test_unknown_type_raises(self):
        with pytest.raises(weewx.UnsupportedFeature):
            VantageNext._port_factory({'type': 'carrier_pigeon'})

    def test_an_ethernet_ports_options_are_logged_with_where_they_came_from(self, caplog):
        with caplog.at_level(logging.INFO, logger='vantagenext'):
            VantageNext._port_factory({'type': 'ethernet', 'host': '1.2.3.4', 'timeout': '4',
                                       'tcp_send_delay': '1', 'command_delay': '0.25'})
        assert [r.getMessage() for r in caplog.records] == [
            'type               : ethernet (weewx.conf)',
            'host               : 1.2.3.4 (weewx.conf)',
            'tcp_port           : 22222 (default)',
            'tcp_send_delay     : 1.0 s (weewx.conf)',
            "timeout            : 5.0 s (weewx.conf says 4.0 s; raised to 5.0 s, the least a "
            "read waits with this driver)",
            'wait_before_retry  : 1.2 s (default)',
            'command_delay      : 0.25 s (weewx.conf)',
        ]

    @pytest.mark.parametrize('vp_dict, source', [
        ({'port': '/dev/vantage'}, 'default'),
        ({'connection_type': 'serial', 'port': '/dev/vantage'}, 'weewx.conf'),
    ])
    def test_the_connection_types_source_counts_either_keyword(self, caplog, vp_dict, source):
        with caplog.at_level(logging.INFO, logger='vantagenext'):
            VantageNext._port_factory(vp_dict)
        assert caplog.records[0].getMessage() == 'type               : serial (%s)' % source


class Terminate(Exception):
    """Stand-in for weewxd's Terminate, which its SIGTERM handler raises on
    the main thread.  weewxd runs as __main__, so the real class cannot be
    imported; what matters is that it is not a WeeWxIOError or OSError."""


class _ClosableStub:
    """Stands in for the underlying serial_port/socket in closePort tests."""

    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True

    def shutdown(self, how):
        pass


class TestClosePortShutdown:
    """closePort must swallow only I/O failures from the goodbye write --
    never weewxd's Terminate (or KeyboardInterrupt/SystemExit), or weewx
    could not shut down when SIGTERM lands during a close."""

    @staticmethod
    def _wrappers():
        serial = VantageNext._port_factory({'type': 'serial', 'port': '/dev/vantage'})
        serial.serial_port = _ClosableStub()
        ethernet = VantageNext._port_factory({'type': 'ethernet', 'host': '1.2.3.4'})
        ethernet.socket = _ClosableStub()
        return serial, ethernet

    @staticmethod
    def _raiser(exc):
        def write(data):
            raise exc
        return write

    @pytest.mark.parametrize('exc', [weewx.WeeWxIOError('boom'), OSError('boom')])
    def test_io_error_swallowed_and_port_closed(self, monkeypatch, exc):
        for wrapper in self._wrappers():
            monkeypatch.setattr(wrapper, 'write', self._raiser(exc))
            wrapper.closePort()
            underlying = getattr(wrapper, 'serial_port', None) or wrapper.socket
            assert underlying.closed

    @pytest.mark.parametrize('exc_class', [Terminate, KeyboardInterrupt, SystemExit])
    def test_shutdown_exceptions_propagate(self, monkeypatch, exc_class):
        for wrapper in self._wrappers():
            monkeypatch.setattr(wrapper, 'write', self._raiser(exc_class('stop')))
            with pytest.raises(exc_class):
                wrapper.closePort()

    def test_a_socket_the_peer_has_reset_is_still_closed(self):
        # shutdown() on a reset connection raises ENOTCONN.
        unused_serial, ethernet = self._wrappers()

        def not_connected(how):
            raise OSError(107, 'Transport endpoint is not connected')
        ethernet.socket.shutdown = not_connected
        ethernet.write = self._raiser(OSError(32, 'Broken pipe'))
        ethernet.closePort()
        assert ethernet.socket.closed


class _ConnectStub(_ClosableStub):
    """A socket whose connect raises what it is given."""

    def __init__(self, error):
        super().__init__()
        self.error = error

    def settimeout(self, secs):
        pass

    def connect(self, address):
        raise self.error


class TestEthernetOpenPort:
    """A socket whose connect fails is closed: the reopen loop calls openPort
    every REOPEN_WAIT seconds while the logger cannot be reached.  It logs its
    own failures, so with reopening=True openPort logs none."""

    def _wrapper(self, monkeypatch, error):
        import socket
        made = []

        def make(*args):
            made.append(_ConnectStub(error))
            return made[-1]
        monkeypatch.setattr(socket, 'socket', make)
        return VantageNext._port_factory({'type': 'ethernet', 'host': '192.0.2.1'}), made

    @pytest.mark.parametrize('reopening', [False, True])
    @pytest.mark.parametrize('error', [ConnectionRefusedError(111, 'Connection refused'),
                                       TimeoutError('timed out'),
                                       # What a reopen met on 2026-11-13, the network down.
                                       socket.gaierror(-3, 'Temporary failure in name resolution')])
    def test_a_failed_connect_closes_its_socket(self, monkeypatch, caplog, error, reopening):
        wrapper, made = self._wrapper(monkeypatch, error)
        with caplog.at_level(logging.INFO), pytest.raises(weewx.WeeWxIOError):
            wrapper.openPort(reopening=reopening)
        assert len(made) == 1 and made[0].closed
        assert not hasattr(wrapper, 'socket')
        logged = [r.getMessage() for r in caplog.records]
        assert logged == ([] if reopening else
                          ['Socket error while opening port 22222 to ethernet host 192.0.2.1.'])

    @pytest.mark.parametrize('reopening', [False, True])
    @pytest.mark.parametrize('exc_class', [Terminate, KeyboardInterrupt])
    def test_a_shutdown_during_connect_closes_it_and_passes_through(self, monkeypatch, exc_class,
                                                                    reopening):
        wrapper, made = self._wrapper(monkeypatch, exc_class('stop'))
        with pytest.raises(exc_class):
            wrapper.openPort(reopening=reopening)
        assert made[0].closed


class TestSerialOpenPort:
    """The boot retry (a /dev/vantage link not there yet) is for startup.  The
    reopen loop does its own retrying, so with reopening=True a port that will
    not open raises at once, with no sleep and no line."""

    MISSING = '/nonexistent/vantage-test-port'

    def _open(self, monkeypatch, caplog, **kwargs):
        import serial
        sleeps = []
        monkeypatch.setattr(vantagenext.time, 'sleep', sleeps.append)
        wrapper = vantagenext.SerialWrapper(self.MISSING, 19200, 4.5, 1.2, 0.5)
        with caplog.at_level(logging.INFO), pytest.raises(serial.SerialException):
            wrapper.openPort(**kwargs)
        return sleeps, [r.getMessage() for r in caplog.records]

    def test_reopening_raises_at_once(self, monkeypatch, caplog):
        assert self._open(monkeypatch, caplog, reopening=True) == ([], [])

    def test_otherwise_it_waits_five_seconds_and_tries_once_more(self, monkeypatch, caplog):
        assert self._open(monkeypatch, caplog) == (
            [5], ['Could not open serial port %s, sleeping 5s and trying again.' % self.MISSING])


class _ReopenPort:
    """Records closePort and openPort (and, apart, each openPort's reopening
    argument); each scripted error is raised by the call it is given to, in
    turn.  Given a _Monotonic, each call also takes the time it is given."""

    stamped = False

    def __init__(self, open_errors=(), close_error=None, clock=None,
                 close_secs=0.0, fail_secs=0.0, open_secs=0.0):
        self.calls = []
        self.open_reopening = []
        self.open_errors = list(open_errors)
        self.close_error = close_error
        self.clock = clock
        self.close_secs, self.fail_secs, self.open_secs = close_secs, fail_secs, open_secs

    def _take(self, secs):
        if self.clock is not None:
            self.clock.now += secs

    def batches_failed(self):
        pass

    def closePort(self):
        self.calls.append('close')
        self._take(self.close_secs)
        if self.close_error:
            raise self.close_error

    def openPort(self, reopening=False):
        self.calls.append('open')
        self.open_reopening.append(reopening)
        if self.open_errors:
            self._take(self.fail_secs)
            raise self.open_errors.pop(0)
        self._take(self.open_secs)


class _Monotonic:
    """Stands in for vantagenext._monotonic; time.sleep advances it."""

    def __init__(self, monkeypatch):
        self.now = 1000.0
        self.sleeps = []
        monkeypatch.setattr(vantagenext, '_monotonic', lambda: self.now)
        monkeypatch.setattr(vantagenext.time, 'sleep', self.sleep)

    def sleep(self, secs):
        self.sleeps.append(secs)
        self.now += secs


def _play_batches(station, script):
    """genDavisLoopPackets plays `script`, one entry per batch: a list of
    packets (a batch that ends, as a short read ends one) or an exception (a
    batch that fails)."""
    batches = iter(script)

    def batch(N=1):
        item = next(batches)
        if isinstance(item, Exception):
            raise item
        yield from item
    station.genDavisLoopPackets = batch


class TestReopenPort:
    """Five LOOP batches failing in a row close the port and open it again,
    until it opens: retrying on a dead port (a WeatherLinkIP connection the
    logger has dropped) never recovers it."""

    FAIL = weewx.WakeupError('Unable to wake up Vantage console')

    def test_four_failed_batches_leave_the_port_alone(self):
        station = bare_station(port=_ReopenPort())
        _play_batches(station, [self.FAIL] * 4 + [['packet']])
        assert next(station.genLoopPackets()) == 'packet'
        assert station.port.calls == []

    def test_five_reopen_the_port_and_the_packets_resume(self, caplog):
        station = bare_station(port=_ReopenPort())
        _play_batches(station, [self.FAIL] * 5 + [['packet']])
        with caplog.at_level(logging.INFO):
            assert next(station.genLoopPackets()) == 'packet'
        assert station.port.calls == ['close', 'open']
        lines = [r.getMessage() for r in caplog.records]
        assert [line for line in lines if line.startswith('genLoopPackets')] == \
            ['genLoopPackets: Error: Unable to wake up Vantage console. (try %d)' % n for n in range(1, 6)]
        assert '5 LOOP batches in a row failed; closing the port and opening it again.' in lines
        assert lines[-1] == 'The port is open again.'

    def test_a_batch_that_ends_starts_the_count_over(self):
        station = bare_station(port=_ReopenPort())
        _play_batches(station, [self.FAIL] * 4 + [[]] + [self.FAIL] * 4 + [['packet']])
        assert next(station.genLoopPackets()) == 'packet'
        assert station.port.calls == []

    def test_a_close_that_fails_still_opens(self):
        station = bare_station(port=_ReopenPort(close_error=OSError(107, 'not connected')))
        _play_batches(station, [self.FAIL] * 5 + [['packet']])
        assert next(station.genLoopPackets()) == 'packet'
        assert station.port.calls == ['close', 'open']

    def test_a_port_that_will_not_open_is_tried_again_until_it_does(self, monkeypatch, caplog):
        import serial
        clock = _Monotonic(monkeypatch)
        station = bare_station(port=_ReopenPort(open_errors=[
            weewx.WeeWxIOError('Connection refused'), serial.SerialException('no such device')]))
        _play_batches(station, [self.FAIL] * 5 + [['packet']])
        with caplog.at_level(logging.INFO):
            assert next(station.genLoopPackets()) == 'packet'
        assert station.port.calls == ['close', 'open', 'open', 'open']
        assert station.port.open_reopening == [True, True, True]
        assert clock.sleeps == [VantageNext.REOPEN_WAIT] * 2 == [5, 5]
        lines = [r.getMessage() for r in caplog.records]
        # The second failure is 5 s after the first, so only the first is logged.
        assert [line for line in lines if line.startswith('Could not open')] == \
            ['Could not open the port again: Connection refused.  Trying again in 5 seconds.']
        assert lines[-1] == 'The port is open again.  It took 3 tries over 10 seconds.'

    def test_a_failing_reopen_is_logged_first_and_then_once_a_minute(self, monkeypatch, caplog):
        # A close takes 0.5 s, a failed open 3 s (a host that does not answer
        # ARP) and the open that works 0.1 s, so a cycle is 8 s and the tries
        # and the time do not move together.  The 26 failures fall at 3.5 +
        # 8k s from the start: tries 1, 9, 17 and 25 (3.5, 67.5, 131.5 and
        # 195.5 s) are each the first 60 s or more after the line before.
        # Counting tries (every 12th), timing from the first failure (tries 1,
        # 9, 16, 24) or logging the change of error at try 12 all fail here.
        import time as time_module
        clock = _Monotonic(monkeypatch)
        # Each error names its try, so the test sees which tries were logged.
        errors = [weewx.WeeWxIOError('%s #%d' % ('No route to host' if n < 12 else 'Connection refused', n))
                  for n in range(1, 27)]
        station = bare_station(port=_ReopenPort(open_errors=errors, clock=clock,
                                                close_secs=0.5, fail_secs=3.0, open_secs=0.1))
        # The wall clock keeps pace with the fake one, but is set an hour back
        # from 60 s to 140 s into the reopen and forward again after: a rule
        # that read it would miss the lines at tries 9 and 17.  Only the
        # monotonic clock may count.
        wall_start = time_module.time()

        def wall():
            into = clock.now - 1000.0
            return wall_start + into - (3600 if 60 <= into < 140 else 0)
        monkeypatch.setattr(vantagenext.time, 'time', wall)
        _play_batches(station, [self.FAIL] * 5 + [['packet']])
        with caplog.at_level(logging.INFO):
            assert next(station.genLoopPackets()) == 'packet'
        assert len(station.port.open_reopening) == 27
        lines = [r.getMessage() for r in caplog.records]
        failures = [line for line in lines if line.startswith('Could not open')]
        assert failures == [
            'Could not open the port again: %s.  Trying again in 5 seconds.' % error
            for error in ('No route to host #1', 'No route to host #9',
                          'Connection refused #17', 'Connection refused #25')]
        # Measured from before the close: 208.6 s.  From after it, 208.1;
        # from the first failure, 205.1.
        assert lines[-1] == 'The port is open again.  It took 27 tries over 209 seconds.'

    def test_batches_that_fail_at_once_are_reopened_once_in_five_seconds(self, monkeypatch, caplog):
        # A console that answers the open and fails every batch at once (it
        # does not acknowledge the LOOP request).  Nothing else in the cycle
        # waits, so the reopen does: not sooner than REOPEN_WAIT after the
        # last one SUCCEEDED.  A close takes 0.5 s and an open 0.1 s, so a
        # wait timed from the reopen's start would be 4.4 s.
        clock = _Monotonic(monkeypatch)
        station = bare_station(port=_ReopenPort(clock=clock, close_secs=0.5, open_secs=0.1))
        _play_batches(station, [self.FAIL] * 15 + [['packet']])
        with caplog.at_level(logging.INFO):
            assert next(station.genLoopPackets()) == 'packet'
        assert station.port.calls == ['close', 'open'] * 3
        # The first reopen is at once; each later one 5 s after the last.
        assert clock.sleeps == pytest.approx([5.0, 5.0])
        assert clock.now == pytest.approx(1000.0 + 3 * 0.6 + 2 * 5.0)
        lines = [r.getMessage() for r in caplog.records]
        assert lines.count('The port is open again.') == 3

    @pytest.mark.parametrize('later, waited', [(100.0, []), (5.0, []), (3.0, [2.0]), (0.0, [5.0])])
    def test_a_reopen_waits_only_what_is_left_of_the_five_seconds(self, monkeypatch, later, waited):
        clock = _Monotonic(monkeypatch)
        station = bare_station(port=_ReopenPort())
        _play_batches(station, [self.FAIL] * 5 + [['one']] + [self.FAIL] * 5 + [['two']])
        loop = station.genLoopPackets()
        assert next(loop) == 'one' and clock.sleeps == []
        clock.now += later                               # healthy running, for this long
        assert next(loop) == 'two'
        assert clock.sleeps == pytest.approx(waited)
        assert station.port.calls == ['close', 'open'] * 2

    def test_a_new_driver_object_reopens_at_once(self, monkeypatch):
        clock = _Monotonic(monkeypatch)
        for unused in range(2):
            station = bare_station(port=_ReopenPort())
            _play_batches(station, [self.FAIL] * 5 + [['packet']])
            assert next(station.genLoopPackets()) == 'packet'
        assert clock.sleeps == []

    @pytest.mark.parametrize('exc_class', [Terminate, KeyboardInterrupt, SystemExit])
    def test_a_shutdown_during_the_wait_passes_through(self, monkeypatch, exc_class):
        clock = _Monotonic(monkeypatch)
        station = bare_station(port=_ReopenPort())
        _play_batches(station, [self.FAIL] * 10)
        station._last_reopen_at = clock.now

        def stopped(secs):
            raise exc_class('stop')
        monkeypatch.setattr(vantagenext.time, 'sleep', stopped)
        with pytest.raises(exc_class):
            next(station.genLoopPackets())
        assert station.port.calls == []                  # stopped before the close

    @pytest.mark.parametrize('exc_class', [Terminate, KeyboardInterrupt, SystemExit])
    def test_shutdown_exceptions_pass_through(self, monkeypatch, exc_class):
        def swallowed(secs):
            raise AssertionError('%s was caught and the open retried' % exc_class.__name__)
        monkeypatch.setattr(vantagenext.time, 'sleep', swallowed)
        for where in ('open', 'close'):
            port = _ReopenPort(open_errors=[exc_class('stop')]) if where == 'open' \
                else _ReopenPort(close_error=exc_class('stop'))
            station = bare_station(port=port)
            _play_batches(station, [self.FAIL] * 5)
            with pytest.raises(exc_class):
                next(station.genLoopPackets())

    def test_a_connection_the_logger_resets_is_opened_again(self):
        # The real EthernetWrapper against a local server that resets the
        # first connection, as a WeatherLinkIP does when another client
        # connects, and answers on the second.
        import socket
        import threading
        server = socket.socket()
        server.bind(('127.0.0.1', 0))
        server.listen(2)
        packets = [make_loop1(outTemp=700), make_loop1(outTemp=710)]
        # The reset comes once the test's own openPort has returned: before
        # it, openPort itself can meet the reset (a race, not the case).
        opened = threading.Event()

        def serve():
            first, unused = server.accept()
            opened.wait(5)
            first.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
            first.close()                                    # an RST, not a FIN
            second, unused = server.accept()
            with second:
                while True:
                    data = second.recv(64)
                    if not data:
                        return
                    if data.startswith(b'LOOP'):
                        second.sendall(b'\x06' + b''.join(packets))
                    elif data == b'\n':
                        second.sendall(b'\n\r')
        threading.Thread(target=serve, daemon=True).start()
        port = vantagenext.EthernetWrapper(host='127.0.0.1', port=server.getsockname()[1],
                                           timeout=2.0, tcp_send_delay=0.0,
                                           wait_before_retry=0.0, command_delay=0)
        port.openPort()
        opened.set()
        station = bare_station(port=port, max_tries=2)
        got = []

        def consume():
            loop = station.genLoopPackets()
            got.extend(next(loop)['outTemp'] for unused in packets)
            loop.close()
        consumer = threading.Thread(target=consume, daemon=True)
        consumer.start()
        consumer.join(timeout=10)
        try:
            assert not consumer.is_alive(), 'still retrying on the reset connection'
            assert got == [pytest.approx(70.0), pytest.approx(71.0)]
        finally:
            port.closePort()
            server.close()



class TestMidnightGap:
    """No read waits less than MIN_READ_TIMEOUT, so the console's three-second
    silence after its own midnight (a gap between packets of 4.13-4.19 s, and
    on the night the clocks went back up to 4.46 s on the Envoys; 4.4 to 4.5 s
    on many nights behind a WeatherLinkIP) and its pauses of up to
    4.5 s in the minutes after are waited out; and the packet that ends the
    midnight silence logs the gap, and how long its read waited, once a
    night."""

    @pytest.mark.parametrize('kind, extra', [('serial', {'port': '/dev/vantage'}),
                                             ('ethernet', {'host': '1.2.3.4'})])
    @pytest.mark.parametrize('configured, expected', [(None, 5.0), ('3', 5.0), ('4', 5.0),
                                                      ('4.5', 5.0), ('5', 5.0), ('10', 10.0)])
    def test_the_read_timeout_is_never_under_the_minimum(self, kind, extra, configured, expected):
        vp_dict = dict(type=kind, **extra)
        if configured is not None:
            vp_dict['timeout'] = configured
        assert VantageNext._port_factory(vp_dict).timeout == expected

    def test_a_raised_timeout_is_said_at_startup_and_an_unset_one_is_not(self, caplog):
        with caplog.at_level(logging.INFO, logger='vantagenext'):
            VantageNext._port_factory({'type': 'serial', 'port': '/dev/vantage', 'timeout': '4'})
            VantageNext._port_factory({'type': 'serial', 'port': '/dev/vantage'})
            VantageNext._port_factory({'type': 'serial', 'port': '/dev/vantage', 'timeout': '4.5'})
            VantageNext._port_factory({'type': 'serial', 'port': '/dev/vantage', 'timeout': '6'})
        lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith('timeout ')]
        assert lines == [
            "timeout            : 5.0 s (weewx.conf says 4.0 s; raised to 5.0 s, the least a "
            "read waits with this driver)",
            'timeout            : 5.0 s (default)',
            "timeout            : 5.0 s (weewx.conf says 4.5 s; raised to 5.0 s, the least a "
            "read waits with this driver)",
            'timeout            : 6.0 s (weewx.conf)',
        ]

    def test_a_packet_with_no_known_packet_before_it_is_not_the_end_of_a_gap(self, caplog):
        # However long its read took.
        station = self._station((0, 0, 8), [3.1], gap=None)
        station.port = FakeLoopPort([make_loop1(outTemp=700)])
        with caplog.at_level(logging.INFO, logger='vantagenext'):
            station._get_packet()
        assert self._lines(caplog) == []

    def test_the_gap_inside_a_batch_is_logged_through_the_real_batch(self, caplog):
        station = self._station((23, 59, 56), [2.0, 2.0, 4.17], gap=None)
        station.port = FakeLoopPort([make_loop1(outTemp=700), make_loop1(outTemp=705),
                                     make_loop1(outTemp=710)])
        with caplog.at_level(logging.INFO, logger='vantagenext'):
            assert len(list(station.genDavisLoopPackets(3))) == 3
        assert self._lines(caplog) == ["LOOP gap 4.18 s across the console's midnight (the read "
                                       "waited 4.17 s of its 5.0 s timeout)."]

    def test_a_batch_first_packet_does_not_start_a_gap(self, caplog):
        # It is the console's answer to the command, off its cadence.
        station = self._station((23, 59, 58), [2.0, 4.17], gap=None)
        station.port = FakeLoopPort([make_loop1(outTemp=700), make_loop1(outTemp=705)])
        with caplog.at_level(logging.INFO, logger='vantagenext'):
            assert len(list(station.genDavisLoopPackets(2))) == 2
        assert self._lines(caplog) == []

    @pytest.mark.parametrize('pause, packets, truncated', [
        (2.0, 2, None),      # the normal cadence
        (4.48, 2, None),     # the longest gap across midnight (behind a WeatherLinkIP)
        (4.52, 2, None),     # the pauses that ended a 4.5 s read with part of a packet
        (4.75, 2, None),     # one quarter-second step more
        (5.02, 1, 60),       # past the floor: part of the packet, and the batch ends
        (6.0, 1, 0),         # the console still silent: nothing
    ])
    def test_a_console_that_pauses_is_waited_for_up_to_the_floor(self, monkeypatch, caplog,
                                                                  pause, packets, truncated):
        """The serial port the factory makes with no timeout configured, its
        real open, wake-up, LOOP request and reads, and the real batch,
        against a console that pauses between two packets.  Only pyserial is
        faked: by its rule, a read returns what has arrived by its start
        plus the timeout the port was opened with (the bytes of a packet
        arrive over 52 ms at 19,200 baud).  pyserial's own timing is not
        run: that takes a serial device and the real seconds."""
        import serial
        opened = []

        class FakeSerial:
            def __init__(self, port, baudrate, timeout):
                self.timeout, self.now, self.writes = timeout, 1000.0, []
                # What the console sends, each with the seconds from the
                # byte before it to its last byte.
                self.coming = [(0.0, b'\n\r'), (0.0, b'\x06'),
                               (0.1, make_loop1(outTemp=700)), (pause, make_loop1(outTemp=705))]
                opened.append(self)

            def write(self, data):
                self.writes.append(data)
                return len(data)

            def inWaiting(self):
                return 0

            def read(self, chars):
                wait, data = self.coming.pop(0)
                assert len(data) == chars
                if wait <= self.timeout:
                    self.now += wait
                    return data
                self.now += self.timeout
                arrived = int((self.timeout - (wait - 0.052)) / 0.052 * len(data))
                return data[:max(arrived, 0)]

        monkeypatch.setattr(serial, 'Serial', FakeSerial)
        wrapper = VantageNext._port_factory({'type': 'serial', 'port': '/dev/vantage'})
        wrapper.openPort()
        assert opened[0].timeout == wrapper.timeout     # the floor reaches pyserial
        station = bare_station(port=wrapper, _now=lambda: opened[0].now)
        with caplog.at_level(logging.INFO, logger='vantagenext'):
            got = list(station.genDavisLoopPackets(2))
        assert opened[0].writes == [b'\n', b'LOOP 2\n']
        assert [p['outTemp'] for p in got] == [70.0, 70.5][:packets]
        said = [r.getMessage() for r in caplog.records if 'get_packet' in r.getMessage()]
        assert said == ([] if truncated is None
                        else ['get_packet: Expected 99 chars; got %d. (1)' % truncated])

    def test_the_minimum_clears_the_longest_pause_measured_by_two_cadence_steps(self):
        # The record of the rule: 4.50 s is the longest pause a read has got
        # through (a console's pause in the minutes after its midnight).
        assert vantagenext.MIN_READ_TIMEOUT >= 4.50 + 2 * 0.25
        assert VantageNext.MIDNIGHT_GAP_REPORT > 2.25            # the slowest normal cadence
        before, after = VantageNext.MIDNIGHT_GAP_WINDOW
        assert before >= 10 + 2 and after >= 10 + 4.2             # a console up to 10 s off

    @staticmethod
    def _station(hhmmss, reads, day=(2026, 10, 10), gap=4.17):
        """A station whose first LOOP read starts at hhmmss and whose
        successive reads take the given seconds of host time (_now is asked
        twice per read).  The batch's packet before the first read's arrived
        `gap` seconds before that read's packet; None, it is the batch's
        first."""
        h, m, sec = hhmmss
        t = (datetime.datetime(*day) + datetime.timedelta(hours=h, minutes=m, seconds=sec)).timestamp()
        first_arrival = t + reads[0]
        times = []
        for secs in reads:
            times += [t, t + secs]
            t += secs + 0.01
        clock = itertools.chain(times, itertools.repeat(times[-1]))
        station = bare_station(_now=lambda: next(clock))
        if gap is not None:
            station._last_packet_at = first_arrival - gap
        return station

    @staticmethod
    def _lines(caplog):
        return [r.getMessage() for r in caplog.records if 'LOOP gap' in r.getMessage()]

    @pytest.mark.parametrize('gap, waited, hhmmss, logged', [
        (4.17, 4.17, (0, 0, 2), True),      # across the console's midnight, on an idle host
        (4.17, 3.34, (0, 0, 2), True),      # on a busy host the read starts late, the gap is the same
        (4.17, 2.90, (0, 0, 2), True),      # however late
        (2.0, 2.0, (0, 0, 2), False),       # an ordinary packet in the window
        (2.25, 2.25, (23, 59, 50), False),  # the slowest normal cadence
        (4.17, 4.17, (23, 59, 40), False),  # a long gap ending just outside the window
        (4.17, 4.17, (0, 0, 21), False),
        (4.17, 4.17, (12, 0, 0), False),    # a long gap at noon is not midnight's
    ])
    def test_the_packet_after_the_midnight_silence_logs_the_gap(self, caplog, gap, waited,
                                                                 hhmmss, logged):
        station = self._station(hhmmss, [waited], gap=gap)
        station.port = FakeLoopPort([make_loop1(outTemp=700)])
        with caplog.at_level(logging.INFO, logger='vantagenext'):
            station._get_packet()
        expected = ["LOOP gap %.2f s across the console's midnight (the read waited %.2f s of "
                    "its 5.0 s timeout)." % (gap, waited)]
        assert self._lines(caplog) == (expected if logged else [])

    def test_the_gap_is_logged_once_a_midnight(self, caplog):
        # The gap, then a slow packet after it: one line.
        station = self._station((0, 0, 2), [4.17, 3.4])
        station.port = FakeLoopPort([make_loop1(outTemp=700), make_loop1(outTemp=705)])
        with caplog.at_level(logging.INFO, logger='vantagenext'):
            station._get_packet()
            station._get_packet()
        assert len(self._lines(caplog)) == 1 and 'gap 4.17' in self._lines(caplog)[0]
        # The next midnight is logged again.
        station2 = self._station((0, 0, 2), [4.15], day=(2026, 10, 11), gap=4.15)
        station2._gap_logged_at = station._gap_logged_at
        station2.port = FakeLoopPort([make_loop1(outTemp=700)])
        with caplog.at_level(logging.INFO, logger='vantagenext'):
            station2._get_packet()
        assert len(self._lines(caplog)) == 2

    def test_a_packet_that_fails_its_crc_breaks_the_chain(self, caplog):
        # Neither it nor the packet after it is the end of a gap.
        corrupt = bytearray(make_loop1(outTemp=700))
        corrupt[10] ^= 0xFF
        station = self._station((0, 0, 2), [4.17, 4.17])
        station.port = FakeLoopPort([bytes(corrupt), make_loop1(outTemp=700)])
        with caplog.at_level(logging.INFO, logger='vantagenext'):
            with pytest.raises(weewx.CRCError):
                station._get_packet()
            station._get_packet()
        assert self._lines(caplog) == []

    def test_a_retried_read_is_not_the_end_of_a_gap(self, caplog):
        # Through the real batch: a read fails and is retried after
        # wait_before_retry; the gap to the packet the retry reads would count
        # the failure and the sleep, so none is measured.
        t = datetime.datetime(2026, 10, 10).timestamp()
        clock = iter([t, t + 2.0,              # the batch's first packet
                      t + 2.01, t + 4.01,      # a packet read as it arrived
                      t + 4.02,                # a read that fails...
                      t + 5.5, t + 7.5])       # ...and its retry, 3.49 s after the packet before
        station = bare_station(_now=lambda: next(clock))
        station.port = FakeLoopPort([make_loop1(outTemp=700), make_loop1(outTemp=705),
                                     weewx.WeeWxIOError('timed out'), make_loop1(outTemp=710)])
        with caplog.at_level(logging.INFO, logger='vantagenext'):
            assert len(list(station.genDavisLoopPackets(3))) == 3
        assert self._lines(caplog) == []

    @pytest.mark.parametrize('queued, waited', [(99, 0.0005), (40, 0.0005), (99, 0.5)])
    def test_a_packet_found_waiting_is_not_the_end_of_a_gap(self, caplog, queued, waited):
        # WeeWX spent 3.5 s on the packet before: this one, or part of it, was
        # already in the port, so when it arrived is not known -- however
        # long the read took (a busy host can be slow to read it).
        station = self._station((0, 0, 2), [waited], gap=3.5)
        station.port = FakeLoopPort([make_loop1(outTemp=700)])
        station.port.queued = queued
        with caplog.at_level(logging.INFO, logger='vantagenext'):
            station._get_packet()
        assert self._lines(caplog) == [] and station._last_packet_at is None

    def test_nor_is_the_packet_after_one_found_waiting(self, caplog):
        station = self._station((0, 0, 2), [0.5, 4.17], gap=2.0)
        station.port = FakeLoopPort([make_loop1(outTemp=700), make_loop1(outTemp=705)])
        station.port.queued = [99, 0]
        with caplog.at_level(logging.INFO, logger='vantagenext'):
            station._get_packet()
            station._get_packet()
        assert self._lines(caplog) == []

    @pytest.mark.parametrize('error', [OSError(5, 'Input/output error'),
                                       weewx.WeeWxIOError('no answer')])
    def test_a_queue_that_cannot_be_asked_leaves_the_arrival_unknown(self, caplog, error):
        station = self._station((0, 0, 2), [4.17], gap=4.17)
        station.port = FakeLoopPort([make_loop1(outTemp=700)])
        station.port.queued = error
        with caplog.at_level(logging.INFO, logger='vantagenext'):
            assert station._get_packet()['outTemp'] == pytest.approx(70.0)
        assert self._lines(caplog) == [] and station._last_packet_at is None

    def test_the_port_is_asked_what_is_waiting_before_the_read(self):
        # After it, the answer would be about the packet after this one.
        station = self._station((0, 0, 2), [2.0])
        station.port = FakeLoopPort([make_loop1(outTemp=700)])
        station._get_packet()
        assert station.port.calls == ['queued_bytes', 'read']

    def test_a_packet_read_as_it_arrives_is_the_end_of_a_gap_however_short_the_wait(self, caplog):
        # The read waited 6 ms for the end of the packet: its arrival is known.
        station = self._station((0, 0, 2), [0.006], gap=4.16)
        station.port = FakeLoopPort([make_loop1(outTemp=700)])
        with caplog.at_level(logging.INFO, logger='vantagenext'):
            station._get_packet()
        assert self._lines(caplog) == ["LOOP gap 4.16 s across the console's midnight (the read "
                                       "waited 0.01 s of its 5.0 s timeout)."]

    def test_the_line_names_the_timeout_in_force(self, caplog):
        station = self._station((0, 0, 2), [4.17])
        station.port = FakeLoopPort([make_loop1(outTemp=700)])
        station.port.timeout = 10.0
        with caplog.at_level(logging.INFO, logger='vantagenext'):
            station._get_packet()
        assert self._lines(caplog) == ["LOOP gap 4.17 s across the console's midnight (the read "
                                       "waited 4.17 s of its 10.0 s timeout)."]

    @pytest.mark.parametrize('day, first_hour, hours', [
        ((2026, 9, 6), 1, 23),     # Chile springs forward at midnight: the day begins at 01:00
        ((2026, 4, 4), 0, 25),     # and falls back at midnight: its last hour runs twice
    ])
    def test_the_window_follows_the_days_boundaries_where_the_time_change_is_at_midnight(
            self, caplog, day, first_hour, hours):
        import os
        import time as _time
        saved = os.environ.get('TZ')
        os.environ['TZ'] = 'America/Santiago'
        _time.tzset()
        try:
            start = _time.mktime(day + (0, 0, 0, 0, 0, -1))
            end = _time.mktime((day[0], day[1], day[2] + 1, 0, 0, 0, 0, 0, -1))
            assert _time.localtime(start).tm_hour == first_hour and (end - start) / 3600 == hours
            # Both sides of both boundaries: the one that begins the odd day
            # (on the spring night, the instant 23:59:59 -> 01:00:00) and the
            # one that ends it.  A 4.17 s gap is logged only if its packet
            # arrives inside the window.
            for boundary in (start, end):
                for offset, logged in [(5, True), (24.9, True), (25, False), (3600, False),
                                       (-20, False), (-14.9, True), (-0.5, True)]:
                    t0 = boundary + offset
                    clock = iter([t0 - 4.17, t0])
                    station = bare_station(_now=lambda: next(clock), _last_packet_at=t0 - 4.17)
                    station.port = FakeLoopPort([make_loop1(outTemp=700)])
                    caplog.clear()
                    with caplog.at_level(logging.INFO, logger='vantagenext'):
                        station._get_packet()
                    assert bool(self._lines(caplog)) == logged, (offset, _time.strftime(
                        '%Y-%m-%d %H:%M:%S %Z', _time.localtime(t0)))
        finally:
            if saved is None:
                del os.environ['TZ']
            else:
                os.environ['TZ'] = saved
            _time.tzset()
