#!/usr/bin/env python3
"""Build a Volta Engine region pack (.vpack) for a bounding box.

Roads:     Overture Maps transportation theme (derived from OpenStreetMap, ODbL)
Elevation: Terrain Tiles on AWS, skadi format (SRTM and others, about 30 m)
Stops:     Overture Maps places theme, and water taps from its base theme (OpenStreetMap)

Usage:
    python3 -m pip install -r tools/requirements.txt
    python3 tools/build_region.py --bbox -47.4,-23.2,-46.7,-22.6 --out campinas.vpack

The file format is documented in docs/region-pack.md. Bump FORMAT_VERSION here and
in RegionPack.swift together whenever the layout changes.
"""
import argparse
import gzip
import math
import os
import struct
import urllib.request

import numpy as np
import pyarrow.compute as pc
import pyarrow.dataset as ds
import pyarrow.fs as fs
import pyarrow.parquet as pq
import shapely
from scipy.ndimage import gaussian_filter
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import connected_components

FORMAT_VERSION = 1
OVERTURE_BUCKET = "overturemaps-us-west-2"
SKADI = "https://s3.amazonaws.com/elevation-tiles-prod/skadi"

# Road class codes, mirrored by RoadClass in RegionPack.swift.
CLASSES = {
    "trunk": 1, "primary": 2, "secondary": 3, "tertiary": 4, "unclassified": 5,
    "residential": 6, "living_street": 7, "service": 8, "cycleway": 9, "track": 10,
    "unknown": 11,
}
SKIPPED_SUBCLASSES = {"driveway", "parking_aisle", "alley", "sidewalk", "crosswalk"}
# Surface codes, mirrored by Surface in RegionPack.swift.
SURFACES = {None: 0, "unknown": 0, "paved": 1, "metal": 1, "paving_stones": 2}
UNPAVED = 3

FORWARD, BACKWARD, BIKE_ROUTE = 1, 2, 4

# Kinds of support stop, mirrored by SupportStop.Kind in the app's engine.
FUEL, MARKET, CAFE, FOOD, WATER, BIKE = 1, 2, 3, 4, 5, 6
# Matched against every level of a place's category, most specific level first.
STOP_KINDS = {
    "fueling_station": FUEL,
    "grocery_store": MARKET, "convenience_store": MARKET,
    "bakery": CAFE, "coffee_shop": CAFE, "cafe": CAFE,
    "cafeteria": FOOD, "fast_food_restaurant": FOOD, "sandwich_shop": FOOD, "diner": FOOD, "restaurant": FOOD,
    "bike_store": BIKE, "bike_repair_maintenance": BIKE,
}
# Overture's own estimate (0 to 1) that a place exists.
MIN_CONFIDENCE = 0.6
MAX_POINT_GAP_M = 60.0


def latest_release(s3):
    infos = s3.get_file_info(fs.FileSelector(f"{OVERTURE_BUCKET}/release"))
    return max(i.base_name for i in infos if i.type == fs.FileType.Directory)


def load_segments(bbox, cache):
    if cache and os.path.exists(cache):
        table = pq.read_table(cache)
        return table, table.schema.metadata[b"overture_release"].decode()
    x0, y0, x1, y1 = bbox
    s3 = fs.S3FileSystem(anonymous=True, region="us-west-2")
    release = latest_release(s3)
    data = ds.dataset(f"{OVERTURE_BUCKET}/release/{release}/theme=transportation/type=segment/",
                      filesystem=s3, format="parquet")
    inside = ((pc.field("bbox", "xmin") < x1) & (pc.field("bbox", "xmax") > x0)
              & (pc.field("bbox", "ymin") < y1) & (pc.field("bbox", "ymax") > y0))
    table = data.to_table(
        filter=inside & (pc.field("subtype") == "road") & pc.field("class").isin(list(CLASSES)),
        columns=["geometry", "class", "subclass", "connectors", "road_surface",
                 "speed_limits", "access_restrictions", "sources"])
    table = table.replace_schema_metadata({"overture_release": release})
    if cache:
        pq.write_table(table, cache, compression="zstd")
    return table, release


