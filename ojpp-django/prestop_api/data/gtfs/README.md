# Hand-kept city bus timetables

Each folder is one OTP feed (`Sevnica` → ids `Sevnica:…`), as plain GTFS text files. `supplement.py`
reads them instead of OTP's copy of that feed for lines, trips and stop boards; `city_journeys.py`
adds their runs to OTP's journeys. Keep the stop, route and trip ids of OTP's feed where they exist, so stops and saved lines
keep working; new stops get new ids.

## Sevnica

- Source: Občina Sevnica, "Vozni red mestnega busa Sevnica–Boštanj–Sevnica",
  <https://www.obcina-sevnica.si/sl/za-obcane/vozni-redi/mestni-bus-sevnica%E2%80%93bostanj-sevnica/>
  (read 2026-10-12: "Vozni red velja od 1. 9. 2026", Monday to Friday except public holidays, free).
- OTP's copy (AddTransit, `gtfs.derp.si/sevnica_manual.zip`) ended 2026-06-24, and its runs at 10:00
  and 11:00 still went round Boštanj by INPOS first; since September they go by the Tuš roundabout.
- The page gives no end date. The previous timetable ran with the school year, so this one ends
  2027-06-24: check the page again in June (and on each school year) and extend `calendar.txt`.
- Route 2 is the cemetery run, on the first Friday of each month (dates in `calendar_dates.txt`).
- Stops and shape 1–17 come from the AddTransit file. Approximate points (no public coordinates):
  18 Vila Planinska (on Planinska cesta), 20 Pokopališče (the cemetery). 19 Tuš rondo is the OSM bus
  stop by the roundabout (node 11181960230). Trips without a shape are routed on the roads (roads.py).

## Jesenice

Written by `manage.py city_timetables` (prestop_api/citytt), not by hand: run `yarn city-timetables` on a PC in
Slovenia (arriva.si refuses other countries, the server included), check the summary and commit the folder.
`--check` builds and compares without writing. `status.json` records the source files and the last result;
/health shows `city-timetables:Jesenice` as stale after a failed build or 14 days before the end date.

- Source: Arriva, "Mestni avtobusni prevozi Jesenice", one PDF per line (1A, 1B, 2A, 2B) on
  <https://arriva.si/avtobusni-prevozi/mestni-avtobusni-prevozi/mestni-avtobusni-prevozi-jesenice/vozni-redi-in-cenik-jesenice/>
  (read 2026-10-23; the PDFs print no validity, uploaded 2025-06).
- Days, from the page's sentence (the build fails when it changes): Monday to Saturday, no Sundays or public
  holidays except 31 October and 1 November. Valid until 2027-06-24, the end of the municipality's contract for
  the lines (EU tender notice): check the page again before then and extend `CITIES` in citytt/__init__.py.
- Stops: the IJPP pole of the same name and direction (stop id = the IJPP stop's number, same position, so the two
  are one marker), else the OpenStreetMap pole (`osm<node>`): Straža, Tomšičeva trgovina, Tomšičeva I and II,
  OŠ Prežihov Voranc, Blejska Dobrava pokopališče. Which pole a direction uses follows OTP's patterns and OSM's
  bus route relations (citytt/poles.py). Shapes are routed with Valhalla.

## MARPROM (Maribor)

Written by `manage.py city_timetables --city MARPROM` (prestop_api/citytt/marprom.py), not by hand; `yarn city-timetables`
rebuilds it (about 60 requests, one a second, and some minutes to read the PDFs). `--check` compares without writing;
/health shows `city-timetables:MARPROM`.

