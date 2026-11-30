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
    def run(monkeypatch, args, station):
        """do_options for these arguments, with the station it would make."""
        def make(**vp):
            if isinstance(station, BaseException):
                raise station
            return station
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
