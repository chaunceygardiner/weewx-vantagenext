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
"""Tests for the weectl-device configurator, the conf editor, and the
service's loop-gust bookkeeping.  The station is stubbed: these tests cover
the option parsing, validation, and dispatch ABOVE the console protocol
(which test_protocol.py covers)."""

import datetime
import optparse
import struct
import types

import pytest
import weewx

from common import (ACK, WAKE, ClockConsole, FakeClock, ScriptedAdvantage, ScriptedWrapper,
                    bare_station, clock_station)

import vantagenext
from vantagenext import (VantageNextConfEditor, VantageNextConfigurator,
                         VantageNextService)


class RecordingStation:
    """Records configurator-driven calls instead of talking to a console."""

    hardware_type = 16

    def __init__(self, transmitters=None, retransmit_channel=0):
        self.calls = []
        self.transmitters = transmitters or [
            {'transmitter_type': 'iss', 'repeater': None, 'listen': 'active',
             'retransmit': 'N'}] + [
            {'transmitter_type': 'none', 'repeater': None, 'listen': 'inactive',
             'retransmit': 'N'} for _ in range(7)]
        self.retransmit_channel = retransmit_channel

    def __getattr__(self, name):
        if name.startswith('set'):
            def record(*args):
                self.calls.append((name,) + args)
            return record
        raise AttributeError(name)

    def getStnTransmitters(self):
        return self.transmitters

    def _getEEPROM_value(self, offset, v_format='B'):
        assert offset == 0x18
        # 0x18 (RE_TRANSMIT_TX) holds the retransmit ID number (0 = off).
        return (self.retransmit_channel,)


class TestSetOffset:

    def test_wind_dir(self):
        station = RecordingStation()
        VantageNextConfigurator.set_offset(station, 'windDir,-30', True)
        assert station.calls == [('setCalibrationWindDir', -30)]

    def test_wind_dir_out_of_range(self, capsys):
        station = RecordingStation()
        VantageNextConfigurator.set_offset(station, 'windDir,400', True)
        assert station.calls == []
        assert 'out of range' in capsys.readouterr().err

    def test_temperature(self):
        station = RecordingStation()
        VantageNextConfigurator.set_offset(station, 'outTemp,1.5', True)
        assert station.calls == [('setCalibrationTemp', 'outTemp', 1.5)]

    def test_temperature_out_of_range(self, capsys):
        station = RecordingStation()
        VantageNextConfigurator.set_offset(station, 'outTemp,13.0', True)
        assert station.calls == []
        assert 'out of range' in capsys.readouterr().err

    def test_humidity(self):
        station = RecordingStation()
        VantageNextConfigurator.set_offset(station, 'outHumid,5', True)
        assert station.calls == [('setCalibrationHumid', 'outHumid', 5)]

    def test_negative_humidity(self):
        # Regression: setCalibrationHumid accepts -100..100, but the old
        # range check here rejected anything below 0 (needed when a sensor
        # reads high).
        station = RecordingStation()
        VantageNextConfigurator.set_offset(station, 'outHumid,-5', True)
        assert station.calls == [('setCalibrationHumid', 'outHumid', -5)]

    def test_humidity_out_of_range(self, capsys):
        station = RecordingStation()
        VantageNextConfigurator.set_offset(station, 'outHumid,-101', True)
        assert station.calls == []
        assert 'out of range' in capsys.readouterr().err

    def test_unknown_variable(self, capsys):
        station = RecordingStation()
        VantageNextConfigurator.set_offset(station, 'bogus,5', True)
        assert station.calls == []
        assert 'Unknown variable' in capsys.readouterr().err


