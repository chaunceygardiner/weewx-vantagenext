---
title: Configuring the console
layout: default
nav_order: 7
description: Configuring a Davis console through weectl device with weewx-vantagenext — the wind cup codes that differ from WeeWX's guide, selecting the Davis sonic anemometer, moving the ISS to another transmitter ID, and what --set-time does.
---

# Configuring the console

[weewx-vantagenext manual](https://chaunceygardiner.github.io/weewx-vantagenext/) ·
[weewx-vantagenext on GitHub](https://github.com/chaunceygardiner/weewx-vantagenext) ·
[Report an issue](https://github.com/chaunceygardiner/weewx-vantagenext/issues)

---

The console itself — its archive interval, time zone, transmitters, calibration — is
configured through WeeWX's standard `weectl device`, which hands the work to whichever
driver `station_type` names.  With a serial console or a WeatherLinkIP, WeeWX must be
stopped first: only one program can hold the port.  An advantage console serves each
connection independently, so WeeWX can stay running
([With an advantage console](#with-an-advantage-console)).

```
weectl device --info
weectl device --current
```

The options are the built-in driver's, and they are documented in WeeWX's
[Vantage hardware guide](https://weewx.com/docs/latest/hardware/vantage/).  This manual does
not repeat that reference.  It covers the one option that **differs**, which the guide gets
wrong for this driver, and the three whose **behavior** differs.

## The wind cup codes are different here

{: .important }
**`--set-wind-cup` takes different codes with this driver.**  WeeWX's guide documents `0`
(small) and `1` (large), which are the built-in driver's codes.  This driver takes `1`
(small), `2` (large) and `3` (other, which includes the Davis sonic anemometer).  Following
the guide against this driver therefore sets the *wrong* cup size, silently: `1` means
small here, not large.

| Wind cups | Built-in driver | This driver |
|---|---|---|
| Small | `0` | `1` |
| Large | `1` | `2` |
| Other, including the sonic anemometer | not available | `3` |

The reason is in the console, not the driver.  Newer firmware keeps the wind cup type in
two bits of EEPROM address `0xC3`, with three possible values, rather than in the single
bit at `0x2B` that the built-in driver writes, and it does not keep that bit in step: the
seven Envoys this driver was measured on, firmware 3.83 and 3.88, set to *other* at `0xC3`,
all hold *large* at `0x2B`.  The third value is
what makes the sonic anemometer selectable.

Older firmware has only the bit at `0x2B`, so this driver uses whichever location the
console's firmware has, and the codes above work on any Vantage Pro or Vantage Pro2:

- **`0xC3`:** a Vantage Pro2 with firmware 3.00 or later.
- **`0x2B`:** a Vantage Pro2 with older firmware, and the original Vantage Pro
  (`model_type = 1`).  These have no *other* type: `--set-wind-cup=3` is refused, and says
  why.

A Vantage Vue keeps its type at `0xC3`, which `--info` reports; `--set-wind-cup` is for a
Vantage Pro or Vantage Pro2 only, as in the built-in driver, since the Vue's anemometer is
part of its sensor suite.

Davis does not say which release made the move.  Its protocol manual first describes `0xC3`
in November 2012, and Vantage Pro2 firmware went from 1.90 (dated 2009 or 2010) to 3.00 in
July 2012.  So the driver reads the firmware's date, which every console reports: dated
before 2011 it is older firmware, dated 2013 or later it is 3.00 or later, and for a date in
between it asks the firmware's version number too.  It asks only when `weectl device` reads
or sets the wind cup, never when WeeWX starts, and a console that does not answer gets an
error, not a guess.  The new location has been used on firmware 3.83 and 3.88; the old one
follows Davis's manual and has not been tried on such a console.

The command shows the old and new settings and asks before it writes:

```
$ weectl device --set-wind-cup=3
Old wind cup type is 2 (large), new one is 3 (other).
Proceeding will change the wind cup type.
Are you sure you want to proceed (y/n)? y
Wind cup type set to 3 (other).
```

`weectl device --info` reports the current setting as `small`, `large` or `other`, read
from wherever the console keeps it.  `unknown` means `0xC3` holds no type yet: on a Vantage
Pro2, set one.  `<Unavailable>` means the console did not answer: the firmware query the
location is chosen by, or the read of the type itself.
Check the wind speeds after changing it.

## The Davis sonic anemometer

The sonic anemometer wires into the ISS in place of the cup anemometer; it has no
transmitter of its own, and the console does not need to be told about a new station.  What
the console does need is the wind cup type set to *other*:

```
weectl device --set-wind-cup=3
```

Davis's instructions for the sonic anemometer call for that setting; *small* and *large*
describe cups, and it has none.

## Moving the ISS: `--set-transmitter-type`

A change that would leave the console with no ISS is asked about first (3.5), because of
what a Davis console does with one.  Measured on a Vantage Pro2 console, at its keys and
over the serial link:

- Left with no ISS in its transmitter table and channel 1 free, it makes channel 1 its ISS,
  and follows only channel 1.
- Left with no ISS and channel 1 another station, it runs with no ISS: no outside
  temperature or humidity, and wind only from a wind station.
- With two channels set to ISS it followed the lower one, though nothing was transmitting
  there, and did not hear the other.
- Whether a channel is shown as `active` or `inactive` decided none of this on that
  console: an ISS in its table was an ISS to it.

So an ISS moved by turning the old channel off and then setting the new one ends on
channel 1, with every outside reading missing.  **To move the ISS, set the new channel
first, then turn the old one off:**

```
weectl device --set-transmitter-type=7,0
weectl device --set-transmitter-type=2,10
```

Between the two the console has both, and the console measured stays with the lower.  Each
command restarts the console's reception, as any `--set-transmitter-type` does, and the
console searches for its stations before it shows them again.

The driver holds the command to that:

- **Taking the ISS away is asked about.**  When the channel named is an ISS, its new type is
  not, and no other channel is an ISS the console is set to listen to, a warning is shown
  above the usual `Are you sure you want to proceed (y/n)?`, and `y` does it.  With `-y`
  nothing is written, the warning goes to the standard error and the exit status is 1: run
  it again without `-y`, at a terminal.  A console that is meant to have no ISS is set up
  that way.
- **A second ISS below the one being set is pointed out.**  When a channel is set to ISS and
  a lower channel is already one, a notice names the lower channel and the command that
  turns it off.  Nothing is stopped: that is the first step of a move to a higher channel.

If the ISS was already lost this way (the outside readings are missing and `--info` shows
channel 1 as an ISS you did not set), set the right channel to ISS and then turn channel 1
off: `--set-transmitter-type=1,10`.

A Vue listening to a Vantage Pro2 ISS lists it as a rain station, not an ISS; turning that
off is not asked about.  And on a console with no ISS it listens to (that Vue, or one set
up with none), an unused channel can still read as an ISS in `--info`, though inactive:
changing that channel is asked about as if it took the ISS away, and with `-y` refused.
Run it without `-y`.

## `--set-time`

With the built-in driver this sets the console to the computer's time.  Here it steps the
console, by whole seconds, to the *center of its daily drift* — which, for a console that
loses time, is deliberately ahead of the computer's time after midnight and behind it
before — and it may decline to do anything at all.  It prints what it did.  See
[Setting the clock by hand](clock.md#setting-the-clock-by-hand).  A console the driver is
steering never needs it: it is for one whose clock was lost.  On a console being steered,
over any connection, it also writes the midnight jump that only cancels the drift if the
console holds another, so the console does not correct the set again at midnight.

## `--info`

As well as the built-in driver's report, it shows the console's midnight jump and what the
driver has learned about its clock.  See
[What `weectl device --info` shows](clock.md#what-weectl-device---info-shows).

## When the console does not accept a command

A `weectl device` action that the console does not answer, or refuses, ends in one line on
the standard error and exit status 1, with every type of console:

| It says | Because |
|---|---|
| `Could not start with the console: ....` | The connection could not be opened, the console did not wake, or it did not answer the driver's first questions (its settings, its model).  No action was begun. |
| `The console refused the command.  If this was a setting, check it with weectl device --info.` | An advantage console answered that it will not do it: a value out of range, or a setting it could not save.  The driver does not ask again. |
| `The command failed: ....  If this was a setting, check it with weectl device --info.` | Anything else: no answer after the driver's tries, or an answer that could not be read. |

An action is several exchanges with the console, and one that fails part way may have made
part of its change: that is why the line sends you to `--info` and does not say what was
set.  `--set-wind-cup` prints its own two lines when the console does not answer it or refuses
it, and also exits with status 1.  So does `--set-transmitter-type` with `-y` when the change
would take the console's ISS away ([Moving the ISS](#moving-the-iss---set-transmitter-type)).
Any other action the driver itself declines (a value it will not send, a `Nothing done.`) is
not one of these.

## With an advantage console

With `type = advantage` (3.5) three options behave differently, because the console stamps
its own data and keeps its own clock:

- **`--set-time`** sets nothing.  It prints how the console's clock reads against this
  computer's, and whether the console reports its clock synchronized.  See
  [An advantage console](clock.md#an-advantage-console).
- **`--info`** is headed `Advantage console settings:` and begins with who the console says
  it is (its name, its version and its protocol number) and, in one line, the Davis
  console it answers the Davis commands as.  A console that says a later protocol than the
  driver's is spoken to in the driver's, and the row says both:
  `11 (this driver speaks 10 to it)`.  In place of the clock report it shows the
  console's time, whether the console reports its clock synchronized, and the difference
  from this computer's clock
  ([An advantage console](clock.md#an-advantage-console)); `CONSOLE SETTINGS` has no
  `Onboard time` row, the time being there.  The other sections are the same as for a
  Davis console.
- **`--dump`** asks for every archive record the console has with each record's own time,
  so the repeated hour of a fall back is stored as the two hours it was.  An advantage
  console can hold years of records, far more than a Davis console's 2,560.  From one that
  speaks protocol 2 the records carry its finer values, as a download's do, and from one
  that speaks protocol 3 each has its own interval and its reception figure for the time
  the console listened.  From one that speaks protocol 4 each has the console's own count
  of every station's reception, from one that speaks protocol 5 its solar radiation and UV
  finer, from one that speaks protocol 8 every extra temperature and humidity station, and
  from one that speaks protocol 9 the UPS's values, THSW and the transmitters' battery
  flags.

Every other option sends the same Davis commands as to any console.  What differs is whose
setting it changes.  With a second console named ([A second
console](installation.md#a-second-console)), that is always the first: `weectl device` never
connects to the second.

**A setting belongs to the console, and every host on that console gets the change.**  An
advantage console serves several WeeWX hosts at once, each connection independently of the
others, which is why WeeWX does not have to be stopped for `weectl device` here.  Only the LOOP stream and the place in
an archive download are a connection's own.  Everything `weectl device` writes is the
console's — the transmitter table, the archive interval, the calibration offsets, the
barometer and altitude, the latitude and longitude, the start of the rain year, the rain
bucket, temperature logging, the wind cup — and so is the console's archive.  So before
changing one, think of the other hosts:

- **`--set-interval` and `--clear-memory` clear the console's archive for every host.**  On
  a Davis console that is a few days of records; here it can be years.  The records each
  host has already stored in its own database are not touched.
- **`--set-transmitter-type`** changes what the console listens to, for every host.
- **`--set-dst`, `--set-tz-code` and `--set-tz-offset`** are refused: the console's time zone
  is its computer's, and `weectl device` says `The console refused the command.`  `--info`
  shows the zone the console keeps.  The console's computer and every host must be set to
  the same time zone.
- **`--logger-summary`** covers the console's newest 2,560 records, the memory of a Davis
  console, where `--dump` brings every record it has.

The console's own manual says what it does with each option.

## Fixed here

Several `weectl device` options work with this driver and misbehave with the built-in one —
`--set-retransmit` above all, which there programs the wrong channel.  They are listed in
[Differences from the built-in driver](differences.md#weectl-device).
