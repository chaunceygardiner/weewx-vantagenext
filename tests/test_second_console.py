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
"""A second advantage console: the driver's own code, from genLoopPackets and
genArchiveRecords down to the socket calls, against two simulated consoles on
a simulated clock.  Nothing waits: a read, a connect or a sleep moves the
clock by what it would have taken."""

import logging
import socket
import struct

import configobj
import pytest

from common import ACK, bare_station, with_crc
from test_advantage import Terminate, combined_7, lines, record_5

import vantagenext
from vantagenext import AdvantagePair, AdvantageWrapper, VantageNext, VantageNextService

import weewx
import weewx.accum
import weewx.engine
import weeutil.weeutil

# An even second, on a five-minute mark.
E = 1797519600
INSIDE = ('inTemp', 'inHumidity', 'insideAlarm', 'consBatteryVoltage', 'upsRuntime',
          'upsCharge', 'upsOnBattery')


class Console:
    """An advantage console's network side, as its design describes it: a
    frame for every even second while its receiver runs, ten minutes of them
    kept from when the receiver started, and its archive."""

    def __init__(self, net, name, address, in_temp):
        self.net, self.name, self.address = net, name, address
        self.in_temp = in_temp
        self.listening = True       # else a connect is refused
        self.answers = True         # else a connect, and all else, is met with silence
        self.sends_bad_crc = False
        self.acks_loop = True
        self.hung_at = None         # the receiver's last frame, when it hangs
        self.started = E - 3600
        self.lag = 0.1
        self.clock = 0.0            # its clock's error, for ADVTIME
        self.protocol = 7
        self.bucket = 0
        self.interval = 5
        self.records_from = E - 30 * 86400
        self.no_records_between = (0, 0)
        self.clicks = lambda t: 0
        self.sessions = []
        self.connects = []
        self.asked = []             # every command, with when it came

    def has_frame(self, stamp):
        return (stamp % 2 == 0 and stamp >= self.started
                and stamp + self.lag <= self.net.now
                and (self.hung_at is None or stamp <= self.hung_at))

    def frame(self, stamp):
        both = dict(inTemp=self.in_temp, dayRain=self.clicks(stamp))
        made = combined_7(stamp, ups=(1350, 100, 900, 0), loop1=dict(both), loop2=dict(both),
                          block=dict(inHumidity=400, barometer=300000))
        return made[:-1] + bytes([made[-1] ^ 1]) if self.sends_bad_crc else made

    def records(self, after, most):
        secs = self.interval * 60
        begin = max(after, self.records_from)
        stamps = [t for t in range(begin - begin % secs + secs, int(self.net.now) + 1, secs)
                  if not self.no_records_between[0] < t <= self.no_records_between[1]]
        reply = [record_5(t, interval_secs=secs, listened=secs, iss_secs=secs,
                          inTemp=self.in_temp,
                          block=dict(inHumidity=400),
                          rain=self.clicks(t) - self.clicks(t - secs))
                 for t in stamps[:most]]
        return with_crc(struct.pack('<HB', len(reply), len(stamps) > most) + b''.join(reply))

    # What happens to it.

    def stop(self, silent=False):
        """The receiver stops: every connection closed, new ones refused, the
        frames gone.  silent: the computer itself goes, and says nothing."""
        self.listening = False
        self.answers = not silent
        for session in self.sessions:
            session.peer_closed = not silent
            session.cut = silent
        self.sessions = []

    def start(self):
        self.listening = self.answers = True
        self.hung_at = None
        self.started = self.net.now

    def cut(self):
        """The network to it goes; it runs on."""
        self.answers = False
        for session in self.sessions:
            session.cut = True
        self.sessions = []

    def mend(self):
        self.answers = True


class Socket:
    """The driver's end of a connection to a Console."""

    def __init__(self, net):
        self.net = net
        self.console = None
        self.timeout = None
        self.buffer = b''
        self.left = 0
        self.last = 0
        self.peer_closed = self.cut = self.closed = False
        net.sockets.append(self)

    def settimeout(self, secs):
        assert not self.closed
        self.timeout = secs

    def fileno(self):
        return -1 if self.closed else 3

    def connect(self, address):
        # A name: the port with one console leaves the look-up to connect.
        if address[1] > 65535:
            raise OverflowError('connect(): port must be 0-65535.')
        console = self.net.at[self.net.names.get(address[0], address[0])]
        console.connects.append(round(self.net.now - E, 3))
        if not console.answers:
            self.net.advance(self.net.now + self.timeout)
            raise socket.timeout('timed out')
        if not console.listening:
            raise ConnectionRefusedError(111, 'Connection refused')
        self.console = console
        console.sessions.append(self)

    def shutdown(self, how):
        pass

    def close(self):
        self.closed = True
        if self.console and self in self.console.sessions:
            self.console.sessions.remove(self)

    def sendall(self, data):
        assert not self.closed
        if self.peer_closed:
            raise BrokenPipeError(32, 'Broken pipe')
        if self.cut:
            return
        for line in data.split(b'\n')[:-1]:
            self.command(line)

    def command(self, line):
        self._beats()
        console, words = self.console, line.split(b' ')
        if line:
            console.asked.append((round(self.net.now - E, 3), line.decode('latin1')))
        self.left = 0
        if not line:
            self.buffer += b'\n\r'
        elif words[0] == b'ADVID':
            self.buffer += b'\n\rOK\n\radvantage-console %d 0.2 %s\n\r' % (
                console.protocol, console.name.encode())
        elif words[0] == b'EEBRD':
            at, count = int(words[1], 16), int(words[2], 16)
            eeprom = bytearray(256)
            eeprom[0x2B], eeprom[0x2C] = console.bucket << 4, 10
            eeprom[0x2D] = console.interval
            eeprom[0x17:0x19] = b'\x02\x00'
            self.buffer += ACK + with_crc(bytes(eeprom[at:at + count]))
        elif words[0] == b'WRD\x12M':
            self.buffer += ACK + b'\x10'
        elif words[0] == b'ADVLOOP':
            assert words[1] == b'100'
            if not console.acks_loop:
                return
            self.buffer += ACK
            self.left = int(words[2])
            newest = int(self.net.now - console.lag) // 2 * 2
            self.last = min(int(words[3]) if len(words) > 3 else newest, newest)
            self.last = max(self.last, newest - 600)
        elif words[0] == b'ADVDMP':
            assert words[3] == b'60'
            self.buffer += ACK + console.records(int(words[1]), int(words[2]))
        elif words[0] == b'ADVTIME':
            self.buffer += b'\n\rOK\n\r%.3f 1\n\r' % (self.net.now + console.clock)
        else:
            raise AssertionError(line)

    def _beats(self):
        """Take in what the console has sent by now."""
        if self.cut or self.peer_closed:
            return
        while self.left and self.last + 2 + self.console.lag <= self.net.now:
            self.last += 2
            if self.console.has_frame(self.last):
                self.buffer += self.console.frame(self.last)
                self.left -= 1

    def recv(self, nbytes, *flags):
        assert not self.closed
        self._beats()
        if flags:
            if not self.buffer:
                raise BlockingIOError(11, 'Resource temporarily unavailable')
            return self.buffer[:nbytes]
        deadline = self.net.now + self.timeout
        while not self.buffer:
            if self.peer_closed:
                return b''
            if self.net.now >= deadline:
                raise socket.timeout('timed out')
            # The next thing that can happen: a beat, an event, the timeout.
            beat = self.last + 2 + self.console.lag
            self.net.advance(min(deadline, self.net.next_event(),
                                 beat if self.left and not self.cut else deadline) + 1e-6)
            self._beats()
        taken, self.buffer = self.buffer[:nbytes], self.buffer[nbytes:]
        return taken