def load_stops(bbox, release):
    """Places where a rider can buy food, find water or get help: rows of (kind, lon, lat, name)."""
    x0, y0, x1, y1 = bbox
    s3 = fs.S3FileSystem(anonymous=True, region="us-west-2")

    def read(theme, extra, columns):
        data = ds.dataset(f"{OVERTURE_BUCKET}/release/{release}/{theme}/", filesystem=s3, format="parquet")
        inside = ((pc.field("bbox", "xmin") >= x0) & (pc.field("bbox", "xmin") <= x1)
                  & (pc.field("bbox", "ymin") >= y0) & (pc.field("bbox", "ymin") <= y1))
        return data.to_table(filter=inside & extra, columns=["geometry", "names", *columns]).to_pylist()

    found = []
    for place in read("theme=places/type=place", pc.field("confidence") >= MIN_CONFIDENCE,
                      ["taxonomy", "operating_status", "confidence"]):
        if "closed" in (place["operating_status"] or ""):
            continue
        levels = reversed((place["taxonomy"] or {}).get("hierarchy") or [])
        kind = next((STOP_KINDS[level] for level in levels if level in STOP_KINDS), None)
        if kind:
            found.append((kind, place["confidence"], place))
    for tap in read("theme=base/type=infrastructure", pc.field("class").isin(["drinking_water", "water_point"]), []):
        found.append((WATER, 1.0, tap))

    # Several sources list the same shop, so keep the surest one of each kind within about 50 m.
    found.sort(key=lambda f: -f[1])
    stops, taken = [], set()
    for kind, _, place in found:
        point = shapely.from_wkb(place["geometry"]).centroid
        row, column = round(point.y / 0.0005), round(point.x / 0.0005)
        name = ((place["names"] or {}).get("primary") or "").strip()
        # A forecourt is wide. Shops can stand side by side.
        reach = (-1, 0, 1) if kind in (FUEL, WATER) else (0,)
        if any((kind, row + r, column + c) in taken for r in reach for c in reach):
            continue
        taken.add((kind, row, column))
        stops.append((kind, point.x, point.y, name))
    stops.sort(key=lambda s: s[2])
    return stops


def stops_section(stops):
    """Optional last section. Engines that don't know it ignore what follows the shape heights."""
    records, names = [], b""
    for kind, lon, lat, name in stops:
        text = name.encode()[:80].decode(errors="ignore").encode()
        records.append(struct.pack("<iiIBBH", round(lat * 1e6), round(lon * 1e6), len(names), kind, len(text), 0))
        names += text
    return b"STOP" + struct.pack("<II", len(stops), len(names)) + b"".join(records) + names


class Elevation:
    """Bilinear lookup in lightly smoothed 1-arc-second tiles.

    The smoothing (about 60 m) removes sensor noise that would otherwise add up to
    climbing that no rider would feel.
    """

    def __init__(self, bbox, folder):
        os.makedirs(folder, exist_ok=True)
        x0, y0, x1, y1 = bbox
        margin = 0.02
        self.lon0, self.lat0 = math.floor(x0 - margin), math.floor(y0 - margin)
        lon1, lat1 = math.ceil(x1 + margin), math.ceil(y1 + margin)
        rows, cols = (lat1 - self.lat0) * 3600 + 1, (lon1 - self.lon0) * 3600 + 1
        grid = np.zeros((rows, cols), dtype=np.float32)
        for lat in range(self.lat0, lat1):
            for lon in range(self.lon0, lon1):
                tile = self._tile(lat, lon, folder)[::-1]  # south row first
                r, c = (lat - self.lat0) * 3600, (lon - self.lon0) * 3600
                grid[r:r + 3601, c:c + 3601] = tile
        grid[grid < -500] = 0  # voids
        self.grid = gaussian_filter(grid, 2.0)

    @staticmethod
    def _tile(lat, lon, folder):
        ns = f"{'N' if lat >= 0 else 'S'}{abs(lat):02d}"
        name = f"{ns}{'E' if lon >= 0 else 'W'}{abs(lon):03d}"
        path = os.path.join(folder, name + ".hgt")
        if not os.path.exists(path):
            with urllib.request.urlopen(f"{SKADI}/{ns}/{name}.hgt.gz") as r:
                raw = gzip.decompress(r.read())
            with open(path, "wb") as f:
                f.write(raw)
        return np.fromfile(path, dtype=">i2").reshape(3601, 3601)

    def at(self, lon, lat):
        x, y = (lon - self.lon0) * 3600, (lat - self.lat0) * 3600
        c = np.clip(x.astype(int), 0, self.grid.shape[1] - 2)
        r = np.clip(y.astype(int), 0, self.grid.shape[0] - 2)
        fx, fy, g = x - c, y - r, self.grid
        return ((g[r, c] * (1 - fx) + g[r, c + 1] * fx) * (1 - fy)
                + (g[r + 1, c] * (1 - fx) + g[r + 1, c + 1] * fx) * fy)


