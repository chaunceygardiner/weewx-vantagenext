---
title: Differences from the built-in driver
layout: default
nav_order: 8
description: Everything weewx-vantagenext does differently from the Vantage driver that ships with WeeWX — clock keeping, daylight-saving handling, read-error recovery, the sonic anemometer, ISS detection, and the fixes to decoding and weectl device.
---

# Differences from the built-in driver

[weewx-vantagenext manual](https://chaunceygardiner.github.io/weewx-vantagenext/) ·
[weewx-vantagenext on GitHub](https://github.com/chaunceygardiner/weewx-vantagenext) ·
[Report an issue](https://github.com/chaunceygardiner/weewx-vantagenext/issues)

---

VantageNext began as a copy of WeeWX's Vantage driver and is kept comparable with it, line
for line, so that fixes can travel in both directions.  This page is the whole list of
where the two differ.  "The built-in driver" means the one in WeeWX 5.5.1 to 5.6, which are
the same file.

Anything not listed here is the same: the LOOP and archive decoding, bar the fields in the
decoding table below, the hardware catch-up, the units, the observation names.

## Behavior

| | Built-in driver | This driver |
|---|---|---|
| **Setting the clock** | When the error passes `max_drift`, sets the console to the computer's time plus a fixed 0.75 seconds. | Never, in normal running: keeps the clock's daily sawtooth centered on zero by rewriting the console's own midnight jump, which costs no reception.  It learns the console's drift itself; a WeatherLinkIP's from whole-second readings (3.3).  A console the driver cannot steer is set as before.  See [Keeping the console clock](clock.md). |
| **The clock error WeeWX logs** | The console's truncated reading: half a second slow, on average. | Corrected for the truncation. |
| **Daylight-saving time changes** | No special handling. | The clock is not set, and misread times are corrected, inside a window around each change.  See [Daylight-saving time changes](dst.md). |
| **A truncated LOOP packet** (serial and USB) | Counts against the batch; enough errors and the error reaches WeeWX, which restarts the driver after 60 seconds. | The batch is dropped and a new one started at once.  See [Read errors and recovery](recovery.md). |
| **LOOP errors generally** | Eventually raised to WeeWX, which restarts the driver after 60 seconds; the restart is what opens a dead port again, and a port that is not back by then stops WeeWX unless `loop_on_init` is set. | Retried inside the driver, indefinitely.  After five failed batches in a row the driver closes the port and opens it again itself, so a dropped WeatherLinkIP connection or a USB adapter that came back as a new device is recovered without a restart (3.2); a port that will not open is tried every five seconds until it does (3.4).  See [Read errors and recovery](recovery.md#any-other-error). |
| **Serial port not ready at startup** | Fails. | Waits five seconds and tries once more. |
| **A rain collector code with no collector** (the console's setup holds 3) | Does not start: a Python error at startup, and from `weectl device` as well, `--set-bucket` included. | Starts, says so in one ERROR line, and reads everything but rain; `weectl device --set-bucket` puts the code right (3.5).  See [Troubleshooting](troubleshooting.md). |
| **Finding the ISS when `iss_id` is not set** | Considers every channel — and an unconfigured channel's type reads as "iss", so a free channel below the real ISS can win, and `rxCheckPercent` is gauged against the wrong transmitter. | Considers only channels the console is listening to, and logs the result. |
| **Rain in a LOOP packet** | Day-rain subtraction, inline. | `weewx.wxformulas.calculate_delta`; a momentary dashed day-rain value neither crashes the driver nor loses rain. |
| **The year 2028** | The console's year byte is packed signed, which holds no more than 127: from 2028-01-01 every clock set raises an error that WeeWX does not catch, and the console's year reads as 1772. | Unsigned (3.0). |
| **Startup logging** | Quiet. | At INFO: every option the driver reads, with the value in force and whether it came from `weewx.conf` or is the default; the time change windows; the ISS id and the console's hardware name. |
| **`windGust` in LOOP packets** | A running maximum zeroed when WeeWX announces the end of an archive period, which is after the next period's first packet: that packet carries the gust of the period before, so one gust can be in two periods' LOOP highs, and its own wind is left out of the new period's. | Starts afresh with the first packet of each archive period, by the packet's own time (3.5). |
| **An advantage console** (its program still under development) | Read as the Davis console it answers as. | That, with `type = ethernet`; and with `type = advantage` (3.5), by the console's own commands: every LOOP packet and archive record comes with the console's time, missed LOOP packets are sent again (those a restart of the console cost are logged instead), the time change windows are not needed, and the console's clock is checked and never set; a console that speaks protocol 2 sends both Davis packets in every frame and the values they round in tenths or finer, and one that speaks protocol 3 sends with each archive record how long it listened, so `rxCheckPercent` is true for a record that covers part of its interval, and one that speaks protocol 4 sends each station's packets heard and due, so `rxCheckPercent` is a count and every station has a reception figure (`rxCheckPercentId1` to `rxCheckPercentId8`), and one that speaks protocol 5 sends solar radiation in tenths of a W/m² and UV in hundredths of an index, in LOOP packets and in records, and one that speaks protocol 7 sends its UPS's battery voltage, runtime, charge and whether it is on battery in every LOOP packet, and one that speaks protocol 8 sends every extra temperature and humidity station in its archive records, and one that speaks protocol 9 sends the UPS's values, THSW and the transmitters' battery flags in them too, and one that speaks protocol 10 sends the rain of the week and of the calendar year in every LOOP packet.  A second advantage console can be named, which is read while the first does not answer ([A second console](installation.md#a-second-console)).  See [An advantage console](installation.md#an-advantage-console). |
| **Archive memory that may be corrupt** | Two ERROR lines when a download ends with more than five of the promised records still to come.  A sound console was seen to promise a page more than it holds and then send every record up to the present, and the lines came with nothing missing. | The same two lines, only when records are also missing: the newest record received is more than two archive intervals old, or the first is more than two intervals after the last record WeeWX had (3.5). |
| **The console's midnight** | The console sends nothing for about three seconds after its own midnight, a gap of about four seconds between packets, and a four-second read timeout logs a read error for it on about half of all nights. | The read timeout's floor is 5 seconds (4.5 from 3.1, 5 since 3.5, which also waits out the console's pauses of up to four and a half seconds in the minutes after midnight), and a `LOOP gap ... s` line records each night's silence (the gap since 3.2).  See [The console's midnight](recovery.md#the-consoles-midnight). |

## Decoding

| | Built-in driver | This driver |
|---|---|---|
| **LOOP2 dewpoint, heat index, wind chill, THSW** | Any value whose low byte is 255 is treated as missing, so a real reading of −1 °F is dropped. | Only the documented dash value is missing (2.2). |
| **LOOP2 wind averages and gust** | A console with no ISS set up sends 0x7FFF for the two- and ten-minute averages and 0xFFFF for the ten-minute gust's direction, and goes on sending them after it finds the ISS, the averages for about a minute and the direction briefly: they decode as 3,276.7 mph and 65,535°.  A gust sent as 0xFFFF decodes as 65,535 mph. | All of them are missing, as is the 0x00FF gust such a console sends (3.5; a 0xFFFF gust since 2.2). |
| **Sunrise and sunset** (LOOP packets) | A console sends 65535 for one the day does not have, where the sun does not rise or does not set, and it is reported as a time 27 days later. | Missing (3.5).  So are both from an advantage console whose latitude and longitude are not entered. |
| **Wind direction** (LOOP packets and archive records) | In a LOOP packet only 0 and 0x7FFF are missing, and any other value is reported, up to 65,535°; in an archive record only 0xFF is missing, and any other byte past the 16 compass points is reported as 360° to 5,715°. | Anything outside 1–360 in a LOOP packet, or outside the 16 compass points in a record, is missing (3.5). |

## `weectl device`

| | Built-in driver | This driver |
|---|---|---|
| **`--set-wind-cup`** | `0` small, `1` large; written to a bit newer firmware does not keep in step. | `1` small, `2` large, `3` other (sonic), written where the console's firmware reads it.  See [Configuring the console](console.md#the-wind-cup-codes-are-different-here). |
| **`--set-retransmit`** | Writes a bit mask where the console expects a channel number: `on,3` programs channel 4, and channels 5 to 8 write values out of range.  `--info` decodes it the same wrong way. | Writes the channel number (2.2). |
| **`--set-offset`** | Rejects negative humidity offsets, which the console supports. | Accepts −100 to 100 (2.2). |
| **`--set-transmitter-type`** | Accepts an extra temperature or humidity id of 8, a channel whose data can never surface.  Turns off the console's only ISS without a word, after which a Davis console makes channel 1 its ISS. | Rejects it (2.2).  Asks before a change that leaves the console no ISS, refuses it with `-y`, and points out a second ISS on a lower channel (3.5).  See [Configuring the console](console.md#moving-the-iss---set-transmitter-type). |
| **`--set-tz-code=0`** | Silently ignored. | Works (2.0).  Every `--set-tz-code` names the zone it set (3.5). |
| **`--set-time`** | Sets the console to the computer's time. | Steps it to the center of its daily drift, and says what it did (3.0).  On a console being steered it also puts back the jump that only cancels the drift (3.3). |
| **A failed action** | A Python traceback. | One line saying the driver could not start with the console, that the console refused the command, or that the command failed, and exit status 1 (3.5). |
| **`--info`** | The console's settings. | Those, and the console's midnight jump and what the driver has learned about its clock (3.0); a WeatherLinkIP's as steered from whole-second readings (3.3); for an advantage console, who the console says it is, its time, whether it reports its clock synchronized and the difference from this computer's clock (3.5).  An extra humidity sensor's offset is shown as a percentage, where the built-in driver labels it `F`, and the time zone's name is shown beside its code (3.5). |

## Options

| | Built-in driver | This driver |
|---|---|---|
| **Section of `weewx.conf`** | `[Vantage]` | `[VantageNext]` |
| **`loop_batch`, `max_batch_errors`** | How large a LOOP batch is, and how many errors one may have. | Not read: the batch is 200 at most, cut at each archive boundary, and errors are [handled differently](recovery.md). |
| **`timeout`** | Default 4 seconds; any value is used. | Default 5 seconds, and a smaller value is raised to 5 and logged at startup: the console is silent for about three seconds at its own midnight, a gap of about four between packets, and on some nights pauses for up to four and a half seconds in the minutes after (4.5 from 3.1, 5 since 3.5).  See [The console's midnight](recovery.md#the-consoles-midnight). |

## A utility

This driver can print live LOOP packets from the command line, with WeeWX stopped.  See
[Troubleshooting](troubleshooting.md#printing-live-loop-packets).
