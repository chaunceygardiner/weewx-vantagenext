# weewx-vantagenext change history

## 3.5 UNRELEASED
- ACTION REQUIRED if weewx.conf sets `loop_request` to anything but 1, 2 or
  3: the driver now stops at startup with an error that says so.  Set it to
  1, 2 or 3, or delete the line (the default is 1).
- ACTION REQUIRED if a script runs `weectl device --set-transmitter-type` with
  `-y` to turn off the console's only ISS or make it another station: that is
  now refused, with exit status 1.  Run it without `-y`, at a terminal.
- A third connection type, `type = advantage`, for an advantage console: a
  computer that listens to the Davis transmitters itself and answers on the
  network as a console does (the advantage-console program is still under
  development).  With it the driver asks for LOOP packets, archive
  records and the time by the console's own commands, in which the console
  stamps everything with its own time.  The driver uses each stamp as it
  arrives, so a LOOP packet is counted by WeeWX in the archive period the
  console counted its readings in; with a Davis console a packet read just
  after an interval ends can hold a gust the console put in the interval
  before.  After an archive download, and after a connection that was lost and
  opened again, the console sends the LOOP packets the driver missed, for up to
  ten minutes back; packets the console does not send, those of a restart of
  its receiver among them, are logged with their number (`LOOP: ... not
  received`), but for what goes by while WeeWX restarts the driver.  A
  connection the console closes (it closes them all
  while its receiver restarts) is opened again by the driver's next command,
  tried every five seconds, so a clock check or an archive download rides out
  a restart of up to about a minute (a longer one is raised to WeeWX, as an
  outage of any console is).  Archive records come with their own times, so the repeated
  hour of a fall back is not ambiguous and no time change window is used.  The
  console keeps its own clock and is the one source of time:
  the driver steers and sets nothing, WeeWX's
  `Clock error` line reports the difference at every clock check, and the
  driver warns when the console says its clock is not synchronized and when
  WeeWX asks for a set past `max_drift`.  The console is asked who it is every
  time the connection is opened, so `type = advantage` pointed at a Davis
  console or a WeatherLinkIP stops with a line that says so.  A console that
  speaks a later advantage protocol than the driver is spoken to in the
  driver's own, which it still serves; an earlier one is refused.  `weectl
  device --set-time` sets nothing and says how the two clocks compare, `--info` says who
  the console is (its name, its version and its protocol number) and shows
  its own time, whether it reports its clock synchronized and the difference
  from this computer's clock, and `--dump` takes every record with its own time.
  `weectl station reconfigure` offers `advantage` among the connection types
  and asks for the console's host.  `type = ethernet` works with an advantage console as before, as with any
  Davis console.
- With `type = advantage` a second advantage console can be named
  (`second_host`, and `second_tcp_port` if it is not 22222; a new install's
  weewx.conf has the three options for it commented out).  WeeWX reads it
  while the first does not answer: from about five seconds after the first
  closed its connection, unless it is back by then, as it is after an
  upgrade, or after one read timeout when the first goes silent or answers
  and sends nothing.  It is asked for the LOOP packets after the last one
  received, so none is missed by the change.  Once a minute the driver asks
  the first console for its last minute of packets, and reads it again when
  it has them.  The second console's inside temperature and humidity and its
  UPS's values are left out while it is read, since they are another room's
  and another UPS's; `second_inside = true` takes them.  The two consoles'
  clocks must be closely in step.  A second whose clock is more than a second
  from the first's, or whose archive interval is another, is not used; the
  driver connects to it once when WeeWX starts and logs whether it can be.
  One whose records begin after the last one WeeWX stored gives none until
  the first has returned or been away for twelve hours.  Every change is
  logged, and the lines about a connection name the console.  `weectl device`
  never reads the second.  Without `second_host` nothing is different.
- A weectl device action the console does not accept ends in one line and
  exit status 1, where it ended in a traceback: `Could not start with the console`,
  `The console refused the command` (an advantage console's refusal) or `The
  command failed`, the last two sending you to --info to check a setting.
  --set-wind-cup, which already printed its own lines for a console that
  did not answer, now exits with status 1 too.  The line names a command as it was sent (`LAMPS 1`).  A Davis console's and a WeatherLinkIP's tries are as they were.
- With `type = advantage` the reply to a Davis text command (weectl device's
  VER, NVER, RXCHECK, BARDATA, BAR=, SETPER, LAMPS, START and STOP) is read
  to its end, and the data of an EEPROM write is sent once: a reply or an
  acknowledgment that came late was taken for a failure and the command
  sent again.  A command the console refuses is not tried again; that
  includes --set-dst, --set-tz-code and --set-tz-offset, which an advantage
  console refuses, its time zone being its computer's.
  `command_delay` is not used with this type, and one in weewx.conf is
  logged as not used.
- weectl device --info names the console's time zone beside its code:
  `Time zone code: 4 (GMT-08:00) Pacific Time, Tijuana`, and --set-tz-code
  names the zone it set.
- weectl device --info shows an extra humidity sensor's offset as a
  percentage (`+0 %`), as it does the inside and outside humidity offsets; it
  was labeled `F`.  It no longer prints `Querying...` before the report, and
  it leaves out the reception statistics only when the console does not
  answer for them, or answers with something that is not its five figures:
  any other error there was hidden, and Ctrl-C ignored.
- From an advantage console that speaks protocol 10 or later, every LOOP
  packet carries two rain totals no Davis console keeps: `weekRain`, the
  week's, from Sunday unless the console is set to another day, and
  `calendarYearRain`, the rain since January 1, beside `yearRain`, whose year
  begins in the month the console is set to.  Each is None until the console
  knows it.  WeeWX makes a record's value from the LOOP packets, the last of
  the interval, and stores it only if you add a column of that name; the
  records the console sends have neither.  `rain` still comes from `dayRain`.
  Totals the console's rules do not allow are not used, both are None, and it
  is logged once for a connection (`LOOP: the frame stamped ... has a rain
  block ...`).  A console that says 9 or less is read as before.
- From an advantage console that speaks protocol 9 or later, each archive
  record carries the six fields WeeWX otherwise has from LOOP packets alone:
  the UPS's `consBatteryVoltage`, `upsRuntime`, `upsCharge` and `upsOnBattery`,
  `THSW`, and the transmitters' battery flags, `txBatteryStatus`, each in a
  LOOP packet's units.  Until now a record fetched after WeeWX was stopped or
  cut off had none of them.  A field the console had no value for is left out
  of the record, so WeeWX fills it from the LOOP packets it received, as
  before.  A UPS block or battery flags the console's rules do not allow are
  not used, and logged for the record (`ADVDMP: the record stamped ... has a
  UPS block ...`, `... has transmitter battery flags ...`).  A console that
  says 8 or less is read as before.
- From an advantage console that speaks protocol 8 or later, each archive
  record carries every extra temperature and humidity station: `extraTemp4` to
  `extraTemp7` and `extraHumid3` to `extraHumid7`, in tenths, beside the three
  and two a Davis record has room for.  Until now WeeWX had those only from
  the LOOP packets it received, so a record fetched after an outage had none
  of them.  A console that says 7 or less is read as before.
- From an advantage console that speaks protocol 7 or later, every LOOP
  packet carries what the UPS the console runs from says: `consBatteryVoltage`
  is the UPS battery's voltage, and three new fields give the runtime left in
  seconds (`upsRuntime`), the charge in percent (`upsCharge`) and whether the
  UPS is on battery (`upsOnBattery`, 1 or 0).  A value the console does not
  know is None, the voltage included, where a console's LOOP packet says 0
  volts.  The driver tells WeeWX how to make a record's value of each new
  field: the last runtime and charge of the interval, and 1 if the UPS was on
  battery at any time in it; an `[Accumulator]` entry naming the field in
  weewx.conf replaces the driver's.  WeeWX stores the three only once you add
  their columns (`weectl database add-column upsRuntime --type=REAL`, and the
  same for `upsCharge` and `upsOnBattery`).  A UPS block the console's rules
  do not allow is not used, its four fields are None, and it is logged once
  for a connection (`LOOP: the frame stamped ... has a UPS block ...`).  A
  console that says 6 or less is read as before.
- From an advantage console that speaks protocol 5 or later, solar radiation
  and UV come finer than a Davis console gives them: radiation in tenths of a
  W/m² and UV in hundredths of an index, in every LOOP packet (`radiation`,
  `UV`) and in every archive record (`radiation`, `UV`, `highRadiation`,
  `highUV`).  A record's value is the mean of the interval's readings, each
  converted once, where a Davis console rounds every reading to a whole W/m²
  and then rounds their mean again; so weak light that a Davis console shows
  as 0 reads 1.8 or 3.5 W/m².  Where the console has no finer value for a
  sensor the Davis value is kept.  Values the console's rules do not allow are not used and are
  logged (`ADVDMP: the record stamped ... has a means block ...`, and once
  for a connection `LOOP: the frame stamped ... has a radiation and a UV
  ...`).  A console that says 4 or less is read as before.
- From an advantage console that speaks protocol 4 or later, each archive
  record's `rxCheckPercent` is the console's own count: the ISS's packets heard
  over its packets due, both sent with the record, where otherwise it is an
  estimate from the transmitter's nominal period.  A record heard in full reads
  100, a record of a few seconds is not coarse, a record in whose interval the
  console's list of stations was changed has its figure from the packets since
  the change, and `iss_id` plays no part: the record says which transmitter was
  the ISS.  Only a record in which no packet of the ISS was due has none (the
  console had not yet found the ISS, after its receiver started or after its
  list of stations was changed).  From a console set up with no ISS the figure
  is the wind station's (an anemometer on a transmitter of its own), and with no
  wind station either there is none, only the figures of the stations it does
  have.  Each record also carries the same figure for every station the console
  listens to, the ISS among them, as
  `rxCheckPercentId1` to `rxCheckPercentId8` by transmitter ID.  WeeWX's
  database has no column for those: the manual says how to add one.  A record
  whose counts cannot be is read as a protocol 3 record and logged (`ADVDMP:
  the record stamped ... has a reception block ...`).  A console that says 3, 2
  or 1 is read as before.
- `weectl device --set-transmitter-type` asks before a change that leaves the
  console with no ISS it is set to listen to: a warning above its usual
  question, and with `-y` a refusal.  A Vantage Pro2 console left with no ISS
  was measured to make channel 1 its ISS when channel 1 is free, and with two
  channels set to ISS to follow the lower and not hear the other, so an ISS
  moved by turning the old channel off first ended on channel 1 with every
  outside reading missing.  The manual gives the order that is safe (the new
  channel first, then the old one off), and the command points out a lower
  channel that is also an ISS when a channel is set to ISS.
- `weectl device --info` shows a transmitter whose type the console's table
  gives as a number with no meaning (11 to 15) as `unknown` with the number,
  where it ended in a traceback; `--set-transmitter-type` puts such an entry
  right.
- A console whose setup holds a rain collector code with no collector (3) no
  longer stops the driver at startup, nor `weectl device`: the driver starts,
  says so in one ERROR line (`The rain collector code of ... is ...`), reads
  everything but rain, and `weectl device --set-bucket` puts the code right.
  `--info` shows the rain bucket type as `unknown`.  With a second console
  named, the line is said when the console being read begins to say such a
  code, and of each console that holds one when the driver moves to it.  The
  `Unknown bucket type` warning, which would have come several
  times with every packet, is gone.  A Davis console's keys cannot set such a
  code.
- From an advantage console that speaks protocol 3 or later, each archive
  record's `rxCheckPercent` is worked out against the packets due in the time
  the console listened for the ISS, which the console now sends with the
  record.  Before, the first record after the console's receiver restarted,
  which covers only the time since the restart, read low however well the
  transmitter was heard (85 seconds with every packet heard read 28.9 %).  The
  figure is now reception while the console was listening; the time it was down
  shows as LOOP packets not received and as records the console did not make.
  A record in which less than one packet was due has no `rxCheckPercent`, and
  neither has one in whose interval the ISS's transmitter ID was changed; one
  that covers only a few seconds has a coarse figure, which can read under 100
  with nothing missed.
  Each record's `interval` is the record's own, sent by the console, where it
  was the station's archive interval: a record made before the archive
  interval was changed keeps its length.  A record whose listening times
  cannot be is read as a protocol 2 record and logged (`ADVDMP: the record
  stamped ... has listening times ...`).  A console that says 2 or 1 is read
  as before.
- From an advantage console that speaks protocol 2 or later, every LOOP packet
  has all the fields of both Davis packets, LOOP1 and LOOP2, every two
  seconds, and the values the Davis packets round come finer: humidities,
  extra temperatures, dew point, heat index, wind chill and THSW in tenths,
  and the barometer, station pressure and altimeter in ten-thousandths of an
  inch.  Each archive record has its humidities, extra temperatures and
  average wind in tenths, its barometer in ten-thousandths and its wind
  directions in whole degrees.  `loop_request` is not used with such a
  console (a line says so when the connection is opened, if weewx.conf sets
  it).  Every packet now carries the console's dew point, heat index, wind
  chill, THSW, station pressure and altimeter, which WeeWX takes in place of
  its own unless `[StdWXCalculate]` says `software`; the heat index is then
  the console's formula.  A console that says protocol 1 is read as before.
- A console with no ISS set up sends LOOP2 wind values that are not
  readings: 0x7FFF for the two- and ten-minute wind averages, 0x00FF for the
  ten-minute gust and 0xFFFF for its direction.  These were reported as
  3,276.7 mph, 255 mph and 65,535 degrees, and after the console finds its
  ISS the averages go on for about a minute and the direction briefly.  All
  of them are now missing, and a gust of 0xFFFF still is.  This corrects 2.2,
  which stopped treating 0x00FF as missing.  Any LOOP wind direction outside
  1-360 is now missing too, and so is an archive record's wind direction
  outside the 16 compass points.
- A reopen of the port does not begin sooner than five seconds after the
  last one succeeded.  When five LOOP batches fail at once and the port opens
  again at its first try (a console that answers but does not acknowledge
  the LOOP request), the driver used to go round that cycle as fast as the
  console answered, logging each turn.  The first reopen after healthy
  running is not delayed.
- No read waits less than 5 seconds for the console, where the least was 4.5.
  On some nights a console pauses its LOOP packets for 3 to 4.5 seconds,
  several times in the first minutes after its midnight, and a pause of 4.5
  seconds ended a 4.5-second read with part of a packet (`get_packet:
  Expected 99 chars; got ...`, a restarted batch, nothing lost from the archive): four
  times in
  a month on seven Envoys.  The gap across midnight itself also ran to 4.46
  seconds on the Envoys on the night the clocks went back, and runs to 4.4 to
  4.5 seconds on many nights behind a WeatherLinkIP.  A `timeout` under 5 in
  weewx.conf is raised to 5 and said so at startup, in one wording for every
  connection type: `raised to 5.0 s, the least a read waits with this driver`.
- The running gust the driver adds to every LOOP packet (windGust, the highest
  wind speed since the archive period began) now starts afresh with the first
  packet of each archive period, on every connection type.  Before, that
  first packet still carried the gust of the period before: the driver zeroed
  its maximum only when WeeWX announced the period's end, which WeeWX does
  after the new period's first packet has been through.  So one gust could be
  in the LOOP highs of two periods, and at the day's first period in two
  days' highs; and that first packet's own wind was left out of the new
  period's running gust.  The built-in driver does the same.  Archive records
  were not affected under hardware record generation: their gust is the
  console's.
- A Davis console whose archive memory is corrupt is reported: when an archive
  download ends with more than five of the records the console promised still
  to come and records are missing (the newest record received is more than two
  archive intervals old, or the first more than two after the last record
  WeeWX had), two ERROR lines say so and where to find how to fix it (`Logger
  promised ... archive records, but returned ...`).  A console whose clock was
  moved back, or one that replaced another while WeeWX was stopped, can look
  the same, and the line says so.  The records stored are the same.  Taken
  from WeeWX's built-in driver, which has it since 5.5.1 without the second
  condition, and so also logs it when a sound console promises a page more
  than it holds and then sends every record up to the present.
- Sunrise and sunset are left out of a LOOP packet when the console has none
  for the day, where the sun does not rise or does not set, or, with an
  advantage console, until its latitude and longitude are entered.  A console
  sends 65535 for it, which came out as a time 27 days later.

## 3.4 2026-11-15
- The driver logs every option it reads at startup, with the value it uses and
  whether that came from weewx.conf or is the default: the connection's (type,
  port and baudrate, or host, tcp_port and tcp_send_delay, then timeout,
  wait_before_retry and command_delay) as well as max_tries, iss_id,
  model_type and loop_request.  Before, only those last four were logged, and
  the timeout only when it was raised to 4.5 seconds; that is now said on the
  timeout's own line.  The console's hardware name is logged too.  An option
  set in the wrong section, or misspelled, now shows as the default.
- The console clock is now correctly centered on the 23- and 25-hour days of
  a time change.  Each
  of the two jumps beside the day, the one that begins it (chosen the evening
  before) and the one that ends it, now makes up half of its extra or missing
  hour, so the day's drift is shared evenly either side of center.  Before,
  the jump that ends the day made up the whole hour and the one that begins
  it none of it, and a console that loses time spent the fall back day low by
  a forty-eighth of its daily drift (0.07 seconds at 3.3 seconds a day), and
  the spring forward day as much high.
- A port that will not open after five failed LOOP batches is tried again
  every five seconds instead of every minute, so LOOP data resumes within
  seconds of the console, the adapter or the WeatherLinkIP coming back.  In a
  network outage on 13 November 2026 a WeatherLinkIP was reachable again for
  53 seconds before the minute's wait let the driver try it.  With this
  change the driver would have had it back within five seconds.  The failure is
  logged when it first happens and then once a minute, and the line that
  says the port is open again says how many tries it took and how long.
  During a reopen, a serial port that is not there is now reported by the
  ERROR line `Could not open the port again` instead of the INFO line
  `Could not open serial port ..., sleeping 5s and trying again`, which is
  now logged at startup only; a log watcher that counts either line will see
  the change.  The ERROR line `Socket error while opening port ...` is no
  longer logged at each attempt of a reopen either.

## 3.3 2026-10-20
- A forced set while steering a serial or USB console (WeeWX's max_drift
  backstop, or weectl device --set-time) centers the clock for the jump that
  only cancels the drift and writes that jump back at once, as a
  WeatherLinkIP's already did.  Before, a clock 3 to 5 seconds off center at
  its first evening decision could be set by the backstop in the same clock
  check, after the decision had written a jump to bring it in: the set did the
  correcting, and the stale jump carried the clock about two seconds past
  center at midnight, costing a third night.  A write that fails after a set
  no longer counts toward falling back; the next evening's decision recovers
  from it.
- A WeatherLinkIP is steered.  It cannot be read precisely (its logger holds
  every answer for half a second or more), so the driver keeps a whole-second
  reading at every clock check (one in 50 minutes at most) and steers from the
  line through them: it
  learns for two days, takes where the clock stands from the line, keeps a
  band of 0.35 seconds, and within a second of center writes the quarter-second
  on the near side of the drift that moves the clock toward center (the next
  one out, when that would creep too slowly to bring it in).  A clock
  the line puts more than a second off center is steered as soon as there is
  a line, half a day and a midnight in, since waiting could let max_drift set
  it.
- Upgrading, a WeatherLinkIP's clock.json is not carried over: some of its
  readings were stamped when the logger's answer arrived, three quarters of a
  second late.  The driver learns the console afresh and steers it two days
  after the restart (sooner, for a clock more than a second off center),
  setting nothing meanwhile but by the max_drift backstop.
  A console moved between serial or USB and ethernet is learned afresh too,
  either way.  A serial or USB console's clock.json is carried over.
- A clock set over ethernet (the backstop, weectl device --set-time, or the
  driver falling back) lands only to the whole second and reads back no
  better, so where it really put the clock is learned from the readings that
  follow it, and the drift is kept.  Until four readings have followed a set,
  the console holds the jump for a clock at center, the one that only cancels
  the drift: a set while steering centers the clock for it and writes it back
  at once (up to a minute before midnight; from weectl too, where a write that
  fails does not count toward falling back), and the evening's decision writes
  it for a set that could not.
- Each whole-second reading over ethernet waits a random fraction of a second
  first.  WeeWX's clock checks start just after a LOOP packet, which the
  console times, so undelayed they fall at much the same point of the
  console's second and drop much the same fraction every time, an offset of
  up to half a second the fit would take for where the clock is.
- A [StdTimeSynch] clock_check too long for one check to land in every day's
  decision slot is warned over ethernet too.
- weectl device --info shows a WeatherLinkIP's state as steered "from
  whole-second readings (ethernet)".
- The manual's steering figure is a real console's 13 days, drawn from the
  readings the driver kept and the jumps it wrote; a new figure shows seven
  Envoys at one site steered side by side, no reading more than 0.19
  seconds from center and none of the clocks set; and the manual's account of the
  midnight reception loss is rewritten.

## 3.2 2026-10-14
- A WeatherLinkIP is not steered.  Measured on one: the logger holds every
  answer for half a second or more whatever tcp_send_delay is set to (0.5 and
  0.05 tried: a wakeup took 0.500 s at both, a GETTIME 1.26 s with its wakeup),
  so the quarter of a second a precise clock reading needs is out of its reach.
  Its clock is kept by setting it, as before.  The manual, and the driver's own
  log line at the first clock check, say so instead of "not yet supported".
- After five LOOP batches in a row have failed, the driver closes the port and
  opens it again, and a port that will not open is tried again about once a
  minute until it does.  Until now it retried on the same port forever, which
  never recovers one that has gone dead: a WeatherLinkIP connection the logger
  has dropped (it serves one connection, and another program connecting to it
  takes it from WeeWX), or a USB adapter that has come back as a new device.
  Such a station logged errors until WeeWX was restarted.  A console that is
  not answering is still retried for as long as it stays away, the port
  reopened every five failed batches, and the driver still never hands a LOOP
  error to WeeWX.  Closing a WeatherLinkIP connection the logger has
  reset no longer leaves its socket open.
- The console's midnight line reports the gap between the packets either side
  of the console's silence, and the read's wait beside it: `LOOP gap 4.16 s
  across the console's midnight (the read waited 3.80 s of its 4.5 s
  timeout)`.  3.1 timed the read alone, which starts only when WeeWX has
  finished with the packet before, so on a busy computer it waited less than
  the console was silent, and on one it fell under the 3 seconds the line is
  logged above and went unreported.  The gap is the console's own, about four
  seconds whatever else the computer is doing, and is what the read timeout has
  to cover.
- A clock reading is stamped with the time the request reached the console
  (the send, plus its eight bytes at the port's baud rate), not the time its
  answer arrived.  That is when the console reads its clock.  Through a
  WeatherLinkIP the answer then takes about three quarters of a second to
  arrive, and stamped on arrival every reading read the console about three
  quarters of a second slow, so its clock would have been set that much off.
  On a
  serial or USB logger the answer is back a few milliseconds later, so
  nothing changes that can be seen.
- The day's clock decision moves from just after midnight to the evening.  The
  jump for the coming midnight is chosen on the first precise reading from six
  in the evening -- or from earlier, so that one clock_check falls before half
  past eleven, or before a time change window that evening -- and written a
  few hours before the console uses it instead of a day before.  The clock's
  distance from center moves only at
  midnight, so steady steering is unchanged; a correction after a restart, a
  clock found moved or a clock set lands a night sooner.  The console's jump is
  read before every reading, morning and evening, so a write not read back is
  resolved before the next reading is judged.  Nothing to configure; the saved
  clock state carries over.
- Every clock check reads the console precisely, as only the morning and
  evening readings did, and logs the clock's distance from center to the
  hundredth: `Clock is +0.19 s off center (steering, midnight jump 3.25 s)`.
  Until now the routine line was one whole-second reading, good to half a
  second, and the two lines WeeWX's startup asks for could differ by that much.
  A precise reading polls the console for half a second on average, and loses
  no LOOP packet: a tick missed while the LOOP request waits is delivered
  late (52 trials on a spare console, 2026-10-07, the request 0 to 3.3
  seconds late).  The `about` line remains for a check on which the link was
  too slow to read precisely.
- A `[StdTimeSynch]` `clock_check` too long for one check to land in every
  day's decision slot (about 23 hours, with a five-minute archive
  interval) is warned at startup, naming the limit.  Days would otherwise pass
  with no check at all: nothing learned, the jump kept.  WeeWX still starts.
- A link that fails part way through a precise reading's polls, past the
  driver's retries, leaves the reading the first poll made, a whole-second
  one, instead of failing the check.  A console that does not answer at all
  is an error, as it always was.
- The manual's steering figure makes its evening decision where a check lands
  under WeeWX's default `clock_check` of four hours.
- A jump written but not read back now logs that "the next reading finds what
  the console holds", not "the next decision reads" it: the console's jump is
  read before every reading.
- A clock that starts off center is brought in on the first night the driver
  steers.  The night's jump is the quarter-second that lands the clock nearest
  center, anywhere in the console's -8 to +8 seconds, where 3.0 and 3.1 kept
  it within a second of the jump that only cancels the drift and took a night
  for every second off.  The distance it corrects comes from a precise reading,
  good to a few hundredths of a second, of where the clock is, so the cap
  guarded against nothing.
  No `weectl device --set-time` is needed when installing or switching from
  the built-in driver.

## 3.1 2026-10-09
- No read waits less than 4.5 seconds for the console; a `timeout` under that
  is raised to it, and the log says so at startup.  A Davis console sends no
  LOOP packets from its own midnight
  until about three seconds after it, and the gap between the last packet
  before that and the first after it measures 4.1 to 4.2 seconds, so the
  four-second default gave up on about half of all nights just as the console
  started sending again: the routine `get_packet: Expected 99 chars; got 0` a
  few seconds after midnight, a restarted batch and a few seconds of LOOP
  lost.  Now the stream picks up with the console's own first packet, and the
  driver logs how long it waited for it, one `LOOP waited ... s for the
  console's first packet after its midnight` line a night.  A healthy console
  answers within 2.25 seconds, so the extra half second is paid only on a read
  that has already failed.  Nothing to configure.

