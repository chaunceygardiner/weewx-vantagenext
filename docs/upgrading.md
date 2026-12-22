---
title: Upgrading
layout: default
nav_order: 10
description: What existing weewx-vantagenext users need to do when upgrading — a loop_request of 1, 2 or 3 for 3.5, nothing for 3.4 beyond a log watcher's patterns, nothing for 3.3, 3.2 and 3.1 beyond a clock_check warning, the clock options retired and max_drift in 3.0, the live iss_id line in 2.3, [[dst_periods]] in 2.0, and the WeeWX 5 requirement.
---

# Upgrading

[weewx-vantagenext manual](https://chaunceygardiner.github.io/weewx-vantagenext/) ·
[weewx-vantagenext on GitHub](https://github.com/chaunceygardiner/weewx-vantagenext) ·
[Report an issue](https://github.com/chaunceygardiner/weewx-vantagenext/issues)

---

Upgrading is the same command as installing, followed by a restart:

```
weectl extension install weewx-vantagenext.zip
```

An upgrade **never rewrites `weewx.conf`**: WeeWX's installer adds what is missing and leaves
every existing line alone.  So an option that a release retires stays in your file, and a
better default never reaches an option that your file pins.  This page is the list of what
to change by hand, newest first.  Read down to the release you are coming from.

The full history is in the
[change history](https://github.com/chaunceygardiner/weewx-vantagenext/blob/master/changes.md).

## To 3.5

One thing to check: `loop_request` in `weewx.conf`, if it is there, must be 1, 2 or 3.  Any
other value now stops the driver at startup, with an error that says so, before anything is
sent to the console; before, it was sent in every request for LOOP packets as it stood.
Leave it out, and the default, 1, is used.

Nothing else to change.  For every station:

- **The `windGust` the driver adds to each LOOP packet** now starts afresh with the first
  packet of each archive period, where that packet used to carry the gust of the period
  before.  Anything that reads `windGust` from LOOP packets sees the corrected value.
  Archive records are as they were under hardware record generation, WeeWX's default for
  this driver, where a record's gust is the console's; under `record_generation = software`
  a record's gust comes from the LOOP packets, and is corrected with them.
- **Wind values that are not readings are now missing.**  A console with no ISS set up, and
  for about a minute after it finds one, sends LOOP2 wind averages, a ten-minute gust and
  its direction that used to be reported as 3,276.7 mph, 255 mph and 65,535°.  A wind
  direction outside 1–360 in a LOOP packet, or outside the 16 compass points in an archive
  record, is missing too.  See [Differences from the built-in driver](differences.md).
- **A sunrise or a sunset the day does not have,** near the poles, is now missing from LOOP
  packets, where it was reported as a time 27 days later.
- **A `weectl device` action that fails** ends in one line and exit status 1, where it ended in
  a Python traceback ([When the console does not accept a
  command](console.md#when-the-console-does-not-accept-a-command)).
- **`weectl device --set-transmitter-type` with `-y` no longer takes the console's ISS away.**
  A change that leaves the console no ISS it is set to listen to is refused with `-y`, with
  exit status 1, and asked about without it.  A script that did this must be run by hand
  ([Moving the ISS](console.md#moving-the-iss---set-transmitter-type)).
- **A reopen of the port** does not begin sooner than five seconds after the last one
  succeeded ([Any other error](recovery.md#any-other-error)).
- **No read waits less than five seconds for the console**, where the least was 4.5: a
  console's pauses in the minutes after midnight are waited out
  ([The console's midnight](recovery.md#the-consoles-midnight)).  A `timeout` under 5 in
  `weewx.conf` is raised to 5 and the log says so at startup; the line can be deleted.

3.5 also adds a third connection type, `type = advantage`, for an advantage console
([An advantage console](installation.md#an-advantage-console)), and with it a second console
that is read while the first does not answer ([A second
console](installation.md#a-second-console)).

## To 3.4

Nothing to change in `weewx.conf`.  The driver now logs every option it reads at startup,
with the value in force and whether it came from `weewx.conf` or is the default
([Confirming it took](installation.md#confirming-it-took)): an option you set that shows
`(default)` is misspelled or in the wrong section.  The console clock is now
correctly centered on the 23- and 25-hour days of a time change
([What the driver does](clock.md#what-the-driver-does)).  A port
that will not open after five failed LOOP batches is tried every five seconds rather than
every minute ([Any other error](recovery.md#any-other-error)).

If something watches the log for this driver's lines, two have changed.  While the port is
being opened again, a serial port that is not there is reported by the ERROR line `Could not
open the port again` instead of the INFO line `Could not open serial port ..., sleeping 5s
and trying again`, which is now logged at startup only; and `Socket error while opening port
...` is no longer logged at each attempt.

## To 3.3

Nothing to change.  A WeatherLinkIP (`type = ethernet`) is now steered, from whole-second
readings ([A WeatherLinkIP](clock.md#a-weatherlinkip)).  Its `clock.json` from 3.2 is not
carried over: the driver learns the console afresh and steers it two days after the restart
(sooner, for a clock more than a second off center), setting nothing meanwhile but by the
[`max_drift` backstop](clock.md#the-backstop); the log says `Clock: connected over ethernet`
at the first clock check.  A `[StdTimeSynch]` `clock_check` longer than
about 23 hours is now warned over ethernet too.  A serial or USB console's `clock.json` is
carried over, and it carries on steering as it was; only a forced set changes, which now
also puts back the jump that only cancels the drift ([The backstop](clock.md#the-backstop)).

## To 3.2 and 3.1

Nothing to change.  Since 3.2 the driver chooses each night's midnight jump in the evening
rather than just after the midnight before, and reads the clock precisely at every clock
check; a `[StdTimeSynch]` `clock_check` longer than about 23 hours, more than the driver can
steer with, is now warned at startup, naming the limit — shorten it.  A WeatherLinkIP
(`type = ethernet`) was not steered until 3.3: its clock was kept by setting it.  3.1 raised the LOOP read timeout's floor to 4.5 seconds
for the console's silence at its own midnight; nothing to do for it either.

## To 3.0

The driver now keeps the console clock by steering the console's own midnight jump, and
does not set it; see [Keeping the console clock](clock.md).  It needs no clock options.

1. **Delete `clock_drift_secs`, `day_start_jump`, `set_time_padding` and `time_set_goal`**
   from `[VantageNext]` — and `clock_recenter_threshold`, if you have it.  All are obsolete
   and ignored: the driver reads the jump from the console and learns the drift itself.  It
   warns at startup while any remains.
2. **Set `max_drift` back to WeeWX's default of `5`** in `[StdTimeSynch]`, if you tightened
   it to make the clock more accurate.  It is a backstop only now, and too small a value
   forces clock sets that are not needed.

For about a day after the upgrade — from under a day to a little under two days, depending
on the hour WeeWX restarts, or two days for a WeatherLinkIP ([To 3.3](#to-33)) — the driver is
learning the console's drift and changes nothing;
from then on it writes a new midnight jump to the console, in the evening, when the clock
needs one.  It keeps what it learns in `vantagenext/clock.json` in the archive directory.

Expect the `Clock error` lines WeeWX logs to read about half a second higher than they did:
they are no longer half a second slow.  Expect, too, a clock that is deliberately *fast*
after midnight and *slow* before it: the driver centers its daily sawtooth on zero.

`weectl device --set-time` now steps the clock to that center rather than to the computer's
time, and may decline to set it at all; it says which.

A console connected over ethernet (`type = ethernet`) was not steered until 3.3: its clock
was kept by setting it, as before, from the first clock check.

## To 2.3

**Look at your `iss_id` line.**  2.3 fixed how the ISS is found when `iss_id` is not set,
and new installs leave it unset.  But every station installed before 2.3 has a live
`iss_id = ...` line, written by the old installer, which overrides detection forever.  If
it names your ISS, it is harmless.  To let the driver find the ISS itself, delete the line,
restart, and check the `ISS ID is ...` line in the log.  See
[`iss_id`](configuration.md#iss_id).

From 2.3 the installer writes most options commented out.  That affects fresh installs
only; your existing live lines keep working exactly as they did.  See
[Options shown commented out](configuration.md#options-shown-commented-out) for why you
might comment them out yourself.

## To 2.2

Nothing to change.  If you have ever used `weectl device --set-retransmit` with a channel
other than 1 or 2, the console was programmed with the wrong channel: run
`weectl device --info`, and set it again if it is not what you meant.

## To 2.0, from 1.x

1. **WeeWX 5 and Python 3.9 are required.**  WeeWX 4 is no longer supported.  Python 3.9 is
   newer than WeeWX 5 itself requires (3.7): check yours with `python3 --version`.
2. **Delete the `[[dst_periods]]` section** from `[VantageNext]`.  Time change windows are
   now derived from the operating system's timezone database, and the section is ignored;
   the driver warns at startup while it remains.  See
   [Daylight-saving time changes](dst.md).
