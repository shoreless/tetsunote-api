"""Lines as riders know them: each commuter service in data/services.csv becomes a line.

    uv run build/service_lines.py

network.py builds the legal network (路線, as N02 files it) and keeps it in v0/legal/, with the
services as sections along legal lines. This step turns it into the network v0/ serves, which is the
one people ride: 埼京線 is one line from 大崎 to 川越 with its own 渋谷, not pieces of 山手線, 赤羽線,
東北線 and 川越線. Run on its own, it reads v0/legal/operators/ and rebuilds the services from data/.

- Each commuter service becomes a line of its operator, with an id from the service's
  (svc.jr-east.saikyo is jr-east.saikyo), its stops as stations and the track between them as
  segments. `legal_lines` lists the legal lines it runs over.
- A legal line those services run over gives up that track. What is left is kept, under its own id,
  where it has stations no service stops at (中央線 beyond 高尾); leftover track whose stations are
  all a service's stops (the 品川–新橋 express track) is dropped.
- Station ids: a legal station whose line no longer reaches it is reused for a service's station
  there, so rides and references keep working; the service that took its legal line's id goes first,
  then data/services.csv order. Other stations get the legal code plus @ and the line id, as
  borrowed stations do.
- Station numbers move to the line they number: 渋谷's JA10 is on 埼京線's 渋谷.
- data/through.csv's `service_a` and `service_b` say which service's line each side is; a row that
  ends up joining a line to itself is dropped.
- Trains: data/line_series.csv rows that name the service.
- Places, mascots and lore follow their stations and lines.
- Train types (種別) from data/train_types.csv go on the lines as served (train_types.py).

Other services (shinkansen, limited expresses) stay services, along the legal lines they run over.
"""

import copy
import csv
import hashlib
import json
import sys
import urllib.error
from collections import Counter, defaultdict
from pathlib import Path

import networkx as nx

import borrow
import facts
import series as rolling_stock
import services
import train_types
import wikipedia

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "v0"
LEGAL = OUT / "legal"
DOCS = ("series_wikipedia.json", "lines_wikipedia.json", "places.json", "places_wikipedia.json",
        "services.json", "mascots.json", "lore.json")


def line_id(service_id):
    return service_id.removeprefix("svc.")


def is_station(node):
    return "#" not in node


