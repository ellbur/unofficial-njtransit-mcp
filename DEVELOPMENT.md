# Development

## Layout

`transit_core/` knows nothing about NJ Transit. It's what any agency's server needs:

| File | What it does |
|---|---|
| `gtfs.py` | Timetables of trains, held in memory, and trips on them with changes |
| `bus.py` | Bus timetables, converted once per download into a compact form; stops grouped into corners and terminals |
| `feeds.py` | Downloads timetables, keeps them on disk, notices new ones |
| `cache.py` | Shares live answers between callers and limits requests per minute |
| `quota.py` | Keeps an agency's daily limit on requests |
| `places.py`, `geocode.py` | Stops near a point, on a street or in an area; OpenStreetMap lookups |
| `when.py`, `names.py` | Dates, times and names as riders write them |

`njtransit_mcp/` says what NJ Transit's data means, and has the tools:

| File | What it does |
|---|---|
| `feeds.py` | Where the timetables are, and rider names for lines, stations, stops and signs |
| `alerts.py` | Advisories, and which ones matter to a trip |
| `not_running.py` | Which trips in the timetable those advisories say won't run |
| `live.py` | The two live APIs and their login |
| `holidays.py` | What each bus route runs on a holiday |
| `pdf_tables.py`, `special.py` | Holiday timetables that are only PDFs: reading them, and matching them to stops |
| `trains.py`, `buses.py`, `place_tools.py` | What the tools do |
| `server.py` | The tools' descriptions, which are what an agent reads |

A server for several agencies can call each one's `register(server, prefix)`.

## NJ Transit's data

