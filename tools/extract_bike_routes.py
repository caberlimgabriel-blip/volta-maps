#!/usr/bin/env python3
"""List every OpenStreetMap way that belongs to a signed bicycle route.

Relations sit at the end of the planet file, so this downloads only that part (about 1 GB of 96)
from the public copy on AWS. The result covers the whole world and works for any region.

Usage:
    python3 tools/extract_bike_routes.py --out bike-routes.npz
    python3 tools/build_region.py ... --bike-routes bike-routes.npz
"""
import argparse
import os
import struct
import tempfile
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import osmium

PLANET = "https://osm-pds.s3.amazonaws.com/planet-latest.osm.pbf"
CHUNK = 16_000_000
RELATIONS = 4  # field number of relations in a PBF PrimitiveGroup


class Planet:
    """Range reads that fail if the file is replaced halfway through."""

    def __init__(self):
        with urllib.request.urlopen(urllib.request.Request(PLANET, method="HEAD")) as r:
            self.size, self.etag = int(r.headers["Content-Length"]), r.headers["ETag"]
            self.date = r.headers["Last-Modified"]

    def read(self, start, length):
        end = min(self.size, start + length) - 1
        request = urllib.request.Request(PLANET, headers={"Range": f"bytes={start}-{end}", "If-Match": self.etag})
        with urllib.request.urlopen(request) as r:
            return r.read()


def varint(data, i):
    value = shift = 0
    while True:
        byte = data[i]
        i += 1
        value |= (byte & 127) << shift
        shift += 7
        if byte < 128:
            return value, i


def fields(data):
    i = 0
    while i < len(data):
        key, i = varint(data, i)
        kind = key & 7
        if kind == 0:
            value, i = varint(data, i)
        elif kind == 2:
            size, i = varint(data, i)
            value = data[i:i + size]
            i += size
        else:
            size = 4 if kind == 5 else 8
            value = data[i:i + size]
            i += size
        yield key >> 3, value


def block_at(planet, offset):
    """First data block at or after offset: (start, whether it holds relations)."""
    data = planet.read(offset, 2_000_000)
    mark = data.find(b"\x0a\x07OSMData")
    if mark < 4:
        raise ValueError("no block found")
    header_size = struct.unpack(">I", data[mark - 4:mark])[0]
    size = dict(fields(data[mark:mark + header_size]))[3]
    blob = data[mark + header_size:mark + header_size + size]
    if len(blob) < size:
        blob = planet.read(offset + mark + header_size, size)
    raw = zlib.decompress(dict(fields(blob))[3])
    has_relations = any(f == RELATIONS for n, group in fields(raw) if n == 2 for f, _ in fields(group))
    return offset + mark - 4, has_relations


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    planet = Planet()

    low, high = 0, planet.size - 3_000_000
    while high - low > 3_000_000:
        middle = (low + high) // 2
        if block_at(planet, middle)[1]:
            high = middle
        else:
            low = middle
    start = block_at(planet, low)[0]
    print(f"Planet of {planet.date}: reading the last {(planet.size - start) / 1e9:.2f} GB")

    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "relations.osm.pbf")
        with open(path, "wb") as f, ThreadPoolExecutor(8) as pool:
            head = planet.read(0, 1_000_000)
            f.write(head[:head.index(b"\x0a\x07OSMData") - 4])  # the file header block
            for part in pool.map(lambda at: planet.read(at, CHUNK), range(start, planet.size, CHUNK)):
                f.write(part)
        ways, routes = set(), 0
        relations = osmium.FileProcessor(path, osmium.osm.RELATION).with_filter(osmium.filter.TagFilter(("route", "bicycle")))
        for relation in relations:
            if relation.tags.get("state") in ("proposed", "abandoned") or relation.tags.get("type") != "route":
                continue
            routes += 1
            ways.update(m.ref for m in relation.members if m.type == "w")
    np.savez_compressed(args.out, ways=np.array(sorted(ways), dtype=np.int64), planet=planet.date)
    print(f"{routes:,} bicycle routes, {len(ways):,} ways -> {args.out}")


if __name__ == "__main__":
    main()
