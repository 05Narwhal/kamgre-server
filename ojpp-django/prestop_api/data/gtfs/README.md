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
