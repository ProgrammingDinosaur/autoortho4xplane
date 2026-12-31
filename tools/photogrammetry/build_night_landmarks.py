"""Build global, optional facade-lighting hints from Wikidata (CC0).

This tool never contacts the query service. Use --queries for the bounded
queries to export as SPARQL JSON, one group per file. No labels or user data.
"""
import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import re
import struct
import zlib


# Opera houses, concert halls, arts centres, theatres, palaces and museums.
# Castles, cathedrals, mosques, synagogues, temples and forts.
# Skyscrapers, office buildings, tower blocks and towers.
TYPES = {
    "civic": ("Q153562", "Q1060829", "Q2190251", "Q24354", "Q16560", "Q207694", "Q33506"),
    "heritage": ("Q23413", "Q2977", "Q32815", "Q34627", "Q44539", "Q1785071"),
    "tower": ("Q11303", "Q1021645", "Q18142", "Q12518"),
    # Suspended, arch, bascule, road-rail and steel bridges. A mapped
    # position is insufficient without evidence of an elevated wet span.
    "span": ("Q12570", "Q158438", "Q5592057", "Q911663", "Q6636777", "Q12042110"),
    # Observation, lattice, clock, television and communication towers.
    "spire": ("Q1440300", "Q1440476", "Q853854", "Q11166728", "Q1068623", "Q1798641", "Q797765"),
    # Public halls, monuments, art venues, aqueducts, arches and obelisks.
    "public": ("Q543654", "Q25550691", "Q1220959", "Q3469910", "Q12516", "Q143912",
               "Q1779653", "Q170980", "Q2319498"),
    # Olympic stadiums may have no direct stadium or arena classification.
    "arena": ("Q483110", "Q1049757", "Q589481"),
    # Station halls, historic civic buildings, amphitheatres and casino hotels.
    "structures": ("Q1339195", "Q112132522", "Q7362268", "Q6043159"),
    # Catholic cathedrals, cultural centres and cantilever bridges.
    "special": ("Q56242215", "Q1329623", "Q1429218"),
    "aqueducts": ("Q474",),
}
ENTITY = re.compile(r"https?://www\.wikidata\.org/entity/(Q[1-9][0-9]{0,11})")
POINT = re.compile(r"Point\((-?[\d.]+) (-?[\d.]+)\)")


def minimum_links(group):
    # Narrow arcades need geometric confirmation. A general popularity
    # threshold omits many well-preserved regional waterworks.
    return 1 if group == "aqueducts" else 8


def query(group):
    kinds = " ".join("wd:"+kind for kind in TYPES[group])
    return f"""SELECT ?item ?type ?coord ?links WHERE {{
  VALUES ?type {{ {kinds} }}
  ?item wdt:P31 ?type ; wikibase:sitelinks ?links .
  FILTER (?links >= {minimum_links(group)})
  ?item wdt:P625 ?coord .
  FILTER NOT EXISTS {{ ?item wdt:P576 ?demolished }}
}} LIMIT 50001"""


def parse(group, rows):
    if not 0 < len(rows) <= 50_000:
        raise ValueError("Empty or truncated query result")
    for row in rows:
        kind = ENTITY.fullmatch(row["type"]["value"])
        item = ENTITY.fullmatch(row["item"]["value"])
        if not (kind and item and kind[1] in TYPES[group]):
            raise ValueError("Unexpected landmark type or item")
        point = POINT.fullmatch(row["coord"]["value"])
        if not point:  # Non-Earth coordinates carry a CRS prefix.
            continue
        lon, lat = map(float, point.groups())
        links = int(row["links"]["value"])
        if not -90 < lat < 90 or not -180 <= lon <= 180:
            continue
        if links < minimum_links(group) or lat == lon == 0:
            continue
        code = {"tower": 2, "span": 4, "spire": 5, "arena": 6}.get(group, 1)
        if kind[1] == "Q474":
            code = 9
        elif kind[1] == "Q1429218":
            code = 4
        elif kind[1] in ("Q33506", "Q207694"):
            code = 3
        elif kind[1] in ("Q1779653", "Q170980"):
            code = 7
        elif kind[1] == "Q6043159":
            code = 2
        elif kind[1] == "Q7362268":
            code = 8
        yield item[1], (round(lat*100000), round(lon*100000)), (code, min(255, links))


def pack(data):
    # Skip conflicting positions. A theatre which is also a museum gets
    # one architectural treatment. Duplicate entities do not stack.
    # Prefer specific structural evidence over a secondary tourism class.
    order = {9: 0, 4: 1, 7: 2, 5: 3, 8: 4, 6: 5, 2: 6, 1: 7, 3: 8}
    locations = defaultdict(set)
    by_item = {}
    for key, loc, (kind, links) in data:
        locations[key].add(loc)
        if kind not in order:
            raise ValueError("Invalid landmark kind")
        by_item[key] = min(by_item.get(key, (len(order),)), (order[kind], -links, kind))
    distinct = {}
    for key, coords in locations.items():
        if len(coords) == 1:
            loc, = coords
            distinct[loc] = min(distinct.get(loc, (len(order),)), by_item[key])
    body = bytearray()
    for (lat, lon), (_, links, kind) in sorted(distinct.items()):
        body.extend(struct.pack("<iiBB", lat, lon, kind, -links))
    if not body or len(body) > 2_000_000:
        raise ValueError("Unexpected landmark index size")
    return struct.pack("<4sI", b"ANP1", zlib.crc32(body))+body


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queries", action="store_true")
    parser.add_argument("--input", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.queries:
        for group in TYPES:
            print(f"# {group}.json\n{query(group)}\n")
        return
    if not args.input or not args.output:
        parser.error("--input and --output are required to build the file")
    records = []
    for group in TYPES:
        source = args.input/(group+".json")
        if source.stat().st_size > 40 << 20:
            raise ValueError("Large SPARQL result")
        rows = json.loads(source.read_bytes())["results"]["bindings"]
        records.extend(parse(group, rows))
    blob = pack(records)
    with args.output.open("xb") as stream:
        stream.write(blob)
    print(f"{(len(blob)-8)//10:,} points  {len(blob):,} bytes  {hashlib.sha256(blob).hexdigest()}")


if __name__ == "__main__":
    main()