class Net:
    """The clock, the two consoles, the name server, and what is to happen."""

    def __init__(self, monkeypatch):
        self.now = float(E)
        self.sockets = []
        self.events = []
        self.first = Console(self, 'one', '10.0.0.1', 600)
        self.second = Console(self, 'two', '10.0.0.2', 700)
        self.at = {c.address: c for c in (self.first, self.second)}
        self.names = {'console1': '10.0.0.1', 'console2': '10.0.0.2'}
        self.lookups = []
        self.lookup_takes = 0.0
        self.sleeps = []
        monkeypatch.setattr(vantagenext, '_monotonic', lambda: self.now)
        monkeypatch.setattr(vantagenext.time, 'sleep', self.sleep)
        monkeypatch.setattr(socket, 'socket', lambda *args: Socket(self))
        monkeypatch.setattr(socket, 'gethostbyname', self.look_up)

    def sleep(self, secs):
        self.sleeps.append(secs)
        self.advance(self.now + secs)

    def look_up(self, name):
        self.lookups.append((round(self.now - E, 3), name))
        if isinstance(name, list):
            raise TypeError('gethostbyname() argument 1 must be str, bytes or bytearray, not list')
        if '..' in name:
            raise UnicodeError('label empty or too long')
        self.advance(self.now + self.lookup_takes)
        if name not in self.names:
            raise socket.gaierror(-3, 'Temporary failure in name resolution')
        return self.names[name]

    def after(self, secs, what):
        """Have something happen, secs after E."""
        self.events.append((E + secs, what))
        self.events.sort(key=lambda event: event[0])

    def next_event(self):
        return self.events[0][0] if self.events else float('inf')

    def advance(self, to):
        while self.events and self.events[0][0] <= to:
            at, what = self.events.pop(0)
            self.now = max(self.now, at)
            what()
        self.now = max(self.now, to)

    def open_sockets(self):
        return [s for s in self.sockets if not s.closed]


@pytest.fixture
def net(monkeypatch):
    return Net(monkeypatch)


def port(**options):
    return VantageNext._port_factory(dict(type='advantage', host='console1',
                                          second_host='console2', **options))


def station(net, **options):
    """A station whose port has been opened.  The start's one connect to the
    second (TestTheStart), if it made one, is taken out of the count."""
    made = bare_station(port=port(**options), archive_interval_=300, loop_request=1)
    made.port.openPort()
    if not made.port.on_second:
        net.second.connects.clear()
    return made


class Reader:
    """Reads the LOOP as WeeWX does, noting when each packet came."""

    def __init__(self, net, made):
        self.net, self.station = net, made
        self.packets = made.genLoopPackets()
        self.got = []               # (seconds after E, packet)

    def until(self, secs):
        while self.net.now < E + secs:
            self.take()
        return self

    def take(self):
        packet = next(self.packets)
        self.got.append((self.net.now - E, packet))
        return packet

    def stamps(self):
        return [packet['dateTime'] - E for _when, packet in self.got]

    def longest_freeze(self):
        times = [when for when, _packet in self.got]
        return max(b - a for a, b in zip(times, times[1:]))

    def from_second(self):
        """The stamps of the packets without an inside temperature."""
        return [packet['dateTime'] - E for _when, packet in self.got if 'inTemp' not in packet]


def every_even_second(stamps):
    return stamps == list(range(stamps[0], stamps[-1] + 2, 2))


# ===============================================================================
#                              Which console is read
# ===============================================================================

class TestTheTimelines:
    """The design's worked outages, to the attempt and the frame."""

    def test_an_upgrade_of_three_seconds_stays_on_the_first(self, net, caplog):
        read = Reader(net, station(net)).until(20)
        net.after(21, net.first.stop)
        net.after(24, net.first.start)
        read.until(60)
        assert net.first.connects == [0.0, 21.0, 26.0] and net.second.connects == []
        assert read.from_second() == []
        # The frames of the stop went with the receiver: this is the price
        # of staying, and it is logged.
        assert set(range(2, 60, 2)) - set(read.stamps()) == {22}
        assert [x for x in lines(caplog) if 'not received' in x] == [
            x for x in lines(caplog) if x.startswith(
                'LOOP: 1 packet not received: the console console1 sent nothing')]

    def test_a_reboot_goes_to_the_second_and_back_with_every_packet_once(self, net, caplog):
        with caplog.at_level(logging.INFO):
            made = station(net)
            read = Reader(net, made).until(20)
            caplog.clear()
            net.after(21, net.first.stop)
            # By the second attempt its network is gone too.
            net.after(23, lambda: net.first.stop(silent=True))
            net.after(111, net.first.start)
            read.until(300)
        # Refused at 21, unanswered from 26 to 27.5, then the second at once.
        assert net.first.connects[:3] == [0.0, 21.0, 26.0]
        assert net.second.connects == [27.5]
        assert read.longest_freeze() < 8.0
        # Every even second once, in order, through both changes.
        assert every_even_second(read.stamps()) and read.stamps()[0] == 0
        # Looked for every 60 s, and taken by the first look that finds a
        # whole minute of it: started at 111, looks at 88, 148, 208.
        back = read.from_second()[-1]
        assert read.from_second()[0] == 22 and 206 <= back <= 210
        assert made.port.reading is made.port.first and made.port.first.trouble_at is None
        said = [x for x in lines(caplog) if 'oop' not in x and 'OOP' not in x and 'wake up' not in x]
        assert said == [
            'Lost the connection to the console console1 (the console closed it).',
            'Could not open a new connection: console1 port 22222: [Errno 111] Connection refused.',
            'Advantage console two: version 0.2, protocol 7.',
            'Reading the second console, console2: the first, console1, has been in trouble for '
            '7 s (console1 port 22222: timed out).',
            'Advantage console one: version 0.2, protocol 7.',
            'Reading the first console, console1, again, after 181 s on the second.']
        assert len(net.open_sockets()) == 1

    def test_the_power_goes(self, net):
        read = Reader(net, station(net)).until(20)
        net.after(21, lambda: net.first.stop(silent=True))
        read.until(120)
        # One read timeout, then the second first: no connect is wasted on
        # the first.
        assert net.first.connects[:1] == [0.0] and net.first.connects[1] > 80
        assert len(net.second.connects) == 1 and net.second.connects[0] == pytest.approx(25.1, abs=.1)
        assert every_even_second(read.stamps()) and read.longest_freeze() < 5.2

    def test_a_receiver_that_hangs_is_left_for_good(self, net):
        # Its network side goes on answering ADVID and acknowledging LOOP.
        read = Reader(net, station(net)).until(20)
        net.first.hung_at = E + 20
        read.until(400)
        assert len(net.second.connects) == 1 and read.from_second()[0] == 22
        assert read.from_second()[-1] == read.stamps()[-1]
        assert every_even_second(read.stamps()) and read.longest_freeze() < 5.2
        # Looked at every minute, and never taken.
        assert len(net.first.connects) == 1 + 6
        # It sends again: the next look after a minute of frames takes it.
        net.first.start()
        read.until(540)
        assert read.from_second()[-1] < 530

    def test_weewx_starts_while_the_first_is_away(self, net, caplog):
        net.first.stop(silent=True)
        with caplog.at_level(logging.INFO):
            made = station(net)
        assert net.first.connects == [0.0] and net.second.connects == [1.5]
        assert lines(caplog)[-1] == (
            'Reading the second console, console2: the first, console1, has been in trouble for '
            '2 s (console1 port 22222: timed out).')
        read = Reader(net, made)
        assert 'inTemp' not in read.take()

    def test_neither_answers_at_the_start(self, net, caplog):
        net.first.stop()
        net.second.stop()
        with pytest.raises(weewx.WeeWxIOError, match='console1 port 22222: .*; console2 port'):
            station(net)
        assert net.open_sockets() == []

    def test_the_network_is_down_for_minutes(self, net, caplog):
        # Both consoles behind the same switches, and both running on.
        read = Reader(net, station(net)).until(20)
        for console in (net.first, net.second):
            net.after(21, console.cut)
            net.after(321, console.mend)
        with caplog.at_level(logging.INFO):
            read.until(400)
        assert every_even_second(read.stamps()) and read.stamps()[-1] >= 398
        back = min(when for when, _packet in read.got if when > 21.1)
        assert 321 < back < 331
        # Whichever answers first is read; the first is, a look later.
        assert 'inTemp' in read.got[-1][1]
        # Tried all through it, and the log is not filled by it.
        assert len(net.first.connects) > 30
        assert len(lines(caplog, logging.ERROR)) < 40