class TestSetRetransmit:

    def test_off(self):
        station = RecordingStation()
        VantageNextConfigurator.set_retransmit(station, 'OFF', True)
        assert station.calls == [('setRetransmit', 0)]

    def test_on_with_free_channel(self):
        station = RecordingStation()
        VantageNextConfigurator.set_retransmit(station, 'on,3', True)
        assert station.calls == [('setRetransmit', 3)]

    def test_on_with_busy_channel(self, capsys):
        station = RecordingStation()
        VantageNextConfigurator.set_retransmit(station, 'on,1', True)
        assert station.calls == []
        assert 'in use' in capsys.readouterr().out

    def test_on_channel_out_of_range(self, capsys):
        station = RecordingStation()
        VantageNextConfigurator.set_retransmit(station, 'on,9', True)
        assert station.calls == []
        assert 'out of range' in capsys.readouterr().out

    def test_on_picks_first_free_channel(self):
        station = RecordingStation()
        VantageNextConfigurator.set_retransmit(station, 'ON', True)
        assert station.calls == [('setRetransmit', 2)]

    def test_on_all_channels_busy(self, capsys):
        busy = [{'transmitter_type': 'iss', 'repeater': None, 'listen': 'active',
                 'retransmit': 'N'} for _ in range(8)]
        station = RecordingStation(transmitters=busy)
        VantageNextConfigurator.set_retransmit(station, 'ON', True)
        assert station.calls == []
        assert "can't be enabled" in capsys.readouterr().out

    def test_unrecognized_command(self, capsys):
        station = RecordingStation()
        VantageNextConfigurator.set_retransmit(station, 'MAYBE', True)
        assert station.calls == []
        assert 'Unrecognized' in capsys.readouterr().out


class TestSetBucket:

    @staticmethod
    def station(code, name):
        station = RecordingStation()
        station.rain_bucket_type, station.rain_bucket_size = code, name
        return station

    def test_a_console_with_a_code_of_no_collector_is_put_right(self, capsys):
        # As _setup leaves a station whose console holds 3.
        station = self.station(3, 'unknown')
        VantageNextConfigurator.set_bucket(station, 0, True)
        assert station.calls == [('setBucketType', 0)]
        assert capsys.readouterr().out.startswith(
            'Old rain bucket type is 3 (unknown), new one is 0 (0.01 inches).\n')

    def test_the_same_code_is_nothing_done(self, capsys):
        station = self.station(1, '0.2 mm')
        VantageNextConfigurator.set_bucket(station, 1, True)
        assert station.calls == []
        assert 'Nothing done.' in capsys.readouterr().out

    @pytest.mark.parametrize('code', [3, 7, -1])
    def test_a_new_code_of_no_collector_reaches_the_drivers_own_refusal(self, capsys, code):
        # The name printed for it is not what refuses it: setBucketType is,
        # with "Invalid bucket code" (a fake here, which records the call).
        station = self.station(0, '0.01 inches')
        VantageNextConfigurator.set_bucket(station, code, True)
        assert station.calls == [('setBucketType', code)]
        assert ('new one is %d (unknown).' % code) in capsys.readouterr().out


class TestSetTransmitterType:

    def test_iss_channel(self):
        station = RecordingStation()
        VantageNextConfigurator.set_transmitter_type(station, '4,0', True)
        assert station.calls == [('setTransmitterType', 4, 0, None, None, None)]

    def test_temp_hum_with_repeater(self):
        station = RecordingStation()
        VantageNextConfigurator.set_transmitter_type(station, '5,3,2,4,B', True)
        assert station.calls == [('setTransmitterType', 5, 3, 2, 4, 'B')]

    def test_repeater_zero_means_none(self):
        station = RecordingStation()
        VantageNextConfigurator.set_transmitter_type(station, '5,3,2,4,0', True)
        assert station.calls == [('setTransmitterType', 5, 3, 2, 4, None)]

    def test_retransmit_collision(self, capsys):
        station = RecordingStation(retransmit_channel=4)
        VantageNextConfigurator.set_transmitter_type(station, '4,0', True)
        assert station.calls == []
        assert 'retransmit channel' in capsys.readouterr().out

    def test_retransmit_collision_channel_3(self, capsys):
        # 0x18 holds the retransmit ID number, so retransmit on channel 3
        # must protect channel 3 itself...
        station = RecordingStation(retransmit_channel=3)
        VantageNextConfigurator.set_transmitter_type(station, '3,0', True)
        assert station.calls == []
        assert 'retransmit channel' in capsys.readouterr().out

    def test_no_false_retransmit_collision(self):
        # ...and must not block any other channel.
        station = RecordingStation(retransmit_channel=3)
        VantageNextConfigurator.set_transmitter_type(station, '4,0', True)
        assert station.calls == [('setTransmitterType', 4, 0, None, None, None)]

    def test_temp_requires_temp_id(self, capsys):
        station = RecordingStation()
        VantageNextConfigurator.set_transmitter_type(station, '4,1', True)
        assert station.calls == []
        assert 'TEMP station ID' in capsys.readouterr().out

    def test_unknown_type(self, capsys):
        station = RecordingStation()
        VantageNextConfigurator.set_transmitter_type(station, '4,77', True)
        assert station.calls == []
        assert 'Unknown transmitter type' in capsys.readouterr().out