def rule_at(rules, position):
    """Value of the first linear-referenced rule that covers position (0..1)."""
    for rule in rules or ():
        b = rule["between"]
        if b is None or b[0] <= position <= b[1]:
            return rule
    return None


def directions(rules, position):
    """Bitmask of directions a private cyclist may ride."""
    allowed = FORWARD | BACKWARD
    # General rules first, then bicycle-specific ones override them.
    for bicycle_pass in (False, True):
        for rule in rules or ():
            b, when = rule["between"], rule["when"] or {}
            if b is not None and not b[0] <= position <= b[1]:
                continue
            modes = when.get("mode") or []
            if bicycle_pass != ("bicycle" in modes) or (modes and not {"bicycle", "vehicle"} & set(modes)):
                continue
            if when.get("vehicle") or when.get("during") or when.get("using") or when.get("recognized"):
                continue  # truck limits, time windows, customers and residents only
            mask = {"forward": FORWARD, "backward": BACKWARD}.get(when.get("heading"), FORWARD | BACKWARD)
            if rule["access_type"] == "denied":
                allowed &= ~mask
            else:
                allowed |= mask
    return allowed


def metres(lon1, lat1, lon2, lat2):
    p1, p2 = np.radians(lat1), np.radians(lat2)
    a = (np.sin((p2 - p1) / 2) ** 2
         + np.cos(p1) * np.cos(p2) * np.sin(np.radians(lon2 - lon1) / 2) ** 2)
    return 2 * 6371000 * np.arcsin(np.sqrt(a))


def split_at_connectors(table):
    """Cut segments at every connector. Returns per-edge vertex ranges and node keys."""
    geometry = shapely.from_wkb(np.array(table["geometry"].to_pylist(), dtype=object))
    xy, owner = shapely.get_coordinates(geometry, return_index=True)
    step = np.r_[0.0, metres(xy[:-1, 0], xy[:-1, 1], xy[1:, 0], xy[1:, 1])]
    step[np.r_[True, owner[1:] != owner[:-1]]] = 0
    run = np.cumsum(step)
    first = np.searchsorted(owner, np.arange(len(geometry)))
    last = np.r_[first[1:], len(owner)] - 1
    total = run[last] - run[first]
    fraction = (run - run[first][owner]) / np.maximum(total[owner], 1e-9)
    key = owner + np.clip(fraction, 0, 1) * 0.999999

    connectors = table["connectors"].combine_chunks()
    counts = np.diff(connectors.offsets.to_numpy())
    seg = np.repeat(np.arange(len(geometry)), counts)
    values = connectors.flatten()
    at = values.field("at").to_numpy(zero_copy_only=False)
    ids = values.field("connector_id").dictionary_encode().indices.to_numpy(zero_copy_only=False)
    # Nearest vertex of the same segment. Overture places connectors on vertices.
    want = seg + np.clip(at, 0, 1) * 0.999999
    hi = np.clip(np.searchsorted(key, want), first[seg], last[seg])
    lo = np.maximum(hi - 1, first[seg])
    vertex = np.where(np.abs(key[lo] - want) <= np.abs(key[hi] - want), lo, hi)
    order = np.lexsort((vertex, seg))
    seg, vertex, ids = seg[order], vertex[order], ids[order]
    pair = (seg[1:] == seg[:-1]) & (vertex[1:] > vertex[:-1])
    start, end = np.flatnonzero(pair), np.flatnonzero(pair) + 1
    middle = (fraction[vertex[start]] + fraction[vertex[end]]) / 2
    return xy, seg[start], vertex[start], vertex[end], ids[start], ids[end], middle


