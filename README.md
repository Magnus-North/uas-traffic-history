# UK low-level traffic history

Nightly-built file of UK aircraft traces at or below 5,000 ft (barometric), for the last 28 days,
used by the UAS Pilot Log app to show common low-level routes (helicopters, military, light aircraft)
around a drone operating site.

- Latest file: [`uk-lowlevel.uth.gz`](https://github.com/Magnus-North/uas-traffic-history/releases/download/traffic-history-latest/uk-lowlevel.uth.gz)
  (release `traffic-history-latest`); per-day files on release `traffic-history-days`.
- Built by [`Scripts/build_traffic_history.py`](Scripts/build_traffic_history.py) from the
  [adsb.lol](https://adsb.lol) daily history archives, by the workflow in
  [`.github/workflows/traffic-history.yml`](.github/workflows/traffic-history.yml) (04:30 UTC daily).

## Licence and attribution

Data: **adsb.lol**, made available under the [Open Database License (ODbL) v1.0](https://opendatacommons.org/licenses/odbl/1-0/).
The files published here are a derived database and are likewise made available under the ODbL v1.0.
The build script is provided as-is.

ADS-B coverage is incomplete and not every aircraft transmits: this is a planning aid, not a
substitute for a lookout, NOTAMs or the UK AIP.

## File format (UTH1, little-endian, gzipped)

Header `UTH1`, generated (u32 unix seconds), track count (u32); per track: ICAO (u32), emitter
category (u8), flags (u8: bit0 military, bit1 helicopter), day (u16, days since 2020-01-01), point
count (u16), first point lat/lon (i32 × 1e5) and altitude (i16, ft / 10), then deltas
dLat/dLon (i16 × 1e5) with absolute altitude (i16, ft / 10).