- Why: Marprom's published feed (<https://vozniredi.marprom.si/GTFS/gtfs.zip>) ends its weekday service 8726 on
  2026-08-31 and nothing replaces it, so every stop was empty Monday to Friday from 1 September. Each line's page
  (`marprom.si/koda-linije_nova/<line>_nova/`) links next timetables as `PVR<line>-20260901_plus.pdf` / `_minus.pdf`, one
  page per stop (the site's own `_plus_007.pdf` per stop are skipped). Ids stay the published feed's (stop `192`, route, shapes).
- Weekday trips are rebuilt from the pages (`pdf-weekday`, Monday to Friday; `pdf-holiday` on the ŠP school-holiday ranges
  the PDFs print). A page lists one stop's departures, so a trip is chained from the stops it passes: each departure is
  matched to the one at the next stop that the published run time expects (within 2 min, in order); a departure nothing
  continues ends its trip, one nothing led up to starts a new one. No departure is made up, and a stop whose weekday table
  is empty is passed by. Nothing departs from a trip's last stop, so the PDFs have no page for it: it comes from the published
  trips (the stop they end at after this one, `timepoint=0`, published run time). A direction whose last stop that cannot find
  is listed in `status.json` as `noLastStop`; a trip ending mid-way where no published trip ends stays at its last departure.
  Trip ids are `<line>-<plus|minus>-<wd|sp>-<first stop_code>-<HHMM>`, `-2` for a true duplicate (twin buses).
- Saturday and Sunday keep the published trips (8727, 8728); the summer tables 8726 and 8729 are dropped. They run on to
  the PDFs' end (2027-08-31) only when the PDFs' Saturday and Sunday departures equal the published ones (99.5 %, both
  ways); otherwise they end where the published feed does and /health says stale 14 days before. `status.json` lists
  how far each line agrees.
- Marks on the pages: `<>` is an empty template field (never drawn); `*` after a minute is a line variant, the legend at
  the foot of the page names it ("Vozi do Lesarske šole."): such trips pass a stop the others skip.
- Each file is checked as supplement.py reads it; an unreadable file, a stop code the published feed lacks, or a line
  without weekday trips fails the build and leaves this folder as it was.

## MOKranj (Kranj, line 15 on Sundays and holidays)

Not a feed of its own: `fills.txt` makes its runs join the operator's file (Ridango, `PRESTOP_KRANJ_GTFS_URL`) on each day that
file runs none of line 15 (`supplement.fill`); should Ridango publish Sunday runs again, theirs win day by day.

- Why: Ridango's file has weekday and Saturday services only (no `calendar_dates.txt`), while Arriva's line 15 PDF
  (`Linija-15-KOLODVOR-PLANINA-PRIMSKOVO-DOLNOV-KRANJ-KOLODVOR.pdf` on arriva.si's Kranj timetable page, no validity printed) runs
  10 runs "NEP" (Sundays and holidays), 08:52 … 17:22, so Kranj's Sundays were empty.
- The runs are OTP's copy of them (derp-si's older merge of Ridango's file, service `3`, trip ids `AMYxu0GhpG_155450` …, kept so a live bus naming
  one finds its run; not yet seen live on a Sunday), checked against the PDF minute by minute (2026-11-05); stops and line 15 as Ridango's,
  the drawing OTP's pattern `MOKranj:4153:0:02`.
- Days: Sundays and the public holidays from 8 Nov 2026 to 30 Jun 2027 (`calendar_dates.txt`). Check the PDF again by then.

## MOKrsko (Krško, line Sremič)

A correction of OTP's Krško feed (`replaces.txt`: line `4`, mode `add`): only the Sremič line's runs are read here.

- Why: Nomago's poster (`vozni-red-krsko-sremic-krsko-03112025.pdf` on nomago.si's Krško timetable page, valid from 3 Nov
  2025, no end printed) runs a loop from the bus station at 08:45 and 12:00 "ob torkih in petkih v času šolskega pouka",
  while OTP's copy of the line (`MOKrsko:4`) ended on 23 Jun 2026, so Sremič's stops had no bus this school year.
- The runs are OTP's (trip ids `4_0845`, `4_1200`, stops, times and the drawing of pattern `MOKrsko:4:0:01`), checked
  against the poster minute by minute (2026-11-05).
- Days (`SOL`): Tuesdays and Fridays, 1 Sep 2026 – 24 Jun 2027, without the school holidays of the Posavska region
  (gov.si, "Podrobnejša navodila o šolskem koledarju za OŠ 2026/2027", 5 Feb 2026: autumn 26–30 Oct, New Year
  25 Dec – 2 Jan, winter **15–19 Feb** (first group), May Day 27 Apr – 2 May). Check the poster again for 2027/28.

## LPP (Ljubljana, the Saturdays of the BRT test line)

A correction of OTP's LPP feed (`replaces.txt`: the BRT route, mode `replace`), written by `manage.py city_timetables --city LPP`
(prestop_api/citytt/lpp_brt.py). The feed carries the line on working days with live positions; only Saturdays are read here.

