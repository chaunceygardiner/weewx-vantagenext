---
title: Troubleshooting
layout: default
nav_order: 9
description: Diagnosing weewx-vantagenext — confirming the driver is the one running, symptoms and their causes, what each log message means, and printing live LOOP packets from the command line.
---

# Troubleshooting

[weewx-vantagenext manual](https://chaunceygardiner.github.io/weewx-vantagenext/) ·
[weewx-vantagenext on GitHub](https://github.com/chaunceygardiner/weewx-vantagenext) ·
[Report an issue](https://github.com/chaunceygardiner/weewx-vantagenext/issues)

---

Start here: **is this driver the one running?**  At startup it logs

```
INFO user.vantagenext: Driver version is 3.5
```

If that line is missing, `station_type` in `[Station]` is not `VantageNext`, and everything
in this manual is describing a driver you are not running.

## Symptoms

| Symptom | Likely cause |
|---|---|
| WeeWX will not start: `KeyError: 'port'` (or `'host'`) | `[VantageNext]` has no `port`, or `type = ethernet` or `type = advantage` with no `host`.  Settings in `[Vantage]` are not read; see [Switching from the built-in driver](installation.md#switching-from-the-built-in-driver). |
| WeeWX will not start: `Import of driver failed: loop_request must be 1, 2 or 3 (weewx.conf says ...)` | Since 3.5 a `loop_request` other than 1, 2 or 3 stops the driver at startup.  Set it to 1, 2 or 3, or delete the line (the default is 1).  See [`loop_request`](configuration.md). |
| `Could not open serial port ...` and then a failure to start | The port named does not exist, or your WeeWX user may not open it (on Debian, serial ports belong to the `dialout` group). |
| `SerialException on read.` with `Is there a competing process running??` | Something else has the port: a second `weewxd`, or a `weectl device` left running. |
| `rxCheckPercent` low in one record just after midnight, or in the record a clock set fell in | Routine: the console let go of its transmitter, for about a minute after a set, or now and then for a few minutes at midnight.  See [What it costs in reception](recovery.md#what-it-costs-in-reception). |
| `rxCheckPercent` is implausibly low, or missing | It is gauged against `iss_id` (except from an advantage console that speaks protocol 4, whose records name the station themselves: the ISS, or with no ISS the wind station).  Check the `ISS ID is ...` line at startup against your transmitters; a live `iss_id` line in `weewx.conf` overrides detection.  See [`iss_id`](configuration.md#iss_id). |
| `rxCheckPercent` low or missing in one record, `type = advantage` | Low, in the first record after the console's receiver restarted, from a console that speaks protocol 1 or 2: the record covers only the time since the restart and is gauged against a whole interval.  Missing, from a console that speaks protocol 3: less than one packet was due in the time the console listened for the ISS in that record, or the ISS's transmitter ID was changed inside its interval.  Missing, from a console that speaks protocol 4: no packet of the ISS was due, the console not having found it yet after its receiver started or after its list of stations was changed; from a console set up with no ISS the figure is the wind station's, and with no wind station either no record has one.  None of these is a fault.  See [An advantage console](installation.md#an-advantage-console). |
| The wind reads wrong after `--set-wind-cup` | The codes differ from WeeWX's guide: `1` is small here.  See [Configuring the console](console.md#the-wind-cup-codes-are-different-here). |
| A warning that the console clock `will be kept by setting it` | The driver could not steer this console, and says why.  See [When the driver falls back to setting the clock](clock.md#when-the-driver-falls-back-to-setting-the-clock). |
| `Clock stepped` lines in the log | The clock was set: by the `max_drift` backstop or `weectl device --set-time` (`forced`), which can set any console, steered or not, when something else has moved its clock or it started [far off center](clock.md#a-clock-that-starts-off-center); or by the driver's own rule, on a console it has fallen back to setting.  A console the driver is steering is never set by the driver itself. |
| WeeWX logs `Clock error` values of two or three seconds and the driver does nothing | That can be right.  The error is a daily sawtooth as tall as the console's drift; the driver centers it and cannot flatten it.  Judge by the driver's own `off center` line. |
| `Clock stepped ... (forced)` lines on a console the driver is steering, with no power loss, clock set by hand or [far off-center start](clock.md#a-clock-that-starts-off-center) to explain them | `max_drift` is too small and WeeWX is forcing sets.  See [Configuration](configuration.md#the-clock-and-stdtimesynch). |
| Two startup clock lines, a moment apart | WeeWX asks for the console's time twice as it starts: the clock service's check, then the archive service as it sets its first archive period.  On a serial or USB console both are precise readings and agree to a few hundredths; on a slow link they can differ by the link's round trip, and one can be an `about` line, half a second off.  Over ethernet both are `about` lines, whole-second readings, and can differ by up to a second.  A restart where a reading is due logs that reading's lines between them.  See [the clock lines in the log](clock.md#the-clock-lines-in-the-log). |
| WeeWX will not start: `... answered a newline and did not answer ADVID, as a Davis console or a WeatherLinkIP does not`, or `... accepted the connection and did not answer` from an address that is a Davis console | `type = advantage` is pointed at a Davis console or a WeatherLinkIP.  Use `type = ethernet`.  See [An advantage console](installation.md#an-advantage-console). |
| Short reads in the log | Usually routine.  See [Routine, or a fault?](recovery.md#routine-or-a-fault) |
| A warning at startup that an option is obsolete and ignored | Delete the option.  See [Obsolete options](configuration.md#obsolete-options). |
| A warning at startup that `clock_check` is more than the driver can steer the clock with | Lower it to the figure the warning gives, or delete it for WeeWX's default.  See [Configuration](configuration.md#the-clock-and-stdtimesynch). |

## Log messages

Every message the driver logs at INFO or above while WeeWX is running, other than the
startup summary shown on the [Installation](installation.md#confirming-it-took) page.
(One more pair at WeeWX's `debug = 2` only: a LOOP packet that fails its checksum is also
logged with its CRC and its bytes, `LOOP buffer failed CRC check. Calculated CRC=...` and
`Buffer: ...`.)  `...` stands for a value.

### Clock

The driver keeping the clock by its midnight jump (see [Keeping the console clock](clock.md)):

| Message | Meaning |
|---|---|
| `The [StdTimeSynch] clock_check of ... s in weewx.conf is more than the driver can steer the clock with: the console clock is read on the engine's checks, and one must fall between ten past midnight and half past eleven every day, which with this station's LOOP batch allows ... s at most (WeeWX's default is 14400).  Days without a check learn nothing and keep their midnight jump.` | A WARNING at startup: the interval leaves whole days with no check.  Lower `clock_check` in `[StdTimeSynch]` to the figure given, or delete it for WeeWX's default of four hours. |
| `Clock: the link failed part way through a precise reading (...); one whole-second reading stands.` | On a serial or USB console, an I/O error, past the driver's retries, on a poll after a reading's first: that first reading stands, coarse, and the check goes on.  It follows the `Max retries exceeded while getting time` line the failed poll logs.  (A console that does not answer the first poll is an error WeeWX handles: its clock service logs it and moves on; at startup weewxd restarts a minute later.) |
| `Clock: the console's midnight jump is ... s; learning its drift.` | At the first clock check, with nothing learned yet.  Over ethernet it ends `learning its drift from whole-second readings.` |
| `Clock: LEARNING, midnight jump ... s.`, `Clock: STEERING, midnight jump ... s, drift ... s a day.` or `Clock: FALLBACK, midnight jump ... s, drift ... s a day.` | At the first clock check: resuming what it had learned.  The drift is named once it is known; a FALLBACK is followed by its reason, below. |
| `Clock: the console's midnight jump is ... s, not the ... s last held: another console, or one set by hand.  Learning its drift afresh.` | The console is not the one the driver knew. |
| `Clock is ... s off center (..., midnight jump ... s).` | The routine check: a precise reading.  Nothing needed doing. |
| `Clock is about ... s off center (one reading, good to +-0.5 s; ..., midnight jump ... s).` | A check on which the link was too slow to read the clock precisely: one whole-second reading.  Nothing needed doing; if every check on a serial or USB console reads this way, see [What the driver does](clock.md#what-the-driver-does).  Over ethernet every check reads this way, and the reading is kept, about one in 50 minutes at most: see [A WeatherLinkIP](clock.md#a-weatherlinkip). |
| `Clock: drift ... s a day, midnight jump ... s; steering.` | The drift is learned; the driver starts steering. |
| `Clock is ... s off center (drift ... s a day); midnight jump ... s kept.` | The day's decision: the jump stays.  Over ethernet the drift is followed by `, fitted to ... whole-second readings`: where the clock stands comes from the line through them. |
| `Clock is ... s off center (drift ... s a day); midnight jump ... -> ... s.` | The day's decision: a new jump was written, and read back.  Over ethernet, as above.  With `after a set: the jump that only cancels it` inside the parentheses, it is logged at a clock set on a console being steered, over any connection: the set has done the correcting, so the jump goes back to the one that only cancels the drift.  Over ethernet that jump is held until four readings have placed where the set landed, and `the evening after a set: ...` is that evening's decision writing it when the set could not. |
| `Clock: a reading ... s from what the drift predicts: something moved the clock.  Learning its drift afresh from this reading.` | A power loss, a set by hand, another console.  Expected once after such an event. |
| `Clock: no drift fits the readings (...): something moved the clock.  Learning its drift afresh from this reading.` | The same, found from the line itself: usually while the driver is still learning the drift.  Expected once after such an event. |
| `Clock: writing a ... s midnight jump failed: ...` | The write failed on every try — or landed with only the console's answer lost, which the next reading finds by reading the console — or, `it reads back ...`, the console holds something other than what was written.  Two failures running, and the driver falls back. |
| `Clock: a ... s midnight jump was written but could not be read back (...); the next reading finds what the console holds.` | The next reading the driver keeps (the morning's on a serial or USB console; the next check's, over ethernet) reads the console's jump and carries on from it. |
| `Clock: the console's midnight jump could not be read (...); trying again at the next check.` | A read error before a reading the driver keeps (two a day on a serial or USB console, one at every check over ethernet), on every try: that check takes no reading.  Routine once; every check, and the console or its connection is failing. |
| `Clock: ...; the clock is kept by setting it.` | Falling back, and why: logged when a console starts out falling back (its memory holds no valid jump), and again each time WeeWX starts while it is falling back, whatever the reason. |
| `Clock: no longer connected over ethernet; the console's midnight jump is ... s; learning its drift.` | The first start over serial or USB after running over ethernet: steering begins afresh. |
| `Clock: connected over ethernet; the console's midnight jump is ... s; learning its drift from whole-second readings.` | The first start over ethernet after running over serial or USB, or after 3.2 or earlier (which kept a WeatherLinkIP's clock by setting it): steering begins afresh, two days on (sooner, for a clock more than a second off center).  See [A WeatherLinkIP](clock.md#a-weatherlinkip). |
| `Clock: no decision yet: ... readings since the last set, ... needed to place the clock; until then the midnight jump is ... s, the one that only cancels the drift.` | Over ethernet, the evening after a clock set: where the set landed is learned from the readings that follow it, and until there are enough the console holds the jump for a clock at center, where the set put it.  Routine after a set. |
| `Clock: no decision yet: the readings make no line; midnight jump ... s kept.` | Over ethernet, the evening's readings could not be fitted.  Routine once; every evening, and something is wrong with the readings. |
| `Clock: the readings saved were taken over ...; learning the drift afresh.` | A console with no valid jump, falling back, moved between serial or USB and ethernet: the jump it fitted stands, but its readings, sets and drift from the other link are dropped. |
| `Clock: ....  The console clock will be kept by setting it instead; delete ... to try steering it again.` | A WARNING: falling back, and why.  See [When the driver falls back](clock.md#when-the-driver-falls-back-to-setting-the-clock). |
| `Clock state ... could not be used (...): learning the console clock afresh.` | The state file was missing a piece, or unreadable.  Harmless. |
| `Could not save the clock state to ...: ...` | A WARNING: the archive directory is not writable.  The clock is still kept; only what was learned is lost at the next restart. |
| `Clock is ... s off center; not set.` | WeeWX asked for a set, and the clock was already within half a second of center. |
| `Clock stepped ... s (forced): error ... -> ... s (...)` | The backstop: WeeWX asked for a set past `max_drift`.  The number at the end is the LOOP packets read so far.  Over ethernet the second figure is where the step was aimed: the set is not read back. |

After falling back, the driver keeps the clock by setting it, and says so in these:

| Message | Meaning |
|---|---|
| `Clock is about ... s off center (one reading, good to +-0.5 s; threshold ...).` | The routine check.  Nothing needed doing. |
| `Clock is about ... s off center (one reading, good to +-0.5 s; threshold ...), but it may not be set for another ... hours (weewx started, or the clock was set, too recently); leaving it alone.` | The clock is beyond its threshold, but WeeWX started within the last 30 minutes or the clock was set within the last 20 hours.  If it adds `this console's clock is not keeping to its drift`, the console is not behaving as measured. |
| `Clock is ... s off center (threshold ..., measured to ... ms); not set.` | A precise measurement found the clock within its threshold after all.  It is not measured again until after midnight. |
| `Clock is ... s off center (threshold ..., coarse); not set.` | The same from a whole-second reading: over ethernet, or on a check where the link was too slow to read the clock precisely. |
| `Clock stepped ... s: error ... -> ... s, off center ... -> ... s (threshold ..., ...) (...)` | The clock was set: the step, the true error and the off-center distance before and after, how precisely it was measured, and the LOOP packets read so far. |

Setting the clock, whoever asked — the `max_drift` backstop, `weectl device --set-time`, or the
driver falling back:

| Message | Meaning |
|---|---|
| `setTime ignored during time change transition period.` | A clock set asked for inside a [time change window](dst.md). |
| `setTime ignored in the 600 seconds after midnight, while the console's daily jump may be in progress.` | A clock set asked for in the first ten minutes of the day.  WeeWX will ask again at the next check. |
| `setTime ignored in the last 60 seconds before midnight, while the console's daily jump may be in progress.` | A clock set asked for in the last minute of the day.  WeeWX will ask again at the next check. |
| `After the clock set the console reads ...; expected ....` | The console did not take the time it was given.  Once is a curiosity; repeatedly, report it.  Only on a serial or USB console: a set over ethernet is not read back. |
| `The clock was set, but could not be read back to check it: ...` | A read error straight after the set, which is when they are most likely.  The set itself succeeded.  Only on a serial or USB console. |
| `Max retries exceeded while getting time` / `Max retries exceeded while setting time` | The console did not answer.  See [Read errors and recovery](recovery.md). |

### Time changes

| Message | Meaning |
|---|---|
| `time_change_window : ...: ...-...` | At startup: one line per window derived, ten years ahead. |
| `In time change transition period.` | Logged once as each window is entered. |
| `DST adjustment: subtracted ... seconds; caller: ...` / `DST adjustment: added ... seconds; caller: ...` | A time misread by the shift was corrected. |
| `The [[dst_periods]] section in weewx.conf is obsolete and IGNORED: DST time change windows are derived from the OS timezone database. Please delete the section.` | Delete the section. |
| `The ... option in weewx.conf is obsolete and IGNORED: ...  Please delete the option.` | At startup, for each of `set_time_padding`, `time_set_goal`, `clock_drift_secs`, `day_start_jump` and `clock_recenter_threshold` still in weewx.conf.  Delete it: see [Obsolete options](configuration.md#obsolete-options). |

### Reading from the console

| Message | Meaning |
|---|---|
| `get_packet: Expected 99 chars; got .... (...)` | A truncated LOOP packet; a new batch was started at once.  Routine. |
| `LOOP gap ... s across the console's midnight (the read waited ... s of its ... s timeout).` | Once a night: how long the console's own midnight silence held the LOOP stream, and how much of it the read waited out.  See [the recovery page](recovery.md#the-consoles-midnight). |
| `timeout            : 5.0 s (weewx.conf says ... s; raised to 5.0 s, the least a read waits with this driver)` | At startup: `timeout` is set below 5 in weewx.conf and 5 is used.  Delete the line or raise it. |
| `genDavisLoopPackets: repeated bad read.` | The packet after a truncated one was truncated too. |
| `LOOP try #...; error: ...` | A LOOP packet failed for another reason and is being retried. |
| `LOOP max tries (...) exceeded.` followed by `genLoopPackets: Error: .... (try ...)` | Every retry failed; a new batch is being started. |
| `... LOOP batches in a row failed; closing the port and opening it again.` | Five batches failed in a row, so the port may be dead: a dropped WeatherLinkIP connection, a USB adapter that came back as a new device.  See [the recovery page](recovery.md#any-other-error). |
| `The port is open again.` | The reopen worked at its first attempt; LOOP batches go on from here. |
| `The port is open again.  It took ... tries over ... seconds.` | The reopen worked after the port had failed to open: how many attempts it took, and how long from closing the port to opening it.  The failed batches before the reopen are not in that time. |
| `Could not open the port again: ....  Trying again in ... seconds.` | The console, the adapter or the WeatherLinkIP is still not there.  It is tried every five seconds until it opens; this line comes at the first failure and then once a minute. |
| `DMPAFT try #...; error: ...` / `DMPAFT max tries (...) exceeded.` | As the `LOOP try` and `LOOP max tries` lines above, while downloading archive records.  This one is handed to WeeWX. |
| `Logger promised ... archive records, but returned ... before its timestamps went backwards.` then `This is what corrupt logger memory looks like; a console whose clock was moved back, or one that replaced another, can look the same.  For how to fix it, see ...` | Two ERROR lines, with a Davis console, while downloading archive records (3.5): the console sent a record more than two hours older than the one before it, with more than five of the records it had promised still to come, and records are missing: the newest record received was more than two archive intervals old, or the first more than two intervals after the last record WeeWX had.  (A sound console was seen to promise a page more than it holds and still send every record up to the present; that is not reported.)  Its archive memory may be corrupt, and the address in the line says what to do about it.  Two other things look the same: a console whose clock was moved back by more than two hours, which ends by itself when its time passes the last record stored, and one that replaced another while WeeWX was stopped and still holds old records of its own, which clearing its memory ends.  A clock moved back while WeeWX runs is reported from the second download after it; one that replaced another while WeeWX runs sends the records it makes from then on, and is not reported.  For corrupt memory or a clock moved back, the lines come at every download until it is put right. |
| `Could not open serial port ..., sleeping 5s and trying again.` | The port was not ready at startup. |
| `ISS ID is ...` | At startup: the ISS configured, or found in the transmitter table. |
| `LOOP try #...; error: Unknown LOOP packet type ...` | The console sent a packet type the driver does not decode.  It is retried like any other bad packet; see the `LOOP try` row. |
| `The rain collector code of ... is ..., which is none the driver knows (0, 1 or 2).  Rain is left out of what is read from it while it holds that code.` | An ERROR, at startup, or with a second console named when the console being read begins to say such a code or the driver moves to a console that holds one: its setup holds a rain collector code that stands for no collector (3).  The driver reads everything but rain from it, and says so this once, not with every packet; `weectl device --info` shows the rain bucket type as `unknown`.  Set the collector (`0` for 0.01 inches, `1` for 0.2 mm, `2` for 0.1 mm): with one console, `weectl device --set-bucket`, then restart WeeWX.  With a second console named no restart is needed: the driver takes the new code within a few minutes; the first is set with `weectl device --set-bucket`, and the second, which `weectl device` never reaches, by running it with a configuration whose `host` is that console.  Archive records stored while the code stood have no rain, and WeeWX does not fetch them again.  A Davis console's keys offer only the three collectors, so the code was written by a program. |

### Talking to the console

These come from the exchange of commands beneath everything else, and they are the same
messages the built-in driver logs.  One, now and then, followed by normal service, is a
retry that worked.  A run of them means the console is not answering: power, cabling, the
data logger's seating, or a second program holding the port.  With `type = advantage`, a run
of the first one after `Lost the connection to the console` is the console's receiver
restarting, and ends by itself ([the recovery page](recovery.md#an-advantage-console)).

| Message | Meaning |
|---|---|
| `Unable to wake up Vantage console` | The console did not answer the wake-up. |
| `send_data: no <ACK> received from Vantage console` | A command was sent and not acknowledged. |
| `Unable to pass CRC16 check while sending data to Vantage console` | The console rejected the checksum of what it was sent, every try. |
| `Unable to pass CRC16 check while getting data` | What the console sent failed its checksum, every try. |
| `Max retries exceeded while sending command ...` | A command got no usable answer, every try. |
| `While getting EEPROM data value at address 0x...` | A console setting could not be read. |
| `_determine_hardware; retry #...: '...'` then `Unable to read hardware type. Check for 2nd instance of weewx. Also, try power cycling. ` | At startup the console would not say what it is.  The message's own advice is good. |
| `Inconsistent EEPROM calibration values` | The console's calibration table failed its own consistency check; the offsets are not reported. |
| `SerialException on read.` / `SerialException on write.`, then `   ****  ...` and, on a read, `   ****  Is there a competing process running??` | The operating system reported an error on the serial port — usually that the device went away, or that something else has it open. |
| `Socket error while opening port ... to ethernet host ....` / `Unable to connect to ethernet host ... on port ....` | `type = ethernet` or `type = advantage`: the WeatherLinkIP or the console could not be reached at startup. |
| `ip-read error: ...` / `ip-write error: ...` | `type = ethernet`: the connection failed in use.  `type = advantage`: only `ip-read error: timed out`, a read the console did not answer in time; a connection that has gone is the `Lost the connection` line below. |

### An advantage console

With `type = advantage` (see [An advantage console](installation.md#an-advantage-console)):

| Message | Meaning |
|---|---|
| `Advantage console ...: version ..., protocol ....` | Each time the connection is opened, at startup and at a reopen: the console's name, its program's version and its protocol number, the newest protocol it serves (it serves every earlier one too, so the driver may speak an earlier one to it). |
| `time change windows: not used with type = advantage` | At startup.  See [Daylight-saving time changes](dst.md#an-advantage-console). |
| `loop_request       : not used for the LOOP packets weewxd reads from this console (protocol 2 sends LOOP1 and LOOP2 in every frame)` | Each time the connection is opened, at startup and at a reopen, after the `Advantage console ...` line, if `loop_request` is in `weewx.conf` and the console speaks protocol 2 or later: every LOOP packet then has all the fields of both Davis packets, and `loop_request` chooses nothing.  Harmless.  It is still what `weectl device --current` asks for. |
| `command_delay      : not used with type = advantage` | At startup: the option is in `weewx.conf`.  With this type the driver reads every reply to its end, and waits for nothing else.  Harmless. |
| `tcp_send_delay     : not used with type = advantage` | At startup: the option is in `weewx.conf`, and belongs to `type = ethernet`.  Harmless; delete it if the station is staying with this type. |
| `Clock: the advantage console reports that its clock is not synchronized.` | A WARNING at a clock check.  The time is still used; WeeWX's `Clock error` line says whether it is wrong.  See [An advantage console](clock.md#an-advantage-console). |
| `Clock: not set.  An advantage console keeps its own clock; it reads ... s against this host (the console reports its clock ...).  Check the time service on whichever is wrong.` | A WARNING: WeeWX asked for a clock set past `max_drift`, and the driver sets nothing on this console. |
| `Clock: not set.  An advantage console keeps its own clock, and it did not answer when asked the time.` | The same, when the console did not answer. |
| `LOOP try #...; error: LOOP frame failed CRC check` | A LOOP packet failed its checksum.  The batch is ended and the next one has the console send the packet again.  See [the recovery page](recovery.md#an-advantage-console). |
| `LOOP frame stamped ... could not be decoded: ...` | A LOOP packet arrived whole and the driver could not decode it: a packet type it does not know, or a frame from a console that speaks protocol 2 or later whose two halves are not LOOP1 then LOOP2 (`LOOP frame with packet types ... and ..., not 0 and 1`), a fault in the console's program; report it there.  It is skipped, and the batch goes on. |
| `LOOP: ... packets not received: the console sent nothing stamped after ... and before ....` (`1 packet not received` when it is one) | An ERROR, `type = advantage`.  The console stamps a LOOP packet for every even second, and the one just received is stamped four seconds or more after the one before it: the console sent none for the seconds between, and the line says how many packets that is.  Either the console no longer held them (its receiver restarted, which empties the ten minutes of packets it keeps, or the driver was away for longer than that), or it never made them (it makes none while its receiver is down, across a forward step of its clock, or in a long stall of its program).  After `Lost the connection to the console (...)`, it is what that restart cost.  Nothing is asked again.  Archive records are not affected: they are downloaded by their own times.  The first packet after WeeWX starts the driver is not checked, so what went by before it is not counted.  See [the recovery page](recovery.md#an-advantage-console). |
| `Lost its place in what the console sends (...); opening a new connection.` | An ERROR.  The driver could not be sure where it was in what the console was sending: a reply was given up on part way, or bytes came that it had not asked for.  It opens a new connection, which holds nothing of the old one's, and carries on; LOOP packets missed are sent again.  Once, after a stall in the network, is the recovery working.  Repeatedly, the console or the network between them is at fault.  See [the recovery page](recovery.md#an-advantage-console). |
| `Lost the connection to the console (...).` | An ERROR, `type = advantage`.  (With a second console named the line names the console: `Lost the connection to the console console1 (...)`.)  The console closed the connection, or it failed in use; the parentheses say which.  An advantage console closes every connection when its receiver restarts, an upgrade included.  The driver opens a new connection at its next command, and LOOP packets missed are sent again if the console still holds them.  After a restart of its receiver it does not, and the `LOOP: ... not received` line that follows says how many packets the restart cost.  Followed by `Advantage console ...`, it is the recovery working. |
| `Could not open a new connection: ....` | An ERROR, `type = advantage`.  After one of the two lines above, the console could not be reached, for the reason given: `Connection refused` while its receiver restarts.  The driver tries again every five seconds, and says so again once a minute.  If it goes on, see `Could not open the port again` above. |
| `Reading the second console, ...: the first, ..., has been in trouble for ... s (...).` | An ERROR.  The first console does not answer, for the reason given, and the second is read in its place.  See [A second console](installation.md#a-second-console). |
| `Reading the first console, ..., again, after ... s on the second.` | The first console has been back for a minute, and is read again. |
| `Giving up the connection to the console ...: it sent nothing for 5 seconds.` (or `... 5 LOOP batches in a row failed.`) | An ERROR, with a second console named.  The connection was open and of no use; the other console is tried first. |
| `The second console, ..., answers, and is read when the first, ..., does not.` | At startup, with a second console named: it was connected to once, and can be used. |
| `The second console, ..., does not answer now (...).  It is tried again when the first does not answer.` | An ERROR at startup: the second console could not be reached, for the reason given.  Check `second_host` and `second_tcp_port`, unless you know it to be off. |
| `The second console, ..., is not used: ....` | An ERROR, once for each reason: its archive interval is not the first console's, its clock is more than a second from the first console's (the two must be closely in step), or it speaks a protocol below 4.  It is not read until that is put right. |
| `The archive interval of ... is ... s, and ... said ... s.  Set the two alike, and restart WeeWX.` | An ERROR.  WeeWX started while only the second console answered, took its archive interval, and the first console has another. |
| `The rain bucket of ... is type ..., and ... said type ....  Each one's rain is counted by its own; if one collector feeds both, one setting is wrong.` | An ERROR, with a second console named: the two consoles are set to different rain buckets (`0` is 0.01 inches, `1` 0.2 mm, `2` 0.1 mm).  They hear the same collector, so set the two alike. |
| `ADVDMP: no archive records are taken from the second console, which ....  They wait for the first console, for up to 12 hours.` | An ERROR, once a day.  The second console's records begin after the last one WeeWX stored, or it has none.  LOOP data goes on, and the first console brings the records when it is back. |
| `ADVDMP: the first console has been away for 12 hours.  The second's records, which begin ..., are taken (...): what only the first has from before they begin will not be fetched when it returns.` | An ERROR: that wait has ended. |
| `ADVDMP: the console ... has no record of ... to ....  What follows is taken.` | An ERROR, once for a connection to the second console: a gap in its archive, as after a power cut that stopped both consoles. |
| `second_host        : not used: it is the console host names` | An ERROR at startup: `second_host` and `host` are the same console. |
| `ADVDMP: the console sent no records and said there are more.  The download ends here.` / `ADVDMP: the console sent a record stamped ..., which is not after ....  The download ends here.` | An ERROR, at each archive download while it lasts: the console answered the download with something that asking again would not change.  The records before it were stored, and LOOP data goes on.  It is a fault in the console's archive or its program; report it there. |
| `ADVDMP: the record stamped ... could not be decoded: ....  It is left out.` | An ERROR: an archive record arrived whole and the driver could not decode it (a record type it does not know).  That record is not stored, and the download goes on with the next.  It is a fault in the console's archive or its program; report it there. |
| `ADVDMP: the record stamped ... has listening times the console's rules do not allow (..., ... and ... s).  They are not used.` | An ERROR, from a console that speaks protocol 3: a record came with a listening time, an interval's length or an ISS listening time that cannot be (an interval under a minute, more time listened than the interval holds).  The record is stored, read as a protocol 2 record is: with the station's archive interval and its `rxCheckPercent` against a whole interval (from a console that speaks protocol 4 the reception figures are the console's own counts, and are not affected).  It is a fault in the console's archive or its program; report it there. |
| `ADVDMP: the record stamped ... has a reception block the console's rules do not allow (...).  It is not used.` | An ERROR, from a console that speaks protocol 4: a record came with counts of a station's packets that cannot be (more heard than due, counts for a transmitter ID with no station), with more than one ISS, or with no ISS and no station on transmitter ID 1 (a console set up with no ISS has another station there); the line names the first it found.  The record is stored, read as a protocol 3 record is: its `rxCheckPercent` from the ISS's listening time, and no `rxCheckPercentId...` figures.  It is a fault in the console's archive or its program; report it there. |
| `ADVDMP: the record stamped ... has a means block the console's rules do not allow (..., ..., ... and ...).  It is not used.` | An ERROR, from a console that speaks protocol 5: a record came with a finer radiation or UV, a mean or a high, that cannot be (a negative number, or a high below its mean); the line gives the four as they came, radiation's mean, UV's mean, radiation's high and UV's high, and a 32767 among them is the console's dash for no reading, which is not the fault.  The record is stored with the Davis radiation and UV, means and highs, as a protocol 4 record has them.  It is a fault in the console's archive or its program; report it there. |
| `LOOP: the frame stamped ... has a UPS block the console's rules do not allow (..., ..., ... and ...).  It is not used.  This is said once for a connection.` | An ERROR, from a console that speaks protocol 7: a LOOP packet came with a UPS block that cannot be (a negative number, or an on-battery figure that is neither 1 nor 0); the line gives the four as they came, the voltage, the runtime, the charge and on battery, and a 32767 among them is the console's dash for a value it does not know, which is not the fault.  The packet is used with all four, `consBatteryVoltage` included, as None, and so is every later one like it; the line is not repeated until the driver next connects to the console, so one line does not mean one packet.  It is a fault in the console's program; report it there. |
| `LOOP: the frame stamped ... has a rain block the console's rules do not allow (... and ...).  It is not used.  This is said once for a connection.` | An ERROR, from a console that speaks protocol 10: a LOOP packet came with a total for the week or the calendar year that cannot be (a negative number); the line gives the two as they came, in clicks of the rain collector, and a 2147483647 is the console's dash for a total it does not know, which is not the fault.  The packet is used with `weekRain` and `calendarYearRain` as None, and so is every later one like it; `rain` and the other rain values are not affected.  The line is not repeated until the driver next connects to the console, so one line does not mean one packet.  It is a fault in the console's program; report it there. |
| `LOOP: the frame stamped ... has a radiation and a UV the console's rules do not allow (... and ...).  They are not used.  This is said once for a connection.` | An ERROR, from a console that speaks protocol 5: a LOOP packet came with a finer radiation or UV that cannot be (a negative number); the line gives the two as they came, and a 32767 is the console's dash for no reading, which is not the fault.  The packet is used with the Davis radiation and UV, and so is every later one like it; the line is not repeated until the driver next connects to the console, so one line does not mean one packet.  It is a fault in the console's program; report it there. |
| `ADVDMP try #...; error: ...` / `ADVDMP max tries (...) exceeded.` | As the `DMPAFT` lines above, for this console's download command. |

When the console's answer to who it is cannot be accepted, the reason is one of the lines
below.  At startup it is an ERROR line by itself and WeeWX does not start, as for a console
it cannot reach.  While the port is being opened again it is the reason inside `Could not
open the port again: ....  Trying again in ... seconds.`

| Reason | Meaning |
|---|---|
| `... port ... answered a newline and did not answer ADVID, as a Davis console or a WeatherLinkIP does not.  If it is one, it wants type = ethernet` | The address answers a newline as a console does and gave no answer to the advantage console's own command within the read timeout.  That is how a Davis console or a WeatherLinkIP behaves. |
| `... port ... accepted the connection and did not answer (...).  If it is a Davis console, it wants type = ethernet` | Something accepted the connection and said nothing within the read timeout: an advantage console whose program has hung, another service on that port, or a Davis console that was asleep and needed a second prompt, which wants `type = ethernet`. |
| `... port ... closed the connection as soon as it was opened; an advantage console does this when it has as many connections as it allows` | The connection was closed before anything was answered: the console is serving as many computers as it is configured for. |
| `... port ... closed the connection before it had said what it is` | The connection was closed after it had begun to answer: a console whose program stopped or was restarted at that moment.  The driver tries again. |
| `... port ... began to answer, and the connection failed before it had said what it is (...)` | The same, ended by a network error or by the read timeout: which is in the parentheses.  The driver tries again. |
| `... port ... answered ADVID with ..., which is not an advantage console's answer` or `... answered a newline with ..., which is not a console's answer` | Whatever is at that address is not an advantage console. |
| `... port ... speaks advantage protocol ...; this driver needs 1 or later.  Upgrade the advantage console` | The console's program is older than this driver needs.  A console newer than the driver is spoken to in the driver's own protocol, which it still serves. |

## Printing live LOOP packets

To see what the console is sending, with WeeWX out of the picture, the driver can be run
by hand.  It opens the station's serial port, so **WeeWX must be stopped first**.

Run it with the Python that runs WeeWX, from the directory that holds the installed `user`
directory — `~/weewx-data/bin` for a pip install, `/etc/weewx/bin` for a package install:

```
cd ~/weewx-data/bin
~/weewx-venv/bin/python -m user.vantagenext --print-loop-packets --port=/dev/ttyUSB0 --iss-id=1
```

It prints each decoded packet as it arrives, until interrupted with Ctrl-C:

```
{'dateTime': 1789772412, 'usUnits': 1, 'barometer': 29.921, 'inTemp': 71.3, ...
```

| Option | Default | |
|---|---|---|
| `--port` | `/dev/vantage` | The serial port.  Serial connections only. |
| `--iss-id` | `1` | The ISS's transmitter id, which `rxCheckPercent` is gauged against. |
| `--version` | | Print the driver's version and exit. |

It reads no `weewx.conf`, so the driver's defaults apply to everything else, and its log
lines go to the system log under the name `vantagenext`.

`weectl device --info` and `weectl device --current` are the other two read-only looks at
the console, and they also need WeeWX stopped, except with an advantage console, which
serves each connection independently.  `--info` includes the console's midnight
jump and what the driver has learned about its clock; for an advantage console it shows
who the console says it is, its time, whether it reports its clock synchronized and the
difference from this computer's clock.

## Reporting a problem

Open an [issue](https://github.com/chaunceygardiner/weewx-vantagenext/issues) with the
driver's startup lines from the log, the lines around the trouble, the console model and
firmware date (`weectl device --info` prints both), and how the console is connected.  With
an advantage console, give the `CONSOLE:` rows at the head of that report instead: its name,
version and protocol number.