def table(**channels):
    """A transmitter table as getStnTransmitters gives it: c2='iss' is an ISS
    on channel 2 with its listen bit set, c1='iss-' one with the bit clear;
    a channel not named is 'none' with its bit clear, c5='none+' one with
    the bit set (a free channel, as the console measured had them)."""
    entries = []
    for number in range(1, 9):
        kind = channels.get('c%d' % number, 'none-')
        listen = 'inactive' if kind.endswith('-') else 'active'
        entry = {'transmitter_type': kind.rstrip('+-'), 'repeater': None, 'listen': listen,
                 'retransmit': 'N'}
        if entry['transmitter_type'] in ('temp', 'temp_hum'):
            entry['temp'] = 1
        if entry['transmitter_type'] in ('hum', 'temp_hum'):
            entry['hum'] = 1
        entries.append(entry)
    return entries


class TestTheIssIsNotTakenAwayUnasked:
    """--set-transmitter-type asks before a change that leaves the console no
    ISS, and -y does not answer for it; a change that leaves a lower channel
    an ISS as well says so.  (What a Davis console does with such tables is
    in the comment above NO_ISS_LEFT.)"""

    WARNING = VantageNextConfigurator.NO_ISS_LEFT
    NOT_WITH_Y = VantageNextConfigurator.NOT_WITH_Y

    @staticmethod
    def refused(capsys, channels, argument):
        """With -y: the station after the command, and whether it was
        refused with the warning for the channel named, on the standard
        error, exit status 1, nothing written."""
        channel = int(argument.split(',')[0])
        # Retransmitting on a channel the case does not name: the command
        # first refuses a change to the retransmit channel, and a console
        # that retransmits on none says 0, which channel 0 would be taken for.
        station = RecordingStation(transmitters=table(**channels),
                                   retransmit_channel=5 if channel == 6 else 6)
        try:
            VantageNextConfigurator.set_transmitter_type(station, argument, True)
        except SystemExit as exited:
            assert exited.code == 1
            assert station.calls == []
            captured = capsys.readouterr()
            assert captured.err == '%s\n%s\n' % (
                TestTheIssIsNotTakenAwayUnasked.WARNING % channel,
                TestTheIssIsNotTakenAwayUnasked.NOT_WITH_Y)
            assert captured.out == ''
            return station, True
        captured = capsys.readouterr()
        assert captured.err == ''
        assert 'leaves it with none' not in captured.out
        assert len(station.calls) == 1 and station.calls[0][0] == 'setTransmitterType'
        return station, False

    @pytest.mark.parametrize('channels, argument, asked', [
        # The only ISS: turned off, and made another station.
        (dict(c2='iss'), '2,10', True),
        (dict(c2='iss'), '2,3,1,1', True),
        (dict(c2='iss'), '2,4', True),
        # Another ISS the console listens to remains: the second step of the
        # safe order, in either direction.
        (dict(c2='iss', c7='iss'), '2,10', False),
        (dict(c2='iss', c7='iss'), '7,10', False),
        # Another entry of type iss with its bit clear may be an unused
        # channel: it is not counted.
        (dict(c1='iss-', c2='iss'), '2,10', True),
        (dict(c2='iss', c6='iss-'), '2,3,1,1', True),
        (dict(c2='iss-', c4='iss-'), '4,10', True),
        # The channel named with its bit clear or set and no other ISS: an
        # ISS the console made itself.
        (dict(c1='iss-'), '1,3,1,1', True),
        (dict(c1='iss', c3='none+', c8='none+'), '1,3,1,1', True),
        (dict(c1='iss-'), '1,10', True),
        # ... and with another ISS the console listens to: the recovery.
        (dict(c1='iss-', c7='iss'), '1,10', False),
        (dict(c1='iss-', c2='iss'), '1,3,1,1', False),
        # Not an ISS: none is taken away.
        (dict(c2='iss'), '7,0', False),
        (dict(c2='iss'), '5,3,2,4,B', False),
        (dict(c2='iss', c3='temp_hum'), '3,10', False),
        (dict(c1='temp_hum'), '1,10', False),
        (dict(), '4,10', False),
        # The only ISS written again as an ISS (a repeater added).
        (dict(c2='iss'), '2,0,0,0,B', False),
        # Not a channel: the driver's own check answers, and channel 0 is
        # not read as channel 8, nor 9 as past the table's end.
        (dict(c8='iss'), '0,10', False),
        (dict(c8='iss'), '9,10', False),
        (dict(c1='iss'), '9,10', False),
    ])
    def test_it_is_asked_only_when_no_iss_would_be_left(self, capsys, channels, argument, asked):
        assert self.refused(capsys, channels, argument)[1] == asked

    @pytest.mark.parametrize('answer, calls, said', [
        ('y', [('setTransmitterType', 2, 10, None, None, None)], 'Set channel 2 to type 10'),
        ('n', [], 'Nothing done.'),
    ])
    def test_without_y_the_warning_is_over_the_prompt_and_the_answer_decides(
            self, monkeypatch, capsys, answer, calls, said):
        station = RecordingStation(transmitters=table(c2='iss'))
        seen = []

        def asked(prompt):
            # What the owner has read when the question is put.
            seen.append((capsys.readouterr(), prompt))
            return answer
        monkeypatch.setattr('builtins.input', asked)
        VantageNextConfigurator.set_transmitter_type(station, '2,10', False)
        ((before, prompt),) = seen
        assert before.out == self.WARNING % 2 + '\n' and before.err == ''
        assert prompt.startswith('Proceeding will set channel 2 to type 10 (none, inactive)')
        assert station.calls == calls
        after = capsys.readouterr()
        assert said in after.out and after.err == ''

    @pytest.mark.parametrize('channels, argument, asked', [
        # On another channel it does not hide the only ISS from the check ...
        (dict(c2='iss', c6='unknown 13-'), '2,10', True),
        (dict(c2='iss', c6='unknown 13'), '2,10', True),
        # ... nor stand for one that remains.
        (dict(c2='iss', c1='unknown 15'), '2,3,1,1', True),
        # The entry itself is put right without a question: it is no ISS.
        (dict(c2='iss', c4='unknown 13'), '4,10', False),
        (dict(c4='unknown 13'), '4,3,1,1', False),
    ])
    def test_an_entry_of_no_known_type_is_not_an_iss(self, capsys, channels, argument, asked):
        assert self.refused(capsys, channels, argument)[1] == asked

    def test_an_entry_of_no_known_type_is_no_lower_iss(self, capsys):
        station = RecordingStation(transmitters=table(c2='unknown 11', c3='iss'))
        VantageNextConfigurator.set_transmitter_type(station, '7,0', True)
        notice = VantageNextConfigurator.LOWER_ISS % (3, 3, 3)
        assert capsys.readouterr().out.startswith(notice + '\n')

    @staticmethod
    def run(monkeypatch, args, station):
        """TestAFailedAction.run, with a class that has the driver's tables
        of names (the command reads them) and makes this station.  The
        driver's own class is not touched: a __new__ put on it and taken off
        again leaves it unable to be made."""
        class Made(vantagenext.VantageNext):
            def __new__(cls, **vp):
                return station
        monkeypatch.setattr(vantagenext, 'VantageNext', Made)
        TestAFailedAction.run(monkeypatch, args, None, replace=False)

    def test_a_refusal_ends_the_command_line(self, monkeypatch, capsys):
        station = RecordingStation()        # channel 1 the only ISS
        with pytest.raises(SystemExit) as exited:
            self.run(monkeypatch, ['--set-transmitter-type=1,10',
                                   '--set-retransmit=OFF', '-y'], station)
        assert exited.value.code == 1
        assert station.calls == []
        assert capsys.readouterr().err == '%s\n%s\n' % (self.WARNING % 1, self.NOT_WITH_Y)

    def test_the_same_command_line_runs_through_when_an_iss_remains(self, monkeypatch, capsys):
        station = RecordingStation(transmitters=table(c1='iss', c7='iss'))
        self.run(monkeypatch, ['--set-transmitter-type=1,10',
                               '--set-retransmit=OFF', '-y'], station)
        assert [call[0] for call in station.calls] == ['setTransmitterType', 'setRetransmit']

    @pytest.mark.parametrize('channels, argument, lower', [
        # The first step of the safe order, moving up: the old ISS is lower.
        (dict(c2='iss'), '7,0', 2),
        # After the trap: the console made channel 1 its ISS, bit clear or set.
        (dict(c1='iss-'), '7,0', 1),
        (dict(c1='iss'), '7,0', 1),
        # Two lower: the lowest, which is the one followed.
        (dict(c1='iss-', c2='iss', c5='iss'), '7,0', 1),
        (dict(c3='iss', c5='iss'), '7,0,0,0,A', 3),
        # The other is higher: this one will be followed.  No notice.
        (dict(c7='iss'), '2,0', None),
        (dict(c7='iss', c8='iss-'), '1,0', None),
        # The channel's own entry written again as an ISS.
        (dict(c2='iss'), '2,0,0,0,B', None),
        # No other ISS at all.
        (dict(), '4,0', None),
        # A new type that is not ISS, with a lower ISS in the table.
        (dict(c2='iss'), '7,3,1,1', None),
        (dict(c2='iss', c7='iss'), '7,10', None),
    ])
    def test_a_lower_channel_that_is_also_an_iss_is_named(self, capsys, channels, argument, lower):
        station = RecordingStation(transmitters=table(**channels))
        VantageNextConfigurator.set_transmitter_type(station, argument, True)
        # Said, and the change made all the same.
        assert len(station.calls) == 1 and station.calls[0][0] == 'setTransmitterType'
        captured = capsys.readouterr()
        assert captured.err == ''
        if lower is None:
            assert 'also listed as an ISS' not in captured.out
        else:
            notice = VantageNextConfigurator.LOWER_ISS % (lower, lower, lower)
            assert captured.out.startswith(notice + '\n')
            assert '(--set-transmitter-type=%d,10)' % lower in notice

    def test_the_words_fit_a_terminal(self):
        for words in (self.WARNING % 8, self.NOT_WITH_Y,
                      VantageNextConfigurator.LOWER_ISS % (8, 8, 8)):
            assert max(len(line) for line in words.split('\n')) <= 100