## 3.0 2026-10-07
- ACTION, when upgrading: delete clock_drift_secs, day_start_jump,
  set_time_padding and time_set_goal (and clock_recenter_threshold, if you have
  it) from the [VantageNext] section of weewx.conf.  All are obsolete and
  ignored; the driver logs a warning at startup while any remains.  A fresh
  install never writes them.
- ACTION, when upgrading: if you tightened max_drift in [StdTimeSynch] to make
  the clock more accurate, set it back to WeeWX's default of 5.  It is a backstop
  only now; too small, it forces clock sets that are not needed.
- The console clock is now kept without setting it.  A Davis console keeps the
  correction it makes to its own clock just after midnight in its EEPROM
  (address 0x2E, in quarter-seconds), and uses a new value at its next
  midnight.  The driver learns how fast the console drifts and rewrites that
  value when the clock needs it, keeping the daily sawtooth centered on zero.
  Writing it costs the console no reception; every clock set costs about a
  minute.  The driver keeps what it learns in vantagenext/clock.json in the
  archive directory.  Clock steering is not yet supported on a WeatherLinkIP
  (type = ethernet).  A console the driver cannot steer -- a WeatherLinkIP, one
  with no valid jump in memory, or one whose jump cannot be written -- is kept
  by setting it instead: stepped by whole seconds when it is more than 1.2
  seconds from center, using the drift (and jump) it has learned.  A clock
  wrong by more than max_drift is set to the center in any case.