class TestTheRule:

    def test_attempts_are_five_seconds_apart_and_each_tries_both(self, net):
        read = Reader(net, station(net)).until(20)
        net.after(21, net.first.stop)
        net.after(21, net.second.stop)
        net.after(60, net.second.start)
        read.until(62)
        assert net.first.connects[1:] == [21.0 + 5 * n for n in range(len(net.first.connects) - 1)]
        assert net.second.connects == net.first.connects[2:]

    def test_the_second_closes_and_the_first_is_back(self, net):
        net.first.stop()
        read = Reader(net, station(net)).until(20)
        net.after(21, net.first.start)
        net.after(23, net.second.stop)
        read.until(40)
        # No wait for a look: the second is gone, and the first answers.
        assert net.first.connects == [0.0, 23.0] and read.from_second()[-1] == 22

    def test_the_second_restarts_while_the_first_is_away(self, net):
        net.first.stop()
        read = Reader(net, station(net)).until(20)
        net.after(21, net.second.stop)
        net.after(24, net.second.start)
        read.until(60)
        assert net.second.connects == [0.0, 21.0, 26.0]
        assert read.longest_freeze() < 8

    def test_the_second_hangs_and_the_first_is_back(self, net):
        net.first.stop()
        read = Reader(net, station(net)).until(20)
        net.first.start()
        net.second.hung_at = E + 20
        read.until(40)
        assert net.first.connects == [0.0] + [pytest.approx(25.1, abs=.1)]
        assert read.stamps()[-1] not in read.from_second()

    @pytest.mark.parametrize('fault', ['sends_bad_crc', 'no ack'])
    def test_a_console_whose_every_batch_fails_is_left(self, net, fault):
        read = Reader(net, station(net)).until(20)
        if fault == 'no ack':
            net.first.acks_loop = False
            net.first.hung_at = E + 20
        else:
            net.first.sends_bad_crc = True
        read.until(60)
        assert read.from_second() and every_even_second(read.stamps())

    def test_a_console_that_closes_at_every_request_for_loop_is_left(self, net, monkeypatch):
        # It answers who it is, its settings and its time, each time.
        read = Reader(net, station(net)).until(20)
        real = Socket.command

        def command(self, line):
            if line.startswith(b'ADVLOOP') and self.console is net.first:
                self.peer_closed = True
                return
            real(self, line)
        monkeypatch.setattr(Socket, 'command', command)
        net.first.stop()
        net.first.start()
        read.until(120)
        assert len(net.second.connects) == 1 and read.from_second()[-1] == read.stamps()[-1]
        assert read.longest_freeze() < 30

    def test_a_resync_stays_on_the_second(self, net):
        net.first.stop()
        made = station(net)
        net.first.start()
        Reader(net, made).until(20)
        made.port.resync('a test')
        assert made.port.on_second and net.first.connects == [0.0]
        # Its own console gone, the other one.
        net.second.stop()
        net.sleep(6)
        made.port.socket = net.sockets[-1]
        made.port.socket.closed = False
        made.port.resync('a test')
        assert made.port.reading is made.port.first

    def test_a_stall_shorter_than_the_read_timeout_changes_nothing(self, net):
        read = Reader(net, station(net)).until(20)
        net.first.lag = 2.5                 # the next frame after 4.4 s
        read.until(60)
        assert net.second.connects == [] and every_even_second(read.stamps())

    def test_the_log_is_not_filled_by_two_consoles_in_trouble(self, net, caplog):
        # The first hangs and the second is down, for an hour.
        read = Reader(net, station(net)).until(20)
        net.first.hung_at = E + 20
        net.second.stop()
        net.after(3620, net.first.start)
        caplog.clear()
        with caplog.at_level(logging.INFO):
            read.until(3640)
        said = [x for x in lines(caplog) if x.startswith((
            'Advantage console', 'Giving up', 'Reading the', 'Lost the', 'Could not open'))]
        assert 60 <= len(said) <= 3 * 61

    def test_a_console_that_is_down_is_tried_again_without_end(self, net):
        read = Reader(net, station(net)).until(20)
        net.first.stop()
        net.second.stop()
        net.after(90000, net.second.start)
        read.take()
        read.take()
        assert read.from_second()


    def test_the_log_of_an_hour_with_both_away(self, net, caplog):
        read = Reader(net, station(net)).until(20)
        net.first.stop()
        net.second.stop()
        net.after(3620, net.first.start)
        caplog.clear()
        with caplog.at_level(logging.INFO):
            read.until(3640)
        said = [x for x in lines(caplog) if x.startswith((
            'Advantage console', 'Giving up', 'Reading the', 'Lost the', 'Could not open'))]
        assert 60 <= len(said) <= 65
        # The names are looked up again all that time, every ten minutes.
        assert 2 * 5 <= len(net.lookups) <= 2 * 8

    def test_an_answer_that_brings_no_data_does_not_end_the_trouble(self, net, caplog):
        # A first that starts, says who it is, and stops again: its trouble
        # is as old as its last frame.
        read = Reader(net, station(net)).until(20)
        net.after(21, net.first.stop)
        net.after(24, net.first.start)
        net.after(24, lambda: setattr(net.first, 'hung_at', E))
        net.after(27, net.first.stop)
        read.until(60)
        assert net.first.connects[:4] == [0.0, 21.0, 26.0, 31.0]
        assert net.second.connects == [31.0]
        assert any('has been in trouble for 11 s' in x for x in lines(caplog))

    def test_each_outage_has_its_lines(self, net, caplog):
        # Two within a minute, with data between them.
        read = Reader(net, station(net)).until(20)
        for at in (21, 41):
            net.after(at, net.first.stop)
            net.after(at + 3, net.first.start)
        read.until(60)
        for begins in ('Lost the connection', 'Could not open'):
            assert len([x for x in lines(caplog) if x.startswith(begins)]) == 2

    @pytest.mark.parametrize('options, takes', [({'second_host': 'console2'}, 3.0), ({}, 5.0)])
    def test_how_long_a_connect_that_is_not_answered_takes(self, net, options, takes):
        net.first.stop(silent=True)
        net.second.stop(silent=True)
        made = VantageNext._port_factory(dict(type='advantage', host='console1', **options))
        with pytest.raises(weewx.WeeWxIOError):
            made.openPort()
        assert net.now - E == pytest.approx(takes)