class TestService:

    def make_service(self):
        service = VantageNextService.__new__(VantageNextService)
        service.max_loop_gust = 0.0
        service.max_loop_gustdir = None
        return service

    # A time 100 s into a five-minute archive period (the service's default
    # interval, with no console's known).
    T = 1794744100

    def test_gust_tracking(self):
        service = self.make_service()
        packet = {'dateTime': self.T, 'windSpeed': 5.0, 'windDir': 90.0}
        service.new_loop_packet(types.SimpleNamespace(packet=packet))
        assert packet['windGust'] == 5.0
        assert packet['windGustDir'] == 90.0
        # A lower speed does not displace the gust.
        packet = {'dateTime': self.T + 2, 'windSpeed': 3.0, 'windDir': 180.0}
        service.new_loop_packet(types.SimpleNamespace(packet=packet))
        assert packet['windGust'] == 5.0
        assert packet['windGustDir'] == 90.0
        # A higher one does.
        packet = {'dateTime': self.T + 4, 'windSpeed': 7.0, 'windDir': 270.0}
        service.new_loop_packet(types.SimpleNamespace(packet=packet))
        assert packet['windGust'] == 7.0
        assert packet['windGustDir'] == 270.0

    def test_none_wind_speed_tolerated(self):
        service = self.make_service()
        packet = {'dateTime': self.T, 'windSpeed': None, 'windDir': None}
        service.new_loop_packet(types.SimpleNamespace(packet=packet))
        assert packet['windGust'] == 0.0
        assert packet['windGustDir'] is None

    def test_the_first_packet_of_the_next_archive_period_starts_afresh(self):
        service = self.make_service()
        service.new_loop_packet(types.SimpleNamespace(
            packet={'dateTime': self.T, 'windSpeed': 5.0, 'windDir': 90.0}))
        packet = {'dateTime': self.T + 300, 'windSpeed': 2.0, 'windDir': 180.0}
        service.new_loop_packet(types.SimpleNamespace(packet=packet))
        assert (packet['windGust'], packet['windGustDir']) == (2.0, 180.0)
        # The driver no longer listens for WeeWX's end of the period.
        assert not hasattr(service, 'end_archive_period')