- The clock error WeeWX logs is now centered on the true error.  The console
  reports its time in whole seconds, truncated, so it used to read half a second
  slow; each reading is now corrected for that, and is good to half a second.
  The driver's own two readings a day are measured to a few milliseconds.
- weectl device --set-time now steps the clock to the center of its daily
  sawtooth rather than to the computer's time, and says what it did, which may
  be nothing: the clock is not set inside a time change window, in the last
  minute before midnight or the ten minutes after it, or when it is already
  within half a second of center.  It centers on the drift the driver has
  learned, and records its step in vantagenext/clock.json so the driver
  carries on steering instead of learning the drift again.  It writes that
  file only over one weewxd has already saved, keeping its owner and
  permissions, so a sudo weectl never leaves weewxd a file it cannot replace.
- weectl device --info shows the console's midnight jump and what the driver
  has learned about its clock.
- Fix reading and setting the console clock from 2028-01-01.  The console's year
  byte (years since 1900) was packed and unpacked as a signed byte, which holds
  no more than 127: every clock set would have raised an error WeeWX does not
  catch, and the console's year would have read as 1772.
- The installer no longer writes the clock options, nor eight rarely changed
  options, to weewx.conf: baudrate, tcp_port, tcp_send_delay, timeout,
  wait_before_retry, max_tries, command_delay and model_type (which only an
  original Vantage Pro sets; a Vue is detected).  The driver's defaults
  govern, and the manual's Configuration page lists every option; add the line
  to set one.  Fresh
  installs only -- an existing weewx.conf is never rewritten, and its lines go
  on working.