- Source: lpp.si's timetable search, one PDF per stop and direction (`tmp/files/…/BRT_Z_<code>.pdf`, `BRT_B_<code>.pdf`),
  linked from the stop's page (scraping allowed by Julian, 2026-12-04). Valid from 2026-12-02, no end printed ("only during
  the test period").
- Stops, ids, names and drawing are the feed's, matched by LPP's stop codes: no OSM and no Valhalla.
- `end` is 24 Dec 2026, where the feed's BRT calendar ends: /health says stale from 10 Dec. Check LPP's page then and
  move `start`/`end` in `CITIES`. A new validity date, a Sunday run or a vanished file fails the build.
- Should OTP's feed gain Saturday runs, ours still stand in for them (no run twice): remove the folder and the city then.

## ArrivaKoperTrst (the Koper - Trst / Trieste bus, KG2 F3)

Kept by hand, written once by a throw-away script from the table below. Julian's yes for this source: 2026-12-04.

- Source: Arriva, "International transfers",
  <https://arriva.si/en/passenger-transport/international-transfers/> (read 2026-12-04, "Timetable is valid from 19. 5. 2025 on";
  the page prints no end). 12 trips Koper - Trieste and 12 back, one run time per stop. Neither the national feed nor OTP
  has this line (checked on the gateway: no pattern with Trieste, none of the lines through Škofije goes there).
- Days, from the page's codes: `A22D*B6` = Monday to Friday (working days in the region of Friuli Venezia Giulia, except
  Saturdays), `A22SO6` = Saturday, `A22DB` = working days. We read that as Monday to Saturday (the 14:00 out is the only
  such trip): Saturday then has five runs out and five back, each back run leaving Trieste after a run out has arrived
  (06:39 - 06:45, 08:09 - 09:00, 11:09 - 13:00, 14:39 - 15:30, 18:09 - 18:30); without it there would be four out and five back. That reading is ours, not the page's.
  No Sunday. **No run on an Italian public holiday and Easter Monday** (Julian): 8, 25 and 26 Dec 2026, 1 and 6 Jan,
  29 Mar (Easter Monday), 25 Apr, 1 May and 2 Jun 2027 are in `calendar_dates.txt`. The page gives no end, so the calendar
  ends 2027-06-30: check the page again then (and when Arriva posts a news item about the line).
- Back (Trieste - Koper) riders may only get off, and only in Slovenia (the page's own note): every stop after Trieste
  has `pickup_type=1`. Rabuiese MP is not on the way back.
- Stops: the Slovenian ones are IJPP's poles, each direction on its own side, so they are one marker with the national
  feed's stop (Koper `1121103`, Bertoki ZAD `1123279`/`1123278`, Ankaran K `1123098`/`1123099`, Škofije
  `1129974`/`1129973`). The three by the border and Trieste have no IJPP stop and come from OpenStreetMap: Autostazione
  di Trieste = node 36146012 (`osm36146012`, the bus station), Škofije MP = node 10773302246 (the crossing), Škofije meja
  = way 36418545 and Rabuiese MP = way 36418409 (approximate: the table gives three stops a minute apart there, OSM no
  separate points). The two in Italy carry "(I)": the app takes them for stops abroad, statistics skip them.
- No shapes: the roads are routed between the stops (`roads.py`).
- Planner: the gateway does not know Trieste, so a journey to or from it is planned to (from) Koper's station on every
  page, first or later, and each connection is joined to the bus there (`city_journeys.hub_only` / `hub_query` /
  `add(hub=...)`): OTP's own cursors page it, a day with no bus is an empty answer with cursors on to the next day.
- Fare: `data/tariffs.json` `transit.lines`, from Arriva's own price list for the line (PDF linked there, valid from 1. 6. 2023,
  read 2026-12-27): single tickets by boarding stop, to Trieste only. The way back has no published fare: "price unknown".
  A new stop before Trieste needs its fare there too.

## IJPP (whole trains the national feed lacks)

Written by `scripts/build-trains-hzpp.py`, not by hand: R 7350 (Varaždin 10:16 – Lendava 11:22) and R 7351 (Lendava 11:32 –
Varaždin 12:18), Monday to Friday except Croatian holidays. A correction (`replaces.txt`, `add`): its stops keep the national
feed's ids (Varaždin, which the feed lacks, gets `INTL-78-VARAZDIN`), its runs are trains (drawn on the map and found by
number like the feed's), and a train the feed starts listing itself is dropped from here (`supplement.feed_lists`).