def swap(legal_shards, legal_services, trains, report):
    """Return (shards, services doc, references): the network with commuter services as lines."""
    shards = copy.deepcopy(legal_shards)
    lines = {l["id"]: (op, l) for op, sh in shards.items() for l in sh["lines"]}
    stations = {s["id"]: s for sh in shards.values() for s in sh["stations"].values()}
    segments = {seg["id"]: seg for _, l in lines.values() for seg in l["segments"]}
    junctions = {j["id"]: j["point"] for _, l in lines.values() for j in l["junctions"]}
    commuter = [s for s in legal_services["services"] if s["kind"] == "commuter"]
    commuter_ids = {s["id"] for s in commuter}

    covered = defaultdict(set)
    for svc in commuter:
        for sec in svc["sections"]:
            covered[sec["line"]].update(sec["segments"])
    stop_groups = {stations[x]["group"] for svc in commuter for sec in svc["sections"] for x in sec["stops"]}

    # Legal lines give up the services' track; what is left stays only where no service stops.
    removed, freed = set(), set()
    for lid in sorted(covered):
        op, line = lines[lid]
        rest = [s for s in line["segments"] if s["id"] not in covered[lid]]
        g = nx.Graph([(s["from"], s["to"]) for s in rest])
        keep = set()
        for part in nx.connected_components(g):
            names = sorted({stations[n]["name"]["ja"] for n in part if is_station(n)})
            if any(is_station(n) and stations[n]["group"] not in stop_groups for n in part):
                keep |= part
            else:
                report.append(f"service lines: {lid}: dropped its leftover track at {' '.join(names)}, every station a service's stop")
        rest = [s for s in rest if s["from"] in keep]
        own = [s for s in shards[op]["stations"].values() if s["line"] == lid]
        ends = {x for s in rest for x in (s["from"], s["to"])}
        for st in own:
            if st["id"] not in ends:
                freed.add(st["id"])
                del shards[op]["stations"][st["id"]]
        if not rest:
            removed.add(lid)
            shards[op]["lines"].remove(line)
            continue
        line["segments"] = rest
        line["km"] = round(sum(s["km"] for s in rest), 2)
        line["official_km"] = line["official_source"] = None
        line["routes"] = borrow.routes_of(nx.Graph([(s["from"], s["to"]) for s in rest]))
        line["junctions"] = [j for j in line["junctions"] if j["id"] in ends]
        report.append(f"service lines: {lid}: kept {line['km']} km its services don't run over")

    # Each commuter service becomes a line: its stops, and the track between them.
    claimed, made = set(), []
    first = [s for s in commuter if line_id(s["id"]) in removed] + [s for s in commuter if line_id(s["id"]) not in removed]
    for svc in first:
        nid = line_id(svc["id"])
        if nid in lines and nid not in removed:
            raise SystemExit(f"data/services.csv {svc['id']}: its line would be {nid}, a legal line that stays")
        op = lines[svc["sections"][0]["line"]][0]

        def key(node):
            return node if not is_station(node) else "@" + stations[node]["group"]

        g = nx.MultiGraph()
        for sec in svc["sections"]:
            for sid in sec["segments"]:
                seg = segments[sid]
                if not g.has_edge(key(seg["from"]), key(seg["to"]), sid):
                    g.add_edge(key(seg["from"]), key(seg["to"]), sid)
        legal_stops = defaultdict(list)
        for sec in svc["sections"]:
            for x in sec["stops"]:
                if x not in legal_stops[key(x)]:
                    legal_stops[key(x)].append(x)
        stops = set(legal_stops)
        # Track past the last stop, where a section ends at a station the trains don't serve.
        while loose := [n for n in g.nodes if n not in stops and g.degree(n) <= 1]:
            g.remove_nodes_from(loose)
        kept = [n for n in g.nodes if n in stops or g.degree(n) != 2]

        ids, records, points = {}, [], {}
        branch = 0
        for k in sorted(kept, key=str):
            if k in stops:
                candidates = legal_stops[k]
                own = [c for c in candidates if stations[c]["line"] == nid]
                free = [c for c in own + candidates if c in freed and c not in claimed]
                base = stations[(free or candidates)[0]]
                sid = free[0] if free else f"{min(candidates)}@{nid}"
                if free:
                    claimed.add(sid)
                ids[k] = sid
                rec = {f: copy.deepcopy(base[f]) for f in ("group", "name", "ascii", "reading", "wikidata", "point")}
                records.append({"id": sid, **rec, "line": nid})
            else:
                branch += 1
                ids[k] = f"{nid}#j{branch}"
                if k.startswith("@"):
                    st = next(s for s in stations.values() if "@" + s["group"] == k)
                    points[ids[k]] = st["point"]
                    report.append(f"service lines: {nid}: branches at {st['name']['ja']}, where it doesn't stop")
                else:
                    points[ids[k]] = junctions[k]

        new_segments, seen, taken = [], set(), set()
        for start in kept:
            for _, nxt, sid in list(g.edges(start, keys=True)):
                if sid in seen:
                    continue
                path, prev, cur, via = [(sid, start)], start, nxt, sid
                seen.add(sid)
                while cur not in kept:
                    step = [(n, s) for _, n, s in g.edges(cur, keys=True) if s != via]
                    path.append((step[0][1], cur))
                    seen.add(step[0][1])
                    prev, cur, via = cur, step[0][0], step[0][1]
                coords = []
                for s, at in path:
                    seg = segments[s]
                    part = seg["geometry"] if key(seg["from"]) == at else seg["geometry"][::-1]
                    coords += part[1:] if coords and coords[-1] == part[0] else part
                a, b = ids[start], ids[cur]
                if a > b:
                    a, b, coords = b, a, coords[::-1]
                seg_id = f"{nid}:{a}-{b}"
                while seg_id in taken:
                    seg_id += "~"
                taken.add(seg_id)
                new_segments.append({"id": seg_id, "from": a, "to": b,
                                     "km": round(sum(segments[s]["km"] for s, _ in path), 2), "geometry": coords})
        new_segments.sort(key=lambda s: s["id"])

        legal = list(dict.fromkeys(sec["line"] for sec in svc["sections"]))
        colour = svc["colour"] or next((l["colour"] for _, l in lines.values() if l["name"]["ja"] == svc["name"]["ja"]), None)
        entries = copy.deepcopy(trains.get(svc["id"], []))
        if not entries:
            report.append(f"service lines: {nid}: no trains in data/line_series.csv")
        for entry in entries:
            # A train's picture in the livery of a legal line this service runs over (E233 on 中央線).
            image = next((e["image"] for lid in legal for e in legal_line(legal_shards, lid)["series"]
                          if e["id"] == entry["id"] and e.get("image")), None)
            if image:
                entry["image"] = image
        made.append((op, {
            "id": nid,
            "name": {"en": svc["name"]["en"], "ja": svc["name"]["ja"]},
            "colour": colour,
            "km": round(sum(s["km"] for s in new_segments), 2),
            "km_source": "geometry",
            "routes": borrow.routes_of(nx.Graph([(s["from"], s["to"]) for s in new_segments])),
            "junctions": [{"id": j, "point": p} for j, p in sorted(points.items())],
            "segments": new_segments,
            "wikidata": svc.get("wikidata"),
            "official_km": None,
            "official_source": None,
            "legal_lines": legal,
            "series": entries,
        }, records))

    for op, line, records in made:
        shards[op]["lines"].append(line)
        for rec in records:
            shards[op]["stations"][rec["id"]] = rec
    lost = sorted(f"{stations[s]['name']['ja']} ({s})" for s in freed - claimed
                  if not any(x["group"] == stations[s]["group"] for sh in shards.values() for x in sh["stations"].values()))
    if lost:
        report.append(f"service lines: stations left with no line: {' '.join(lost)}")

    now = {s["id"]: s for sh in shards.values() for s in sh["stations"].values()}
    at = {(s["line"], s["group"]): s for s in now.values()}
    by_group = defaultdict(list)
    for s in sorted(now.values(), key=lambda s: s["id"]):
        by_group[s["group"]].append(s)

    # Station numbers go to the line they number; one of a service is on that service's line.
    numbered = [n for s in stations.values() for n in s.get("numbers", []) if n.get("service") in commuter_ids]
    prefixes = defaultdict(Counter)
    for n in numbered:
        prefixes[n["prefix"]][line_id(n["service"])] += 1
    touched = {stations[x]["group"] for lid in covered for x in stations if stations[x]["line"] == lid}
    # A number of a legal line that is gone goes to the line with most of its prefix's stations:
    # JT, 東海道線's, is 上野東京ライン's.
    orphans = defaultdict(set)
    for s in stations.values():
        for n in s.get("numbers", []):
            if n.get("line") in removed and n.get("service") not in commuter_ids:
                orphans[n["prefix"]].add(s["group"])
    heir = {}
    for prefix, groups in orphans.items():
        count = Counter(l for l, g in at if g in groups)
        heir[prefix] = count.most_common(1)[0][0] if count else None
    for group in sorted(touched):
        numbers = {}
        for s in stations.values():
            if s["group"] == group:
                for n in s.get("numbers", []):
                    # One code can number two lines (小田原's OH47, 小田急 and 箱根登山).
                    numbers.setdefault((n["code"], n.get("line"), n.get("service")), n)
        for s in by_group[group]:
            s.pop("numbers", None)
        for n in numbers.values():
            n = dict(n)
            if n.get("service") in commuter_ids:
                target = line_id(n["service"])
                n["service"] = None
            elif n.get("line") and (n["line"], group) in at:
                target = n["line"]
            elif n.get("line") in removed:
                target = heir.get(n["prefix"])
            else:
                guess = prefixes.get(n["prefix"])
                target = guess.most_common(1)[0][0] if guess else None
            home = at.get((target, group))
            if home:
                n["line"] = target
            else:
                if n.get("line") and by_group[group]:
                    report.append(f"service lines: number {n['code']} matches no line at {by_group[group][0]['name']['ja']}")
                home = by_group[group][0] if by_group[group] else None
                n["line"] = None
            if home:
                home.setdefault("numbers", []).append(n)

    # Through-running, joined between the lines riders are on.
    through = []
    with open(ROOT / "data" / "through.csv", encoding="utf-8") as f:
        for n, row in enumerate(csv.DictReader(f), start=2):
            here = f"data/through.csv line {n}"
            sides = []
            for x in ("a", "b"):
                svc = row.get(f"service_{x}") or ""
                if svc and svc not in commuter_ids:
                    raise SystemExit(f"{here}: service_{x} {svc} is not a commuter service")
                group = services.station_on(legal_shards, row[f"line_{x}"], row["station"], here)["group"]
                target = line_id(svc) if svc else row[f"line_{x}"]
                st = at.get((target, group))
                if not st:
                    raise SystemExit(f"{here}: {row['station']} is not on {target} once services are lines")
                sides.append((target, st["id"]))
            if sides[0][0] != sides[1][0]:
                through.append({"lines": [sides[0][0], sides[1][0]], "stations": [sides[0][1], sides[1][1]]})

    others = [s for s in legal_services["services"] if s["kind"] != "commuter"]
    lines_now = {l["id"]: l for sh in shards.values() for l in sh["lines"]}
    for svc in others:
        for sec in svc["sections"]:
            if sec["line"] not in lines_now or not set(sec["segments"]) <= {s["id"] for s in lines_now[sec["line"]]["segments"]}:
                raise SystemExit(f"{svc['id']}: runs over {sec['line']}, whose track went to a commuter service")
    doc = dict(legal_services, services=others, through=through)

    # Where old station and line ids now point, for the records that name them.
    made_from = defaultdict(list)
    for _, line, _ in made:
        for lid in line["legal_lines"]:
            made_from[lid].append(line["id"])
    station_ref = {}
    for sid, s in stations.items():
        if sid in now:
            station_ref[sid] = sid
            continue
        here = by_group[s["group"]]
        better = [x for x in here if x["line"] in made_from[s["line"]]]
        station_ref[sid] = (better or here)[0]["id"] if here else None
    line_ref = {lid: [lid] if lid in lines_now else made_from[lid] for lid in lines}
    return shards, doc, {"stations": station_ref, "lines": line_ref}