- A manual, at https://chaunceygardiner.github.io/weewx-vantagenext/ (and in
  docs/): installation and switching from the built-in driver, every option with
  its default, how the console clock is kept, daylight-saving time changes, read
  errors and recovery (including what a clock set and the console's own midnight
  cost in reception), configuring the console, every difference from the
  built-in driver, troubleshooting with every log message explained, and
  upgrading.  The README is rewritten as its front page.  New tests hold the
  manual to the code: the options and defaults it lists, the log lines it
  quotes, the numbers it cites, its figures and its links.
- weectl device --set-wind-cup and --info now use wherever the console's
  firmware keeps the wind cup type: EEPROM 0xC3 on a Vantage Pro2 with firmware
  3.00 or later, the single bit at 0x2B on older firmware and on the original
  Vantage Pro, which have no 'other' type (--set-wind-cup=3 is refused there).
  On a Vantage Vue, --info reads 0xC3.  The driver used to use 0xC3 on every
  console, a location older firmware predates.
- weectl device --info carries on when the console does not answer a query, or
  answers with part of it missing: the firmware date or version, the console's
  time, the wind cup type and the calibration offsets show as <Unavailable>,
  the reception statistics and barometer data are left out, and the rest of the
  report is printed.  A calibration table that fails the console's own
  consistency check no longer stops the report either.  weectl device
  --set-wind-cup says why it could not set the type (the console would not give
  its firmware, or did not keep the value written) rather than ending in a
  Python traceback.