class TestTheLook:

    @staticmethod
    def on_second(net, **options):
        net.first.stop()
        made = station(net, **options)
        return made, Reader(net, made)

    def test_it_delays_no_packet_and_ends_the_batch(self, net):
        # In the middle of a batch of 200: the next packet is the next even
        # second's, from the first, on a batch asked of the first.
        made, read = self.on_second(net)
        net.first.start()
        net.first.started = E - 600
        read.until(59)
        assert net.first.connects == [0.0]
        read.until(70)
        assert net.first.connects == [0.0, pytest.approx(60.1, abs=.1)]
        assert every_even_second(read.stamps()) and read.longest_freeze() < 2.2
        assert read.from_second()[-1] == 60
        asked = [line for _when, line in net.first.asked if line.startswith('ADVLOOP')]
        assert asked == ['ADVLOOP 100 30 %d' % (E + 60 - 64), 'ADVLOOP 100 200 %d' % (E + 60)]
        assert len(net.open_sockets()) == 1 and made.port.socket.timeout == 5.0

    def test_a_first_that_has_not_run_a_minute_is_left(self, net):
        _made, read = self.on_second(net)
        net.first.start()
        net.first.started = E + 10
        read.until(70)
        assert read.from_second()[-1] == read.stamps()[-1]
        read.until(130)
        assert read.from_second()[-1] == 120

    def test_a_second_whose_clock_has_run_off_does_not_keep_the_driver(self, net):
        # In a long outage, without its time source: the first is judged by
        # its own clock.
        _made, read = self.on_second(net)
        real = net.second.frame
        net.second.frame = lambda stamp: real(stamp + 8)
        net.second.clock = 8.0
        net.first.start()
        net.first.started = E - 600
        read.until(130)
        assert read.got[-1][1]['inTemp'] == 60.0

    def test_a_second_whose_frames_cannot_be_decoded_does_not_keep_the_driver(self, net):
        made, read = self.on_second(net)
        read.until(20)
        net.second.frame = lambda stamp: combined_7(stamp, loop2=dict(packet_type=7))
        net.first.start()
        net.first.started = E - 600
        read.until(70)
        assert made.port.reading is made.port.first

    def test_a_driver_that_is_behind_catches_up_before_it_goes_back(self, net):
        # WeeWX is busy for two minutes, and the first has restarted in that
        # time: only the second holds all that was missed.
        made, read = self.on_second(net)
        read.until(130)
        net.after(150, net.first.start)
        net.advance(E + 250)
        read.until(330)
        assert every_even_second(read.stamps())
        assert made.port.reading is made.port.first

    def test_one_a_beat_behind_is_taken(self, net):
        _made, read = self.on_second(net)
        net.first.start()
        net.first.started, net.first.lag = E - 600, 2.05
        read.until(70)
        assert read.from_second()[-1] == 60 and every_even_second(read.stamps())

    def test_a_minute_that_comes_in_pieces_is_taken(self, net, monkeypatch):
        _made, read = self.on_second(net)
        net.first.start()
        net.first.started = E - 600
        real = Socket.recv
        monkeypatch.setattr(Socket, 'recv', lambda self, n, *flags: real(
            self, min(n, 100) if self.console is net.first else n, *flags))
        read.until(70)
        assert read.from_second()[-1] == 60

    @pytest.mark.parametrize('fault', ['bad crc', 'a missing beat', 'old frames'])
    def test_a_minute_that_is_not_whole_is_refused(self, net, fault):
        made, read = self.on_second(net)
        net.first.start()
        net.first.started = E - 600
        if fault == 'bad crc':
            net.first.sends_bad_crc = True
        elif fault == 'a missing beat':
            has = net.first.has_frame
            net.first.has_frame = lambda stamp: stamp != E + 30 and has(stamp)
        else:
            real = net.first.frame
            net.first.frame = lambda stamp: real(stamp - 20)
        read.until(70)
        assert made.port.on_second and len(net.open_sockets()) == 1
        assert every_even_second(read.stamps())
        # Refused by the look, and not taken and given up again.
        assert len(net.first.connects) == 2 and len(net.second.connects) == 1

    def test_looks_that_fail_are_not_failures_of_the_second(self, net, caplog):
        _made, read = self.on_second(net)
        net.first.stop(silent=True)
        with caplog.at_level(logging.INFO):
            read.until(5)
            caplog.clear()
            read.until(900)
        assert len(net.first.connects) == 1 + 14
        # Each costs half a second between two frames, and not a line.
        assert read.longest_freeze() < 2.7 and lines(caplog) == []
        assert every_even_second(read.stamps()) and len(net.second.connects) == 1

    def test_the_first_look_is_a_minute_after_the_change(self, net):
        # Not a minute after a look of an earlier outage.
        made, read = self.on_second(net)
        net.first.start()
        net.first.started = E - 600
        read.until(200)
        assert made.port.reading is made.port.first
        net.after(201, net.first.stop)
        read.until(240)
        looks = len(net.first.connects)
        read.until(255)
        assert made.port.on_second and len(net.first.connects) == looks

    def test_a_name_server_that_does_not_answer_costs_one_look_up_in_ten_minutes(self, net):
        made, read = self.on_second(net)
        net.first.stop(silent=True)
        del net.names['console1']
        net.lookup_takes = 10.0
        net.lookups.clear()
        read.until(1300)
        assert [name for _when, name in net.lookups] == ['console1', 'console1']
        assert net.lookups[1][0] - net.lookups[0][0] >= 599.9

    def test_a_first_that_has_moved_is_found(self, net):
        made, read = self.on_second(net)
        net.at['10.0.0.9'] = net.at.pop('10.0.0.1')
        net.at['10.0.0.1'] = Console(net, 'none', '10.0.0.1', 0)
        net.at['10.0.0.1'].stop()
        net.names['console1'] = '10.0.0.9'
        net.first.start()
        net.first.started = E - 600
        read.until(700)
        assert made.port.reading is made.port.first

    def test_a_name_that_cannot_be_looked_up_uses_the_address_kept(self, net):
        read = Reader(net, station(net)).until(20)
        net.names.clear()
        net.after(21, net.first.stop)
        net.after(24, net.first.start)
        read.until(40)
        assert read.from_second() == [] and net.first.connects[-1] == 26.0


    def test_a_name_not_found_at_the_start_is_found_at_the_next_look(self, net):
        # WeeWX is up before the name server: the look-up fails at once.
        del net.names['console1']
        made = station(net)
        assert made.port.on_second
        net.names['console1'] = '10.0.0.1'
        read = Reader(net, made).until(70)
        assert made.port.reading is made.port.first and read.got[-1][1]['inTemp'] == 60.0

    def test_a_name_never_found_does_not_hold_up_the_second_each_time(self, net):
        del net.names['console1']
        net.lookup_takes = 10.0
        made = station(net)
        assert made.port.on_second and len(net.lookups) == 2
        read = Reader(net, made).until(25)
        net.after(26, net.second.stop)
        net.after(29, net.second.start)
        read.until(55)
        assert len(net.lookups) == 2 and read.longest_freeze() < 8

    def test_dead_name_servers_do_not_hold_up_the_second(self, net):
        read = Reader(net, station(net)).until(20)
        net.names.clear()
        net.lookup_takes = 10.0
        net.after(21, net.first.stop)
        read.until(60)
        assert read.from_second() and read.longest_freeze() < 7

    def test_two_that_have_both_moved_are_found(self, net):
        read = Reader(net, station(net)).until(20)
        net.advance(E + 700)
        for console, address in ((net.first, '10.0.0.8'), (net.second, '10.0.0.9')):
            console.stop()
            net.at[console.address] = Console(net, 'none', console.address, 0)
            net.at[console.address].listening = False
            net.at[address] = console
            net.names['console1' if console is net.first else 'console2'] = address
            console.start()
        read.until(720)
        assert read.got[-1][1]['dateTime'] > E + 700


