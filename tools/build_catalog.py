#!/usr/bin/env python3
"""Build the map packs the app can download, and the catalog that lists them.

Usage:
    python3 tools/build_catalog.py --bike-routes bike-routes.npz --base-url URL --out dist [region ids...]

Writes one <id>-<version>.vpack.z per region of regions.json, and catalog.json. The .z files are raw
DEFLATE streams, which iOS decompresses without extra code. Without region ids, builds them all.
"""
import argparse
import datetime
import hashlib
import json
import os
import pathlib
import zlib

import build_region

CATALOG_FORMAT = 1  # mirrored by MapCatalog in the app's engine


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("ids", nargs="*")
    parser.add_argument("--out", required=True, type=pathlib.Path)
    parser.add_argument("--base-url", required=True, help="where the .z files will be served from")
    parser.add_argument("--bike-routes")
    parser.add_argument("--dem", default=os.path.expanduser("~/.cache/volta-dem"))
    args = parser.parse_args()

    regions = json.loads((pathlib.Path(__file__).parents[1] / "regions.json").read_text(encoding="utf-8"))
    unknown = set(args.ids) - {r["id"] for r in regions}
    if unknown:
        parser.error(f"unknown regions: {', '.join(sorted(unknown))}")
    version = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d%H%M")
    args.out.mkdir(parents=True, exist_ok=True)
    maps = []
    for region in regions:
        if args.ids and region["id"] not in args.ids:
            continue
        print(f"== {region['name']}", flush=True)
        pack = args.out / f"{region['id']}.vpack"
        build_region.build(region["bbox"], pack, None, args.dem, args.bike_routes)
        raw = pack.read_bytes()
        pack.unlink()
        compressor = zlib.compressobj(9, zlib.DEFLATED, -15)
        packed = compressor.compress(raw) + compressor.flush()
        file = f"{region['id']}-{version}.vpack.z"
        (args.out / file).write_bytes(packed)
        maps.append({**region, "version": version, "packFormat": build_region.FORMAT_VERSION,
                     "url": f"{args.base_url}/{file}",
                     "downloadBytes": len(packed), "installedBytes": len(raw),
                     "sha256": hashlib.sha256(packed).hexdigest()})
    catalog = {"format": CATALOG_FORMAT, "maps": maps}
    (args.out / "catalog.json").write_text(json.dumps(catalog, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"{len(maps)} maps, {sum(m['downloadBytes'] for m in maps) / 1e6:.0f} MB to download in total")


if __name__ == "__main__":
    main()