- Source: HŽ Putnički prijevoz, <https://www.hzpp.hr/GTFS_files.zip> (no licence stated: only the times and days of these
  trains are taken) for the Croatian stations and the days, and
  <https://www.hzpp.hr/hr/medunarodni-2/pogranicni-vlakovi> (updated 18 Dec 2026) for the times at Lendava; both read
  31 Dec 2026. The calendar ends 10 Dec 2027: run the script again for the next timetable.

## Boats and cables (KG5: Zlatoperka, GradVzpenjaca, PohorskaVzpenjaca)

Lines that are neither bus nor train. `route_type` says what they are (`supplement.VEHICLE_TYPES`: 4 boat, 6 cable car,
7 funicular) and reaches the app as `vehicle`. Their shapes are ours and are never matched to roads or rails; no live
position or delay is expected of them, their stops never merge with a bus stop or a railway station, and they are not
stitched into journeys the way city buses are. Times and hours are typed from the operator's page; no date is made up.
The car train is not here: the national feed has it as its `AVT` trains (`mapping.vehicle_of` names them).

Columns and files GTFS lacks: `approximate` in `stops.txt` (the exact berth is not confirmed), `season.txt`
(route_id, start_date, end_date) for a line that does not run all year, `stop_headsign` for where a boat goes from
each call. `frequencies.txt` marks a line run on demand: its trips are opening hours, shown as such, never departures
(headway 0: non-stop; the column `only_if=ski_closed`: only if the ski slopes are closed).
`former_name` in `stops.txt` is what a station was called before: the search still finds it by that. `regular.txt`
(route_id, start_date, end_date, remind_after) marks days that only have the line's regular hours, because their
calendar is not published: the app says so, and /health `city-timetables:<feed>` turns stale after `remind_after`.

The two lifts' short names are `GRAD` and `POH`, their stations "Spodnja postaja" and "Zgornja postaja" (the app
says which lift under the name, by the stop's id, and says them in English itself: `src/lib/lift-stations.ts`).

### Zlatoperka (coast boat)

- Source, read 2026-12-30: <https://visitkoper.si/z-ladjo-zlatoperka-po-slovenski-obali/>, visitizola.com, and the
  timetable pictures of <https://obalaplus.si/od-6-julija-znova-vozi-ladja-zlatoperka-preverite-vozni-red/> (3. 7. 2026).
- Season 2026 only: 6 July to 27 August, Monday to Thursday and Sunday (Ankaran on Sundays only). Bad weather cancels.
  **2027 is not published: nothing runs until a timetable for it is read and typed in** (`calendar.txt`, `season.txt`).
- Piers: Piran (by the red lighthouse) and Izola (before Hotel Marina) are OpenStreetMap's ferry terminals. Koper (at
  Ukmarjev trg) and Ankaran Valdoltra are where the operator names them, not confirmed berths.
- Way: Izola – Piran is OpenStreetMap way 1510401428. The legs to Koper and Ankaran are drawn by hand over water and
  checked against OpenStreetMap's coastline and piers: no segment crosses land.

### GradVzpenjaca (Ljubljana Castle funicular)