class TestTheStart:
    """The second is connected to once when WeeWX starts and the first
    answers, so that what is wrong with it is known then."""

    @staticmethod
    def said(net, caplog, **options):
        with caplog.at_level(logging.INFO):
            made = bare_station(port=port(**options), archive_interval_=300)
            made.port.openPort()
        assert made.port.reading is made.port.first and len(net.open_sockets()) == 1
        return [(r.levelname, r.getMessage()) for r in caplog.records
                if r.getMessage().startswith('The second console')]

    def test_one_that_can_be_used(self, net, caplog):
        assert self.said(net, caplog) == [
            ('INFO', 'The second console, console2, answers, and is read when the first, console1, '
                     'does not.')]
        assert net.second.connects == [0.0] and net.first.connects == [0.0]

    def test_one_that_is_away_is_said_to_be_away(self, net, caplog):
        net.second.stop()
        assert self.said(net, caplog) == [
            ('ERROR', 'The second console, console2, does not answer now (console2 port 22222: '
                      '[Errno 111] Connection refused).  It is tried again when the first does not '
                      'answer.')]

    def test_one_that_cannot_be_used_is_said_so_once(self, net, caplog):
        net.second.interval = 1
        (line,) = self.said(net, caplog)
        assert 'is not used: its archive interval' in line[1]

    @pytest.mark.parametrize('options', [dict(second_host='console2..example'),
                                         # 'console2, console3' in weewx.conf.
                                         dict(second_host=['console2', 'console3']),
                                         dict(second_tcp_port='222222')])
    def test_a_name_or_port_that_cannot_be_one_is_said_and_stops_nothing(self, net, caplog,
                                                                         options):
        made = VantageNext._port_factory(dict(dict(type='advantage', host='console1',
                                                   second_host='console2'), **options))
        made.openPort()
        assert any('does not answer now' in x for x in lines(caplog))
        read = Reader(net, bare_station(port=made, archive_interval_=300)).until(20)
        net.after(21, net.first.stop)
        net.after(50, net.first.start)
        read.until(60)
        assert read.from_second() == []


class TestShutdown:
    """weewxd's Terminate, raised inside whatever the driver is doing, passes
    through, and closing the port then leaves no socket."""

    @pytest.mark.parametrize('where', ['a look', 'both tried', 'the read'])
    def test_it_stops_and_leaves_no_socket(self, net, where):
        def terminate():
            raise Terminate()
        made = station(net)
        read = Reader(net, made).until(20)
        if where == 'the read':
            net.after(21, terminate)
        else:
            net.first.stop(silent=True)
            if where == 'both tried':
                net.second.stop(silent=True)
                net.after(27, terminate)
            else:
                # The first look begins about 85 and takes half a second.
                read.until(80)
                net.after(85.3, terminate)
        with pytest.raises(Terminate):
            read.until(120)
        made.closePort()
        assert net.open_sockets() == []


# ===============================================================================
#                        What is taken from the second
# ===============================================================================

class TestLoop:

    def test_a_second_a_beat_behind_repeats_no_packet(self, net):
        net.second.lag = 4.5
        net.first.clicks = lambda t: 10
        net.second.clicks = lambda t: 50
        read = Reader(net, station(net)).until(20)
        net.first.stop()
        read.until(60)
        assert every_even_second(read.stamps()) and read.from_second()
        assert not any(packet['rain'] for _when, packet in read.got)

    @pytest.mark.parametrize('first, second', [(10, 50), (50, 10)])
    def test_the_days_totals_of_two_consoles_make_no_rain(self, net, first, second, caplog):
        # One tip on each, at 41 s after E and at 161.
        tips = lambda t: (t >= E + 41) + (t >= E + 161)
        net.first.clicks = lambda t: first + tips(t)
        net.second.clicks = lambda t: second + tips(t)
        read = Reader(net, station(net)).until(20)
        net.after(21, net.first.stop)
        net.after(60, net.first.start)
        caplog.set_level(logging.INFO)
        read.until(200)
        assert read.from_second() and read.stamps()[-1] > read.from_second()[-1]
        rain = {packet['dateTime'] - E: packet['rain'] for _when, packet in read.got
                if packet['rain']}
        assert rain == {42: pytest.approx(0.01), 162: pytest.approx(0.01)}
        assert not any('counter reset' in x for x in lines(caplog))

    def test_rain_is_counted_by_the_bucket_of_the_console_read(self, net, caplog):
        net.second.bucket = 1                                  # 0.2 mm
        for console in (net.first, net.second):
            console.clicks = lambda t: (t - E) // 30
        made = station(net)
        read = Reader(net, made).until(20)
        net.first.stop()
        read.until(62)
        tip = {packet['dateTime'] - E: packet['rain'] for _when, packet in read.got}
        assert tip[60] == pytest.approx(0.2 / 25.4, abs=1e-4)
        assert [x for x in lines(caplog) if 'rain bucket' in x] == [
            "The rain bucket of console2 is type 1, and console1 said type 0.  Each one's rain is "
            "counted by its own; if one collector feeds both, one setting is wrong."]

    def test_what_is_another_rooms_is_left_out(self, net):
        read = Reader(net, station(net)).until(20)
        assert all(key in read.got[-1][1] for key in INSIDE)
        net.first.stop()
        read.until(60)
        packet = read.got[-1][1]
        assert not any(key in packet for key in INSIDE)
        assert packet['barometer'] == 30.0 and 'outTemp' in packet

    def test_second_inside_takes_it(self, net):
        net.first.stop()
        read = Reader(net, station(net, second_inside='true'))
        packet = read.take()
        assert all(key in packet for key in INSIDE) and packet['inTemp'] == 70.0

    def test_packets_not_received_are_said_of_the_console_that_lacks_them(self, net, caplog):
        read = Reader(net, station(net)).until(20)
        net.second.started = E + 40
        net.first.stop()
        read.until(60)
        assert [x for x in lines(caplog) if 'not received' in x][0].startswith(
            'LOOP: 9 packets not received: the console console2 sent nothing')