def legal_line(shards, lid):
    return next(l for sh in shards.values() for l in sh["lines"] if l["id"] == lid)


def follow(doc, key, refs, lines, stations):
    """Point a document's station and line references at the network as served. Safe to repeat."""
    def station(sid):
        return sid if sid in stations else refs["stations"].get(sid)

    for record in doc[key]:
        if "lines" in record:
            record["lines"] = list(dict.fromkeys(
                x for lid in record["lines"] for x in ([lid] if lid in lines else refs["lines"].get(lid, []))))
        if "stations" in record:
            if record["stations"] and isinstance(record["stations"][0], dict):
                best = {}
                for near in record["stations"]:
                    sid = station(near["id"])
                    if sid and (sid not in best or near["metres"] < best[sid]["metres"]):
                        best[sid] = {**near, "id": sid}
                record["stations"] = sorted(best.values(), key=lambda x: x["metres"])
            else:
                record["stations"] = list(dict.fromkeys(s for s in map(station, record["stations"]) if s))


def body(shard, header):
    return {
        **header,
        "operator": shard["operator"],
        "lines": sorted(shard["lines"], key=lambda l: l["id"]),
        "stations": [shard["stations"][k] for k in sorted(shard["stations"])],
    }


def write_shards(shards, header, folder):
    folder.mkdir(parents=True, exist_ok=True)
    written = set()
    for op_id, shard in sorted(shards.items()):
        text = json.dumps(body(shard, header), ensure_ascii=False, separators=(",", ":"))
        (folder / f"{op_id}.json").write_text(text, encoding="utf-8")
        written.add(f"{op_id}.json")
    for stale in folder.glob("*.json"):
        if stale.name not in written:
            stale.unlink()