class TestConfEditor:

    def test_default_stanza(self):
        stanza = VantageNextConfEditor().default_stanza
        assert '[VantageNext]' in stanza
        assert 'driver = user.vantagenext' in stanza


# ===============================================================================
#                            --set-time
# ===============================================================================

class TestSetTime:
    """weectl device --set-time prints what the driver did, which may be
    nothing; the reason must reach the terminal, not just the log."""

    def test_reports_the_step(self, capsys):
        clock = FakeClock(datetime.datetime(2026, 9, 15, 14, 30, 0, 250000).timestamp())
        console = ClockConsole(clock, 7.80)
        VantageNextConfigurator.set_time(clock_station(clock, console))
        out = capsys.readouterr().out
        assert 'Clock stepped -8 s' in out
        assert 'Current console time is' in out
        # The getTime that prints the time did not move the clock again.
        assert len(console.sets) == 1

    def test_reports_why_nothing_was_done(self, capsys):
        clock = FakeClock(datetime.datetime(2026, 9, 15, 0, 3, 0, 250000).timestamp())
        console = ClockConsole(clock, 7.80)
        VantageNextConfigurator.set_time(clock_station(clock, console, day_start_jump=3.6))
        assert 'Not set: in the 600 seconds after midnight' in capsys.readouterr().out
        assert console.sets == []