class TestARainCollectorCodeWithNoCollector:
    """A console whose setup holds 3 for its rain collector: the driver reads
    it, leaves its rain out, and says so when the code comes, not with every
    batch (VantageNext._set_rain_bucket)."""

    LINE = ("The rain collector code of the console %s is 3, which is none the driver knows "
            "(0, 1 or 2).  Rain is left out of what is read from it while it holds that code.")

    @staticmethod
    def said(caplog):
        return [x for x in lines(caplog) if 'rain collector code' in x]

    @staticmethod
    def started(net):
        """A station as WeeWX starts it: the port opened, then the driver's
        own setup read from the console that answered, a tip every 30 s on
        both consoles."""
        for console in (net.first, net.second):
            console.clicks = lambda t: (t - E) // 30
        made = station(net)
        made._setup()
        return made

    @staticmethod
    def rain_of(read, since):
        """The packets read since, as (whether a day's rain was decoded,
        whether any rain was counted)."""
        packets = [packet for when, packet in read.got if when >= since]
        assert packets
        return (all('dayRain' in packet for packet in packets),
                any(packet.get('rain') for packet in packets))

    def test_the_second_holds_it(self, net, caplog):
        net.second.bucket = 3
        with caplog.at_level(logging.INFO):
            made = self.started(net)
            read = Reader(net, made).until(70)
            # On the first, whose code is 0: nothing said, rain read.
            assert self.said(caplog) == [] and made.rain_bucket_size == '0.01 inches'
            assert self.rain_of(read, 0) == (True, True)
            net.first.stop()
            read.until(200)
            # On the second: said once, over many batches, and no rain.
            assert made.port.on_second and len(read.from_second()) > 30
            assert self.said(caplog) == [self.LINE % 'console2']
            assert (made.rain_bucket_type, made.rain_bucket_size) == (3, 'unknown')
            assert not any('dayRain' in packet or packet.get('rain')
                           for _when, packet in read.got if 'inTemp' not in packet)
            # Back on the first: rain again, the name right, nothing said.
            net.first.start()
            read.until(400)
            assert not made.port.on_second
            assert (made.rain_bucket_type, made.rain_bucket_size) == (0, '0.01 inches')
            assert self.rain_of(read, 340) == (True, True)
            assert self.said(caplog) == [self.LINE % 'console2']
            # A second move to it: said once more.
            net.first.stop()
            read.until(600)
            assert made.port.on_second
            assert self.said(caplog) == [self.LINE % 'console2'] * 2

    def test_the_first_holds_it_at_the_start_and_is_put_right(self, net, caplog):
        net.first.bucket = 3
        with caplog.at_level(logging.INFO):
            made = self.started(net)
            # The setup says it; the batches that follow hold the same code
            # and say nothing more.
            read = Reader(net, made).until(70)
            assert self.said(caplog) == [self.LINE % 'console1']
            assert (made.rain_bucket_type, made.rain_bucket_size) == (3, 'unknown')
            assert self.rain_of(read, 0) == (False, False)
            # Put right on a connection that stays up: taken with the next
            # batch (200 packets, 400 s), the name with it, and nothing said.
            net.first.bucket = 0
            read.until(100)
            assert made.rain_bucket_type == 3           # the batch in hand
            read.until(900)
            assert not made.port.on_second and not net.first.connects[1:]
            assert (made.rain_bucket_type, made.rain_bucket_size) == (0, '0.01 inches')
            assert self.rain_of(read, 840) == (True, True)
            assert self.said(caplog) == [self.LINE % 'console1']

    def test_a_program_writes_it_to_the_console_being_read(self, net, caplog):
        with caplog.at_level(logging.INFO):
            made = self.started(net)
            read = Reader(net, made).until(70)
            assert self.said(caplog) == []
            net.first.bucket = 3
            # With the next batch (200 packets, 400 s): said once, however
            # many batches follow, and no rain.
            read.until(1800)
            assert not made.port.on_second and not net.first.connects[1:]
            assert self.said(caplog) == [self.LINE % 'console1']
            assert self.rain_of(read, 840) == (False, False)

    def test_a_start_on_the_second_and_the_first_holds_it(self, net, caplog):
        net.first.bucket = 3
        net.first.stop()
        with caplog.at_level(logging.INFO):
            made = self.started(net)
            read = Reader(net, made).until(70)
            # The setup read the second, which is the one that answered.
            assert made.port.on_second and self.said(caplog) == []
            assert self.rain_of(read, 0) == (True, True)
            net.first.start()
            read.until(300)
            assert not made.port.on_second
            assert self.said(caplog) == [self.LINE % 'console1']
            assert self.rain_of(read, 240) == (False, False)

    def test_both_hold_it(self, net, caplog):
        net.first.bucket = net.second.bucket = 3
        with caplog.at_level(logging.INFO):
            made = self.started(net)
            read = Reader(net, made).until(70)
            assert self.said(caplog) == [self.LINE % 'console1']
            net.first.stop()
            read.until(200)
            # The code held does not change with the move, and the console
            # does: the second is named too, once over many batches.
            assert made.port.on_second and len(read.from_second()) > 30
            assert self.said(caplog) == [self.LINE % 'console1', self.LINE % 'console2']
            assert (made.rain_bucket_type, made.rain_bucket_size) == (3, 'unknown')
            # And the first again when it is gone back to.
            net.first.start()
            read.until(400)
            assert not made.port.on_second
            assert self.said(caplog) == [self.LINE % 'console1', self.LINE % 'console2',
                                         self.LINE % 'console1']
            assert self.rain_of(read, 0) == (False, False)

    def test_neither_holds_it(self, net, caplog):
        net.second.bucket = 2
        with caplog.at_level(logging.INFO):
            made = self.started(net)
            read = Reader(net, made).until(70)
            net.first.stop()
            read.until(200)
            assert made.port.on_second and self.said(caplog) == []
            assert (made.rain_bucket_type, made.rain_bucket_size) == (2, '0.1 mm')
            # With the same code on both, a move says nothing either.
            net.second.bucket = 0
            net.first.start()
            read.until(400)
            net.first.stop()
            read.until(600)
            assert made.port.on_second and self.said(caplog) == []

    def test_a_download_from_the_second_that_holds_it(self, net, caplog):
        # The archive path takes the code as the LOOP path does: it is the
        # first one WeeWX reaches after a start.
        net.second.bucket = 3
        with caplog.at_level(logging.INFO):
            made = self.started(net)
            net.first.stop()
            net.sleep(6)
            records = list(made.genArchiveRecords(E - 900))
            assert made.port.on_second and len(records) == 3
            assert not any('rain' in record or 'rainRate' in record for record in records)
            assert all('outTemp' in record for record in records)
            assert self.said(caplog) == [self.LINE % 'console2']
            assert (made.rain_bucket_type, made.rain_bucket_size) == (3, 'unknown')