def edge_attributes(table, seg, middle):
    classes, subclasses = table["class"].to_pylist(), table["subclass"].to_pylist()
    surfaces, limits = table["road_surface"].to_pylist(), table["speed_limits"].to_pylist()
    access = table["access_restrictions"].to_pylist()
    n = len(seg)
    road, surface, speed, direction = (np.zeros(n, dtype=np.uint8) for _ in range(4))
    for i, (s, m) in enumerate(zip(seg.tolist(), middle.tolist())):
        if classes[s] not in CLASSES or subclasses[s] in SKIPPED_SUBCLASSES:
            continue
        direction[i] = directions(access[s], m)
        road[i] = CLASSES[classes[s]]
        rule = rule_at(surfaces[s], m)
        surface[i] = SURFACES.get(rule["value"] if rule else None, UNPAVED)
        fastest = 0
        for rule in limits[s] or ():
            b, top = rule["between"], rule["max_speed"]
            if top and (b is None or b[0] <= m <= b[1]):
                fastest = max(fastest, top["value"] * (1.609 if top["unit"] == "mph" else 1))
        speed[i] = min(255, round(fastest))
    return road, surface, speed, direction


def on_bike_route(table, seg, middle, path):
    """Whether each edge comes from an OSM way that belongs to a signed bicycle route."""
    if not path:
        print("No --bike-routes file: the pack will not know about signed bike routes")
        return np.zeros(len(seg), dtype=bool)
    if "sources" not in table.column_names:
        raise SystemExit("The --cache file was made by an older version. Delete it and run again.")
    sources = table["sources"].to_pylist()
    way = np.zeros(len(seg), dtype=np.int64)
    for i, (s, m) in enumerate(zip(seg.tolist(), middle.tolist())):
        for source in sources[s] or ():
            b, record = source["between"], source["record_id"] or ""
            # "w123@4" is version 4 of way 123. Entries with a property describe a single attribute.
            if record.startswith("w") and not source["property"] and (b is None or b[0] <= m <= b[1]):
                way[i] = int(record[1:].split("@")[0])
                break
    return np.isin(way, np.load(path)["ways"])


