---
title: Configuration
layout: default
nav_order: 3
description: Every weewx-vantagenext option in one place — the [VantageNext] section of weewx.conf with each default, the commented-out convention, how iss_id is found, and how the console clock works with [StdTimeSynch].
---

# Configuration

[weewx-vantagenext manual](https://chaunceygardiner.github.io/weewx-vantagenext/) ·
[weewx-vantagenext on GitHub](https://github.com/chaunceygardiner/weewx-vantagenext) ·
[Report an issue](https://github.com/chaunceygardiner/weewx-vantagenext/issues)

---

Every option this driver reads, in one place.  All of them live in the `[VantageNext]`
section of `weewx.conf`, and a change to any of them takes effect when WeeWX restarts.

Most stations need to set two: `type`, and `port` or `host`.  The console clock needs no
options at all: the driver learns it — see [Keeping the console clock](clock.md).  The rest
can be left alone.

## Options shown commented out

The installer writes five options to `weewx.conf` **commented out**.  `loop_request`,
`second_tcp_port` and `second_inside` show the driver's own default, and `iss_id` and
`second_host` an example of the form (the three for a second console since 3.5):

```
    # The type of LOOP packet to request: 1 = LOOP1; 2 = LOOP2; 3 = both
    #loop_request = 1
```

Where an option looks like that, leaving it alone lets the driver's value govern —
including a better default that a later release may bring.  Uncomment the line to pin this
station to the value written there.  Where an option instead reads `loop_request = 1`, with no
`#`, the value is already pinned and you edit it in place.  Both forms work; the difference
is only whether a future release can improve the default on your behalf.

Eight options that are rarely changed are not written at all (3.0) — `baudrate`,
`tcp_port`, `tcp_send_delay`, `timeout`, `wait_before_retry`, `command_delay`, `max_tries`
and `model_type`.  An option that is not in your `weewx.conf` behaves exactly as if it were
commented out; add the line to set it.  A station installed before 3.0 has them, live or
commented, and they go on working as they did.

## The options

| Option | Default | Meaning |
|---|---|---|
| `type` | `serial` | How the console is connected: `serial` (serial or USB), `ethernet` (a WeatherLinkIP or a serial-to-ethernet bridge) or `advantage` (an advantage console, 3.5).  A console connected over ethernet is read only to the whole second, and steered from the line through its readings.  See [A WeatherLinkIP](clock.md#a-weatherlinkip).  An advantage console stamps its own data and keeps its own clock.  See [An advantage console](installation.md#an-advantage-console). |
| `port` | none | The serial port, for example `/dev/ttyUSB0`.  Required when `type = serial`. |
| `host` | none | The console's IP address or hostname.  Required when `type = ethernet` or `type = advantage`. |
| `baudrate` | `19200` | Serial baud rate.  It must match the console's own setting. |
| `tcp_port` | `22222` | TCP port, when `type = ethernet` or `type = advantage`. |
| `second_host` | none | The IP address or hostname of a second advantage console, which WeeWX reads while the first, the one `host` names, does not answer (3.5).  For `type = advantage` only.  See [A second console](installation.md#a-second-console). |
| `second_tcp_port` | `22222` | The second console's TCP port (3.5). |
| `second_inside` | `False` | Whether to use the second console's own inside temperature and humidity, and its UPS's values, while it is read (3.5).  Left `False`, they are left out: it stands in another room. |
| `tcp_send_delay` | `0.5` | Seconds to wait after each write to a WeatherLinkIP, to let it process the command.  For `type = ethernet` only: with `type = advantage` there is no wait, and a `tcp_send_delay` left in `weewx.conf` is not used, which the log says at startup. |
| `loop_request` | `1` | The LOOP packets to ask for: `1` = LOOP1, `2` = LOOP2, `3` = both, alternating.  Any other value stops the driver at startup with an error that says so (3.5).  Not used for the LOOP packets of an advantage console that speaks protocol 2, whose every packet has both (see [An advantage console](installation.md#an-advantage-console)). |
| `iss_id` | read from the console | The transmitter id of the ISS.  See [below](#iss_id). |
| `model_type` | `2` | `1` = Vantage Pro, `2` = Vantage Pro2.  Only the owner of an original Vantage Pro sets it: a Vue is detected, whatever this says. |
| `timeout` | `5.0` | Seconds to wait for the console to answer before giving up on a read.  A value under 5 is raised to 5, and the log says so at startup (4.5 from 3.1, 5 since 3.5): the console sends nothing for about three seconds after its own midnight and on some nights pauses for up to four and a half seconds in the minutes after, and the old default of four gave up on that silence just as it ended; see [the recovery page](recovery.md#the-consoles-midnight). |
| `wait_before_retry` | `1.2` | Seconds to wait before trying a failed exchange again. |
| `command_delay` | `0.5` | Seconds to wait after sending a command before looking for its acknowledgment.  Not used with `type = advantage`: every reply on that connection is read to its end, however long it takes to come, and a `command_delay` left in `weewx.conf` is logged as not used. |
| `max_tries` | `4` | How many times to try an exchange before giving up on it. |
| `driver` | none | Always `user.vantagenext`.  It is how WeeWX finds this driver. |

Four options are written live by the installer.  `port` and `host` have no fallback at all —
the driver cannot start without the one its `type` calls for — and `driver` is how WeeWX
finds the extension.  `type` does have a default, but it decides which of `port` and `host`
is required, so it is spelled out rather than left implied.

Two of the built-in driver's options are *not* read here: `loop_batch` and
`max_batch_errors`.  This driver always asks for 200 LOOP packets at a time, and
[handles errors in a batch differently](recovery.md).  Copied across from `[Vantage]`, they
do no harm and have no effect.

The options shared with the built-in driver mean what they mean there, and WeeWX's own
[Vantage hardware guide](https://weewx.com/docs/latest/hardware/vantage/) describes them at
more length.

## `iss_id`

This option's default is its *absence*.  Left commented out, the driver reads the console's
transmitter table at startup, considers only the channels the console is actually listening
to, and takes the first it finds of: a wind transmitter, an ISS, or (on a Vue listening to
a VP2 ISS) a rain transmitter.  It logs what it settled on:

```
INFO user.vantagenext: ISS ID is 2
```

The value shown in the commented-out line, `#iss_id = 1`, is only an example of the form.

If `weewx.conf` on your station carries a live `iss_id = ...` line — every station set up
before 2.3 does, and so does one whose settings were copied from `[Vantage]` — that value
wins and no detection happens.  Check that it names the right transmitter, or delete the
line and let the driver work it out.  It matters for one thing: `rxCheckPercent`, the
signal quality WeeWX records, is gauged against this transmitter.  (Not from an advantage
console that speaks protocol 4: each of its records says which transmitter was the ISS, or
with no ISS the wind station.)

Set it yourself when the wind comes from somewhere the table cannot tell the driver about —
an anemometer transmitter kit on its own id, say.

## The clock, and `[StdTimeSynch]`

The driver keeps the console clock with no options of its own: it reads the console's
midnight jump from the console, learns how fast the clock drifts, and keeps it centered by
rewriting the jump.  [Keeping the console clock](clock.md) explains how.  (An advantage
console keeps its own clock, and the driver steers nothing: see
[An advantage console](clock.md#an-advantage-console).)

Two options in WeeWX's own `[StdTimeSynch]` section still matter — and the driver reads
`archive_interval`, `archive_delay` and `record_generation` from `[StdArchive]` to size the
decision slot the first of them must land a check in:

| Option | WeeWX default | What it means to this driver |
|---|---|---|
| `clock_check` | `14400` | How often, in seconds, WeeWX asks the driver for the console's time — and so how often the driver looks at the clock.  Each look is a [precise reading](clock.md#what-the-driver-does), half a second of polling on average; over ethernet, one whole-second reading after a random wait of up to a second ([A WeatherLinkIP](clock.md#a-weatherlinkip)).  It must land one check in every day's decision slot, which runs from ten past midnight at the earliest to half past eleven, less a LOOP batch and the ten minutes a check can land late: with a five-minute archive interval, about 23 hours.  Past that the driver warns at startup, naming the limit, and a day with no check learns nothing and keeps its jump.  The default suits it: the driver decides once a day, on the first check from six in the evening, and opens that slot earlier for a longer interval, so that one check always falls in it before half past eleven; with an interval near a day the day's first check decides.  On a serial or USB console a shorter interval changes only how often the log says where the clock stands, and how soon the `max_drift` backstop sees a clock something else has moved.  Over ethernet every check's reading is kept, about one in 50 minutes at most, so a shorter interval also gives the line more readings. |
| `max_drift` | `5` | A **backstop only**.  Past it, WeeWX tells the driver to set the clock to the center at once — after a power loss, say. |

{: .important }
Leave `max_drift` at WeeWX's default of `5`.  The driver keeps the clock within about half
the console's daily drift, and about a fifth of a second more (about half a second more,
behind a WeatherLinkIP), of the true time, so `5` never fires on a console it is keeping.  A smaller value would set the clock — which costs the console
about a minute of its transmitter's packets — when nothing was wrong.

## Obsolete options

Six options from earlier releases are ignored.  The driver logs a warning at startup for
as long as one remains in `weewx.conf`, so delete them:

| Option | Obsolete since | Why |
|---|---|---|
| `[[dst_periods]]` | 2.0 | Time change windows are derived from the operating system's timezone database.  See [Daylight-saving time changes](dst.md). |
| `set_time_padding` | 3.0 | The console keeps its own sub-second tick across a clock set, so timing the command bought nothing. |
| `time_set_goal` | 3.0 | Replaced by keeping the clock centered.  See [Keeping the console clock](clock.md). |
| `clock_drift_secs` | 3.0 | The driver learns the drift from the console. |
| `day_start_jump` | 3.0 | The driver reads the midnight jump from the console, and rewrites it. |
| `clock_recenter_threshold` | 3.0 | The clock is no longer stepped back from a threshold; it is steered by its midnight jump. |