class TestRecords:

    @staticmethod
    def stamps(records):
        return [record['dateTime'] - E for record in records]

    def test_a_download_meets_the_outage(self, net):
        made = station(net)
        net.first.stop()
        net.sleep(6)
        records = list(made.genArchiveRecords(E - 900))
        assert self.stamps(records) == [-600, -300, 0] and made.port.on_second
        assert not any(key in record for record in records for key in INSIDE)
        assert all(record['interval'] == 5 for record in records)
        # What is kept of the first is what the first said.
        assert made.port.first.clock_at == E

    def test_the_change_in_the_middle_of_a_download(self, net, monkeypatch):
        monkeypatch.setattr(vantagenext, 'ADVANTAGE_DMP_MAX', 2)
        made = station(net)
        records = made.genArchiveRecords(E - 1800)
        assert self.stamps([next(records), next(records)]) == [-1500, -1200]
        net.first.stop()
        assert self.stamps(records) == [-900, -600, -300, 0]
        # The oldest was asked for on the second's connection, once.
        asked = [line for _when, line in net.second.asked if line.startswith('ADVDMP')]
        assert asked[0] == 'ADVDMP 0 1 60' and asked.count('ADVDMP 0 1 60') == 1
        assert asked[1] == 'ADVDMP %d 2 60' % (E - 1200)

    def test_the_clock_check_meets_the_outage(self, net):
        made = station(net)
        made._now = lambda: net.now
        net.first.stop(silent=True)
        for s in net.sockets:
            s.cut = True
        assert made.getTime() == pytest.approx(net.now, abs=0.01) and made.port.on_second

    def test_the_reopen_loop_follows_the_rule(self, net):
        made = station(net)
        net.first.stop(silent=True)
        made._reopen_port()
        assert made.port.on_second and len(net.open_sockets()) == 1

    @pytest.mark.parametrize('since', [E - 5 * 86400, None])
    def test_a_second_too_young_is_not_asked_for_what_it_lacks(self, net, since, caplog):
        net.second.records_from = E - 1200
        net.first.stop()
        made = station(net)
        caplog.clear()
        for _period in range(4):
            assert list(made.genArchiveRecords(since)) == []
            net.sleep(300)
        said = [x for x in lines(caplog) if 'archive records' in x]
        assert len(said) == 1 and 'wait for the first console, for up to 12 hours' in said[0]
        # The first is back: all of it.
        net.first.start()
        made.port._looked_at = 0
        made.protocol._last_stamp = int(net.now) // 2 * 2
        net.first.started = net.now - 600
        assert made.port.look(made.protocol._last_stamp)
        assert made.port.first.trouble_at is None
        filled = list(made.genArchiveRecords(since or E - 1500))
        assert filled[0]['dateTime'] <= E - 1200 + 300

    def test_the_wait_for_the_first_ends(self, net, caplog):
        net.second.records_from = E - 1200
        net.first.stop()
        made = station(net)
        net.advance(E + 12 * 3600 - 10)
        assert list(made.genArchiveRecords(E - 86400)) == []
        net.advance(E + 12 * 3600 + 10)
        caplog.clear()
        records = list(made.genArchiveRecords(E - 86400))
        assert self.stamps(records)[0] == -900 and self.stamps(records)[-1] == 43200
        assert len(lines(caplog)) == 1 and 'will not be fetched' in lines(caplog)[0]

    def test_a_second_with_no_records(self, net, caplog):
        net.second.records_from = E + 86400
        net.first.stop()
        made = station(net)
        assert list(made.genArchiveRecords(E - 600)) == []
        assert 'which has no records' in lines(caplog)[-1]

    def test_a_gap_both_consoles_have_is_passed(self, net, caplog):
        net.second.no_records_between = (E - 1800, E - 600)
        net.first.stop()
        made = station(net)
        caplog.clear()
        assert self.stamps(made.genArchiveRecords(E - 1800)) == [-300, 0]
        assert [x for x in lines(caplog) if 'has no record of' in x] == lines(caplog) \
            and len(lines(caplog)) == 1

    def test_weewx_fills_a_divided_interval_from_the_first(self, net):
        # Through WeeWX's own accumulator: the inside readings the first did
        # send, and its last word on the battery.
        made = station(net)
        read = Reader(net, made)
        net.after(101, net.first.stop)
        read.until(301)
        accum = weewx.accum.Accum(weeutil.weeutil.TimeSpan(E, E + 300))
        for _when, packet in read.got:
            if E < packet['dateTime'] <= E + 300:
                accum.addRecord(packet)
        (record,) = made.genArchiveRecords(E)
        assert 'inTemp' not in record
        accum.augmentRecord(record)
        assert record['inTemp'] == pytest.approx(60.0) and record['upsOnBattery'] == 0
        # An interval wholly on the second has none.
        read.got.clear()
        net.first.stop()
        read.until(601)
        accum = weewx.accum.Accum(weeutil.weeutil.TimeSpan(E + 300, E + 600))
        for _when, packet in read.got:
            if E + 300 < packet['dateTime'] <= E + 600:
                accum.addRecord(packet)
        (record,) = made.genArchiveRecords(E + 300)
        accum.augmentRecord(record)
        assert record.get('inTemp') is None and record.get('upsRuntime') is None


    def test_the_first_left_on_battery_and_a_copy_of_the_inside_reading(self, net):
        # Through WeeWX's own services: a station that copies the console's
        # own room to extraTemp3, a name no console here sends.
        class Engine:
            def bind(self, *args):
                pass
        calibrate = weewx.engine.StdCalibrate(Engine(), configobj.ConfigObj(
            {'StdCalibrate': {'Corrections': {'extraTemp3': 'inTemp'}}}))
        net.first.frame = lambda stamp: combined_7(
            stamp, ups=(1200, 50, 500, 1), loop1=dict(inTemp=600), loop2=dict(inTemp=600))
        made = station(net)
        read = Reader(net, made)
        net.after(101, net.first.stop)
        accum = weewx.accum.Accum(weeutil.weeutil.TimeSpan(E, E + 300))
        while net.now < E + 301:
            packet = read.take()
            calibrate.new_loop_packet(weewx.Event(weewx.NEW_LOOP_PACKET, packet=packet))
            assert ('extraTemp3' in packet) == ('inTemp' in packet)
            if E < packet['dateTime'] <= E + 300:
                accum.addRecord(packet)
        (record,) = made.genArchiveRecords(E)
        calibrate.new_archive_record(weewx.Event(weewx.NEW_ARCHIVE_RECORD, record=record,
                                                 origin='hardware'))
        accum.augmentRecord(record)
        assert record['extraTemp3'] == pytest.approx(60.0)
        assert record['upsOnBattery'] == 1

    def test_the_change_in_the_middle_of_a_download_to_a_young_second(self, net, monkeypatch):
        monkeypatch.setattr(vantagenext, 'ADVANTAGE_DMP_MAX', 2)
        net.second.records_from = E - 600
        made = station(net)
        records = made.genArchiveRecords(E - 1800)
        assert self.stamps([next(records), next(records)]) == [-1500, -1200]
        net.first.stop()
        assert list(records) == []


