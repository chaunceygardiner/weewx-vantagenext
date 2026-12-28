# -*- coding: utf-8 -*-
#
#    VantageNext Copyright (c) 2020-2026 John A Kline <john@johnkline.com>
#    Largely based on Vantage driver:
#    Copyright (c) 2009-2026 Tom Keffer <tkeffer@gmail.com>
#
#    See the file LICENSE.txt for your full rights.
#
"""Classes and functions for interfacing with a Davis VantagePro, VantagePro2,
or VantageVue weather station"""


import datetime
import inspect
import json
import logging
import math
import os
import random
import re
import stat
import struct
import sys
import time

import weeutil.weeutil
import weewx.accum
import weewx.drivers
import weewx.engine
import weewx.units
from weeutil.weeutil import to_bool, to_int, to_sorted_string
from weeutil.weeutil import startOfDay
from weewx.crc16 import crc16

log = logging.getLogger(__name__)

DRIVER_NAME = 'VantageNext'
DRIVER_VERSION = '3.5'

# Where to send someone whose logger memory has gone bad.
CORRUPT_MEMORY_URL = ("https://github.com/weewx/weewx/wiki/"
                      "Troubleshooting-the-Davis-Vantage-station#corrupt-station-memory")

int2byte = struct.Struct(">B").pack

# No read waits less than this for the console.  The console sends no LOOP
# packets from its own midnight until about three seconds after it, then takes
# up its 2 s cadence again by itself: 16 undisturbed console midnights on a
# VP2 console (2026-10-09) put the last packet before midnight at -0.9 s and
# the first after it at +3.2 to +3.3, a gap of 4.13 to 4.19 s (one of 3.90).
# The console sets that cadence, not the LOOP command, and a 4 s read timeout
# gave up on about half of all nights (45% of 991 console-nights on seven
# Envoys, 2024-2026) just as the console started sending again -- the "got 0"
# line a few seconds after midnight, a restarted batch and a few seconds of
# LOOP lost.  3.1 made it 4.5, one quarter-second step of the console's
# cadence above that gap.  Two longer silences were measured in November 2026,
# on seven Envoys and a WeatherLinkIP.  The gap across midnight is not the
# same every night: 4.23 to 4.46 s on every Envoy on the night the clocks went
# back (4.05 at most on any other night there), and 4.4 to 4.5 s on many nights
# behind the WeatherLinkIP.  And on some nights a console pauses its LOOP packets several
# times in the first minutes after midnight, for 3 to 4.5 s (the cause is not
# known): a pause of 4.5 s ended a 4.5 s read with part of the next packet,
# four times in a month.  5.0 is two quarter-second steps above the longest of
# these that was measured.  One more silence was not: on the night the clocks
# went back one console's outlasted a 4.5 s read, by how much is not known,
# and 5.0 is not shown to cover it.  A healthy console answers within 2.25 s,
# so the wait over that is paid only while the console is silent.  The floor
# is the same for every connection type, an advantage console included (which
# has no such silence): the driver's own waits are worked out from it.  A
# configured timeout is used when it is longer, raised (and said so at
# startup) when it is shorter.
MIN_READ_TIMEOUT = 5.0

# The clock that intervals are measured on: a clock set cannot stretch or skip
# them.  A module name, so that tests can replace it.
_monotonic = time.monotonic

if sys.version_info[0] < 3 or (sys.version_info[0] == 3 and sys.version_info[1] < 9):
    raise weewx.UnsupportedFeature(
        "weewx-vantagenext requires Python 3.9 or later, found %s.%s" % (sys.version_info[0], sys.version_info[1]))

if weewx.__version__ < "5":
    raise weewx.UnsupportedFeature(
        "weewx-vantagenext requires WeeWX 5, found %s" % weewx.__version__)


def loader(config_dict, engine):
    return VantageNextService(engine, config_dict)


def configurator_loader(config_dict):  # @UnusedVariable
    return VantageNextConfigurator()


def confeditor_loader():
    return VantageNextConfEditor()


# A few handy constants:
_ack = b'\x06'
_resend = b'\x15'  # NB: The Davis documentation gives this code as 0x21, but it's actually decimal 21
# What an advantage console answers a command it refuses with, in place of
# the reply: one byte, and nothing after it.
_nak = b'\x21'

# ===============================================================================
#                           class ShortReadIOError
# ===============================================================================
class ShortReadIOError(weewx.WeeWxIOError):
    """Exception raised when too few bytes read from serial port."""


class ConsoleRefused(weewx.WeeWxIOError):
    """An advantage console refused a command: it answered with its NAK, one
    byte, in place of the reply.  The console would refuse the same command
    the same way, so it is not tried again, and the connection, whose place
    is known, is kept.  A WeeWxIOError, so that whatever catches a command
    that failed catches this."""

# ===============================================================================
#                           class BaseWrapper
# ===============================================================================

class BaseWrapper:
    """Base class for (Serial|Ethernet)Wrapper"""
    # The rate of the console's serial side: GETTIME's time on the wire comes
    # from it.  SerialWrapper replaces it with the configured baudrate; a
    # WeatherLinkIP's serial side runs at this rate.
    baudrate = 19200
    # Whether the console at the other end stamps its LOOP packets and archive
    # records with its own time (AdvantageWrapper; see "An advantage console").
    stamped = False


    def __init__(self, wait_before_retry, command_delay, timeout=MIN_READ_TIMEOUT):

        self.wait_before_retry = wait_before_retry
        self.command_delay = command_delay
        self.timeout = timeout             # the read timeout the device is opened with

    def batches_failed(self):
        """Told by genLoopPackets, before the port is closed and opened again,
        that LOOP_BATCH_TRIES batches in a row have failed on it.  Only a port
        with a second console to turn to does anything about it
        (AdvantagePair)."""

    def ready_to_retry(self, max_tries):
        """Told by a caller that asks again without a wake-up of its own
        (_determine_hardware).  Nothing to do, but for a port whose failed
        read may have ended the connection (AdvantageWrapper)."""

    def read(self, nbytes=1):
        raise NotImplementedError

    def write(self, buf):
        raise NotImplementedError

    def flush_input(self):
        raise NotImplementedError

    # ===============================================================================
    #          Primitives for working with the Davis Console
    # ===============================================================================

    def wakeup_console(self, max_tries=3):
        """Wake up a Davis Vantage console.

        This call has three purposes:
        1. Wake up a sleeping console;
        2. Cancel pending LOOP data (if any);
        3. Flush the input buffer
           Note: a flushed buffer is important before sending a command; we want to make sure
           the next received character is the expected ACK.

        If unsuccessful, an exception of type weewx.WakeupError is thrown"""

        for count in range(max_tries):
            try:
                # Wake up console and cancel pending LOOP data.
                # First try a gentle wake up
                self.write(b'\n')
                _resp = self.read(2)
                if _resp == b'\n\r':  # LF, CR = 0x0a, 0x0d
                    # We're done; the console accepted our cancel LOOP command; nothing to flush
                    log.debug("Gentle wake up of console successful")
                    return
                # That didn't work. Try a rude wake up.
                # Flush any pending LOOP packets
                self.flush_input()
                # Look for the acknowledgment of the sent '\n'
                _resp = self.read(2)
                if _resp == b'\n\r':
                    log.debug("Rude wake up of console successful")
                    return
            except weewx.WeeWxIOError:
                pass

            log.debug("Retry #%d unable to wake up console... sleeping", count)
            time.sleep(self.wait_before_retry)

        log.error("Unable to wake up Vantage console")
        raise weewx.WakeupError("Unable to wake up Vantage console")

    def send_data(self, data):
        """Send data to the Davis console, waiting for an acknowledging <ACK>

        Args:
            data(bytes): The data to send, as bytes.

        Raises:
            weewx.WeeWxIOError: If no <ack> is received from the console. No retry is attempted.
        """

        self.write(data)

        # Look for the acknowledging ACK character
        _resp = self.read()
        if _resp != _ack:
            log.error("send_data: no <ACK> received from Vantage console")
            raise weewx.WeeWxIOError("No <ACK> received from Vantage console")

    def send_data_with_crc16(self, data, max_tries=3):
        """Send data to the Davis console along with a CRC check, waiting for an
        acknowledging <ack>. If none received, resend up to max_tries times.

        Args:
            data(bytearray | bytes): The data to send, as a bytearray
            max_tries(int): The maximum number of times to try before raising an error.

        Raises:
              weewx.CRCError: The send failed to pass a CRC check.
        """

        # Calculate the crc for the data:
        _crc = crc16(data)

        # ...and pack that on to the end of the data in big-endian order:
        _data_with_crc = data + struct.pack(">H", _crc)

        # Retry up to max_tries times:
        for count in range(max_tries):
            try:
                self.write(_data_with_crc)
                # Look for the acknowledgment.
                _resp = self.read()
                if _resp == _ack:
                    return
            except weewx.WeeWxIOError:
                pass
            log.debug("send_data_with_crc16; try #%d", count + 1)

        log.error("Unable to pass CRC16 check while sending data to Vantage console")
        raise weewx.CRCError("Unable to pass CRC16 check while sending data to Vantage console")

    def send_command(self, command, max_tries=3, lines=0):
        """Send a command to the console, then look for the byte string 'OK' in the response.

        Any response from the console is split on \n\r characters and returned as a list.

        lines is how many lines the reply has after its OK.  It is not used
        here: on a serial line, and through a WeatherLinkIP, the reply is
        whatever has come after command_delay.  An advantage console's port
        reads exactly that many (AdvantageWrapper.send_command)."""

        for count in range(max_tries):
            try:
                self.wakeup_console(max_tries=max_tries)

                self.write(command)
                # Takes some time for the Vantage to react and fill up the buffer. Sleep for a bit:
                time.sleep(self.command_delay)
                # Can't use function serial.readline() because the VP responds with \n\r,
                # not just \n. So, instead find how many bytes are waiting and fetch them all
                nc = self.queued_bytes()
                _buffer = self.read(nc)
                # Split the buffer on the newlines
                _buffer_list = _buffer.strip().split(b'\n\r')
                # The first member should be the 'OK' in the VP response
                if _buffer_list[0] == b'OK':
                    # Return the rest:
                    return _buffer_list[1:]

            except weewx.WeeWxIOError:
                # Caught an error. Keep trying...
                pass
            log.debug("send_command; try #%d failed", count + 1)

        text = command.strip().decode('ascii', 'replace')
        log.error("Max retries exceeded while sending command %s", text)
        raise weewx.RetriesExceeded("Max retries exceeded while sending command %s" % text)


    def get_data_with_crc16(self, nbytes, prompt=None, max_tries=3):
        """Get a packet of data and do a CRC16 check on it, asking for retransmit if necessary.

        It is guaranteed that the length of the returned data will be of the requested length.
        An exception of type CRCError will be raised if the data cannot pass the CRC test
        in the requested number of retries.

        Args:

            nbytes(int): The number of bytes (including the 2 byte CRC) to get.
            prompt(bytes|None): Any byte string to be sent before requesting the data. Default=None
            max_tries(int): Number of tries before giving up. Default=3

        Returns:
            bytes: The packet data as a bytes array. The last 2 bytes will be the CRC

        Raises:
            weewx.CRCError: Fail to pass a CRC check while getting data
            weewx.WeeWxIOError: Other I/O error, such as a timeout
        """
        if prompt:
            self.write(prompt)

        first_time = True
        _buffer = b''

        for count in range(max_tries):
            try:
                if not first_time:
                    self.write(_resend)
                _buffer = self.read(nbytes)
                if crc16(_buffer) == 0:
                    return _buffer
                log.debug("Get_data_with_crc16; try #%d failed. CRC error", count + 1)
            except weewx.WeeWxIOError as e:
                log.debug("Get_data_with_crc16; try #%d failed: %s", count + 1, e)
            first_time = False

        if _buffer:
            log.error("Unable to pass CRC16 check while getting data")
            raise weewx.CRCError("Unable to pass CRC16 check while getting data")
        else:
            log.debug("Timeout in get_data_with_crc16")
            raise weewx.WeeWxIOError("Timeout in get_data_with_crc16")


# ===============================================================================
#                           class Serial Wrapper
# ===============================================================================

def guard_termios(fn):
    """Decorator function that converts termios exceptions into weewx exceptions."""
    # Some functions in the module 'serial' can raise undocumented termios
    # exceptions. This catches them and converts them to weewx exceptions.
    try:
        import termios
        def guarded_fn(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except termios.error as e:
                raise weewx.WeeWxIOError(e)
    except ImportError:
        def guarded_fn(*args, **kwargs):
            return fn(*args, **kwargs)
    return guarded_fn

class SerialWrapper(BaseWrapper):
    """Wraps a serial connection returned from package serial"""

    def __init__(self, port, baudrate, timeout, wait_before_retry, command_delay):
        super().__init__(wait_before_retry=wait_before_retry,
                                            command_delay=command_delay, timeout=timeout)
        self.port = port
        if baudrate <= 0:
            raise weewx.ViolatedPrecondition("Invalid baudrate %r" % baudrate)
        self.baudrate = baudrate

    @guard_termios
    def flush_input(self):
        self.serial_port.flushInput()

    @guard_termios
    def flush_output(self):
        self.serial_port.flushOutput()

    @guard_termios
    def queued_bytes(self):
        return self.serial_port.inWaiting()

    def read(self, chars=1):
        import serial
        try:
            _buffer = self.serial_port.read(chars)
        except serial.serialutil.SerialException as e:
            log.error("SerialException on read.")
            log.error("   ****  %s", e)
            log.error("   ****  Is there a competing process running??")
            # Reraise as a Weewx error I/O error:
            raise weewx.WeeWxIOError(e)
        N = len(_buffer)
        if N != chars:
            raise ShortReadIOError("Expected %d chars; got %d" % (chars, N))
        return _buffer

    def write(self, data):
        import serial
        try:
            N = self.serial_port.write(data)
        except serial.serialutil.SerialException as e:
            log.error("SerialException on write.")
            log.error("   ****  %s", e)
            # Reraise as a Weewx error I/O error:
            raise weewx.WeeWxIOError(e)
        if N is not None and N != len(data):
            raise weewx.WeeWxIOError("Expected to write %d chars; sent %d instead"
                                     % (len(data), N))

    def openPort(self, reopening=False):
        import serial
        # Open up the port and store it
        try:
            self.serial_port = serial.Serial(self.port, self.baudrate, timeout=self.timeout)
        except OSError:
            # The reopen loop (_reopen_port) does its own retrying and logging.
            if reopening:
                raise
            # On debian bullseye, the /dev/vantage link is sometimes not ready on a reboot
            # (NUC7i5).  Sleep 5s, then try again.
            log.info('Could not open serial port %s, sleeping 5s and trying again.' % self.port)
            time.sleep(5)
            self.serial_port = serial.Serial(self.port, self.baudrate, timeout=self.timeout)
        log.debug("Opened up serial port %s; baud %d; timeout %.2f", self.port, self.baudrate, self.timeout)

    def closePort(self):
        try:
            # This will cancel any pending loop:
            self.write(b'\n')
        except (weewx.WeeWxIOError, OSError):
            # A bare except here would swallow weewxd's Terminate (raised by
            # its SIGTERM handler on the main thread) and block shutdown.
            pass
        self.serial_port.close()


# ===============================================================================
#                           class EthernetWrapper
# ===============================================================================

class EthernetWrapper(BaseWrapper):
    """Wrap a socket"""

    def __init__(self, host, port, timeout, tcp_send_delay, wait_before_retry, command_delay):

        super().__init__(wait_before_retry=wait_before_retry,
                                              command_delay=command_delay, timeout=timeout)

        self.host = host
        self.port = port
        self.tcp_send_delay = tcp_send_delay

    def openPort(self, reopening=False):
        import socket
        # A socket whose connect fails is closed, not left for the garbage
        # collector: the driver opens the port again, every few seconds, for as
        # long as the logger cannot be reached (see _reopen_port).  That loop
        # logs its own failures, so reopening=True leaves out the "Socket
        # error" line here.  The line for any other exception (a shutdown
        # during the connect) stays.
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(self.timeout)
            sock.connect((self.host, self.port))
        except (socket.error, socket.timeout, socket.herror) as ex:
            if not reopening:
                log.error("Socket error while opening port %d to ethernet host %s.", self.port,
                          self.host)
            if sock is not None:
                sock.close()
            # Reraise as a weewx I/O error:
            raise weewx.WeeWxIOError(ex)
        except:
            log.error("Unable to connect to ethernet host %s on port %d.", self.host, self.port)
            if sock is not None:
                sock.close()
            raise
        self.socket = sock
        log.debug("Opened up ethernet host %s on port %d. timeout=%s, tcp_send_delay=%s",
                  self.host, self.port, self.timeout, self.tcp_send_delay)

    def closePort(self):
        import socket
        try:
            # This will cancel any pending loop:
            self.write(b'\n')
        except (weewx.WeeWxIOError, OSError):
            # A bare except here would swallow weewxd's Terminate (raised by
            # its SIGTERM handler on the main thread) and block shutdown.
            pass
        try:
            self.socket.shutdown(socket.SHUT_RDWR)
        except OSError:
            # A connection the peer has reset is not connected (ENOTCONN);
            # close the socket anyway.
            pass
        self.socket.close()

    def flush_input(self):
        """Flush the input buffer from WeatherLinkIP"""
        import socket
        try:
            # This is a bit of a hack, but there is no analog to pyserial's flushInput()
            # Set socket timeout to 0 to get immediate result
            self.socket.settimeout(0)
            self.socket.recv(4096)
        except (socket.timeout, socket.error):
            pass
        finally:
            # set socket timeout back to original value
            self.socket.settimeout(self.timeout)

    def flush_output(self):
        """Flush the output buffer to WeatherLinkIP

        This function does nothing as there should never be anything left in
        the buffer when using socket.sendall()"""
        pass

    def queued_bytes(self):
        """Determine how many bytes are in the buffer"""
        import socket
        length = 0
        try:
            self.socket.settimeout(0)
            length = len(self.socket.recv(8192, socket.MSG_PEEK))
        except socket.error:
            pass
        finally:
            self.socket.settimeout(self.timeout)
        return length

    def read(self, chars=1):
        """Read bytes from WeatherLinkIP"""
        import socket
        _buffer = b''
        _remaining = chars
        while _remaining:
            _N = min(4096, _remaining)
            try:
                _recv = self.socket.recv(_N)
            except (socket.timeout, socket.error) as ex:
                log.error("ip-read error: %s", ex)
                # Reraise as a weewx I/O error:
                raise weewx.WeeWxIOError(ex)
            _nread = len(_recv)
            if _nread == 0:
                raise weewx.WeeWxIOError("Expected %d characters; got zero instead" % (_N,))
            _buffer += _recv
            _remaining -= _nread
        return _buffer

    def write(self, data):
        """Write to a WeatherLinkIP"""
        import socket
        try:
            self.socket.sendall(data)
            # A delay of 0.0 gives socket write error; 0.01 gives no ack error;
            # 0.05 is OK for weewx program.
            # Note: a delay of 0.5 s is required for weectl device --logger=logger_info
            time.sleep(self.tcp_send_delay)
        except (socket.timeout, socket.error) as ex:
            log.error("ip-write error: %s", ex)
            # Reraise as a weewx I/O error:
            raise weewx.WeeWxIOError(ex)


# ===============================================================================
#                           class AdvantageWrapper
# ===============================================================================

# An advantage console
#
# An advantage console is a computer that listens to the transmitters itself
# and answers on a TCP port as a Davis console does.  With type = ethernet the
# driver talks to it as it talks to a WeatherLinkIP.  With type = advantage it
# uses four commands of the console's own in place of the Davis ones:
#
#   ADVID                          the console's name, version and protocol
#                                  number; sent after every open.
#   ADVLOOP <mask> <n> [<after>]   n LOOP packets, each in a frame with the
#                                  even second it is the console's state as
#                                  of, an epoch (loop_batch).  Protocol 2:
#                                  mask 4, both packets in every frame.
#                                  Protocol 5: mask 36, those and the
#                                  packet's finer radiation and UV.
#                                  Protocol 7: mask 100, those and the
#                                  UPS block.  Protocol 10: mask 228, those
#                                  and the rain block.
#   ADVDMP <after> <max> [4|12|28|60|188|508]
#                                  the archive records after an epoch, each
#                                  with the epoch that ends its interval
#                                  (archive_records); 4, protocol 2's
#                                  records; 12, protocol 3's; 28, protocol
#                                  4's; 60, protocol 5's; 188, protocol 8's;
#                                  508, protocol 9's.
#   ADVTIME                        the console's clock, as an epoch
#                                  (_ask_time).  Nothing sets it.
#
# Every other command is the Davis one, on the same connection.  The driver
# uses each stamp as it arrives: nothing is added to it and nothing rounded,
# so a LOOP packet is counted by WeeWX in the archive period the console
# counted its readings in; the repeated hour at fall back is two different
# epochs, so no time change window is used; and there is no console clock
# to steer.
#
# What the driver does differently for this type is in one class,
# AdvantageProtocol (the names in parentheses above are its methods), beside
# DavisProtocol, which names how the same things are done for a Davis
# console.  The port says which it is (stamped), and one place asks it:
# VantageNext.protocol.  Everything else calls the protocol and tests
# nothing, but for one guard: the driver's own clock keeping is entered from
# several places, and refuses a console that keeps its own clock
# (_not_for_a_stamped_console), so that new code which reaches it by another
# way fails loudly.  No code added for this type reads the type in weewx.conf
# but the branch that builds the port.  (__init__ reads it once more, as it
# always has, for _ethernet, which only the clock keeping consults and this
# type never runs.)
#
# A frame is ADVANTAGE_FRAME bytes: the 99-byte Davis packet, the epoch (4
# bytes, unsigned, low byte first) and a CRC of both, so the CRC of the whole
# is zero.  A stamped record is ADVANTAGE_RECORD bytes: the 52-byte rev B
# record, then the epoch.
#
# Protocol 2, asked of a connection whose console said 2 or more
# (AdvantageWrapper.wants_protocol_2): a frame is ADVANTAGE_FRAME_2 bytes,
# LOOP1's 99 at 0, LOOP2's 99 at 99, a 52-byte block of finer values at 198,
# the epoch at 250 and the CRC at 254, decoded into one packet
# (AdvantageProtocol._unpack_combined); a record is ADVANTAGE_RECORD_2 bytes,
# the rev B record, a 24-byte block at 52 and the epoch at 76.  Each block's
# values replace the Davis ones (_apply_block).  loop_request is not used:
# every frame has both packets.  The form is the connection's: a console
# upgraded or rolled back closes every connection, and the next one asks
# ADVID again.
#
# Protocol 3, asked of a connection whose console said 3 or more
# (AdvantageWrapper.wants_protocol_3), changes the record only: LOOP is
# protocol 2's.  A record is ADVANTAGE_RECORD_3 bytes: protocol 2's 76, then
# three times in whole seconds, each 2 bytes, signed, low byte first (the
# record's listening time at 76, the length of the record's own interval at
# 78, the ISS's listening time at 80), and the epoch at 82.  A record does not
# always cover its whole interval: the first one after the console's receiver
# starts covers the seconds since the start, and with protocols 1 and 2
# nothing says so, so its rxCheckPercent, worked out against a whole
# interval's packets, reads low (85 s with every packet heard read 28.9 %).
# With protocol 3:
#
#   rxCheckPercent      the wind samples over the packets due in the ISS's
#                       listening time, which the console counts from the
#                       ISS's first packet, heard or known to be missed,
#                       after its receiver began to listen (so the time a
#                       restarted receiver takes to find the ISS is not
#                       counted as missed).  No figure when that time is a
#                       dash (the console's list of stations was changed
#                       inside the interval; before the console's protocol 4
#                       build, only when the ISS's ID was) or less than one
#                       packet was due in it:
#                       below one transmit period, hearing nothing is what
#                       perfect reception looks like too.  Over a few seconds
#                       the figure is coarse: the times are whole seconds and
#                       one packet is tens of percent.  It is reception
#                       while listening: the time the receiver was down shows
#                       in the LOOP stream (_get_stamped_frame) and in the
#                       records the console did not make, not here.
#   interval            the record's own, where it is the station's archive
#                       interval otherwise: a record made before the archive
#                       interval was changed keeps its length, and one across
#                       a time change is an hour longer.  A record of part of
#                       its interval still carries the whole of it: nothing
#                       but the reception figure is scaled by a listening
#                       time.
#   the record's        not used, but in the check that follows.
#   listening time
#
# The console holds the three inside 60 <= the interval's length <= 32,766
# and a whole number of minutes (it becomes the record's interval, which is
# in minutes), 0 <= the record's time <= the interval's length, and the ISS's
# time a dash or 0 <= it <= the record's time.  A block outside those is a fault in the
# console: it is not used, the record is read as protocol 2's (the station's
# interval, a whole interval's packets), and a line says so
# (_listening_block; the line, in archive_records, once the record has
# decoded).  An interval of 0 given to WeeWX would be refused.
#
# Protocol 4, asked of a connection whose console said 4 or more
# (AdvantageWrapper.wants_protocol_4), again changes the record only.  A
# record is ADVANTAGE_RECORD_4 bytes: protocol 3's first 82, then the
# reception block's 56, then the epoch at 138.  The block is eight slots of 7
# bytes, for the transmitter IDs 1 to 8 in order: what the station is (1
# byte: 0, the console's list did not name this ID when the interval closed;
# 1, the ISS; 5, a wind station, which is an anemometer on a transmitter of
# its own; any other number, another station), then its packets heard,
# its packets due (sent, and could have been heard), and of those due the
# ones not listened for (the receiver's radio was taking another station's
# packet), each 2 bytes, signed, low byte first, and each a dash (0x7FFF)
# where the type is 0.  The console counts them itself, so nothing is
# estimated from a transmit period or a listening time.  With protocol 4:
#
#   rxCheckPercent      100 x heard / due of the slot whose type is 1: the
#                       ISS as the record has it, whatever iss_id is now.
#                       When no slot's type is 1 (a console set up with no
#                       ISS), of the slot whose type is 5: the wind station,
#                       which such a console's own RXCHECK counts too.
#                       Beside an ISS the wind station is one more station.
#                       No figure when none was due (the station not yet
#                       found, after the receiver started or after the list
#                       of stations changed), nor when there is neither an
#                       ISS nor a wind station.  No figure is made of
#                       the wind samples or of the ISS's listening time: the
#                       record of an interval in which the list of stations
#                       changed has counts since the change, and its figure
#                       from them.
#   rxCheckPercentIdN   the same for the station at ID N, for every ID with
#                       a station, the ISS's among them (so the ISS's figure
#                       is there twice); none where none was due.  The names
#                       are registered as percentages below.  WeeWX's schema
#                       has no column for them and WeeWX passes by a key
#                       with none, so one is stored only where a column has
#                       been added.
#   interval            protocol 3's, from the listening block, whose other
#                       two times are then used only in its check.
#   not listened for    not used, but in the check that follows.
#
# The console holds, for a slot with a station, 0 <= heard <= due <= 32,766
# and 0 <= not listened for <= due - heard, and names one ISS or, set up
# with none (as a Davis console can be, its outside values then dashes, but
# for the wind when it has a wind station), none: never two, and none only
# with another station on ID 1 (a Davis console with no ISS and ID 1 free
# makes ID 1 its ISS, so a list with no ISS always has a station there, and
# no list is empty).  It lists one wind station at most, with an ISS or
# without.  The other stations of a record that names none have their
# figures as in any record.  A
# block outside those, or a type 0 whose counts are not all dashes, is a
# fault in the console: it is not used, the record is read as protocol 3's,
# and a line says so (_reception_block).  The two blocks are checked each on
# its own: a record whose listening block is not used and whose reception
# block is has the station's interval and the reception block's figures.
#
# Protocol 5, asked of a connection whose console said 5 or more
# (AdvantageWrapper.wants_protocol_5), gives radiation and UV finer than a
# Davis console's whole W/m2 and tenths of an index, in the record and in
# LOOP.  Each new field is 2 bytes, signed, low byte first, radiation in
# tenths of a W/m2 and UV in hundredths of an index, a dash (0x7FFF) where
# the console has no reading; the console holds each to 0 to 32,766.
#
#   A record is ADVANTAGE_RECORD_5 bytes: protocol 4's first 138, then the
#   means block's 8 (radiation's mean at 138, UV's mean at 140, radiation's
#   high at 142, UV's high at 144: the mean and the highest of the
#   interval's readings, each converted once), then the epoch at 146.  A
#   sensor's mean and high are taken together or neither: with neither a
#   dash they are the record's radiation and highRadiation, or UV and
#   highUV, in place of the Davis values, or where the Davis field was a
#   dash; with either a dash both are left as the Davis decoding left them
#   (a finer high beside a Davis mean could be below it).  So a console that
#   does not yet serve UV finer, whose two UV fields are dashes, gives the
#   Davis UV.  A dash does not remove a value, as protocol 2's does.
#
#   A LOOP frame is ADVANTAGE_FRAME_5 bytes, asked for with ADVLOOP's 36:
#   protocol 2's first 250, then the packet's radiation at 250 and its UV at
#   252, the epoch at 254 and the CRC at 258.  Each field that is not a dash
#   is the packet's radiation or UV; a dash leaves the Davis value.
#
# Protocol 7, asked of a connection whose console said 7 or more
# (AdvantageWrapper.wants_protocol_7), adds to the LOOP frame what the UPS
# the console runs from says, through apcupsd.  (Protocol 6 is ADVFILL, a
# command between consoles that no host sends: a console that says 6 is
# spoken to in protocol 5.)  Records are protocol 5's: a record has no UPS
# value before protocol 9.
#
#   A LOOP frame is ADVANTAGE_FRAME_7 bytes, asked for with ADVLOOP's 100:
#   protocol 5's first 254, then the UPS block's 8 (the battery's voltage in
#   hundredths of a volt at 254, the runtime left in tenths of a minute at
#   256, the charge in tenths of a percent at 258, and 1 or 0 for on
#   battery at 260), the epoch at 262 and the CRC at 266.  Each is 2 bytes,
#   signed, low byte first, 0x7FFF where the console does not know it (no
#   answer from apcupsd, or apcupsd lost the UPS); the console holds the
#   first three to 0 to 32,766 and the fourth to 0 or 1.  They are the
#   packet's consBatteryVoltage (in place of LOOP1's, whose encoding says 0
#   for unknown), upsRuntime in seconds, upsCharge in percent and
#   upsOnBattery, and a field the console does not know is None, so all
#   four are in every packet from protocol 7 on.  How WeeWX makes a record of
#   the three new ones is the driver's (_register_accumulators): the last
#   value of the interval for the runtime and the charge, and for on battery
#   whether it was at any time.
#
# Protocol 8, asked of a connection whose console said 8 or more
# (AdvantageWrapper.wants_protocol_8), changes the record only: LOOP is
# protocol 7's, whose block of finer values has every extra station already.
# A Davis record has room for extra temperatures 1 to 3 and extra humidities
# 1 and 2, so the others were in a record only where WeeWX filled them in
# from the LOOP packets it had, and in none it was not there for.
#
#   A record is ADVANTAGE_RECORD_8 bytes: protocol 5's first 146, then the
#   extras block's 18 (extra temperatures 4 to 7 at 146, 148, 150 and 152 in
#   tenths of a degree, extra humidities 3 to 7 at 154, 156, 158, 160 and 162
#   in tenths of a percent), then the epoch at 164.  Each is 2 bytes, signed,
#   low byte first, 0x7FFF where the record has none, and is put in the record
#   as protocol 2's block is (_apply_block).
#
# Protocol 9, asked of a connection whose console said 9 or more
# (AdvantageWrapper.wants_protocol_9), again changes the record only: LOOP is
# protocol 7's.  WeeWX has six fields from LOOP alone, no Davis record having
# them: the UPS's four, THSW and the transmitters' battery flags.  They were
# in a record only where WeeWX filled them in from the LOOP packets it had,
# and in none it was not there for.
#
#   A record is ADVANTAGE_RECORD_9 bytes: protocol 8's first 164, then the UPS
#   block's 8 (laid out as a protocol 7 frame's: the voltage at 164, the
#   runtime at 166, the charge at 168, on battery at 170), then the LOOP
#   block's 4 (THSW in tenths of a degree F at 172, the interval's mean, and
#   at 174 the transmitters' battery flags as a LOOP packet's byte 86 has
#   them, the high byte 0), then the epoch at 176.  Each is 2 bytes, signed,
#   low byte first, 0x7FFF where the console had no value through the
#   interval.  The console makes each as WeeWX would have from the LOOP
#   packets (_register_accumulators): the last voltage, runtime, charge and
#   flags, on battery if at any time, THSW's mean.  They are the record's
#   consBatteryVoltage, upsRuntime, upsCharge, upsOnBattery, THSW and
#   txBatteryStatus, in a LOOP packet's units, and a field that is 0x7FFF is
#   LEFT OUT of the record, not None as it is in a packet: WeeWX fills a
#   field its hardware record lacks from the LOOP packets it heard, and a
#   None would stop that and be stored where the host had a value.
#
#   The UPS block's rules are a frame's.  One they do not allow is not used
#   and a line says so, each record (_record_ups_block); so is a flags field
#   that is neither 0x7FFF nor 0 to 255, alone: THSW beside it is used.
#
# Protocol 10, asked of a connection whose console said 10 or more
# (AdvantageWrapper.wants_protocol_10), adds to the LOOP frame two rain totals
# no Davis console keeps: the week's, from the first day of the week the
# console is set to (Sunday unless its owner sets another), and the calendar
# year's, from January 1, where yearRain is from the month the console's rain
# year begins in.  Records are protocol 9's: a total belongs to a moment, not
# to an interval.
#
#   A LOOP frame is ADVANTAGE_FRAME_10 bytes, asked for with ADVLOOP's 228:
#   protocol 7's first 262, then the rain block's 8 (the week's rain at 262
#   and the calendar year's at 266), the epoch at 270 and the CRC at 274.
#   Each is 4 bytes, signed, low byte first, in clicks of the rain collector,
#   0 to 0x7FFFFFFE, and 0x7FFFFFFF where the console does not know the total
#   (it has not counted from the start of that week or year, nor been told).
#   They are 4 bytes because a wet year's clicks do not fit in 2, so 0xFFFF
#   is a count here, not the dash it is in a Davis rain field.  They are the
#   packet's weekRain and calendarYearRain, None where not known, so both are
#   in every protocol 10 packet.  rain is worked out from dayRain alone, as
#   ever.  How WeeWX makes a record of the two is the driver's
#   (_register_accumulators): the last value of the interval, as WeeWX's own
#   entries have it for dayRain, monthRain and yearRain.
#
# A protocol 5 or 7 field that is neither a dash nor 0 to 32,766 is a fault
# in the console, and so in a record is a sensor's high below its mean (the
# console makes both from the same readings).
# In a record the whole means block is then not used, and a line says so
# (_means_block), each record: the check is the block's own, as the
# listening block's and the reception block's are theirs.  In a frame
# neither field is used, the packet is yielded with its Davis values, and
# the line is written once for a connection (loop_fields_logged, below): a
# frame comes every two seconds.  A console that says 5 and refuses 36 or 60
# is not asked for an older form.
#
# So also a UPS block with a field that is neither a dash nor what the
# console holds it to: none of the four is used, and each is None, the
# voltage included (LOOP1's is made from the same value, so it is no second
# reading, and is 0 where the block's is a dash).  The line is its own, and
# is written once for a connection (loop_ups_logged).  A console that says 7
# and refuses 100 is not asked for an older form.
#
# And so a rain block with a total below 0: neither is used, both are None,
# and the line, its own, is written once for a connection (loop_rain_logged).
# A console that says 10 and refuses 228 is not asked for an older form.
#
# ADVID, after every open (_identify).  It is the guard against type =
# advantage pointed at a Davis console or a WeatherLinkIP, which answer a line
# they do not know with the two bytes an advantage console's own reply begins
# with: so what tells them apart is the rest of the reply, and the driver
# waits for it, up to the read timeout, however command_delay is set.  The
# exchange is made on the socket itself, once, and logs nothing: a console
# whose program has hung still accepts connections, and the reopen loop
# (_reopen_port), which tries every few seconds for as long as it takes, says
# why it failed once and then once a minute.  The wrapper's read and write
# would each log a line at every attempt.
#
# The wake-up (wakeup_console).  A newline stops a LOOP batch, and the frames
# the console had already written come before the two bytes that answer it:
# one in flight or, when WeeWX leaves the LOOP in the middle of a replay, as
# many as were asked for less one, 20,895 bytes (50,944 in protocol 2, 51,740
# in protocol 5, 53,332 in protocol 7, 54,924 in protocol 10).  The
# base wake-up empties the input once a try, 4096 bytes, and whether that
# takes the answer with it is a race, so against many frames it fails or
# succeeds seconds late.  This
# one reads past whole frames: every frame begins LOO, as every Davis packet
# does, the console writes every frame before the answer, and one newline
# draws one answer.  Frames read past are not received: the last stamp does
# not move, and the console sends them again.
#
# The driver always knows its place in the stream.  Four rules keep it so.
#
#   1. Nothing received is dropped (read).  A read that times out part way
#      through a frame keeps what it had, the retry completes the same frame,
#      and the wake-up takes a waiting frame whole or puts its first bytes
#      back.  A frame is never given up on.
#   2. One newline at a time (_awaiting).  The console answers every newline,
#      and TCP loses none: its answer comes, behind any frames, or the
#      connection is dead.  So a wake-up that tries again reads again and
#      does not ask again; a second newline would leave a second answer for
#      the next command to read as its ACK.
#   3. A place that is not known is not guessed at (resync).  Bytes waiting
#      that were never asked for, bytes that are neither a frame nor the
#      answer, a reply given up on part way (ADVTIME, ADVDMP, and a Davis
#      command's reply with a CRC: get_data_with_crc16 here asks once,
#      where the base asks again with RESEND; a Davis text command's reply,
#      which send_command here reads to its end, the caller saying how many
#      lines it has, where the base reads whatever has come after
#      command_delay; and the answer to the data of an EEPROM write, which
#      send_data_with_crc16 here sends once, where the base sends it again):
#      the connection is closed and a new one opened, which holds nothing
#      of the old one's.  A refusal is not such a place: the console's NAK
#      is one byte with nothing after it, so the connection is kept, the
#      command is not tried again, and the error raised is ConsoleRefused,
#      which says that it was a refusal (of a text command, of the data of
#      a write, or of a command line: send_data here, which is otherwise
#      the base's).  The download's
#      request is the exception: a refused ADVDMP is handled as any other
#      failure of that exchange, with a new connection (archive_records),
#      for a console that says a protocol and refuses its request is at
#      fault, and the download's recovery is one rule.
#      A flush removes only what has already arrived, and what comes after
#      it would be read as something else.  The last stamp is the driver's
#      and is not touched, so the next ADVLOOP has the console send again
#      whatever was missed.
#   4. The port knows whether it has a connection, and a wake-up that finds
#      it has none opens one (_connect).  The console closes every
#      connection, and refuses new ones, while its receiver restarts: a read
#      that returns nothing, or a read or write that fails with anything but
#      the read's own timeout, has found the connection gone, and drops it
#      (_lost).  A read that times out has not: a stall is not a close.
#      LOOP, the download and the clock check each begin with the wake-up,
#      so each rides out a restart the same way.  No connect sooner than
#      ADVANTAGE_RESYNC_WAIT after the last one began, whether for a resync
#      or a wake-up, so a console that garbles or refuses every connection
#      is not tried as fast as it answers; and a connect that fails says why
#      at the first failure and then once in REOPEN_LOG_EVERY seconds, as
#      the reopen loop does.
#
# The port's conditions, all of them:
#
#   no connection           no socket, or a closed one (connected() asks the
#                           socket; there is no flag to disagree with it).
#                           Nothing awaited and nothing kept: both are
#                           cleared where the socket is closed (_drop).
#                           Read and write fail at once; closePort says no
#                           farewell; a resync does nothing.
#   idle                    an open socket, _awaiting False.
#   a newline outstanding   an open socket, _awaiting True.
#
#   the port is made                               no connection
#   openPort succeeds                              idle
#   openPort fails (the connect, or ADVID);        no connection
#   closePort; a resync; a read of nothing; a
#   read or write that fails but for a timeout
#   a read times out                               unchanged
#   the wake-up writes its newline                 a newline outstanding
#   the wake-up reads its answer                   idle
#   a wake-up runs out of tries on timeouts        unchanged: the next one
#                                                  writes no newline
#
#   _awaiting            as above.
#   _partial             what a read that timed out had received; empty when
#                        a read completes and with no connection.
#   _last_connect_at     when _connect last began; None, never.
#   _connect_logged_at   when _connect last said why it failed; None after a
#                        connect that succeeded.
#   console_protocol     the number the console said when this connection was
#                        opened (set by openPort after ADVID); None with no
#                        connection (_drop, closePort).  It decides the
#                        requests' form and the frames' size (wants_protocol_10,
#                        wants_protocol_7,
#                        wants_protocol_5 and wants_protocol_2, frame_size),
#                        the wake-up's
#                        drain included, and the download's request and its
#                        records' size (wants_protocol_9, wants_protocol_8,
#                        wants_protocol_5,
#                        wants_protocol_4 and wants_protocol_3 with
#                        wants_protocol_2).
#   console_name,        the name and the version the console said with that
#   console_version      number: set and made None with console_protocol, in
#                        the same places.  Only weectl device --info reads
#                        them (AdvantageProtocol.identity).
#   loop_fields_logged   whether this connection has said that a protocol 5
#                        frame's radiation and UV were not used.  False when
#                        the port is made and with no connection (_drop, which
#                        every new connection begins with, and closePort);
#                        True from the line
#                        (AdvantageProtocol._unpack_combined) until the
#                        connection ends.  It decides only whether the line is
#                        written: every such frame is handled the same.
#   loop_ups_logged      the same, for the line that says a protocol 7 frame's
#                        UPS block was not used, and in the same places; each
#                        line is said once for a connection, whatever the
#                        others have said.
#   loop_rain_logged     the same, for the line that says a protocol 10 frame's
#                        rain block was not used.
#
# The base wake-up's flush and its second, "rude" read are not here: they are
# for a console that may be asleep, on a stream with no way to tell a packet
# from an answer.
#
# The last stamp received (AdvantageProtocol._last_stamp) is the one piece of
# state:
#
#   the protocol is made (with the         None: the first batch asks for no
#   driver object)                         replay.
#   a frame passes its CRC                 that frame's epoch, before it is
#                                          decoded: one that cannot be decoded
#                                          is not asked for again.
#   a frame fails its CRC                  unchanged, and the batch ends: the
#                                          next batch's request has the
#                                          console send that frame again.
#   a read fails; frames are read past     unchanged.
#   by the wake-up; a download, a clock
#   check, any other command; the port
#   is closed and opened again
#
# It is read in two places.  The ADVLOOP line, where it is <after>: the
# console first sends the frames it holds with a later stamp (it keeps ten
# minutes of them), so a LOOP packet missed across a download or a reopen is
# sent again while the console holds it.
# And where it is set (_get_stamped_frame), to say when one was not: a stamp
# is an even second and each has one frame, so a frame stamped two beats
# (2 x ADVANTAGE_BEAT) or more after the last one received means the console
# sent none for the seconds between, and that is logged, with how many.
# Either the console no longer held them (its receiver restarted, which
# empties what it keeps, or the driver was away for more than the ten
# minutes), or it never made them (it makes none while its receiver is down,
# across a forward step of its clock, or in a long stall).  Nothing is done
# about it and nothing is asked again: the console has already answered from
# the last stamp.  The first frame a protocol object receives has no stamp
# before it and says nothing, so what goes by while WeeWX restarts the driver
# is neither sent again nor counted.

# The size of a stamped LOOP frame, in protocol 1, in protocols 2 to 4, in
# protocols 5 and 6, in protocols 7 to 9 and in protocol 10 (and later), and
# of a stamped archive record, in protocols 1, 2, 3 and 4, in protocols 5 to
# 7, in protocol 8 and in protocol 9 (and later); the most records one ADVDMP
# brings; and the protocol numbers.
ADVANTAGE_FRAME = 105
ADVANTAGE_FRAME_2 = 256
ADVANTAGE_FRAME_5 = 260
ADVANTAGE_FRAME_7 = 268
ADVANTAGE_FRAME_10 = 276
ADVANTAGE_RECORD = 56
ADVANTAGE_RECORD_2 = 80
ADVANTAGE_RECORD_3 = 86
ADVANTAGE_RECORD_4 = 142
ADVANTAGE_RECORD_5 = 150
ADVANTAGE_RECORD_8 = 168
ADVANTAGE_RECORD_9 = 180
ADVANTAGE_DMP_MAX = 512
# The seconds from one LOOP frame's stamp to the next: the console makes a
# frame for every even second.
ADVANTAGE_BEAT = 2
# The number rises with each addition to the protocol, and a console serves
# every request of a lower number byte for byte as that number defined it.
# ADVANTAGE_PROTOCOL_MIN is the lowest this driver accepts: only a console
# that says less is refused (_ask_identity), with the advice to upgrade the
# console.  ADVANTAGE_PROTOCOL_2 is the number from which protocol 2's forms
# are asked for (AdvantageWrapper.wants_protocol_2): a console that says 1 is
# still spoken to, in protocol 1's.  ADVANTAGE_PROTOCOL_3 is the number from
# which protocol 3's records are asked for (wants_protocol_3): a console that
# says 2 is still asked for protocol 2's.  ADVANTAGE_PROTOCOL_4 is the number
# from which protocol 4's records are asked for (wants_protocol_4): a console
# that says 3 is still asked for protocol 3's.  ADVANTAGE_PROTOCOL_5 is the
# number from which protocol 5's records and frames are asked for
# (wants_protocol_5): a console that says 4 is still asked for protocol 4's.
# ADVANTAGE_PROTOCOL_7 is the number from which protocol 7's frames are asked
# for (wants_protocol_7): a console that says 6 is still asked for protocol
# 5's.  There is no protocol 6 here: its one addition is a command between
# consoles.  ADVANTAGE_PROTOCOL_8 is the number from which protocol 8's
# records are asked for (wants_protocol_8): a console that says 7 is still
# asked for protocol 5's.  ADVANTAGE_PROTOCOL_9 is the number from which
# protocol 9's records are asked for (wants_protocol_9): a console that says
# 8 is still asked for protocol 8's.  ADVANTAGE_PROTOCOL_10 is the number from
# which protocol 10's frames are asked for (wants_protocol_10): a console that
# says 9 is still asked for protocol 7's.
ADVANTAGE_PROTOCOL_MIN = 1
ADVANTAGE_PROTOCOL_2 = 2
ADVANTAGE_PROTOCOL_3 = 3
ADVANTAGE_PROTOCOL_4 = 4
ADVANTAGE_PROTOCOL_5 = 5
ADVANTAGE_PROTOCOL_7 = 7
ADVANTAGE_PROTOCOL_8 = 8
ADVANTAGE_PROTOCOL_9 = 9
ADVANTAGE_PROTOCOL_10 = 10
# The highest this driver speaks: a console that says more is spoken to in it.
ADVANTAGE_PROTOCOL_HIGHEST = ADVANTAGE_PROTOCOL_10
# Each station's reception in a protocol 4 record, by its transmitter ID: a
# percentage, as WeeWX's own rxCheckPercent is.  Registered when this module
# is imported, which weewxd does and "weectl report run" does not.
for _station_id in range(1, 9):
    weewx.units.obs_group_dict['rxCheckPercentId%d' % _station_id] = 'group_percent'
del _station_id
# The UPS's, in a protocol 7 LOOP packet and a protocol 9 record: the runtime
# left in seconds, the charge in percent, and whether it is on battery
# (consBatteryVoltage is WeeWX's own).  The driver chooses the unit it sends,
# so it chooses the group.
weewx.units.obs_group_dict['upsRuntime'] = 'group_deltatime'
weewx.units.obs_group_dict['upsCharge'] = 'group_percent'
weewx.units.obs_group_dict['upsOnBattery'] = 'group_count'
# The rain totals of a protocol 10 LOOP packet.
weewx.units.obs_group_dict['weekRain'] = 'group_rain'
weewx.units.obs_group_dict['calendarYearRain'] = 'group_rain'


def _register_accumulators(accum_dict):
    """How WeeWX makes a record's value of each UPS field and of the week's
    and the calendar year's rain from the LOOP packets in its interval: the
    last runtime, charge and totals the interval had, not their mean, and
    whether the UPS was on battery at any time in it.

    The map is appended, so it is consulted last: a station's [Accumulator]
    entry naming the field wins (WeeWX 5.0 to 5.5 put that section first,
    5.6 moves it to the front), as does a map another extension added, and
    an entry replaces this one whole, as WeeWX's entries replace its
    defaults.  WeeWX's own defaults name none of the five."""
    accum_dict.extend({'upsRuntime': {'extractor': 'last'},
                       'upsCharge': {'extractor': 'last'},
                       'upsOnBattery': {'extractor': 'max'},
                       'weekRain': {'extractor': 'last'},
                       'calendarYearRain': {'extractor': 'last'}})


_register_accumulators(weewx.accum.accum_dict)
# The wake-up reads past no more frames than this before it takes the bytes
# for something else: more than the 199 that can be waiting (a request's 200
# less the one that broke the LOOP).  A bound, not a retry count.
ADVANTAGE_DRAIN_FRAMES = 250
# No connection is opened by a resync or a wake-up (_connect) sooner than this
# many seconds after the last such attempt began.
ADVANTAGE_RESYNC_WAIT = 5
# ADVTIME's line: the seconds with three digits of milliseconds, and a 1 or a 0
# for whether the console's clock is synchronized.
ADVTIME_REPLY = re.compile(rb'(\d+)\.(\d{3}) ([01])')
# ADVID's reply is read no further than this.  The longest a console sends is
# 217 bytes: the fixed word, and three fields of at most 63 characters.
ADVANTAGE_ID_MAX = 256


class AdvantageWrapper(EthernetWrapper):
    """The connection to an advantage console: see "An advantage console"."""

    stamped = True
    # See "An advantage console": the socket (None until the first open);
    # what an interrupted read had received; whether a wake-up newline is
    # unanswered; when _connect last began; when it last logged a failure.
    socket = None
    _partial = b''
    _awaiting = False
    _last_connect_at = None
    _connect_logged_at = None
    loop_fields_logged = False
    loop_ups_logged = False
    loop_rain_logged = False
    # The protocol number the console said when this connection was opened;
    # None with no connection.  Its name and version likewise.
    console_protocol = None
    console_name = None
    console_version = None

    NO_CONNECTION = "no connection to the console"

    # What the protocol asks of the port for the sake of a second console
    # (AdvantagePair).  Here there is one: the one being read never changes,
    # its rain bucket is what _setup read, nothing it sends is left out, and
    # its records are taken as they come.
    reading = None
    on_second = False
    rain_bucket = None
    left_out = ()
    # How a line names the console.
    named = 'the console'
    # No exchange of an identification lasts past this, on the monotonic
    # clock; a port with one console has only its read timeout.
    _deadline = math.inf

    def __init__(self, host, port, timeout, wait_before_retry, command_delay,
                 loop_request_set=False):
        # No pause after a write: that is for a WeatherLinkIP.
        super().__init__(host, port, timeout, 0.0, wait_before_retry, command_delay)
        # Whether weewx.conf sets loop_request, which protocol 2 and later do
        # not use.
        self.loop_request_set = loop_request_set

    def wants_protocol_2(self):
        """Whether this connection is asked in protocol 2's forms: its
        console said ADVANTAGE_PROTOCOL_2 or more.  False with no connection."""
        return self.console_protocol is not None and self.console_protocol >= ADVANTAGE_PROTOCOL_2

    def wants_protocol_3(self):
        """Whether this connection's records are asked for in protocol 3's
        form: its console said ADVANTAGE_PROTOCOL_3 or more.  False with no
        connection.  LOOP has no protocol 3 form: see wants_protocol_2."""
        return self.console_protocol is not None and self.console_protocol >= ADVANTAGE_PROTOCOL_3

    def wants_protocol_4(self):
        """Whether this connection's records are asked for in protocol 4's
        form: its console said ADVANTAGE_PROTOCOL_4 or more.  False with no
        connection.  The record's first 82 bytes are protocol 3's: see
        wants_protocol_3."""
        return self.console_protocol is not None and self.console_protocol >= ADVANTAGE_PROTOCOL_4

    def wants_protocol_5(self):
        """Whether this connection's records and LOOP frames are asked for
        in protocol 5's form: its console said ADVANTAGE_PROTOCOL_5 or more.
        False with no connection.  The record's first 138 bytes are protocol
        4's and the frame's first 250 protocol 2's."""
        return self.console_protocol is not None and self.console_protocol >= ADVANTAGE_PROTOCOL_5

    def wants_protocol_7(self):
        """Whether this connection's LOOP frames are asked for in protocol 7's
        form: its console said ADVANTAGE_PROTOCOL_7 or more.  False with no
        connection.  The frame's first 254 bytes are protocol 5's.  The
        records do not change: see wants_protocol_8."""
        return self.console_protocol is not None and self.console_protocol >= ADVANTAGE_PROTOCOL_7

    def wants_protocol_8(self):
        """Whether this connection's records are asked for in protocol 8's
        form: its console said ADVANTAGE_PROTOCOL_8 or more.  False with no
        connection.  The record's first 146 bytes are protocol 5's; its LOOP
        frames are protocol 7's until wants_protocol_10."""
        return self.console_protocol is not None and self.console_protocol >= ADVANTAGE_PROTOCOL_8

    def wants_protocol_9(self):
        """Whether this connection's records are asked for in protocol 9's
        form: its console said ADVANTAGE_PROTOCOL_9 or more.  False with no
        connection.  The record's first 164 bytes are protocol 8's; its LOOP
        frames are protocol 7's until wants_protocol_10."""
        return self.console_protocol is not None and self.console_protocol >= ADVANTAGE_PROTOCOL_9

    def wants_protocol_10(self):
        """Whether this connection's LOOP frames are asked for in protocol
        10's form: its console said ADVANTAGE_PROTOCOL_10 or more.  False with
        no connection.  The frame's first 262 bytes are protocol 7's.  The
        records do not change: see wants_protocol_9."""
        return self.console_protocol is not None and self.console_protocol >= ADVANTAGE_PROTOCOL_10

    def frame_size(self):
        """The size of the LOOP frames this connection is sent, which is
        the size its batches ask for (AdvantageProtocol.loop_batch)."""
        if self.wants_protocol_10():
            return ADVANTAGE_FRAME_10
        if self.wants_protocol_7():
            return ADVANTAGE_FRAME_7
        if self.wants_protocol_5():
            return ADVANTAGE_FRAME_5
        return ADVANTAGE_FRAME_2 if self.wants_protocol_2() else ADVANTAGE_FRAME

    def loop_mask(self, loop_request):
        """The mask that asks this connection for its LOOP frames: protocol
        10's frame (protocol 7's and the rain block), protocol 7's (protocol
        5's and the UPS block), protocol 5's (protocol 2's and the finer
        radiation and UV), protocol 2's (both packets and the block) or, in
        protocol 1, loop_request's packets."""
        if self.wants_protocol_10():
            return 228
        if self.wants_protocol_7():
            return 100
        if self.wants_protocol_5():
            return 36
        return 4 if self.wants_protocol_2() else loop_request

    def ready_to_retry(self, max_tries):
        # Only a wake-up opens another connection.
        self.wakeup_console(max_tries)

    def received(self):
        """Told by the protocol that a LOOP frame or a download's reply has
        passed its CRC.  With one console nothing depends on it."""

    def look(self, last_stamp):  # @UnusedVariable
        """Asked by the protocol between two LOOP frames: whether the port
        has just changed console, which ends the batch.  With one console,
        never."""
        return False

    def ask_again(self):
        """Told by the protocol, on an idle connection before each LOOP
        batch, to read again what two consoles are compared by.  With one
        there is nothing to compare."""

    def connected(self):
        """Whether the port has a connection.  Asked of the socket, which
        cannot disagree with itself as a flag kept beside it could."""
        return self.socket is not None and self.socket.fileno() != -1

    def _drop(self):
        """To no connection: the socket closed, nothing awaited, nothing
        kept.  No farewell newline: nothing more is to be read from it."""
        self._partial = b''
        self._awaiting = False
        self.console_protocol = None
        self.console_name = self.console_version = None
        self.loop_fields_logged = False
        self.loop_ups_logged = False
        self.loop_rain_logged = False
        if self.socket is not None:
            try:
                self.socket.close()
            except OSError:
                pass

    def _lost(self, seen):
        log.error("Lost the connection to the console (%s).", seen)
        self._drop()

    def read(self, chars=1):
        """Read bytes from the console.  This port never drops a byte it has
        received while it has the connection they came on: a read that times
        out part way keeps what it had, and the next read starts with it.
        The base read drops it, which in the middle of a stamped frame
        leaves the stream at an unknown place inside one, where neither a
        retry nor the wake-up (which knows a frame by its first bytes) can
        find a frame again.  Kept, the retry completes the same frame.

        A read that returns nothing, or fails with anything but its own
        timeout, has found the connection gone: it is dropped, and the next
        wake-up opens another."""
        import socket
        if not self.connected():
            raise weewx.WeeWxIOError(AdvantageWrapper.NO_CONNECTION)
        _buffer, self._partial = self._partial, b''
        while len(_buffer) < chars:
            try:
                _recv = self.socket.recv(min(4096, chars - len(_buffer)))
            except socket.timeout as ex:
                if ex.errno is not None:
                    # Not this read's own timeout (which has no errno) but
                    # the system's word that the connection has timed out
                    # (ETIMEDOUT; since Python 3.10 it is the same class).
                    self._lost(ex)
                    raise weewx.WeeWxIOError(ex)
                # A stall is not a close.
                self._partial = _buffer
                log.error("ip-read error: %s", ex)
                # Reraise as a weewx I/O error:
                raise weewx.WeeWxIOError(ex)
            except socket.error as ex:
                self._lost(ex)
                raise weewx.WeeWxIOError(ex)
            if not _recv:
                self._lost("the console closed it")
                raise weewx.WeeWxIOError("Expected %d characters; got zero instead"
                                         % (chars - len(_buffer),))
            _buffer += _recv
        # More than was asked for is only ever what was kept from before.
        self._partial = _buffer[chars:]
        return _buffer[:chars]

    def write(self, data):
        """Write to the console.  No pause after it (that is for a
        WeatherLinkIP).  A write that fails has found the connection gone,
        or has sent an unknown part of the data: either way it is dropped."""
        import socket
        if not self.connected():
            raise weewx.WeeWxIOError(AdvantageWrapper.NO_CONNECTION)
        try:
            self.socket.sendall(data)
        except (socket.timeout, socket.error) as ex:
            self._lost(ex)
            # Reraise as a weewx I/O error:
            raise weewx.WeeWxIOError(ex)

    def queued_bytes(self):
        if not self.connected():
            return 0
        return len(self._partial) + super().queued_bytes()

    def flush_input(self):
        # The only sound meaning of "discard what is waiting" on this port:
        # what has not yet arrived goes too.  Nothing calls it for this type.
        self.resync("a flush was asked for")

    def closePort(self):
        if not self.connected():
            # Nothing to say goodbye to, and nothing to log.
            self._drop()
            return
        # The farewell newline (it cancels a pending LOOP) goes on the socket
        # itself: through write, one that fails would be logged as a lost
        # connection, and this one is being closed on purpose.  Only OSError
        # is caught, so a shutdown raised here passes through; and it leaves
        # no connection behind it, for the close that follows to say goodbye
        # to again.
        import socket
        try:
            try:
                self.socket.sendall(b'\n')
            except OSError:
                pass
            try:
                self.socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                # A connection the console has reset is not connected
                # (ENOTCONN).
                pass
        finally:
            self._drop()

    def resync(self, why):
        """The driver does not know its place in the stream: close the
        connection and open a new one, which holds nothing of the old one's.
        With no connection there is no place to have lost, and the next
        wake-up opens one.  Raises what openPort raises if the console
        cannot be reached; the port then has no connection."""
        if not self.connected():
            return
        log.error("Lost its place in what the console sends (%s); opening a new connection.",
                  why)
        self._drop()
        self._connect()

    def _replace(self, why):
        """A new connection (resync), for whatever gave up on a reply and
        then raises its own error or tries again (get_data_with_crc16 here,
        the ADVDMP and ADVTIME readers): a connect that fails is not raised
        over that, and the next wake-up opens the connection."""
        try:
            self.resync(why)
        except weewx.WeeWxIOError:
            pass

    def send_data(self, data):
        """Send a command line and read the console's one-byte answer: see
        the base, whose ERROR line, whose error's words and whose no retry
        this keeps (weewxd's LOOP and download requests come this way too,
        and what they log of a failure is as it was).  What differs is the
        class of the error for a NAK, the console refusing the line:
        ConsoleRefused, a WeeWxIOError like the base's, so nothing that
        catches the one misses the other, and weectl device can say it was
        refused."""
        self.write(data)
        _resp = self.read()
        if _resp == _ack:
            return
        log.error("send_data: no <ACK> received from Vantage console")
        if _resp == _nak:
            raise ConsoleRefused("No <ACK> received from Vantage console")
        raise weewx.WeeWxIOError("No <ACK> received from Vantage console")

    # The longest line of a text command's reply that is read before it is
    # given up on.  The longest any reply has is under 30 bytes (BARDATA's
    # "VIRTUAL TEMP <n>", RXCHECK's five numbers).
    COMMAND_LINE_MAX = 64

    def send_command(self, command, max_tries=3, lines=0):
        """Send a Davis text command and return the lines of its reply after
        the OK, as the base does.  Here the reply is read to its end, each
        read waiting up to the read timeout, and command_delay is not used:
        the reply is 'OK' between line endings and then `lines` lines, which
        the caller states, so its end is known and a reply that is late is
        waited for.  (The base looks once, command_delay after sending; a
        reply later than that is taken for a failure, its first two bytes
        are then read by the next wake-up as the answer to its newline, and
        the command is sent again.)

        A refusal, the one byte NAK in place of the reply, raises
        ConsoleRefused at once: no further try, and no new connection, the
        port's place being known.  Any other try that fails after the
        command was written gets a new connection after it, the last try
        included (rule 3 of "An advantage console"): what has come and what
        may still come must not be read as the next reply.  A try whose
        wake-up failed wrote nothing and replaces nothing.  Only WeeWxIOError
        is caught."""
        for count in range(max_tries):
            asked = False
            try:
                self.wakeup_console(max_tries=max_tries)
                asked = True
                self.write(command)
                reply = self._command_reply(command, lines)
                if reply is not None:
                    return reply
            except ConsoleRefused:
                raise
            except weewx.WeeWxIOError:
                # Caught an error. Keep trying...
                pass
            if asked:
                self._replace("a reply to a command was given up on")
            log.debug("send_command; try #%d failed", count + 1)

        text = command.strip().decode('ascii', 'replace')
        log.error("Max retries exceeded while sending command %s", text)
        raise weewx.RetriesExceeded("Max retries exceeded while sending command %s" % text)

    def _command_reply(self, command, lines):
        """Read the reply to a text command just written: its lines after the
        OK, without their endings, or None if what came is not that reply.
        Raises ConsoleRefused for a NAK, which is read alone: nothing comes
        after it."""
        first = self.read(1)
        if first == _nak:
            raise ConsoleRefused("The console refused %s"
                                 % command.strip().decode('ascii', 'replace'))
        if first != b'\n' or self.read(5) != b'\rOK\n\r':
            return None
        reply = []
        for unused_count in range(lines):
            line = b''
            while not line.endswith(b'\n\r'):
                if len(line) >= self.COMMAND_LINE_MAX:
                    return None
                line += self.read(1)
            reply.append(line[:-2])
        return reply

    def send_data_with_crc16(self, data, max_tries=3):
        """Send data with its CRC and read the console's one-byte answer: see
        the base.  Here the data is sent ONCE, whatever max_tries is.  TCP
        loses nothing, so an ACK that has not come is late: sent again, the
        data is received twice, the second copy as the console's next
        command.  An ACK returns.  A NAK is the console refusing the change
        (it could not run with it, or could not save it): ConsoleRefused,
        and the connection is kept.  Anything else, a CAN for a CRC the
        console did not accept or a read that failed, gets a new connection
        (rule 3 of "An advantage console") and the base's error."""
        self.write(data + struct.pack(">H", crc16(data)))
        try:
            _resp = self.read()
        except weewx.WeeWxIOError as e:
            self._replace("a write was not acknowledged")
            log.error("Unable to pass CRC16 check while sending data to Vantage console")
            raise weewx.CRCError("Unable to pass CRC16 check while sending data to Vantage "
                                 "console") from e
        if _resp == _ack:
            return
        if _resp == _nak:
            raise ConsoleRefused("The console refused the data of a write")
        self._replace("a write was not acknowledged")
        log.error("Unable to pass CRC16 check while sending data to Vantage console")
        raise weewx.CRCError("Unable to pass CRC16 check while sending data to Vantage console")

    def get_data_with_crc16(self, nbytes, prompt=None, max_tries=3):
        """Get a packet of data and check its CRC: see the base.  Here the
        reply is read once, whatever max_tries is, and RESEND is never
        written.  TCP loses nothing, so a reply that has not come is late:
        asked for again, a second copy follows the first, and this port's
        read, which keeps what a read that timed out had received, would
        return the first and leave the second to be read as the next reply.
        A reply not read whole and good gets a new connection (rule 3 of
        "An advantage console"), and the caller asks again on that."""
        if prompt:
            self.write(prompt)
        try:
            _buffer = self.read(nbytes)
        except weewx.WeeWxIOError:
            self._replace("a reply was not read to its end")
            raise
        if crc16(_buffer) == 0:
            return _buffer
        self._replace("a reply failed its CRC")
        log.error("Unable to pass CRC16 check while getting data")
        raise weewx.CRCError("Unable to pass CRC16 check while getting data")

    def _connect(self):
        """Open a connection where there is none, for a resync or a wake-up.
        No sooner than ADVANTAGE_RESYNC_WAIT after the last such attempt
        began, a resync's or a wake-up's.  A failure is logged by the reopen
        loop's rule (the first, then the first one REOPEN_LOG_EVERY seconds
        or more after the last line) and raised.  Only WeeWxIOError is caught, so a shutdown
        passes through the wait and the open."""
        if self._last_connect_at is not None:
            wait = ADVANTAGE_RESYNC_WAIT - (_monotonic() - self._last_connect_at)
            if wait > 0:
                time.sleep(wait)
        self._last_connect_at = _monotonic()
        try:
            self.openPort(reopening=True)
        except weewx.WeeWxIOError as e:
            now = _monotonic()
            if (self._connect_logged_at is None
                    or now - self._connect_logged_at >= VantageNext.REOPEN_LOG_EVERY):
                log.error("Could not open a new connection: %s.", e)
                self._connect_logged_at = now
            raise

    def openPort(self, reopening=False):
        # A new connection has nothing of the old one's, and the old one, if
        # it is somehow still open, is not left behind holding a session.
        self._drop()
        super().openPort(reopening)
        try:
            name, version, protocol = self._identify()
        except weewx.WeeWxIOError as e:
            # The reopen loop and _connect do their own logging.
            if not reopening:
                log.error("%s.", e)
            raise
        self._connect_logged_at = None
        self.console_protocol = protocol
        self.console_name, self.console_version = name, version
        log.info("Advantage console %s: version %s, protocol %d.", name, version, protocol)
        if self.wants_protocol_2() and self.loop_request_set:
            log.info('%-19s: not used for the LOOP packets weewxd reads from this console '
                     '(protocol 2 sends LOOP1 and LOOP2 in every frame)', 'loop_request')

    def _identify(self):
        """Ask the console who it is: (name, version, protocol number).
        Anything but an advantage console speaking this driver's protocol, or
        a later one, closes the socket and raises WeeWxIOError with the
        reason, which carries no closing period: both callers add their own.
        Nothing is logged here."""
        try:
            return self._ask_identity()
        except weewx.WeeWxIOError:
            self.socket.close()
            raise

    def _exchange(self, data, done, most=ADVANTAGE_ID_MAX):
        """Send data on the socket, then receive until done(buffer) or
        `most` bytes.  Returns the buffer and how receiving ended:
        None (done), 'timeout', 'closed', or the socket's error.  Each
        receive takes whatever part of the reply has come, so a reply split
        across segments is put together; the whole exchange is given the
        read timeout, however many pieces the reply comes in."""
        import socket
        buffer = b''
        deadline = min(_monotonic() + self.timeout, self._deadline)
        try:
            self.socket.sendall(data)
            while not done(buffer) and len(buffer) < most:
                remaining = deadline - _monotonic()
                if remaining <= 0:
                    return buffer, 'timeout'
                self.socket.settimeout(remaining)
                received = self.socket.recv(most - len(buffer))
                if not received:
                    return buffer, 'closed'
                buffer += received
        except socket.timeout as e:
            if e.errno is not None:
                # Not this exchange's own timeout (which has no errno) but
                # the system's word that the connection has timed out.
                return buffer, e
            return buffer, 'timeout'
        except ConnectionError:
            return buffer, 'closed'
        except OSError as e:
            return buffer, e
        finally:
            # The timeout every later read is made with.
            try:
                self.socket.settimeout(self.timeout)
            except OSError:
                pass
        return buffer, None

    def _ask_identity(self):
        where = (self.host, self.port)

        def refuse(ended, answered):
            """What a closed connection or a socket error is refused with.
            Each reason says what was seen: a connection closed before any
            answer is what a console with all its connections taken does;
            one closed after an answer is not."""
            if ended == 'closed' and not answered:
                return weewx.WeeWxIOError(
                    "%s port %d closed the connection as soon as it was opened; an advantage "
                    "console does this when it has as many connections as it allows" % where)
            if ended == 'closed':
                return weewx.WeeWxIOError("%s port %d closed the connection before it had "
                                          "said what it is" % where)
            if answered:
                return weewx.WeeWxIOError("%s port %d began to answer, and the connection "
                                          "failed before it had said what it is (%s)"
                                          % (where + (ended,)))
            # A hung advantage console; or a Davis console that is asleep,
            # which can need a second newline (the guard asks only once, to
            # stay quiet in the reopen loop), so the reason names that too.
            return weewx.WeeWxIOError("%s port %d accepted the connection and did not answer "
                                      "(%s).  If it is a Davis console, it wants type = ethernet"
                                      % (where + (ended,)))

        answer, ended = self._exchange(b'\n', lambda buffer: len(buffer) >= 2)
        if ended == 'timeout':
            raise refuse('timed out', bool(answer))
        if ended is not None:
            raise refuse(ended, bool(answer))
        if answer != b'\n\r':
            raise weewx.WeeWxIOError("%s port %d answered a newline with %r, which is not a "
                                     "console's answer" % (where + (answer,)))
        # A whole reply is \n\r OK \n\r the line \n\r: three line endings.
        reply, ended = self._exchange(b'ADVID\n', lambda buffer: buffer.count(b'\n\r') >= 3)
        if ended is not None and ended != 'timeout':
            raise refuse(ended, True)
        if ended == 'timeout' and b'OK' not in reply:
            # A Davis console answers a line it does not know with \n\r and
            # nothing more.  What is known is only that: the reason says so,
            # and what to do if that is what this is.
            raise weewx.WeeWxIOError(
                "%s port %d answered a newline and did not answer ADVID, as a Davis console "
                "or a WeatherLinkIP does not.  If it is one, it wants type = ethernet" % where)
        if ended == 'timeout':
            # Begun, and not finished in time: said as that, not as an
            # answer that is not an advantage console's.
            raise refuse('timed out', True)
        fields = None
        if reply.startswith(b'\n\rOK\n\r') and reply.endswith(b'\n\r') \
                and reply.count(b'\n\r') == 3:
            fields = reply[6:-2].split(b' ')
        if (fields is None or len(fields) != 4 or fields[0] != b'advantage-console'
                or not fields[1].isdigit()):
            raise weewx.WeeWxIOError("%s port %d answered ADVID with %r, which is not an "
                                     "advantage console's answer" % (where + (reply,)))
        if int(fields[1]) < ADVANTAGE_PROTOCOL_MIN:
            raise weewx.WeeWxIOError(
                "%s port %d speaks advantage protocol %s; this driver needs %d or later.  "
                "Upgrade the advantage console"
                % (where + (fields[1].decode('ascii'), ADVANTAGE_PROTOCOL_MIN)))
        return (fields[3].decode('ascii', 'replace'), fields[2].decode('ascii', 'replace'),
                int(fields[1]))

    def wakeup_console(self, max_tries=3):
        """Get the console's attention: one newline, the frames it had
        written before it read it, and its one answer.  See "An advantage
        console" for the rules this keeps."""

        for count in range(max_tries):
            try:
                if not self.connected():
                    # A connect that fails is this try's failure.
                    self._connect()
                if not self._awaiting:
                    # Nothing has been asked, so nothing but LOOP frames can
                    # be waiting.  A look at what is, with no wait: it is put
                    # back.
                    waiting = self.queued_bytes()
                    if waiting:
                        head = self.read(min(2, waiting))
                        self._partial = head + self._partial
                        if not b'LO'.startswith(head):
                            self.resync("bytes were waiting that it had not asked for")
                    self.write(b'\n')
                    self._awaiting = True
                _resp = self.read(2)
                frames = 0
                while _resp == b'LO' and frames < ADVANTAGE_DRAIN_FRAMES:
                    try:
                        self.read(self.frame_size() - 2)
                    except weewx.WeeWxIOError:
                        # A frame is read past whole or not at all: its
                        # first two bytes go back in front of what the
                        # failed read kept.  Not when the read found the
                        # connection gone: nothing of it is kept.
                        if self.connected():
                            self._partial = _resp + self._partial
                        raise
                    frames += 1
                    _resp = self.read(2)
                if _resp == b'\n\r':
                    self._awaiting = False
                    log.debug("Wake up of console successful, past %d frames", frames)
                    return
                # The new connection is clean: the next try asks on it.
                if _resp == b'LO':
                    self.resync("more frames were waiting than a LOOP batch can leave")
                else:
                    self.resync("bytes came that are neither a frame nor the answer to a "
                                "newline")
            except weewx.WeeWxIOError:
                pass

            log.debug("Retry #%d unable to wake up console... sleeping", count)
            time.sleep(self.wait_before_retry)

        log.error("Unable to wake up Vantage console")
        raise weewx.WakeupError("Unable to wake up Vantage console")


# ===============================================================================
#                           class AdvantagePair
# ===============================================================================

# A second console
#
# With type = advantage, weewx.conf may name a second advantage console
# (second_host).  weewxd's driver reads it while the first, the one host
# names, does not answer, and goes back to the first by itself, so that live
# data does not stand still.  Two consoles hear the same transmitters, stamp
# their LOOP frames alike (one for each even second) and keep ten minutes of
# them, so the second is asked for the frames after the last stamp received,
# whichever console that came from, and no packet is missed by the change.
#
# AdvantagePair is the port, in place of AdvantageWrapper, only when a second
# is named.  It differs from it in which console an opening reaches, in when a
# connection is given up, and in what the protocol is told of the console
# being read; everything else, the four rules among it, is AdvantageWrapper's.
# weectl device never has one (VantageNext.reads_second_console).
#
# A console's trouble (_Console.trouble_at) is when it stopped being of use:
#
#   begins   at the first failure after data, dated from when the operation
#            that failed began: a connection found closed, a connect or an
#            identification that failed, a read that timed out, five LOOP
#            batches failed in a row.
#   ends     when a LOOP frame or a download's reply from it passes its CRC
#            (received), or it passes a look.  Not at an answer to ADVID or an
#            ACK: the console's network side answers those for as long as its
#            receiver is connected to it, hung or not.
#
# Which console an opening tries (_order), the next one when one fails:
#
#   WeeWX starts                         the first, the second.
#   the connection was closed, or an     the first; the second if the first's
#   opening failed                       trouble is SECOND_AFTER old.
#   an OPEN connection was given up:     the other console, then the one given
#   a read timed out, or five LOOP       up.  (Not the same one first: a hung
#   batches failed in a row              console would answer ADVID again.)
#   a resync                             the console being read, which is not
#                                        in question; then by the second row.
#
# The wake-up, a resync, the reopen loop and the start all open the port by
# openPort, so each of them follows the one rule.  Attempts are as far apart
# as with one console, and one attempt may try both.
#
#   being read    event                                       then
#   ------------  ------------------------------------------  -----------------
#   none (start)  the first answers / only the second does    it / the second
#   none (start)  neither answers                             raised to WeeWX
#   the first     closed or refused, trouble SECOND_AFTER     the second, if it
#                 old                                         answers
#   the first     given up                                    the same
#   the second    a look at the first fails                   the second
#   the second    a look at the first succeeds                the first
#   the second    closed                                      the first, if it
#                                                             answers, else the
#                                                             second
#   the second    given up                                    the first, if it
#                                                             answers, else the
#                                                             second
#   either        neither answers                             tried again
#   any           the second answers and is refused           as if it had not
#                 (_check_second)                             answered
#
# A look (look), between two LOOP frames, LOOK_EVERY seconds after the change
# to the second and then after the last look: the first is connected to,
# identified and asked for its last minute, the 30 frames that end 4 s before
# its own time, all in LOOK_LIMIT seconds.  (A frame is made at most 2.1 s
# after its second.)  A console keeps its frames from when its receiver
# started, so those 30 say that it has run for a minute, that it is running,
# and that it holds what comes next, so long as the last frame received is
# within that minute: no look is made while the driver is further behind than
# half of it.  It has then sent all that it was asked for, nothing is awaited
# and nothing is kept, so its connection is at the port's "idle" and becomes
# the port's.  A look that fails changes nothing.
#
# When WeeWX starts and the first answers, the second is connected to once and
# closed again (_try_second), so that a name, a port or a setting that is
# wrong is in the log then, and not found when the second is needed.
#
# What is used from the second as it is used from the first, and what is not:
#
#   the last stamp   the stream's: kept across a change.
#   a frame at or before the last stamp, by SECOND_REPEATS seconds at most
#                    read and not used, until the first frame used from the
#                    console changed to.  It may not yet have made the frame
#                    the other had sent, and answers with its next one
#                    whatever its stamp.
#   the day's rain   each console's own count: the first packet used after a
#                    change has no rain, and the next ones are counted from
#                    it.  The archive record has what fell between.
#   the rain bucket  the connection's own (EEPROM 0x2B).
#   inside temperature and humidity, the inside alarm and the UPS's values
#                    another room's and another computer's: left out, the key
#                    absent, unless second_inside is true.  WeeWX then fills a
#                    divided interval's record from the LOOP packets of the
#                    first.
#   archive records  under their epochs, as the first's are.  But a second
#                    whose oldest record begins after the last one stored
#                    could never be followed by the first's older ones (WeeWX
#                    asks for what is after its newest), so its records are
#                    withheld until the first has been away SECOND_WITHHELD
#                    seconds, the longest stop a console fills from its peer
#                    (AdvantageProtocol._withheld).
#
# A second is refused (_check_second)
#
#   that speaks less than protocol 4: its records say neither their length
#       nor their reception;
#   whose archive interval is not the first's: records of two lengths overlap
#       at a change, and the rain of the overlap would be counted twice;
#   whose clock is more than SECOND_CLOCK seconds from the first's: the
#       stamps are what ties the two together, so their clocks must be
#       closely in step.
#
# The first's interval and clock are those it last said, at an opening or
# before a LOOP batch (ask_again), which is every few minutes; a first not read
# in this run is not compared with.  A clock is kept as its difference from
# _monotonic, so that the host's own clock, which may be wrong or be set, plays
# no part; and since the two would drift apart, it is compared with for
# SECOND_CLOCK_FOR seconds.
#
# A console's address is kept once its name has been looked up, and used from
# then on: a look-up has no time limit of its own, and with the name servers
# away each would hold up the other console's turn.  The name is looked up
# again, if that was last done ADDRESS_FOR seconds ago or more (_stale), at a
# look and after an attempt in which both consoles failed.  One with no address
# yet is looked up at any attempt, NO_ADDRESS_FOR seconds after the last.
#
# _monotonic readings, all: trouble_at; _looked_at, when the last look began
# or the change to the second was made; looked_up_at, when a console's name
# was last looked up; clock_at, when it last said its time.
#
# The lines a failing pair could repeat at every attempt (_may_say) are each
# written once and then once in REOPEN_LOG_EVERY seconds, until a frame is
# received.

# The options, which no other type has.
SECOND_OPTIONS = ('second_host', 'second_tcp_port', 'second_inside')
# See above.  Attempts begin ADVANTAGE_RESYNC_WAIT (5) seconds apart, and half
# a second less makes certain that the second attempt finds the trouble old.
SECOND_AFTER = 4.5
SECOND_REPEATS = 10
SECOND_WITHHELD = 12 * 3600
SECOND_CLOCK = 1.0
SECOND_CLOCK_FOR = 3600
# What is another room's, and another computer's, on the second console.
SECOND_LEFT_OUT = ('inTemp', 'inHumidity', 'insideAlarm',
                   'consBatteryVoltage', 'upsRuntime', 'upsCharge', 'upsOnBattery')


class _Console:
    """One of the two consoles: where it is, and what is known of it."""

    def __init__(self, host, port):
        self.host = host
        self.port = port
        # See "A second console".
        self.trouble_at = None
        self.why = None
        self.address = None
        self.looked_up_at = None
        # The archive interval, the rain bucket and the time (less
        # _monotonic) it last said, and when it said the time; None, never.
        self.interval = None
        self.rain_bucket = None
        self.clock = None
        self.clock_at = None
        # What a line last said it was refused for.
        self.refused = None

    def note(self, said):
        """Keep what it has just said of its settings and its time."""
        self.interval, self.rain_bucket = said.archive_interval, said.rain_bucket
        self.clock, self.clock_at = said.clock, _monotonic()

    def begin_trouble(self, at, why):
        if self.trouble_at is None:
            self.trouble_at = at
        self.why = why

    def trouble_age(self):
        return 0.0 if self.trouble_at is None else _monotonic() - self.trouble_at


class AdvantagePair(AdvantageWrapper):
    """The connection to one of two advantage consoles: see "A second
    console"."""

    # A connect and its identification last no longer than this, so that a
    # console whose computer is off does not hold up the other.  (A lost
    # first packet is sent again after one second.)
    CONNECT_LIMIT = 1.5
    LOOK_EVERY = 60
    LOOK_LIMIT = 0.5
    LOOK_FRAMES = 30
    ADDRESS_FOR = 600
    NO_ADDRESS_FOR = 60
    # What the console last said (_ask_settings).
    archive_interval = None
    clock = None

    def __init__(self, first, second, second_inside, timeout, wait_before_retry, command_delay,
                 loop_request_set=False):
        super().__init__(first.host, first.port, timeout, wait_before_retry, command_delay,
                         loop_request_set)
        self.first = first
        self.second = second
        self.second_inside = second_inside
        # The console being read: the one the connection is to or, with no
        # connection, last was to.  None until the port is first opened.
        self.reading = None
        # The console whose open connection was given up, until the next
        # opening; and whether that opening is a resync's.
        self._given_up = None
        self._resyncing = False
        # The connection being made, until it is the port's, so that closePort
        # finds it whatever interrupted the making.
        self._dialing = None
        # When the read or write in hand began.
        self._began = _monotonic()
        self._looked_at = _monotonic()
        self._second_since = _monotonic()
        self._said = {}
        self._drop()

    # What the protocol asks of the console being read.

    @property
    def on_second(self):
        return self.reading is self.second

    @property
    def left_out(self):
        return SECOND_LEFT_OUT if self.on_second and not self.second_inside else ()

    @property
    def named(self):
        return 'the console %s' % self.reading.host if self.reading else 'the console'

    def first_away(self):
        """How long the first console has been in trouble, in seconds."""
        return self.first.trouble_age()

    def received(self):
        self.reading.trouble_at = None
        self._said.clear()
        self._connect_logged_at = None

    def _may_say(self, kind):
        """Whether to write a line that could repeat at every attempt: see "A
        second console"."""
        now = _monotonic()
        if kind in self._said and now - self._said[kind] < VantageNext.REOPEN_LOG_EVERY:
            return False
        self._said[kind] = now
        return True

    # The connection's end.

    def _drop(self):
        super()._drop()
        self.rain_bucket = self.archive_interval = self.clock = None
        # Of the second console's records (AdvantageProtocol.archive_records):
        # where its oldest begins, None until it is asked; and whether a gap
        # in them has been logged.
        self.oldest_start = None
        self.gap_logged = False

    def _lost(self, seen):
        self.reading.begin_trouble(self._began, str(seen))
        if self._may_say(('lost', self.reading)):
            log.error("Lost the connection to %s (%s).", self.named, seen)
        self._drop()

    def _give_up(self, began, why):
        """Close the connection, if it is still open, to a console that is of
        no use, and have the next opening try the other one first."""
        self.reading.begin_trouble(began, why)
        if self._may_say(('given up', self.reading)):
            log.error("Giving up the connection to %s: %s.", self.named, why)
        self._given_up = self.reading
        self._drop()

    def read(self, chars=1):
        self._began = _monotonic()
        try:
            return super().read(chars)
        except weewx.WeeWxIOError:
            if self.connected():
                # The read's own timeout.  With another console to turn to, a
                # stall is as good as a close: what was not received is asked
                # for again by its stamp.
                self._give_up(self._began, 'it sent nothing for %.0f seconds' % self.timeout)
            raise

    def write(self, data):
        self._began = _monotonic()
        super().write(data)

    def batches_failed(self):
        # Whether or not the last of them ended the connection.
        self._give_up(_monotonic(), '%d LOOP batches in a row failed'
                      % VantageNext.LOOP_BATCH_TRIES)

    def closePort(self):
        try:
            super().closePort()
        finally:
            dialing, self._dialing = self._dialing, None
            if dialing is not None:
                dialing._drop()

    # Its beginning.

    def resync(self, why):
        self._resyncing = True
        try:
            super().resync(why)
        finally:
            self._resyncing = False

    def _order(self):
        """The consoles an opening tries, in turn.  Whether the second follows
        a first that was closed or refused is decided after the first has been
        tried: see "A second console"."""
        given_up, self._given_up = self._given_up, None
        if given_up is not None:
            yield self.second if given_up is self.first else self.first
            yield given_up
            return
        if self._resyncing and self.on_second:
            yield self.second
            yield self.first
            return
        starting = self.reading is None
        yield self.first
        if starting or self.first.trouble_age() >= SECOND_AFTER:
            yield self.second

    def openPort(self, reopening=False):
        self._drop()
        starting = self.reading is None
        failures = []
        for console in self._order():
            began = _monotonic()
            try:
                dialed = self._dial(console, self.CONNECT_LIMIT)
            except weewx.WeeWxIOError as e:
                console.begin_trouble(began, str(e))
                failures.append(str(e))
            else:
                self._take(console, dialed)
                if starting and console is self.first:
                    self._try_second()
                return
        if len(failures) == 2:
            # Either may have moved.
            for console in (self.first, self.second):
                if self._stale(console):
                    self._look_up(console)
        reason = '; '.join(failures)
        # The reopen loop and _connect do their own logging.
        if not reopening:
            log.error("%s.", reason)
        raise weewx.WeeWxIOError(reason)

    def _try_second(self):
        """At WeeWX's start, with the first console read: say whether the
        second could be.  (_check_second says why one is refused.)"""
        try:
            dialed = self._dial(self.second, self.CONNECT_LIMIT)
        except weewx.WeeWxIOError as e:
            if self.second.refused is None:
                log.error("The second console, %s, does not answer now (%s).  It is tried again "
                          "when the first does not answer.", self.second.host, e)
            return
        self._dialing = None
        dialed._drop()
        log.info("The second console, %s, answers, and is read when the first, %s, does not.",
                 self.second.host, self.first.host)

    def _stale(self, console):
        """Whether a console's name may be looked up again."""
        kept_for = self.NO_ADDRESS_FOR if console.address is None else self.ADDRESS_FOR
        return (console.looked_up_at is None
                or _monotonic() - console.looked_up_at >= kept_for)

    def _look_up(self, console):
        """Look a console's name up.  Returns the error if that fails; the
        address kept then stays."""
        import socket
        console.looked_up_at = _monotonic()
        try:
            console.address = socket.gethostbyname(console.host)
        except (OSError, UnicodeError, TypeError) as e:
            # (UnicodeError: a name that cannot be one.  TypeError: more than
            # one, which a comma in weewx.conf makes a list.)
            return e
        return None

    def _address(self, console, looking):
        """The console's address: see "A second console"."""
        error = "its name has not been found"
        if (looking or console.address is None) and self._stale(console):
            error = self._look_up(console)
        if console.address is None:
            raise weewx.WeeWxIOError("%s: %s" % (console.host, error))
        return console.address

    def _dial(self, console, limit, looking=False):
        """A connection to a console, identified, with its settings read, in
        `limit` seconds; for a look, with its last minute of frames seen.
        Raises WeeWxIOError, naming the console, and leaves nothing open.
        Nothing of the port's own connection is touched."""
        import socket
        address = self._address(console, looking)
        dialed = AdvantageWrapper(console.host, console.port, self.timeout,
                                  self.wait_before_retry, self.command_delay)
        dialed._deadline = _monotonic() + limit
        self._dialing = dialed
        try:
            try:
                dialed.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                dialed.socket.settimeout(limit)
                dialed.socket.connect((address, console.port))
            except (OSError, OverflowError) as e:
                # (OverflowError: a port number that cannot be one.)
                raise weewx.WeeWxIOError("%s port %d: %s" % (console.host, console.port, e))
            (dialed.console_name, dialed.console_version,
             dialed.console_protocol) = dialed._identify()
            self._ask_settings(dialed)
            if console is self.second:
                self._check_second(dialed)
            if looking:
                self._ask_last_minute(dialed)
        except weewx.WeeWxIOError:
            self._dialing = None
            dialed._drop()
            raise
        # A shutdown, here or before it is taken, leaves it to closePort.
        return dialed

    @staticmethod
    def _ask_settings(port):
        """Read a console's rain bucket and archive interval (EEPROM 0x2B and
        0x2D) and its time, on the socket of an idle connection: the driver's
        own ways of asking begin with a wake-up, which would open the port
        from inside its opening."""
        reply, ended = port._exchange(b'EEBRD 2B 3\n', lambda buffer: len(buffer) >= 6)
        if ended is not None or reply[:1] != _ack or len(reply) != 6 or crc16(reply[1:]):
            raise weewx.WeeWxIOError("%s port %d did not give its settings (%s)"
                                     % (port.host, port.port, ended or repr(reply)))
        asked = _monotonic()
        line, ended = port._exchange(b'ADVTIME\n', lambda buffer: buffer.count(b'\n\r') >= 3)
        time_said = ADVTIME_REPLY.fullmatch(line[6:-2])
        if ended is not None or line[:6] != b'\n\rOK\n\r' or not time_said:
            raise weewx.WeeWxIOError("%s port %d did not give its time (%s)"
                                     % (port.host, port.port, ended or repr(line)))
        port.rain_bucket = (reply[1] & 0x30) >> 4
        port.archive_interval = reply[3] * 60
        port.clock = int(time_said.group(1)) + int(time_said.group(2)) / 1000.0 - asked

    def ask_again(self):
        self._began = _monotonic()
        try:
            self._ask_settings(self)
        except weewx.WeeWxIOError as e:
            # The connection is at no known place, if it is there at all.
            self._lost(e)
            raise
        self.reading.note(self)

    def _check_second(self, dialed):
        """Raise if the second console is not one to read: see "A second
        console".  Says so once for each reason."""
        kind = refusal = None
        first = self.first
        if not dialed.wants_protocol_4():
            kind = 'protocol'
            refusal = ("it speaks advantage protocol %d, and a second console needs %d or later"
                       % (dialed.console_protocol, ADVANTAGE_PROTOCOL_4))
        elif first.interval not in (None, dialed.archive_interval):
            kind = 'interval'
            refusal = ("its archive interval is %d s and the first console's is %d s; set the "
                       "two alike" % (dialed.archive_interval, first.interval))
        elif (first.clock is not None and _monotonic() - first.clock_at < SECOND_CLOCK_FOR
              and abs(dialed.clock - first.clock) > SECOND_CLOCK):
            kind = 'clock'
            refusal = ("its clock is %+.1f s from the first console's; keep the two in step"
                       % (dialed.clock - first.clock))
        if kind != self.second.refused:
            self.second.refused = kind
            if refusal:
                log.error("The second console, %s, is not used: %s.", self.second.host, refusal)
        if refusal:
            raise weewx.WeeWxIOError("%s is not used: %s" % (self.second.host, refusal))

    def _ask_last_minute(self, dialed):
        """Raise unless the console sends its last minute whole: see "A second
        console"."""
        size = dialed.frame_size()
        now = int(dialed.clock + _monotonic())
        end = now - now % ADVANTAGE_BEAT - 2 * ADVANTAGE_BEAT
        after = end - self.LOOK_FRAMES * ADVANTAGE_BEAT
        whole = 1 + self.LOOK_FRAMES * size
        reply, ended = dialed._exchange(
            b"ADVLOOP %d %d %d\n" % (dialed.loop_mask(1), self.LOOK_FRAMES, after),
            lambda buffer: len(buffer) >= whole, most=whole)
        if ended is not None or reply[:1] != _ack:
            raise weewx.WeeWxIOError("%s did not send its last minute (%s)"
                                     % (dialed.host, ended or repr(reply[:1])))
        frames = [reply[at:at + size] for at in range(1, whole, size)]
        stamps = [struct.unpack_from("<I", frame, size - 6)[0] for frame in frames]
        if (any(crc16(frame) for frame in frames)
                or stamps != list(range(after + ADVANTAGE_BEAT, end + 1, ADVANTAGE_BEAT))):
            raise weewx.WeeWxIOError("%s did not send its last minute whole" % dialed.host)

    def _take(self, console, dialed):
        """Make a connection that has been made the port's, and close the one
        it had.  Nothing is awaited on it and nothing of it is kept, so the
        port is idle; and its last exchange has put the read timeout back."""
        was, why = self.reading, self.first.why
        self._drop()
        self.socket, self._dialing = dialed.socket, None
        self.console_name, self.console_version = dialed.console_name, dialed.console_version
        self.console_protocol = dialed.console_protocol
        self.rain_bucket, self.archive_interval = dialed.rain_bucket, dialed.archive_interval
        self.clock = dialed.clock
        self.reading = console
        other = self.second if console is self.first else self.first
        if self._may_say(('opened', console)):
            log.info("Advantage console %s: version %s, protocol %d.", self.console_name,
                     self.console_version, self.console_protocol)
            if self.wants_protocol_2() and self.loop_request_set:
                log.info('%-19s: not used for the LOOP packets weewxd reads from this console '
                         '(protocol 2 sends LOOP1 and LOOP2 in every frame)', 'loop_request')
        if console is self.second and was is not self.second:
            self._looked_at = self._second_since = _monotonic()
            if self._may_say('to the second'):
                log.error("Reading the second console, %s: the first, %s, has been in trouble for "
                          "%.0f s (%s).", console.host, self.first.host, self.first_away(), why)
        elif console is self.first and was is self.second:
            if self._may_say('to the first'):
                log.info("Reading the first console, %s, again, after %.0f s on the second.",
                         console.host, _monotonic() - self._second_since)
        if other.interval not in (None, dialed.archive_interval):
            # Only a run that began on the second comes to this: a second that
            # differs from the first is refused.  Or both have been changed.
            if self._may_say('interval'):
                log.error("The archive interval of %s is %d s, and %s said %d s.  Set the two "
                          "alike, and restart WeeWX.", console.host, dialed.archive_interval,
                          other.host, other.interval)
        if other.rain_bucket not in (None, dialed.rain_bucket) and self._may_say('bucket'):
            log.error("The rain bucket of %s is type %d, and %s said type %d.  Each one's rain is "
                      "counted by its own; if one collector feeds both, one setting is wrong.",
                      console.host, dialed.rain_bucket, other.host, other.rain_bucket)
        console.note(dialed)

    def look(self, last_stamp):
        if not self.on_second or _monotonic() - self._looked_at < self.LOOK_EVERY:
            return False
        if self.clock + _monotonic() - last_stamp > self.LOOK_FRAMES:
            # Behind, after a stall of WeeWX's: the second still has frames to
            # send that the first may not hold.  Looked for once caught up.
            return False
        self._looked_at = _monotonic()
        try:
            dialed = self._dial(self.first, self.LOOK_LIMIT, looking=True)
        except weewx.WeeWxIOError as e:
            log.debug("The first console is not ready: %s", e)
            return False
        self._take(self.first, dialed)
        # Its frames have been seen.
        self.received()
        return True


# ===============================================================================
#                 The console's midnight jump, and what the driver keeps
# ===============================================================================

# EEPROM 0x2E holds the clock correction a console makes just after local
# midnight: a signed byte, in quarter-seconds, NEGATED (0xF3 = -13 is a 3.25 s
# jump forward), and 0x2F holds its one's complement.  The console applies it
# as a slew, 0.25 s a second, from about 00:00:02.  A new value is used at the
# next midnight with no NEWSETUP, writing it costs no ISS reception, and
# negative and zero jumps work too.  See "Keeping the console clock" below.
JUMP_OFFSET = 0x2E
JUMP_MIN, JUMP_MAX = -8.0, 8.0


def jump_encode(jump):
    """The (0x2E, 0x2F) bytes for a jump in seconds, a whole number of
    quarter-seconds within JUMP_MIN..JUMP_MAX."""
    quarters = jump * 4
    if not JUMP_MIN <= jump <= JUMP_MAX or abs(quarters - round(quarters)) > 1e-9:
        raise ValueError("A midnight jump must be a whole number of quarter-seconds in "
                         "%.0f..%.0f s, not %r" % (JUMP_MIN, JUMP_MAX, jump))
    value = (-int(round(quarters))) & 0xFF
    return value, (~value) & 0xFF


def jump_decode(pair):
    """The jump in seconds that (0x2E, 0x2F) store, or None if 0x2F is not the
    complement of 0x2E."""
    value, complement = pair
    if complement != (~value) & 0xFF:
        return None
    return -(value - 256 if value >= 128 else value) / 4.0


FIRMWARE_MONTHS = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
                   'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')


def firmware_date(ver):
    """The date in a VER answer (b'Oct 29 2019', b'May  5 2005').  Parsed by
    hand: strptime's %b follows the locale.  Raises WeeWxIOError if it is
    not a date."""
    try:
        month, day, year = ver.decode('ascii').split()
        return datetime.date(int(year), FIRMWARE_MONTHS.index(month) + 1, int(day))
    except (UnicodeDecodeError, ValueError) as e:
        raise weewx.WeeWxIOError("The console's firmware date %r is not a date" % ver) from e


def firmware_version(nver):
    """The number in an NVER answer (b'3.88').  Raises WeeWxIOError if it is
    not a number."""
    try:
        return float(nver.decode('ascii'))
    except (UnicodeDecodeError, ValueError) as e:
        raise weewx.WeeWxIOError("The console's firmware version %r is not a number"
                                 % nver) from e


def round_to_quarter(secs):
    return math.floor(secs * 4 + 0.5) / 4.0


def clock_state_path(config_dict):
    """Where the driver keeps what it learns about the console clock: a
    vantagenext directory in the archive directory."""
    root = config_dict.get('WEEWX_ROOT', '')
    sqlite_root = config_dict.get('DatabaseTypes', {}).get('SQLite', {}).get('SQLITE_ROOT',
                                                                             'archive')
    return os.path.join(root, sqlite_root, 'vantagenext', 'clock.json')


class ClockState:
    """What the driver knows about the console clock, kept across restarts
    in a small JSON file.  None of it is needed to be safe: a missing or
    unreadable file only means learning the drift again."""

    VERSION = 1
    LEARNING, STEERING, FALLBACK = 'LEARNING', 'STEERING', 'FALLBACK'
    # Fields in a file that the state no longer has (precise_ts, verify_fails,
    # coarse_secs, from earlier 3.0 builds) are ignored.
    LOG_ENTRIES = 50

    def __init__(self, jump, now, state=LEARNING):
        self.state = state
        self.jump = jump              # the jump the console holds, s (None: unknown)
        self.jumps = [[now, jump]]    # [from this time on, the jump in force]
        self.drift = None             # learned, s a day; None while learning
        self.fitted_jump = None       # FALLBACK with no jump in EEPROM: the one learned
        self.readings = []            # readings: [host time, error, gap]; gap None: whole-second
        self.moves = []               # whole-second sets made: [host time, step]
        self.fallback_reason = None
        self.pending_jump = None      # [time written, jump]: a write not yet read back
        self.write_fails = 0          # jump writes in a row that failed
        self.decision_day = None      # 'YYYY-MM-DD' of the last evening (decision) reading
        self.reading_day = None       # 'YYYY-MM-DD' of the last reading of any kind
        self.coarse = False           # saved by a console read to the whole second (ethernet)
        self.log = []                 # [host time, what was done]

    def note(self, now, text):
        self.log = (self.log + [[now, text]])[-ClockState.LOG_ENTRIES:]

    def to_dict(self):
        return dict(version=ClockState.VERSION, **{k: v for k, v in vars(self).items()})

    @classmethod
    def from_dict(cls, d):
        """The state a dict describes, or ValueError.  Every field is checked:
        a file that parses but holds the wrong shapes must not reach the
        clock keeping, where it would raise inside getTime on every check."""
        def number(x):
            # Finite too: json reads NaN and Infinity, and one would raise
            # (math.floor) inside getTime, which WeeWX does not catch.
            return (isinstance(x, (int, float)) and not isinstance(x, bool)
                    and math.isfinite(x))

        def rows(x, width, nullable_last=False):
            return isinstance(x, list) and all(
                isinstance(r, list) and len(r) == width
                and all(number(v) for v in r[:-1])
                and (number(r[-1]) or (nullable_last and r[-1] is None)) for r in x)

        if not isinstance(d, dict) or d.get('version') != cls.VERSION:
            raise ValueError("not a version %d clock state" % cls.VERSION)
        if 'learning_day' in d and 'reading_day' not in d:
            # Before 3.2 the day's second reading only learned, and the field
            # was named for it; now every reading does, and the file carries
            # over under the new name.
            d = dict(d, reading_day=d['learning_day'])
        if 'coarse' not in d:
            # Saved by 3.2 or earlier: no console was steered from whole-second
            # readings then, so it was not.
            d = dict(d, coarse=False)
        # 3.0 and 3.1 worded the ethernet reason differently: the same
        # reason, in this release's words, so it compares equal everywhere
        # and reads right from weectl --info.
        reason = d.get('fallback_reason')
        if isinstance(reason, str) and reason.startswith(VantageNext.ETHERNET_REASON_MARK):
            d = dict(d, fallback_reason=VantageNext.ETHERNET_REASON)
        state = cls(None, 0)
        for key in vars(state):
            if key not in d:
                raise ValueError("no '%s'" % key)
            setattr(state, key, d[key])
        checks = (
            ('state', state.state in (cls.LEARNING, cls.STEERING, cls.FALLBACK)),
            ('jump', state.jump is None or number(state.jump)),
            ('jumps', rows(state.jumps, 2, nullable_last=True) and len(state.jumps) > 0),
            ('drift', state.drift is None or number(state.drift)),
            ('fitted_jump', state.fitted_jump is None or number(state.fitted_jump)),
            ('readings', rows(state.readings, 3, nullable_last=True)),
            ('moves', rows(state.moves, 2)),
            ('fallback_reason', state.fallback_reason is None or isinstance(state.fallback_reason, str)),
            ('counters', all(isinstance(n, int) and not isinstance(n, bool)
                             for n in (state.write_fails,))),
            ('pending_jump', state.pending_jump is None or (
                isinstance(state.pending_jump, list) and len(state.pending_jump) == 2
                and all(number(v) for v in state.pending_jump))),
            ('days', all(x is None or isinstance(x, str)
                         for x in (state.decision_day, state.reading_day))),
            ('coarse', isinstance(state.coarse, bool)),
            ('log', isinstance(state.log, list) and all(
                isinstance(r, list) and len(r) == 2 and number(r[0]) and isinstance(r[1], str)
                for r in state.log)),
        )
        for name, ok in checks:
            if not ok:
                raise ValueError("'%s' is not what it should be" % name)
        # And together: the clock keeping would raise on either of these.
        together = (
            ('drift', state.state != cls.STEERING or state.drift is not None),
            ('jumps', state.jump is None or all(j is not None for since, j in state.jumps)),
        )
        for name, ok in together:
            if not ok:
                raise ValueError("'%s' does not fit the rest of the state" % name)
        return state

    @classmethod
    def load(cls, path):
        """The state saved at path, or None if there is none to use."""
        try:
            with open(path, encoding='utf-8') as f:
                return cls.from_dict(json.load(f))
        except FileNotFoundError:
            return None
        except (OSError, ValueError, TypeError) as e:
            log.info("Clock state %s could not be used (%s): learning the console clock afresh.",
                     path, e)
            return None

    def save(self, path):
        """Replace the file at path atomically.  A failure is logged, never
        raised: the state only saves relearning."""
        tmp = path + '.tmp'
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            # One line, so the C encoder writes it: FALLBACK saves at every check.
            # Never NaN or Infinity: a ValueError here, logged, not a file
            # the loader must refuse.
            text = json.dumps(self.to_dict(), separators=(',', ':'), allow_nan=False)
            with open(tmp, 'w', encoding='utf-8') as f:
                f.write(text)
            os.replace(tmp, path)
        except (OSError, TypeError, ValueError) as e:
            log.warning("Could not save the clock state to %s: %s", path, e)

    def save_over(self, path):
        """Replace the file at path only if there is one, giving the new file
        the old one's owner and permissions.  For weectl device, which runs as
        whoever runs it -- sudo, with a package install whose weewxd runs as
        weewx -- so it never creates the file or its directory, which would
        leave weewxd one it may not replace.  Returns whether it wrote; a
        failure is logged, never raised, and leaves nothing behind."""
        try:
            old = os.stat(path)
        except OSError:
            return False
        tmp = path + '.weectl.tmp'
        try:
            # Never NaN or Infinity: a ValueError here, logged, not a file
            # the loader must refuse.
            text = json.dumps(self.to_dict(), separators=(',', ':'), allow_nan=False)
            with open(tmp, 'w', encoding='utf-8') as f:
                f.write(text)
            os.chmod(tmp, stat.S_IMODE(old.st_mode))
            new = os.stat(tmp)
            if (new.st_uid, new.st_gid) != (old.st_uid, old.st_gid):
                os.chown(tmp, old.st_uid, old.st_gid)
            os.replace(tmp, path)
            return True
        except (OSError, TypeError, ValueError) as e:
            log.warning("Could not save the clock state to %s: %s", path, e)
            try:
                os.unlink(tmp)
            except OSError:
                pass
            return False

    def jump_at(self, midnight):
        """The jump in force at a midnight: the last one held before it."""
        held = [j for since, j in self.jumps if since < midnight]
        return held[-1] if held else self.jumps[0][1]

    def trim(self, now, days):
        """Forget readings, moves and superseded jumps older than days."""
        cutoff = now - days * 86400
        self.readings = [r for r in self.readings if r[0] >= cutoff]
        self.moves = [m for m in self.moves if m[0] >= cutoff]
        older = [j for j in self.jumps if j[0] < cutoff]
        self.jumps = older[-1:] + [j for j in self.jumps if j[0] >= cutoff]


def day_bounds(t):
    """(start, end) of the local day t falls in, as timestamps.  The end is
    found from well inside the day, so a time-change day of 23 or 25 hours,
    or a zone whose change falls at midnight (the day then begins at 01:00),
    is measured from where the day really turns."""
    start = startOfDay(t)
    return start, startOfDay(start + 36 * 3600)


def secs_from_day_boundaries(t):
    """(seconds since the local day t is in began, seconds until it ends)."""
    start, end = day_bounds(t)
    return t - start, end - t


def day_length(t):
    """The length, in seconds, of the local day t falls in: 23 or 25 hours on
    the day of a time change, when the console drifts for an hour less or
    more before its midnight."""
    start, end = day_bounds(t)
    return end - start


def next_day_length(t):
    """The length, in seconds, of the local day after the one t falls in,
    found from well inside it (a day that begins at 01:00, where a zone
    changes its clocks at midnight, included)."""
    return day_length(day_bounds(t)[1] + 43200)


def clock_secs(t):
    """The time of day on the clock at t, in seconds: 23:35 is 84900 whatever
    the day's length.  Not the time since the day began -- on a 23-hour
    spring-forward day the two differ by an hour."""
    local = time.localtime(t)
    return local.tm_hour * 3600 + local.tm_min * 60 + local.tm_sec


def midnights_between(t0, t1):
    """The local midnights m with t0 < m <= t1, as timestamps.  A day of 23
    or 25 hours is found from well inside it."""
    out = []
    m = startOfDay(startOfDay(t0) + 36 * 3600)
    while m <= t1:
        out.append(m)
        m = startOfDay(m + 36 * 3600)
    return out


def nights_between(t0, t1):
    """How many local midnights fall in (t0, t1]: the days between their
    dates.  (midnights_between, without listing them: FALLBACK fits every
    check.)"""
    return (datetime.date.fromtimestamp(t1).toordinal()
            - datetime.date.fromtimestamp(t0).toordinal())


def known_moves(state, t0, t1):
    """What the console's clock was moved by, other than its drift, between
    t0 and t1: the jumps at the midnights between, and the sets made."""
    return (sum(state.jump_at(m) for m in midnights_between(t0, t1))
            + sum(step for t, step in state.moves if t0 < t <= t1))


# A coarse reading is somewhere in a whole second: its standard deviation.
COARSE_READING_SD = 0.29


def _reading_weight(gap):
    """How much a reading counts in the fit: a precise one is good to half
    its gap, a coarse one to a whole second."""
    sd = COARSE_READING_SD if gap is None else max(gap / 2.0, 0.005)
    return 1.0 / (sd * sd)


def _solve(matrix, vector):
    """Gaussian elimination for the few unknowns of fit_clock; None if they
    cannot be told apart."""
    n = len(vector)
    a = [list(row) + [v] for row, v in zip(matrix, vector)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(a[r][col]))
        if abs(a[pivot][col]) < 1e-9 * max(1.0, max(abs(a[r][col]) for r in range(n))):
            return None
        a[col], a[pivot] = a[pivot], a[col]
        for r in range(n):
            if r != col:
                f = a[r][col] / a[col][col]
                a[r] = [x - f * y for x, y in zip(a[r], a[col])]
    return [a[i][n] / a[i][i] for i in range(n)]


def fit_clock(state, learn_jump=False):
    """The console's drift, s a day, from its readings with the sets taken
    out, and the known jumps too -- or, with learn_jump, the jump as a third
    unknown (a console whose 0x2E does not hold one).  Weighted by how good
    each reading is.  Returns (drift, jump or None, residuals), or None until
    the readings span CLOCK_MIN_SPAN and a midnight.

    An undithered coarse reading is biased: the engine calls getTime at
    much the same point in the console's second every time (just after a
    LOOP packet), so such readings sit a constant amount high or low.
    Where coarse and precise readings are both present -- a serial console's
    entry poll, now and then -- the coarse ones get an offset of their own,
    so that bias can never leak into the slope.  A console read only to the
    whole second dithers every reading (_coarse_reading), so their fractions
    average out and the line's own offset is where the clock is."""
    model = _clock_model(state, state.readings, learn_jump)
    if model is None:
        return None
    p, row = model
    residuals = []
    for reading in state.readings:
        r, y = row(reading)
        residuals.append(y - sum(pi * ri for pi, ri in zip(p, r)))
    return p[1], (p[2] if learn_jump else None), residuals


def _clock_model(state, readings, learn_jump):
    """fit_clock's line through readings: (parameters, row), where row turns
    a reading into its (regressors, value); or None.  See fit_clock."""
    if len(readings) < (3 if learn_jump else 2):
        return None
    t0 = readings[0][0]
    if (readings[-1][0] - t0 < VantageNext.CLOCK_MIN_SPAN
            or not midnights_between(t0, readings[-1][0])):
        return None
    mixed = (any(g is None for t, e, g in readings)
             and any(g is not None for t, e, g in readings))
    landings = _coarse_landings(state, readings)

    def row(reading):
        t, e, g = reading
        x = (t - t0) / 86400.0
        if learn_jump:
            sets = sum(step for ts, step in state.moves if t0 < ts <= t)
            r, y = [1.0, x, float(nights_between(t0, t))], e - sets
        else:
            r, y = [1.0, x], e - known_moves(state, t0, t)
        if mixed:
            r.append(1.0 if g is None else 0.0)
        # A coarse set's landing is an unknown of its own (_coarse_landings).
        r.extend(1.0 if t >= first else 0.0 for first in landings)
        return r, y

    k = len(row(readings[0])[0])
    normal = [[0.0] * k for unused in range(k)]
    rhs = [0.0] * k
    for reading in readings:
        r, y = row(reading)
        w = _reading_weight(reading[2])
        for i in range(k):
            wr = w * r[i]
            rhs[i] += wr * y
            for j in range(k):
                normal[i][j] += wr * r[j]
    p = _solve(normal, rhs)
    if p is None:
        return None
    return p, row


def _coarse_landings(state, readings):
    """For a console read to the whole second (state.coarse): where each set
    since the first reading LANDED is not known closer than a second, so
    each gets an unknown offset in the fit, 1 for the readings after it.
    Returned as the time of the first reading after each such set; sets with
    no reading between them share one (identical columns would make the fit
    singular), and a set after the last reading has none yet (_set_unread).
    Empty for a serial console, whose sets are recorded as read back."""
    if not state.coarse or not readings:
        return []
    firsts = set()
    for ts, unused_step in state.moves:
        if readings[0][0] < ts:
            after = [t for t, unused_e, unused_g in readings if t > ts]
            if after:
                firsts.add(after[0])
    return sorted(firsts)


def readings_since_last_set(state):
    """For a console read to the whole second: how many readings have
    followed its last set, while that set's landing is still being learned;
    None when there is none to learn (no set, or one before every reading)."""
    if not state.coarse or not state.moves or not state.readings:
        return None
    last_set = state.moves[-1][0]
    if state.readings[0][0] >= last_set:
        return None
    return sum(r[0] > last_set for r in state.readings)


def landing_pending(state, t):
    """Whether a coarse set's landing is still being learned at t: a set
    since the last reading, or fewer than COARSE_LANDING_READINGS after the
    last one.  Until then the console holds cancel_jump (_hold_for_landing),
    and fitted_error gives no position to decide on."""
    if _set_unread(state, t):
        return True
    since = readings_since_last_set(state)
    return since is not None and since < VantageNext.COARSE_LANDING_READINGS


def midnight_drift(drift, day_secs=86400.0, next_secs=86400.0):
    """What a midnight's jump has to make up: the drift of the half day on
    either side of it.  day_secs is the length of the day the midnight ends,
    next_secs of the day it begins; on either side of a time change, one of
    them is 23 or 25 hours.  Each day is centered on its own length
    (ideal_clock_error), so an ordinary midnight between two 24-hour days
    makes up a day's drift exactly."""
    return drift * ((day_secs + next_secs) / 2.0) / 86400.0


def cancel_jump(drift, day_secs=86400.0, next_secs=86400.0):
    """The jump that only cancels the drift across the midnight that ends a
    day of day_secs and begins one of next_secs (midnight_drift): the jump
    for a clock at center."""
    return min(max(round_to_quarter(-midnight_drift(drift, day_secs, next_secs)),
                   JUMP_MIN), JUMP_MAX)


def _set_unread(state, t):
    """Whether a coarse set lies between the last reading and t: where it
    landed is not known yet, so nothing at t can be predicted."""
    last = state.readings[-1][0] if state.readings else None
    return state.coarse and last is not None and any(last < ts <= t for ts, unused in state.moves)


def prediction_error(state, reading, learn_jump=False):
    """How far a new reading lies from what the readings before it predict,
    or None while they do not yet make a line: the test for a moved clock.
    (Not the reading's residual in a fit that includes it: with a few days
    of readings a new one drags the line toward itself.)  None, too, for the
    first reading after a coarse set, whose landing it is."""
    if _set_unread(state, reading[0]):
        return None
    model = _clock_model(state, state.readings, learn_jump)
    if model is None:
        return None
    p, row = model
    r, y = row(reading)
    return y - sum(pi * ri for pi, ri in zip(p, r))


def fit_drift(state):
    """The steering fit: (drift, residuals), or None.  See fit_clock."""
    fit = fit_clock(state)
    return None if fit is None else (fit[0], fit[2])


def fitted_error(state, t):
    """The console's error at t by the line through its readings, with the
    known jumps and sets put back: where a whole-second reading at t would
    say the clock is, without its +-0.5 s.  None while there is no line, or
    while the last coarse set has fewer than COARSE_LANDING_READINGS readings
    after it: one or two place its landing only to a few tenths, which is no
    position to decide a jump on.  (The night of the set the jump written
    back holds the clock where the set put it, at center.)"""
    if landing_pending(state, t):
        return None
    model = _clock_model(state, state.readings, False)
    if model is None:
        return None
    p, row = model
    r, y = row([t, 0.0, None])
    # y is the reading less the known moves; for a reading of 0, -y is them.
    return sum(pi * ri for pi, ri in zip(p, r)) - y


def fit_doubt(drift, jump, residuals):
    """Why a fit cannot be one console's clock, or None if it can.  It must
    explain every reading it was made from to within CLOCK_MODEL_BREAK, and
    give a drift and a jump a console could have.  One that does not holds a
    move the driver does not know of: a power loss, or a set by hand, made
    while there was no line yet to test each new reading against (learning:
    see prediction_error).  The size of the move does not matter: twenty
    seconds or six months, it is not one console's clock."""
    worst = max((abs(r) for r in residuals), default=0.0)
    if worst > VantageNext.CLOCK_MODEL_BREAK:
        return 'one %+.2f s off the line through them' % max(residuals, key=abs)
    if abs(drift) > VantageNext.CLOCK_MAX_DRIFT_RATE:
        return 'a drift of %+.2f s a day' % drift
    if jump is not None and not JUMP_MIN <= jump <= JUMP_MAX:
        return 'a jump of %+.2f s' % jump
    return None


def choose_jump(off_center, drift, jump, day_secs=86400.0, next_secs=86400.0):
    """The jump to hold for the coming midnight.  Left alone while it keeps
    the clock within JUMP_BAND of center; otherwise the quarter-second
    within JUMP_MIN..JUMP_MAX that brings it nearest the center, however far
    off it is: the off-center distance comes from a precise reading, good to
    a few hundredths of a second, of where the clock is.  day_secs is the
    length of the day that midnight ends, next_secs of the day it begins:
    the jump makes up the drift of the half day on either side
    (midnight_drift), so a 23- or 25-hour day is centered on its own
    length, from the jump that begins it to the one that ends it."""
    lost = midnight_drift(drift, day_secs, next_secs)
    if abs(off_center + lost + jump) <= VantageNext.JUMP_BAND:
        return jump
    return min(max(round_to_quarter(-lost - off_center), JUMP_MIN), JUMP_MAX)


def choose_coarse_jump(off_center, drift, jump, day_secs=86400.0, next_secs=86400.0):
    """choose_jump for a console read only to the whole second, whose
    off-center distance comes from the fit (fitted_error), good to a tenth
    or two.  Left alone while the jump keeps the clock within COARSE_BAND of
    center.  Otherwise, within COARSE_FAR of center, the NEIGHBOR of the
    drift on the side that moves the clock toward center -- the nearest
    quarter-second above the jump that only cancels the drift for a clock
    behind center, the nearest below it for one ahead -- so the clock
    crosses the band in one write and sits a few nights on each side.  The
    quarter nearest center, as choose_jump writes, would carry it past
    center and out the far side of so wide a band, and need a second write
    to bring it back.  But a drift just short of a quarter makes that
    neighbor creep a few hundredths a night, and a clock well out of the
    band would crawl for weeks: a neighbor that leaves it beyond
    COARSE_REACH after COARSE_REACH_NIGHTS gives way to the next quarter
    out.  (Not a floor on the creep: a near-zero creep is the right jump to
    hold for a clock in the band.)  Beyond COARSE_FAR, choose_jump's: the
    quarter-second that brings it nearest the center, in one night.
    day_secs and next_secs as choose_jump's.  The COARSE_REACH projection
    takes this midnight's drift for every night, so beside a time change
    it is out by a half hour's drift on a night or two: well inside a fit's
    tenth or two."""
    lost = midnight_drift(drift, day_secs, next_secs)
    if abs(off_center + lost + jump) <= VantageNext.COARSE_BAND:
        return jump
    if abs(off_center) > VantageNext.COARSE_FAR:
        new = round_to_quarter(-lost - off_center)
    else:
        toward = 1.0 if off_center < 0 else -1.0     # the creep's sign that brings it in
        if toward > 0:
            new = math.floor(-lost * 4.0) / 4.0 + 0.25
        else:
            new = math.ceil(-lost * 4.0) / 4.0 - 0.25
        while True:
            later = off_center + VantageNext.COARSE_REACH_NIGHTS * (lost + new)
            if abs(later) <= VantageNext.COARSE_REACH or toward * later > 0:
                break
            new += 0.25 * toward
    return min(max(new, JUMP_MIN), JUMP_MAX)


# ===============================================================================
#                           class VantageNext
# ===============================================================================

class VantageNext(weewx.drivers.AbstractDevice):
    """Class that represents a connection to a Davis Vantage console.

    The connection to the console will be open after initialization"""

    # Various codes used internally by the VP2:
    barometer_unit_dict   = {0:'inHg', 1:'mmHg', 2:'hPa', 3:'mbar'}
    temperature_unit_dict = {0:'degree_F', 1:'degree_10F', 2:'degree_C', 3:'degree_10C'}
    altitude_unit_dict    = {0:'foot', 1:'meter'}
    rain_unit_dict        = {0:'inch', 1:'mm'}
    wind_unit_dict        = {0:'mile_per_hour', 1:'meter_per_second', 2:'km_per_hour', 3:'knot'}
    wind_cup_dict         = {1:'small', 2:'large', 3:'other'}
    rain_bucket_dict      = {0:'0.01 inches', 1:'0.2 mm', 2:'0.1 mm'}
    transmitter_type_dict = {0:'iss', 1:'temp', 2:'hum', 3:'temp_hum', 4:'wind',
                             5:'rain', 6:'leaf', 7:'soil', 8:'leaf_soil',
                             9:'sensorlink', 10:'none'}
    repeater_dict         = {0:'none', 8:'A', 9:'B', 10:'C', 11:'D',
                             12:'E', 13:'F', 14:'G', 15:'H'}
    listen_dict           = {0:'inactive',  1:'active'}

    # The last window inTimeChangeWindow logged, so a window is announced once
    # rather than once per call (it is called for every archive record).
    _logged_window = None

    def __init__(self, **vp_dict):
        """Initialize an object of type VantageNext.

        Args:

            connection_type: The type of connection (serial|ethernet|advantage)
            [Required]

            port: The serial port of the VP. [Required if serial/USB
            communication]

            host: The Vantage network host [Required if ethernet or advantage]

            baudrate: Baudrate of the port. [Optional. Default 19200]

            tcp_port: TCP port to connect to [Optional. Default 22222]

            tcp_send_delay: Block after sending data to WeatherLinkIP to allow it
            to process the command [Optional. Default is 0.5.  Not used with
            an advantage console]

            timeout: How long to wait before giving up on a response from the
            serial port. [Optional. Default is 5.0, and a smaller value is
            raised to 5.0]

            wait_before_retry: How long to wait before retrying. [Optional.
            Default is 1.2 seconds]

            command_delay: How long to wait after sending a command before looking
            for acknowledgement. [Optional. Default is 0.5 seconds]

            max_tries: How many times to try again before giving up. [Optional.
            Default is 4]

            clock_drift_secs, day_start_jump, clock_recenter_threshold:
            OBSOLETE and ignored (a warning is logged if present).  Since 3.0
            the driver learns the console's drift, reads its midnight jump from
            the console, and keeps the clock centered by rewriting that jump.

            set_time_padding, time_set_goal: OBSOLETE and ignored (a warning is
            logged if present).  The console keeps its own sub-second tick
            across a clock set, so neither could do what it was for.

            dst_periods: OBSOLETE and ignored (a warning is logged if present).
            DST time change windows are derived automatically from the operating
            system's timezone database; setTime is skipped from 5 minutes before
            a time change until 5 minutes after the shifted clock catches up.

            iss_id: The station number of the ISS [Optional. If omitted, it
            is read from the console's transmitter table at startup.]

            model_type: Vantage Pro model type. 1=Vantage Pro; 2=Vantage Pro2
            [Optional. Default is 2]

            loop_request: Requested packet type. 1=LOOP; 2=LOOP2; 3=both.

            second_host, second_tcp_port: A second advantage console, read
            while the first does not answer.  [Optional.  Default is none, and
            port 22222.  weewxd only, type = advantage only]

            second_inside: Whether to use the second console's own inside
            temperature and humidity and its UPS's values.  [Optional.
            Default is False]
        """

        log.info('Driver version is %s', DRIVER_VERSION)

        self.hardware_type = None

        if 'dst_periods' in vp_dict:
            log.warning('The [[dst_periods]] section in weewx.conf is obsolete and IGNORED: '
                        'DST time change windows are derived from the OS timezone database. '
                        'Please delete the section.')
        for obsolete in ('set_time_padding', 'time_set_goal'):
            if obsolete in vp_dict:
                log.warning('The %s option in weewx.conf is obsolete and IGNORED: the console '
                            'keeps its own sub-second tick across a clock set, so the clock is '
                            'now kept by its midnight jump.  Please delete the option.', obsolete)
        for obsolete in ('clock_drift_secs', 'day_start_jump', 'clock_recenter_threshold'):
            if obsolete in vp_dict:
                log.warning('The %s option in weewx.conf is obsolete and IGNORED: the driver '
                            "learns the console's drift, reads its midnight jump from the "
                            'console, and keeps the clock centered by rewriting the jump.  '
                            'Please delete the option.', obsolete)

        # Get an appropriate port, depending on the connection type (this logs
        # the port's options):
        self.port = VantageNext._port_factory(
            vp_dict if self.reads_second_console
            else {k: v for k, v in vp_dict.items() if k not in SECOND_OPTIONS})
        # Over ethernet (a WeatherLinkIP) every clock reading is to the whole
        # second, and the clock is steered from their fit: see _clock_state.
        self._ethernet = VantageNext._connection_type(vp_dict) == 'ethernet'

        # These come from the configuration dictionary:
        self.max_tries = to_int(vp_dict.get('max_tries', 4))
        self.iss_id = to_int(vp_dict.get('iss_id'))
        self.model_type = to_int(vp_dict.get('model_type', 2))

        VantageNext._log_option(vp_dict, 'max_tries', self.max_tries)
        # iss_id is None when not configured: _setup reads it from the console.
        VantageNext._log_option(vp_dict, 'iss_id',
                                'read from the console' if self.iss_id is None else self.iss_id)
        VantageNext._log_option(vp_dict, 'model_type', self.model_type)

        if self.model_type not in (1, 2):
            raise weewx.UnsupportedFeature("Unknown model_type (%s)" % self.model_type)
        self.loop_request = to_int(vp_dict.get('loop_request', 1))
        VantageNext._log_option(vp_dict, 'loop_request', self.loop_request)
        if self.loop_request not in (1, 2, 3):
            # Refused here rather than asked of the console, which would
            # refuse every batch for as long as WeeWX runs.
            raise weewx.UnsupportedFeature("loop_request must be 1, 2 or 3 (weewx.conf says %s)"
                                           % self.loop_request)
        # FALLBACK's parameters until the first clock check reads the console.
        self.clock_drift_secs = 0.0
        self.day_start_jump = 0.0
        self.clock_recenter_threshold = VantageNext.CLOCK_FALLBACK_THRESHOLD
        self.time_change_windows = self.protocol.time_change_windows()
        self.save_day_rain = None
        self.max_dst_jump = 7200

        # Open it up:
        self.port.openPort()
        # GETTIME's time on the wire, at the rate the port was opened with.
        self._gettime_wire_secs = VantageNext.GETTIME_BYTES * 10.0 / self.port.baudrate

        # Read the EEPROM and fill in properties in this instance
        self._setup()
        log.info("Hardware name: %s", self.hardware_name)

        self.pkt_count = 0
        self.on_bad_read = False

        # See "Keeping the console clock": no unforced clock set just yet.
        self._next_unforced_set_ts = self._now() + VantageNext.CLOCK_STARTUP_HOLDOFF

    @staticmethod
    def compose_time_change_windows(dst_periods):
        """Build time change windows from a dst_periods-style table.  No longer
        wired to weewx.conf ([[dst_periods]] is obsolete and ignored); retained
        as the reference that derive_time_change_windows is validated against
        (the pytest suite asserts the derivation matches this for a known
        table)."""
        fmt = '%Y-%m-%d %H:%M:%S'
        time_change_windows = {}
        for key in dst_periods:
            transitions = dst_periods[key]
            if len(transitions) != 2:
                log.info('dst period malformed (will be ignored): %s: %s' % (key, dst_periods[key]))
            else:
                try:
                    # Add spring forward window
                    spring_fwd = datetime.datetime.strptime(transitions[0], fmt)
                    # Add fall back window
                    fall_back  = datetime.datetime.strptime(transitions[1], fmt)
                except (ValueError, TypeError):
                    log.info('dst period malformed (will be ignored): %s' % dst_periods[key])
                    continue
                # Windows from [[dst_periods]] config assume a 1-hour shift
                # (the config format carries no shift information); automatic
                # windows carry the zone's actual shift.
                spring_fwd_tuple = (
                    spring_fwd - datetime.timedelta(0,  300),
                    spring_fwd + datetime.timedelta(0, 3900),
                    3600)
                fall_back_tuple = (
                        fall_back - datetime.timedelta(0, 3900),
                        fall_back + datetime.timedelta(0,  300),
                        3600)
                time_change_windows[key] = [spring_fwd_tuple, fall_back_tuple]
        return time_change_windows

    @staticmethod
    def _local_utc_offset_secs(ts):
        """Return the local UTC offset, in seconds, at epoch time ts."""
        offset = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).astimezone().utcoffset()
        if offset is None:
            return 0.0
        return offset.total_seconds()

    @staticmethod
    def derive_time_change_windows(start_ts, end_ts):
        """Derive time change windows from the operating system's timezone
        database: scan [start_ts, end_ts) for UTC-offset changes at day
        granularity, bisect each to the exact second, and build the same
        windows compose_time_change_windows builds from [[dst_periods]]:
        transition wall time (in the PRE-change clock, e.g. 02:00:00 for the
        US changes) minus 5 minutes, to transition wall time plus the shift
        plus 5 minutes.  The width adapts to the zone's actual shift (e.g.
        30 minutes on Lord Howe Island); a zone without DST yields no
        windows."""
        windows = {}
        t = int(start_ts)
        end_ts = int(end_ts)
        prev_offset = VantageNext._local_utc_offset_secs(t)
        while t < end_ts:
            t_next = min(t + 86400, end_ts)
            offset = VantageNext._local_utc_offset_secs(t_next)
            if offset != prev_offset:
                # Bisect (t, t_next] for the first second of the new offset.
                lo, hi = t, t_next
                while hi - lo > 1:
                    mid = (lo + hi) // 2
                    if VantageNext._local_utc_offset_secs(mid) == prev_offset:
                        lo = mid
                    else:
                        hi = mid
                shift = int(VantageNext._local_utc_offset_secs(hi) - prev_offset)
                # The transition instant expressed in the pre-change wall
                # clock, matching the dst_periods convention.
                wall = datetime.datetime.fromtimestamp(hi - 1) + datetime.timedelta(seconds=1)
                window = (wall - datetime.timedelta(seconds=300 - min(shift, 0)),
                          wall + datetime.timedelta(seconds=300 + max(shift, 0)),
                          abs(shift))
                windows.setdefault(str(wall.year), []).append(window)
            prev_offset = offset
            t = t_next
        return windows

    # The port the protocol was chosen for, and the protocol: see protocol.
    _protocol = None

    @property
    def protocol(self):
        """How this console's kind does each thing the two kinds do
        differently: a DavisProtocol or an AdvantageProtocol (see "An
        advantage console").  It is chosen here, from the port, and nowhere
        else: the rest of the driver asks it and tests nothing.  Made the
        first time it is asked for, and kept for as long as the port is the
        same object (a reopen keeps the port, so in weewxd that is the life
        of the driver)."""
        port = self.port
        if self._protocol is None or self._protocol[0] is not port:
            kind = AdvantageProtocol if port.stamped else DavisProtocol
            self._protocol = (port, kind(self))
        return self._protocol[1]

    # Whether a second console named in weewx.conf may be read (see "A second
    # console").  Only weewxd's driver does: weectl device writes settings, and
    # must never reach another console than the one it was pointed at.
    reads_second_console = False

    def openPort(self):
        """Open up the connection to the console"""
        self.port.openPort()

    def closePort(self):
        """Close the connection to the console. """
        self.port.closePort()

    # LOOP batches that may fail in a row before the port is closed and
    # opened again; the seconds between attempts to open a port that will not
    # open; and the seconds between the lines that say it is still failing.
    # A failed attempt costs little (in a network outage on 2026-11-13, a
    # millisecond while names would not resolve, 3 s while the WeatherLinkIP
    # did not answer), and that outage left the WeatherLinkIP reachable 53 s
    # before a 60 s wait let the driver try it again.
    LOOP_BATCH_TRIES = 5
    REOPEN_WAIT = 5
    REOPEN_LOG_EVERY = 60
    # When the last reopen succeeded, on the monotonic clock; None, never.
    _last_reopen_at = None

    def genLoopPackets(self):
        """Generator function that returns loop packets"""

        while True:
            # Get LOOP packets in big batches This is necessary because there is
            # an undocumented limit to how many LOOP records you can request
            # on the VP (somewhere around 220).
            for i in range(self.LOOP_BATCH_TRIES):
                try:
                    for _loop_packet in self.protocol.loop_batch(200):
                        yield _loop_packet
                    break
                except weewx.WeeWxIOError as e:
                    log.info('genLoopPackets: Error: %s. (try %d)' % (e, i + 1))
            else:
                self.port.batches_failed()
                self._reopen_port()

    def _reopen_port(self):
        """Close the port and open it again, after LOOP_BATCH_TRIES batches in
        a row have failed.  Retrying on the open port never recovers one that
        has gone dead: a WeatherLinkIP connection the logger has dropped (it
        serves one client, and drops the one it has for a new one), or a USB
        adapter that has come back as a new device behind the same name.  The
        driver does not give up on LOOP data, so a port that will not open is
        tried again every REOPEN_WAIT seconds until it does.  The first failure
        is logged, then the first one REOPEN_LOG_EVERY seconds or more after
        the last line; a new error waits for that line too, so errors that
        alternate cannot fill the log.  Success says how many tries and how
        long the port took to open, from before the close; the failed batches
        before it are not counted.  Closing and opening raise OSError as well
        as WeeWxIOError (a socket's shutdown after the peer has reset it,
        pyserial's SerialException); weewxd's Terminate is neither, and passes
        through.

        No reopen begins sooner than REOPEN_WAIT after the last one
        succeeded.  That is the one pause the cycle is sure of: when each
        batch fails at once (a console that answers the wake-up and does not
        acknowledge the LOOP request, a frame that fails its CRC every time)
        and the port opens at its first try, nothing else in it waits, and
        it would turn, and log, as fast as the link answers.  The first
        reopen after healthy running is never delayed."""
        if self._last_reopen_at is not None:
            wait = self.REOPEN_WAIT - (_monotonic() - self._last_reopen_at)
            if wait > 0:
                time.sleep(wait)
        log.error("%d LOOP batches in a row failed; closing the port and opening it again.",
                  self.LOOP_BATCH_TRIES)
        start = _monotonic()
        try:
            self.port.closePort()
        except (weewx.WeeWxIOError, OSError):
            pass
        tries = 0
        last_logged = None
        while True:
            tries += 1
            try:
                self.port.openPort(reopening=True)
            except (weewx.WeeWxIOError, OSError) as e:
                now = _monotonic()
                if last_logged is None or now - last_logged >= self.REOPEN_LOG_EVERY:
                    log.error("Could not open the port again: %s.  Trying again in %d seconds.",
                              e, self.REOPEN_WAIT)
                    last_logged = now
                time.sleep(self.REOPEN_WAIT)
            else:
                if tries == 1:
                    log.info("The port is open again.")
                else:
                    log.info("The port is open again.  It took %d tries over %.0f seconds.",
                             tries, _monotonic() - start)
                self._last_reopen_at = _monotonic()
                return

    def genDavisLoopPackets(self, N=1):
        """Generator function to return N loop packets from a Vantage console

        Args:
            N(int): The number of packets to generate. Default is 1.

        Yields:
             dict: up to N loop packets (could be less in the event of a
                read or CRC error).
        """

        log.debug("Requesting %d LOOP packets.", N)

        self.port.wakeup_console(self.max_tries)

        if self.loop_request == 1:
            # If asking for old-fashioned LOOP1 data, send the older command in case the
            # station does not support the LPS command:
            self.port.send_data(b"LOOP %d\n" % N)
        else:
            # Request N packets of type "loop_request":
            self.port.send_data(b"LPS %d %d\n" % (self.loop_request, N))
        for loop in range(N):
            for count in range(self.max_tries):
                try:
                    # A batch's first packet answers the command: no gap is
                    # measured to it, nor from it (see _get_packet).
                    loop_packet = self._get_packet(first=(loop == 0))
                    log.debug('%s: Loop packet success!' % weeutil.weeutil.timestamp_to_string(loop_packet['dateTime']))
                except ShortReadIOError as e:
                    log.info('get_packet: %s. (%d)' % (e, self.pkt_count))
                    # If already on a bad read, log that fact.
                    if self.on_bad_read:
                        log.info('genDavisLoopPackets: repeated bad read.')
                    self.on_bad_read = True
                    return
                except weewx.WeeWxIOError as e:
                    log.error("LOOP try #%d; error: %s", count + 1, e)
                    time.sleep(self.port.wait_before_retry)
                else:
                    self.on_bad_read = False
                    self.pkt_count += 1
                    yield loop_packet
                    break
            else:
                log.error("LOOP max tries (%d) exceeded.", self.max_tries)
                raise weewx.RetriesExceeded("Max tries exceeded while getting LOOP data.")

    def _get_packet(self, first=False):
        """Get a single LOOP packet

        Args:
            first(bool): True for the batch's first packet, the console's
                answer to the LOOP command rather than a step of its cadence.

        Returns:
            dict: A single LOOP packet
        """
        # Fetch a packet...  (A read that fails, here or in the checks below,
        # leaves no arrival behind it: see _last_packet_at.)
        previous, self._last_packet_at = self._last_packet_at, None
        try:
            queued = self.port.queued_bytes()
        except (weewx.WeeWxIOError, OSError):
            queued = None
        started = self._now()
        _buffer = self.port.read(99)
        arrived = self._now()
        waited = arrived - started
        # ... see if it passes the CRC test ...
        crc = crc16(_buffer)
        if crc:
            if weewx.debug > 1:
                log.error("LOOP buffer failed CRC check. Calculated CRC=%d", crc)
                log.error("Buffer: %s", _buffer)
            raise weewx.CRCError("LOOP buffer failed CRC check")
        # ... decode it ...
        loop_packet = self._unpackLoopPacket(_buffer[:95])
        # ... note when it arrived, if that is known: only if nothing was
        # waiting in the port when the read began, so the read returned the
        # moment the packet's last byte came in.  Any part of it already
        # there (WeeWX fell behind), and it arrived earlier, by however much,
        # whatever the read took.  The gap since the packet before is then
        # the console's own cadence, whatever WeeWX did between them.
        gap = None
        if queued == 0 and not first:
            self._last_packet_at = arrived
            if previous is not None:
                gap = arrived - previous
        # ... and if it was the console's first after its midnight, say how
        # long the console was silent, and how long the read waited of it:
        # the gap is what the read timeout must cover (a host that spends
        # nothing between packets waits all of it), from every console, every
        # night.  The read's own wait is the gap less WeeWX's time on the
        # packet before.
        if gap is not None and gap > VantageNext.MIDNIGHT_GAP_REPORT:
            boundary = self._midnight_boundary(arrived)
            if boundary is not None and boundary != self._gap_logged_at:
                self._gap_logged_at = boundary
                log.info("LOOP gap %.2f s across the console's midnight (the read waited %.2f s "
                         "of its %.1f s timeout).", gap, waited, self.port.timeout)
        # ... then return it
        return loop_packet

    @staticmethod
    def _midnight_boundary(now):
        """The day boundary within MIDNIGHT_GAP_WINDOW of now, or None."""
        since_start, until_end = secs_from_day_boundaries(now)
        before, after = VantageNext.MIDNIGHT_GAP_WINDOW
        if since_start < after:
            return now - since_start
        if until_end < before:
            return now + until_end
        return None

    def genArchiveRecords(self, since_ts, progress_fn=None):
        """A generator function to return archive packets from a Davis Vantage station.

        Args:
            since_ts(float|None): A timestamp. All data since (but not including) this time
                will be returned. Pass in None for all data
            progress_fn: An advantage console only (its dump): called, with
                no argument, before each request, a retry's among them.

        Yields:
            dict: a sequence of dictionaries containing the data
        """

        protocol = self.protocol
        count = 0
        while count < self.max_tries:
            try:
                for _record in protocol.archive_records(since_ts, progress_fn):
                    # Successfully retrieved record. Set count back to zero.
                    count = 0
                    since_ts = _record['dateTime']
                    yield _record
                # The generator loop exited. We're done.
                return
            except weewx.WeeWxIOError as e:
                # Problem. Increment retry count
                count += 1
                # The line names the command, which is the protocol's.
                protocol.log_download_try(count, e)

        protocol.log_download_gave_up()
        raise weewx.RetriesExceeded("Max tries exceeded while getting archive data.")

    def genDavisArchiveRecords(self, since_ts):
        """A generator function to return archive records from a Davis Vantage station.

        This version does not catch any exceptions."""

        if since_ts:
            since_tt = time.localtime(since_ts)
            # NB: note that some of the Davis documentation gives the year offset as 1900.
            # From experimentation, 2000 seems to be right, at least for the newer models:
            _vantageDateStamp = since_tt[2] + (since_tt[1] << 5) + ((since_tt[0] - 2000) << 9)
            _vantageTimeStamp = since_tt[3] * 100 + since_tt[4]
            log.debug('Getting archive packets since %s',
                      weeutil.weeutil.timestamp_to_string(since_ts))
        else:
            _vantageDateStamp = _vantageTimeStamp = 0
            log.debug('Getting all archive packets')

        # Pack the date and time into a string, little-endian order
        _datestr = struct.pack("<HH", _vantageDateStamp, _vantageTimeStamp)

        # Save the last good time:
        _last_good_ts = since_ts if since_ts else 0
        _first_ts = None

        # Get the starting page and index. First, wake up the console...
        self.port.wakeup_console(self.max_tries)
        # The host's time when the console is asked: the records it promises are those it holds
        # now, so the present they reach is measured from here, not from the end of the download.
        _asked_ts = self._now()
        # ... request a dump...
        self.port.send_data(b'DMPAFT\n')
        # ... from the designated date (allow only one try because that's all the console allows):
        self.port.send_data_with_crc16(_datestr, max_tries=1)

        # Get the response with how many pages and starting index and decode it.
        # Again, allow only one try:
        _buffer = self.port.get_data_with_crc16(6, max_tries=1)

        _npages, _start_index = struct.unpack("<HH", _buffer[:4])
        log.debug("Retrieving %d page(s); starting index= %d", _npages, _start_index)

        # The console has just said how many records it is about to send. Count them as
        # they arrive, so we can tell a normal end of data from a logger whose memory
        # has gone bad. See the check further down.
        _expected = _npages * 5 - _start_index
        _returned = 0

        # Cycle through the pages...
        for ipage in range(_npages):
            # ... get a page of archive data
            _page = self.port.get_data_with_crc16(267, prompt=_ack, max_tries=1)
            # Now extract each record from the page
            for _index in range(_start_index, 5):
                # Get the record string buffer for this index:
                _record_string = _page[1 + 52 * _index:53 + 52 * _index]
                # If the console has been recently initialized, there will
                # be unused records, which are filled with 0xff. Detect this
                # by looking at the first 4 bytes (the date and time):
                if _record_string[0:4] == 4 * b'\xff' or _record_string[0:4] == 4 * b'\x00':
                    # This record has never been used. We're done.
                    log.debug("Empty record page %d; index %d", ipage, _index)
                    return

                # Unpack the archive packet from the string buffer:
                _record = self._unpackArchivePacket(_record_string)

                # Check to see if the time stamps are declining, which would
                # signal that we are done.
                if _record['dateTime'] is None \
                        or _record['dateTime'] <= _last_good_ts - self.max_dst_jump:
                    # The time stamp is declining. Normally this is how we know we have
                    # reached the end: the logger memory wraps around, so the record we
                    # are looking at is an old one.
                    log.debug("DMPAFT complete: page timestamp %s less than final timestamp %s",
                              weeutil.weeutil.timestamp_to_string(_record['dateTime']),
                              weeutil.weeutil.timestamp_to_string(_last_good_ts))
                    # But if that happens while more than a page of the promised records
                    # is still outstanding, the console was describing data it does not
                    # actually hold. Up to a page can be left over legitimately, because
                    # the wrap-around lands somewhere inside the final page.  And only if
                    # records are missing at either end: a sound console promises a page
                    # more than it holds once in a while (513 pages, at the 09:20 download of
                    # 2026-12-20 on an Envoy, its newest record sent before the old one), and
                    # a download that runs from the time asked for to the present lost
                    # nothing.  Two archive intervals: whenever a sound console is asked, its
                    # newest record is at most one old, and the record after the time asked
                    # for at most one later; the second allows for the console's clock and
                    # its delay in writing a record.
                    _bar = 2 * self.archive_interval_
                    if _expected - _returned > 5 \
                            and (_last_good_ts < _asked_ts - _bar
                                 or (since_ts and _first_ts is not None
                                     and _first_ts > since_ts + _bar)):
                        log.error("Logger promised %d archive records, but returned %d "
                                  "before its timestamps went backwards.",
                                  _expected, _returned)
                        # A console with sound memory does the same when it offers a
                        # record that old: its clock was moved back, or it holds
                        # records from before it was connected here.
                        log.error("This is what corrupt logger memory looks like; a console "
                                  "whose clock was moved back, or one that replaced another, "
                                  "can look the same.  For how to fix it, see %s",
                                  CORRUPT_MEMORY_URL)
                    log.debug("Catch up complete.")
                    return
                # Set the last time to the current time, and yield the packet
                _last_good_ts = _record['dateTime']
                if _first_ts is None:
                    _first_ts = _last_good_ts
                _returned += 1
                yield _record

            # The starting index for pages other than the first is always zero
            _start_index = 0

    @staticmethod
    def _add_derived(_record):
        """Because the dump command does not go through the normal weewx
        engine pipeline, we have to add these important software derived
        variables here."""
        import weewx.wxformulas
        try:
            T = _record['outTemp']
            R = _record['outHumidity']
            W = _record['windSpeed']

            _record['dewpoint'] = weewx.wxformulas.dewpointF(T, R)
            _record['heatindex'] = weewx.wxformulas.heatindexF(T, R)
            _record['windchill'] = weewx.wxformulas.windchillF(T, W)
        except KeyError:
            pass

    def genArchiveDump(self, progress_fn=None):
        """Every archive record the console holds, as this console's kind
        dumps them (see protocol).  The arguments and what is yielded are
        genDavisArchiveDump's."""
        return self.protocol.archive_dump(progress_fn)

    def genDavisArchiveDump(self, progress_fn=None):
        """
        A generator function to return all archive packets in the memory of a Davis Vantage station.

        Args:
            progress_fn: A function that will be called before every page request. It should have
            a single argument: the page number. If set to None, no progress will be reported.

        Yields: a sequence of dictionaries containing the data

        """
        # Wake up the console...
        self.port.wakeup_console(self.max_tries)
        # ... request a dump...
        self.port.send_data(b'DMP\n')

        log.debug("Dumping all records.")

        # Cycle through the pages...
        for ipage in range(512):
            # If requested, provide users with some feedback:
            if progress_fn:
                progress_fn(ipage)
            # ... get a page of archive data
            _page = self.port.get_data_with_crc16(267, prompt=_ack, max_tries=self.max_tries)
            # Now extract each record from the page
            for _index in range(5):
                # Get the record string buffer for this index:
                _record_string = _page[1 + 52 * _index:53 + 52 * _index]
                # If the console has been recently initialized, there will
                # be unused records, which are filled with 0xff. Detect this
                # by looking at the first 4 bytes (the date and time):
                if _record_string[0:4] == 4 * b'\xff' or _record_string[0:4] == 4 * b'\x00':
                    # This record has never been used. Skip it
                    log.debug("Empty record page %d; index %d", ipage, _index)
                    continue
                # Unpack the raw archive packet:
                _record = self._unpackArchivePacket(_record_string)

                VantageNext._add_derived(_record)

                yield _record

    def genLoggerSummary(self):
        """A generator function to return a summary of each page in the logger.

        yields: A 8-way tuple containing (page, index, year, month, day, hour, minute, timestamp)
        """

        # Wake up the console...
        self.port.wakeup_console(self.max_tries)
        # ... request a dump...
        self.port.send_data(b'DMP\n')

        log.debug("Starting logger summary.")

        # Cycle through the pages...
        for _ipage in range(512):
            # ... get a page of archive data
            _page = self.port.get_data_with_crc16(267, prompt=_ack, max_tries=self.max_tries)
            # Now extract each record from the page
            for _index in range(5):
                # Get the record string buffer for this index:
                _record_string = _page[1 + 52 * _index:53 + 52 * _index]
                # If the console has been recently initialized, there will
                # be unused records, which are filled with 0xff. Detect this
                # by looking at the first 4 bytes (the date and time):
                if _record_string[0:4] == 4 * b'\xff' or _record_string[0:4] == 4 * b'\x00':
                    # This record has never been used.
                    y = mo = d = h = mn = time_ts = None
                else:
                    # Extract the date and time from the raw buffer:
                    datestamp, timestamp = struct.unpack("<HH", _record_string[0:4])
                    time_ts = _archive_datetime(datestamp, timestamp)
                    y = (0xfe00 & datestamp) >> 9  # year
                    mo = (0x01e0 & datestamp) >> 5  # month
                    d = (0x001f & datestamp)  # day
                    h = timestamp // 100  # hour
                    mn = timestamp % 100  # minute
                yield (_ipage, _index, y, mo, d, h, mn, time_ts)
        log.debug("VantageNext: Finished logger summary.")

    # ===========================================================================
    # Keeping the console clock
    #
    # What the console does, measured on seven Envoys and a VP2 console
    # (2026-09 and 2026-10):
    #
    #   1. It loses time at a steady rate all day: its DRIFT, in seconds per
    #      day, negative for a clock that loses.  The rate does not vary with
    #      the hour.
    #   2. Just after local midnight it corrects itself by its JUMP, the value
    #      in EEPROM 0x2E (see jump_decode): from about 00:00:02 the clock
    #      runs 0.25 s a second fast (or slow, for a negative jump) until the
    #      jump is made.  The driver may rewrite the value at any time; the
    #      console uses it at its next midnight, with no NEWSETUP, and the
    #      write costs no ISS reception.
    #   3. SETTIME replaces the hour, minute and second and nothing finer: the
    #      console keeps its own sub-second tick, so a set moves the clock by
    #      a WHOLE number of seconds.  And it costs the console about a minute
    #      of ISS reception, every time, however small the move.
    #   4. GETTIME answers in whole seconds, truncated.  Polling it until the
    #      second changes gives the error to half the gap between the two
    #      readings either side of the change (_measure_clock_error): a
    #      PRECISE reading, a hundredth of a second or so on a serial line.  A connection too slow
    #      for that (a WeatherLinkIP) only ever gets a COARSE one, +-0.5 s.
    #      A reading is stamped with the host's time when the command's last
    #      byte reached the console (3.2): the send, plus GETTIME's eight
    #      bytes at the port's baud rate (4 ms at 19200).  That is when the
    #      console reads its clock; what becomes of the answer afterwards
    #      does not matter.  On a serial line the answer is back 5 ms later,
    #      so send, midpoint and arrival all agree to a few ms; through a
    #      WeatherLinkIP it lands about three quarters of a second later
    #      whatever tcp_send_delay is (measured 2026-10-10 at 0.5 and 0.05),
    #      and stamped on arrival every reading read such a console about
    #      three quarters of a second slow.  That the WeatherLinkIP holds the
    #      ANSWER and not the
    #      command was measured too (2026-10-10): the console emits GETTIME's
    #      ACK at once and its eight data bytes 5 ms later, and through the
    #      logger all nine arrived in one piece, 0.74-0.82 s after the send,
    #      as did the answers to two commands sent 0.15 s apart.
    #
    # 1 and 2 make the error a sawtooth: it falls by |drift| over the day and
    # rises by the jump at midnight.  The driver keeps it CENTERED on zero,
    # +|drift|/2 just after the jump sliding to -|drift|/2 just before the
    # next (ideal_clock_error).  A time change day of 23 or 25 hours is
    # centered on its own length, half of ITS drift either side of zero
    # (3.4): measured on a 24-hour line, its sawtooth would lean by
    # drift/48, toward the drift's side on a 25-hour day.  How far the clock
    # stands from that line is its OFF-CENTER distance, which holds all day
    # and changes at midnight by the CREEP: the jump plus the drift of the
    # half day on either side (midnight_drift) -- drift + jump on an
    # ordinary night.
    #
    # It steers by the jump, never by SETTIME (3).  Once a day, in the
    # evening -- on the first precise reading after the decision slot opens
    # (_decision_opens) -- it chooses the jump for the coming midnight, a few
    # hours off (choose_jump): the one it holds, while that keeps the clock
    # within JUMP_BAND of center; otherwise the quarter-second that brings it
    # back, for the half day on either side of that midnight: the day it
    # ends and the day it begins, either of which may be a time change day
    # of 23 or 25 hours.  So the jump that begins a time change day centers
    # it, and the one that ends it brings the next day in.  The off-center
    # distance moves only at midnight, so
    # the evening's reading says what the morning's did, and everything
    # learned since -- a relearn, a set, a sharper drift -- goes into that
    # night's jump.  The band is narrow, so the
    # jump settles on the two quarter-seconds either side of the drift, held
    # a night or a few at a time: a write about every other night at most,
    # on average.  The drift is learned (1): the slope of the console's precise
    # readings over CLOCK_LEARN_DAYS, with the jumps and sets it knows of
    # taken out (fit_drift).  The console makes
    # the jump it holds -- every console measured, every midnight -- so a
    # precise reading further than CLOCK_MODEL_BREAK from what the readings
    # before it predict (prediction_error) means something it does not know
    # of moved the clock -- a power loss, someone setting it, another console
    # -- and the learning starts again from that reading.  It is asked of the
    # readings BEFORE the new one: a new reading in a fit of a few days drags
    # the line toward itself, and a move of two seconds can leave a residual
    # well under one.  While learning there is no line to test against yet,
    # so each fit is asked the same of itself: one that misses any of its
    # own readings by more than CLOCK_MODEL_BREAK, or gives a drift beyond
    # CLOCK_MAX_DRIFT_RATE or a jump outside JUMP_MIN..JUMP_MAX, holds a move
    # it does not know of (fit_doubt) -- a power loss can leave the clock
    # anywhere, seconds or months off -- and the learning starts again too.
    #
    # A console read only to the whole second -- over ethernet, through a
    # WeatherLinkIP, whose logger holds every answer for half a second or
    # more (4) -- is steered the same way from COARSE readings (3.3): its
    # CLASS, recorded as ClockState.coarse, is decided from the
    # configuration at every start.  Every check's reading is kept, not two
    # a day, each DITHERED (_coarse_reading: WeeWX's checks start just after
    # a LOOP packet, at much the same point of the console's second, and
    # would drop much the same fraction every time); the fit is trusted
    # once the readings span COARSE_MIN_SPAN, or,
    # for a clock the line puts beyond COARSE_FAR of center, as soon as they
    # make one (waiting, max_drift would set it first); the decision's
    # off-center distance comes
    # from the fit (fitted_error), good to a tenth or two, not from one
    # reading, good to half a second; and the jump is chosen by
    # choose_coarse_jump, whose band is wider (COARSE_BAND) and which, within
    # COARSE_FAR, writes the drift's neighbor toward center rather than the
    # quarter nearest center, which would carry the clock out the far side
    # of so wide a band.  Readings of one class are never carried into the
    # other: a state saved in the other class, or saved over ethernet by
    # 3.2 or earlier (FALLBACK, its reason ETHERNET_REASON; some of its
    # readings were stamped on arrival), is learned afresh.  A set while
    # coarse lands only to the whole second and reads back no better, so its
    # landing is an unknown the fit learns from the readings after it
    # (_coarse_landings); the drift is kept.
    #
    # The states, kept in ClockState and saved across restarts:
    #
    #   LEARNING   the drift is not known yet (readings do not span
    #              CLOCK_MIN_SPAN and a midnight; coarse, as above).  The
    #              console is assumed to creep not at all (drift = -jump);
    #              nothing is written.
    #   STEERING   the daily decision above.  JUMP_WRITE_FAILS failed writes in
    #              a row mean this console cannot be steered: FALLBACK.
    #   FALLBACK   no writes; FALLBACK's rule below, with the learned drift and
    #              the jump the console holds.  Also where a console starts
    #              whose 0x2E/0x2F hold no valid jump (getDayJump) (at
    #              start, or found so at a decision), in either class.  It
    #              stays until the console changes or the state file is
    #              deleted.  (On a serial console a coarse reading is not a
    #              decision: the next check tries again.  One that never gives
    #              a precise one -- never seen: they read to a few tens of ms
    #              -- is left to WeeWX's max_drift backstop.)
    #
    # The jump bookkeeping.  `jump` is the jump the driver believes the
    # console holds and `jumps` when each came into force (what the fit takes
    # out at each midnight); `pending_jump` a write not known to have landed;
    # `write_fails` the count that means FALLBACK.  Each event, and what it
    # does:
    #
    #   process start, console    resume.
    #     holds the saved jump
    #   process start, console    if it is the pending write: it landed --
    #     holds another jump        held from the write, write_fails = 0, resume.
    #                               Otherwise another console, or one set by
    #                               hand: LEARNING, afresh.
    #   reading, jump read        the console's jump is read before EVERY
    #                               reading, the morning's too, so the driver
    #                               acts on the one it holds: a write made in
    #                               the evening is used at the midnight before
    #                               the next reading, and one not read back
    #                               would otherwise have that reading tested
    #                               against the jump the console no longer
    #                               holds.  The pending write found there:
    #                               held from the write, write_fails = 0.  Any
    #                               other jump is another console, as at
    #                               start: LEARNING, afresh.
    #   write, before it          PENDING, and saved: a process stopped
    #                               between the write and the save finds it
    #                               at the next start as its own.
    #   write raises              write_fails + 1; stays PENDING: an EEBWR
    #                               whose ACK was lost may have landed.
    #   write, read-back fails    stays PENDING.
    #   write, read back wrong    not pending; write_fails + 1; what it reads
    #                               is held.
    #   write, read back as no    stays PENDING; write_fails + 1; the next
    #     valid jump                decision finds no valid jump: FALLBACK.
    #   write, read back right    not pending; held from now, write_fails = 0.
    #   reading, jump unread      not a reading (as a coarse one is not): the
    #                               next check tries again, so nothing is
    #                               tested, fitted or written on a jump the
    #                               driver could not read, and a PENDING write
    #                               is always resolved first.
    #   precise reading, beyond  the clock was moved: LEARNING (FALLBACK:
    #     CLOCK_MODEL_BREAK of      learning) afresh from this reading.  Asked
    #     the prediction            before anything else is done with it.
    #
    # Every event, in every state, and the test that runs it (in
    # tests/test_clock.py; TestKeepClock is in tests/test_protocol.py).  A
    # change here is checked against this table, and the table against the
    # tests: test_every_test_the_design_comment_names_exists.
    #
    # AT START -- a process, or an engine rebuilt after an I/O error.
    #   no clock.json               LEARNING from the jump the console holds.
    #     test_nothing_is_written_until_the_drift_is_learned
    #   saved, the same jump        resume as saved; a FALLBACK logs its reason
    #                               again, at every start.
    #     test_a_restart_resumes_without_relearning_or_deciding_twice
    #     test_a_console_in_fallback_says_why_at_every_start
    #   saved, the pending write    it landed: resume.
    #     test_a_write_that_lands_as_weewx_stops_is_found_as_its_own
    #   saved, another jump         LEARNING afresh.
    #     test_another_console_is_learned_afresh
    #   no valid jump               FALLBACK, from the jump fitted, else the
    #                               one held until now.
    #     test_a_jump_that_went_bad_while_weewx_was_down_is_unknown_at_start
    #     test_an_inconsistent_jump_pair_falls_back_at_once
    #     test_set_time_with_no_valid_jump_centers_on_the_best_guess
    #   the jump cannot be read     WeeWxIOError, which StdTimeSynch catches;
    #                               the next check starts again.
    #     test_a_jump_that_cannot_be_read_at_the_first_check_is_read_at_the_next
    #   clock.json unusable         LEARNING afresh; one from an earlier 3.0
    #                               build loads, its dropped fields ignored,
    #                               and one from 3.0 or 3.1 loads with its
    #                               learning_day read as reading_day.
    #     test_an_unusable_state_file_is_relearned_and_replaced
    #     test_the_state_files_of_earlier_3_0_builds_still_load
    #     test_a_state_file_from_the_first_3_0_build_still_loads
    #     test_a_state_file_naming_the_reading_day_as_3_0_did_still_loads
    #   type = ethernet, saved      resume, as on serial.
    #     coarse, the same jump
    #     test_a_weatherlinkip_console_learns_for_two_days_and_is_never_set_meanwhile
    #   type = ethernet, saved not  LEARNING afresh, coarse: a serial file,
    #     coarse                    and every file from 3.2 or earlier, an
    #                               ethernet FALLBACK among them (its reason
    #                               in 3.2's words or 3.0/3.1's, from_dict).
    #     test_a_3_2_ethernet_state_file_is_relearned_from_whole_second_readings
    #     test_a_console_moved_between_serial_and_ethernet_is_learned_afresh
    #   type = ethernet, no         LEARNING, coarse.
    #     clock.json
    #     test_a_weatherlinkip_console_learns_for_two_days_and_is_never_set_meanwhile
    #   saved on ethernet, not now  LEARNING afresh: a file saved coarse, or a
    #                               3.2-or-earlier ethernet FALLBACK, in any
    #                               release's words; FALLBACK, saying why, if
    #                               the jump is not valid (either link), its
    #                               fitted jump kept, the readings of the
    #                               other link dropped (either way).
    #     test_a_console_moved_off_ethernet_is_steered_again
    #     test_a_console_moved_between_serial_and_ethernet_is_learned_afresh
    #     test_a_console_moved_off_ethernet_with_a_3_0_state_file_is_steered_again
    #     test_a_console_moved_off_ethernet_with_no_valid_jump_says_why_it_falls_back
    #     test_a_fallback_console_moved_between_links_drops_the_other_links_readings
    #   saved by 3.2 or earlier,    resume: no `coarse` field reads as not
    #     serial                      coarse.
    #     test_a_serial_state_file_without_the_coarse_field_is_resumed
    #
    # AT A CHECK (getTime, every clock_check).
    #   the console does not        WeeWxIOError, in any state, as a check
    #   answer (an I/O error, past  always has: StdTimeSynch catches it;
    #   the retries)                StdArchive's ask before the first LOOP
    #                               batch does not, and
    #                               weewxd restarts -- rightly, since a
    #                               console whose clock was not checked may
    #                               be a day off, and its records would
    #                               carry it (getTime).  EXCEPT, on a
    #                               steered check, a poll after a precise
    #                               reading's first: that reading stands,
    #                               coarse, logged.  Not in FALLBACK, nor on
    #                               the forced set, where a coarse reading
    #                               would be acted on.
    #                                 test_a_link_that_fails_mid_reading_leaves_a_coarse_reading
    #                                 TestKeepClock.test_a_link_that_fails_mid_reading_raises_in_fallback
    #                                 test_a_jump_that_cannot_be_read_at_the_first_check_is_read_at_the_next
    #                                 TestKeepClock.test_set_retries_exceeded
    #   a DST window, or the        nothing, in any state.
    #   midnight window (below)       test_a_dst_night_changes_nothing
    #     TestKeepClock.test_nothing_is_decided_while_the_jump_may_be_in_progress
    #   LEARNING/STEERING, nothing  a precise reading, logged; neither kept
    #   due                         nor acted on.  A coarse one is logged as
    #                               such.  (Coarse class: every check's
    #                               reading is due, one poll, no boundary
    #                               sought; kept, no closer together than
    #                               COARSE_READING_SPACING.)
    #     test_a_short_clock_check_keeps_a_coarse_reading_an_hour_at_most
    #                                 test_two_precise_readings_a_day
    #                                 test_every_check_reads_precisely_and_only_two_a_day_are_kept
    #                                 test_a_check_on_a_slow_link_logs_a_coarse_reading
    #   ... the morning reading due the day's first precise reading after the
    #   (or the evening's)            midnight window; the evening's, the
    #                                 first after _decision_opens -- one
    #                                 reading for both when the first comes
    #                                 that late, or the slot opens that early
    #                                 (a clock_check near a day).  Logged
    #                                 like any check, then kept.
    #     test_the_kept_readings_say_where_the_clock_stands_too
    #     test_the_decision_slot_opens_early_enough_for_one_clock_check
    #     test_the_slot_allows_for_a_check_landing_a_batch_late
    #     test_the_batch_is_the_consoles_interval_under_hardware_record_generation
    #     test_a_clock_check_near_a_day_is_decided_at_the_days_first_reading
    #     test_a_3_0_state_that_decided_after_midnight_makes_no_second_decision_that_day
    #   ... due: the reading ENDS   no reading: nothing recorded or decided.
    #   in the midnight window        test_a_decision_measured_into_the_midnight_window_is_no_reading
    #     test_a_reading_in_the_last_seconds_before_midnight_is_no_reading
    #   ... due, coarse             serial: no reading; the next check tries
    #                               again.  Never precise: nothing decided,
    #                               nothing set but by the max_drift backstop.
    #                               Coarse class: the reading, kept.
    #     test_a_weatherlinkip_console_is_steered_from_whole_second_readings
    #     test_whole_second_readings_locked_to_the_consoles_second_are_dithered
    #     test_coarse_readings_in_the_early_evening_only_delay_the_decision
    #     test_a_link_too_slow_for_a_precise_reading_is_left_to_the_backstop
    #     test_a_console_that_goes_coarse_after_being_steered_keeps_its_jump
    #   ... a reading: the jump     read first.  Unread: no reading.  Not
    #   the console holds             valid: FALLBACK, the held jump as the
    #                                 fitted one.  The pending write: held
    #                                 from the write.  Another: LEARNING.
    #     test_a_jump_that_cannot_be_read_puts_the_reading_off_to_the_next_check
    #     test_a_jump_that_goes_bad_at_a_decision_is_learned_in_fallback
    #     test_a_jump_found_invalid_at_a_decision_keeps_the_held_one_as_fitted
    #     test_a_write_whose_ack_is_lost_is_confirmed_at_the_next_decision
    #     test_a_jump_the_driver_did_not_write_is_another_console
    #     test_another_console_found_over_ethernet_is_learned_from_whole_second_readings
    #     test_another_console_found_at_a_decision_keeps_its_first_reading
    #   ... precise, beyond         LEARNING afresh from this reading.
    #   CLOCK_MODEL_BREAK             test_a_small_move_early_in_steering_is_found_and_relearned
    #     test_a_clock_moved_by_something_else_is_set_by_the_backstop_and_relearned
    #   LEARNING, the fit spans     STEERING -- unless no drift fits the
    #   enough                      readings (fit_doubt): LEARNING afresh.
    #                               Coarse: COARSE_MIN_SPAN, or a line at
    #                               all for a clock beyond COARSE_FAR.
    #     test_a_weatherlinkip_console_learns_for_two_days_and_is_never_set_meanwhile
    #     test_a_weatherlinkip_far_off_center_is_steered_as_soon_as_its_readings_make_a_line
    #     test_nothing_is_written_until_the_drift_is_learned
    #     test_a_clock_moved_while_learning_is_learned_afresh_whatever_the_move
    #     test_a_fit_that_misses_its_own_readings_is_no_fit
    #     test_a_fit_with_a_drift_no_console_has_is_no_fit
    #     test_a_fit_whose_jump_took_a_move_at_midnight_is_no_fit
    #   STEERING, a decision        choose_jump; a write, never from
    #                               JUMP_NO_WRITE_AFTER until midnight, nor
    #                               in a time change window (refused as the
    #                               check begins, and asked again at the
    #                               write).  Coarse: choose_coarse_jump on the
    #                               fitted off-center distance.
    #     test_choose_coarse_jump
    #     test_a_coarse_clock_is_never_long_out_of_the_band_whatever_the_drift
    #     test_fitted_error_puts_the_clock_where_its_line_does
    #     test_a_weatherlinkip_console_is_steered_from_whole_second_readings
    #     test_every_console_is_steered_within_the_band_and_never_set
    #     test_a_console_that_gains_time_is_steered_with_a_negative_jump
    #     test_no_write_lands_in_the_half_hour_before_midnight
    #     test_no_write_lands_before_midnight_on_the_spring_forward_day
    #     test_a_decision_made_late_in_the_evening_writes_nothing_until_the_next_evening
    #     test_a_time_change_day_is_steered_for_its_real_length
    #     test_the_jump_before_a_time_change_centers_the_day_it_begins
    #     test_a_weatherlinkip_is_measured_from_the_time_change_days_own_center
    #     test_chile_decides_before_its_evening_window_on_both_nights
    #     test_a_reading_that_runs_into_an_evening_window_writes_nothing
    #     test_a_write_every_two_days_at_most_whatever_the_drift
    #     test_a_clock_that_starts_off_center_is_brought_in_on_the_first_night
    #   STEERING, a write           the bookkeeping above.
    #     test_a_write_refused_on_every_try_counts_once
    #     test_a_write_that_reads_back_wrong_is_logged
    #     test_a_refused_write_is_retried_and_the_jump_lands
    #     test_a_write_that_cannot_be_read_back_is_confirmed_at_the_next_reading
    #     test_a_restart_after_a_write_that_was_not_read_back_keeps_what_was_learned
    #     test_writes_that_read_back_wrong_fall_back
    #   FALLBACK                    FALLBACK's rule (below), learning as it
    #                               goes; a clock moved: learned afresh, still
    #                               FALLBACK; no set when the reading ends in
    #                               the midnight window.
    #     test_fallback_with_no_jump_in_memory_learns_the_drift_and_the_jump
    #     test_fallback_over_ethernet_learns_the_drift_from_coarse_readings
    #     test_fallback_over_ethernet_spaces_its_readings_too
    #     test_fallback_over_ethernet_takes_no_reading_that_ends_in_the_minute_before_midnight
    #     test_fallback_finds_a_clock_moved_by_something_else_and_relearns_in_place
    #     test_fallback_measured_into_the_midnight_window_sets_nothing
    #     TestKeepClock.test_unforced_sets_are_rate_limited
    #     test_fallback_and_the_backstop_measure_a_time_change_day_for_its_real_length
    #
    # A FORCED SET (setTime: max_drift, weectl device --set-time), any state:
    # to the center; refused in a DST window (asked as the check begins) or
    # the midnight window (asked as it begins and as its reading ends).  Every
    # set, forced or FALLBACK's, is recorded as the move the console read
    # back: test_a_set_is_recorded_as_the_move_the_console_made.  While
    # steering, serial or coarse, the set centers the clock for the jump
    # that only cancels the drift and writes that jump back at once, if the
    # set itself was allowed (from weectl too, its failure not counted): a
    # jump steering wrote to bring the clock in is stale once the set has
    # done it, and would carry the clock its correction past center at
    # midnight (_hold_for_landing).
    #     test_a_forced_set_while_steering_serial_writes_back_the_jump_that_only_cancels_the_drift
    # While coarse (any state), as the step asked for, with its landing an
    # unknown of the fit (_coarse_landings): no prediction until a reading
    # follows it, and until COARSE_LANDING_READINGS have, the jump held is
    # the one for a clock at center -- written back by the set, and by the
    # evening decision, which cannot place the clock yet, for any set that
    # could not.
    #     test_a_forced_set_while_coarse_keeps_the_drift
    #     test_a_coarse_sets_landing_is_learned_from_the_readings_after_it
    #     test_an_evening_after_a_set_holds_the_jump_that_only_cancels_the_drift
    #     test_a_set_while_coarse_writes_back_the_jump_that_only_cancels_the_drift
    #     test_the_write_back_allows_for_a_time_change_day
    #     test_a_forced_set_on_a_time_change_day_centers_on_that_days_own_center
    #     test_the_write_back_says_where_the_set_left_the_clock
    #     test_a_set_that_ends_past_the_limit_still_writes_back
    #     test_a_set_that_runs_past_midnight_writes_nothing_back
    #     test_a_forced_set_whose_reading_ends_in_a_time_change_window_is_refused
    #     test_a_coarse_set_centers_the_clock_for_the_jump_it_will_hold
    #     test_a_set_is_saved_before_the_jump_is_written_back
    #     test_a_set_writes_back_over_a_write_not_yet_confirmed
    #     test_a_coarse_set_reads_the_clock_once_and_seeks_no_second_boundary
    #     test_a_clock_moved_by_something_else_is_set_by_the_backstop_and_relearned
    #     test_a_forced_set_measured_into_the_midnight_window_is_refused
    #     test_fallback_and_the_backstop_measure_a_time_change_day_for_its_real_length
    #     TestKeepClock.test_set_time_centers
    #     TestKeepClock.test_noop_in_dst_window
    # weectl device --set-time: reads clock.json, centers on what was
    # learned, records its step only over the file weewxd saved.
    #     test_set_time_centers_on_the_learned_drift_and_records_the_step
    #     test_set_time_over_ethernet_holds_the_jump_that_only_cancels_the_drift
    #     test_set_time_with_no_saved_state_creates_nothing
    #     test_set_time_keeps_the_state_files_owner_and_permissions
    #     test_set_time_that_cannot_replace_the_state_leaves_it_alone
    # weectl device --info: reads clock.json, never writes it.
    #     test_weectl_device_reads_the_state_for_info_and_never_writes_it
    # A SAVE that fails: logged; the state is kept in memory.
    #     test_a_state_file_that_cannot_be_written_costs_only_what_was_learned
    #     test_a_state_holding_nan_is_never_saved
    #
    # TYPE = ADVANTAGE -- no state, no file; none of the rows above apply (see
    # "An advantage console": it keeps its own clock, and stamps what it sends).
    #   a clock check               ADVTIME; the time returned is the console's,
    #                               its difference taken at the send.
    #     TestClock.test_the_difference_is_taken_at_the_send
    #     TestClock.test_a_reply_that_is_not_the_time_is_tried_again_and_then_raises
    #     TestAdvantage.test_startup
    #   a check, not synchronized   the same, and a warning.
    #     TestClock.test_an_unsynchronized_clock_is_warned_and_the_time_still_returned
    #   a forced set                nothing is set; a warning says by how much
    #                               the two disagree, or that the console did
    #                               not answer.
    #     TestClock.test_set_time_sets_nothing_and_says_by_how_much_the_two_disagree
    #     TestClock.test_set_time_when_the_console_does_not_answer_says_so_and_raises_nothing
    #     TestAdvantage.test_a_clock_check_past_max_drift_sets_nothing_and_warns
    #   weectl device --info        says the console keeps its own clock; the
    #                               time from ADVTIME, whether the console
    #                               reports it synchronized, and how it
    #                               reads against this host.
    #     TestWeectlDevice.test_info_reads_the_time_with_advtime_and_says_the_console_keeps_its_own_clock
    #     TestWeectlDevice.test_info_says_so_when_the_console_does_not_give_the_time
    #   weectl device --set-time    says nothing was set, and why.
    #     TestWeectlDevice.test_set_time_prints_the_sentence_and_nothing_more
    #   a clock.json from before    neither read nor written, at a check or
    #                               at a forced set.
    #     TestClock.test_a_clock_json_from_before_is_neither_read_nor_changed
    #   no time change windows      TestClock.test_no_time_change_window_is_derived_and_none_is_logged
    #
    # Readings: every check reads precisely (3.2; half a second of GETTIMEs
    # on average, and no LOOP packet is lost to it: in 52 trials on a spare
    # console, 2026-10-07, a LOOP request sent 0-3.3 s after the console's
    # tick lost nothing, the missed tick's packet coming late), and logs
    # the clock's distance from center to the hundredth.  Only two a day
    # are kept and acted on: the day's MORNING reading (the first check after
    # CLOCK_JUMP_WINDOW; it only learns) and its EVENING reading (the first
    # after the slot opens; in STEERING, the decision).  The slot opens at
    # CLOCK_DECISION_OPENS on the clock, or earlier, so that one clock_check
    # (from [StdTimeSynch], through the loader) falls between it and the
    # day's deadline for a write, with CLOCK_DECISION_SLACK and a LOOP batch
    # to spare (a check lands at the start of a batch, up to an archive
    # interval and an archive_delay after it is due; the interval is the
    # console's under hardware record generation, as StdArchive has it).
    # The deadline is
    # JUMP_NO_WRITE_AFTER, or the start of a time change window that falls in
    # the slot, where the change is at the console's midnight
    # (America/Santiago falls back at 24:00, so its window begins at 22:55;
    # Pacific/Easter changes at 22:00: 20:55); a window earlier in the day
    # (01:55 in the United States) takes nothing from the evening.  Never
    # before the midnight window ends: with a clock_check near a day the
    # day's first reading is the decision, as every day's was before 3.2.
    # A clock_check too long for one check to land in every day's slot
    # (_clock_check_limit: about 23 hours) is warned at startup,
    # never refused.  TestTimeSynch.test_a_clock_check_too_long_for_the_day_is_warned
    #
    # Nothing is decided inside a DST time change window, nor in the MIDNIGHT
    # WINDOW, from CLOCK_PRE_MIDNIGHT seconds before midnight until
    # CLOCK_JUMP_WINDOW after it, when the jump may be in progress (or, for
    # a console ahead of the host, already begun) -- asked both when a check
    # begins and when its reading ends (one begun at 23:59:59 measures into
    # the next day; _near_the_jump): such a reading is not recorded, decided
    # or set on, in any state, the forced set included;
    # no jump is written from JUMP_NO_WRITE_AFTER (the time of day on the clock,
    # not the time since midnight: a spring-forward day is 23 hours) until
    # midnight.
    #
    # setTime, which StdTimeSynch calls when the error exceeds max_drift (and
    # weectl device --set-time), steps the clock whole seconds to the center
    # in any state: the backstop for a console whose time was lost, or one so
    # far off center at the start that max_drift reaches it before the first
    # decision brings it in.  The step is recorded, so the fit stays whole.
    #
    # FALLBACK's rule.  The decision (clock_step) is a pure function
    # of the off-center distance, looking half a day's creep ahead
    # (clock_off_center; the creep of the day as long as it really is,
    # day_creep).  Its center is the 24-hour line on every day: it centers
    # nothing day by day, only steps whole seconds past a threshold, so on a
    # time change day its off-center figure differs from steering's by
    # drift/48, which moves a step only at the edge of a whole second:
    #
    #   within CLOCK_FALLBACK_THRESHOLD   do nothing.
    #   beyond it                         step a whole number of seconds to the
    #                                     side of the band the creep comes
    #                                     FROM, to go as long as possible
    #                                     before the next set, stopping
    #                                     CLOCK_LANDING_GUARD short of that
    #                                     trigger.  With a creep under
    #                                     CLOCK_MIN_CREEP there is no such
    #                                     side: to the center.  A step to a
    #                                     side is only made on a precise
    #                                     error; on a coarse one, to the
    #                                     center, and only when beyond the
    #                                     threshold whatever the dropped
    #                                     fraction was.  A coarse step names
    #                                     the whole second the clock is in
    #                                     from a reading good to half a
    #                                     second, so now and then it lands a
    #                                     whole second off its target, either
    #                                     way -- never further out than it
    #                                     started, but it can be left past
    #                                     the threshold, to be stepped again
    #                                     at the next check the holdoff
    #                                     allows (two sets for one correction).
    #                                     TestKeepClock.test_coarse_step_goes_to_the_center
    #   forced (setTime)                  step to the center.
    #
    # Its state is two timestamps, each an earliest time for something.
    # _next_unforced_set_ts, the earliest unforced step, is ARMED AT PROCESS
    # START (CLOCK_STARTUP_HOLDOFF) AND BEFORE EVERY SET ATTEMPT
    # (CLOCK_MIN_SET_INTERVAL): a console that does not follow 1 and 2 costs
    # one set a day at worst, and a restart cannot set the clock again just
    # ahead of the archive catch-up.  _next_poll_ts, the earliest time a
    # reading that is merely NEAR the threshold is measured precisely, is
    # armed until CLOCK_JUMP_WINDOW into the next day whenever a precise
    # reading leaves the day's distance known: the distance moves only at
    # the jump, so until then a second measurement would only repeat the
    # first.  How the two combine, on one GETTIME that says the clock is
    # about c off center:
    #
    #   |c| within threshold - 0.5         nothing: it cannot be beyond.
    #   |c| within threshold + 0.5, and    nothing: it may be beyond, but a
    #       either timestamp is to come      step is barred, or a measurement
    #                                        would repeat today's.
    #   |c| beyond threshold + 0.5, and    nothing, and say so.
    #       a step is barred
    #   otherwise                          measure, then decide (clock_step).
    #
    # getTime, which StdTimeSynch calls every clock_check seconds, runs all of
    # this and returns the console's time after it; the engine offers the
    # driver no other regular hook.
    # ===========================================================================

    # Steering by the jump (see above).  Leave the jump alone while it keeps
    # the clock this close to center.  A quarter-second jump can land the
    # clock no closer than 0.125 s, and a console whose drift falls midway
    # between two quarter-seconds creeps 0.125 s a night on either: this
    # leaves it room for a night and a half, so it switches about every other night
    # rather than every night.  Writes cost no reception, and a night's jump
    # is made to a few hundredths of a second.
    JUMP_BAND = 0.19
    # A console read only to the whole second (over ethernet, through a
    # WeatherLinkIP) is steered from the fit of its readings: the band is
    # wider, so the fit's own noise (a tenth or two) does not cause writes,
    # and within COARSE_FAR of center the jump is the drift's neighbor
    # (choose_coarse_jump).  Its fit is trusted after COARSE_MIN_SPAN of
    # readings, a reading at every check (simulated: 3.3's design).
    COARSE_BAND = 0.35
    COARSE_FAR = 1.0
    # A neighbor that would leave the clock beyond COARSE_REACH after this
    # many nights gives way to the next quarter (choose_coarse_jump).
    COARSE_REACH = 0.45
    COARSE_REACH_NIGHTS = 3
    COARSE_MIN_SPAN = 2 * 86400
    # A reading at every check, but no closer together than this: about an
    # hour, with room for a check that lands a little early.  At WeeWX's
    # default clock_check, every one; at 300 s, one in ten.  Fourteen days
    # of them stay a few hundred at most, however short the interval, in
    # FALLBACK too.  (_coarse_reading_due: less the slack for the dither and
    # the logger's hold, which stamp a reading after its check begins.)
    COARSE_READING_SPACING = 3000
    COARSE_READING_SLACK = 60
    # A coarse set's landing is learned from the readings after it, and no
    # decision is made on fewer than this many (fitted_error).
    COARSE_LANDING_READINGS = 4
    # No jump is written from this far into the day until midnight...
    JUMP_NO_WRITE_AFTER = 23.5 * 3600
    # ...but for the one written back after a set while steering (_backstop),
    # serial or coarse, for as long as the set itself may be made, until
    # CLOCK_PRE_MIDNIGHT before midnight: the set has just put the console
    # within a second or two of the host, and even a write through a
    # WeatherLinkIP, 1.7 s, lands well before the console's midnight.
    JUMP_WRITE_BACK_BEFORE = 86400 - 60
    # This many failed writes in a row mean FALLBACK.
    JUMP_WRITE_FAILS = 2
    # The drift is fitted over this many days of precise readings...
    CLOCK_LEARN_DAYS = 14
    # ...which must span this long, and a midnight, before it is trusted.
    CLOCK_MIN_SPAN = 12 * 3600
    # A reading further than this from the fit means the clock was moved.
    CLOCK_MODEL_BREAK = 1.5
    # No console drifts faster than this (those measured: 2 to 4.3 s a day;
    # the jump that could cancel more is out of the EEPROM's range): a fit
    # that says so holds a move (fit_doubt).
    CLOCK_MAX_DRIFT_RATE = 8.0
    # The day's decision is made on the first precise reading from this time
    # of day on the clock, in seconds -- or from earlier, so that one
    # clock_check falls before the day's deadline for a write
    # (_decision_opens)...
    CLOCK_DECISION_OPENS = 18 * 3600
    # ...with this much to spare beyond a LOOP batch: StdTimeSynch checks at
    # the start of each batch, and a batch runs to the end of the archive
    # period plus archive_delay -- so a check due at the slot's opening lands
    # up to a batch later, and a busy engine later still.
    CLOCK_DECISION_SLACK = 600
    # How often StdTimeSynch asks for the console's time, and how long a LOOP
    # batch runs: [StdTimeSynch] clock_check, and [StdArchive]
    # archive_interval, archive_delay and record_generation (StdArchive runs
    # the batch for the console's own interval under hardware record
    # generation, and weewx.conf's under software: _loop_batch_interval),
    # set by the loader; WeeWX's own defaults where there is none.
    clock_check = 14400
    engine_archive_interval = 300
    engine_archive_delay = 15
    record_generation = 'hardware'
    # FALLBACK's threshold for a step.
    CLOCK_FALLBACK_THRESHOLD = 1.2
    # Stop this far short of the trigger when stepping to a side of the band.
    CLOCK_LANDING_GUARD = 0.3
    # A net creep (s/day) smaller than this has no dependable direction.
    CLOCK_MIN_CREEP = 0.1
    # No decisions this long after local midnight: the jump may be in progress...
    CLOCK_JUMP_WINDOW = 600
    # ...nor this long before it: a console AHEAD of the host (a gaining one,
    # every evening) begins its jump before the host's midnight -- slewing
    # from one second in, and holding what is sent for its first 3.3 s --
    # and max_drift keeps it within seconds of the host.
    CLOCK_PRE_MIDNIGHT = 60
    # The least time between an unforced set and the set attempt before it...
    CLOCK_MIN_SET_INTERVAL = 20 * 3600
    # ...and between an unforced set and the start of the process.
    CLOCK_STARTUP_HOLDOFF = 1800
    # Two readings this close together either side of a second boundary make
    # a precise error; any wider and the reading is coarse.
    CLOCK_MAX_EDGE_GAP = 0.25
    # Give up looking for a second boundary after this long, or this many polls.
    CLOCK_EDGE_POLL_SECS = 1.5
    CLOCK_EDGE_MAX_POLLS = 200
    # The packet that ends the console's midnight silence logs the gap since
    # the packet before it, so every console reports its own gap every night
    # and one that needs more shows up in the log beside the zero read it
    # gets.  A gap longer than MIDNIGHT_GAP_REPORT (the cadence is 2.0 s, at
    # most 2.25) between two packets of one batch, each read as it arrived
    # (see _last_packet_at), the second arriving within MIDNIGHT_GAP_WINDOW
    # of the local midnight (seconds before, and after; the console's clock
    # is within seconds of the host's), is that gap; it is logged once per
    # midnight.  It is measured
    # from packet to packet, not from the start of the read: the read starts
    # only when WeeWX has finished with the packet before, so its wait is
    # shorter on a busy host by however long that took.
    MIDNIGHT_GAP_REPORT = 3.0
    MIDNIGHT_GAP_WINDOW = (15.0, 25.0)
    _gap_logged_at = None
    # When the batch's last packet arrived, if that is known: it was read
    # with nothing waiting in the port when the read began, it was not the
    # batch's first (the console's answer to the command, off its cadence),
    # and no read has failed since.  Otherwise None.  A gap is measured only between two consecutive packets whose
    # arrivals are both known.
    _last_packet_at = None

    _next_unforced_set_ts = 0.0
    _next_poll_ts = 0.0
    # The ClockState, read at the first clock check; and where it is saved
    # (None: not saved, as for a station weectl device builds without a
    # configuration).  _clock_save_over: save only over an existing file,
    # keeping its owner (weectl device --set-time; see ClockState.save_over).
    _clock = None
    _clock_path = None
    _clock_save_over = False
    # Connected over ethernet (a WeatherLinkIP): every reading is coarse, and
    # the clock is steered from the fit of them (the coarse class).
    _ethernet = False
    # Up to 3.2 a console over ethernet was kept by setting it, and its state
    # file saved this reason; 3.0 and 3.1 wrote it with a different ending,
    # and ClockState.from_dict maps a saved reason that opens with the mark
    # to this sentence, so equality is all any comparison needs.  It is only
    # READ now: such a file is relearned (_clock_state).
    ETHERNET_REASON_MARK = "the console is connected over ethernet"
    ETHERNET_REASON = (ETHERNET_REASON_MARK + " (a WeatherLinkIP), which holds every answer "
                       "for half a second or more: too slow to read its clock precisely enough "
                       "to steer it")

    @staticmethod
    def _now():
        """The host's time.  A method so that tests can supply a clock."""
        return time.time()

    @staticmethod
    def _sleep(secs):
        time.sleep(secs)

    @staticmethod
    def ideal_clock_error(secs_into_day, clock_drift_secs, day_secs=86400.0):
        """The error, in seconds, that a perfectly centered console clock shows
        this far into the local day.  day_secs is the length of that day: a
        time change day of 23 or 25 hours is centered on its own length, its
        sawtooth even about zero (steering; FALLBACK keeps the 24-hour line,
        clock_off_center)."""
        return clock_drift_secs * (secs_into_day - day_secs / 2.0) / 86400.0

    @staticmethod
    def clock_off_center(error, secs_into_day, clock_drift_secs, day_start_jump,
                         day_secs=86400.0):
        """How far the clock stands from the centered sawtooth, looking half a
        day's net creep ahead (FALLBACK's measure).  day_secs is the length of
        today: see day_creep."""
        return (error - VantageNext.ideal_clock_error(secs_into_day, clock_drift_secs)
                + VantageNext.day_creep(clock_drift_secs, day_start_jump, day_secs) / 2.0)

    @staticmethod
    def day_creep(clock_drift_secs, day_start_jump, day_secs=86400.0):
        """How far the clock moves off center at the midnight that ends a day
        of day_secs: the drift for that long, then the jump.  A time change
        day of 23 or 25 hours drifts an hour less or more."""
        return clock_drift_secs * day_secs / 86400.0 + day_start_jump

    @staticmethod
    def clock_step(off_center, threshold, precise, forced, creep):
        """The whole number of seconds to move the console clock by; 0 to
        leave it alone.  creep is the net movement of the clock in a day,
        drift + jump.  See "Keeping the console clock" above."""
        if not forced:
            # A coarse reading may be out by 0.5 s either way.
            trigger = threshold if precise else threshold + 0.5
            if abs(off_center) <= trigger:
                return 0
        if forced or not precise or abs(creep) < VantageNext.CLOCK_MIN_CREEP:
            # To the center.
            return -math.floor(off_center + 0.5)
        # To the side of the band the creep comes from, short of its edge:
        # the clock lands within a second of `reach` from the center, on that
        # side.  Beyond the threshold this is never a step of 0.
        reach = threshold - VantageNext.CLOCK_LANDING_GUARD
        if creep > 0:
            return -math.floor(off_center + reach)
        return math.floor(reach - off_center)

    def getTime(self):
        """Get the current time from the console, returning it as timestamp.

        This is also where the console clock is kept: see "Keeping the console
        clock" above.  The time returned is the driver's best estimate of the
        console's time AFTER any step, fraction included, so the clock error
        weewx.engine logs is neither 0.5 s low nor stale."""

        # The error FIRST: measuring it can take a second, and the time
        # returned must be the console's time now, not when the call began.
        # A console that does not answer, past the retries, RAISES, as every
        # check always has: StdTimeSynch catches it and moves on; StdArchive's
        # one ask, setting its first archive period before the first LOOP
        # batch, does not, and weewxd restarts a minute later,
        # which is right -- the console stamps its archive records with its
        # own clock, and one whose clock was not checked may be a day off.
        return self.protocol.get_time()

    def setTime(self):
        """Set the clock on the Davis Vantage console: step it, by a whole
        number of seconds, to the center of its daily sawtooth.  Returns a
        sentence saying what was done, which may be nothing (weewx.engine
        ignores it; weectl device --set-time prints it)."""

        return self.protocol.set_time()

    def getDayJump(self):
        """The console's midnight jump in seconds, from EEPROM 0x2E/0x2F, or
        None if they are not a value and its complement, or the value is
        outside JUMP_MIN..JUMP_MAX (every jump measured is 2 to 4.25 s; a
        pair that decodes to 20 s is not one)."""
        jump = jump_decode(tuple(self._getEEPROM_value(JUMP_OFFSET, '2B')))
        return jump if jump is not None and JUMP_MIN <= jump <= JUMP_MAX else None

    def setDayJump(self, jump):
        """Write the console's midnight jump (both bytes in one EEBWR), up to
        max_tries times: writing the same two bytes again is harmless.
        Raises RetriesExceeded if it could not be written."""
        self._not_for_a_stamped_console("Writing the midnight jump")
        pair = jump_encode(jump)
        for unused_count in range(self.max_tries):
            try:
                self.port.wakeup_console(max_tries=self.max_tries)
                self.port.send_data(b'EEBWR %X 02\n' % JUMP_OFFSET)
                self.port.send_data_with_crc16(bytes(pair), max_tries=1)
                return
            except weewx.WeeWxIOError:
                continue
        raise weewx.RetriesExceeded("Max retries exceeded while writing the midnight jump")

    # How long GETTIME takes to reach the console: eight bytes, ten bits
    # each, at the port's baud rate (set from the port in __init__).
    GETTIME_BYTES = len(b'GETTIME\n')
    _gettime_wire_secs = GETTIME_BYTES * 10.0 / BaseWrapper.baudrate

    def _poll_console(self):
        """One GETTIME.  Returns the console's time (whole seconds) and the
        host's time when the command reached it (not when the answer
        arrived: see _read_console_time)."""
        console_time, read_ts = self._read_console_time()
        return console_time.timestamp(), read_ts

    def _measure_clock_error(self, first=None, coarse_on_failure=False):
        """Poll GETTIME until the console's second changes.  Returns
        (error, gap): gap is the time between the two readings either side of
        the second boundary, or None if the error is coarse.  `first` is a
        (console_ts, now) already read -- the check's entry poll -- to serve
        as the first; a steered check then makes one first poll, not two.
        (FALLBACK's unforced measurement makes its own: it runs only when a
        step is plausible, and its poll sequence is what its tests pin.  The
        forced set is seeded in any state, except on a process's first check,
        where no check is.)  With coarse_on_failure, a poll
        after the first that fails, past the retries, leaves the first
        poll's reading standing, coarse: the steered check wants that, since
        it only logs such a reading.  FALLBACK and the forced set do not: a
        coarse reading from a link that has just died would be acted on --
        the holdoff armed, SETTIME sent down it -- so for them the error
        leaves as it always has."""

        console_ts, now = first if first is not None else self._poll_console()
        start = now
        for unused_count in range(VantageNext.CLOCK_EDGE_MAX_POLLS):
            if now - start >= VantageNext.CLOCK_EDGE_POLL_SECS:
                break
            prev_ts, prev_now = console_ts, now
            try:
                console_ts, now = self._poll_console()
            except weewx.WeeWxIOError as e:
                if not coarse_on_failure:
                    raise
                # The first poll answered: that reading stands, coarse.  (The
                # first poll failing raises, as a check always has: getTime.)
                log.info("Clock: the link failed part way through a precise reading (%s); "
                         "one whole-second reading stands.", e)
                console_ts, now = prev_ts, prev_now
                break
            if console_ts != prev_ts:
                gap = now - prev_now
                if console_ts - prev_ts == 1 and gap <= VantageNext.CLOCK_MAX_EDGE_GAP:
                    # The console's second began between the two readings, so
                    # its time now is console_ts plus somewhere from 0 to gap.
                    return console_ts + gap / 2.0 - now, gap
                break
        # No usable boundary: assume the dropped fraction was the average one.
        return console_ts + 0.5 - now, None

    def _clock_state(self):
        """The ClockState, read at the first clock check of a process: the
        console's jump from its EEPROM, and what was saved."""
        if self._clock is not None:
            return self._clock
        now = self._now()
        jump = self.getDayJump()
        saved = ClockState.load(self._clock_path) if self._clock_path else None
        said = False                  # why it is falling back, logged
        # The class -- read to the whole second (ethernet) or precisely --
        # is decided from the configuration at every start.  Readings of the
        # other class are not carried over, and over ethernet only a file
        # saved coarse is: one saved over ethernet by 3.2 or earlier (in
        # FALLBACK, for the ethernet) can hold readings stamped when their
        # answer arrived, three quarters of a second late, that nothing
        # marks as such.  Asked of the file as saved, before anything below
        # rewrites its reason.
        if saved is None:
            other_class = False
        elif self._ethernet:
            other_class = not saved.coarse
        else:
            other_class = saved.coarse or saved.fallback_reason == VantageNext.ETHERNET_REASON
        if jump is None:
            state = saved if saved is not None else ClockState(None, now)
            # Whatever was known of it, the console's jump is not known now:
            # FALLBACK learns it (fit_clock's third unknown).  Until it is
            # fitted again, the best guess is the one already fitted, or else
            # the jump the console held until now: weectl device --set-time
            # centers with it straight away, before any reading could fit it.
            if state.fitted_jump is None:
                state.fitted_jump = state.jump
            state.jump = state.pending_jump = None
            # Falling back only because it was on ethernet (up to 3.2): the
            # reason now is the jump, and is said so.
            if (state.state != ClockState.FALLBACK
                    or state.fallback_reason == VantageNext.ETHERNET_REASON):
                state.state = ClockState.FALLBACK
                state.fallback_reason = ("EEPROM 0x2E/0x2F do not hold a valid midnight jump, "
                                         "so this console's jump is not known")
                log.info("Clock: %s; the clock is kept by setting it.", state.fallback_reason)
                state.note(now, 'FALLBACK: ' + state.fallback_reason)
                said = True
        elif saved is None:
            state = ClockState(jump, now)
            log.info("Clock: the console's midnight jump is %.2f s; learning its drift%s.", jump,
                     ' from whole-second readings' if self._ethernet else '')
            state.note(now, 'LEARNING from a %.2f s jump' % jump)
        elif (saved.jump != jump and saved.pending_jump is not None
                and saved.pending_jump[1] == jump):
            # A write made before the restart, not read back: it landed.
            state = saved
            state.jumps.append([state.pending_jump[0], jump])
            state.note(now, 'the jump %.2f written before the restart landed' % jump)
            state.jump, state.pending_jump, state.write_fails = jump, None, 0
            if not other_class:
                # (Saved in the other class, it is not resumed: relearned below,
                # and said so there.)
                log.info("Clock: %s, midnight jump %.2f s%s.", state.state, jump,
                         '' if state.drift is None else ', drift %+.2f s a day' % state.drift)
        elif saved.jump != jump:
            state = ClockState(jump, now)
            log.info("Clock: the console's midnight jump is %.2f s, not the %s s last held: "
                     "another console, or one set by hand.  Learning its drift afresh.", jump,
                     'unknown' if saved.jump is None else '%.2f' % saved.jump)
            state.note(now, 'LEARNING afresh: the console holds %.2f s' % jump)
        else:
            state = saved
            if not other_class:
                log.info("Clock: %s, midnight jump %.2f s%s.", state.state, jump,
                         '' if state.drift is None else ', drift %+.2f s a day' % state.drift)
        if (jump is None and state is saved and other_class
                and (state.readings or state.moves or state.drift is not None)):
            # Still FALLBACK, its jump unknown: the jump it fitted stands, but
            # not the readings, sets or drift learned over the other link --
            # the drift too when the readings have aged out.
            log.info("Clock: the readings saved were taken over %s; learning the drift afresh.",
                     'serial or USB' if self._ethernet else 'ethernet')
            state.note(now, 'readings of the other link dropped')
            state.readings, state.moves, state.drift = [], [], None
        if jump is not None and state is saved and other_class:
            state = ClockState(jump, now)
            if self._ethernet:
                log.info("Clock: connected over ethernet; the console's midnight jump is %.2f s; "
                         "learning its drift from whole-second readings.", jump)
                state.note(now, 'LEARNING afresh: over ethernet, the console holds %.2f s' % jump)
            else:
                log.info("Clock: no longer connected over ethernet; the console's midnight jump "
                         "is %.2f s; learning its drift.", jump)
                state.note(now, 'LEARNING afresh: off ethernet, the console holds %.2f s' % jump)
        state.coarse = self._ethernet
        if state.state == ClockState.FALLBACK and not said:
            # Resuming a FALLBACK: why, at every start, so a log read after a
            # restart still says why the clock is being set.
            log.info("Clock: %s; the clock is kept by setting it.",
                     state.fallback_reason or 'falling back')
        self._clock = state
        self._sync_clock()
        self._save_clock()
        return state

    def _sync_clock(self):
        """FALLBACK's parameters, and the centering everywhere, from the state:
        the learned drift, or (unknown) no creep at all.  (FALLBACK's
        threshold is set once, in __init__.)"""
        state = self._clock
        if state.jump is not None:
            self.day_start_jump = state.jump
        else:
            self.day_start_jump = state.fitted_jump if state.fitted_jump is not None else 0.0
        self.clock_drift_secs = (state.drift if state.drift is not None
                                 else -self.day_start_jump)

    def _save_clock(self):
        # Every state, FALLBACK's included, forgets what is older than the fit uses.
        self._clock.trim(self._now(), VantageNext.CLOCK_LEARN_DAYS)
        if self._clock_path and self._clock_save_over:
            self._clock.save_over(self._clock_path)
        elif self._clock_path:
            self._clock.save(self._clock_path)

    def _to_fallback(self, now, reason):
        state = self._clock
        state.state = ClockState.FALLBACK
        state.fallback_reason = reason
        state.note(now, 'FALLBACK: ' + reason)
        log.warning("Clock: %s.  The console clock will be kept by setting it instead; "
                    "delete %s to try steering it again.", reason,
                    self._clock_path or "the driver's clock state")

    @staticmethod
    def _near_the_jump(t):
        """None, or 'after' or 'before': t is in the first CLOCK_JUMP_WINDOW
        seconds of its day, or the last CLOCK_PRE_MIDNIGHT of it, when the
        console may be making its jump -- or (ahead of the host) have begun
        it already.  Asked when a check begins and again when its reading ENDS:
        one begun in the last seconds of a day measures into the next.  A
        reading then is no reading -- not recorded, decided or set on -- and
        the next check tries again."""
        since_start, until_end = secs_from_day_boundaries(t)
        if since_start < VantageNext.CLOCK_JUMP_WINDOW:
            return 'after'
        if until_end <= VantageNext.CLOCK_PRE_MIDNIGHT:
            return 'before'
        return None

    @staticmethod
    def _jump_refusal(near, forced):
        """What a check refused by _near_the_jump says (and, forced, logs)."""
        if near == 'after':
            if forced:
                log.info("setTime ignored in the %d seconds after midnight, while the console's "
                         "daily jump may be in progress.", VantageNext.CLOCK_JUMP_WINDOW)
            return ("Not set: in the %d seconds after midnight the console's daily jump may be "
                    "in progress." % VantageNext.CLOCK_JUMP_WINDOW)
        if forced:
            log.info("setTime ignored in the last %d seconds before midnight, while the console's "
                     "daily jump may be in progress.", VantageNext.CLOCK_PRE_MIDNIGHT)
        return ("Not set: in the last %d seconds before midnight the console's daily jump may be "
                "in progress." % VantageNext.CLOCK_PRE_MIDNIGHT)

    def _not_for_a_stamped_console(self, what):
        """The Davis clock keeping must never reach an advantage console: it
        keeps its own clock, and several hosts may be reading it.  getTime and
        setTime go to the console's protocol, and an advantage console's
        never comes here; this is for whatever calls the clock code some
        other way."""
        if not self.protocol.keeps_console_clock:
            raise weewx.ViolatedPrecondition(
                "%s is not done to an advantage console, which keeps its own clock" % what)

    def _keep_clock(self, forced):
        """Decide whether the console clock needs anything and, if so, do it.
        Returns the clock error (console minus host, in seconds) afterwards,
        and a sentence saying what was done."""

        self._not_for_a_stamped_console("Keeping the console clock")
        console_ts, now = self._poll_console()
        error = console_ts + 0.5 - now

        # Under no circumstances, set the time from 1:55 to 3:05 AM on the morning
        # of daylight savings time going into effect.
        # Ditto for 12:55 to to 2:05 AM on the morning of standard time going into
        # effect.  The reason: the VantageNext driver will report a time off by an hour,
        # and WeeWX will "correct" the time (wreaking havoc).  Below is what happened
        # when moving to standard time.  The clock was set to 1 AM.  This was interpreted
        # as 1 AM PDT (back to 1 hour before ST sets in).  Of course, that resulted in
        # unique key constraints (and continued 1 hour clock sets), such that one hour
        # of data was lost.
        # Nov  1 01:00:04 ella weewx[7206] INFO weewx.engine: Clock error is -3599.62 seconds (positive is fast)
        # Nov  1 01:00:04 ella weewx[7206] INFO user.vantagenext: Clock set to 2020-11-01 01:00:05 PST (1604221205) (225027)
        if VantageNext.inTimeChangeWindow(self.time_change_windows, datetime.datetime.fromtimestamp(now)):
            if forced:
                log.info("setTime ignored during time change transition period.")
            return error, "Not set: inside a time change transition period."

        secs_into_day = now - startOfDay(now)
        # The forced form is refused here too, HOWEVER wrong the clock is, and
        # that is deliberate.  Inside this window there is no telling whether
        # the jump has happened, so a set now is a guess that may leave the
        # clock a whole jump off center.  Refusing costs a grossly wrong clock
        # one clock_check of waiting, after which it is set properly.
        near = VantageNext._near_the_jump(now)
        if near:
            return error, VantageNext._jump_refusal(near, forced)

        # The entry poll seeds the precise reading -- except on a process's
        # first check, where the state load (an EEPROM read) is about to sit
        # between it and the next poll: that reading makes its own first.
        first = (console_ts, now) if self._clock is not None else None
        state = self._clock_state()
        if forced:
            return self._backstop(state, first)
        if state.state == ClockState.FALLBACK:
            return self._keep_clock_by_setting(now, error, secs_into_day)
        return self._steer(state, now, first)

    # Coarse readings are dithered (_coarse_reading): a random wait of up to
    # this long before the GETTIME.  Seeded per process; a test may replace it.
    COARSE_DITHER_SECS = 1.0
    _dither = random.Random()

    def _coarse_reading(self):
        """One whole-second reading, for a console read only to the whole
        second, DITHERED: the GETTIME is sent after a random wait of up to
        COARSE_DITHER_SECS.  WeeWX's clock checks start just after a LOOP
        packet, which the console times, so undithered every reading falls
        at much the same point of the console's second and drops much the
        same fraction (measured through a WeatherLinkIP, 2026-10-14: residuals within
        +-0.1 s where readings spread over the second scatter by 0.29) --
        an offset the fit cannot tell from where the clock is, up to half a
        second.  Dithered, the fractions average out.  Returns (error, None)."""
        self._sleep(self._dither.uniform(0.0, VantageNext.COARSE_DITHER_SECS))
        console_ts, read_ts = self._poll_console()
        return console_ts + 0.5 - read_ts, None

    def _coarse_reading_due(self, now):
        """Whether a coarse reading is kept at the check that began at now:
        none kept yet, or the last at least COARSE_READING_SPACING before,
        less COARSE_READING_SLACK -- a reading is stamped after its check's
        dither and the logger's hold, a second or two after the check began,
        so a check exactly the spacing after the last is still due."""
        readings = self._clock.readings
        return (not readings or now - readings[-1][0]
                >= VantageNext.COARSE_READING_SPACING - VantageNext.COARSE_READING_SLACK)

    def _hold_for_landing(self, state, t, off_center, how, count_failure=True):
        """After a forced set while steering, the console holds cancel_jump:
        the set put the clock at center (to a second, over ethernet), and a
        jump steering wrote to bring it in would correct it again at
        midnight.  Written if the console may hold anything else -- the
        jump it holds, or a write not yet confirmed.  Called right after
        the set, serial or coarse; and over ethernet, where the landing is
        learned from the readings after it, by the evening decision while
        the landing is pending (landing_pending), so a set that could not
        write it (a time change window) is caught up.  count_failure False:
        the write after a set, whose failure the next evening's decision
        recovers from (from weectl, or the backstop), does not count toward
        FALLBACK; the evening's own write does."""
        cancel = cancel_jump(state.drift, day_length(t), next_day_length(t))
        pending = state.pending_jump[1] if state.pending_jump is not None else None
        if state.jump == cancel and pending in (None, cancel):
            return None
        return self._write_jump(state, t, cancel, off_center, how, count_failure=count_failure)

    def _backstop(self, state, first):
        """The forced form: step whole seconds to the center, in any state,
        and record the step so the fit stays whole."""
        if state.coarse:
            # No boundary to find through a WeatherLinkIP: one reading,
            # dithered.
            error, gap = self._coarse_reading()
        else:
            error, gap = self._measure_clock_error(first)
        now = self._now()
        near = VantageNext._near_the_jump(now)
        if near:
            return error, VantageNext._jump_refusal(near, True)
        # And the time change window, asked again too: the reading (a dither
        # and the logger's hold, over ethernet) can carry the check into it.
        if VantageNext.inTimeChangeWindow(self.time_change_windows,
                                          datetime.datetime.fromtimestamp(now)):
            log.info("setTime ignored during time change transition period.")
            return error, "Not set: inside a time change transition period."
        # Steered, the clock holds cancel_jump from the set (_hold_for_landing:
        # over ethernet until its landing is placed, on serial from the set
        # on), so it is centered for that jump -- not for one steering wrote
        # to bring it in, which the set has made stale: centered for that,
        # the clock would be carried its correction past center at midnight.
        # Only if that jump can be written back once the set is made: a set
        # begun in the last minute before midnight cannot (the limit below),
        # and the console then keeps the jump it holds, so the clock is
        # centered for that one, as FALLBACK centers.  (A write-back whose
        # ACK is lost leaves the held jump too; the next evening's decision
        # corrects what it did at midnight.)
        steered = state.state != ClockState.FALLBACK and state.drift is not None
        writes_back = steered and clock_secs(now) < VantageNext.JUMP_WRITE_BACK_BEFORE
        if writes_back:
            # By steering's own measure, the distance from the centered line
            # for the learned drift (what every decision line reports), not
            # FALLBACK's, which looks half a day's creep ahead for a jump the
            # console will keep.
            off_center = error - VantageNext.ideal_clock_error(now - startOfDay(now), state.drift,
                                                               day_length(now))
        else:
            off_center = VantageNext.clock_off_center(
                error, now - startOfDay(now), self.clock_drift_secs, self.day_start_jump,
                day_length(now))
        # (The creep shapes only an unforced step: forced, it is to the center.)
        step = VantageNext.clock_step(off_center, self.clock_recenter_threshold,
                                      gap is not None, True, 0.0)
        if step == 0:
            log.info("Clock is %+.2f s off center; not set.", off_center)
            return error, ("Not set: the clock is %+.2f s from the center of its daily drift, "
                           "and it moves only by whole seconds." % off_center)
        # FALLBACK's holdoff, armed BEFORE the attempt: see above.
        self._next_unforced_set_ts = now + VantageNext.CLOCK_MIN_SET_INTERVAL
        moved = self._step_console_clock(step, error, gap)
        # Recorded -- the move the console made, as read back; over ethernet
        # the step asked for, its landing learned (_coarse_landings) -- so
        # the fit does not mistake it for something it does not know of.  (A
        # set that raised is not: if it moved the clock after all, the fit
        # breaks and learns afresh.)  Recorded and saved first: a process
        # stopped during the write below must not find that write without
        # the set before it.
        if moved:
            state.moves.append([self._now(), moved])
        state.note(now, 'set %+d s (forced; error %+.2f)' % (step, error))
        self._save_clock()
        log.info("Clock stepped %+d s (forced): error %+.2f -> %+.2f s (%d)",
                 step, error, error + moved, self.pkt_count)
        # Eligible as the set itself was, by the time before it: a set begun
        # at 23:58:59 may end after 23:59, and its write a second or two
        # later, still well before the midnight (JUMP_WRITE_BACK_BEFORE, the
        # set's own limit, not JUMP_NO_WRITE_AFTER: the backstop's set falls
        # at the clock's widest, late in the evening as often as not).
        # And not if the set itself ran on -- retries over a failing link --
        # past midnight, or into a time change window: the write would land
        # as the console makes its jump.  (Into the minute before midnight is
        # fine: the set has just put the console within a second or two of
        # the host.)  The next evening's decision, the landing still pending,
        # writes it then.
        t = self._now()
        if (moved and writes_back
                and VantageNext._near_the_jump(t) != 'after'
                and not VantageNext.inTimeChangeWindow(self.time_change_windows,
                                                      datetime.datetime.fromtimestamp(t))):
            # Where the set left the clock, by steering's measure, as every
            # other decision line says it.
            landed = error + moved - VantageNext.ideal_clock_error(t - startOfDay(t), state.drift,
                                                                   day_length(t))
            self._hold_for_landing(state, t, landed, ', after a set: the jump that only cancels it',
                                   count_failure=False)
            self._save_clock()                 # what the write did (weectl saves nothing else)
        return error + moved, "Clock stepped %+d s: error %+.2f -> %+.2f s." % (step, error, error + moved)

    def _steer(self, state, now, first):
        """LEARNING and STEERING: the day's morning reading, which learns, and
        its evening reading, the decision in STEERING.  `first` is the
        check's entry poll, the precise reading's first.  A console read
        only to the whole second (state.coarse) keeps a reading at every
        check instead -- but no more often than COARSE_READING_SPACING, so a
        short clock_check does not fill the file or crowd the readings -- and
        decides from their fit."""
        today = datetime.date.fromtimestamp(now).isoformat()
        if state.coarse:
            reading_due = self._coarse_reading_due(now)
        else:
            reading_due = state.reading_day != today
        decision_due = (state.decision_day != today
                        and clock_secs(now) >= self._decision_opens(now))
        jump = state.jump
        outcome = "Not set: the clock is steered by its midnight jump."

        # Every check reads precisely: half a second of GETTIMEs on average,
        # and the console loses no LOOP packet to it (a tick missed while
        # the LOOP request waits is delivered late).  Every check says where
        # the clock stands, the kept ones too (the evening's decision adds a
        # line of its own); only the morning's and the evening's readings
        # are kept and acted on.  A console read only to the whole second
        # is not polled for a boundary it cannot find: one reading, dithered
        # (_coarse_reading), not the entry poll, which lands where every
        # check does in the console's second.
        if state.coarse:
            error, gap = self._coarse_reading()
        else:
            error, gap = self._measure_clock_error(first, coarse_on_failure=True)
        t = self._now()
        near = VantageNext._near_the_jump(t)
        if near:
            return error, VantageNext._jump_refusal(near, False)
        secs = t - startOfDay(t)
        off_center = error - VantageNext.ideal_clock_error(secs, self.clock_drift_secs,
                                                           day_length(t))
        if gap is None:
            log.info("Clock is about %+.2f s off center (one reading, good to +-0.5 s; %s, "
                     "midnight jump %.2f s).", off_center, state.state.lower(), jump)
            if not state.coarse:
                # Not a reading to decide or learn on: the next check tries
                # again.  (A serial console that never gives a precise one
                # is not kept here at all: WeeWX's max_drift backstop keeps
                # its clock.)
                return error, "Not set: a coarse reading."
        else:
            log.info("Clock is %+.2f s off center (%s, midnight jump %.2f s).",
                     off_center, state.state.lower(), jump)
        if not (decision_due or reading_due):
            return error, outcome
        # The jump the console holds, read before every reading: a write
        # made in the evening is used at the midnight before the morning
        # reading, and a write not read back is resolved here.
        held = self._read_held_jump(state, t)
        if held is None:
            # Not read: not a reading.  The next check tries again.
            self._save_clock()
            return error, "Not set: the console's midnight jump could not be read."
        if not held:
            self._sync_clock()
            self._save_clock()
            return error, "Not set: the console's midnight jump is not known."
        # Another console found there starts a state of its own -- and its
        # first reading is kept, whatever was due for the old one.
        swapped = self._clock is not state
        state = self._clock
        # Every reading learns; the day's decision reading is marked too.  A
        # console read to the whole second keeps a reading only when one is
        # due by COARSE_READING_SPACING: its decision is made from the line
        # as it stands, and a short clock_check must not crowd the readings.
        keep = reading_due or not state.coarse or swapped
        if keep:
            state.reading_day = today
        if decision_due:
            state.decision_day = today
        jump = state.jump

        if keep:
            reading = [t, error, gap]
            moved = prediction_error(state, reading)
            if moved is not None and abs(moved) > VantageNext.CLOCK_MODEL_BREAK:
                log.info("Clock: a reading %+.2f s from what the drift predicts: something moved the "
                         "clock.  Learning its drift afresh from this reading.", moved)
                state.note(t, 'model broke (%+.2f s): LEARNING afresh' % moved)
                state.readings = [reading]
                state.drift = None
                state.state = ClockState.LEARNING
            else:
                state.readings.append(reading)
                state.trim(t, VantageNext.CLOCK_LEARN_DAYS)
                fit = fit_drift(state)
                doubt = fit and fit_doubt(fit[0], None, fit[1])
                if doubt:
                    self._no_fit(state, reading, t, doubt)
                    state.state = ClockState.LEARNING
                elif fit is not None and (state.state == ClockState.STEERING or not state.coarse
                                          or t - state.readings[0][0] >= VantageNext.COARSE_MIN_SPAN
                                          or self._coarse_far_off(state, fit[0], t)):
                    # (Whole-second readings are trusted only once they span
                    # COARSE_MIN_SPAN -- or, for a clock beyond COARSE_FAR, as
                    # soon as they make a line: until then the drift stays unknown.)
                    state.drift = fit[0]
                    if state.state == ClockState.LEARNING:
                        state.state = ClockState.STEERING
                        log.info("Clock: drift %+.2f s a day, midnight jump %.2f s; steering.",
                                 state.drift, jump)
                        state.note(t, 'STEERING: drift %+.2f s a day' % state.drift)
        self._sync_clock()

        # No write from JUMP_NO_WRITE_AFTER on the clock, nor in a time change
        # window: refused as the check began, and asked again now, since the
        # reading took a moment and a window may have begun meanwhile.
        if (decision_due and state.state == ClockState.STEERING
                and clock_secs(t) < VantageNext.JUMP_NO_WRITE_AFTER
                and not VantageNext.inTimeChangeWindow(self.time_change_windows,
                                                      datetime.datetime.fromtimestamp(t))):
            fitted = fitted_error(state, t) if state.coarse else None
            if state.coarse and landing_pending(state, t):
                # A set's landing is not known yet: the console holds the
                # jump for a clock at center (_hold_for_landing), written
                # here for a set that could not write it.  That is the day's
                # decision.
                log.info("Clock: no decision yet: %d readings since the last set, %d needed to "
                         "place the clock; until then the midnight jump is %.2f s, the one "
                         "that only cancels the drift.", readings_since_last_set(state) or 0,
                         VantageNext.COARSE_LANDING_READINGS,
                         cancel_jump(state.drift, day_length(t), next_day_length(t)))
                written = self._hold_for_landing(
                    state, t, off_center,
                    ', the evening after a set: the jump that only cancels it')
                if written:
                    outcome = written
                new, how = jump, None              # done: nothing more below
            elif state.coarse and fitted is None:
                # No line through the readings: nothing to decide on.
                log.info("Clock: no decision yet: the readings make no line; midnight jump "
                         "%.2f s kept.", jump)
                new, how = jump, None
            elif state.coarse:
                # Where the clock is comes from the fit, good to a tenth or
                # two; this check's reading alone is good to half a second.
                off_center = fitted - VantageNext.ideal_clock_error(secs, state.drift,
                                                                    day_length(t))
                new = choose_coarse_jump(off_center, state.drift, jump, day_length(t),
                                         next_day_length(t))
                how = ', fitted to %d whole-second readings' % len(state.readings)
            else:
                off_center = error - VantageNext.ideal_clock_error(secs, state.drift,
                                                                   day_length(t))
                new = choose_jump(off_center, state.drift, jump, day_length(t),
                                  next_day_length(t))
                how = ''
            if new == jump and how is not None:
                log.info("Clock is %+.2f s off center (drift %+.2f s a day%s); midnight jump "
                         "%.2f s kept.", off_center, state.drift, how, jump)
            elif new != jump:
                outcome = self._write_jump(state, t, new, off_center, how)
        self._save_clock()
        return error, outcome

    @staticmethod
    def _coarse_far_off(state, drift, t):
        """A clock read to the whole second that the line through its readings
        puts beyond COARSE_FAR of center: the first decision's jump aims at
        the center, and two days' wait would let max_drift set it.  The
        first line, half a day and a midnight of readings, gives the drift
        only to about a second a day, so that first jump can land the clock
        some tenths off center; the nights after bring it in, with the
        drift known better each day (10,000 simulated starts, 2026-10-14)."""
        fitted = fitted_error(state, t)
        if fitted is None:
            return False
        return (abs(fitted - VantageNext.ideal_clock_error(t - startOfDay(t), drift, day_length(t)))
                > VantageNext.COARSE_FAR)

    def _decision_opens(self, t):
        """The time of day on the clock from which the day's decision is made,
        in seconds (compared with clock_secs): CLOCK_DECISION_OPENS, or
        earlier, so that at least one clock_check -- landing up to a LOOP
        batch and CLOCK_DECISION_SLACK late -- falls between it and the
        day's DEADLINE for a write.  The deadline is JUMP_NO_WRITE_AFTER, or
        the start of a time change window that would otherwise fall inside
        the slot (a zone that changes at its midnight has the window in the
        evening: 22:55 falling back at 24:00, 20:55 at 22:00); one earlier in
        the day, already past or still to come, takes nothing from the slot.
        (A window that began before the slot and ends inside it is not
        allowed for: no zone changes its clocks between 17:00 and 20:00.)
        Never before the midnight window ends: with a clock_check near a day
        it opens as that window ends and the day's first reading decides, as
        every day's did before the evening decision."""
        lead = self.clock_check + self._check_lead()
        deadline = VantageNext.JUMP_NO_WRITE_AFTER
        opens = min(VantageNext.CLOCK_DECISION_OPENS, deadline - lead)
        unused_start, day_end = day_bounds(t)
        for windows in self.time_change_windows.values():
            for start, unused_end, unused_shift in windows:
                start_ts = start.timestamp()
                if t < start_ts < day_end and opens <= clock_secs(start_ts) < deadline:
                    deadline = clock_secs(start_ts)
        opens = min(opens, deadline - lead)
        return max(opens, VantageNext.CLOCK_JUMP_WINDOW)

    def _check_lead(self):
        """How late a check can land after it is due: a LOOP batch (an
        archive interval, then archive_delay) and CLOCK_DECISION_SLACK."""
        return self._loop_batch_interval() + self.engine_archive_delay + VantageNext.CLOCK_DECISION_SLACK

    def _clock_check_limit(self):
        """The longest [StdTimeSynch] clock_check that still lands one check
        in every ordinary day's decision slot, which can open no earlier than
        the midnight window's end (_decision_opens).  (The 23-hour day of a
        spring forward, at an interval this long, defers its decision to the
        next evening; so does an evening time change window.)  Past it,
        days go by with no check at all: nothing learned, the jump kept.
        Warned at startup,
        never refused.  (The slot's opening puts the latest a check can land
        at the deadline itself, for any interval long enough to move it off
        CLOCK_DECISION_OPENS; CLOCK_DECISION_SLACK, inside that, is the
        margin.  The limit is where the opening would have to move before
        the midnight window ends.)"""
        return int(VantageNext.JUMP_NO_WRITE_AFTER - VantageNext.CLOCK_JUMP_WINDOW - self._check_lead())

    def _warn_if_clock_check_too_long(self):
        """At startup: a clock_check past _clock_check_limit is warned,
        never refused.  Returns whether it warned."""
        limit = self._clock_check_limit()
        if self.clock_check <= limit:
            return False
        log.warning("The [StdTimeSynch] clock_check of %d s in weewx.conf is more than the "
                    "driver can steer the clock with: the console clock is read on the engine's checks, "
                    "and one must fall between ten past midnight and half past eleven every "
                    "day, which with this station's LOOP batch allows %d s at most (WeeWX's "
                    "default is 14400).  Days without a check learn nothing and keep their "
                    "midnight jump.", self.clock_check, limit)
        return True

    def _loop_batch_interval(self):
        """The archive interval StdArchive runs each LOOP batch for, by its own
        rule: the console's, read at startup, under record_generation =
        hardware (WeeWX's default for a Vantage); weewx.conf's under software,
        or when the console's is not known."""
        console_interval = getattr(self, 'archive_interval_', None)
        if self.record_generation == 'hardware' and console_interval:
            return console_interval
        return self.engine_archive_interval

    def _read_held_jump(self, state, t):
        """Before a reading: the jump the console holds, read so the driver
        acts on it.  Returns None if it could not be read (no reading: the
        next check tries again); False if the console no longer holds a valid
        one (FALLBACK, learning it); else True."""
        try:
            held = self.getDayJump()
        except weewx.WeeWxIOError as e:
            log.info("Clock: the console's midnight jump could not be read (%s); trying again at "
                     "the next check.", e)
            return None
        pending, state.pending_jump = state.pending_jump, None
        if held is None:
            # FALLBACK learns the jump; until it is fitted, the best guess is
            # the one the console held until now (as at a start).
            if state.fitted_jump is None:
                state.fitted_jump = state.jump
            state.jump = None
            self._to_fallback(t, "EEPROM 0x2E/0x2F no longer hold a valid midnight jump, so "
                                 "this console's jump is not known")
            return False
        if held == state.jump:
            return True
        if pending is not None and held == pending[1]:
            # A write that could not be read back did land: it has held since
            # then, and it was not a failure.
            state.jumps.append([pending[0], held])
            state.write_fails = 0
        else:
            # A jump the driver did not write: another console, as at start.
            log.info("Clock: the console's midnight jump is %.2f s, not the %s s last held: "
                     "another console, or one set by hand.  Learning its drift afresh.", held,
                     'unknown' if state.jump is None else '%.2f' % state.jump)
            fresh = ClockState(held, t)
            fresh.coarse = self._ethernet
            fresh.note(t, 'LEARNING afresh: the console holds %.2f s' % held)
            self._clock = fresh
            self._sync_clock()
            return True
        state.note(t, 'the console holds %.2f (driver had %.2f)' % (held, state.jump))
        state.jump = held
        self._sync_clock()
        return True

    def _write_jump(self, state, t, new, off_center, how='', count_failure=True):
        """Write a new midnight jump and read it back (the bookkeeping is in
        the design comment).  count_failure False: a failure does not count
        toward FALLBACK (the write after a set, from the backstop or weectl
        device --set-time, which the next evening's decision recovers from)."""
        old = state.jump
        # PENDING, and saved, before the write: a process stopped between the
        # write and the save finds it at the next start as its own.
        state.pending_jump = [t, new]
        self._save_clock()
        raised = False
        try:
            self.setDayJump(new)
        except weewx.WeeWxIOError as e:
            back, raised = None, True
            # The data may have landed with only its ACK lost: it stays
            # PENDING, and the next reading reads what the console holds
            # (finding it there resets the count -- but not a FALLBACK the
            # count has already reached: that takes two writes failing on
            # every try, which is not designed for).
            log.info("Clock: writing a %.2f s midnight jump failed: %s", new, e)
        else:
            try:
                back = self.getDayJump()
            except weewx.WeeWxIOError as e:
                # Written, perhaps: still PENDING; the next reading, the
                # morning's, reads what landed.
                state.note(t, 'jump %.2f written, not read back' % new)
                log.info("Clock: a %.2f s midnight jump was written but could not be read back "
                         "(%s); the next reading finds what the console holds.", new, e)
                return "Midnight jump %.2f s written; not yet read back." % new
        if back is not None:
            # Read back, it is known: whatever it holds is not pending.
            state.pending_jump = None
        if back == new:
            state.jump = new
            state.jumps.append([t, new])
            state.write_fails = 0
            state.note(t, 'jump %.2f -> %.2f (off center %+.2f)' % (old, new, off_center))
            log.info("Clock is %+.2f s off center (drift %+.2f s a day%s); midnight jump %.2f -> "
                     "%.2f s.", off_center, state.drift, how, old, new)
            self._sync_clock()
            return "Midnight jump %.2f -> %.2f s." % (old, new)
        if count_failure:
            state.write_fails += 1
        state.note(t, 'jump write %.2f failed (read back %s)' % (new, back))
        if not raised:
            # Written, read back, and not what was written (the raise is
            # logged where it is caught).
            log.info("Clock: writing a %.2f s midnight jump failed: %s", new,
                     "it reads back %s." % ('no valid jump' if back is None else '%.2f s' % back))
        if back is not None and back != old:
            # It holds something else now: that is what the console will do.
            state.jump = back
            state.jumps.append([t, back])
        if count_failure and state.write_fails >= VantageNext.JUMP_WRITE_FAILS:
            self._to_fallback(t, "writing the midnight jump failed %d times running"
                              % state.write_fails)
        self._sync_clock()
        return "Not set: writing the midnight jump failed."

    @staticmethod
    def _no_fit(state, reading, t, doubt):
        """No drift fits the readings (fit_doubt): learn it afresh from this
        one, as for a reading the line could not predict."""
        log.info("Clock: no drift fits the readings (%s): something moved the clock.  Learning "
                 "its drift afresh from this reading.", doubt)
        state.note(t, 'no fit (%s): learning afresh' % doubt)
        state.readings = [reading]
        state.drift = None

    def _learn_by_setting(self, t, error, gap):
        """FALLBACK learns too: a reading at every check, coarse or precise,
        fitted for the drift -- and the jump, when 0x2E does not hold one --
        so FALLBACK's rule works from the console as it is."""
        state = self._clock
        reading = [t, error, gap]
        learn_jump = state.jump is None
        moved = prediction_error(state, reading, learn_jump)
        if moved is not None and abs(moved) > VantageNext.CLOCK_MODEL_BREAK:
            log.info("Clock: a reading %+.2f s from what the drift predicts: something moved the "
                     "clock.  Learning its drift afresh from this reading.", moved)
            state.note(t, 'model broke (%+.2f s): learning afresh' % moved)
            state.readings = [reading]
            state.drift = state.fitted_jump = None
        else:
            state.readings.append(reading)
            state.trim(t, VantageNext.CLOCK_LEARN_DAYS)
            fit = fit_clock(state, learn_jump)
            doubt = fit and fit_doubt(*fit)
            if doubt:
                self._no_fit(state, reading, t, doubt)
                if learn_jump:
                    state.fitted_jump = None
            elif fit is not None:
                state.drift = fit[0]
                if learn_jump:
                    state.fitted_jump = fit[1]
        self._sync_clock()
        self._save_clock()

    def _keep_clock_by_setting(self, now, error, secs_into_day):
        """FALLBACK's rule (see above), with what it has learned.  Over
        ethernet the reading is dithered (_coarse_reading), not the entry
        poll, and no boundary is sought."""
        coarse = self._clock.coarse
        if coarse:
            error, unused = self._coarse_reading()
            now = self._now()
            secs_into_day = now - startOfDay(now)
            # Asked again as the reading ends, as _steer asks: the dither and
            # the logger's hold can carry it into the minute before midnight,
            # or into a time change window.
            near = VantageNext._near_the_jump(now)
            if near:
                return error, VantageNext._jump_refusal(near, False)
            if VantageNext.inTimeChangeWindow(self.time_change_windows,
                                              datetime.datetime.fromtimestamp(now)):
                return error, "Not set: inside a time change transition period."
        if not coarse or self._coarse_reading_due(now):
            # Over ethernet, kept no oftener than COARSE_READING_SPACING, as
            # when steering.
            self._learn_by_setting(now, error, None)
        day_secs = day_length(now)
        off_center = VantageNext.clock_off_center(
            error, secs_into_day, self.clock_drift_secs, self.day_start_jump, day_secs)
        # This reading is good to +-0.5 s.  Poll for a precise error only
        # if one could exceed the threshold -- and, while no unforced set
        # is allowed anyway or today's has already been measured, only if
        # it exceeds it for certain.  A step to a side LANDS the clock
        # most of a threshold off center, by design, so while held the
        # complaint below is for a clock that is beyond its threshold
        # whatever the dropped fraction was, never for one that may be
        # exactly where the last step put it.
        held_for = self._next_unforced_set_ts - now
        slack = 0.5 if held_for > 0 or now < self._next_poll_ts else -0.5
        if abs(off_center) <= self.clock_recenter_threshold + slack:
            log.info("Clock is about %+.2f s off center (one reading, good to +-0.5 s; "
                     "threshold %.2f).", off_center, self.clock_recenter_threshold)
            return error, "Not set: the clock is within its threshold."
        if held_for > 0:
            log.info("Clock is about %+.2f s off center (one reading, good to +-0.5 s; "
                     "threshold %.2f), but it may not be set for another %.1f hours (weewx "
                     "started, or the clock was set, too recently); leaving it alone.%s",
                     off_center, self.clock_recenter_threshold, held_for / 3600.0,
                     "  If this repeats, this console's clock is not keeping to its drift."
                     if held_for > VantageNext.CLOCK_STARTUP_HOLDOFF else "")
            return error, "Not set: the clock may not be set again yet."

        if coarse:
            gap = None                     # the dithered reading above is as good as any
        else:
            error, gap = self._measure_clock_error()
        # Everything from here is of the moment the reading ended: its day,
        # that day's length, and how far into it.
        now = self._now()
        near = VantageNext._near_the_jump(now)
        if near:
            return error, VantageNext._jump_refusal(near, False)
        if gap is not None:
            # This check's reading, made precise.
            self._clock.readings[-1] = [now, error, gap]
        # When today's distance turns out to be known, it stands until the
        # jump.  The start of the next day is found from well inside it, so
        # that a 23- or 25-hour day is no matter.
        tomorrow = startOfDay(startOfDay(now) + 36 * 3600) + VantageNext.CLOCK_JUMP_WINDOW
        day_secs = day_length(now)
        off_center = VantageNext.clock_off_center(
            error, now - startOfDay(now), self.clock_drift_secs, self.day_start_jump, day_secs)
        step = VantageNext.clock_step(
            off_center, self.clock_recenter_threshold, gap is not None, False,
            VantageNext.day_creep(self.clock_drift_secs, self.day_start_jump, day_secs))
        reading = "coarse" if gap is None else "measured to %.0f ms" % (gap * 500.0)
        if step == 0:
            if gap is not None:
                self._next_poll_ts = tomorrow
            log.info("Clock is %+.2f s off center (threshold %.2f, %s); not set.",
                     off_center, self.clock_recenter_threshold, reading)
            return error, ("Not set: the clock is %+.2f s from the center of its daily drift, "
                           "and it moves only by whole seconds." % off_center)

        # Armed BEFORE the attempt: see "Keeping the console clock".
        self._next_unforced_set_ts = self._now() + VantageNext.CLOCK_MIN_SET_INTERVAL
        moved = self._step_console_clock(step, error, gap)
        if moved == step and gap is not None:
            self._next_poll_ts = tomorrow
        if moved:
            self._clock.moves.append([self._now(), moved])
        self._clock.note(now, 'set %+d s (error %+.2f)' % (step, error))
        self._save_clock()
        log.info("Clock stepped %+d s: error %+.2f -> %+.2f s, off center %+.2f -> %+.2f s "
                 "(threshold %.2f, %s) (%d)",
                 step, error, error + moved, off_center, off_center + moved,
                 self.clock_recenter_threshold, reading, self.pkt_count)
        return error + moved, "Clock stepped %+d s: error %+.2f -> %+.2f s." % (step, error, error + moved)

    def _step_console_clock(self, step, error, gap):
        """Move the console clock by step whole seconds.  error is the clock
        error before the step; gap is from _measure_clock_error.  Returns the
        move the console made: step, unless it reads back otherwise (a set
        that did not take reads back 0) -- or step, when it cannot be read
        back, or (a coarse error) is not.  Raises RetriesExceeded if the set
        could not be made."""
        self._not_for_a_stamped_console("Setting the console clock")

        for unused_count in range(self.max_tries):
            try:
                # Wake the console and begin the setTime command
                self.port.wakeup_console(max_tries=self.max_tries)
                self.port.send_data(b'SETTIME\n')

                # The console's whole second must not change between working
                # it out and the console acting on it.
                self._avoid_second_boundary(error, gap)

                # The console's clock reads host time + error.  Its whole
                # second, moved by step, is the time to set; sending the same
                # time twice is harmless, so a lost ACK may simply be retried.
                newtime_ts = math.floor(self._now() + error) + step
                newtime_tt = time.localtime(newtime_ts)

                # The Davis expects the time in reverse order, and the year is since 1900.
                # The year byte is UNSIGNED: 2028 - 1900 does not fit a signed one.
                _buffer = struct.pack("<bbbbbB", newtime_tt[5], newtime_tt[4], newtime_tt[3], newtime_tt[2],
                                                 newtime_tt[1], newtime_tt[0] - 1900)

                # Complete the setTime command
                self.port.send_data_with_crc16(_buffer, max_tries=1)
                break
            except weewx.WeeWxIOError:
                # Caught an error. Keep retrying...
                continue
        else:
            log.error("Max retries exceeded while setting time")
            raise weewx.RetriesExceeded("Max retries exceeded while setting time")

        if gap is not None:
            # Did the set take?  Read the clock back, again clear of a boundary.
            # The set has been made whatever becomes of this; a console is at
            # its most likely to fumble a read just after one.
            self._avoid_second_boundary(error, gap)
            try:
                console_ts, now = self._poll_console()
            except weewx.WeeWxIOError as e:
                log.warning("The clock was set, but could not be read back to check it: %s", e)
                return step
            expected_ts = math.floor(now + error) + step
            if console_ts != expected_ts:
                log.warning("After the clock set the console reads %s; expected %s.",
                            weeutil.weeutil.timestamp_to_string(console_ts),
                            weeutil.weeutil.timestamp_to_string(expected_ts))
                return step + int(console_ts - expected_ts)
        return step

    def _avoid_second_boundary(self, error, gap):
        """Wait, if need be, until the console is in a part of its second
        where a command sent now is acted on before the second changes.  The
        console's fraction is known to +-margin, and gap -- the time between
        two polls -- is an upper bound on how long a command takes to reach
        it.  With a coarse error there is nothing to go on."""
        if gap is None:
            return
        margin = gap / 2.0 + 0.02
        fraction = (self._now() + error) % 1.0
        if fraction > 1.0 - margin - gap:
            self._sleep(1.0 - fraction + margin)
        elif fraction < margin:
            self._sleep(margin - fraction)

    def getConsoleTime(self):
        """Return the time on the console, corrected for a possible one-hour DST
        misinterpretation when inside a time change window."""
        return self._read_console_time()[0]

    def _read_console_time(self):
        """One GETTIME.  Returns the console's time (a datetime, corrected as
        getConsoleTime's) and the host's time when the command reached the
        console: the send plus the command's time on the wire.  That is the
        moment the console reads its clock, so it is what a reading is
        stamped with, however long the answer then takes to land (see
        "Keeping the console clock", 4)."""

        # Try up to max_tries times:
        for unused_count in range(self.max_tries):
            try:
                # Wake up the console...
                self.port.wakeup_console(max_tries=self.max_tries)
                # ... request the time, noting when it reaches the console...
                read_ts = self._now() + self._gettime_wire_secs
                self.port.send_data(b'GETTIME\n')
                # ... get the binary data. No prompt, only one try:
                _buffer = self.port.get_data_with_crc16(8, max_tries=1)
                # The year byte is unsigned (see _step_console_clock).
                (sec, minute, hr, day, mon, yr, unused_crc) = struct.unpack("<bbbbbBH", _buffer)

                device_time = time.mktime(datetime.datetime(yr + 1900, mon, day, hr, minute, sec).timetuple())
                now = datetime.datetime.fromtimestamp(self._now())
                adjusted_time = VantageNext.adjust_for_dst(
                    now, device_time, VantageNext.inTimeChangeWindow(self.time_change_windows, now))
                log.debug('getConsoleTime: device_time(%s): %r, adjusted_time(%s): %r' % (type(device_time), device_time, type(adjusted_time), adjusted_time))
                # Create DateTime from timestamp.
                adjusted_date_time = datetime.datetime.fromtimestamp(adjusted_time)
                was_returning = datetime.datetime(yr + 1900, mon, day, hr, minute, sec)
                log.debug('was returning(%s): %r, now returning(%s): %r' % (type(was_returning), was_returning, type(adjusted_date_time), adjusted_date_time))
                return adjusted_date_time, read_ts

            except weewx.WeeWxIOError:
                # Caught an error. Keep retrying...
                continue
        log.error("Max retries exceeded while getting time")
        raise weewx.RetriesExceeded("Max retries exceeded while getting time")

    @staticmethod
    def inTimeChangeWindow(time_change_windows, t):
        """If datetime value t is in a time change window, return that
        window's shift magnitude in seconds (truthy); else return None."""
        for key in time_change_windows:
            for window in time_change_windows[key]:
                if t > window[0] and t < window[1]:
                    if VantageNext._logged_window != window:
                        VantageNext._logged_window = window
                        log.info("In time change transition period.")
                    return window[2]
        return None

    def setDST(self, dst='auto'):
        """Turn DST on or off, or set it to auto.
        Args:
            dst(str): One of 'auto', 'on' or 'off'
        """

        _dst = dst.strip().lower()
        if _dst not in ['auto', 'on', 'off']:
            raise weewx.ViolatedPrecondition("Invalid DST setting %s" % dst)

        # Set flag whether DST is auto or manual:
        man_auto = 0 if _dst == 'auto' else 1
        self.port.send_data(b"EEBWR 12 01\n")
        self.port.send_data_with_crc16(int2byte(man_auto))
        # If DST is manual, set it on or off:
        if _dst in ['on', 'off']:
            on_off = 0 if _dst == 'off' else 1
            self.port.send_data(b"EEBWR 13 01\n")
            self.port.send_data_with_crc16(int2byte(on_off))

    def setTZcode(self, code):
        """Set the console's time zone code.
        Args:
            code(int): See the Davis Vantage manual for the table of preset time zones.
        """
        if not 0 <= code <= 46:
            raise weewx.ViolatedPrecondition("Invalid time zone code %d" % code)
        # Set the GMT_OR_ZONE byte to use TIME_ZONE value
        self.port.send_data(b"EEBWR 16 01\n")
        self.port.send_data_with_crc16(int2byte(0))
        # Set the TIME_ZONE value
        self.port.send_data(b"EEBWR 11 01\n")
        self.port.send_data_with_crc16(int2byte(code))

    def setTZoffset(self, offset):
        """Set the console's time zone to a custom offset.
        Args:
            offset(int): Offset. This is an integer in hundredths of hours.
                E.g., -175 would be 1h45m negative offset."""
        # Set the GMT_OR_ZONE byte to use GMT_OFFSET value
        self.port.send_data(b"EEBWR 16 01\n")
        self.port.send_data_with_crc16(int2byte(1))
        # Set the GMT_OFFSET value
        self.port.send_data(b"EEBWR 14 02\n")
        self.port.send_data_with_crc16(struct.pack("<h", offset))

    def setWindCupType(self, new_wind_cup_code):
        """Set the wind cup type.

        Args:
            new_wind_cup_code(int): The new wind cup type. Must be 1 (small),
            2 (large) or 3 (other, including the Davis sonic anemometer).
            These are NOT the built-in Vantage driver's codes, which are 0
            (small) and 1 (large).

        Written where the console's firmware keeps it (_wind_cup_offset):
        the two low bits of 0xC3, or bit 3 of 0x2B, which has no 'other'.
        Returns the code read back from the console, which is the one
        written: one that is not raises WeeWxIOError.
        """
        if new_wind_cup_code not in (1, 2, 3):
            raise weewx.ViolatedPrecondition("Invalid wind cup code %d" % new_wind_cup_code)
        offset = self._wind_cup_offset()
        if offset == 0xC3:
            old_bits = self._getEEPROM_value(0xC3)[0]
            new_bits = (old_bits & 0xFC) | new_wind_cup_code
        elif new_wind_cup_code == 3:
            raise weewx.ViolatedPrecondition(VantageNext.NO_OTHER_WIND_CUP)
        else:
            old_bits = self._getEEPROM_value(0x2B)[0]
            new_bits = (old_bits & 0xF7) | ((new_wind_cup_code - 1) << 3)

        # Tell the console to put one byte at that location
        self.port.send_data(b"EEBWR %X 01\n" % offset)
        # Follow it up with the data:
        self.port.send_data_with_crc16(int2byte(new_bits), max_tries=1)
        # Then call NEWSETUP to get it to stick:
        self.port.send_data(b"NEWSETUP\n")

        self._setup()
        code = self.wind_cup_type
        if code != new_wind_cup_code:
            # Acknowledged but not kept.  (A read-back cannot show a wrong
            # location: it reads the one just written.)
            raise weewx.WeeWxIOError("The wind cup type read back as %d after writing %d"
                                     % (code, new_wind_cup_code))
        log.info("Wind cup type set to %d (%s)", code,
                 VantageNext.wind_cup_dict.get(code, 'unknown'))
        return code

    def setBucketType(self, new_bucket_code):
        """Set the rain bucket type.

        Args:
            new_bucket_code(int): The new bucket type. Must be one of 0, 1, or 2
        """
        if new_bucket_code not in (0, 1, 2):
            raise weewx.ViolatedPrecondition("Invalid bucket code %d" % new_bucket_code)
        old_setup_bits = self._getEEPROM_value(0x2B)[0]
        new_setup_bits = (old_setup_bits & 0xCF) | (new_bucket_code << 4)

        # Tell the console to put one byte in hex location 0x2B
        self.port.send_data(b"EEBWR 2B 01\n")
        # Follow it up with the data:
        self.port.send_data_with_crc16(int2byte(new_setup_bits), max_tries=1)
        # Then call NEWSETUP to get it to stick:
        self.port.send_data(b"NEWSETUP\n")

        self._setup()
        log.info("Rain bucket type set to %d (%s)", self.rain_bucket_type, self.rain_bucket_size)

    def setRainYearStart(self, new_rain_year_start):
        """Set the start of the rain season.

        Args:
            new_rain_year_start(int): Must be in the closed range 1...12
        """
        if not 1 <= new_rain_year_start <= 12:
            raise weewx.ViolatedPrecondition(
                "Invalid rain season start %d" % (new_rain_year_start,))

        # Tell the console to put one byte in hex location 0x2C
        self.port.send_data(b"EEBWR 2C 01\n")
        # Follow it up with the data:
        self.port.send_data_with_crc16(int2byte(new_rain_year_start), max_tries=1)

        self._setup()
        log.info("Rain year start set to %d", self.rain_year_start)

    def setBarData(self, new_barometer_inHg, new_altitude_foot):
        """Set the internal barometer calibration and altitude settings in the console.

        Args:
            new_barometer_inHg(float): The local, reference barometric pressure in inHg.
            new_altitude_foot(int|float): The new altitude in feet.
        """

        new_barometer = int(new_barometer_inHg * 1000.0)
        new_altitude = int(new_altitude_foot)

        command = b"BAR=%d %d\n" % (new_barometer, new_altitude)
        self.port.send_command(command)
        self._setup()
        log.info("Set barometer calibration.")

    def setLatitude(self, latitude_dg):
        """Set the station's latitude.

        Args:
            latitude_dg(float): Must be in the closed range -90.0...90.0
        """
        latitude = int(round((latitude_dg * 10), 0))
        if not -900 <= latitude <= 900:
            raise weewx.ViolatedPrecondition("Invalid latitude %.1f degree" % (latitude_dg,))

        # Tell the console to put one byte in hex location 0x0B
        self.port.send_data(b"EEBWR 0B 02\n")
        # Follow it up with the data:
        self.port.send_data_with_crc16(
            struct.pack('<BB', latitude & 0xff, (latitude // 256) & 0xff), max_tries=1)
        # Then call NEWSETUP to get it to stick:
        self.port.send_data(b"NEWSETUP\n")

        log.info("Station latitude set to %.1f degree", latitude_dg)

    def setLongitude(self, longitude_dg):
        """Set the station's longitude.

        Args:
            longitude_dg(float): Must be in the closed range -180.0...180.0
        """
        longitude = int(round((longitude_dg * 10), 0))
        if not -1800 <= longitude <= 1800:
            raise weewx.ViolatedPrecondition("Invalid longitude %.1f degree" % (longitude_dg,))

        # Tell the console to put one byte in hex location 0x0D
        self.port.send_data(b"EEBWR 0D 02\n")
        # Follow it up with the data:
        self.port.send_data_with_crc16(
            struct.pack('<BB', longitude & 0xff, (longitude // 256) & 0xff), max_tries=1)
        # Then call NEWSETUP to get it to stick:
        self.port.send_data(b"NEWSETUP\n")

        log.info("Station longitude set to %.1f degree", longitude_dg)

    def setArchiveInterval(self, archive_interval_seconds):
        """Set the archive interval of the Vantage.

        Args:
            archive_interval_seconds(int): The new interval to use in seconds. Must be one of
                60, 300, 600, 900, 1800, 3600, or 7200
        """
        if archive_interval_seconds not in {60, 300, 600, 900, 1800, 3600, 7200}:
            raise weewx.ViolatedPrecondition("Invalid archive interval (%d)"
                                             % archive_interval_seconds)

        # The console expects the interval in minutes. Divide by 60.
        command = b'SETPER %d\n' % int(archive_interval_seconds // 60)

        self.port.send_command(command, max_tries=self.max_tries)

        self._setup()
        log.info("Archive interval set to %d seconds", archive_interval_seconds)

    def setLamp(self, onoff='OFF'):
        """Set the lamp on or off"""
        try:
            _setting = {'off': b'0', 'on': b'1'}[onoff.lower()]
        except KeyError:
            raise ValueError("Unknown lamp setting '%s'" % onoff)

        _command = b"LAMPS %s\n" % _setting
        self.port.send_command(_command, max_tries=self.max_tries)

        log.info("Lamp set to '%s'", onoff)

    def setTransmitterType(self,
                           channel,
                           transmitter_type,
                           extra_temp_id,
                           extra_hum_id,
                           repeater_id):
        """Set the transmitter type for one of the eight channels.
        Args:
            channel(int): The channel to change. [1-8]
            transmitter_type(int): The type of the new channel. 0=ISS, 1=temp, 2=humidity,
                3=temp/humidity, ..., 10=no station. [0-10]
            extra_temp_id(int|None): The ID to be used if this is a temperature channel. This will
                cause results to be emitted as extraTempN where N is the ID number. [1-7]
            extra_hum_id(int|None):  The ID to be used if this is a humidity channel. This will
                cause results to be emitted as extraHumidN where N is the ID number. [1-7]
            repeater_id(str|None): The repeater ID for this channel [A-H], or None for no repeater.
        """

        if repeater_id is not None:
            repeater_id = repeater_id.upper()

        # Check arguments for validity
        if not 1 <= channel <= 8:
            raise weewx.ViolatedPrecondition(f"Invalid channel {channel:d}")

        if not 0 <= transmitter_type <= 10:
            raise weewx.ViolatedPrecondition(f"Invalid transmitter type {transmitter_type:d}")
        # The repeater ID must be either None, or in the range A-H:
        if repeater_id is not None and not (ord('A') <= ord(repeater_id) <= ord('H')):
            raise weewx.ViolatedPrecondition(f"Invalid repeater ID {repeater_id}")

        extra_id_bits = 0xFF

        # Set the appropriate bit for the temperature sender number
        if VantageNext.transmitter_type_dict[transmitter_type] in ['temp', 'temp_hum']:
            # Only extraTemp1-7 exist in the LOOP/archive decode maps.
            if not 1 <= extra_temp_id <= 7:
                raise weewx.ViolatedPrecondition("Invalid extra temperature number %d"
                                                 % extra_temp_id)
            # Extra temp is origin 0.
            extra_id_bits = extra_id_bits & 0xF0 | extra_temp_id - 1
        # Set the appropriate bit for the humidity sender number:
        if VantageNext.transmitter_type_dict[transmitter_type] in ['hum', 'temp_hum']:
            # Only extraHumid1-7 exist in the LOOP/archive decode maps.
            if not 1 <= extra_hum_id <= 7:
                raise weewx.ViolatedPrecondition("Invalid extra humidity number %d"
                                                 % extra_hum_id)
            # Extra humidity is origin 1.
            extra_id_bits = extra_id_bits & 0x0F | extra_hum_id << 4

        # Encode the transmitter type
        transmitter_type_bits = transmitter_type & 0x0F
        if repeater_id:
            # The transmitter uses a repeater. Add it in.
            repeater_code = ord(repeater_id) - ord('A') + 8
            transmitter_type_bits |= repeater_code << 4

        usetx_bits = self._getEEPROM_value(0x17)[0]
        # A transmitter type of 10 indicates do not listen to that channel
        if transmitter_type == 10:
            # The given channel is not being used. We need to clear the bit:
            usetx_bits &= ~(1 << channel - 1)
        else:
            # The channel is being used. We need to set it:
            usetx_bits |= 1 << channel - 1

        # Each channel uses two bytes. Find the correct starting byte for this channel
        start_byte = 0x19 + (channel - 1) * 2
        # Tell the console to put two bytes in that location.
        self.port.send_data(b"EEBWR %X 02\n" % start_byte)
        # Follow it up with the two bytes of data, little-endian order:
        self.port.send_data_with_crc16(struct.pack('<BB', transmitter_type_bits, extra_id_bits),
                                       max_tries=1)
        # Now tell the console to put the one byte "usetx" in hex location 0x17
        self.port.send_data(b"EEBWR 17 01\n")
        # Follow it up with the usetx data:
        self.port.send_data_with_crc16(struct.pack('>B', usetx_bits), max_tries=1)
        # Then call NEWSETUP to get it all to stick:
        self.port.send_data(b"NEWSETUP\n")

        self._setup()

    def setRetransmit(self, channel):
        """Set console retransmit channel.

        Args:
            channel (int): Zero to turn off all retransmitting. Otherwise, a channel number [1-8]
                to turn on retransmitting.
        """
        # EEPROM 0x18 (RE_TRANSMIT_TX) holds the ID number to retransmit on:
        # 0 = don't retransmit, 1 = use ID 1, 2 = use ID 2, etc. (Davis
        # serial protocol doc rev 2.6.1, sections XIII and XIV.4).  It is not
        # a bitmask; the console retransmits on at most one channel.
        # Tell the console to put one byte in hex location 0x18
        self.port.send_data(b"EEBWR 18 01\n")
        # Follow it up with the data:
        self.port.send_data_with_crc16(int2byte(channel), max_tries=1)
        # Then call NEWSETUP to get it to stick:
        self.port.send_data(b"NEWSETUP\n")

        self._setup()
        if channel:
            log.info("Retransmit set to 'ON' at channel: %d", channel)
        else:
            log.info("Retransmit set to 'OFF'")

    def setTempLogging(self, new_tempLogging='AVERAGE'):
        """Set console temperature logging to 'AVERAGE' or 'LAST'."""
        try:
            _setting = {'LAST': 1, 'AVERAGE': 0}[new_tempLogging.upper()]
        except KeyError:
            raise ValueError("Unknown console temperature logging setting '%s'"
                             % new_tempLogging.upper())

        # Tell the console to put one byte in hex location 0xFFC
        self.port.send_data(b"EEBWR FFC 01\n")
        # Follow it up with the data:
        self.port.send_data_with_crc16(int2byte(_setting), max_tries=1)
        # Then call NEWSETUP to get it to stick:
        self.port.send_data(b"NEWSETUP\n")

        log.info("Console temperature logging set to '%s'", new_tempLogging.upper())

    def setCalibrationWindDir(self, offset):
        """Set the on-board wind direction calibration."""
        if not -359 <= offset <= 359:
            raise weewx.ViolatedPrecondition("Offset %d out of range [-359, 359]." % offset)
        # Tell the console to put two bytes in hex location 0x4D
        self.port.send_data(b"EEBWR 4D 02\n")
        # Follow it up with the data:
        self.port.send_data_with_crc16(struct.pack("<h", offset), max_tries=1)
        log.info("Wind calibration set to %d", offset)

    def setCalibrationTemp(self, variable, offset):
        """Set an on-board temperature calibration."""
        # Offset is in tenths of degree Fahrenheit.
        if not -12.8 <= offset <= 12.7:
            raise weewx.ViolatedPrecondition("Offset %.1f out of range [-12.8, 12.7]." % offset)
        byte = struct.pack("b", int(round(offset * 10)))
        variable_dict = {'outTemp': 0x34}
        for i in range(1, 8): variable_dict['extraTemp%d' % i] = 0x34 + i
        for i in range(1, 5): variable_dict['soilTemp%d' % i] = 0x3B + i
        for i in range(1, 5): variable_dict['leafTemp%d' % i] = 0x3F + i
        if variable == "inTemp":
            # Inside temp is special, needs ones' complement in next byte.
            complement_byte = struct.pack("B", ~int(round(offset * 10)) & 0xFF)
            self.port.send_data(b"EEBWR 32 02\n")
            self.port.send_data_with_crc16(byte + complement_byte, max_tries=1)
        elif variable in variable_dict:
            # Other variables are just sent as-is.
            self.port.send_data(b"EEBWR %X 01\n" % variable_dict[variable])
            self.port.send_data_with_crc16(byte, max_tries=1)
        else:
            raise weewx.ViolatedPrecondition("Variable name %s not known" % variable)
        log.info("Temperature calibration %s set to %.1f", variable, offset)

    def setCalibrationHumid(self, variable, offset):
        """Set an on-board humidity calibration."""
        # Offset is in percentage points.
        if not -100 <= offset <= 100:
            raise weewx.ViolatedPrecondition("Offset %d out of range [-100, 100]." % offset)
        byte = struct.pack("b", offset)
        variable_dict = {'inHumid': 0x44, 'outHumid': 0x45}
        for i in range(1, 8):
            variable_dict['extraHumid%d' % i] = 0x45 + i
        if variable in variable_dict:
            self.port.send_data(b"EEBWR %X 01\n" % variable_dict[variable])
            self.port.send_data_with_crc16(byte, max_tries=1)
        else:
            raise weewx.ViolatedPrecondition("Variable name %s not known" % variable)
        log.info("Humidity calibration %s set to %d", variable, offset)

    def clearLog(self):
        """Clear the internal archive memory in the Vantage."""
        for unused_count in range(self.max_tries):
            try:
                self.port.wakeup_console(max_tries=self.max_tries)
                self.port.send_data(b"CLRLOG\n")
                log.info("Archive memory cleared.")
                return
            except ConsoleRefused:
                # An advantage console's refusal: it is not asked again.
                raise
            except weewx.WeeWxIOError:
                # Caught an error. Keey trying...
                continue
        log.error("Max retries exceeded while clearing log")
        raise weewx.RetriesExceeded("Max retries exceeded while clearing log")

    def getRX(self):
        """Returns reception statistics from the console.

        Returns a tuple with 5 values: (# of packets, # of missed packets,
        # of resynchronizations, the max # of packets received w/o an error,
        the # of CRC errors detected.)"""

        line = self._first_line(b'RXCHECK\n')
        # The reception statistics, as byte strings; converted to numbers.
        # An answer that is not five of them is an I/O error, not an
        # exception no handler expects.
        try:
            rx_list = tuple(int(x) for x in line.split())
        except ValueError as e:
            raise weewx.WeeWxIOError("The console's RXCHECK answer %r is not numbers" % line) from e
        if len(rx_list) != 5:
            raise weewx.WeeWxIOError("The console's RXCHECK answer %r is not five numbers" % line)
        return rx_list

    def getBarData(self):
        """Gets barometer calibration data. Returns as a 9 element list."""
        _bardata = self.port.send_command(b"BARDATA\n", lines=9)
        # An answer cut short (the rest not yet arrived, on a slow link) is
        # an I/O error, not an exception no handler expects.
        try:
            _barometer = float(_bardata[0].split()[1])/1000.0
            _altitude  = float(_bardata[1].split()[1])
            _dewpoint  = float(_bardata[2].split()[2])
            _virt_temp = float(_bardata[3].split()[2])
            _c         = float(_bardata[4].split()[1])/10.0
            _r         = float(_bardata[5].split()[1])/1000.0
            _barcal    = float(_bardata[6].split()[1])/1000.0
            _gain      = float(_bardata[7].split()[1])
            _offset    = float(_bardata[8].split()[1])
        except (IndexError, ValueError) as e:
            raise weewx.WeeWxIOError("The console's BARDATA answer %r could not be read"
                                     % _bardata) from e

        return (_barometer, _altitude, _dewpoint, _virt_temp,
                _c, _r, _barcal, _gain, _offset)

    def getFirmwareDate(self):
        """Return the firmware date as a string. """
        return self._first_line(b'VER\n')

    def getFirmwareVersion(self):
        """Return the firmware version as a string."""
        return self._first_line(b'NVER\n')

    def _first_line(self, command):
        """The first line of a command's answer.  An 'OK' with nothing after
        it (the rest not yet arrived, on a slow link) is an I/O error, not an
        IndexError that no handler expects."""
        lines = self.port.send_command(command, lines=1)
        if not lines:
            raise weewx.WeeWxIOError("The console answered %s with nothing after its OK"
                                     % command.strip().decode('ascii'))
        return lines[0]

    def getStnInfo(self):
        """Return lat / lon, time zone, etc."""

        (stnlat, stnlon) = self._getEEPROM_value(0x0B, "<2h")
        stnlat /= 10.0
        stnlon /= 10.0
        man_or_auto = "MANUAL"     if self._getEEPROM_value(0x12)[0] else "AUTO"
        dst         = "ON"         if self._getEEPROM_value(0x13)[0] else "OFF"
        gmt_or_zone = "GMT_OFFSET" if self._getEEPROM_value(0x16)[0] else "ZONE_CODE"
        zone_code   = self._getEEPROM_value(0x11)[0]
        gmt_offset  = self._getEEPROM_value(0x14, "<h")[0] / 100.0
        tempLogging = "LAST"  if self._getEEPROM_value(0xffc)[0] else "AVERAGE"

        return stnlat, stnlon, man_or_auto, dst, gmt_or_zone, zone_code, gmt_offset,tempLogging

    NO_RAIN_COLLECTOR = ("The rain collector code of %s is %d, which is none the driver knows "
                         "(0, 1 or 2).  Rain is left out of what is read from it while it "
                         "holds that code.")

    # The console the rain collector code held was read from, as a line
    # names it; None until one has been taken.
    _rain_bucket_of = None

    def _set_rain_bucket(self, code):
        """Take the rain collector code of the console being read: the one
        place that does.  _setup calls it with the code it read, and with a
        second console named so does the protocol when the console being
        read says another (AdvantageProtocol._take_rain_bucket).

        The code is two bits and the collectors are three.  A code with no
        collector is named and said, not raised on: raised, it would stop
        WeeWX at startup, and weectl device with it.  The rain decoders
        leave every rain value out for such a code and say nothing
        (_decode_rain): this line is the one that says it, once for each
        time the code becomes one with no collector, and once for each
        console that holds one when the console being read changes."""
        self.rain_bucket_type = code
        self.rain_bucket_size = VantageNext.rain_bucket_dict.get(code, 'unknown')
        # Whose code it is: with two consoles that both hold a code with no
        # collector, each is to be named, and the code alone would not tell
        # the move from one to the other.
        self._rain_bucket_of = getattr(self.port, 'named', 'the console')
        if code not in VantageNext.rain_bucket_dict:
            log.error(VantageNext.NO_RAIN_COLLECTOR, self._rain_bucket_of, code)

    def getStnTransmitters(self):
        """ Get the types of transmitters on the eight channels."""

        transmitters = []
        use_tx = self._getEEPROM_value(0x17)[0]
        # 0x18 (RE_TRANSMIT_TX) is the ID number the console retransmits on
        # (0 = off), not a bitmask.
        retransmit_id = self._getEEPROM_value(0x18)[0]
        transmitter_data = self._getEEPROM_value(0x19, "16B")

        # Iterate over channels 1, 2, ..., 8
        for channel in range(1, 9):
            lower_byte, upper_byte = transmitter_data[2 * channel - 2: 2 * channel]
            # Transmitter type in the lower nibble
            transmitter_type = lower_byte & 0x0f
            # Repeater ID in the upper nibble.
            repeater_no = lower_byte >> 4
            # Convert the number to the repeater channel letter, or None.
            repeater_id = chr(repeater_no - 8 + ord('A')) if repeater_no else None
            # The least significant bit of use_tx will be whether to listen to the current channel.
            use_flag = use_tx & 0x01
            # Shift use_tx over by one bit to get it ready for the next channel.
            use_tx >>= 1
            transmitter_dict = {
                # A type with no name (11 to 15, in a table that was never
                # written whole, or is corrupt) is given one: raised, it
                # would stop --info on the very console that needs looking
                # at, and the check for the ISS on the other seven channels.
                'transmitter_type': VantageNext.transmitter_type_dict.get(
                    transmitter_type, 'unknown %d' % transmitter_type),
                'repeater': repeater_id,
                'listen': VantageNext.listen_dict[use_flag],
                'retransmit' : 'Y' if retransmit_id == channel else 'N'
            }
            if transmitter_dict['transmitter_type'] in ['temp', 'temp_hum']:
                # Extra temperature is origin 1.
                transmitter_dict['temp'] = (upper_byte & 0xF) + 1
            if transmitter_dict['transmitter_type'] in ['hum', 'temp_hum']:
                # Extra humidity is origin 0.
                transmitter_dict['hum'] = upper_byte >> 4

            transmitters.append(transmitter_dict)

        return transmitters

    def getStnCalibration(self):
        """ Get the temperature/humidity/wind calibrations built into the console. """
        (inTemp, inTempComp, outTemp,
         extraTemp1, extraTemp2, extraTemp3, extraTemp4, extraTemp5, extraTemp6, extraTemp7,
         soilTemp1, soilTemp2, soilTemp3, soilTemp4, leafTemp1, leafTemp2, leafTemp3, leafTemp4,
         inHumid, outHumid, extraHumid1, extraHumid2, extraHumid3, extraHumid4, extraHumid5,
         extraHumid6, extraHumid7, wind) = self._getEEPROM_value(0x32, "<27bh")
        # inTempComp is 1's complement of inTemp.
        if inTemp + inTempComp != -1:
            log.error("Inconsistent EEPROM calibration values")
            return None
        # Temperatures are in tenths of a degree F; Humidity in 1 percent.
        return {
            "inTemp": inTemp / 10.0,
            "outTemp": outTemp / 10.0,
            "extraTemp1": extraTemp1 / 10.0,
            "extraTemp2": extraTemp2 / 10.0,
            "extraTemp3": extraTemp3 / 10.0,
            "extraTemp4": extraTemp4 / 10.0,
            "extraTemp5": extraTemp5 / 10.0,
            "extraTemp6": extraTemp6 / 10.0,
            "extraTemp7": extraTemp7 / 10.0,
            "soilTemp1": soilTemp1 / 10.0,
            "soilTemp2": soilTemp2 / 10.0,
            "soilTemp3": soilTemp3 / 10.0,
            "soilTemp4": soilTemp4 / 10.0,
            "leafTemp1": leafTemp1 / 10.0,
            "leafTemp2": leafTemp2 / 10.0,
            "leafTemp3": leafTemp3 / 10.0,
            "leafTemp4": leafTemp4 / 10.0,
            "inHumid": inHumid,
            "outHumid": outHumid,
            "extraHumid1": extraHumid1,
            "extraHumid2": extraHumid2,
            "extraHumid3": extraHumid3,
            "extraHumid4": extraHumid4,
            "extraHumid5": extraHumid5,
            "extraHumid6": extraHumid6,
            "extraHumid7": extraHumid7,
            "wind": wind
            }

    def startLogger(self):
        self.port.send_command(b"START\n")

    def stopLogger(self):
        self.port.send_command(b'STOP\n')

    # ===========================================================================
    #              Davis Vantage utility functions
    # ===========================================================================

    @property
    def hardware_name(self):
        if self.hardware_type == 16:
            if self.model_type == 1:
                return "Vantage Pro"
            else:
                return "Vantage Pro2"
        elif self.hardware_type == 17:
            return "Vantage Vue"
        else:
            raise weewx.UnsupportedFeature("Unknown hardware type %s" % self.hardware_type)

    @property
    def archive_interval(self):
        return self.archive_interval_

    def _determine_hardware(self):
        # Determine the type of hardware:
        for count in range(self.max_tries):
            try:
                if count:
                    self.port.ready_to_retry(self.max_tries)
                self.port.send_data(b"WRD\x12\x4d\n")
                self.hardware_type = self.port.read()[0]
                log.debug("Hardware type is %d", self.hardware_type)
                # 16 = Pro, Pro2, 17 = Vue
                return self.hardware_type
            except ConsoleRefused:
                # An advantage console's refusal: it is not asked again.
                raise
            except weewx.WeeWxIOError as e:
                log.error("_determine_hardware; retry #%d: '%s'", count, e)

        msg = ("Unable to read hardware type. Check for 2nd instance of weewx. "
               "Also, try power cycling. ")
        log.error(msg)
        raise weewx.WeeWxIOError(msg)

    def _setup(self):
        """Retrieve the EEPROM data block from a VP2 and use it to set various properties"""

        self.port.wakeup_console(max_tries=self.max_tries)

        # Get hardware type, if not done yet.
        if self.hardware_type is None:
            self.hardware_type = self._determine_hardware()
            # Overwrite model_type if we have Vantage Vue.
            if self.hardware_type == 17:
                self.model_type = 2

        unit_bits              = self._getEEPROM_value(0x29)[0]
        setup_bits             = self._getEEPROM_value(0x2B)[0]
        self.rain_year_start   = self._getEEPROM_value(0x2C)[0]
        self.archive_interval_ = self._getEEPROM_value(0x2D)[0] * 60
        self.altitude          = self._getEEPROM_value(0x0F, "<h")[0]
        self.altitude_vt       = weewx.units.ValueTuple(self.altitude, "foot", "group_altitude")

        barometer_unit_code   =  unit_bits & 0x03
        temperature_unit_code = (unit_bits & 0x0C) >> 2
        altitude_unit_code    = (unit_bits & 0x10) >> 4
        rain_unit_code        = (unit_bits & 0x20) >> 5
        wind_unit_code        = (unit_bits & 0xC0) >> 6

        self._set_rain_bucket((setup_bits & 0x30) >> 4)

        self.barometer_unit   = VantageNext.barometer_unit_dict[barometer_unit_code]
        self.temperature_unit = VantageNext.temperature_unit_dict[temperature_unit_code]
        self.altitude_unit    = VantageNext.altitude_unit_dict[altitude_unit_code]
        self.rain_unit        = VantageNext.rain_unit_dict[rain_unit_code]
        self.wind_unit        = VantageNext.wind_unit_dict[wind_unit_code]

        # Try to guess the ISS ID for gauging reception strength.  Only
        # channels the console is actually listening to are considered: an
        # unconfigured channel's type nibble can read 0, which decodes as
        # 'iss' (transmitter_type_dict[0]), so a free channel below the real
        # ISS would otherwise win and rxCheckPercent would be gauged against
        # a transmitter that is not the ISS.  The listen bits come from
        # USETX (EEPROM 0x17), which getStnTransmitters has already read.
        if self.iss_id is None:
            stations = self.getStnTransmitters()

            def listening_for(wanted):
                """The channel (origin 1) carrying `wanted`, or None.  The
                list is indexed by channel, so it is never compacted: the
                listen bit is tested in place."""
                for station_id in range(0, 8):
                    station = stations[station_id]
                    if (station['listen'] == 'active'
                            and station['transmitter_type'] == wanted):
                        return station_id + 1  # Origin 1.
                return None

            # Wind retransmitter is the best candidate, then the ISS, and on
            # a Vue a VP2 ISS, which reports as "rain".
            self.iss_id = (listening_for('wind') or listening_for('iss')
                           or listening_for('rain')
                           or 1)  # Pick a reasonable default.

        log.info("ISS ID is %s", self.iss_id)

    # Where the console keeps its wind cup type depends on its firmware.
    # Davis's protocol manual (rev 2.6.0, November 2012) puts it in the two
    # low bits of 0xC3 on a VP2 or a Vue: 1 small, 2 large, 3 other (no speed
    # correction: the sonic anemometer, or a Vue ISS), 0 undefined.  Before
    # that, and always on the original Vantage Pro, it is bit 3 of the setup
    # bits at 0x2B: 0 small, 1 large, and no 'other'.  Firmware that uses
    # 0xC3 does not keep 0x2B's bit in step (consoles on 3.83 and 3.88 read
    # 0xC3 = 3 with 0x2B bit 3 = 1 left set), so reading or writing the wrong
    # one silently does nothing.  Which release moved it is not documented:
    # VP2 firmware went from 1.90 (dated 2009 or 2010, sources differ)
    # straight to 3.00 (July 2012), and the manual first named 0xC3 in
    # November 2012.  So the rule, asked of the console once:
    #
    #   Vantage Vue (hardware type 17)        0xC3
    #   original Vantage Pro (model_type 1)   0x2B, nothing asked
    #   firmware dated (VER) before 2011      0x2B
    #   firmware dated 2013 or later          0xC3
    #   dated 2011 or 2012                    NVER: 3.00 or later 0xC3, else 0x2B
    #
    # The date first because every console answers VER.  NVER only answers
    # on a VP2 from 1.90 and on a Vue, so it settles the two years around
    # 3.00 alone, where every console has it.  A date or version that cannot
    # be read, or a console that does not answer, raises rather than
    # guessing, and the next call asks again.  Asked only by weectl device
    # (--info, --set-wind-cup), never at WeeWX's startup.
    WIND_CUP_OLD_BEFORE = datetime.date(2011, 1, 1)
    WIND_CUP_NEW_FROM = datetime.date(2013, 1, 1)
    WIND_CUP_FIRMWARE = 3.0
    NO_OTHER_WIND_CUP = ("This console's firmware has no 'other' wind cup type, only small (1) "
                         "and large (2): 'other' needs a Vantage Pro2 with firmware 3.00 or "
                         "later.")
    _wind_cup_at = None

    def _wind_cup_offset(self):
        """0xC3 or 0x2B: where this console keeps its wind cup type."""
        if self._wind_cup_at is None:
            if self.hardware_type == 17:
                at = 0xC3
            elif self.model_type == 1:
                at = 0x2B
            else:
                date = firmware_date(self.getFirmwareDate())
                if date < VantageNext.WIND_CUP_OLD_BEFORE:
                    at = 0x2B
                elif date >= VantageNext.WIND_CUP_NEW_FROM:
                    at = 0xC3
                else:
                    version = firmware_version(self.getFirmwareVersion())
                    at = 0xC3 if version >= VantageNext.WIND_CUP_FIRMWARE else 0x2B
            self._wind_cup_at = at
        return self._wind_cup_at

    @property
    def wind_cup_type(self):
        """1 small, 2 large or 3 other, in this driver's codes wherever the
        console keeps it; 0 if 0xC3 holds no type."""
        if self._wind_cup_offset() == 0xC3:
            return self._getEEPROM_value(0xC3)[0] & 0x03
        return ((self._getEEPROM_value(0x2B)[0] & 0x08) >> 3) + 1

    @property
    def wind_cup_size(self):
        return VantageNext.wind_cup_dict.get(self.wind_cup_type, 'unknown')

    @property
    def has_other_wind_cup(self):
        """Whether the console's firmware has the 'other' wind cup type."""
        return self._wind_cup_offset() == 0xC3

    def _getEEPROM_value(self, offset, v_format="B"):
        """Return a list of values from the EEPROM starting at a specified offset, using a
        specified format"""

        nbytes = struct.calcsize(v_format)
        # Don't bother waking up the console for the first try. It's probably
        # already awake from opening the port. However, if we fail, then do a
        # wake-up.
        firsttime = True

        command = b"EEBRD %X %X\n" % (offset, nbytes)
        for unused_count in range(self.max_tries):
            try:
                if not firsttime:
                    self.port.wakeup_console(max_tries=self.max_tries)
                firsttime = False
                self.port.send_data(command)
                _buffer = self.port.get_data_with_crc16(nbytes + 2, max_tries=1)
                _value = struct.unpack(v_format, _buffer[:-2])
                return _value
            except ConsoleRefused:
                # An advantage console's refusal: it is not asked again.
                raise
            except weewx.WeeWxIOError:
                continue

        msg = "While getting EEPROM data value at address 0x%X" % offset
        log.error(msg)
        raise weewx.RetriesExceeded(msg)

    @staticmethod
    def _connection_type(vp_dict):
        """'type' in weewx.conf, 'connection_type' as a keyword argument;
        'serial' if neither is given."""
        return vp_dict.get('type', vp_dict.get('connection_type', 'serial')).lower()

    @staticmethod
    def _port_factory(vp_dict):
        """Produce a serial, ethernet or advantage port object, logging its options"""

        configured = float(vp_dict.get('timeout', MIN_READ_TIMEOUT))
        timeout = max(configured, MIN_READ_TIMEOUT)
        wait_before_retry = float(vp_dict.get('wait_before_retry', 1.2))
        command_delay = float(vp_dict.get('command_delay', 0.5))

        connection_type = VantageNext._connection_type(vp_dict)

        given = any(key in vp_dict for key in ('type', 'connection_type'))
        VantageNext._log_option(vp_dict, 'type', connection_type,
                                'weewx.conf' if given else 'default')
        if connection_type == "serial":
            port = vp_dict['port']
            baudrate = int(vp_dict.get('baudrate', 19200))
            VantageNext._log_option(vp_dict, 'port', port)
            VantageNext._log_option(vp_dict, 'baudrate', baudrate)
            wrapper = SerialWrapper(port, baudrate, timeout,
                                    wait_before_retry, command_delay)
        elif connection_type == "ethernet":
            hostname = vp_dict['host']
            tcp_port = int(vp_dict.get('tcp_port', 22222))
            tcp_send_delay = float(vp_dict.get('tcp_send_delay', 0.5))
            VantageNext._log_option(vp_dict, 'host', hostname)
            VantageNext._log_option(vp_dict, 'tcp_port', tcp_port)
            VantageNext._log_option(vp_dict, 'tcp_send_delay', '%s s' % tcp_send_delay)
            wrapper = EthernetWrapper(hostname, tcp_port, timeout, tcp_send_delay,
                                      wait_before_retry, command_delay)
        elif connection_type == "advantage":
            hostname = vp_dict['host']
            tcp_port = int(vp_dict.get('tcp_port', 22222))
            VantageNext._log_option(vp_dict, 'host', hostname)
            VantageNext._log_option(vp_dict, 'tcp_port', tcp_port)
            if 'tcp_send_delay' in vp_dict:
                # Not obsolete: it belongs to the other type (a station moved
                # from type = ethernet has it).  One ordinary line, no warning.
                log.info('%-19s: not used with type = advantage', 'tcp_send_delay')
            if 'command_delay' in vp_dict:
                # Nor is this: every reply on this connection is read to its
                # end, however long it takes to come.
                log.info('%-19s: not used with type = advantage', 'command_delay')
            loop_request_set = 'loop_request' in vp_dict
            second_host = vp_dict.get('second_host')
            second_port = int(vp_dict.get('second_tcp_port', 22222))
            if second_host and (second_host, second_port) == (hostname, tcp_port):
                log.error('%-19s: not used: it is the console host names', 'second_host')
                second_host = None
            if second_host:
                second_inside = to_bool(vp_dict.get('second_inside', False))
                VantageNext._log_option(vp_dict, 'second_host', second_host)
                VantageNext._log_option(vp_dict, 'second_tcp_port', second_port)
                VantageNext._log_option(vp_dict, 'second_inside', second_inside)
                wrapper = AdvantagePair(_Console(hostname, tcp_port),
                                        _Console(second_host, second_port), second_inside,
                                        timeout, wait_before_retry, command_delay,
                                        loop_request_set=loop_request_set)
            else:
                wrapper = AdvantageWrapper(hostname, tcp_port, timeout,
                                           wait_before_retry, command_delay,
                                           loop_request_set=loop_request_set)
        else:
            raise weewx.UnsupportedFeature(connection_type)
        if connection_type != 'advantage':
            for option in SECOND_OPTIONS:
                if option in vp_dict:
                    log.info('%-19s: not used with type = %s', option, connection_type)
        if timeout == configured:
            VantageNext._log_option(vp_dict, 'timeout', '%s s' % timeout)
        else:
            # One floor for every type (see MIN_READ_TIMEOUT).
            VantageNext._log_option(vp_dict, 'timeout', '%s s' % timeout,
                                    "weewx.conf says %s s; raised to %s s, the least a read "
                                    "waits with this driver" % (configured, MIN_READ_TIMEOUT))
        VantageNext._log_option(vp_dict, 'wait_before_retry', '%s s' % wait_before_retry)
        if connection_type != "advantage":
            VantageNext._log_option(vp_dict, 'command_delay', '%s s' % command_delay)
        return wrapper

    @staticmethod
    def _log_option(vp_dict, name, value, source=None):
        """Log an option at startup: the value the driver uses, and where it came
        from (weewx.conf, or the default)."""
        if source is None:
            source = 'weewx.conf' if name in vp_dict else 'default'
        log.info('%-19s: %s (%s)', name, value, source)

    def _unpackLoopPacket(self, raw_loop_buffer, stamp=None, rain=True):
        """Decode a raw Davis LOOP packet, returning the results as a dictionary in physical units.

        Args:
            raw_loop_buffer(bytearray): The loop packet data buffer, passed in as a byte array
            stamp(int|None): The console's own time for the packet, an epoch
                (an advantage console): used as it is, nothing added and
                nothing rounded.  None: the host's time now.
            rain(bool): Work out the rain since the last packet (_add_rain).
                False for one half of a combined frame, whose rain is
                worked out once, after both halves are decoded.

        Returns:
            dict: The key will be an observation type, the value will be the observation
                in physical units.
        """

        # Get the packet type. It's in byte 4.
        packet_type = raw_loop_buffer[4]
        if packet_type == 0:
            loop_struct = loop1_struct
            loop_types = loop1_types
        elif packet_type == 1:
            loop_struct = loop2_struct
            loop_types = loop2_types
        else:
            raise weewx.WeeWxIOError("Unknown LOOP packet type %s" % packet_type)

        # Unpack the data, using the appropriate compiled stuct.Struct buffer.
        # The result will be a long tuple with just the raw values from the console.
        data_tuple = loop_struct.unpack(raw_loop_buffer)

        # Combine it with the data types. The result will be a long iterable of 2-way
        # tuples: (type, raw-value)
        raw_loop_tuples = zip(loop_types, data_tuple)

        # Convert to a dictionary:
        raw_loop_packet = dict(raw_loop_tuples)
        # Add the bucket type. It's needed to decode rain bucket tips.
        raw_loop_packet['bucket_type'] = self.rain_bucket_type

        loop_packet = {
            'dateTime': int(time.time() + 0.5) if stamp is None else stamp,
            'usUnits': weewx.US
        }
        # Now we need to map the raw values to physical units.
        for _type in raw_loop_packet:
            if _type in extra_sensors and self.hardware_type == 17:
                # Vantage Vues do not support extra sensors. Skip them.
                continue
            # Get the mapping function for this type. If there is
            # no such function, supply a lambda function that returns None
            func = _loop_map.get(_type, lambda p, k: None)
            # Apply the function
            val = func(raw_loop_packet, _type)
            # Ignore None values:
            if val is not None:
                loop_packet[_type] = val

        # Adjust sunrise and sunset.  A stamp is the console's own time, and
        # a frame stamped exactly at local midnight is the last of the day
        # before, as an archive record stamped midnight is: its sunrise and
        # sunset are that day's (the console works out the new day's after
        # it).  The host's time for a Davis packet is when it was read, and
        # says nothing so exact.
        if stamp is None:
            start_of_day = weeutil.weeutil.startOfDay(loop_packet['dateTime'])
        else:
            start_of_day = weeutil.weeutil.startOfArchiveDay(stamp)
        if 'sunrise' in loop_packet:
            loop_packet['sunrise'] += start_of_day
        if 'sunset' in loop_packet:
            loop_packet['sunset'] += start_of_day

        if rain:
            self._add_rain(loop_packet)
        return loop_packet

    def _add_rain(self, loop_packet):
        """Put the rain since the last packet in a LOOP packet."""
        # Because the Davis stations do not offer bucket tips in LOOP data, we
        # must calculate it by looking for changes in rain totals. This won't
        # work for the very first rain packet.
        # dayRain can be absent (dashed 0xFFFF decodes to None, which is skipped
        # above); keep the old baseline so the next good packet picks up any rain
        # that fell in the gap.
        day_rain = loop_packet.get('dayRain')
        loop_packet['rain'] = weewx.wxformulas.calculate_delta(day_rain, self.save_day_rain)
        if day_rain is not None:
            self.save_day_rain = day_rain

    @staticmethod
    def adjust_for_dst(now, dateTime, shift):
        """Correct dateTime if it is off from now by the time change's shift
        (as returned by inTimeChangeWindow: the shift magnitude in seconds
        while inside a window, else None -- 3600 almost everywhere, 1800 on
        Lord Howe Island)."""
        log.debug('adjust_for_dst: now: %r, now.timestamp(): %r, dateTime: %r, shift: %r' % (now, now.timestamp(), dateTime, shift))
        # dateTime is None for a corrupt archive record; the caller handles it.
        if shift and dateTime is not None:
            curframe = inspect.currentframe()
            calframe = inspect.getouterframes(curframe, 2)
            caller = calframe[1][3]
            time_error = dateTime - now.timestamp()
            # Check for ahead by the shift.
            if time_error > shift - 20 and time_error < shift + 20:
                log.info('DST adjustment: subtracted %d seconds; caller: %s' % (shift, caller))
                return dateTime - shift
            # Check for behind by the shift.
            elif time_error > -shift - 20 and time_error < -shift + 20:
                log.info('DST adjustment: added %d seconds; caller: %s' % (shift, caller))
                return dateTime + shift
        return dateTime

    def _unpackArchivePacket(self, raw_archive_buffer, stamp=None, interval_secs=None,
                             iss_secs=None):
        """Decode a Davis archive packet, returning the results as a dictionary.

        raw_archive_buffer: The archive record data buffer, passed in as
        a string (Python 2), or a byte array (Python 3).

        stamp: The console's own time for the record, an epoch (an advantage
        console).  It is the record's time: the date and time fields and the
        time change windows are not consulted.  None: from those fields.

        interval_secs: The length of the record's own interval in seconds (an
        advantage console's protocol 3).  None: the station's archive interval.

        iss_secs: The seconds the record's wind samples were due over (an
        advantage console's protocol 3: the ISS's listening time, or 0 for
        its dash).  rxCheckPercent is worked out against the packets due in
        them, and left out when that is less than one packet.  None: against
        a whole interval's packets.

        returns:

        A dictionary. The key will be an observation type, the value will be
        the observation in physical units."""

        # Get the record type. It's in byte 42.
        record_type = raw_archive_buffer[42]

        if record_type == 0xff:
            # Rev A packet type:
            rec_struct = rec_A_struct
            rec_types = rec_types_A
        elif record_type == 0x00:
            # Rev B packet type:
            rec_struct = rec_B_struct
            rec_types = rec_types_B
        else:
            raise weewx.UnknownArchiveType("Unknown archive type = 0x%x" % (record_type,))

        data_tuple = rec_struct.unpack(raw_archive_buffer)

        raw_archive_record = dict(zip(rec_types, data_tuple))
        raw_archive_record['bucket_type'] = self.rain_bucket_type

        archive_record = {
            'dateTime': stamp,
            'usUnits': weewx.US,
            # Divide archive interval by 60 to keep consistent with wview
            'interval': int((self.archive_interval if interval_secs is None
                             else interval_secs) // 60),
        }
        if stamp is None:
            archive_record['dateTime'] = _archive_datetime(raw_archive_record['date_stamp'],
                                                           raw_archive_record['time_stamp'])
            # If inside the time change window, we could misinterpret the console
            # time by 1 hour.  Check for that and adjust as necessary.
            now = datetime.datetime.now()
            archive_record['dateTime'] = VantageNext.adjust_for_dst(
                    now, archive_record['dateTime'], VantageNext.inTimeChangeWindow(self.time_change_windows, now))

        if iss_secs is None:
            archive_record['rxCheckPercent'] = _rxcheck(self.model_type,
                                                        archive_record['interval'],
                                                        self.iss_id,
                                                        raw_archive_record['wind_samples'])
        else:
            # Against the packets due in the time the console says they were
            # due over, when at least one was: see "An advantage console".
            _due = _packets_due(self.model_type, iss_secs / 60.0, self.iss_id)
            if _due is not None and _due >= 1.0:
                archive_record['rxCheckPercent'] = _rxcheck(self.model_type,
                                                            iss_secs / 60.0,
                                                            self.iss_id,
                                                            raw_archive_record['wind_samples'])

        for _type in raw_archive_record:
            if _type in extra_sensors and self.hardware_type == 17:
                # Vantage Vues do not support extra sensors. Skip them.
                continue
            # Get the mapping function for this type. If there is no such
            # function, supply a lambda function that will just return None
            func = _archive_map.get(_type, lambda p, k: None)
            # Call the function:
            val = func(raw_archive_record, _type)
            # Skip all null values
            if val is not None:
                archive_record[_type] = val

        return archive_record

# ===============================================================================
#                                 LOOP packet
# ===============================================================================


# A list of all the types held in a Vantage LOOP packet in their native order.
loop1_schema = [
    ('loop',              '3s'), ('rev_type',           'b'), ('packet_type',        'B'),
    ('next_record',        'H'), ('barometer',          'H'), ('inTemp',             'h'),
    ('inHumidity',         'B'), ('outTemp',            'h'), ('windSpeed',          'B'),
    ('windSpeed10',        'B'), ('windDir',            'H'), ('extraTemp1',         'B'),
    ('extraTemp2',         'B'), ('extraTemp3',         'B'), ('extraTemp4',         'B'),
    ('extraTemp5',         'B'), ('extraTemp6',         'B'), ('extraTemp7',         'B'),
    ('soilTemp1',          'B'), ('soilTemp2',          'B'), ('soilTemp3',          'B'),
    ('soilTemp4',          'B'), ('leafTemp1',          'B'), ('leafTemp2',          'B'),
    ('leafTemp3',          'B'), ('leafTemp4',          'B'), ('outHumidity',        'B'),
    ('extraHumid1',        'B'), ('extraHumid2',        'B'), ('extraHumid3',        'B'),
    ('extraHumid4',        'B'), ('extraHumid5',        'B'), ('extraHumid6',        'B'),
    ('extraHumid7',        'B'), ('rainRate',           'H'), ('UV',                 'B'),
    ('radiation',          'H'), ('stormRain',          'H'), ('stormStart',         'H'),
    ('dayRain',            'H'), ('monthRain',          'H'), ('yearRain',           'H'),
    ('dayET',              'H'), ('monthET',            'H'), ('yearET',             'H'),
    ('soilMoist1',         'B'), ('soilMoist2',         'B'), ('soilMoist3',         'B'),
    ('soilMoist4',         'B'), ('leafWet1',           'B'), ('leafWet2',           'B'),
    ('leafWet3',           'B'), ('leafWet4',           'B'), ('insideAlarm',        'B'),
    ('rainAlarm',          'B'), ('outsideAlarm1',      'B'), ('outsideAlarm2',      'B'),
    ('extraAlarm1',        'B'), ('extraAlarm2',        'B'), ('extraAlarm3',        'B'),
    ('extraAlarm4',        'B'), ('extraAlarm5',        'B'), ('extraAlarm6',        'B'),
    ('extraAlarm7',        'B'), ('extraAlarm8',        'B'), ('soilLeafAlarm1',     'B'),
    ('soilLeafAlarm2',     'B'), ('soilLeafAlarm3',     'B'), ('soilLeafAlarm4',     'B'),
    ('txBatteryStatus',    'B'), ('consBatteryVoltage', 'H'), ('forecastIcon',       'B'),
    ('forecastRule',       'B'), ('sunrise',            'H'), ('sunset',             'H')
]


loop2_schema = [
    ('loop',              '3s'), ('trendIcon',          'b'), ('packet_type',        'B'),
    ('_unused',            'H'), ('barometer',          'H'), ('inTemp',             'h'),
    ('inHumidity',         'B'), ('outTemp',            'h'), ('windSpeed',          'B'),
    ('_unused',            'B'), ('windDir',            'H'), ('windSpeed10',        'H'),
    ('windSpeed2',         'H'), ('windGust10',         'H'), ('windGustDir10',      'H'),
    ('_unused',            'H'), ('_unused',            'H'), ('dewpoint',           'h'),
    ('_unused',            'B'), ('outHumidity',        'B'), ('_unused',            'B'),
    ('heatindex',          'h'), ('windchill',          'h'), ('THSW',               'h'),
    ('rainRate',           'H'), ('UV',                 'B'), ('radiation',          'H'),
    ('stormRain',          'H'), ('stormStart',         'H'), ('dayRain',            'H'),
    ('rain15',             'H'), ('hourRain',           'H'), ('dayET',              'H'),
    ('rain24',             'H'), ('bar_reduction',      'B'), ('bar_offset',         'h'),
    ('bar_calibration',    'h'), ('pressure_raw',       'H'), ('pressure',           'H'),
    ('altimeter',          'H'), ('_unused',            'B'), ('_unused',            'B'),
    ('_unused_graph',      'B'), ('_unused_graph',      'B'), ('_unused_graph',      'B'),
    ('_unused_graph',      'B'), ('_unused_graph',      'B'), ('_unused_graph',      'B'),
    ('_unused_graph',      'B'), ('_unused_graph',      'B'), ('_unused_graph',      'B'),
    ('_unused_graph',      'B'), ('_unused',            'H'), ('_unused',            'H'),
    ('_unused',            'H'), ('_unused',            'H'), ('_unused',            'H'),
    ('_unused',            'H')
]

# Extract the types and struct.Struct formats for the two types of LOOP packets
loop1_types, loop1_code = list(zip(*loop1_schema))
loop1_struct = struct.Struct('<' + ''.join(loop1_code))
loop2_types, loop2_code = list(zip(*loop2_schema))
loop2_struct = struct.Struct('<' + ''.join(loop2_code))
# The fields a LOOP2 packet carries: in a combined frame its reading of each
# is the one taken (AdvantageProtocol._unpack_combined).
loop2_fields = frozenset(loop2_types)

# ===============================================================================
#                              archive packet
# ===============================================================================

rec_A_schema =[
    ('date_stamp',              'H'), ('time_stamp',    'H'), ('outTemp',    'h'),
    ('highOutTemp',             'h'), ('lowOutTemp',    'h'), ('rain',       'H'),
    ('rainRate',                'H'), ('barometer',     'H'), ('radiation',  'H'),
    ('wind_samples',            'H'), ('inTemp',        'h'), ('inHumidity', 'B'),
    ('outHumidity',             'B'), ('windSpeed',     'B'), ('windGust',   'B'),
    ('windGustDir',             'B'), ('windDir',       'B'), ('UV',         'B'),
    ('ET',                      'B'), ('invalid_data',  'B'), ('soilMoist1', 'B'),
    ('soilMoist2',              'B'), ('soilMoist3',    'B'), ('soilMoist4', 'B'),
    ('soilTemp1',               'B'), ('soilTemp2',     'B'), ('soilTemp3',  'B'),
    ('soilTemp4',               'B'), ('leafWet1',      'B'), ('leafWet2',   'B'),
    ('leafWet3',                'B'), ('leafWet4',      'B'), ('extraTemp1', 'B'),
    ('extraTemp2',              'B'), ('extraHumid1',   'B'), ('extraHumid2','B'),
    ('readClosed',              'H'), ('readOpened',    'H'), ('unused',     'B')
]

rec_B_schema = [
    ('date_stamp',             'H'), ('time_stamp',    'H'), ('outTemp',    'h'),
    ('highOutTemp',            'h'), ('lowOutTemp',    'h'), ('rain',       'H'),
    ('rainRate',               'H'), ('barometer',     'H'), ('radiation',  'H'),
    ('wind_samples',           'H'), ('inTemp',        'h'), ('inHumidity', 'B'),
    ('outHumidity',            'B'), ('windSpeed',     'B'), ('windGust',   'B'),
    ('windGustDir',            'B'), ('windDir',       'B'), ('UV',         'B'),
    ('ET',                     'B'), ('highRadiation', 'H'), ('highUV',     'B'),
    ('forecastRule',           'B'), ('leafTemp1',     'B'), ('leafTemp2',  'B'),
    ('leafWet1',               'B'), ('leafWet2',      'B'), ('soilTemp1',  'B'),
    ('soilTemp2',              'B'), ('soilTemp3',     'B'), ('soilTemp4',  'B'),
    ('download_record_type',   'B'), ('extraHumid1',   'B'), ('extraHumid2','B'),
    ('extraTemp1',             'B'), ('extraTemp2',    'B'), ('extraTemp3', 'B'),
    ('soilMoist1',             'B'), ('soilMoist2',    'B'), ('soilMoist3', 'B'),
    ('soilMoist4',             'B')
]

# Extract the types and struct.Struct formats for the two types of archive packets:
rec_types_A, fmt_A = list(zip(*rec_A_schema))
rec_types_B, fmt_B = list(zip(*rec_B_schema))
rec_A_struct = struct.Struct('<' + ''.join(fmt_A))
rec_B_struct = struct.Struct('<' + ''.join(fmt_B))

# These are extra sensors, not found on the Vues.
extra_sensors = {
    'leafTemp1', 'leafTemp2', 'leafWet1', 'leafWet2',
    'soilTemp1', 'soilTemp2', 'soilTemp3', 'soilTemp4',
    'extraHumid1', 'extraHumid2', 'extraTemp1', 'extraTemp2', 'extraTemp3',
    'soilMoist1', 'soilMoist2', 'soilMoist3', 'soilMoist4'
}


# ===============================================================================
#                 The finer values of an advantage console's protocol 2
# ===============================================================================

# A block of an advantage console's protocol 2 follows the Davis bytes in a
# LOOP frame (52 bytes, at 198) and in an archive record (24 bytes, at 52):
# signed, low byte first, each field's dash the largest value of its size.
# Each value replaces the Davis one of the same name; a dash removes it.
# Protocol 8's extras block in a record (18 bytes, at 146) is one more: the
# extra stations a Davis record has no room for.
# Protocol 5's radiation and UV are decoded by the same functions, and there
# a dash leaves the Davis value (_means_block, _unpack_combined).

def _block_tenths(raw):
    return raw / 10.0 if raw != 0x7fff else None


def _block_hundredths(raw):
    return raw / 100.0 if raw != 0x7fff else None


def _means_field_allowed(raw):
    # A protocol 5 radiation or UV field as the console sends it: a dash, or
    # held to 0 to 32,766.
    return raw == 0x7fff or 0 <= raw <= 32766


def _block_ten_thousandths(raw):
    return raw / 10000.0 if raw != 0x7fffffff else None


def _block_degrees(raw):
    # Whole degrees, 1 to 360 with north as 360, as a LOOP packet's.
    return (float(raw) if raw != 360 else 0.0) if 1 <= raw <= 360 else None


class _Block:
    def __init__(self, fields):
        self.names = [name for name, fmt, decode in fields]
        self.decoders = [decode for name, fmt, decode in fields]
        self.struct = struct.Struct('<' + ''.join(fmt for name, fmt, decode in fields))


loop_block = _Block(
    [('outHumidity', 'h', _block_tenths), ('inHumidity', 'h', _block_tenths)]
    + [('extraTemp%d' % n, 'h', _block_tenths) for n in range(1, 8)]
    + [('extraHumid%d' % n, 'h', _block_tenths) for n in range(1, 8)]
    + [(name, 'h', _block_tenths) for name in ('dewpoint', 'heatindex', 'windchill', 'THSW')]
    + [(name, 'i', _block_ten_thousandths) for name in ('barometer', 'pressure', 'altimeter')])

record_block = _Block(
    [('outHumidity', 'h', _block_tenths), ('inHumidity', 'h', _block_tenths)]
    + [('extraTemp%d' % n, 'h', _block_tenths) for n in range(1, 4)]
    + [('extraHumid%d' % n, 'h', _block_tenths) for n in range(1, 3)]
    + [('windSpeed', 'h', _block_tenths), ('windGustDir', 'h', _block_degrees),
       ('windDir', 'h', _block_degrees), ('barometer', 'i', _block_ten_thousandths)])

extras_block = _Block(
    [('extraTemp%d' % n, 'h', _block_tenths) for n in range(4, 8)]
    + [('extraHumid%d' % n, 'h', _block_tenths) for n in range(3, 8)])


def _apply_block(packet, data, block, hardware_type):
    """Put a block's values in a decoded packet or record, in place of the
    Davis ones; a dash removes the field.  On a Vue the extra sensors are
    skipped, as the Davis decoding skips them."""
    for name, decode, raw in zip(block.names, block.decoders, block.struct.unpack(data)):
        if name in extra_sensors and hardware_type == 17:
            continue
        value = decode(raw)
        if value is None:
            packet.pop(name, None)
        else:
            packet[name] = value


def _packets_due(model_type, interval, iss_id):
    """The wind packets an ISS sends in an interval given in minutes (not
    always a whole number of them), or None for a model with no formula.

    Ref: Vantage Serial Protocol doc, V2.1.0, released 25-Jan-05; p42"""
    # The formula for the expected # of packets varies with model number.
    if model_type == 1:
        return float(interval * 60) / (2.5 + (iss_id - 1) / 16.0) - \
               float(interval * 60) / (50.0 + (iss_id - 1) * 1.25)
    elif model_type == 2:
        return 960.0 * interval / float(41 + iss_id - 1)
    return None


def _rxcheck(model_type, interval, iss_id, number_of_wind_samples):
    """Gives an estimate of the fraction of packets received."""
    _expected_packets = _packets_due(model_type, interval, iss_id)
    if _expected_packets is None:
        return None
    _frac = number_of_wind_samples * 100.0 / _expected_packets
    if _frac > 100.0:
        _frac = 100.0
    return _frac


# ===============================================================================
#                      Decoding routines
# ===============================================================================


def _archive_datetime(datestamp, timestamp):
    """Returns the epoch time of the archive packet."""
    try:
        # Construct a time tuple from Davis time. Unfortunately, as timestamps come
        # off the Vantage logger, there is no way of telling whether DST is
        # in effect. So, have the operating system guess by using a '-1' in the last
        # position of the time tuple. It's the best we can do...
        time_tuple = (((0xfe00 & datestamp) >> 9) + 2000, # year
                      (0x01e0 & datestamp) >> 5,          # month
                      (0x001f & datestamp),               # day
                      timestamp // 100,                   # hour
                      timestamp % 100,                    # minute
                      0,                                  # second
                      0, 0, -1)                           # have OS guess DST
        # Convert to epoch time:
        ts = int(time.mktime(time_tuple))
    except (OverflowError, ValueError, TypeError):
        ts = None
    return ts


def _loop_date(p, k):
    """Returns the epoch time stamp of a time encoded in the LOOP packet,
    which, for some reason, uses a different encoding scheme than the archive packet.
    Also, the Davis documentation isn't clear whether "bit 0" refers to the least-significant
    bit, or the most-significant bit. I'm assuming the former, which is the usual
    in little-endian machines."""
    v = p[k]
    if v == 0xffff:
        return None
    time_tuple = ((0x007f & v) + 2000,  # year
                  (0xf000 & v) >> 12,   # month
                  (0x0f80 & v) >>  7,   # day
                  0, 0, 0,              # h, m, s
                  0, 0, -1)
    # Convert to epoch time:
    try:
        ts = int(time.mktime(time_tuple))
    except (OverflowError, ValueError):
        ts = None
    return ts


def _decode_rain(p, k):
    # The Davis documentation makes no mention that rain can have a "dash" value,
    # but we've seen them. Detect them.
    if p[k] == 0xFFFF:
        return None
    return _rain_inches(p[k], p['bucket_type'])


def _rain_inches(clicks, bucket_type):
    """A count of the rain collector's clicks, which is no dash, in inches."""
    if bucket_type == 0:
        # 0.01 inch bucket
        return clicks / 100.0
    elif bucket_type == 1:
        # 0.2 mm bucket
        return clicks * 0.0078740157
    elif bucket_type == 2:
        # 0.1 mm bucket
        return clicks * 0.00393700787
    # Any other code has no collector: no rain, and nothing said here, for
    # every rain value of every packet (VantageNext._set_rain_bucket says it).
    return None


def _decode_windSpeed_H(p, k):
    """Decode 10-min average wind speed. It is encoded slightly
    differently between type 0 and type 1 LOOP packets."""
    if p['packet_type'] == 0:
        return float(p[k]) if p[k] != 0xff else None
    elif p['packet_type'] == 1:
        # LOOP2 dashes these as 0x7FFF while the console has no wind average
        # (no ISS set up, and for about a minute after it is found); 0xFFFF is
        # dashed too.
        return float(p[k]) / 10.0 if p[k] not in (0x7fff, 0xffff) else None
    else:
        log.warning("Unknown LOOP packet type %s" % p['packet_type'])


# This dictionary maps a type key to a function. The function should be able to
# decode a sensor value held in the LOOP packet in the internal, Davis form into US
# units and return it.
# NB: 5/28/2022. In a private email with Davis support, they say that leafWet3 and leafWet4 should
# always be ignored. They are not supported.
_loop_map = {
    'altimeter'       : lambda p, k: float(p[k]) / 1000.0 if p[k] else None,
    'bar_calibration' : lambda p, k: float(p[k]) / 1000.0 if p[k] else None,
    'bar_offset'      : lambda p, k: float(p[k]) / 1000.0 if p[k] else None,
    'bar_reduction'   : lambda p, k: p[k],
    'barometer'       : lambda p, k: float(p[k]) / 1000.0 if p[k] else None,
    'consBatteryVoltage': lambda p, k: float((p[k] * 300) >> 9) / 100.0,
    'dayET'           : lambda p, k: float(p[k]) / 1000.0,
    'dayRain'         : _decode_rain,
    # dewpoint/heatindex/windchill/THSW are signed whole degrees F; the LOOP2
    # dash value is exactly 255 (per the Davis spec), so -1 F must decode.
    'dewpoint'        : lambda p, k: float(p[k]) if p[k] != 255 else None,
    'extraAlarm1'     : lambda p, k: p[k],
    'extraAlarm2'     : lambda p, k: p[k],
    'extraAlarm3'     : lambda p, k: p[k],
    'extraAlarm4'     : lambda p, k: p[k],
    'extraAlarm5'     : lambda p, k: p[k],
    'extraAlarm6'     : lambda p, k: p[k],
    'extraAlarm7'     : lambda p, k: p[k],
    'extraAlarm8'     : lambda p, k: p[k],
    'extraHumid1'     : lambda p, k: float(p[k]) if p[k] != 0xff else None,
    'extraHumid2'     : lambda p, k: float(p[k]) if p[k] != 0xff else None,
    'extraHumid3'     : lambda p, k: float(p[k]) if p[k] != 0xff else None,
    'extraHumid4'     : lambda p, k: float(p[k]) if p[k] != 0xff else None,
    'extraHumid5'     : lambda p, k: float(p[k]) if p[k] != 0xff else None,
    'extraHumid6'     : lambda p, k: float(p[k]) if p[k] != 0xff else None,
    'extraHumid7'     : lambda p, k: float(p[k]) if p[k] != 0xff else None,
    'extraTemp1'      : lambda p, k: float(p[k] - 90) if p[k] != 0xff else None,
    'extraTemp2'      : lambda p, k: float(p[k] - 90) if p[k] != 0xff else None,
    'extraTemp3'      : lambda p, k: float(p[k] - 90) if p[k] != 0xff else None,
    'extraTemp4'      : lambda p, k: float(p[k] - 90) if p[k] != 0xff else None,
    'extraTemp5'      : lambda p, k: float(p[k] - 90) if p[k] != 0xff else None,
    'extraTemp6'      : lambda p, k: float(p[k] - 90) if p[k] != 0xff else None,
    'extraTemp7'      : lambda p, k: float(p[k] - 90) if p[k] != 0xff else None,
    'forecastIcon'    : lambda p, k: p[k],
    'forecastRule'    : lambda p, k: p[k],
    'heatindex'       : lambda p, k: float(p[k]) if p[k] != 255 else None,
    'hourRain'        : _decode_rain,
    'inHumidity'      : lambda p, k: float(p[k]) if p[k] != 0xff else None,
    'insideAlarm'     : lambda p, k: p[k],
    'inTemp'          : lambda p, k: float(p[k]) / 10.0 if p[k] != 0x7fff else None,
    'leafTemp1'       : lambda p, k: float(p[k] - 90) if p[k] != 0xff else None,
    'leafTemp2'       : lambda p, k: float(p[k] - 90) if p[k] != 0xff else None,
    'leafTemp3'       : lambda p, k: float(p[k] - 90) if p[k] != 0xff else None,
    'leafTemp4'       : lambda p, k: float(p[k] - 90) if p[k] != 0xff else None,
    'leafWet1'        : lambda p, k: float(p[k]) if p[k] != 0xff else None,
    'leafWet2'        : lambda p, k: float(p[k]) if p[k] != 0xff else None,
    'leafWet3'        : lambda p, k: None,  # Vantage supports only 2 leaf wetness sensors
    'leafWet4'        : lambda p, k: None,
    'monthET'         : lambda p, k: float(p[k]) / 100.0,
    'monthRain'       : _decode_rain,
    'outHumidity'     : lambda p, k: float(p[k]) if p[k] != 0xff else None,
    'outsideAlarm1'   : lambda p, k: p[k],
    'outsideAlarm2'   : lambda p, k: p[k],
    'outTemp'         : lambda p, k: float(p[k]) / 10.0 if p[k] != 0x7fff else None,
    'pressure'        : lambda p, k: float(p[k]) / 1000.0 if p[k] else None,
    'pressure_raw'    : lambda p, k: float(p[k]) / 1000.0 if p[k] else None,
    'radiation'       : lambda p, k: float(p[k]) if p[k] != 0x7fff else None,
    'rain15'          : _decode_rain,
    'rain24'          : _decode_rain,
    'rainAlarm'       : lambda p, k: p[k],
    'rainRate'        : _decode_rain,
    'soilLeafAlarm1'  : lambda p, k: p[k],
    'soilLeafAlarm2'  : lambda p, k: p[k],
    'soilLeafAlarm3'  : lambda p, k: p[k],
    'soilLeafAlarm4'  : lambda p, k: p[k],
    'soilMoist1'      : lambda p, k: float(p[k]) if p[k] != 0xff else None,
    'soilMoist2'      : lambda p, k: float(p[k]) if p[k] != 0xff else None,
    'soilMoist3'      : lambda p, k: float(p[k]) if p[k] != 0xff else None,
    'soilMoist4'      : lambda p, k: float(p[k]) if p[k] != 0xff else None,
    'soilTemp1'       : lambda p, k: float(p[k] - 90) if p[k] != 0xff else None,
    'soilTemp2'       : lambda p, k: float(p[k] - 90) if p[k] != 0xff else None,
    'soilTemp3'       : lambda p, k: float(p[k] - 90) if p[k] != 0xff else None,
    'soilTemp4'       : lambda p, k: float(p[k] - 90) if p[k] != 0xff else None,
    'stormRain'       : _decode_rain,
    'stormStart'      : _loop_date,
    # Sunrise and sunset are hours * 100 + minutes.  A console sends 0xFFFF for
    # one the day does not have, near the poles, and an advantage console for
    # both until its latitude and longitude are entered.
    'sunrise'         : lambda p, k: 3600 * (p[k] // 100) + 60 * (p[k] % 100) if p[k] != 0xffff else None,
    'sunset'          : lambda p, k: 3600 * (p[k] // 100) + 60 * (p[k] % 100) if p[k] != 0xffff else None,
    'THSW'            : lambda p, k: float(p[k]) if p[k] != 255 else None,
    'trendIcon'       : lambda p, k: p[k],
    'txBatteryStatus' : lambda p, k: int(p[k]),
    'UV'              : lambda p, k: float(p[k]) / 10.0 if p[k] != 0xff else None,
    'windchill'       : lambda p, k: float(p[k]) if p[k] != 255 else None,
    # A wind direction (windDir, windGustDir10) is 1-360, 360 being north;
    # anything else is no reading.  0 and 0x7FFF are the dashes, and a console
    # with no ISS set up, and briefly after it finds one, sends 0xFFFF for
    # windGustDir10.
    'windDir'         : lambda p, k: (float(p[k]) if p[k] != 360 else 0) if 1 <= p[k] <= 360 else None,
    # windGust10 is a 16-bit field in whole mph (the Davis doc's 0.1 mph claim
    # is wrong).  A console with no ISS set up sends 0x00FF; 0xFFFF is dashed
    # too, like the LOOP2 wind averages.
    'windGust10'      : lambda p, k: float(p[k]) if p[k] not in (0xff, 0xffff) else None,
    'windGustDir10'   : lambda p, k: (float(p[k]) if p[k] != 360 else 0) if 1 <= p[k] <= 360 else None,
    'windSpeed'       : lambda p, k: float(p[k]) if p[k] != 0xff else None,
    'windSpeed10'     : _decode_windSpeed_H,
    'windSpeed2'      : _decode_windSpeed_H,
    'yearET'          : lambda p, k: float(p[k]) / 100.0,
    'yearRain'        : _decode_rain,
}

# This dictionary maps a type key to a function. The function should be able to
# decode a sensor value held in the archive packet in the internal, Davis form into US
# units and return it.
_archive_map = {
    'barometer'      : lambda p, k: float(p[k]) / 1000.0 if p[k] else None,
    'ET'             : lambda p, k: float(p[k]) / 1000.0,
    'extraHumid1'    : lambda p, k: float(p[k]) if p[k] != 0xff else None,
    'extraHumid2'    : lambda p, k: float(p[k]) if p[k] != 0xff else None,
    'extraTemp1'     : lambda p, k: float(p[k] - 90) if p[k] != 0xff else None,
    'extraTemp2'     : lambda p, k: float(p[k] - 90) if p[k] != 0xff else None,
    'extraTemp3'     : lambda p, k: float(p[k] - 90) if p[k] != 0xff else None,
    'forecastRule'   : lambda p, k: p[k] if p[k] != 193 else None,
    'highOutTemp'    : lambda p, k: float(p[k] / 10.0) if p[k] != -32768 else None,
    'highRadiation'  : lambda p, k: float(p[k]) if p[k] != 0x7fff else None,
    'highUV'         : lambda p, k: float(p[k]) / 10.0 if p[k] != 0xff else None,
    'inHumidity'     : lambda p, k: float(p[k]) if p[k] != 0xff else None,
    'inTemp'         : lambda p, k: float(p[k]) / 10.0 if p[k] != 0x7fff else None,
    'leafTemp1'      : lambda p, k: float(p[k] - 90) if p[k] != 0xff else None,
    'leafTemp2'      : lambda p, k: float(p[k] - 90) if p[k] != 0xff else None,
    'leafWet1'       : lambda p, k: float(p[k]) if p[k] != 0xff else None,
    'leafWet2'       : lambda p, k: float(p[k]) if p[k] != 0xff else None,
    'leafWet3'       : lambda p, k: float(p[k]) if p[k] != 0xff else None,
    'leafWet4'       : lambda p, k: float(p[k]) if p[k] != 0xff else None,
    'lowOutTemp'     : lambda p, k: float(p[k]) / 10.0 if p[k] != 0x7fff else None,
    'outHumidity'    : lambda p, k: float(p[k]) if p[k] != 0xff else None,
    'outTemp'        : lambda p, k: float(p[k]) / 10.0 if p[k] != 0x7fff else None,
    'radiation'      : lambda p, k: float(p[k]) if p[k] != 0x7fff else None,
    'rain'           : _decode_rain,
    'rainRate'       : _decode_rain,
    'readClosed'     : lambda p, k: p[k],
    'readOpened'     : lambda p, k: p[k],
    'soilMoist1'     : lambda p, k: float(p[k]) if p[k] != 0xff else None,
    'soilMoist2'     : lambda p, k: float(p[k]) if p[k] != 0xff else None,
    'soilMoist3'     : lambda p, k: float(p[k]) if p[k] != 0xff else None,
    'soilMoist4'     : lambda p, k: float(p[k]) if p[k] != 0xff else None,
    'soilTemp1'      : lambda p, k: float(p[k] - 90) if p[k] != 0xff else None,
    'soilTemp2'      : lambda p, k: float(p[k] - 90) if p[k] != 0xff else None,
    'soilTemp3'      : lambda p, k: float(p[k] - 90) if p[k] != 0xff else None,
    'soilTemp4'      : lambda p, k: float(p[k] - 90) if p[k] != 0xff else None,
    'UV'             : lambda p, k: float(p[k]) / 10.0 if p[k] != 0xff else None,
    'wind_samples'   : lambda p, k: float(p[k]) if p[k] else None,
    # A compass point, 0-15 (0 is north); anything else, the 0xFF dash
    # included, is no reading.
    'windDir'        : lambda p, k: float(p[k]) * 22.5 if p[k] <= 15 else None,
    'windGust'       : lambda p, k: float(p[k]),
    'windGustDir'    : lambda p, k: float(p[k]) * 22.5 if p[k] <= 15 else None,
    'windSpeed'      : lambda p, k: float(p[k]) if p[k] != 0xff else None,
}


# ===============================================================================
#                 class DavisProtocol, class AdvantageProtocol
# ===============================================================================

# What the driver does differently for the two kinds of console, one method
# for each thing, the same names in both classes: see "An advantage console"
# and VantageNext.protocol, the one place that chooses between them.  Each is
# made with the driver object, and reads the driver's port, options and clock
# when it is called, never when it is made.

class DavisProtocol:
    """A Davis console, or a WeatherLinkIP.  The code is VantageNext's own,
    as it always was; this names it."""

    keeps_console_clock = True

    def __init__(self, station):
        self.station = station

    def time_change_windows(self):
        """The time change windows, derived and logged."""
        now = time.time()
        windows = VantageNext.derive_time_change_windows(now - 86400, now + 10 * 366 * 86400)
        log.info('time change windows derived from the OS timezone database')
        for key in windows:
            for window in windows[key]:
                log.info('time_change_window : %s: %s-%s' % (key, window[0], window[1]))
        return windows

    def loop_batch(self, N=1):
        return self.station.genDavisLoopPackets(N)

    def archive_records(self, since_ts, progress_fn=None):
        """The download.  progress_fn is an advantage console's only."""
        return self.station.genDavisArchiveRecords(since_ts)

    def log_download_try(self, count, e):
        log.error("DMPAFT try #%d; error: %s", count, e)

    def log_download_gave_up(self):
        log.error("DMPAFT max tries (%d) exceeded.", self.station.max_tries)

    def archive_dump(self, progress_fn=None):
        return self.station.genDavisArchiveDump(progress_fn)

    def get_time(self):
        # The error first, then the time: see getTime.
        error, unused_outcome = self.station._keep_clock(forced=False)
        return self.station._now() + error

    def set_time(self):
        unused_error, outcome = self.station._keep_clock(forced=True)
        return outcome

    def warn_if_clock_check_too_long(self):
        return self.station._warn_if_clock_check_too_long()

    def identity(self):
        """Nothing to take before weectl device --info asks its questions."""
        return None

    def show_identity(self, dest, first, firmware_date, firmware_version):
        """The head of weectl device --info."""
        print("""Davis Vantage EEPROM settings:

    CONSOLE TYPE:                   %s

    CONSOLE FIRMWARE:
      Date:                         %s
      Version:                      %s
""" % (self.station.hardware_name, firmware_date, firmware_version), file=dest)

    def onboard_time_row(self):
        """The console's time, as a row of CONSOLE SETTINGS in weectl device
        --info."""
        try:
            console_time = self.station.getConsoleTime()
        except weewx.WeeWxIOError:
            console_time = '<Unavailable>'
        return "      Onboard time:                 %s\n" % console_time

    def show_clock(self, dest, clock_path):
        VantageNextConfigurator._show_clock(self.station, dest, clock_path)

    def weectl_set_time(self):
        print("Setting time on console...")
        print(self.station.setTime())
        # The console's time, read and nothing more.  Not getTime: that runs
        # the driver's clock keeping, which with the saved state loaded could
        # make the day's decision and write the midnight jump from weectl.
        newtime_ts = self.station.getConsoleTime().timestamp()
        print("Current console time is %s" % weeutil.weeutil.timestamp_to_string(newtime_ts))

    def dump_progress(self, ipage):
        print_page(ipage)


class AdvantageProtocol:
    """An advantage console: see "An advantage console"."""

    # Its clock is its own: the driver's clock keeping refuses to run.
    keeps_console_clock = False

    def __init__(self, station):
        self.station = station

    # The driver's, read when used: tests replace them on the driver object.
    port = property(lambda self: self.station.port)
    max_tries = property(lambda self: self.station.max_tries)
    loop_request = property(lambda self: self.station.loop_request)

    def _now(self):
        return self.station._now()

    def time_change_windows(self):
        # Every record comes with its epoch, so the repeated hour is not
        # ambiguous, and with no window nothing is corrected by an hour.
        log.info('time change windows: not used with type = advantage')
        return {}

    # The epoch of the last stamped frame received: see "An advantage console".
    _last_stamp = None
    # With a second console, which of the two sent that frame; and when a
    # line last said that the second's records are being withheld.  See "A
    # second console".
    _stamped_by = None
    _withheld_logged_at = None

    def loop_batch(self, N=1):
        """Generator function to return N stamped loop packets from an
        advantage console: see "An advantage console".

        Args:
            N(int): The number of packets to generate.  Default is 1.

        Yields:
             dict: up to N loop packets, each with the console's own time
        """

        log.debug("Requesting %d stamped LOOP packets.", N)

        self.port.wakeup_console(self.max_tries)
        self.port.ask_again()

        # The form is the connection's, decided once for the batch (see
        # AdvantageWrapper.loop_mask).  The size is the port's, which its
        # wake-up reads past waiting frames by.
        combined = self.port.wants_protocol_2()
        size = self.port.frame_size()
        mask = self.port.loop_mask(self.loop_request)
        self._take_rain_bucket()
        # With the last stamp received, the console first sends the frames it
        # holds with a later one: those missed across a download or a reopen.
        if self._last_stamp is None:
            self.port.send_data(b"ADVLOOP %d %d\n" % (mask, N))
        else:
            self.port.send_data(b"ADVLOOP %d %d %d\n" % (mask, N, self._last_stamp))
        # N frames are read, the number the console sends: a frame that
        # cannot be decoded is one of them, and yields nothing.
        for unused_frame in range(N):
            for count in range(self.max_tries):
                try:
                    _buffer, epoch = self._get_stamped_frame(size)
                except weewx.CRCError as e:
                    # The batch ends here.  The stream is still on a frame
                    # boundary (the port drops nothing it has received), and
                    # the next batch's request, from the stamp before this
                    # frame's, has the console send the frame again.  Reading
                    # on would lose it for good: the
                    # next good frame would move the last stamp past it.
                    # No wait here: nothing is tried again on this batch,
                    # and a console that sends the same bad frame every time
                    # is paced by the reopen (_reopen_port).
                    log.error("LOOP try #%d; error: %s", count + 1, e)
                    raise
                except weewx.WeeWxIOError as e:
                    log.error("LOOP try #%d; error: %s", count + 1, e)
                    if not self.port.connected():
                        # The read found the connection gone, and only a
                        # wake-up opens another: the batch ends here, and
                        # the next batch's wake-up connects.  Trying the
                        # read again would fail at once, every time.
                        raise
                    time.sleep(self.port.wait_before_retry)
                else:
                    break
            else:
                log.error("LOOP max tries (%d) exceeded.", self.max_tries)
                raise weewx.RetriesExceeded("Max tries exceeded while getting LOOP data.")
            loop_packet = None
            # (No bytes: a frame the other console had already sent.)
            if _buffer is not None:
                try:
                    if combined:
                        loop_packet = self._unpack_combined(_buffer, epoch)
                    else:
                        loop_packet = self.station._unpackLoopPacket(_buffer[:95], stamp=epoch)
                except weewx.WeeWxIOError as e:
                    # Received (the last stamp has moved past it), and not
                    # asked for again: on to the next frame.
                    log.error("LOOP frame stamped %d could not be decoded: %s", epoch, e)
            if loop_packet is not None:
                self._leave_out(loop_packet)
                self.station.on_bad_read = False
                self.station.pkt_count += 1
                yield loop_packet
            # After the packet has been handed on, so that it waits for
            # nothing, and after a frame that gave none; and the batch ends
            # with a change, since its form and what it asked for were the
            # other connection's.
            if self.port.look(self._last_stamp):
                return

    def _take_rain_bucket(self):
        """Decode rain by the bucket of the console being read, where the
        port knows it (a second console is named); else by the one _setup
        read."""
        # Only when the code or the console differs from what is held, so
        # that a code with no collector is said when it comes, and of each
        # console that holds one, not with every batch.
        if self.port.rain_bucket is not None and (
                (self.port.rain_bucket, self.port.named)
                != (self.station.rain_bucket_type, self.station._rain_bucket_of)):
            self.station._set_rain_bucket(self.port.rain_bucket)

    def _leave_out(self, packet):
        """Take out of a packet or a record what is not to be used from the
        console being read: see "A second console"."""
        for key in self.port.left_out:
            packet.pop(key, None)

    def _get_stamped_frame(self, size):
        """Read a single stamped LOOP frame of the batch's size: its bytes
        and its stamp, the console's time for it, which is the 4 bytes
        before the CRC.  The bytes are None for a frame the other console
        had already sent: see "A second console"."""
        _buffer = self.port.read(size)
        if crc16(_buffer):
            raise weewx.CRCError("LOOP frame failed CRC check")
        self.port.received()
        (epoch,) = struct.unpack_from("<I", _buffer, size - 6)
        if self._last_stamp is not None and self.port.reading is not self._stamped_by:
            if 0 <= self._last_stamp - epoch <= SECOND_REPEATS:
                return None, epoch
            # Its day's rain is another console's count.
            self.station.save_day_rain = None
        self._stamped_by = self.port.reading
        if self._last_stamp is not None:
            # The frames the console made between the last one received and
            # this one, and did not send.
            missing = (epoch - self._last_stamp) // ADVANTAGE_BEAT - 1
            if missing > 0:
                log.error("LOOP: %d packet%s not received: %s sent nothing stamped "
                          "after %s and before %s.", missing, '' if missing == 1 else 's',
                          self.port.named,
                          weeutil.weeutil.timestamp_to_string(self._last_stamp),
                          weeutil.weeutil.timestamp_to_string(epoch))
        # Received, whatever decoding makes of it.
        self._last_stamp = epoch
        return _buffer, epoch

    def _unpack_combined(self, frame, epoch):
        """One LOOP packet from a protocol 2, 5, 7 or 10 frame, each known by
        its length: LOOP1 at 0, LOOP2 at 99, the block at 198 (the two Davis
        CRCs are not checked: the frame's covers every byte).  Where LOOP2
        carries a field its reading is taken, a blank included: LOOP1's blank
        wind speed is 0, a calm, where LOOP2's is a dash, and LOOP2's
        ten-minute average is in tenths.  LOOP1 gives the fields only it has.
        The rain is worked out once, from the merged packet, after both halves
        have decoded: a frame that cannot be decoded leaves the rain's
        baseline where it was.  Then the block's finer values replace the
        Davis ones, then the radiation and UV of a protocol 5 frame or a later
        one, where they are not a dash, then a protocol 7 or 10 frame's UPS
        block, and last a protocol 10 frame's rain block: see "An advantage
        console"."""
        # Which half is which is what the merge rests on: a frame whose halves
        # are not LOOP1 then LOOP2 cannot be decoded.
        if frame[4] != 0 or frame[103] != 1:
            raise weewx.WeeWxIOError("LOOP frame with packet types %d and %d, not 0 and 1"
                                     % (frame[4], frame[103]))
        station = self.station
        loop1 = station._unpackLoopPacket(frame[0:95], stamp=epoch, rain=False)
        loop2 = station._unpackLoopPacket(frame[99:194], stamp=epoch, rain=False)
        loop_packet = {k: v for k, v in loop1.items() if k not in loop2_fields}
        loop_packet.update(loop2)
        station._add_rain(loop_packet)
        _apply_block(loop_packet, frame[198:250], loop_block, station.hardware_type)
        if len(frame) >= ADVANTAGE_FRAME_5:
            fields = struct.unpack_from("<hh", frame, 250)
            if all(_means_field_allowed(field) for field in fields):
                radiation, uv = _block_tenths(fields[0]), _block_hundredths(fields[1])
                # A dash leaves the Davis value.
                if radiation is not None:
                    loop_packet['radiation'] = radiation
                if uv is not None:
                    loop_packet['UV'] = uv
            elif not self.port.loop_fields_logged:
                self.port.loop_fields_logged = True
                log.error("LOOP: the frame stamped %d has a radiation and a UV the console's "
                          "rules do not allow (%d and %d).  They are not used.  This is said "
                          "once for a connection.", epoch, *fields)
        if len(frame) >= ADVANTAGE_FRAME_7:
            loop_packet.update(self._ups_block(frame, epoch))
        if len(frame) >= ADVANTAGE_FRAME_10:
            loop_packet.update(self._rain_block(frame, epoch))
        return loop_packet

    def _rain_block(self, frame, epoch):
        """The week's rain and the calendar year's from a protocol 10 frame,
        in inches, each None where the console does not know it, and both None
        where the block is not what the console's rules allow: see "An
        advantage console"."""
        fields = struct.unpack_from("<ii", frame, 262)
        if min(fields) < 0:
            if not self.port.loop_rain_logged:
                self.port.loop_rain_logged = True
                log.error("LOOP: the frame stamped %d has a rain block the console's rules do "
                          "not allow (%d and %d).  It is not used.  This is said once for a "
                          "connection.", epoch, *fields)
            fields = (0x7fffffff,) * 2
        return {name: _rain_inches(clicks, self.station.rain_bucket_type)
                if clicks != 0x7fffffff else None
                for name, clicks in zip(('weekRain', 'calendarYearRain'), fields)}

    def _ups_block(self, frame, epoch):
        """The four UPS fields of a protocol 7 or 10 frame, each None where the
        console does not know it, and all four None where the block is not
        what the console's rules allow: see "An advantage console"."""
        fields = struct.unpack_from("<hhhh", frame, 254)
        if not self._ups_allowed(fields):
            if not self.port.loop_ups_logged:
                self.port.loop_ups_logged = True
                log.error("LOOP: the frame stamped %d has a UPS block the console's rules do "
                          "not allow (%d, %d, %d and %d).  It is not used.  This is said once "
                          "for a connection.", epoch, *fields)
            fields = (0x7fff,) * 4
        return self._ups_values(fields)

    @staticmethod
    def _ups_allowed(fields):
        """Whether a UPS block's four fields, a frame's or a record's, are
        what the console's rules allow."""
        return (all(_means_field_allowed(field) for field in fields[:3])
                and fields[3] in (0, 1, 0x7fff))

    @staticmethod
    def _ups_values(fields):
        """A UPS block's four fields by their names, a frame's or a
        record's, each None where it is a dash."""
        voltage, runtime, charge, on_battery = fields
        return {'consBatteryVoltage': _block_hundredths(voltage),
                # Tenths of a minute, so whole seconds.
                'upsRuntime': runtime * 6 if runtime != 0x7fff else None,
                'upsCharge': _block_tenths(charge),
                'upsOnBattery': on_battery if on_battery != 0x7fff else None}

    def _record_ups_block(self, record, epoch):
        """What a protocol 9 record's UPS block and LOOP block give, by the
        record's names: only the fields that are not dashes, so that WeeWX
        fills the others from the LOOP packets it heard.  A UPS block or a
        flags field the console's rules do not allow is not used, with a
        line: see "An advantage console"."""
        fields = struct.unpack_from("<hhhhhh", record, 164)
        ups, thsw, flags = fields[:4], fields[4], fields[5]
        if self._ups_allowed(ups):
            values = self._ups_values(ups)
        else:
            log.error("ADVDMP: the record stamped %d has a UPS block the console's rules do "
                      "not allow (%d, %d, %d and %d).  It is not used.", epoch, *ups)
            values = {}
        values['THSW'] = _block_tenths(thsw)
        if flags == 0x7fff or 0 <= flags <= 255:
            values['txBatteryStatus'] = flags if flags != 0x7fff else None
        else:
            log.error("ADVDMP: the record stamped %d has transmitter battery flags the "
                      "console's rules do not allow (%d).  They are not used.", epoch, flags)
        return {name: value for name, value in values.items() if value is not None}

    def archive_records(self, since_ts, progress_fn=None):
        """A generator function to return archive records from an advantage
        console, each under the epoch the console gives it: the end of its
        interval.  No pages and nothing kept on the console between requests:
        each request brings the oldest records after an epoch, and says
        whether there are more.

        This version does not catch any exceptions.

        Args:
            since_ts(float|None): All records after this time are returned;
                None or 0 for all the console has.
            progress_fn: If given, called before each request.
        """
        after = int(since_ts) if since_ts else 0
        while True:
            if progress_fn:
                progress_fn()
            self.port.wakeup_console(self.max_tries)
            # The connection's form, as for LOOP: protocol 2's records carry
            # the block of finer values, protocol 3's the listening block
            # after it, protocol 4's the reception block after that,
            # protocol 5's the means block after that, protocol 8's the
            # extras block after that and protocol 9's the UPS block and the
            # LOOP block after that; a console is asked for the newest it
            # said it serves, and NAKs a third parameter it does not know.
            blocks = self.port.wants_protocol_2()
            listening = self.port.wants_protocol_3()
            reception = self.port.wants_protocol_4()
            means = self.port.wants_protocol_5()
            extras = self.port.wants_protocol_8()
            ups = self.port.wants_protocol_9()
            self._take_rain_bucket()
            if self.port.on_second:
                # Asked after each wake-up, any of which can have changed
                # console, and once for a connection.
                if self.port.oldest_start is None:
                    self.port.oldest_start = self._ask_oldest_start()
                    if self.port.oldest_start is None:
                        self._say_withheld("has no records")
                        return
                    continue
                if self._withheld(after):
                    return
            count, more, body, size = self._ask_records(after, ADVANTAGE_DMP_MAX)
            # Every request either yields a record with a later epoch or is
            # the last: the two checks that make this loop certain to end.
            # A reply that fails one was read whole and passed its CRC, so
            # asking again would bring the same reply: the download ends
            # here, with what it has yielded, and says so.  Raised, it would
            # be retried, fail the same way, and be handed to WeeWX, which
            # would restart the driver into the same reply, for ever.
            if count == 0 and more:
                log.error("ADVDMP: the console sent no records and said there are more.  "
                          "The download ends here.")
                return
            for index in range(count):
                _record_string = body[index * size:(index + 1) * size]
                (epoch,) = struct.unpack_from("<I", _record_string, size - 4)
                if epoch <= after:
                    log.error("ADVDMP: the console sent a record stamped %d, which is not "
                              "after %d.  The download ends here.", epoch, after)
                    return
                # Past this record whatever decoding makes of it: asked
                # for again, one that cannot be decoded would come again.
                before, after = after, epoch
                interval_secs, iss_secs, _not_allowed = (
                    self._listening_block(_record_string) if listening else (None, None, None))
                if self.port.on_second and interval_secs is not None:
                    self._note_gap(before, epoch - interval_secs)
                try:
                    _record = self.station._unpackArchivePacket(_record_string[:52],
                                                                stamp=epoch,
                                                                interval_secs=interval_secs,
                                                                iss_secs=iss_secs)
                except weewx.UnknownArchiveType as e:
                    # Not a WeeWxIOError: raised, it would stop WeeWX, and
                    # at every start after it, on the same record.  Left
                    # out, as a LOOP frame that cannot be decoded is.
                    log.error("ADVDMP: the record stamped %d could not be decoded: %s.  "
                              "It is left out.", epoch, e)
                    continue
                # After the record has decoded, here and below: one that is
                # left out says nothing of its blocks.
                if _not_allowed is not None:
                    log.error("ADVDMP: the record stamped %d has listening times the "
                              "console's rules do not allow (%d, %d and %d s).  They are not "
                              "used.", epoch, *_not_allowed)
                if blocks:
                    _apply_block(_record, _record_string[52:76], record_block,
                                 self.station.hardware_type)
                if reception:
                    _stations = self._reception_block(_record_string, epoch)
                    if _stations is not None:
                        self._apply_reception(_record, _stations)
                if means:
                    _finer = self._means_block(_record_string, epoch)
                    if _finer is not None:
                        _record.update(_finer)
                if extras:
                    _apply_block(_record, _record_string[146:164], extras_block,
                                 self.station.hardware_type)
                if ups:
                    _record.update(self._record_ups_block(_record_string, epoch))
                self._leave_out(_record)
                yield _record
            if not more:
                return

    def _ask_records(self, after, most):
        """One ADVDMP, in the connection's own form (archive_records): how
        many records came, whether there are more, the records' bytes with
        their CRC, and the size of each."""
        size, form = ((ADVANTAGE_RECORD_9, b' 508') if self.port.wants_protocol_9()
                      else (ADVANTAGE_RECORD_8, b' 188') if self.port.wants_protocol_8()
                      else (ADVANTAGE_RECORD_5, b' 60') if self.port.wants_protocol_5()
                      else (ADVANTAGE_RECORD_4, b' 28') if self.port.wants_protocol_4()
                      else (ADVANTAGE_RECORD_3, b' 12') if self.port.wants_protocol_3()
                      else (ADVANTAGE_RECORD_2, b' 4') if self.port.wants_protocol_2()
                      else (ADVANTAGE_RECORD, b''))
        try:
            self.port.send_data(b"ADVDMP %d %d%s\n" % (after, most, form))
            header = self.port.read(3)
            count, more = struct.unpack("<HB", header)
            # Checked before it sizes a read: no more than were asked for.
            if count > most:
                raise weewx.WeeWxIOError("ADVDMP: %d records, more than the %d asked for"
                                         % (count, most))
            body = self.port.read(count * size + 2)
            if crc16(header + body):
                raise weewx.CRCError("ADVDMP reply failed CRC check")
        except weewx.WeeWxIOError:
            # From the request to the end of its reply: the reply is
            # given up on, and the rest of it may still be on its way.  A
            # new connection, before it is asked for again (see
            # _ask_time).  A wake-up that fails is not in here:
            # nothing was asked.
            self.port._replace("a reply to ADVDMP was given up on")
            raise
        self.port.received()
        return count, more, body, size

    def _ask_oldest_start(self):
        """The epoch the interval of the second console's oldest record
        begins at; None if it has no record.  (A second console speaks
        protocol 4 or later: its records say how long they are.)"""
        count, _more, body, size = self._ask_records(0, 1)
        if not count:
            return None
        (epoch,) = struct.unpack_from("<I", body, size - 4)
        interval_secs = self._listening_block(body[:size])[0]
        return epoch - (interval_secs or self.station.archive_interval)

    def _withheld(self, after):
        """Whether the second console's records are to wait for the first's:
        see "A second console"."""
        oldest = self.port.oldest_start
        if oldest <= after:
            return False
        stamp = weeutil.weeutil.timestamp_to_string
        since = 'the database is empty' if not after else 'the last stored is %s' % stamp(after)
        if self.port.first_away() >= SECOND_WITHHELD:
            log.error("ADVDMP: the first console has been away for %d hours.  The second's "
                      "records, which begin %s, are taken (%s): what only the first has from "
                      "before they begin will not be fetched when it returns.",
                      SECOND_WITHHELD // 3600, stamp(oldest), since)
            self.port.gap_logged = True
            # The connection is not asked again, nor the line written.
            self.port.oldest_start = 0
            return False
        self._say_withheld("has records from %s only, and %s" % (stamp(oldest), since))
        return True

    def _say_withheld(self, why):
        """Once a day: WeeWX asks at every archive period."""
        now = _monotonic()
        if self._withheld_logged_at is None or now - self._withheld_logged_at >= 86400:
            self._withheld_logged_at = now
            log.error("ADVDMP: no archive records are taken from the second console, which %s.  "
                      "They wait for the first console, for up to %d hours.", why,
                      SECOND_WITHHELD // 3600)

    def _note_gap(self, after, begins):
        """Say, once for a connection, that the second console lacks records
        the host lacks too."""
        if begins > after and not self.port.gap_logged:
            self.port.gap_logged = True
            log.error("ADVDMP: %s has no record of %s to %s.  What follows is taken.",
                      self.port.named, weeutil.weeutil.timestamp_to_string(after),
                      weeutil.weeutil.timestamp_to_string(begins))

    @staticmethod
    def _listening_block(record):
        """The length of a protocol 3 record's own interval and the time its
        wind samples were due over, each in seconds (the second 0 for a
        dash), and None; or None, None and the block's three times, for the
        caller's line, for a block the console's own rules do not allow,
        which has the record's interval and, unless its
        reception block gives one (protocol 4), its reception figure read as
        protocol 2's: see "An advantage console"."""
        listened, interval_secs, iss_secs = struct.unpack_from("<hhh", record, 76)
        if (60 <= interval_secs <= 32766 and interval_secs % 60 == 0
                and 0 <= listened <= interval_secs
                and (iss_secs == 0x7fff or 0 <= iss_secs <= listened)):
            return interval_secs, 0 if iss_secs == 0x7fff else iss_secs, None
        return None, None, (listened, interval_secs, iss_secs)

    @staticmethod
    def _reception_block(record, epoch):
        """The stations of a protocol 4 record's reception block, each as
        (its transmitter ID, what it is, its packets heard, its packets
        due); or None, with a line, for a block the console's own rules do
        not allow, which has the record read as protocol 3's: see "An
        advantage console"."""
        fields = struct.unpack_from("<" + "Bhhh" * 8, record, 82)
        stations, wrong, isses = [], None, 0
        for index in range(8):
            kind, heard, due, busy = fields[4 * index:4 * index + 4]
            if kind == 0:
                allowed = heard == due == busy == 0x7fff
            else:
                allowed = 0 <= heard <= due <= 32766 and 0 <= busy <= due - heard
                stations.append((index + 1, kind, heard, due))
                isses += kind == 1
            if not allowed and wrong is None:
                wrong = ("ID %d: type %d, %d heard, %d due, %d not listened for"
                         % (index + 1, kind, heard, due, busy))
        if wrong is None and isses > 1:
            wrong = "%d of its stations are the ISS" % isses
        if wrong is None and not isses and fields[0] == 0:
            wrong = "no ISS, and no station on ID 1"
        if wrong is None:
            return stations
        log.error("ADVDMP: the record stamped %d has a reception block the console's rules "
                  "do not allow (%s).  It is not used.", epoch, wrong)
        return None

    @staticmethod
    def _means_block(record, epoch):
        """The finer values of a protocol 5 record's means block, by the
        record's names for them: radiation and highRadiation where neither
        of radiation's two fields is a dash, UV and highUV where neither of
        UV's is; or None, with a line, for a block the console's own rules
        do not allow, which is not used at all: see "An advantage
        console"."""
        fields = struct.unpack_from("<hhhh", record, 138)
        # A high below its mean, neither a dash, is outside the rules too:
        # radiation's are fields 0 and 2, UV's 1 and 3.
        below = any(0x7fff not in (fields[at], fields[at + 2]) and fields[at + 2] < fields[at]
                    for at in (0, 1))
        if below or not all(_means_field_allowed(field) for field in fields):
            log.error("ADVDMP: the record stamped %d has a means block the console's rules "
                      "do not allow (%d, %d, %d and %d).  It is not used.", epoch, *fields)
            return None
        radiation, uv = _block_tenths(fields[0]), _block_hundredths(fields[1])
        high_radiation, high_uv = _block_tenths(fields[2]), _block_hundredths(fields[3])
        finer = {}
        if radiation is not None and high_radiation is not None:
            finer['radiation'], finer['highRadiation'] = radiation, high_radiation
        if uv is not None and high_uv is not None:
            finer['UV'], finer['highUV'] = uv, high_uv
        return finer

    @staticmethod
    def _apply_reception(archive_record, stations):
        """Put each station's reception in a record, from the console's own
        counts, in place of the figure worked out from the wind samples
        (which is not there for every record).  rxCheckPercent is the ISS's,
        or with no ISS the wind station's: see "An advantage console"."""
        archive_record.pop('rxCheckPercent', None)
        kinds = [kind for _, kind, _, _ in stations]
        counted = 1 if 1 in kinds else 5
        for station_id, kind, heard, due in stations:
            if due:
                figure = 100.0 * heard / due
                archive_record['rxCheckPercentId%d' % station_id] = figure
                if kind == counted:
                    archive_record['rxCheckPercent'] = figure

    def log_download_try(self, count, e):
        log.error("ADVDMP try #%d; error: %s", count, e)

    def log_download_gave_up(self):
        log.error("ADVDMP max tries (%d) exceeded.", self.max_tries)

    def archive_dump(self, progress_fn=None):
        """Every record the console has, each under its epoch: a DMP's
        records carry none, and the repeated hour at fall back would be
        ambiguous in a dump when it is not in a download.  Through the
        download that retries (a console can hold years of records,
        hundreds of requests): a request that fails is asked again from the
        last record received, as a Davis dump retries a page."""
        log.debug("Dumping all records.")
        requests = 0

        def progress():
            # Each request made, a retry's among them, numbered in turn.
            nonlocal requests
            if progress_fn:
                progress_fn(requests)
            requests += 1
        for _record in self.station.genArchiveRecords(None, progress_fn=progress):
            VantageNext._add_derived(_record)
            yield _record

    # ADVTIME's line is 16 bytes until 2286; the read gives up on one that has
    # not ended by this.
    ADVTIME_LINE_MAX = 32

    def _ask_time(self):
        """Ask an advantage console the time.  Returns its clock's error
        against this host, in seconds (positive is fast), and whether it
        reports its clock synchronized.

        The console gives its clock as of when it read the command, which on
        a local network is the send to within a millisecond: so the error is
        taken against the host's time at the send, and the wait for the reply
        is no part of it.  The reply is read until it is whole, each read
        waiting up to the read timeout, however command_delay is set.
        (send_command gives no time of the send, and its retry would hide
        which try the time belongs to.)"""
        for unused_count in range(self.max_tries):
            asked = False
            try:
                self.port.wakeup_console(max_tries=self.max_tries)
                sent = self._now()
                asked = True
                self.port.write(b'ADVTIME\n')
                # 'OK' between line endings, then the line and its ending.
                line = b''
                if self.port.read(6) == b'\n\rOK\n\r':
                    while (not line.endswith(b'\n\r')
                           and len(line) < self.ADVTIME_LINE_MAX):
                        line += self.port.read(1)
                reply = ADVTIME_REPLY.fullmatch(line[:-2])
                if reply and line.endswith(b'\n\r'):
                    console = int(reply.group(1)) + int(reply.group(2)) / 1000.0
                    return console - sent, reply.group(3) == b'1'
            except weewx.WeeWxIOError:
                # Caught an error.  Keep retrying...
                pass
            # Not the time, or a read of it that failed.  This try's reply is
            # given up on, and what there is of it (waiting, kept by the port
            # from a read that failed part way, or still on its way) must
            # not be read as the next try's: a new connection.  Not when it
            # was the wake-up that failed: nothing was asked, and the port
            # still knows its place.
            if asked:
                self.port._replace("a reply to ADVTIME was given up on")
        log.error("Max retries exceeded while getting time")
        raise weewx.RetriesExceeded("Max retries exceeded while getting time")

    def set_time(self):
        """setTime for an advantage console: nothing is set (several clients
        would fight over one clock, and the console keeps its own from the
        network).  Says by how much the two disagree, and returns the
        sentence.  Raises nothing."""
        try:
            error, synchronized = self._ask_time()
        except weewx.WeeWxIOError:
            log.warning(self.NOT_SET_NO_ANSWER)
            return self.NOT_SET_NO_ANSWER
        # The sentence returned is the line logged.
        reports = 'synchronized' if synchronized else 'NOT synchronized'
        error = self._hundredths(error)
        log.warning(self.NOT_SET, error, reports)
        return self.NOT_SET % (error, reports)

    @staticmethod
    def _hundredths(seconds):
        """A difference of clocks as it is printed with %+.2f: rounded first,
        and 0.0 added, so that one under 0.005 s either way reads +0.00,
        never -0.00."""
        return round(seconds, 2) + 0.0

    # What setTime says, and logs, for an advantage console.
    NOT_SET = ("Clock: not set.  An advantage console keeps its own clock; it reads %+.2f s "
               "against this host (the console reports its clock %s).  Check the time service "
               "on whichever is wrong.")
    NOT_SET_NO_ANSWER = ("Clock: not set.  An advantage console keeps its own clock, and it "
                         "did not answer when asked the time.")

    def get_time(self):
        """The console's time.  Its clock is asked, never kept."""
        error, synchronized = self._ask_time()
        if not synchronized:
            # Not that the time is wrong: the clock error weewx.engine
            # logs next says whether it is.
            log.warning("Clock: the advantage console reports that its clock is not "
                        "synchronized.")
        return self._now() + error

    def warn_if_clock_check_too_long(self):
        """Nothing is steered, whatever clock_check is: nothing to warn of."""
        return False

    def identity(self):
        """What the console said when this connection was opened: its name,
        its version and its protocol number, all None with no connection."""
        port = self.port
        return port.console_name, port.console_version, port.console_protocol

    def show_identity(self, dest, first, firmware_date, firmware_version):
        """The head of weectl device --info: who the console said it is, and
        the Davis console it answers the Davis commands as.  A console that
        says a later protocol than the driver's highest is spoken to in the
        driver's, and the row says both.

        The identity shown is the connection's as it stands when the head
        is printed (a question asked before it that gives up on its reply
        replaces the connection, and a wake-up opens one where there is
        none).  With no connection by then, it is what the console had said
        before anything was asked (first)."""
        identity = self.identity()
        if all(value is None for value in identity):
            identity = first
        said = ['<Unavailable>' if value is None else value for value in identity]
        if identity[2] is not None and identity[2] > ADVANTAGE_PROTOCOL_HIGHEST:
            said[2] = '%d (this driver speaks %d to it)' % (identity[2],
                                                            ADVANTAGE_PROTOCOL_HIGHEST)
        print("""Advantage console settings:

    CONSOLE:
      Name:                         %s
      Version:                      %s
      Protocol:                     %s
      Answers Davis commands as:    %s, firmware %s (%s)
""" % (said[0], said[1], said[2],
       self.station.hardware_name, firmware_version, firmware_date), file=dest)

    def onboard_time_row(self):
        """No row in CONSOLE SETTINGS: the time is in CONSOLE CLOCK."""
        return ''

    def show_clock(self, dest, clock_path):
        # Nothing of the console's is steered, and no state is kept: the
        # time it gives, and what it says of its clock.
        print("    CONSOLE CLOCK: kept by the console itself (an advantage console).",
              file=dest)
        try:
            error, synchronized = self._ask_time()
        except weewx.WeeWxIOError:
            print("      Time (ADVTIME):               <Unavailable>", file=dest)
            return
        print("      Time (ADVTIME):               %s"
              % datetime.datetime.fromtimestamp(int(self._now() + error)), file=dest)
        print("      Synchronized:                 %s" % ('yes' if synchronized else 'NO'),
              file=dest)
        print("      Against this host:            %+.2f s (positive is fast)"
              % self._hundredths(error), file=dest)

    def weectl_set_time(self):
        # Nothing is set on an advantage console, and no GETTIME is sent
        # to one: the sentence says what the two clocks read.
        print(self.station.setTime())

    def dump_progress(self, request):
        print_request(request)


# ===============================================================================
#                      class VantageNextService
# ===============================================================================

# This class uses multiple inheritance:

class VantageNextService(VantageNext, weewx.engine.StdService):
    """Weewx service for the Vantage weather stations."""

    reads_second_console = True

    def __init__(self, engine, config_dict):
        VantageNext.__init__(self, **config_dict[DRIVER_NAME])
        weewx.engine.StdService.__init__(self, engine, config_dict)
        # Where what the driver learns about the console clock is kept...
        self._clock_path = clock_state_path(config_dict)
        # ...and how often the engine asks for the console's time, and how
        # long a LOOP batch runs (the evening decision's slot opens early
        # enough for one check to fall in it: _decision_opens).  Read as
        # weewx.engine's StdTimeSynch and StdArchive read them.
        self.clock_check = to_int(config_dict.get('StdTimeSynch', {}).get('clock_check', 14400))
        archive_dict = config_dict.get('StdArchive', {})
        self.engine_archive_interval = to_int(archive_dict.get('archive_interval', 300))
        self.engine_archive_delay = to_int(archive_dict.get('archive_delay', 15))
        self.record_generation = archive_dict.get('record_generation', 'hardware').lower()
        # (Nothing is steered on an advantage console, whatever clock_check
        # is, and nothing is warned.)
        self.protocol.warn_if_clock_check_too_long()

        self.max_loop_gust = 0.0
        self.max_loop_gustdir = None

        self.bind(weewx.STARTUP, self.startup)
        self.bind(weewx.NEW_LOOP_PACKET, self.new_loop_packet)

    # The end of the latest archive period a LOOP packet has been seen in:
    # see new_loop_packet.
    _gust_period_end = None

    def startup(self, event):  # @UnusedVariable
        self.max_loop_gust = 0.0
        self.max_loop_gustdir = None
        self._gust_period_end = None

    def closePort(self):
        # Now close my superclass's port:
        VantageNext.closePort(self)

    def new_loop_packet(self, event):
        """Calculate the max gust seen since the last archive record."""

        # One rule: the maximum belongs to the latest archive period a
        # packet has been seen in, and that only moves forward.  The packet's
        # own time says which period it is in, the one StdArchive puts it in
        # (by its time, with StdArchive's interval, _loop_batch_interval, a
        # period's last second its own).  The first packet of a later period
        # starts the maximum afresh, before it is counted.  A packet dated
        # in the period before (the clock stepped back across a boundary)
        # does not move the period: its wind is counted in the latest
        # period's maximum, and it carries that maximum.  Counted in its own
        # period instead, the period it steps back out of would be entered a
        # second time and its maximum lost.  A packet dated more than one
        # whole period back is a clock that was ahead and has been
        # corrected: the maximum starts afresh at that packet's period.
        # Held to the old one, it would stand, never zeroed, until the true
        # time reached the time the clock had wrongly shown.
        #
        # Not at END_ARCHIVE_PERIOD, where the maximum used to be zeroed:
        # StdArchive sends that on the first packet PAST a period's end,
        # after the packet has been through here.  Zeroed there, that packet
        # carried the maximum of the period before (one gust counted in two
        # periods), and its own wind was then dropped from the new period's.
        interval = self._loop_batch_interval()
        period_end = weeutil.weeutil.startOfInterval(event.packet['dateTime'],
                                                     interval) + interval
        if (self._gust_period_end is None or period_end > self._gust_period_end
                or period_end < self._gust_period_end - interval):
            self.max_loop_gust = 0.0
            self.max_loop_gustdir = None
            self._gust_period_end = period_end

        # Calculate the max gust seen since the start of this archive record
        # and put it in the packet.
        windSpeed = event.packet.get('windSpeed')
        windDir = event.packet.get('windDir')
        if windSpeed is not None and windSpeed > self.max_loop_gust:
            self.max_loop_gust = windSpeed
            self.max_loop_gustdir = windDir
        event.packet['windGust'] = self.max_loop_gust
        event.packet['windGustDir'] = self.max_loop_gustdir


# ===============================================================================
#                      Class VantageNextConfigurator
# ===============================================================================

# The console's preset time zones, by the code EEPROM 0x11 holds (the index of
# Davis's serial protocol manual, rev 2.6.1, "Setting the time zone"): the
# names the console's own setup screen shows, with one spelling corrected
# (Tbilisi, which the manual gives as Tblisi).  weectl device --info prints
# the name beside the code.
TIME_ZONES = (
    "(GMT-12:00) Eniwetok, Kwajalein",
    "(GMT-11:00) Midway Island, Samoa",
    "(GMT-10:00) Hawaii",
    "(GMT-09:00) Alaska",
    "(GMT-08:00) Pacific Time, Tijuana",
    "(GMT-07:00) Mountain Time",
    "(GMT-06:00) Central Time",
    "(GMT-06:00) Mexico City",
    "(GMT-06:00) Central America",
    "(GMT-05:00) Bogota, Lima, Quito",
    "(GMT-05:00) Eastern Time",
    "(GMT-04:00) Atlantic Time",
    "(GMT-04:00) Caracas, La Paz, Santiago",
    "(GMT-03:30) Newfoundland",
    "(GMT-03:00) Brasilia",
    "(GMT-03:00) Buenos Aires, Georgetown, Greenland",
    "(GMT-02:00) Mid-Atlantic",
    "(GMT-01:00) Azores, Cape Verde Is.",
    "(GMT) Greenwich Mean Time, Dublin, Edinburgh, Lisbon, London",
    "(GMT) Monrovia, Casablanca",
    "(GMT+01:00) Berlin, Rome, Amsterdam, Bern, Stockholm, Vienna",
    "(GMT+01:00) Paris, Madrid, Brussels, Copenhagen, W Central Africa",
    "(GMT+01:00) Prague, Belgrade, Bratislava, Budapest, Ljubljana",
    "(GMT+02:00) Athens, Helsinki, Istanbul, Minsk, Riga, Tallinn",
    "(GMT+02:00) Cairo",
    "(GMT+02:00) Eastern Europe, Bucharest",
    "(GMT+02:00) Harare, Pretoria",
    "(GMT+02:00) Israel, Jerusalem",
    "(GMT+03:00) Baghdad, Kuwait, Nairobi, Riyadh",
    "(GMT+03:00) Moscow, St. Petersburg, Volgograd",
    "(GMT+03:30) Tehran",
    "(GMT+04:00) Abu Dhabi, Muscat, Baku, Tbilisi, Yerevan, Kazan",
    "(GMT+04:30) Kabul",
    "(GMT+05:00) Islamabad, Karachi, Ekaterinburg, Tashkent",
    "(GMT+05:30) Bombay, Calcutta, Madras, New Delhi, Chennai",
    "(GMT+06:00) Almaty, Dhaka, Colombo, Novosibirsk, Astana",
    "(GMT+07:00) Bangkok, Jakarta, Hanoi, Krasnoyarsk",
    "(GMT+08:00) Beijing, Chongqing, Urumqi, Irkutsk, Ulaan Bataar",
    "(GMT+08:00) Hong Kong, Perth, Singapore, Taipei, Kuala Lumpur",
    "(GMT+09:00) Tokyo, Osaka, Sapporo, Seoul, Yakutsk",
    "(GMT+09:30) Adelaide",
    "(GMT+09:30) Darwin",
    "(GMT+10:00) Brisbane, Melbourne, Sydney, Canberra",
    "(GMT+10:00) Hobart, Guam, Port Moresby, Vladivostok",
    "(GMT+11:00) Magadan, Solomon Is, New Caledonia",
    "(GMT+12:00) Fiji, Kamchatka, Marshall Is.",
    "(GMT+12:00) Wellington, Auckland",
)


def time_zone_with_name(code):
    """A time zone code as weectl device shows it: the code, and beside it
    the zone's name.  A code the console's table does not have is shown
    alone."""
    if 0 <= code < len(TIME_ZONES):
        return '%d %s' % (code, TIME_ZONES[code])
    return '%d' % code


class VantageNextConfigurator(weewx.drivers.AbstractConfigurator):
    """Configures the Davis Vantage weather station."""

    # Comments about retransmitting and repeaters
    #
    # Retransmitting
    #    Any console can retransmit (not to be confused with acting as a repeater).
    #    This is done through either the setup screen, or by using weectl device. For example,
    #        weectl device --set-retransmit=on,4
    #    would tell the console to retransmit data from the ISS on channel 4.
    #    Another console can then be configured to receive information from this channel,
    #    rather than directly from the ISS:
    #        weectl device --set-transmitter-type=4,0
    #    This says listen for an ISS on channel 4. Note that no repeater is involved.

    # Repeaters
    #    A repeater is a specialized bit of Davis hardware that retransmits signals of any kind
    #    (not just the ISS). If you want to use a repeater, you need to tell the console not only
    #    which channel to listen to, but also what sensor will be on that channel.
    #    The setting up of a repeater is covered in the VP2 Console Manual, Appendix C (last page).
    #    You must set both the channel, and the repeater ID. For example, a temperature/humidity
    #    station on channel 5, which uses repeater B, would be set with the following:
    #        weectl device --set-transmitter-type=5,3,2,4,B
    #    This says to look for the station on channel 5. It will be of type temp_hum (3). The
    #    temperature will appear as extraTemp2, the humidity as extraHumid4. It will use
    #    repeater "B".

    @property
    def description(self):
        return "Configures the Davis Vantage weather station."

    @property
    def usage(self):
        return """%prog --help
       %prog --info [FILENAME|--config=FILENAME]
       %prog --current [FILENAME|--config=FILENAME]
       %prog --clear-memory [FILENAME|--config=FILENAME] [-y]
       %prog --set-interval=MINUTES [FILENAME|--config=FILENAME] [-y]
       %prog --set-latitude=DEGREE [FILENAME|--config=FILENAME] [-y]
       %prog --set-longitude=DEGREE [FILENAME|--config=FILENAME] [-y]
       %prog --set-altitude=FEET [FILENAME|--config=FILENAME] [-y]
       %prog --set-barometer=inHg [FILENAME|--config=FILENAME] [-y]
       %prog --set-wind-cup=CODE [FILENAME|--config=FILENAME] [-y]
       %prog --set-bucket=CODE [FILENAME|--config=FILENAME] [-y]
       %prog --set-rain-year-start=MM [FILENAME|--config=FILENAME] [-y]
       %prog --set-offset=VARIABLE,OFFSET [FILENAME|--config=FILENAME] [-y]
       %prog --set-transmitter-type=CHANNEL,TYPE,TEMP,HUM,REPEATER_ID [FILENAME|--config=FILENAME] [-y]
       %prog --set-retransmit=[OFF|ON|ON,CHANNEL] [FILENAME|--config=FILENAME] [-y]
       %prog --set-temperature-logging=[LAST|AVERAGE] [FILENAME|--config=FILENAME] [-y]
       %prog --set-time [FILENAME|--config=FILENAME] [-y]
       %prog --set-dst=[AUTO|ON|OFF] [FILENAME|--config=FILENAME] [-y]
       %prog --set-tz-code=TZCODE [FILENAME|--config=FILENAME] [-y]
       %prog --set-tz-offset=HHMM [FILENAME|--config=FILENAME] [-y]
       %prog --set-lamp=[ON|OFF] [FILENAME|--config=FILENAME]
       %prog --dump [--batch-size=BATCH_SIZE] [FILENAME|--config=FILENAME] [-y]
       %prog --logger-summary=FILE [FILENAME|--config=FILENAME] [-y]
       %prog [--start | --stop] [FILENAME|--config=FILENAME]"""

    def add_options(self, parser):
        super().add_options(parser)
        parser.add_option("--info", action="store_true", dest="info",
                          help="To print configuration, reception, and barometer "
                               "calibration information about your weather station.")
        parser.add_option("--current", action="store_true",
                          help="To print current LOOP information.")
        parser.add_option("--clear-memory", action="store_true", dest="clear_memory",
                          help="To clear the memory of your weather station.")
        parser.add_option("--set-interval", type=int, dest="set_interval",
                          metavar="MINUTES",
                          help="Sets the archive interval to the specified number of minutes. "
                               "Valid values are 1, 5, 10, 15, 30, 60, or 120.")
        parser.add_option("--set-latitude", type=float, dest="set_latitude",
                          metavar="DEGREE",
                          help="Sets the latitude of the station to the specified number of tenth degree.")
        parser.add_option("--set-longitude", type=float, dest="set_longitude",
                          metavar="DEGREE",
                          help="Sets the longitude of the station to the specified number of tenth degree.")
        parser.add_option("--set-altitude", type=float, dest="set_altitude",
                          metavar="FEET",
                          help="Sets the altitude of the station to the specified number of feet.")
        parser.add_option("--set-barometer", type=float, dest="set_barometer",
                          metavar="inHg",
                          help="Sets the barometer reading of the station to a known correct "
                               "value in inches of mercury. Specify 0 (zero) to have the console "
                               "pick a sensible value.")
        parser.add_option("--set-wind-cup", type=int, dest="set_wind_cup",
                          metavar="CODE",
                          help="Set the type of wind cup. Specify '1' for small size; '2' for large size; '3' for other (sonic)")
        parser.add_option("--set-bucket", type=int, dest="set_bucket",
                          metavar="CODE",
                          help="Set the type of rain bucket. Specify '0' for 0.01 inches; "
                               "'1' for 0.2 mm; '2' for 0.1 mm")
        parser.add_option("--set-rain-year-start", type=int,
                          dest="set_rain_year_start", metavar="MM",
                          help="Set the rain year start (1=Jan, 2=Feb, etc.).")
        parser.add_option("--set-offset", type=str,
                          dest="set_offset", metavar="VARIABLE,OFFSET",
                          help="Set the onboard offset for VARIABLE inTemp, outTemp, extraTemp[1-7], "
                               "inHumid, outHumid, extraHumid[1-7], soilTemp[1-4], leafTemp[1-4], windDir) "
                               "to OFFSET (Fahrenheit, %, degrees)")
        parser.add_option("--set-transmitter-type", type=str,
                          dest="set_transmitter_type",
                          metavar="CHANNEL,TYPE,TEMP,HUM,REPEATER_ID",
                          help="Set the transmitter type for CHANNEL (1-8), TYPE (0=iss, 1=temp, "
                               "2=hum, 3=temp_hum, 4=wind, 5=rain, 6=leaf, 7=soil, 8=leaf_soil, "
                               "9=sensorlink, 10=none), as extra TEMP station and extra HUM "
                               "station (both 1-7, if applicable), REPEATER_ID (A-H, or 0=OFF)")
        parser.add_option("--set-retransmit", type=str, dest="set_retransmit",
                          metavar="OFF|ON|ON,CHANNEL",
                          help="Turn ISS retransmit 'ON' or 'OFF', using optional CHANNEL.")
        parser.add_option("--set-temperature-logging", dest="set_temp_logging",
                          metavar="LAST|AVERAGE",
                          help="Set console temperature logging to either 'LAST' or 'AVERAGE'.")
        parser.add_option("--set-time", action="store_true", dest="set_time",
                          help="Set the onboard clock to the current time.")
        parser.add_option("--set-dst", dest="set_dst",
                          metavar="AUTO|ON|OFF",
                          help="Set DST to 'ON', 'OFF', or 'AUTO'")
        parser.add_option("--set-tz-code", type=int, dest="set_tz_code",
                          metavar="TZCODE",
                          help="Set timezone code to TZCODE. See your Vantage manual for "
                               "valid codes.")
        parser.add_option("--set-tz-offset", dest="set_tz_offset",
                          help="Set timezone offset to HHMM. E.g. '-0800' for U.S. Pacific Time.",
                          metavar="HHMM")
        parser.add_option("--set-lamp", dest="set_lamp",
                          metavar="ON|OFF",
                          help="Turn the console lamp 'ON' or 'OFF'.")
        parser.add_option("--dump", action="store_true",
                          help="Dump all data to the archive. "
                               "NB: This may result in many duplicate primary key errors.")
        parser.add_option("--batch-size", type=int, default=1, metavar="BATCH_SIZE",
                          help="Use with option --dump. Pages are read off the console in batches "
                               "of BATCH_SIZE. A BATCH_SIZE of zero means dump all data first, "
                               "then put it in the database. This can improve performance in "
                               "high-latency environments, but requires sufficient memory to "
                               "hold all station data. Default is 1 (one).")
        parser.add_option("--logger-summary", type="string",
                          dest="logger_summary", metavar="FILE",
                          help="Save diagnostic summary to FILE (for debugging the logger).")
        parser.add_option("--start", action="store_true",
                          help="Start the logger.")
        parser.add_option("--stop", action="store_true",
                          help="Stop the logger.")

    def do_options(self, options, parser, config_dict, prompt):  # @UnusedVariable
        if options.start and options.stop:
            parser.error("Cannot specify both --start and --stop")
        if options.set_tz_code is not None and options.set_tz_offset is not None:
            parser.error("Cannot specify both --set-tz-code and --set-tz-offset")

        # Whatever the console does not accept ends in a sentence and exit
        # status 1, not a traceback (which also exits 1): for every type of
        # console.  The sentences claim nothing about what was set: an action
        # is several exchanges, and one that fails part way may have set
        # some of it.  Only WeeWxIOError is caught (and, while the station
        # is made, the system's own error for a port that will not open); a
        # bad argument (ViolatedPrecondition) and everything else pass
        # through.
        try:
            station = VantageNext(**config_dict[DRIVER_NAME])
        except (weewx.WeeWxIOError, OSError) as e:
            # OSError: a serial port that cannot be opened (no such device,
            # no permission) is pyserial's error, which the driver lets
            # through.  (WeeWxIOError is one too; both are named for the
            # reader.)
            sys.exit(self.NOT_REACHED % str(e).rstrip('. '))
        try:
            self._run_actions(station, options, config_dict)
        except ConsoleRefused:
            sys.exit(self.REFUSED)
        except weewx.WeeWxIOError as e:
            sys.exit(self.FAILED % str(e).rstrip('. '))

    NOT_REACHED = "Could not start with the console: %s."
    REFUSED = ("The console refused the command.  If this was a setting, check it with "
               "weectl device --info.")
    FAILED = ("The command failed: %s.  If this was a setting, check it with weectl device "
              "--info.")

    def _run_actions(self, station, options, config_dict):
        """Each action the options ask for, in turn."""
        # The clock state is READ for --info and --set-time.  weectl device
        # runs as whoever runs it, which need not be the user weewxd runs as
        # (sudo weectl with a package install, where weewxd runs as weewx),
        # and a file or directory it left behind could be one weewxd may not
        # replace.  So --info never writes it, and --set-time writes it only
        # OVER the file weewxd saved, with that file's owner and permissions
        # (ClockState.save_over): never a new file or directory.
        #
        # --set-time reads it to center on the drift the driver learned, and
        # writes it to record its step in the state's moves, the sets the
        # driver subtracts from its readings before fitting the drift.  With
        # no file it centers on the drift the console's jump implies, as
        # LEARNING starts, and there is nothing to record: weewxd learns the
        # console from scratch, beginning after the step.  When a file exists
        # but cannot be replaced, the step is not recorded and weewxd's first
        # precise reading is off by it: more than CLOCK_MODEL_BREAK and the
        # driver learns the drift afresh; one second or so, and it is taken
        # into the drift and steered back out.  A console being steered
        # never needs --set-time: one that starts off center is brought in by
        # the first decision's jump.  It is for one whose clock was lost.
        if options.info:
            self.show_info(station, clock_path=clock_state_path(config_dict))
        if options.current:
            self.current(station)
        if options.set_interval is not None:
            self.set_interval(station, options.set_interval, options.noprompt)
        if options.set_latitude is not None:
            self.set_latitude(station, options.set_latitude, options.noprompt)
        if options.set_longitude is not None:
            self.set_longitude(station, options.set_longitude, options.noprompt)
        if options.set_altitude is not None:
            self.set_altitude(station, options.set_altitude, options.noprompt)
        if options.set_barometer is not None:
            self.set_barometer(station, options.set_barometer, options.noprompt)
        if options.clear_memory:
            self.clear_memory(station, options.noprompt)
        if options.set_wind_cup is not None:
            self.set_wind_cup(station, options.set_wind_cup, options.noprompt)
        if options.set_bucket is not None:
            self.set_bucket(station, options.set_bucket, options.noprompt)
        if options.set_rain_year_start is not None:
            self.set_rain_year_start(station, options.set_rain_year_start, options.noprompt)
        if options.set_offset is not None:
            self.set_offset(station, options.set_offset, options.noprompt)
        if options.set_transmitter_type is not None:
            self.set_transmitter_type(station, options.set_transmitter_type, options.noprompt)
        if options.set_retransmit is not None:
            self.set_retransmit(station, options.set_retransmit, options.noprompt)
        if options.set_temp_logging is not None:
            self.set_temp_logging(station, options.set_temp_logging, options.noprompt)
        if options.set_time:
            station._clock_path = clock_state_path(config_dict)
            station._clock_save_over = True
            self.set_time(station)
        if options.set_dst:
            self.set_dst(station, options.set_dst)
        if options.set_tz_code is not None:
            self.set_tz_code(station, options.set_tz_code)
        if options.set_tz_offset is not None:
            self.set_tz_offset(station, options.set_tz_offset)
        if options.set_lamp:
            self.set_lamp(station, options.set_lamp)
        if options.dump:
            self.dump_logger(station, config_dict, options.noprompt, options.batch_size)
        if options.logger_summary:
            self.logger_summary(station, options.logger_summary,
                                clock_path=clock_state_path(config_dict))
        if options.start:
            self.start_logger(station)
        if options.stop:
            self.stop_logger(station)

    @staticmethod
    def show_info(station, dest=sys.stdout, clock_path=None):
        """Query the configuration of the Vantage, printing out status
        information"""

        identity = station.protocol.identity()
        try:
            _firmware_date = station.getFirmwareDate().decode('ascii')
        except weewx.WeeWxIOError:
            _firmware_date = "<Unavailable>"
        try:
            _firmware_version = station.getFirmwareVersion().decode('ascii')
        except weewx.WeeWxIOError:
            _firmware_version = '<Unavailable>'

        time_row = station.protocol.onboard_time_row()
        altitude_converted = weewx.units.convert(station.altitude_vt, station.altitude_unit)[0]
        try:
            wind_cup_size = station.wind_cup_size
        except weewx.WeeWxIOError:
            wind_cup_size = '<Unavailable>'

        station.protocol.show_identity(dest, identity, _firmware_date,
                                       _firmware_version)
        print("""    CONSOLE SETTINGS:
      Archive interval:             %d (seconds)
      Altitude:                     %d (%s)
      Wind cup type:                %s
      Rain bucket type:             %s
      Rain year start:              %d
%s
    CONSOLE DISPLAY UNITS:
      Barometer:                    %s
      Temperature:                  %s
      Rain:                         %s
      Wind:                         %s
      """ % (station.archive_interval,
             altitude_converted, station.altitude_unit,
             wind_cup_size, station.rain_bucket_size,
             station.rain_year_start, time_row,
             station.barometer_unit, station.temperature_unit,
             station.rain_unit, station.wind_unit), file=dest)

        try:
            stnlat, stnlon, man_or_auto, dst, gmt_or_zone, \
                zone_code, gmt_offset, tempLogging = station.getStnInfo()
            if man_or_auto == 'AUTO':
                dst = 'N/A'
            if gmt_or_zone == 'ZONE_CODE':
                gmt_offset_str = 'N/A'
                zone_code = time_zone_with_name(zone_code)
            else:
                gmt_offset_str = "%+.1f hours" % gmt_offset
                zone_code = 'N/A'
            print("""    CONSOLE STATION INFO:
      Latitude (onboard):           %+0.1f
      Longitude (onboard):          %+0.1f
      Use manual or auto DST?       %s
      DST setting:                  %s
      Use GMT offset or zone code?  %s
      Time zone code:               %s
      GMT offset:                   %s
      Temperature logging:          %s
        """ % (stnlat, stnlon, man_or_auto, dst, gmt_or_zone, zone_code, gmt_offset_str,
               tempLogging), file=dest)
        except weewx.WeeWxIOError:
            pass

        station.protocol.show_clock(dest, clock_path)
        print("", file=dest)

        # Add transmitter types for each channel, if we can:
        transmitter_list = None
        try:
            transmitter_list = station.getStnTransmitters()
        except weewx.WeeWxIOError:
            transmitter_list = None
        else:
            print("    TRANSMITTERS: ", file=dest)
            print("      Channel   Receive   Retransmit  Repeater    Type", file=dest)
            for tx_id in range(8):
                comment = ""
                transmitter_type = transmitter_list[tx_id]["transmitter_type"]
                retransmit = transmitter_list[tx_id]["retransmit"]
                repeater = transmitter_list[tx_id]["repeater"]
                repeater_str = repeater if repeater else "NONE"
                listen = transmitter_list[tx_id]["listen"]
                if transmitter_type == 'temp_hum':
                    comment = "(as extra temperature %d and extra humidity %d)" \
                              % (transmitter_list[tx_id]["temp"],
                                 transmitter_list[tx_id]["hum"])
                elif transmitter_type == 'temp':
                    comment = "(as extra temperature %d)" \
                              % transmitter_list[tx_id]["temp"]
                elif transmitter_type == 'hum':
                    comment = "(as extra humidity %d)" \
                              % transmitter_list[tx_id]["hum"]
                elif transmitter_type == 'none':
                    transmitter_type = "(N/A)"
                print("         %d      %-8s      %-10s%-5s     %s %s"
                      % (tx_id + 1, listen, retransmit, repeater_str, transmitter_type, comment), file=dest)
            print("", file=dest)

        # Add reception statistics if we can:
        try:
            _rx_list = station.getRX()
            print("""    RECEPTION STATS:
      Total packets received:       %d
      Total packets missed:         %d
      Number of resynchronizations: %d
      Longest good stretch:         %d
      Number of CRC errors:         %d
      """ % _rx_list, file=dest)
        except weewx.WeeWxIOError:
            pass

        # Add barometer calibration data if we can.
        try:
            _bar_list = station.getBarData()
            print("""    BAROMETER CALIBRATION DATA:
      Current barometer reading:    %.3f inHg
      Altitude:                     %.0f feet
      Dew point:                    %.0f F
      Virtual temperature:          %.0f F
      Humidity correction factor:   %.1f
      Correction ratio:             %.3f
      Correction constant:          %+.3f inHg
      Gain:                         %.3f
      Offset:                       %.3f
      """ % _bar_list, file=dest)
        except weewx.WeeWxIOError:
            pass

        # Add temperature/humidity/wind calibration if we can.  None means
        # the console's calibration table failed its own consistency check.
        try:
            calibration_dict = station.getStnCalibration()
        except weewx.WeeWxIOError:
            calibration_dict = None
        if calibration_dict is None:
            print("    OFFSETS:                        <Unavailable>", file=dest)
            print("", file=dest)
            return
        print("""    OFFSETS:
      Wind direction:               %(wind)+.0f deg
      Inside Temperature:           %(inTemp)+.1f F
      Inside Humidity:              %(inHumid)+.0f %%
      Outside Temperature:          %(outTemp)+.1f F
      Outside Humidity:             %(outHumid)+.0f %%""" % calibration_dict, file=dest)
        if transmitter_list is not None:
            # Only print the calibrations for channels that we are
            # listening to.
            for extraTemp in range(1, 8):
                for t_id in range(0, 8):
                    t_type = transmitter_list[t_id]["transmitter_type"]
                    if t_type in ['temp', 'temp_hum'] and \
                            extraTemp == transmitter_list[t_id]["temp"]:
                        print("      Extra Temperature %d:          %+.1f F"
                              % (extraTemp, calibration_dict["extraTemp%d" % extraTemp]),
                              file=dest)
            for extraHumid in range(1, 8):
                for t_id in range(0, 8):
                    t_type = transmitter_list[t_id]["transmitter_type"]
                    if t_type in ['hum', 'temp_hum'] and \
                            extraHumid == transmitter_list[t_id]["hum"]:
                        print("      Extra Humidity %d:             %+.0f %%"
                              % (extraHumid, calibration_dict["extraHumid%d" % extraHumid]),
                              file=dest)
            for t_id in range(0, 8):
                t_type = transmitter_list[t_id]["transmitter_type"]
                if t_type in ['soil', 'leaf_soil']:
                    for soil in range(1, 5):
                        print("      Soil Temperature %d:           %+.1f F"
                              % (soil, calibration_dict["soilTemp%d" % soil]), file=dest)
            for t_id in range(0, 8):
                t_type = transmitter_list[t_id]["transmitter_type"]
                if t_type in ['leaf', 'leaf_soil']:
                    for leaf in range(1, 5):
                        print("      Leaf Temperature %d:           %+.1f F"
                              % (leaf, calibration_dict["leafTemp%d" % leaf]), file=dest)
        print("", file=dest)

    @staticmethod
    def _show_clock(station, dest, clock_path):
        """The console's midnight jump, and what the driver has learned."""
        try:
            jump = station.getDayJump()
        except weewx.WeeWxIOError:
            jump_str = '<Unavailable>'
        else:
            jump_str = ('%.2f s' % jump if jump is not None
                        else 'unknown (0x2E/0x2F do not hold a valid jump: a value and its '
                             'complement, -8 to +8 s)')
        saved = ClockState.load(clock_path) if clock_path else None
        if saved is None:
            state_str, drift_str = 'none saved yet', 'not yet learned'
        else:
            state_str = saved.state + ('' if saved.fallback_reason is None
                                       else ': ' + saved.fallback_reason)
            if saved.coarse and saved.state != ClockState.FALLBACK:
                state_str += ', from whole-second readings (ethernet)'
            drift_str = ('not yet learned' if saved.drift is None
                         else '%+.2f s a day' % saved.drift)
        print("""    CONSOLE CLOCK:
      Midnight jump (EEPROM 0x2E):  %s
      Driver's clock state:         %s
      Learned drift:                %s""" % (jump_str, state_str, drift_str), file=dest)
        for when, what in (saved.log[-5:] if saved is not None else []):
            print("        %s  %s" % (time.strftime('%Y-%m-%d %H:%M', time.localtime(when)), what),
                  file=dest)

    @staticmethod
    def current(station):
        """Print a single, current LOOP packet."""
        print('Querying the station for current weather data...')
        for pack in station.genDavisLoopPackets(1):
            print(weeutil.weeutil.timestamp_to_string(pack['dateTime']),
                  to_sorted_string(pack))

    @staticmethod
    def set_interval(station, new_interval_minutes, noprompt):
        """Set the console archive interval."""

        old_interval_minutes = station.archive_interval // 60
        print("Old archive interval is %d minutes, new one will be %d minutes."
              % (station.archive_interval // 60, new_interval_minutes))
        if old_interval_minutes == new_interval_minutes:
            print("Old and new archive intervals are the same. Nothing done.")
        else:
            ans = weeutil.weeutil.y_or_n("Proceeding will change the archive interval "
                                         "as well as erase all old archive records.\n"
                                         "Are you sure you want to proceed (y/n)? ",
                                         noprompt)
            if ans == 'y':
                station.setArchiveInterval(new_interval_minutes * 60)
                print("Archive interval now set to %d seconds." % (station.archive_interval,))
                # The Davis documentation implies that the log is
                # cleared after changing the archive interval, but that
                # doesn't seem to be the case. Clear it explicitly:
                station.clearLog()
                print("Archive records erased.")
            else:
                print("Nothing done.")

    @staticmethod
    def set_latitude(station, latitude_dg, noprompt):
        """Set the console station latitude"""

        ans = weeutil.weeutil.y_or_n("Proceeding will set the latitude value to %.1f degree.\n"
                                     "Are you sure you wish to proceed (y/n)? " % latitude_dg,
                                     noprompt)
        if ans == 'y':
            station.setLatitude(latitude_dg)
            print("Station latitude set to %.1f degree." % latitude_dg)
        else:
            print("Nothing done.")

    @staticmethod
    def set_longitude(station, longitude_dg, noprompt):
        """Set the console station longitude"""

        ans = weeutil.weeutil.y_or_n("Proceeding will set the longitude value to %.1f degree.\n"
                                     "Are you sure you wish to proceed (y/n)? " % longitude_dg,
                                     noprompt)
        if ans == 'y':
            station.setLongitude(longitude_dg)
            print("Station longitude set to %.1f degree." % longitude_dg)
        else:
            print("Nothing done.")

    @staticmethod
    def set_altitude(station, altitude_ft, noprompt):
        """Set the console station altitude"""
        ans = weeutil.weeutil.y_or_n("Proceeding will set the station altitude to %.0f feet.\n"
                                     "Are you sure you wish to proceed (y/n)? " % altitude_ft,
                                     noprompt)
        if ans == 'y':
            # Hit the console to get the current barometer calibration data and preserve it:
            _bardata = station.getBarData()
            _barcal = _bardata[6]
            # Set new altitude to station and clear previous _barcal value
            station.setBarData(0.0, altitude_ft)
            if _barcal != 0.0:
                # Hit the console again to get the new barometer data:
                _bardata = station.getBarData()
                # Set previous _barcal value
                station.setBarData(_bardata[0] + _barcal, altitude_ft)
        else:
            print("Nothing done.")

    @staticmethod
    def set_barometer(station, barometer_inHg, noprompt):
        """Set the barometer reading to a known correct value."""
        # Hit the console to get the current barometer calibration data:
        _bardata = station.getBarData()

        if barometer_inHg:
            msg = "Proceeding will set the barometer value to %.3f and " \
                  "the station altitude to %.0f feet.\n" % (barometer_inHg, _bardata[1])
        else:
            msg = "Proceeding will have the console pick a sensible barometer " \
                  "calibration and set the station altitude to %.0f feet.\n" % (_bardata[1],)
        ans = weeutil.weeutil.y_or_n(msg + "Are you sure you wish to proceed (y/n)? ",
                                     noprompt)
        if ans == 'y':
            station.setBarData(barometer_inHg, _bardata[1])
        else:
            print("Nothing done.")

    @staticmethod
    def clear_memory(station, noprompt):
        """Clear the archive memory of a VantagePro"""

        ans = weeutil.weeutil.y_or_n("Proceeding will erase all archive records.\n"
                                     "Are you sure you wish to proceed (y/n)? ",
                                     noprompt)
        if ans == 'y':
            print("Erasing all archive records ...")
            station.clearLog()
            print("Archive records erased.")
        else:
            print("Nothing done.")

    @staticmethod
    def set_wind_cup(station, new_wind_cup_type, noprompt):
        """Set the wind cup type on the console."""

        if station.hardware_type != 16:
            print("Unable to set new wind cup type.")
            print("Reason: command only valid with Vantage Pro or Vantage Pro2 station.",
                  file=sys.stderr)
            return

        if new_wind_cup_type not in VantageNext.wind_cup_dict:
            print("Invalid wind cup code %d. Specify '1' for small size; '2' for large size; "
                  "'3' for other (sonic)." % new_wind_cup_type, file=sys.stderr)
            return

        # Where the type is kept depends on the firmware, which the console
        # must say: one that will not, or cannot be read, is not guessed at.
        try:
            if new_wind_cup_type == 3 and not station.has_other_wind_cup:
                print("Unable to set new wind cup type.")
                print("Reason: %s" % VantageNext.NO_OTHER_WIND_CUP, file=sys.stderr)
                return
            old_wind_cup_type = station.wind_cup_type
        except weewx.WeeWxIOError as e:
            print("Unable to set new wind cup type.")
            print("Reason: %s" % e, file=sys.stderr)
            # The console did not answer: a failure, as below.
            sys.exit(1)

        print("Old wind cup type is %d (%s), new one is %d (%s)."
              % (old_wind_cup_type,
                 VantageNext.wind_cup_dict.get(old_wind_cup_type, 'unknown'),
                 new_wind_cup_type,
                 VantageNext.wind_cup_dict[new_wind_cup_type]))

        if old_wind_cup_type == new_wind_cup_type:
            print("Old and new wind cup types are the same. Nothing done.")
        else:
            ans = weeutil.weeutil.y_or_n("Proceeding will change the wind cup type.\n"
                                         "Are you sure you want to proceed (y/n)? ",
                                         noprompt)
            if ans == 'y':
                try:
                    # The code read back and checked: no second read to fail.
                    wind_cup_type = station.setWindCupType(new_wind_cup_type)
                except weewx.WeeWxIOError as e:
                    # The write may or may not have landed.
                    print("Setting the wind cup type failed: %s" % e, file=sys.stderr)
                    print("Check what the console holds with 'weectl device --info'.",
                          file=sys.stderr)
                    # A failure, and no later setter on this command line is
                    # run on a connection whose place may not be known.
                    sys.exit(1)
                print("Wind cup type set to %d (%s)."
                      % (wind_cup_type, VantageNext.wind_cup_dict.get(wind_cup_type, 'unknown')))
            else:
                print("Nothing done.")

    @staticmethod
    def set_bucket(station, new_bucket_type, noprompt):
        """Set the bucket type on the console."""

        # A new code with no collector is named here and refused below, by
        # setBucketType, in the driver's own words.
        print("Old rain bucket type is %d (%s), new one is %d (%s)."
              % (station.rain_bucket_type,
                 station.rain_bucket_size,
                 new_bucket_type,
                 VantageNext.rain_bucket_dict.get(new_bucket_type, 'unknown')))

        if station.rain_bucket_type == new_bucket_type:
            print("Old and new bucket types are the same. Nothing done.")
        else:
            ans = weeutil.weeutil.y_or_n("Proceeding will change the rain bucket type.\n"
                                         "Are you sure you want to proceed (y/n)? ",
                                         noprompt)
            if ans == 'y':
                station.setBucketType(new_bucket_type)
                print("Bucket type now set to %d." % (station.rain_bucket_type,))
            else:
                print("Nothing done.")

    @staticmethod
    def set_rain_year_start(station, rain_year_start, noprompt):

        print("Old rain season start is %d, new one is %d."
              % (station.rain_year_start, rain_year_start))

        if station.rain_year_start == rain_year_start:
            print("Old and new rain season starts are the same. Nothing done.")
        else:
            ans = weeutil.weeutil.y_or_n("Proceeding will change the rain season start.\n"
                                         "Are you sure you want to proceed (y/n)? ",
                                         noprompt)
            if ans == 'y':
                station.setRainYearStart(rain_year_start)
                print("Rain year start now set to %d." % (station.rain_year_start,))
            else:
                print("Nothing done.")

    @staticmethod
    def set_offset(station, offset_list, noprompt):
        """Set the on-board offset for a temperature, humidity or wind direction variable."""
        (variable, offset_str) = offset_list.split(',')
        # These variables may be calibrated.
        temp_variables = ['inTemp', 'outTemp'] + \
                         ['extraTemp%d' % i for i in range(1, 8)] + \
                         ['soilTemp%d' % i for i in range(1, 5)] + \
                         ['leafTemp%d' % i for i in range(1, 5)]

        humid_variables = ['inHumid', 'outHumid'] + \
                          ['extraHumid%d' % i for i in range(1, 8)]

        # Wind direction can also be calibrated.
        if variable == "windDir":
            offset = int(offset_str)
            if not -359 <= offset <= 359:
                print("Wind direction offset %d is out of range." % offset, file=sys.stderr)
            else:
                ans = weeutil.weeutil.y_or_n(
                    "Proceeding will set offset for wind direction to %+d.\n" % offset +
                    "Are you sure you want to proceed (y/n)? ",
                    noprompt)
                if ans == 'y':
                    station.setCalibrationWindDir(offset)
                    print("Wind direction offset now set to %+d." % offset)
                else:
                    print("Nothing done.")
        elif variable in temp_variables:
            offset = float(offset_str)
            if not -12.8 <= offset <= 12.7:
                print("Temperature offset %+.1f is out of range." % (offset), file=sys.stderr)
            else:
                ans = weeutil.weeutil.y_or_n("Proceeding will set offset for "
                                             "temperature %s to %+.1f.\n" % (variable, offset) +
                                             "Are you sure you want to proceed (y/n)? ",
                                             noprompt)
                if ans == 'y':
                    station.setCalibrationTemp(variable, offset)
                    print("Temperature offset %s now set to %+.1f." % (variable, offset))
                else:
                    print("Nothing done.")
        elif variable in humid_variables:
            offset = int(offset_str)
            if not -100 <= offset <= 100:
                print("Humidity offset %+d is out of range." % (offset), file=sys.stderr)
            else:
                ans = weeutil.weeutil.y_or_n("Proceeding will set offset for "
                                             "humidity %s to %+d.\n" % (variable, offset) +
                                             "Are you sure you want to proceed (y/n)? ",
                                             noprompt)
                if ans == 'y':
                    station.setCalibrationHumid(variable, offset)
                    print("Humidity offset %s now set to %+d." % (variable, offset))
                else:
                    print("Nothing done.")
        else:
            print("Unknown variable %s" % variable, file=sys.stderr)

    # Taking the ISS away, and leaving two.  Measured on a Vantage Pro2
    # console, at its keys and over the serial link (EEBWR, then NEWSETUP):
    #
    #   - left with no entry of type 0 (ISS) and channel 1 free, it makes
    #     channel 1 its ISS;
    #   - left with none and channel 1 another station, it runs with no ISS:
    #     the outside temperature and humidity missing, and wind only from a
    #     wind station;
    #   - with two entries of type 0 it followed the lower channel, where
    #     nothing sent, and did not hear the other;
    #   - the listen bit (0x17) did not decide which it followed.
    #
    # So an ISS moved by turning the old channel off and then setting the new
    # one ends on channel 1, with nothing heard.  The other order is safe:
    # the new channel set first, the old one turned off after it, never
    # passes through a table with no ISS.
    #
    # set_transmitter_type therefore asks before a change that leaves no ISS
    # (and -y does not answer for it), and says so when a change leaves a
    # lower channel an ISS as well.  _iss_after decides both, from the table
    # as the console holds it:
    #
    #   The channel named   Another channel            New type   Asked
    #   iss, bit set        none is iss                not iss    yes
    #   iss, bit set        iss, bit set               not iss    no
    #   iss, bit set        iss, bit clear             not iss    yes
    #   iss, bit clear      none is iss with its bit   not iss    yes
    #   iss, bit clear      iss, bit set               not iss    no
    #   iss, either         any                        iss        no
    #   not iss             any                        any        no
    #
    # The channel named is judged by its type alone, as the console measured
    # judges it.  Another channel counts as an ISS that remains only with
    # its bit set as well: an unused channel can read type 0 with its bit
    # clear (see the ISS guess in _setup), and whether every console follows
    # such an entry is not known.  Not counting it errs toward asking.
    NO_ISS_LEFT = (
        "Channel %d is an ISS, and no other channel is an ISS the console is set to listen "
        "to: this\nleaves it with none.\n"
        "A Davis console with no ISS makes channel 1 its ISS when channel 1 is free, and "
        "then follows\nonly channel 1.  When channel 1 is another station it runs with no "
        "ISS: no outside\ntemperature or humidity, and wind only from a wind station.\n"
        "To move the ISS to another channel, set the new channel to ISS first, then turn "
        "this one off.")
    NOT_WITH_Y = "Not done with -y.  To do it, run the command again without -y, at a terminal."
    LOWER_ISS = (
        "Channel %d is also listed as an ISS, and is the lower channel.  A Vantage Pro2 "
        "console was\nmeasured to follow the lower of two ISS channels and not to hear the "
        "other.  If channel %d\nis not the ISS you want, turn it off afterwards "
        "(--set-transmitter-type=%d,10).")

    @staticmethod
    def _iss_after(station, channel, transmitter_type):
        """What setting `channel` to `transmitter_type` does to the console's
        ISS: whether it leaves the console no ISS it is set to listen to,
        and the lowest channel below this one that is also listed as an ISS
        when this one is made one (None when there is none).  See
        NO_ISS_LEFT."""
        if not 1 <= channel <= 8:
            # Not a channel: setTransmitterType says so.
            return False, None
        # An entry whose type the driver has no name for is not an ISS:
        # this is the command that puts one right, and it is not asked
        # about; on another channel it does not hide the ISS from the check.
        transmitters = station.getStnTransmitters()
        kinds = [entry['transmitter_type'] for entry in transmitters]
        others = [number for number in range(1, 9) if number != channel]
        if transmitter_type == 0:
            lower = [number for number in others
                     if number < channel and kinds[number - 1] == 'iss']
            return False, (lower[0] if lower else None)
        remains = any(kinds[number - 1] == 'iss' and transmitters[number - 1]['listen'] == 'active'
                      for number in others)
        return kinds[channel - 1] == 'iss' and not remains, None

    @staticmethod
    def set_transmitter_type(station, transmitter_str, noprompt):
        """Set the transmitter type for one of the eight channels."""

        transmitter_list = transmitter_str.split(',')

        channel = int(transmitter_list[0])

        # Check new channel against the retransmit channel.  EEPROM 0x18
        # (RE_TRANSMIT_TX) holds the ID number the console retransmits on
        # (0 = off), per the Davis serial protocol doc.
        # Warn and stop if new channel is used as retransmit channel.
        retransmit_channel = station._getEEPROM_value(0x18)[0]
        if retransmit_channel == channel:
            print(f"Channel {channel} is used as a retransmit channel.")
            print("Please turn off retransmit function or choose another channel.")
            return

        transmitter_type = int(transmitter_list[1])
        extra_temp = to_int(transmitter_list[2]) if len(transmitter_list) > 2 else None
        extra_hum = to_int(transmitter_list[3]) if len(transmitter_list) > 3 else None
        repeater_id = transmitter_list[4].upper() if len(transmitter_list) > 4 else None
        try:
            # Is it the digit zero?
            if repeater_id is not None and int(repeater_id) == 0:
                # Yes. Set to None
                repeater_id = None
        except ValueError:
            # Cannot be converted to integer. Must be an ID.
            pass
        usetx = 0 if transmitter_type == 10 else 1

        try:
            transmitter_type_name = VantageNext.transmitter_type_dict[transmitter_type]
        except KeyError:
            print(f'Unknown transmitter type ("{transmitter_type}")')
            return

        # Check the temperature station ID
        if transmitter_type_name in ['temp', 'temp_hum']:
            if extra_temp is None:
                print(f'A transmitter of type "{transmitter_type_name}" requires a '
                      f"TEMP station ID")
                return

        # Check the humidity station ID
        if transmitter_type_name in ['hum', 'temp_hum']:
            if extra_hum is None:
                print(f'A transmitter of type "{transmitter_type_name}" requires a '
                      f"HUM station ID")
                return

        # Before anything is asked: does this take the ISS away, or leave
        # two?  See NO_ISS_LEFT.
        leaves_no_iss, lower_iss = VantageNextConfigurator._iss_after(
            station, channel, transmitter_type)
        if leaves_no_iss:
            if noprompt:
                # -y answers for the change the argument names, not for
                # losing the ISS, which it does not say.  A failure: the
                # change asked for was not made, and no later setter on this
                # command line is run after it.
                print(VantageNextConfigurator.NO_ISS_LEFT % channel, file=sys.stderr)
                print(VantageNextConfigurator.NOT_WITH_Y, file=sys.stderr)
                sys.exit(1)
            print(VantageNextConfigurator.NO_ISS_LEFT % channel)
        if lower_iss is not None:
            print(VantageNextConfigurator.LOWER_ISS % (lower_iss, lower_iss, lower_iss))

        msg = f"Proceeding will set channel {channel} " \
              f"to type {transmitter_type:d} " \
              f"({transmitter_type_name}, {VantageNext.listen_dict[usetx]}), " \
              f"repeater: {'OFF' if not repeater_id else repeater_id}\n"
        ans = weeutil.weeutil.y_or_n(msg + "Are you sure you want to proceed (y/n)? ", noprompt)
        if ans == 'y':
            station.setTransmitterType(channel, transmitter_type, extra_temp, extra_hum,
                                       repeater_id)
            msg = f"Set channel {channel} " \
                  f"to type {transmitter_type:d} " \
                  f"({transmitter_type_name}, {VantageNext.listen_dict[usetx]}), " \
                  f"repeater: {'OFF' if not repeater_id else repeater_id}\n"
            print(msg)
            log.info(msg)
        else:
            print("Nothing done.")

    @staticmethod
    def set_retransmit(station, channel_on_off, noprompt):
        """Set console retransmit channel.
        Args:
            station(Vantage): An instance of class Vantage
            channel_on_off (str): A comma separated string. First element is 'ON' or 'OFF'.
                Second element is which channel
            noprompt (bool): True to ask whether the user is sure. Otherwise, don't.
        """


        channel = None
        channel_on_off_list = channel_on_off.strip().upper().split(',')
        on_off = channel_on_off_list[0]
        if on_off == 'OFF':
            channel = 0
        elif on_off == "ON":
            transmitter_list = station.getStnTransmitters()
            if len(channel_on_off_list) > 1:
                channel = int(channel_on_off_list[1])
                if not 1 <= channel <= 8:
                    print("Channel out of range 1..8.")
                    print("Nothing done.")
                    return
                if transmitter_list[channel - 1]["listen"] == "active":
                    print("Channel %d in use. Please select another channel." % channel)
                    print("Nothing done.")
                    return
            else:
                # Pick one for the user
                for i in range(8):
                    if transmitter_list[i]["listen"] == "inactive":
                        channel = i + 1
                        break
            if channel is None:
                print("All Channels in use. Retransmit can't be enabled.")
                print("Nothing done.")
                return
        else:
            print(f"Unrecognized command '{on_off}'. Must be 'ON' or 'OFF'.")
            print("Nothing done.")
            return

        if channel:
            msg = "Proceeding will set retransmit to 'ON' on channel: %d.\n" % channel
        else:
            msg = "Proceeding will set retransmit to 'OFF'.\n"
        ans = weeutil.weeutil.y_or_n(msg + "Are you sure you want to proceed (y/n)? ",
                                     noprompt)
        if ans == 'y':
            station.setRetransmit(channel)
            if channel:
                print("Retransmit set to 'ON' at channel: %d." % channel)
            else:
                print("Retransmit set to 'OFF'.")
        else:
            print("Nothing done.")

    @staticmethod
    def set_temp_logging(station, tempLogging, noprompt):
        """Set console temperature logging to 'LAST' or 'AVERAGE'."""

        msg = "Proceeding will change the console temperature logging to '%s'.\n" % tempLogging.upper()
        ans = weeutil.weeutil.y_or_n(msg + "Are you sure you want to proceed (y/n)? ",
                                     noprompt)
        if ans == 'y':
            station.setTempLogging(tempLogging)
            print("Console temperature logging set to '%s'." % (tempLogging.upper()))
        else:
            print("Nothing done.")

    @staticmethod
    def set_time(station):
        station.protocol.weectl_set_time()

    @staticmethod
    def set_dst(station, dst):
        station.setDST(dst)
        print("Set DST on console to '%s'" % dst)

    @staticmethod
    def set_tz_code(station, tz_code):
        print("Setting time zone code to %d..." % tz_code)
        station.setTZcode(tz_code)
        new_tz_code = station.getStnInfo()[5]
        print("Set time zone code to %s" % time_zone_with_name(new_tz_code))

    @staticmethod
    def set_tz_offset(station, tz_offset):
        offset_int = int(tz_offset)
        h = abs(offset_int) // 100
        m = abs(offset_int) % 100
        if h > 12 or m >= 60:
            raise ValueError("Invalid time zone offset: %s" % tz_offset)
        offset = h * 100 + (100 * m // 60)
        if offset_int < 0:
            offset = -offset
        station.setTZoffset(offset)
        new_offset = station.getStnInfo()[6]
        print("Set time zone offset to %+.1f hours" % new_offset)

    @staticmethod
    def set_lamp(station, onoff):
        print("Setting lamp on console...")
        station.setLamp(onoff)

    @staticmethod
    def start_logger(station):
        print("Starting logger ...")
        station.startLogger()
        print("Logger started")

    @staticmethod
    def stop_logger(station):
        print("Stopping logger ...")
        station.stopLogger()
        print("Logger stopped")

    @staticmethod
    def dump_logger(station, config_dict, noprompt, batch_size=1):
        import weewx.manager
        ans = weeutil.weeutil.y_or_n("Proceeding will dump all data in the logger.\n"
                                     "Are you sure you want to proceed (y/n)? ",
                                     noprompt)
        if ans == 'y':
            with weewx.manager.open_manager_with_config(config_dict, 'wx_binding',
                                                        initialize=True) as archive:
                nrecs = 0
                # Determine whether to use something to show our progress:
                progress_fn = None
                if batch_size == 0:
                    progress_fn = station.protocol.dump_progress

                # Wrap the Vantage generator function in a converter, which will convert the units
                # to the same units used by the database:
                converted_generator = weewx.units.GenWithConvert(
                    station.genArchiveDump(progress_fn=progress_fn),
                    archive.std_unit_system)

                # Wrap it again, to dump in the requested batch size
                converted_generator = weeutil.weeutil.GenByBatch(converted_generator, batch_size)

                print("Starting dump ...")

                for record in converted_generator:
                    archive.addRecord(record)
                    nrecs += 1
                    print("Records processed: %d; Timestamp: %s\r"
                          % (nrecs, weeutil.weeutil.timestamp_to_string(record['dateTime'])),
                          end=' ',
                          file=sys.stdout)
                    sys.stdout.flush()
                print("\nFinished dump. %d records added" % (nrecs,))
        else:
            print("Nothing done.")

    @staticmethod
    def logger_summary(station, dest_path, clock_path=None):

        with open(dest_path, mode="w") as dest:

            VantageNextConfigurator.show_info(station, dest, clock_path=clock_path)

            print("Starting download of logger summary...")

            nrecs = 0
            for (page, index, y, mo, d, h, mn, time_ts) in station.genLoggerSummary():
                if time_ts:
                    print("%4d %4d %4d | %4d-%02d-%02d %02d:%02d | %s"
                          % (nrecs, page, index, y + 2000, mo, d, h, mn,
                             weeutil.weeutil.timestamp_to_string(time_ts)), file=dest)
                else:
                    print("%4d %4d %4d [*** Unused index ***]"
                          % (nrecs, page, index), file=dest)
                nrecs += 1
                if nrecs % 10 == 0:
                    print("Records processed: %d; Timestamp: %s\r"
                          % (nrecs, weeutil.weeutil.timestamp_to_string(time_ts)), end=' ',
                          file=sys.stdout)
                    sys.stdout.flush()
        print("\nFinished download of logger summary to file '%s'. %d records processed." % (
        dest_path, nrecs))


# =============================================================================
#                      Class VantageNextConfEditor
# =============================================================================

class VantageNextConfEditor(weewx.drivers.AbstractConfEditor):
    @property
    def default_stanza(self):
        return """
[VantageNext]
    # This section is for the Davis Vantage series of weather stations.

    # An option shown commented out is one the driver supplies itself.
    # Leave it commented and the driver's own value governs, including a
    # better one a later release might bring.  Uncomment it to pin this
    # station to the value written here.

    # Connection type: serial, ethernet or advantage
    #  serial (the classic VantagePro)
    #  ethernet (the WeatherLinkIP or Serial-Ethernet bridge)
    #  advantage (an advantage console)
    type = serial

    # If the connection type is serial, a port must be specified:
    #   Debian, Ubuntu, Redhat, Fedora, and SuSE:
    #     /dev/ttyUSB0 is a common USB port name
    #     /dev/ttyS0   is a common serial port name
    #   BSD:
    #     /dev/cuaU0   is a common serial port name
    port = /dev/vantage

    # If the connection type is ethernet or advantage, an IP Address/hostname
    # is required:
    host = 1.2.3.4

    # The next three are only for type = advantage, and only if you have two
    # advantage consoles.
    #
    # The IP Address/hostname of the second console, which is read while the
    # first (the one host names) does not answer.  Left commented out, there
    # is no second console.  The value below is only an example of the form.
    #second_host = 1.2.3.5

    # The second console's TCP port:
    #second_tcp_port = 22222

    # Whether to use the second console's own inside temperature and humidity,
    # and the values of its UPS, while it is read.  It is in another room, so
    # they are left out unless this is True:
    #second_inside = False

    # The type of LOOP packet to request: 1 = LOOP1; 2 = LOOP2; 3 = both
    #loop_request = 1

    # The id of your ISS station.  Left commented out, the driver reads it
    # from the console's transmitter table at startup and logs what it
    # settled on ("ISS ID is ..."); check that line if rxCheckPercent looks
    # wrong.  The value below is only an example of the form -- uncomment
    # it to name the id yourself, e.g. if you use a wind meter connected to
    # an anemometer transmitter kit, use its id.
    #iss_id = 1

    # The driver to use:
    driver = user.vantagenext
"""

    def prompt_for_settings(self):
        settings = dict()
        print("Specify the hardware interface: 'serial', 'ethernet' or 'advantage'.")
        print("If the station is connected by serial, USB, or serial-to-USB")
        print("adapter, specify serial.  Specify ethernet for stations with")
        print("WeatherLinkIP interface, and advantage for an advantage console.")
        settings['type'] = self._prompt('type', 'serial', ['serial', 'ethernet', 'advantage'])
        if settings['type'] == 'serial':
            print("Specify a port for stations with a serial interface, for")
            print("example /dev/ttyUSB0 or /dev/ttyS0.")
            settings['port'] = self._prompt('port', '/dev/vantage')
        else:
            print("Specify the IP address (e.g., 192.168.0.10) or hostname")
            print("(e.g., console or console.example.com) for stations with")
            print("an ethernet interface, or for an advantage console.")
            settings['host'] = self._prompt('host')
        return settings

def print_page(ipage):
    print("Requesting page %d/512\r" % ipage, end=' ', file=sys.stdout)
    sys.stdout.flush()

def print_request(request):
    """An advantage console's dump has no pages, and no number of requests
    known beforehand."""
    print("Request %d\r" % (request + 1), end=' ', file=sys.stdout)
    sys.stdout.flush()

# Define a main entry point for basic testing of the station without weewx
# engine and service overhead.  Invoke this as follows from the weewx root directory:
#
# PYTHONPATH=bin python -m user.vantagenext


if __name__ == '__main__':
    import optparse

    import weewx
    import weeutil.logger

    weewx.debug = 1

    weeutil.logger.setup('vantagenext', {})

    usage = """Usage: python -m user.vantagenext --help
       python -m user.vantagenext --version
       python -m user.vantagenext --print-loop-packets [--port=PORT] [--iss-id=ISSID]"""

    parser = optparse.OptionParser(usage=usage)
    parser.add_option('--version', action='store_true',
                      help='Display driver version')
    parser.add_option('--print-loop-packets', dest='print_loop_packets', action='store_true',
                      help='Read from the Vantage console and print loop packets.  WeeWX cannot be running.  Optionally specify --port=PORT --iss-id=ISSID')
    parser.add_option('--port', default='/dev/vantage',
                      help='Serial port to use in --print-loop-packets. Default is "/dev/vantage"',
                      metavar="PORT")
    parser.add_option('--iss-id', dest='iss_id', default=1,
                      help='The station number of the ISS. Default is 1',
                      metavar="ISSID")
    (options, args) = parser.parse_args()

    if options.version:
        print("VantageNext driver version %s" % DRIVER_VERSION)
        exit(0)

    if options.print_loop_packets:
        vantagenext = VantageNext(connection_type = 'serial', port=options.port, iss_id=options.iss_id)

        for packet in vantagenext.genLoopPackets():
            print(packet)