def load_shards(folder):
    shards, header = {}, None
    for path in sorted(folder.glob("*.json")):
        doc = json.loads(path.read_text(encoding="utf-8"))
        header = {k: doc[k] for k in ("version", "languages", "source", "attribution")}
        shards[doc["operator"]["id"]] = {
            "operator": doc["operator"], "lines": doc["lines"], "stations": {s["id"]: s for s in doc["stations"]},
        }
    return shards, header


def write_doc(name, doc, folder=OUT):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(json.dumps(doc, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def write_manifest(header):
    """v0/manifest.json: every shard and file v0/ serves, with hashes. v0/legal/ is not served."""
    listing = []
    for path in sorted((OUT / "operators").glob("*.json")):
        text = path.read_text(encoding="utf-8")
        doc = json.loads(text)
        listing.append({
            "path": f"operators/{path.name}", "operator": doc["operator"]["id"], "name": doc["operator"]["name"],
            "lines": len(doc["lines"]), "stations": len(doc["stations"]),
            "bytes": len(text.encode()), "sha256": hashlib.sha256(text.encode()).hexdigest(),
        })
    files = []
    for name in ("series.json",) + DOCS:
        data = (OUT / name).read_bytes()
        files.append({"path": name, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()})
    for folder in ("trains", "places", "mascots"):
        for picture in sorted((OUT / folder).glob("*.webp")):
            data = picture.read_bytes()
            files.append({"path": f"{folder}/{picture.name}", "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()})
    revision = hashlib.sha256("".join(s["sha256"] for s in listing + files).encode()).hexdigest()[:12]
    manifest = {
        "version": header["version"], "revision": revision, "languages": header["languages"],
        "source": header["source"], "attribution": header["attribution"], "shards": listing, "files": files,
    }
    (OUT / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    return listing


def publish(legal_shards, header, legal_services, trains, report):
    """Swap services in for the lines they run over, and write what v0/ serves."""
    shards, doc, refs = swap(legal_shards, legal_services, trains, report)
    made = [l for sh in shards.values() for l in sh["lines"] if "legal_lines" in l]
    articles = json.loads((OUT / "lines_wikipedia.json").read_text(encoding="utf-8"))
    try:
        facts.build_lines(made, report)
        found = wikipedia.build(made, "lines")["lines"]
    except urllib.error.HTTPError as e:
        # Rate limited: a legal line of the same Wikidata item has the facts and article already.
        report.append(f"service lines: Wikidata or Wikipedia could not be fetched ({e.code}); "
                      "facts and articles come from legal lines of the same Wikidata item")
        same = {l["wikidata"]: l for sh in legal_shards.values() for l in sh["lines"] if l.get("wikidata")}
        found = {}
        for line in made:
            twin = same.get(line["wikidata"])
            for field in ("facts", "description", "links"):
                line[field] = copy.deepcopy(twin.get(field)) if twin else None
            if twin and twin["id"] in articles["lines"]:
                found[line["id"]] = articles["lines"][twin["id"]]
    published = {l["id"]: l["types"] for path in (OUT / "operators").glob("*.json")
                 for l in json.loads(path.read_text(encoding="utf-8"))["lines"] if l.get("types")}
    train_types.apply(shards, published, report)
    write_shards(shards, header, OUT / "operators")
    write_doc("services.json", doc)

    lines = {l["id"] for sh in shards.values() for l in sh["lines"]}
    stations = {s for sh in shards.values() for s in sh["stations"]}
    for name, key in (("places.json", "places"), ("mascots.json", "mascots"), ("lore.json", "lore")):
        part = json.loads((OUT / name).read_text(encoding="utf-8"))
        follow(part, key, refs, lines, stations)
        write_doc(name, part)
    articles["lines"] = {k: v for k, v in articles["lines"].items() if k in lines and k not in {l["id"] for l in made}}
    articles["lines"].update(found)
    articles["lines"] = dict(sorted(articles["lines"].items()))
    write_doc("lines_wikipedia.json", articles)
    return write_manifest(header)


def main():
    """Rebuild from v0/legal/ alone: the services from data/, then the swap."""
    report = []
    legal_shards, header = load_shards(LEGAL / "operators")
    previous = LEGAL / "services.json"
    legal_services = services.build(legal_shards, report, json.loads(previous.read_text(encoding="utf-8")) if previous.exists() else None)
    write_doc("services.json", legal_services, LEGAL)
    series = {s["id"]: s for s in json.loads((OUT / "series.json").read_text(encoding="utf-8"))["series"]}
    known = {c["id"] for c in rolling_stock.seat_classes()}
    trains = rolling_stock.line_trains(series, {s["id"] for s in legal_services["services"]}, known, [])
    listing = publish(legal_shards, header, legal_services, trains, report)

    path = ROOT / "build" / "report.txt"
    kept = [l for l in path.read_text(encoding="utf-8").splitlines() if not l.startswith(("services:", "service lines:"))]
    path.write_text("\n".join(kept + report) + "\n", encoding="utf-8")
    print(f"{len(listing)} operators, {sum(s['lines'] for s in listing)} lines, "
          f"{sum(s['stations'] for s in listing)} stations; {len(report)} notes in build/report.txt")


if __name__ == "__main__":
    sys.exit(main())