class TestTheSettings:

    def test_a_second_with_another_interval_is_not_used(self, net, caplog):
        net.second.interval = 1
        read = Reader(net, station(net)).until(20)
        net.first.stop()
        net.after(80, net.first.start)
        read.until(100)
        assert read.from_second() == []
        assert [x for x in lines(caplog) if x.startswith('The second console')] == [
            "The second console, console2, is not used: its archive interval is 60 s and the "
            "first console's is 300 s; set the two alike."]

    def test_an_interval_changed_on_both_is_followed(self, net):
        read = Reader(net, station(net)).until(20)
        net.first.interval = net.second.interval = 10
        net.after(21, net.first.stop)
        net.after(24, net.first.start)
        read.until(40)
        net.after(41, net.first.stop)
        read.until(60)
        assert read.from_second()

    def test_one_changed_on_both_while_weewx_runs_is_known_before_the_outage(self, net):
        # A console keeps its connections when its interval is changed: the
        # next LOOP batch reads it again.  WeeWX begins one at every archive
        # period, and one ends by itself after 200 packets.
        read = Reader(net, station(net)).until(20)
        net.first.interval = net.second.interval = 10
        read.until(420)
        net.first.stop()
        read.until(460)
        assert read.from_second()

    def test_the_first_lost_as_its_settings_are_read_again(self, net, monkeypatch):
        made = station(net)
        real = Socket.command

        def command(self, line):
            if line.startswith(b'EEBRD') and self.console is net.first:
                net.first.stop(silent=True)
                return
            real(self, line)
        monkeypatch.setattr(Socket, 'command', command)
        read = Reader(net, made).until(20)
        assert read.from_second() and every_even_second(read.stamps())
        assert made.port.on_second and len(net.open_sockets()) == 1

    def test_a_second_whose_clock_is_wrong_is_not_used(self, net, caplog):
        net.second.clock = 3.2
        read = Reader(net, station(net)).until(20)
        net.first.stop()
        net.after(60, net.first.start)
        read.until(80)
        assert read.from_second() == []
        assert [x for x in lines(caplog) if x.startswith('The second console')] == [
            "The second console, console2, is not used: its clock is +3.2 s from the first "
            "console's; keep the two in step."]

    def test_a_clock_that_has_gone_wrong_since_the_start(self, net):
        # With no downloads at all, as when WeeWX makes the records itself.
        read = Reader(net, station(net)).until(20)
        net.second.clock = 40.0
        read.until(4000)
        net.first.stop()
        net.after(4030, net.first.start)
        read.until(4060)
        assert read.from_second() == []

    @pytest.mark.parametrize('first, second, used', [(0.0, 0.9, True), (0.0, -0.9, True),
                                                     (0.0, -1.1, False), (50.0, 50.5, True)])
    def test_the_clocks_are_compared_with_each_other(self, net, first, second, used):
        net.first.clock, net.second.clock = first, second
        made = station(net)
        assert (made.port.second.refused is None) == used

    def test_a_first_not_heard_for_an_hour_is_not_compared_with(self, net):
        made = station(net)
        net.first.stop()
        net.second.stop()
        with pytest.raises(weewx.WeeWxIOError):
            made.port.wakeup_console(4)
        net.second.clock = 3.0
        net.second.start()
        net.advance(E + 3500)
        with pytest.raises(weewx.WeeWxIOError):
            made.port.wakeup_console(1)
        net.advance(E + 3700)
        made.port.wakeup_console(1)
        assert made.port.on_second

    def test_a_second_of_an_old_protocol_is_not_used(self, net, caplog):
        net.second.protocol = 3
        net.first.stop()
        with pytest.raises(weewx.WeeWxIOError, match='needs 4 or later'):
            station(net)

    def test_a_run_begun_on_the_second_goes_to_a_first_that_differs(self, net, caplog):
        net.first.interval = 1
        net.first.stop()
        made = station(net)
        read = Reader(net, made)
        read.until(10)
        # Nothing is known of the first but by its own word.
        assert made.port.first.interval is None and made.port.second.interval == 300
        net.first.start()
        net.first.started = E - 600
        read.until(80)
        assert made.port.reading is made.port.first
        assert 'The archive interval of console1 is 60 s, and console2 said 300 s.  Set the ' \
               'two alike, and restart WeeWX.' in lines(caplog)


# ===============================================================================
#                          Who has a second console
# ===============================================================================

class TestTheOptions:

    def test_they_are_logged(self, net, caplog):
        with caplog.at_level(logging.INFO):
            made = port()
        assert type(made) is AdvantagePair and not made.second_inside
        said = lines(caplog)
        for line in ('second_host        : console2 (weewx.conf)',
                     'second_tcp_port    : 22222 (default)',
                     'second_inside      : False (default)'):
            assert line in said

    def test_loop_request_is_said_to_be_unused_as_with_one_console(self, net, caplog):
        with caplog.at_level(logging.INFO):
            station(net, loop_request='2')
        assert sum(x.startswith('loop_request       : not used for the LOOP packets')
                   for x in lines(caplog)) == 1

    def test_the_seconds_own_port(self, net):
        assert (port(second_tcp_port='22223').second.port) == 22223

    def test_the_same_console_twice_is_one(self, net, caplog):
        made = VantageNext._port_factory(dict(type='advantage', host='console1',
                                              second_host='console1'))
        assert type(made) is AdvantageWrapper
        assert 'second_host        : not used: it is the console host names' in lines(caplog)
        # On another port it is another console.
        made = VantageNext._port_factory(dict(type='advantage', host='console1',
                                              second_host='console1', second_tcp_port='22223'))
        assert type(made) is AdvantagePair

    @pytest.mark.parametrize('other', [dict(type='serial', port='/dev/vantage'),
                                       dict(type='ethernet', host='console1')])
    def test_the_other_types_do_not_use_them(self, net, caplog, other):
        with caplog.at_level(logging.INFO):
            made = VantageNext._port_factory(dict(other, second_host='console2'))
        assert not isinstance(made, AdvantageWrapper)
        assert 'second_host        : not used with type = %s' % other['type'] in lines(caplog)

    def test_weectl_device_never_reaches_the_second(self, net):
        net.first.stop()
        with pytest.raises(weewx.WeeWxIOError):
            VantageNext(type='advantage', host='console1', second_host='console2')
        assert net.second.connects == []

    def test_a_slow_answer_at_the_start_is_ridden_out(self, net, monkeypatch):
        class Weewxd(VantageNext):
            reads_second_console = True
        real = Socket.command

        def command(self, line):
            if line == b'WRD\x12M' and self.console is net.first:
                return
            real(self, line)
        monkeypatch.setattr(Socket, 'command', command)
        made = Weewxd(type='advantage', host='console1', second_host='console2')
        assert made.port.on_second and made.hardware_type == 16

    def test_weewxd_does(self, net):
        net.first.stop()

        class Weewxd(VantageNext):
            reads_second_console = VantageNextService.reads_second_console
        made = Weewxd(type='advantage', host='console1', second_host='console2')
        assert made.port.on_second and made.archive_interval == 300

    def test_without_a_second_a_stall_is_ridden_out(self, net):
        made = bare_station(port=VantageNext._port_factory(
            dict(type='advantage', host='console1')), archive_interval_=300)
        made.port.openPort()
        read = Reader(net, made).until(20)
        net.first.lag = 7.0
        read.until(60)
        assert net.first.connects == [0.0] and every_even_second(read.stamps())
