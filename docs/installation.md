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

An advantage console (3.5) is a computer that runs the advantage-console program: it listens
to the Davis transmitters itself and answers on the network as a Davis console does.  The
advantage-console program is still under development.  The driver can talk to one in two
ways.

With `type = ethernet` it is a Davis console like any other, and everything in this manual
applies to it as it does to a WeatherLinkIP.

With `type = advantage` the driver asks for its LOOP packets, its archive records and its
time with the console's own commands, in which the console stamps everything with its own
time:

```
[VantageNext]
    type = advantage
    host = console1.example.com
```

**The console is the one source of time.**  Every time WeeWX stores is the console's, so the
console's clock must be right: if it is 20 seconds fast, every reading is stored under a time
20 seconds too late.  A wrong clock on the computer that runs WeeWX does not change those
times, but keep it right too.  WeeWX turns away an archive
record that is ahead of its own clock by more than `archive_delay`, and takes it at the next
download instead: with that computer more than twice `archive_delay` behind the console (30
seconds, at WeeWX's default), every record is stored one archive interval late, under its own
time.  The usual way is for both to keep network time.  WeeWX's `Clock error` line gives the difference at every
clock check ([An advantage console](clock.md#an-advantage-console)).

What `type = advantage` changes:

- **Every LOOP packet carries the console's time,** and the driver uses it as it arrives.
  WeeWX therefore counts each packet in the archive period the console counted its readings
  in.  With a Davis console a packet is stamped by the computer when it is read, and one
  read just after an archive interval ends can hold a gust the console put in the interval
  before.
- **LOOP packets missed are sent again.**  After each archive download, and after a
  connection that was lost, the console sends the packets the driver missed, for up to ten
  minutes back.  Those it cannot send, the packets of a restart of its receiver among them,
  are logged with their number.  See [An advantage console](recovery.md#an-advantage-console).
- **Every archive record carries its own time too,** so the repeated hour when the clocks go
  back is not ambiguous and the time change windows are not used.  See
  [An advantage console](dst.md#an-advantage-console).
- **The console keeps its own clock.**  The driver steers and sets nothing, and warns when
  the clock is wrong.  See [An advantage console](clock.md#an-advantage-console).
- **Finer values, from a console that speaks protocol 2.**  Every LOOP packet then has all
  the fields of both Davis packets, LOOP1 and LOOP2, every two seconds, and `loop_request`
  is not used.  Humidities, extra temperatures, dew point, heat index, wind chill and THSW
  come in tenths, and the barometer, station pressure and altimeter in ten-thousandths of
  an inch, where the Davis packets round them.  Each archive record's humidities and extra
  temperatures come in tenths too, its average wind in tenths of a mile an hour, its
  barometer in ten-thousandths of an inch, and its wind directions in whole degrees in
  place of compass points.  The driver asks for these
  from any console that says protocol 2 or later, and from one that says 1 it reads the
  Davis values as before.  Since every packet carries the console's dew point, heat index,
  wind chill, THSW, station pressure and altimeter, WeeWX takes those (it prefers the
  console's values unless `[StdWXCalculate]` says `software`) where, with LOOP1 packets,
  it worked them out itself.
- **A true reception figure, from a console that speaks protocol 3.**  A record does not
  always cover its whole archive interval: the first one after the console's receiver starts
  covers only the seconds since the start, and `rxCheckPercent`, worked out against a whole
  interval's packets, reads low for it however well the transmitter was heard.  A protocol 3
  console sends with each record how long it listened for the ISS, and the driver works the
  figure out against the packets due in that time.  It is then reception while the receiver
  was listening: the time it was down shows as LOOP packets not received and as records the
  console did not make, not as a low figure.  A record in which less than one packet was due
  has no `rxCheckPercent` (in under one transmit period, hearing nothing proves nothing), and
  neither has one in whose interval the ISS's transmitter ID was changed.  A record that
  covers only a few seconds has a coarse figure: with two or three packets due, one packet
  is tens of percent, and it can read under 100 with nothing missed.  Each record also
  carries the length of its own interval, which the driver stores as the record's
  `interval`: a record made before the archive interval was changed keeps its length, and a
  two-hour record across the night the clocks go back is three hours.  LOOP packets are
  protocol 2's.  The driver asks for this from any console that says protocol 3 or later.
- **Every station's reception, counted, from a console that speaks protocol 4.**  The
  console counts, for each transmitter it listens to, the packets it heard and the packets
  that were due, and sends both with each record.  `rxCheckPercent` is then the ISS's
  packets heard over those due: a count, where otherwise it is an estimate from the
  transmitter's nominal period, so a record heard in full reads 100 and a record of a few
  seconds is no longer coarse.  The ISS is the transmitter the record itself names as the
  ISS, so `iss_id` plays no part in the figure.  A record in whose interval the console's
  list of stations was changed has its figure from the packets since the change.  Only a
  record in which no packet of the ISS was due has none: the console had not yet found the
  ISS, after its receiver started or after its list of stations was changed.  On a console
  set up with no ISS but with a wind station (an anemometer on a transmitter of its own), the
  figure is the wind station's, in the same way.  With neither, none of its records has one.

  Each record also carries the same figure for every station, by transmitter ID:
  `rxCheckPercentId1` to `rxCheckPercentId8`.  The ISS has one too, so with the ISS on ID 2
  `rxCheckPercentId2` is the same number as `rxCheckPercent`.  An ID the console does not
  listen to has none, and neither has a station with no packet due in the record.  A console
  set up with no ISS sends the figures of the stations it has.  WeeWX's
  database has no column for these names: they reach every service that sees the record,
  and are stored only once you add a column, with WeeWX stopped:

  ```
  weectl database add-column rxCheckPercentId3 --type=REAL
  ```

  Reports that `weewxd` runs know the eight names as percentages.  `weectl report run` does
  not load the driver, so for it add the names you use to `user/extensions.py`:

  ```python
  import weewx.units
  weewx.units.obs_group_dict['rxCheckPercentId3'] = 'group_percent'
  ```

  With `record_generation = software` WeeWX makes its records from the LOOP packets, which
  carry no reception figure, so only the records caught up at a start have these, as with
  `rxCheckPercent`.  A service that publishes every value of a record will publish them.
  The record's `interval` and the LOOP packets are as with protocol 3.  The driver asks for
  this from any console that says protocol 4 or later.
- **Solar radiation and UV, finer, from a console that speaks protocol 5.**  A Davis
  console gives solar radiation in whole W/m² and UV in tenths of an index, and its archive
  record holds the mean of readings that were each rounded first.  A protocol 5 console
  sends radiation in tenths of a W/m² and UV in hundredths of an index: in every LOOP
  packet (`radiation`, `UV`), and in every archive record as the mean of the interval's
  readings, each converted once (`radiation`, `UV`), and as the highest of them
  (`highRadiation`, `highUV`).  The record's mean is then the true mean of what the sensor
  read, where the Davis figure differs from it by 1 W/m² in about one record in eight.

  Two things follow that you may see.  The day's highest radiation shown while the day is
  under way comes from the LOOP packets, so it is in tenths too.  And in weak light the
  figure is no longer 0: a Davis console shows 0 W/m² for the two weakest readings its
  sensor gives, and this console sends them as 1.8 and 3.5, so anything that takes
  radiation above 0 to mean daylight sees it a little earlier at dawn and a little later
  at dusk.

  Where the console has no finer value for a sensor, the Davis value is used, as it comes
  in the same packet or record.  In a record, a sensor's mean and its high are used together
  or not at all.  `highRadiation` and `highUV` are in a record wherever
  the console has a reading, as a Davis console's are, and WeeWX's database has no column
  for either: they reach every service that sees the record.  Everything else in the
  packets and records is as with protocol 4.  The driver asks for this from any console
  that says protocol 5 or later.
- **The UPS, from a console that speaks protocol 7.**  The console runs from a UPS and
  reads it through apcupsd.  Every LOOP packet then carries four of its values:
  `consBatteryVoltage`, the UPS battery's voltage; `upsRuntime`, the runtime it has left,
  in seconds; `upsCharge`, its charge, in percent; and `upsOnBattery`, 1 while it runs on
  its battery and 0 while it does not.  A value the console does not know (apcupsd is not
  answering, or has lost the UPS) is None, the voltage included: a console's ordinary LOOP
  packet would say 0 volts.

  WeeWX makes each record's value from the LOOP packets of its interval (records the console
  sends carry none before protocol 9, below).  The driver tells WeeWX how: the last runtime
  and charge of the interval, as WeeWX already does for the voltage, and for `upsOnBattery`
  1 if the UPS was on battery at any time in it.  The last value is the last one known, so a
  record in which apcupsd stopped answering part way through holds the value read before it
  did, and a record in which no value was known holds none.  This assumes `loop_hilo` is on,
  as it is unless weewx.conf turns it off.  An `[Accumulator]` entry in weewx.conf that
  names one of the three replaces the driver's for that field whole, as such an entry
  replaces WeeWX's own, so give it an `extractor` too.

  `consBatteryVoltage` has a column in WeeWX's database; the other three do not, and are
  stored only once you add their columns, with WeeWX stopped:

  ```
  weectl database add-column upsRuntime --type=REAL
  weectl database add-column upsCharge --type=REAL
  weectl database add-column upsOnBattery --type=REAL
  ```

  Until then they reach every service that sees the packet or the record.  Reports that
  `weewxd` runs know their units (seconds, percent and a count); for `weectl report run`,
  which does not load the driver, add the names you use to `user/extensions.py`:

  ```python
  import weewx.units
  weewx.units.obs_group_dict['upsRuntime'] = 'group_deltatime'
  weewx.units.obs_group_dict['upsCharge'] = 'group_percent'
  weewx.units.obs_group_dict['upsOnBattery'] = 'group_count'
  ```

  `weectl device --current` shows a Davis LOOP packet, so its voltage is the console's
  ordinary one (0 when unknown) and it shows none of the three.  Everything else in the
  packets and records is as with protocol 5.  The driver asks for this from any console
  that says protocol 7 or later; one that says 6 is read as one that says 5.
- **Every extra station in the archive records, from a console that speaks protocol 8.**  A
  Davis archive record has room for extra temperatures 1 to 3 and extra humidities 1 and 2.
  The LOOP packets carry all seven of each, and WeeWX fills a record in from them, but only
  for the time it was running: a record fetched after an outage had nothing for the other
  stations.  A protocol 8 console sends the rest in the record too (`extraTemp4` to
  `extraTemp7`, `extraHumid3` to `extraHumid7`), in tenths, so they are there for every
  record the console made.  WeeWX's extended schema, the one a new WeeWX 5 station gets, has
  a column for each.  A station that is not there has no field.  Everything else in the
  packets and records is as with protocol 7.  The driver asks for this from any console
  that says protocol 8 or later.
- **The UPS, THSW and the battery flags in the archive records, from a console that speaks
  protocol 9.**  WeeWX has six fields from LOOP packets alone, since no Davis archive
  record has them: the UPS's four (`consBatteryVoltage`, `upsRuntime`, `upsCharge` and
  `upsOnBattery`), `THSW`, and `txBatteryStatus`, the transmitters' low-battery flags.  A
  record fetched after WeeWX was stopped, or cut off from the console, had none of them.
  A protocol 9 console sends all six in each record, made as WeeWX would have made them
  from the LOOP packets of the interval: the last voltage, runtime, charge and flags,
  `upsOnBattery` 1 if the UPS was on battery at any time, and the mean `THSW`.  Each is in
  the unit its LOOP packet has.

  A field the console had no value for in the interval (the UPS was not answering, there
  was no THSW, or the record was made before the console could keep it) is left out of the
  record, and WeeWX fills it from the LOOP packets it received, as it did before.  A value
  the console does send is the record's, in place of the one WeeWX would have made, so an
  `[Accumulator]` entry for one of the six then decides only a field the console left out.
  A UPS block the console's rules do not allow is not used, and neither are battery flags
  that are not a byte of them; each is logged for the record:

  ```
  ERROR user.vantagenext: ADVDMP: the record stamped 1794744000 has a UPS block the console's rules do not allow (5460, 1920, 1000 and 2).  It is not used.
  ERROR user.vantagenext: ADVDMP: the record stamped 1794744000 has transmitter battery flags the console's rules do not allow (256).  They are not used.
  ```

  While a second console is read its UPS's four are left out of its records, as they are of
  its LOOP packets ([A second console](#a-second-console)).  The columns are as for protocol
  7: `consBatteryVoltage` and `txBatteryStatus` have theirs in WeeWX's database, and `THSW`
  and the three `ups` fields are stored once you add theirs (for THSW, `weectl database
  add-column THSW --type=REAL`).  The LOOP packets are as with protocol 7.  The driver asks
  for this from any console that says protocol 9 or later.
- **The rain of the week and of the calendar year, from a console that speaks protocol
  10.**  A Davis console keeps the rain of the day, the month and one year, which begins in
  the month its owner sets.  A protocol 10 console keeps two totals more, and every LOOP
  packet carries them: `weekRain`, the rain since the week began, and `calendarYearRain`,
  the rain since January 1.  The week begins on Sunday unless the console's owner sets
  another day.  Where the rain year begins in January, `calendarYearRain` and `yearRain`
  are counts of the same rain.

  Each is None until the console knows it: until its week or its year next begins, or its
  owner sets the total.  `rain` is worked out from `dayRain`, as from any console, and
  neither total has a part in it.

  The records the console sends have neither, since a total belongs to a moment and not to
  an interval.  WeeWX fills a record in from the LOOP packets it received, with the last
  total known in the interval, as it does for `dayRain`; a record fetched after an outage
  has none.  WeeWX's database has no column for either, and a report that `weewxd` runs
  needs none to show them: it has the record just made (`$current.weekRain`).  A report run
  with `weectl report run` reads the database, so it shows them only once you add their
  columns, with WeeWX stopped:

  ```
  weectl database add-column weekRain --type=REAL
  weectl database add-column calendarYearRain --type=REAL
  ```

  It does not load the driver either, so tell it their unit, that of any rain total, in
  `user/extensions.py`:

  ```python
  import weewx.units
  weewx.units.obs_group_dict['weekRain'] = 'group_rain'
  weewx.units.obs_group_dict['calendarYearRain'] = 'group_rain'
  ```

  Everything else in the packets and records is as with protocol 9.  The driver asks for
  this from any console that says protocol 10 or later.

The startup lines differ accordingly:

```
INFO user.vantagenext: type               : advantage (weewx.conf)
INFO user.vantagenext: host               : console1.example.com (weewx.conf)
INFO user.vantagenext: tcp_port           : 22222 (default)
...
INFO user.vantagenext: time change windows: not used with type = advantage
INFO user.vantagenext: Advantage console console1: version 0.2, protocol 8.
```

The last line is the console's answer when the driver asks who it is, which it does every
time it opens the connection.  A `type = advantage` pointed at a Davis console or a
WeatherLinkIP stops there, about five seconds after it began, with an ERROR line that says
so (a console that was asleep is reported as one that did not answer, with the same
advice); nothing has been written to the console.  Use `type = ethernet` for those.  A
console that says protocol 2 or later is followed by one more line when `weewx.conf` sets
`loop_request`, which says it is not used for the LOOP packets weewxd reads from it.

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
records, which have the first two and, from a console that speaks protocol 9, the last four.
WeeWX fills the record of an interval the two consoles share from the first one's packets.
Set `second_inside = true` to use the second console's values instead.

If your `[StdCalibrate]` section copies an inside reading to another name, as
`extraTemp3 = inTemp` does, there is nothing to copy while the second console is read.  Copy it
to a name the console does not send: a name it does send, such as `extraTemp2` at a station
with two extra temperature stations, then holds that station's reading.

**Rain.**  Each console counts the day's rain for itself, so the first LOOP packet after a
change carries no rain.  The archive record has what fell.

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
- the totals of the month and the year, rain and ET, and the rain of the week and of the
  calendar year with the day the week begins on, if a page of yours shows those the LOOP
  packets carry.  Each console counts them from the day it was set up.

Name each console as the other's peer too, so that each fills what the other missed while it
was stopped.  The second must speak protocol 4 or later.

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
