# Region pack format (`.vpack`), version 1

One file per region, memory-mapped by the engine. Little-endian. Written by `tools/build_region.py`,
read by the app; change both together and bump the version.

Header, 60 bytes: magic `VOLTAPK\0`; `u32` version, nodes N, edges E, shape points P, reserved;
`f64` west, south, east, north.

Sections follow in this order. The first starts at byte 60. After each section, zero bytes pad the file to a multiple of 8.

| Section | Type | Count |
| --- | --- | --- |
| Node latitude, longitude (microdegrees) | `i32` × 2 | N |
| Adjacency offsets | `u32` | N + 1 |
| Adjacent half-edges (`edge * 2`, plus 1 when ridden b to a) | `u32` | 2E |
| Edge node a, then all edge node b | `u32` | E, E |
| Length, climb a to b, descent a to b (metres) | `f32` | E, E, E |
| First shape point of each edge | `u32` | E + 1 |
| Road class, surface, max speed (km/h, 0 = not mapped), flags (1 = open a to b, 2 = open b to a, 4 = on a signed bike route) | `u8` × 4 | E |
| Shape point offset from the previous point, latitude then longitude (microdegrees) | `i16` × 2 | P |
| Elevation, `(metres + 500) * 4` | `u16` | P |

Shapes are simplified to about 3 m and have a point at least every 60 m or so.

## Support stops (optional)

Packs made since December 2026 end with one more part, right after the padding of the last section. Older
engines ignore it, and newer ones accept packs without it, so the version stays 1.

It starts with the magic `STOP`, then `u32` number of stops S and `u32` bytes of names. Then S records of 16 bytes:
`i32` latitude and longitude (microdegrees), `u32` start of the name, `u8` kind, `u8` bytes in the name, `u16` zero.
The UTF-8 names follow.

Kinds: 1 fuel station, 2 market, 3 bakery or café, 4 restaurant, 5 water tap, 6 bike shop.
A place needs a confidence of 0.6 or more in Overture to get in.

## Sources and licences

- Roads: Overture Maps transportation theme, derived from OpenStreetMap, under the ODbL. The app must
  show "© OpenStreetMap contributors, Overture Maps Foundation", and packs shared with others stay under the ODbL.
- Signed bike routes: `route=bicycle` relations from the OpenStreetMap planet file, ODbL. Coverage depends on local mappers.
- Support stops: Overture Maps places theme (Meta, Microsoft, Foursquare and others, under CDLA Permissive 2.0 or
  Apache 2.0), and water taps from OpenStreetMap (ODbL).
- Elevation: Terrain Tiles on AWS (SRTM and other sources). Credit the sources listed in its documentation.

## Not in version 1

Lanes and the estimated traffic class are missing from this source. So "busy" means
trunk or primary road, or a limit of 80 km/h or more, which is cruder than the web app's rule.
Turn restrictions at junctions are not applied yet.