- weectl device --set-wind-cup: the line it prints before asking to confirm
  now reads "Old wind cup type is ..."; it said "Old rain wind cup type is
  ...", a slip the built-in driver still has.

## 2.3 2026-08-29
- When iss_id is not set in weewx.conf, the ISS is now guessed only from
  channels the console is listening to.  An unconfigured channel's transmitter
  type reads as 0, which decodes as "iss", so a free channel below the real ISS
  could win the guess, gauging rxCheckPercent against the wrong transmitter.
  Stations that set iss_id explicitly are unaffected; the id the driver settles
  on is now logged at startup.
- The installer now writes the options it can supply defaults for as commented
  out lines showing the default, rather than as live settings.  A live value
  froze that station on the default of the day forever, since an upgrade never
  rewrites weewx.conf.  Thirteen options, iss_id among them.  Fresh installs
  only -- on an existing station, delete its iss_id line to pick up the guess.

## 2.2 2026-07-24
- Fix weectl device --set-retransmit: EEPROM 0x18 (RE_TRANSMIT_TX) takes the
  ID number to retransmit on (0=off, 1=ID1, ..., per the Davis serial protocol
  doc), but the driver wrote a bitmask, so --set-retransmit=on,3 programmed the
  console to retransmit on ID 4, and channels 5-8 wrote out-of-range values
  (only channels 1 and 2 worked, by numeric coincidence).  The retransmit
  column of weectl device --info decoded 0x18 the same wrong way and could
  show the wrong channel(s) as retransmitting.  The --set-transmitter-type
  collision check, which correctly compared ID numbers, is unchanged.
