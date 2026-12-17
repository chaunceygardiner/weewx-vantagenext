---
title: Home
layout: default
nav_order: 1
permalink: /
description: A WeeWX driver for Davis Vantage stations, built for uptime and data integrity — safe through daylight-saving time changes, quick to recover from read errors, a console clock kept centered without setting it, and support for the Davis sonic anemometer.
---

# weewx-vantagenext — A Davis Vantage driver for WeeWX, built for uptime and data integrity

**A fork of WeeWX's built-in Vantage driver** that sails through daylight-saving time
changes, recovers from read errors in seconds, keeps the console clock centered without
setting it, and can select the Davis sonic anemometer.

[View on GitHub](https://github.com/chaunceygardiner/weewx-vantagenext){: .btn .btn-primary }
[Download weewx-vantagenext.zip](https://github.com/chaunceygardiner/weewx-vantagenext/releases/latest/download/weewx-vantagenext.zip){: .btn }
[Report an issue](https://github.com/chaunceygardiner/weewx-vantagenext/issues){: .btn }

VantageNext is an opinionated fork of the Vantage driver that ships with WeeWX, for the
Davis VantagePro, VantagePro2 and VantageVue.  It is maintained for — and runs around the
clock at — the author's site, [www.paloaltoweather.com](https://www.paloaltoweather.com/),
on seven consoles.  It is one file, `vantagenext.py`, and it is selected the way any WeeWX
driver is: `station_type = VantageNext`.

Everything the built-in driver does, this one does the same way: the same LOOP and archive
data, the same hardware catch-up at startup, the same `weectl device` options (with
[one exception](console.md#the-wind-cup-codes-are-different-here) you need to know about).
What differs is what happens on the bad days — a time change, a truncated read, a port that
is not ready at boot — and how the console clock is kept.

{: .note }
The built-in Vantage driver is excellent and well supported.  But it keeps the console clock
by setting it, and every clock set costs the console a minute or so of its transmitter's
data — on every console measured, every time, whether anything else is wrong or not.  This driver
keeps the clock without that cost, and solves the specific problems below.

## Highlights

- **Safe across daylight-saving time changes.**  Around a time change the console cannot
  say which side of it a time is on, and historically that has cost a full hour of data.
  The driver derives every time change window from the operating system's timezone database
  — nothing to configure, no table of dates to maintain — and inside one it leaves the
  console clock alone and corrects times misread by the shift.
  See [Daylight-saving time changes](dst.md).
- **Read errors cost seconds, not a minute.**  A truncated LOOP packet abandons the batch
  and starts a new one at once, and an error reading LOOP data is retried inside the
  driver rather than handed to WeeWX, where it costs a 60-second driver restart.  And the
  times a healthy console is quiet for longer than a read used to wait, the three seconds
  after its own midnight (3.1) and its pauses in the minutes after (3.5), are waited out
  rather than read as errors.  A port that goes
  dead — a USB adapter that drops off the bus, a WeatherLinkIP whose network goes down — is
  closed and opened again by the driver (3.2), tried every five seconds until it is back
  (3.4), with no WeeWX restart.  See [Read errors and recovery](recovery.md).
- **A console clock kept centered without setting it** (3.0).  A Vantage console loses
  time all day and corrects itself just after midnight by a jump it keeps in its own memory:
  a daily sawtooth.  The driver learns the console's drift and keeps that sawtooth centered
  on zero by rewriting the jump, which costs nothing, rather than setting the clock, which
  costs the console a minute of its transmitter's data every time.  There is nothing to
  configure.  A WeatherLinkIP is steered too (3.3): its logger holds every answer too long
  for a precise reading, so the driver steers it from the line through days of whole-second
  readings.  A console the driver cannot steer and a clock lost to a power failure are set
  as before.  See [Keeping the console clock](clock.md).
- **An advantage console, read in its own terms** (3.5).  An advantage console is a computer
  that listens to the Davis transmitters itself and answers on the network as a console does;
  the program it runs is still under development.
  With `type = advantage` the driver takes every LOOP packet and archive record with the
  console's own time on it, so a reading is counted in the same archive period by WeeWX and
  by the console, the LOOP packets missed during a download or a lost connection are sent
  again (those a restart of the console cost are logged instead), and there is no console
  clock to steer.  A second advantage console can be named, which WeeWX reads while the first
  does not answer ([A second console](installation.md#a-second-console)).
  See [An advantage console](installation.md#an-advantage-console).
- **The Davis sonic anemometer.**  Newer console firmware keeps the wind cup type in a
  place, and with a third value, that the built-in driver does not write.
  `weectl device --set-wind-cup=3` selects it here; on older firmware the driver uses the
  place that firmware keeps it.
  See [Configuring the console](console.md).
- **The ISS found properly.**  With `iss_id` left out, the driver reads the ISS from the
  console's transmitter table — considering only channels the console is listening to —
  and logs the id it settled on.  See [Configuration](configuration.md#iss_id).
- **Ready for 2028.**  The console's year byte is read and written unsigned.  Signed, as
  the code this driver was forked from has it, every clock set from 2028-01-01 raises an
  error WeeWX does not catch.
  See [Differences from the built-in driver](differences.md).

## The manual

| Start here | |
|---|---|
| [Installation](installation.md) | Install, switch from the built-in driver, confirm it took, uninstall |
| [Configuration](configuration.md) | Every option in one place, with its default |
| [Upgrading](upgrading.md) | What an existing user needs to do, release by release |

| What the driver does | |
|---|---|
| [Keeping the console clock](clock.md) | How the console's clock works, what a clock set costs in reception, how the driver steers the midnight jump, a WeatherLinkIP, what to expect, and every clock line in the log |
| [Daylight-saving time changes](dst.md) | The time change windows and what happens inside one |
| [Read errors and recovery](recovery.md) | Truncated reads, retries, and telling routine recovery from a fault |
| [Configuring the console](console.md) | `weectl device`, and the one option that differs from WeeWX's guide |

| Reference | |
|---|---|
| [Differences from the built-in driver](differences.md) | The whole list, in one table |
| [Troubleshooting](troubleshooting.md) | Symptoms, log messages, and printing live LOOP packets |

## Requirements

- Python 3.9 or later — newer than WeeWX itself requires (3.7)
- WeeWX 5
- A Davis VantagePro, VantagePro2 or VantageVue, connected by serial or USB, or by ethernet
  (WeatherLinkIP); or an advantage console

## Quick start

```
weectl extension install weewx-vantagenext.zip
```

then set `station_type = VantageNext`, point `[VantageNext]` at your console, and restart
WeeWX — the [installation page](installation.md) has the full steps.

## Licensing

weewx-vantagenext is licensed under the GNU Public License v3.  It is a fork of WeeWX's
Vantage driver, which is Copyright &copy; 2009&ndash;2026 Tom Keffer.
