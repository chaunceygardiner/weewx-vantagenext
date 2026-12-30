---
title: Installation
layout: default
nav_order: 2
description: Installing weewx-vantagenext, switching a station over from WeeWX's built-in Vantage driver, confirming the driver is running, and uninstalling.
---

# Installation

[weewx-vantagenext manual](https://chaunceygardiner.github.io/weewx-vantagenext/) ·
[weewx-vantagenext on GitHub](https://github.com/chaunceygardiner/weewx-vantagenext) ·
[Report an issue](https://github.com/chaunceygardiner/weewx-vantagenext/issues)

---

weewx-vantagenext requires WeeWX 5 and Python 3.9 or later.  That is a newer Python than
WeeWX itself requires (3.7), so check the Python that runs your WeeWX before installing:

```
python3 --version                      # a package install
~/weewx-venv/bin/python --version      # a pip install
```

On an older Python the installer stops with `weewx-vantagenext requires Python 3.9 or later`
and changes nothing.  It has no other dependencies.

## Install

1. Download
   [weewx-vantagenext.zip](https://github.com/chaunceygardiner/weewx-vantagenext/releases/latest/download/weewx-vantagenext.zip).

1. Install it.

   On a pip install `weectl` lives in the virtual environment, so activate it first (yours
   may sit elsewhere; `~/weewx-venv` is the usual place):

   ```
   source ~/weewx-venv/bin/activate
   weectl extension install weewx-vantagenext.zip
   ```

   On a Debian or Red Hat package install there is no environment to activate and `weectl`
   is already on the path:

   ```
   weectl extension install weewx-vantagenext.zip
   ```

   No `sudo`: that install put your account in the `weewx` group, which owns the files.  If
   you installed WeeWX in this same login session, log out and back in first so the group
   membership takes effect.

1. Select the driver.  In the `[Station]` section of `weewx.conf`:

   ```
   [Station]
       station_type = VantageNext
   ```

1. Point the driver at the console.  The installer added a `[VantageNext]` section with
   placeholder values; edit the connection type and the port or host:

   ```
   [VantageNext]
       type = serial
       port = /dev/ttyUSB0
   ```

   For a WeatherLinkIP, `type = ethernet` and `host =` its address.  For an advantage
   console, see [An advantage console](#an-advantage-console).

   See [Switching from the built-in driver](#switching-from-the-built-in-driver) if
   `weewx.conf` already has a working `[Vantage]` section — nearly everyone's does.

1. Restart WeeWX.

## Switching from the built-in driver

The two drivers read their settings from different sections — `[Vantage]` and
`[VantageNext]` — and neither reads the other's.  So carry your settings across:

- **`type`, and `port` or `host`.**  Copy these.  They are the only options the driver
  cannot run without.
- **`iss_id`.**  Think before copying it.  Left out, the driver works out the ISS from the
  console itself and logs what it found; a copied value suppresses that forever.  See
  [`iss_id`](configuration.md#iss_id).
- **Anything else you had changed** (`loop_request`, `max_tries` and so on): copy it.  The
  option names and meanings are the same.
- **Leave everything else commented out**, as the installer wrote it.  See
  [the commented-out convention](configuration.md#options-shown-commented-out).
- **The console clock needs nothing.**  The driver reads the console's midnight jump and
  learns its drift by itself; see [Keeping the console clock](clock.md).

The `[Vantage]` section can stay where it is.  Nothing reads it while `station_type` is
`VantageNext`, and it is what you go back to if you ever switch back.

Nothing about the console or the database changes.  The archive keeps its records, the
console keeps its settings, and the first thing the new driver does is the same hardware
catch-up the old one did.

### About the port

A USB-attached console usually shows up as `/dev/ttyUSB0`, but the number can differ, and
can change across reboots if other USB serial devices are attached.  Many installations
therefore use a udev rule that gives the console a stable name such as `/dev/vantage`, and
that is what the installer writes as its placeholder.  If `weewx.conf` already names a port
that works, keep it.

A udev name brings one trap of its own: the symlink is sometimes not there yet when WeeWX
starts at boot.  The driver allows for that — if the port cannot be opened it waits five
seconds and tries once more before giving up.

## Confirming it took

The driver announces itself in the log at startup, with its version and the options it is
running with:

```
INFO user.vantagenext: Driver version is 3.5
INFO user.vantagenext: type               : serial (weewx.conf)
INFO user.vantagenext: port               : /dev/vantage (weewx.conf)
INFO user.vantagenext: baudrate           : 19200 (default)
INFO user.vantagenext: timeout            : 5.0 s (default)
INFO user.vantagenext: wait_before_retry  : 1.2 s (default)
INFO user.vantagenext: command_delay      : 0.5 s (default)
INFO user.vantagenext: max_tries          : 4 (default)
INFO user.vantagenext: iss_id             : read from the console (default)
INFO user.vantagenext: model_type         : 2 (default)
INFO user.vantagenext: loop_request       : 1 (default)
INFO user.vantagenext: time change windows derived from the OS timezone database
INFO user.vantagenext: time_change_window : 2027: 2027-03-14 01:55:00-2027-03-14 03:05:00
...
INFO user.vantagenext: ISS ID is 1
INFO user.vantagenext: Hardware name: Vantage Pro2
INFO user.vantagenext: Clock: the console's midnight jump is 4.00 s; learning its drift.
```

Every option the driver reads is listed with the value it is using, and after it whether
that value came from `weewx.conf` or is the default.  An option you set that shows
`(default)` is misspelled, or is in some section other than `[VantageNext]`.  A WeatherLinkIP
lists `host`, `tcp_port` and `tcp_send_delay` in place of `port` and `baudrate`.  An advantage
console lists `host` and `tcp_port`, the three `second_` options if a second console is named,
and no `command_delay`, which it does not use.

`iss_id : read from the console` is not a fault: it means the option is not set, and the
`ISS ID is ...` line a moment later says what the driver read.  The `time_change_window`
lines are explained in [Daylight-saving time changes](dst.md), and the `Clock:` line, at the
first clock check, in [Keeping the console clock](clock.md#the-clock-lines-in-the-log).

If those lines are missing, WeeWX is still running another driver: check `station_type`.

## An advantage console

An advantage console (3.5) is a computer that listens to the Davis transmitters itself and
answers on the network as a Davis console does.  Its radio receiver and antenna are in a pod
of their own, on a USB cable.  An advantage station is a wireless temperature and humidity
station, which an advantage console or a Davis Vantage Pro2 console receives.  Neither is
generally available yet.

<img src="images/advantage-console.jpg" width="300" alt="An advantage console on a wall: a square white box, its grooved cover with the name Advantage cut into it, and slatted vents down the right side, the lower ones lit green">
<img src="images/advantage-console-pod.jpg" width="131" alt="The console's radio pod on a wall: a narrow white box with a black antenna on top and a cable below">
<img src="images/advantage-station.jpg" width="161" alt="An advantage station on a wall: a square white box with a black antenna at its top left, and slatted vents down the right side, the lower ones lit green">

*The console, its pod, and a station.*

To read one, set the type to `advantage`:

```
[VantageNext]
    type = advantage
    host = console1.example.com
```

Set `loop_on_init = 1` at the top of `weewx.conf` as well: the console does not answer for a
few seconds while it restarts, as for an upgrade, and without it a WeeWX that starts just then
stops.  The console's port has no password, as a WeatherLinkIP's has none, and anyone who can
reach it can change the console's settings or clear its archive, so keep it on a network you
trust.

What `type = advantage` gives you:

- **LOOP1 and LOOP2 together, and a lot more.**  A Davis console sends one kind of packet or
  the other, or takes turns.  An advantage console sends all the fields of both in every
  packet, every two seconds, and with them the finer values, the UPS and the rest of what
  follows.
- **A console that does not go deaf.**  A Davis console loses its transmitter for about a
  minute every time its clock is set, and on some nights for minutes just after midnight
  ([What a clock set costs](clock.md#what-a-clock-set-costs)).  An advantage console listens
  straight through midnight, and its clock is never set by the driver.
- **No LOOP packets missed during downloads.**  After each archive download, and after a
  connection that was lost, the console sends the packets that went by meanwhile, for up to
  ten minutes back.  Those it cannot send, as when the console itself was restarting, are
  logged with their number.  See [An advantage console](recovery.md#an-advantage-console).
- **The right time on every reading.**  The console stamps each LOOP packet and archive record
  itself, so WeeWX counts a gust in the same archive period the console does, and the
  repeated hour when the clocks go back is not ambiguous.  See
  [The time](#the-time), below.
- **Finer values.**  Humidities, extra temperatures, dew point, heat index, wind chill, THSW
  and solar radiation come in tenths, UV in hundredths, and the barometer, station pressure
  and altimeter in ten-thousandths of an inch.  Archive records have the same finer
  humidities, extra temperatures, THSW, radiation, UV and barometer, the highest radiation and
  UV among them, with the average wind in tenths of a mile an hour and the wind directions in
  whole degrees.
- **Reception that is counted, not estimated.**  The console counts the packets it heard and
  the packets that were due, for every station it listens to.  `rxCheckPercent` is the ISS's
  figure, and `rxCheckPercentId1` to `rxCheckPercentId8` are each station's, by transmitter ID.
- **Complete archive records.**  Every extra temperature and humidity station, `THSW`, the
  UPS's values and the transmitters' battery flags (`txBatteryStatus`) are in the records too,
  so records fetched after WeeWX was stopped have them all.  And the console never overwrites
  a record, where a Davis console keeps its newest 2,560, about nine days at five minutes: a
  WeeWX that was off for a month gets the whole month.
- **Many computers at once.**  A WeatherLinkIP serves one connection at a time.  An advantage
  console serves several WeeWX computers together, each with its own packets and its own place
  in the archive.
- **The UPS the console runs from,** if it has one that apcupsd supports
  ([The UPS](#the-ups)).  `consBatteryVoltage` is its battery's voltage,
  `upsRuntime` the runtime left in seconds, `upsCharge` the charge in percent, and
  `upsOnBattery` 1 while it runs on its battery.
- **A second console to fall back on,** if you have one: see
  [A second console](#a-second-console).

### The time

The console and the computer that runs WeeWX both keep network time, and agree to within
microseconds when both take it from a good time server on the same network.  From internet
time servers they typically agree to a few milliseconds.  Either way WeeWX's `Clock error`
line reads zero, or a hundredth of a second or so, at every clock check.  There is nothing to
set and nothing to steer.  Every time WeeWX stores is the console's, so keep a time service
running on it.  The driver warns if the console says its clock is not synchronized.  See [An
advantage console](clock.md#an-advantage-console).

### The UPS

A UPS is optional.  The console reads one through apcupsd, installed and running on the
console itself, which supports nearly every APC model and some others.  Without one, the four
UPS values are missing.  Some models do not report every value, and one that yours does not
report stays missing.

### Optional columns

Adding columns to WeeWX's database is optional, and everything works without them.  WeeWX's
database has no column for `THSW`, for the reception figures by transmitter ID or for three of
the UPS values.  They reach every service that sees the packet or the record either way.  Add a
column only for a value you want kept, for graphs and history, with WeeWX stopped:

```
weectl database add-column THSW --type=REAL
weectl database add-column rxCheckPercentId3 --type=REAL
```

Add these three only if the console has a UPS that apcupsd supports.  Without one there is
nothing to put in them:

```
weectl database add-column upsRuntime --type=REAL
weectl database add-column upsCharge --type=REAL
weectl database add-column upsOnBattery --type=REAL
```

Reports that `weewxd` runs know their units.  `weectl report run` does not load the driver, so
for it add the names you use to `user/extensions.py`:

```python
import weewx.units
weewx.units.obs_group_dict['upsRuntime'] = 'group_deltatime'
weewx.units.obs_group_dict['upsCharge'] = 'group_percent'
weewx.units.obs_group_dict['upsOnBattery'] = 'group_count'
weewx.units.obs_group_dict['rxCheckPercentId3'] = 'group_percent'
```

### What you may notice

- **Radiation above 0 a little earlier at dawn and a little later at dusk.**  In the weakest
  light a Davis console shows 0 W/m² where this one shows 1.8 or 3.5.
- **`loop_request` is not used,** since every packet already has both kinds.  If it is in
  `weewx.conf`, a line in the log says so.
- **The forecast icon and rule are not a forecast.**  They are in every packet, as a Davis
  console's are, but this console sends fixed values for them.
- **The console's own dew point, heat index, wind chill, station pressure and altimeter** are
  in every packet, and WeeWX uses those unless `[StdWXCalculate]` says `software`.
- **No `rxCheckPercent` in a record now and then,** when no packet of the ISS was due in it:
  the console had just started, or its list of stations was just changed.  On a console set
  up with no ISS but with a wind station, an anemometer on a transmitter of its own, the
  figure is the wind station's.
- **`upsOnBattery` in an archive record is 1 if the UPS was on battery at any time in it.**
  The other UPS values are the last of the interval.  A value the console does not know is
  missing.
- **With `record_generation = software`** WeeWX makes its records from the LOOP packets, which
  carry no reception figures, so only the records caught up at a start have those.

### In the log

```
INFO user.vantagenext: type               : advantage (weewx.conf)
INFO user.vantagenext: host               : console1.example.com (weewx.conf)
INFO user.vantagenext: tcp_port           : 22222 (default)
...
INFO user.vantagenext: time change windows: not used with type = advantage
INFO user.vantagenext: Advantage console console1: version 0.2, protocol 9.
```

The last line is the console's answer when the driver asks who it is, which it does every
time it opens the connection.  A `type = advantage` pointed at a Davis console or a
WeatherLinkIP stops there, about five seconds after it began, with an ERROR line that says
so (a console that was asleep is reported as one that did not answer, with the same
advice); nothing has been written to the console.  Use `type = ethernet` for those.

An advantage console also answers to `type = ethernet`.  It is then a Davis console like any
other: what this manual says of a WeatherLinkIP applies to it, and nothing in this section
does.

## A second console

With `type = advantage`, `weewx.conf` may name a second advantage console (3.5).  WeeWX reads
it while the first does not answer, so that live data does not stand still, and goes back to
the first by itself:

```
[VantageNext]
    type = advantage
    host = console1.example.com
    second_host = console2.example.com
```

A second console stands where it hears the same transmitters as the first.  Both stamp their
LOOP packets with the same even seconds and keep ten minutes of them, and both make the same
archive records, so the driver asks either one for what follows the last packet it received.

**The two consoles' clocks must be closely in step** with each other.  The time on each LOOP packet and
record is what ties the two together.  A second console whose clock is more than a second from
the first's is not used, and the log says so; live data then stands still while the first is
away, as it does with one console.

When WeeWX starts and the first console answers, the driver connects to the second once and
says whether it can be used, so look for the line after naming one:

```
INFO user.vantagenext: The second console, console2.example.com, answers, and is read when the first, console1.example.com, does not.
```

**When it changes.**  A console that closes its connection is tried again at once and after
five seconds.  If it is back by then, as it is after an upgrade, nothing changes.  If not, the
second is read from there, about five seconds after the first was lost, or six or seven when
the first console's computer no longer answers at all.  A console that goes silent is given up
after one read timeout, five seconds.  So is one that still answers and sends no data.

**When it goes back.**  Once a minute, between two LOOP packets, the driver asks the first
console for its last minute of packets.  When it has the whole minute, the driver reads the
first again.  So it is back one to two minutes after the first console is.

**What is left out.**  The second console's inside temperature and humidity are another
room's, and the battery voltage and the UPS values it sends are those of the UPS it runs
from.  While it is read, `inTemp`, `inHumidity`, `insideAlarm`, `consBatteryVoltage`,
`upsRuntime`, `upsCharge` and `upsOnBattery` are not in the LOOP packets, nor in the archive
records.  WeeWX fills the record of an interval the two consoles share from the first one's packets.
Set `second_inside = true` to use the second console's values instead.

If your `[StdCalibrate]` section copies an inside reading to another name, as
`extraTemp3 = inTemp` does, there is nothing to copy while the second console is read.  Copy it
to a name the console does not send: a name it does send, such as `extraTemp2` at a station
with two extra temperature stations, then holds that station's reading.

**Rain.**  Each console counts the day's rain for itself, so the first LOOP packet after a
change carries no rain.  The archive record has what fell.

**Reception.**  A console fills in packets it missed from its peer, if it has one, and those do
not count in `rxCheckPercent`, which is of what its own radio heard.  So a record can be
complete with a figure under 100.

**Archive records.**  They come from whichever console is read.  One case waits for the first:
if the second console's records begin after the last one WeeWX stored, WeeWX could not go back
for the earlier ones once it had those.  So none are taken until the first console returns,
for up to twelve hours, and the log says so.

**What the two must have alike.**  The driver cannot correct these:

- the time, as above;
- the archive interval.  A second console with another one is not used, and the log says so,
  since records of two lengths would count the same rain twice;
- the transmitters listened to, the calibration offsets, the barometer correction, the wind
  cup, the latitude, longitude and elevation, the time zone, whether records hold average or
  final temperatures, and the start of the rain year;
- the totals of the month and the year, rain and ET, if a page of yours shows those the LOOP
  packets carry.  Each console counts them from the day it was set up.

Name each console as the other's peer too, so that each fills what the other missed while it
was stopped.

`weectl device` never reads the second console, and changes settings on the first alone.  If
both consoles are away when WeeWX starts, it does what it does with one: it stops, unless
`loop_on_init` is set in `weewx.conf`.

## What the installer writes

One section, `[VantageNext]`, and nothing else: no services, no reports, no database.
Four options are written live — `type`, `port`, `host` and `driver` — and five are written
commented out: `loop_request`, `second_tcp_port` and `second_inside`, showing the driver's own
default, and `iss_id` and `second_host`, each showing an example of the form, since left out
the driver finds the ISS itself and there is no second console.  The options hardly anyone
changes are not written at all.  [Configuration](configuration.md)
covers every option, written or not.

`host` is written even on a serial station, with a placeholder address.  It is ignored
unless `type = ethernet` or `type = advantage`.

## Upgrading

Run the same `weectl extension install` command, then restart WeeWX.  An upgrade never
rewrites your `[VantageNext]` section, so check [Upgrading](upgrading.md) for anything a
release asks you to change by hand.

## Uninstalling

Set `station_type` back first — to `Vantage`, for the built-in driver — and then:

```
weectl extension uninstall VantageNext
```

and restart WeeWX.  Uninstalling removes `vantagenext.py` and the `[VantageNext]` section.

Two things stay.  The driver's own record of the console clock, `vantagenext/clock.json` in
the archive directory, is not removed; delete it if you like.  And the console keeps the
midnight jump the driver last wrote, which suits it better than the one it came with: no
driver needs to know about it.