| Source | Login | Used for |
|---|---|---|
| [rail_data.zip, bus_data.zip](https://content.njtransit.com/public/developers-resources/rail_data.zip) (GTFS) | no | timetables; the rail one includes light rail |
| Holiday Service Guide on njtransit.com | no | which schedule each bus route runs on a holiday |
| RSS advisories on njtransit.com | no | alerts, including trains cancelled today |
| RailData API (`raildata.njtransit.com`) | yes | station boards, stop times of a train, positions |
| BUSDATA API (`pcsdata.njtransit.com`, BUSDV2) | yes | bus boards with gates and crowding, positions |

There are also GTFS-realtime feeds, which need the same login and only cover trips already
running. They aren't used: the boards say more.

**What the live APIs really answer** (checked December 31, 2026; the PDFs don't say all of it):

- A bus board reaches about three hours ahead. `departuretime` is when the bus is expected, as a clock time, and
  "in 8 mins" is in `departurestatus`. `sched_dep_time` is for that stop, and nearly always matches the timetable.
- "EMPTY" in a bus board's field means that there's nothing in it. A bus with no vehicle and exactly its scheduled
  time isn't being tracked, so results call it scheduled, not on time.
- Nearly every bus is `HALF_EMPTY`, so that's given only as "not full".
- Any stop number works, Port Authority's (26229) too; `PABT` gives the same.
- Bus positions have no destination, and repeat each bus over a wide area. But `getTripStops` lists the stops of a
  position's `VehicleInternalTripNumber`, so `bus_vehicles` says where each bus is going from that, asking once per
  trip. Its "Departed" seems to follow the clock and not the bus, so it isn't used. (Guessing the trip from the
  timetable was wrong for a third of buses.)
- Secaucus's `SE` board has the upper level's trains and `TS` the lower's. A cancelled train's `STATUS` is "CANCELLED".
- Bus boards follow holiday schedules, but only for those three hours.

**Limits.** 10 rail logins a day (a token lasts 24 hours, and is kept in the data directory), and
40,000 requests a day: NJ Transit's documents give several limits, and that's the lowest. `transit_core/quota.py` counts
every request to the two APIs, logins and retries too, and stops at 40,000 in any 24 hours, 36,000 for trains; tools then give
timetables. Before that, as either fills from half to 90%, answers are shared for longer, from 30 seconds up to 5
minutes, and it takes a week to go back down after the traffic does. If a new answer can't be had at all, one up to
10 minutes old is used. Whenever live data is over a minute old, `live_data_age` in the result says so. The count is in the data directory, so it survives restarts and covers every server using that
directory, but not one on another machine: two of those with the same login could go over together. So the
deployed server is limited to 35,000 (`deploy.sh`), and one run from this folder by `.mcp.json` to 5,000.

**Terms.** Serve riders from this server and not NJ Transit's; don't imply that NJ Transit runs or
endorses this; say that data may not be real time.

## Quirks it handles

**Names are in capitals and shorthand.** "30TH ST. PHL.", "MSU", "13B BELLEVILLE BIG TREE GARAGE
VIA BROAD ST STA-Exac". `feeds.py` turns them into names riders use.

**The timetable keeps trips that advisories have taken out.** `not_running.py` reads three kinds of wording: service
suspended between two stations for stated hours, lists of trains that won't run on weekdays or weekends, and
"Bus route 76, the 5:35 PM departure from Hackensack to Newark, will not operate". Those trips are marked, with the
hours and NJ Transit's own sentence. Any other wording ("until further notice", "nightly") marks nothing, and
the alert is attached as usual.

**Numbers change with each timetable.** `stop_id`, `route_id` and `trip_id` are renumbered.
`stop_code` isn't, and it's the number on a bus stop's sign, so tools use that. A train's number
is its `block_id`.

**Many trips need a change.** So trips with a change are listed beside direct ones, unless a direct
one does about as well. The search finds the soonest arrival, prefers fewer changes when the
difference is under 10 minutes, then leaves as late as it can.

**Two Newarks, two Penn Stations.** Those names return candidates instead of a guess.

**Cancelled trains.** NJ Transit posts them as alerts ("NJCL train #7253 ... is cancelled"), so they're
known without a login. Trips are planned around them, and the cancelled train is still listed.

**"After 12:15 AM", asked in the afternoon, means tonight.** So an hour before 4 AM that has passed today is taken
as the coming night's, and `date_note` says so.

**A board's time for a bus is when it gets to the stop.** At a terminal it then waits for its scheduled time, and may
drop off the board while it does. So a bus isn't called early there, and one that's missing "may be waiting here already".

**A terminal's lanes are separate stops.** One bus can call at two of them, and is listed once, at the last.

**A zero delay isn't always news.** Boards say 0 for trains hours away that nobody has reported on, so those get "no
delay reported yet", not "on time".

**Boards drop trains.** A train that's due but not on its station's board is looked up by number, and
kept, marked `on_live_board: false`, if it hasn't left.

**Bus stops have no town.** Corners like Main St at Broad St are all over New Jersey, so each stop gets
its town from Census outlines (`towns.json`, made by `tools/make_towns.py`).

**The bus timetable has no holidays.** In the data, Christmas on a Friday is an ordinary Friday (the rail
data is right). NJ Transit's [Holiday Service Guide](https://www.njtransit.com/holiday-service-guide) has a page
for each holiday with every route's service, which `holidays.py` reads. Routes on a Sunday or Saturday schedule
get the times of a nearby ordinary one, and routes with no service are left out. NJ Transit added New Year's Eve and New Year's Day to the data itself a
few days before, and then the data is used and the guide ignored.

**Times known to be wrong are never shown.** On a holiday, a route's ordinary times are used only if NJ Transit
says that schedule applies. Otherwise the route has no times, and `times_not_known` gives the reason and a link:
the guide isn't out yet or doesn't list the route (AC1, AC3 and AC4B at Christmas 2026), or its PDF couldn't be
read. NJ Transit adds a holiday to the guide shortly before it, so until then a day it observes, like Memorial
Day, has no bus times at all. `holidays.observed` lists those days.

The guide and advisories can disagree (December 26, 2026): results follow the guide and say so.

**Some holiday timetables are only PDFs.** On New Year's Eve 2026, 78 routes had a timetable made for the day.
`pdf_tables.py` reads them, and refuses one with the wrong date or with a time it couldn't place in the table.
They list only main stops, so `special.py` matches each bus to the most similar ordinary one and estimates the
stops between (`estimated` in results). About 1% of printed times are at a stop the matched bus's route in the
data doesn't list; those are dropped. A PDF that can't be read, or with any bus that can't be matched,
leaves its route without times that day. The server reads coming holidays' PDFs when it starts, which takes half a minute, and
`--refresh-feeds` does it too. They're kept in the data directory and checked for changes after a quarter of the
time left until the day: 60 days at most, daily in the last days, every 6 hours from the day before. A changed PDF
replaces the old times. Delete `special-timetables` there to read them all again.

**The other way's stop is around the corner.** Buses one way often use the next street, so when a stop has
no bus, or few, from where the rider is, `routes_stopping_nearby` has those that stop within 600 m.

**A stop number is one sign and also a corner.** Tools give a corner's lowest number as its id. So
`bus_departures` with a number lists that sign's buses, and the corner's others apart.

**Terminals are many stops.** The lanes and gates of Newark Penn Station, the Walter Rand
Transportation Center and others are grouped (`BusFeed.HUBS`).
- **A direction isn't a destination.** "The next bus toward Newark" may come from someone getting off long before
  Newark, so `bus_departures(toward=...)` marks which buses go there and keeps the others that head that way, with
  where they end. Ones going other ways are counted in `other_ways`, not dropped silently. The rule is in `_Toward`.
- **A town as the start.** `bus_schedule` looks at every stop in the town and boards each bus at the busiest one.
  Before, "Toms River" meant one corner there, and the answer was that no buses went to New York.
- **Buses that haven't begun their trip** are in `not_on_a_trip_yet`. Listed with the others, a model said they were
  heading to where their next trip goes.
- **Partly cancelled trains.** "Will be cancelled at Newark Broad Street" means the train runs as far as there
  (`Alert.partly`). Riders getting off before it aren't told it's cancelled.
- **Times an alert changes.** A notice with dates that says trains run "23 minutes later than usual" marks that line's
  trips then with `times_differ`, and quotes it in `times_changed`. New times aren't worked out: notices have exceptions.

## Configuration

| Variable | Default | |
|---|---|---|
| `NJTRANSIT_USERNAME`, `NJTRANSIT_PASSWORD` | | developer login |
| `NJTRANSIT_USERNAME_FILE`, `NJTRANSIT_PASSWORD_FILE` | | files to read those from |
| `NJTRANSIT_CREDENTIALS` | `~/.config/njtransit-mcp/credentials.env` | a file with any of those |
| `NJTRANSIT_DATA_DIR` | `~/.cache/njtransit-mcp` | timetables, tokens and the count of requests |
| `NJTRANSIT_DAILY_REQUESTS` | 40000 | the most requests to the live APIs in 24 hours |
| `NJTRANSIT_SHARED_COUNTS` | | a folder for the count of requests, when the data directory is a mounted storage bucket |
| `NJTRANSIT_GTFS_MAX_AGE_HOURS` | 24 | how often to look for new timetables |
| `NJTRANSIT_GEOCODER_URL` | OpenStreetMap's Nominatim | another Nominatim server |
| `MCP_TRANSPORT`, `HOST`, `PORT` | `stdio`, `0.0.0.0`, 8000 | |

`njtransit-mcp --refresh-feeds` downloads new timetables and exits.

## Deployment

`deploy.sh` puts the server on Google Cloud Run, as a public endpoint that scales to zero when idle:

```bash
PROJECT=my-gcp-project ./deploy.sh
```

The first time, also set `USERNAME_FILE` and `PASSWORD_FILE` to files with the developer login. It's kept in
Secret Manager, readable only by the server's own service account, and never in the image or the service's settings.

Timetables, API tokens and request counts are in a private Cloud Storage bucket mounted at `/data`. A Cloud Run job
looks for new timetables every morning. There's at most one instance, so that all riders share answers. A bucket
can't hold a database, so each instance writes its count to a file in `/data/requests` (see `transit_core/quota.py`).

## Tests

```bash
uv run --extra dev pytest
```

They use a made-up timetable and need no network or login.