- Fix LOOP2 dewpoint, heatindex, windchill and THSW decoding to only treat the
  documented dash value (exactly 255) as missing; a legitimate reading of -1
  degree F was previously dropped.
- Fix LOOP2 windGust10 dash handling: the field dashes as 0xFFFF (like the
  LOOP2 average wind speeds), not 0xFF, so a dashed gust no longer decodes as a
  65535 mph gust.
- weectl device --set-offset now accepts negative humidity offsets: the console
  and setCalibrationHumid support -100..100, but the option rejected the entire
  negative half of the range (needed when a sensor reads high).
- weectl device --set-transmitter-type now rejects extra temperature/humidity
  IDs of 8; only extraTemp1-7/extraHumid1-7 exist, so an ID of 8 configured a
  channel whose data could never surface.
- Remove stray print statements from the console wake-up retry path (they wrote
  to stdout on every retry, duplicating the log under weewxd).
- Log "In time change transition period" once per time-change window instead of
  once per call (it previously repeated for every archive record unpacked
  inside a window).
- The connection_type keyword (used by the --print-loop-packets utility and
  documented in the driver docstring) is now honored by the port factory;
  weewx.conf's type key is unchanged.

## 2.1 2026-07-12
- Shutdown signals can no longer be swallowed by the port-close paths (serial
  and ethernet) or the retained [[dst_periods]] reference parser: the bare
  except clauses there have been narrowed to the specific exceptions those
  operations raise.  A bare except on a weewxd main-thread path catches the
  Terminate exception weewxd's SIGTERM handler raises to stop, and can block
  shutdown.

