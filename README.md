# Unofficial NJ Transit MCP

This is an unofficial MCP server for NJ Transit: trains, light rail and buses.

It lets a connected AI agent answer questions like:

- When's the next train from New York to Montclair, and is it running?
- I need to be in Princeton by 9 on Monday. What do I take from Hoboken?
- Which side of Bergenline Ave do I wait on for the bus to New York?
- Is the elevator at Morristown working?
- What's the closest station to the Prudential Center?

It's an unofficial project. The data was obtained from NJ Transit and is stored on and served
from this project's own server; NJ Transit doesn't run, license or endorse it. It may not be
real time, complete or accurate.

## Use it

Add this MCP URL as a custom connector. It needs no login:

- https://owenhealy.com/mcp/unofficial-njtransit

## What it covers

- **Trains and light rail:** timetables for any date NJ Transit has published, with changes
  planned (up to three trains, mixing trains and light rail).
- **Buses:** timetables for direct buses between any two stops, and which stop at a corner to
  wait at.
- **Alerts:** cancelled and late trains NJ Transit has announced, holiday schedules, detours,
  elevators.
- **Places:** landmarks, addresses, streets and towns, and the stops near them.
- **Live status, with a login:** delays, tracks, gates, and where trains and buses are. NJ
  Transit gives a [free developer login](https://developer.njtransit.com/registration). Without
  one, everything else still works.

## Limits

- NJ Transit only: no PATH, New York subway, SEPTA, PATCO or Amtrak trip planning.
- Bus trips with a change aren't planned, nor trips mixing bus and train.
- No live data for light rail, and no fares.

## Running it

Requires Python 3.11+:

```bash
pip install .
njtransit-mcp                                # stdio, for local MCP clients
njtransit-mcp --transport http --port 8000   # http://localhost:8000/mcp
```

For live data, put the developer login in `~/.config/njtransit-mcp/credentials.env`:

```
NJTRANSIT_USERNAME=...
NJTRANSIT_PASSWORD=...
```

or `NJTRANSIT_USERNAME_FILE` and `NJTRANSIT_PASSWORD_FILE`, each naming a file with only that in it.

See [DEVELOPMENT.md](DEVELOPMENT.md) for the tools, configuration and NJ Transit's quirks.
