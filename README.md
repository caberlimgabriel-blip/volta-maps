# Volta maps

Map packs for the Volta road cycling app. The app reads [`catalog.json`](catalog.json) and downloads the
regions its rider picks from the [`maps` release](../../releases/tag/maps). Each pack holds the roads and
elevation of one region, ready for finding loops on the phone without a server.

## Add or change a region

1. Edit [`regions.json`](regions.json). `bbox` is west, south, east, north in degrees. A loop reaches up to half
   its length from the start, so leave that margin around the places people ride from. About 2° by 2° works well.
   Add `"chinaOffset": true` for regions in mainland China, where the base map of the phone is drawn shifted.
2. Commit to `main`. **Publish maps** starts by itself and the region appears in the app when it ends.

The workflow also runs on the 25th of every month, to pick up new road data. GitHub pauses schedules after 60 days
without commits; the workflow commits `catalog.json` on every run, which keeps it going.

## Build on your computer

```
python3 -m venv .venv && source .venv/bin/activate
python3 -m pip install -r tools/requirements.txt
python3 tools/extract_bike_routes.py --out bike-routes.npz
python3 tools/build_region.py --bbox=-48.0,-23.8,-46.1,-22.0 --bike-routes bike-routes.npz --out campinas.vpack
```

`bike-routes.npz` covers the whole world, so one download (about 1 GB) serves every region. The app can open a
`.vpack` made this way through Maps > Import from Files. The format is described in [docs/region-pack.md](docs/region-pack.md).

## Data and licences

- Roads and bike routes: © OpenStreetMap contributors, Overture Maps Foundation. The packs are available under the
  [Open Database License (ODbL)](https://opendatacommons.org/licenses/odbl/1-0/).
- Elevation: [Terrain Tiles on AWS](https://registry.opendata.aws/terrain-tiles/), from SRTM and
  [other sources](https://github.com/tilezen/joerd/blob/master/docs/attribution.md).