## 2.0 2026-07-12
- WeeWX 5 is now required (WeeWX 4 is no longer supported).
- DST time-change windows are now derived automatically from the operating
  system's timezone database.  The [[dst_periods]] section in weewx.conf is
  obsolete and IGNORED (a stale table would silently lose the protection one
  day, so it is not honored); delete the section -- the driver logs a warning
  at startup while it remains.  The derived window width and the console
  misread correction adapt to the timezone's actual shift (e.g. 30 minutes on
  Lord Howe Island).
- Installation instructions updated for WeeWX 5 (weectl extension install).
- Fix crash (KeyError, causing a WeeWX driver restart) when the console sends a
  dashed dayRain value in a loop packet.  The rain delta is None for that packet
  and the previous day-rain baseline is kept, so no rain is lost.
- Fix driver startup failure (KeyError) when the wind cup bits at EEPROM 0xC3
  are 0 (e.g. older firmware, where the wind cup setting lives at 0x2B).  The
  wind cup size now reports as 'unknown'.
- Fix TypeError when an archive record with a corrupt (unparseable) timestamp is
  read during a DST time-change window.
- Fix install.py to enforce the Python 3.9 requirement (was still enforcing 3.7).
- Fix Python version-check messages to say weewx-vantagenext (said weewx-loopdata).
- Fix compose_time_change_windows to skip a malformed dst_periods entry (a bad
  entry raised NameError or reused the previous entry's dates).
- weectl device --set-wind-cup now rejects an invalid code with a clear message
  instead of a KeyError traceback.
- weectl device --set-tz-code=0 now works (zone code 0 was silently ignored).
- Fix a logging error on every startup when iss_id is not configured (the None
  value, later guessed from the transmitter table, was logged with %d).
- Remove the --test-in-time-change-window and --test-dst-handling options from
  the driver; the pytest suite (tests/) covers the same ground and more.
- Rewrite the README: differences from the built-in driver stated in user
  terms (including the changed --set-wind-cup codes), a Configuration section
  for the clock-aiming options, and instructions for running the tests.
- Take upstream's more helpful "Unable to read hardware type" error message.
- README: correct stale defaults for set_time_padding (0.17), clock_drift_secs
  (-3.1) and day_start_jump (2.83).
- Add a hermetic pytest test suite (tests/); no console hardware needed.  Run
  from the repo root: python -m pytest tests

## 1.2 2025-01-15
- Add --iss-id option testing driver by printing loop packets.  --print-loop-packets [--port=PORT] [--iss-id=ISSID].

## 1.1.1 2024-08-31
- Minor changes to make diffing to upstream easier.
- Enforce Python 3.9 requirement (was enforcing Python 3.7).

## 1.1 2024-08-31
- Major effort to sync with upstream repository.

## 1.0.1 2024-08-30
- Take Tom Keffer's fix for ghost values when using Vantage Vue.

## 1.0 2024-08-24
- Incorporate upstream changes related to configuring the vantage device.

## 0.13 2023-11-05
- Assure getTime returns proper timestamp even during DST transition.

## 0.12 2022-12-22
- Remove Python 2 compatability.

## 0.11 2022-11-07
- Remove dup pkt elminination.  These packets with the same timestamp are "almost"
  identical; but just almost.  Better to keep them.  The duplicate timestamps
  do not present an issue for weewx (as evidenced by WeeWX's vantage driver
  serving duplicte timestamps for many years.

## 0.10 2022-11-05
- Adjust getTime if it's about to return a time of one hour off to weewx.engine (DST).
- Prevent duplicate packets (which often occur after an archive period because the
  loop is restarted all within the same second as the last packet delivered).
  Not a big deal, but averages will be ever so slightly off with the extra packet.

## 0.9 2022-10-16
- Don't bother checking for duplicate packets.

## 0.8 2022-10-16
- Fix bug where driver can send a duplicate loop packet after processing an archive record.
- Retry in genLoopPackets on WeeWxIOError.
- Pick up WeeWX bug fix:
  Fix problem that causes `leafWet3` and `leafWet4` to be emitted in VP2
  stations that do not have the necessary sensors.

## 0.6 2022-02-12
- If during time change period, check if archive record's time is misinterpreted
  to be an hour ahead or an hour behind.  Auto adjust to fix this.
  Fixes DST change errors.

## 0.51 2021-12-26
- Add time_set_goal for setting time (see README).

## 0.5 2021-12-25
- New calculation when setting clock.  day_start_jump
  is also used in the calculation (see README).

## 0.4 2021-12-xx
- Code cleanup.

## 0.3 2021-08-07
- Pick up WeeWX bug fix for LOOP2 windGust10.
  See: https://github.com/weewx/weewx/commit/11b795ba457cd5603803438a21d5e2055e9f3937

## 0.2 2020-12-??
- Set time padding varies by time of day with the newly introduced
  clock_drift_secs parameter.  Both set_time_padding (default 0.2s)
  clock_drift_secs (default -2.4s) determine the padding in set_time.

- The day's cumulative rain is now calculated by calling
  weewx.wxformulas.calculate_delta.

## 0.1 2020-11-15
- Initial release.