- Source, read 2026-12-31: <https://www.ljubljanskigrad.si/sl/nacrtovanje-obiska/odpiralni-casi/>, column "Vzpenjača":
  9.00–19.00 January to April and October to December, 9.00–22.00 May to September; 31. 12. to 17.00, 1. 1. from 10.00.
  (The table below it, 9.00–18.00 and 9.00–20.00, is the café's.) A ride takes 60 s, a full cycle 240 s:
  <https://www.ljubljanskigrad.si/en/plan-your-visit/funicular-railway-en-us/>.
- It stops for maintenance in early spring; the dates of 2027 are not published and are not in the file.
- Valid to 2027-12-31: read the page again before then. Way: OpenStreetMap ways 144464067 and 711268842; the lower station (Krekov trg, the northern end)
  and the upper one (at the castle) as OSM names them (ways 187058682 and 270479187). `direction_id` 0 goes up in this
  and the cable car's folder: the journey search takes a lift's base and top from it (lift_journeys.py).

### PohorskaVzpenjaca (Pohorje cable car, Marprom)

- Source, read 2027-01-01: the operator's "Koledar obratovanja 2027" (visitpohorje.si, "KKŽ Pohorska vzpenjača
  1. 1.–31. 12. 2027"; Julian gave the file). Fares and the rest: <https://www.visitpohorje.si/en/cable-car/operating-cable-car/>.
- `days.txt` is that calendar typed day by day, one letter a day: `.` grey (every full hour only), `x` closed (special
  inspection), `S` light blue (non-stop for the ski resort), `N` dark blue (that and night skiing 17:45–21:00), `P` and
  `Q` the same with March's orange bar (non-stop for the Bike Park 10:00–17:00 only if the ski slopes are closed), and
  `a`–`e` orange and light orange (Bike Park: 10–18, 10–19, 11–19, 10–17, 10–16). **Change `days.txt`, then run
  `py -3.12 scripts/build-pohorje.py`**, which writes trips, stop times, frequencies and calendar dates; never by hand.
  The rules of the calendar (which days, the Mondays) are written a second time in `tests/test_other_lines.py`, which
  checks every day of 2027 against what the server reads.
- Rides on the full hour 7:00–21:00 are departures. Non-stop hours are `frequencies.txt` windows with headway 0 (no
  interval is published), and the full hours inside them are left out. `only_if=ski_closed` (March) is said, never
  planned with. Mondays, the weekly inspection: no 8:00, in the ski season (January–March, December) no 18:00 instead,
  and a Monday with night skiing keeps both.
- The night into 2027 is the service day of 31 December 2026: uphill on the full hour up to midnight, non-stop downhill
  only 0:00–1:00, round trips at 1:00 and 2:00. 31 December 2027 runs non-stop to midnight; what follows is 2028's.
- **The 2028 calendar:** /health turns the line stale two weeks before the last day; type it into `days.txt` (and change
  the year's special nights in the script and the test).
- Conditions permitting, and the Bike Park only if it is open; no ride in strong wind, storms or with a fault (the app
  says so). Cabins are drawn on the map for the full-hour rides only: non-stop hours have no times to place one by.
- The ride takes 7 minutes and the way are OpenStreetMap way 45955187 (`aerialway:duration`).

### IJPP: EN 1276, 1277 and IC 371 (ÖBB), beside HŽPP's trains

- Source, read 2026-12-31: ÖBB "Soll-Fahrplan GTFS" 2027 (<https://data.oebb.at>, CC BY 4.0; file of 17. 12. 2026, its
  `feed_info.txt` names Mobilitätsverbünde Österreich as publisher). Its download asks to accept terms: Julian fetched
  it. `scripts/build-trains-oebb.py <zip> <date>`; both IJPP scripts keep each other's rows.
- The night trains Rijeka - Ljubljana - Maribor - Graz - Wien - Warszawa and back, summer 2027 only (EN 1276 from
  27. 6. to 5. 9., EN 1277 from 25. 6. to 3. 9., not every day), and IC 371 Graz - Maribor - Ljubljana from 3. 10. 2027
  (until then the feed has it as IC 350).
- **On 31. 12. 2026 the national feed lists none of the three, but on 29.–30. 12. it had their Slovenian parts** (371
  Maribor - Ljubljana with 7 stops, 1276 and 1277 with 5; `tests/fixtures/train_routes.json`, the research of 30. 12.).
  Should it list a number again, the added train yields to the feed as R 7350 would (no train twice), and its part abroad
  is gone again: ÖBB's calls would then have to join the feed's train (`onward.py`), as HŽPP's do.
- The file lists no calls between the big stations in Slovenia and Croatia, so none are shown here.
- Šentilj and the border point are left out: nobody boards or leaves there.
- **IC 370 is left out:** from 3. 10. 2027 the file starts it for passengers at Spielfeld-Straß (07:53) and gives no
  departure from Maribor (until then IC 351, 07:25, is in the feed). The feed of 29. 12. had 370 Ljubljana - Maribor;
  today's has no 370.
- Wien Westbahnhof is a dead end and there is no track in `rail_abroad.json` beyond Wien: the map draws the legs
  Westbahnhof - Meidling and Hbf - Bohumín - Katowice - Warszawa straight. Wiener Neustadt - Westbahnhof goes the way a
  train could without reversing, round through the Lainz tunnel.
- The other trains over Šentilj of the file are in the national feed (compared on 12 dates, 31. 12. 2026).