def build(bbox, out, cache, dem_folder, bike_routes):
    table, release = load_segments(bbox, cache)
    print(f"{table.num_rows:,} road segments from Overture {release}")
    stops = load_stops(bbox, release)
    print(f"{len(stops):,} support stops")
    xy, seg, v0, v1, a, b, middle = split_at_connectors(table)
    road, surface, speed, direction = edge_attributes(table, seg, middle)
    signed = on_bike_route(table, seg, middle, bike_routes)

    x0, y0, x1, y1 = bbox
    inside = ((xy[v0, 0] >= x0) & (xy[v0, 0] <= x1) & (xy[v0, 1] >= y0) & (xy[v0, 1] <= y1)
              & (xy[v1, 0] >= x0) & (xy[v1, 0] <= x1) & (xy[v1, 1] >= y0) & (xy[v1, 1] <= y1))
    keep = (road > 0) & (direction > 0) & inside
    # Drop islands: only the largest connected network can hold loops.
    size = int(max(a.max(), b.max())) + 1
    _, label = connected_components(
        coo_matrix((np.ones(keep.sum()), (a[keep], b[keep])), shape=(size, size)), directed=False)
    keep &= label[a] == np.bincount(label[a[keep]]).argmax()
    direction |= np.where(signed, BIKE_ROUTE, 0).astype(np.uint8)
    v0, v1, a, b, road, surface, speed, direction, signed = (
        x[keep] for x in (v0, v1, a, b, road, surface, speed, direction, signed))

    # Geometry: simplify to about 3 m, then add points so elevation is sampled every 60 m.
    counts = v1 - v0 + 1
    index = np.repeat(np.arange(len(v0)), counts)
    vertex = np.repeat(v0 - np.r_[0, np.cumsum(counts)[:-1]], counts) + np.arange(counts.sum())
    lines = shapely.simplify(shapely.linestrings(xy[vertex], indices=index), 0.00003)
    lines = shapely.segmentize(lines, MAX_POINT_GAP_M / 111320)
    points, owner = shapely.get_coordinates(lines, return_index=True)
    elevation = Elevation(bbox, dem_folder).at(points[:, 0], points[:, 1])

    first = np.searchsorted(owner, np.arange(len(lines)))
    last = np.r_[first[1:], len(owner)] - 1
    same = owner[1:] == owner[:-1]
    step = metres(points[:-1, 0], points[:-1, 1], points[1:, 0], points[1:, 1])
    rise = np.diff(elevation)
    total = lambda v: np.bincount(owner[1:][same], v[same], minlength=len(lines)).astype(np.float32)
    length, up, down = total(step), total(np.maximum(rise, 0)), total(np.maximum(-rise, 0))

    used, compact = np.unique(np.r_[a, b], return_inverse=True)
    a, b = compact[:len(a)], compact[len(a):]
    micro = np.round(points * 1e6).astype(np.int64)
    # Snap both ends of every edge to the shared node position, so shapes join exactly.
    node = np.zeros((len(used), 2), dtype=np.int64)
    node[a], node[b] = micro[first], micro[last]
    micro[first], micro[last] = node[a], node[b]
    delta = np.zeros_like(micro)
    delta[1:] = np.diff(micro, axis=0)
    delta[first] = 0
    assert np.abs(delta).max() < 32768
    height = np.clip(np.round((elevation + 500) * 4), 0, 65535).astype(np.uint16)

    # Adjacency (CSR). A half-edge is edge * 2 for a->b and edge * 2 + 1 for b->a.
    ends = np.r_[a, b]
    half = np.r_[np.arange(len(a)) * 2, np.arange(len(a)) * 2 + 1].astype(np.uint32)
    order = np.argsort(ends, kind="stable")
    offsets = np.r_[0, np.cumsum(np.bincount(ends, minlength=len(used)))].astype(np.uint32)

    sections = [
        node[:, ::-1].astype("<i4"),                      # node lat, lon (microdegrees)
        offsets.astype("<u4"), half[order].astype("<u4"),  # adjacency
        a.astype("<u4"), b.astype("<u4"),
        length.astype("<f4"), up.astype("<f4"), down.astype("<f4"),
        np.r_[first, len(owner)].astype("<u4"),
        np.c_[road, surface, speed, direction].astype("u1"),
        delta[:, ::-1].astype("<i2"), height.astype("<u2"),
    ]
    with open(out, "wb") as f:
        f.write(b"VOLTAPK\0")
        f.write(struct.pack("<IIIII", FORMAT_VERSION, len(used), len(a), len(owner), 0))
        f.write(struct.pack("<4d", *bbox))
        for s in sections:
            f.write(s.tobytes())
            f.write(b"\0" * (-f.tell() % 8))
        f.write(stops_section(stops))
    print(f"{len(used):,} nodes, {len(a):,} edges, {len(owner):,} shape points, "
          f"{length.sum() / 1000:,.0f} km ({length[signed].sum() / 1000:,.0f} km on bike routes), {os.path.getsize(out) / 1e6:.1f} MB -> {out}")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--bbox", required=True, help="west,south,east,north in degrees")
    p.add_argument("--out", required=True)
    p.add_argument("--cache", help="Parquet file to keep the downloaded roads in")
    p.add_argument("--dem", default=os.path.expanduser("~/.cache/volta-dem"), help="folder for elevation tiles")
    p.add_argument("--bike-routes", help="file from extract_bike_routes.py")
    args = p.parse_args()
    build([float(v) for v in args.bbox.split(",")], args.out, args.cache, args.dem, args.bike_routes)