# What setTZcode sends after its first line: one zero byte and its CRC.
DATA_0 = b'\x00' + struct.pack('>H', vantagenext.crc16(b'\x00'))


class TestAFailedAction:
    """do_options: an action the console does not accept ends in a sentence
    on the standard error and exit status 1, for every type of console."""

    @staticmethod
    def run(monkeypatch, args, station, replace=True):
        """do_options for these arguments, with the station it would make
        (or, with replace false, whatever the driver's class now makes)."""
        def make(**vp):
            if isinstance(station, BaseException):
                raise station
            return station
        if replace:
            monkeypatch.setattr(vantagenext, 'VantageNext', make)
        configurator = VantageNextConfigurator()
        parser = optparse.OptionParser()
        configurator.add_options(parser)
        options, unused = parser.parse_args(args)
        config = {'WEEWX_ROOT': '/nowhere', 'VantageNext': {'type': 'serial', 'port': '/dev/x'},
                  'DatabaseTypes': {'SQLite': {'SQLITE_ROOT': 'archive'}}}
        configurator.do_options(options, parser, config, False)

    def exits_with(self, monkeypatch, args, station):
        """The sentence the action exits with.  sys.exit(sentence) prints it
        on the standard error and exits with status 1."""
        with pytest.raises(SystemExit) as exited:
            self.run(monkeypatch, args, station)
        assert isinstance(exited.value.code, str)
        return exited.value.code

    def test_a_console_that_cannot_be_reached(self, monkeypatch):
        said = self.exits_with(monkeypatch, ['--info'],
                               weewx.WeeWxIOError('Unable to wake up Vantage console.'))
        assert said == 'Could not start with the console: Unable to wake up Vantage console.'

    @pytest.mark.parametrize('error, said', [
        # pyserial's, for a port that is not there: an OSError.
        (OSError(2, "could not open port /dev/vantage: No such file or directory"),
         "Could not start with the console: [Errno 2] could not open port /dev/vantage: "
         "No such file or directory."),
        # A message that ends with a period and a space, as this one does.
        (weewx.WeeWxIOError("Unable to read hardware type. Check for 2nd instance of weewx. "
                            "Also, try power cycling. "),
         "Could not start with the console: Unable to read hardware type. Check for 2nd "
         "instance of weewx. Also, try power cycling."),
    ], ids=['no-port', 'period-and-space'])
    def test_a_station_that_cannot_be_made_is_one_sentence(self, monkeypatch, error, said):
        assert self.exits_with(monkeypatch, ['--info'], error) == said

    def test_an_error_that_is_not_the_consoles_is_not_caught(self, monkeypatch):
        with pytest.raises(ZeroDivisionError):
            self.run(monkeypatch, ['--info'], ZeroDivisionError())

    @pytest.mark.parametrize('args, reads, writes', [
        # The archive cleared, which the console could not save.
        (['--clear-memory', '-y'], [WAKE, b'\x21'], [b'\n', b'CLRLOG\n']),
        # A text command.
        (['--set-lamp=on'], [WAKE, b'\x21'], [b'\n', b'LAMPS 1\n']),
        # A write to the time zone, which the console refuses at the line.
        (['--set-tz-code=10'], [b'\x21'], [b'EEBWR 16 01\n']),
        (['--set-tz-offset=-800'], [b'\x21'], [b'EEBWR 16 01\n']),
        (['--set-dst=auto'], [b'\x21'], [b'EEBWR 12 01\n']),
        # The data of a write, which it could not save.
        (['--set-tz-code=10'], [ACK, b'\x21'], [b'EEBWR 16 01\n', DATA_0]),
    ], ids=['clear-memory', 'text-command', 'tz-code', 'tz-offset', 'dst', 'eeprom-data'])
    def test_an_advantage_consoles_refusal_is_said_and_not_tried_again(self, monkeypatch,
                                                                       args, reads, writes):
        station = bare_station(port=ScriptedAdvantage(reads))
        said = self.exits_with(monkeypatch, args, station)
        assert said == ('The console refused the command.  If this was a setting, check it '
                        'with weectl device --info.')
        assert station.port.writes == writes and station.port.resyncs == []

    def test_a_davis_console_is_tried_as_before_and_then_the_failure_is_said(self, monkeypatch):
        # Three tries, each a wake-up and the command, each answered with one
        # byte that is not OK: the base's retries are not changed.
        station = bare_station(port=ScriptedWrapper([WAKE, b'\x21'] * 3), max_tries=3)
        said = self.exits_with(monkeypatch, ['--set-lamp=on'], station)
        assert said == ("The command failed: Max retries exceeded while sending command "
                        "LAMPS 1.  If this was a setting, check it with weectl device "
                        "--info.")
        assert station.port.writes == [b'\n', b'LAMPS 1\n'] * 3

    def test_an_action_that_sets_nothing_fails_with_the_same_sentence(self, monkeypatch):
        station = bare_station(port=ScriptedWrapper([]))

        def no_packets(*args, **kwargs):
            raise weewx.RetriesExceeded('Max tries exceeded while getting LOOP data.')
        station.genDavisLoopPackets = no_packets
        said = self.exits_with(monkeypatch, ['--current'], station)
        assert said.startswith('The command failed: Max tries exceeded while getting LOOP data.  ')

    def test_an_argument_the_driver_will_not_send_still_raises(self, monkeypatch):
        station = bare_station(port=ScriptedWrapper([]))
        with pytest.raises(weewx.ViolatedPrecondition):
            self.run(monkeypatch, ['--set-tz-code=99'], station)

    def test_an_action_that_succeeds_returns_normally(self, monkeypatch, capsys):
        station = bare_station(port=ScriptedWrapper([WAKE, b'\n\rOK\n\r']))
        self.run(monkeypatch, ['--set-lamp=on'], station)
        assert capsys.readouterr().err == ''
