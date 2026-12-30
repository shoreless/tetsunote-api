"""Train types (種別) of a line: 快速, 通勤快速, 中央特快 on 中央線快速; 各駅停車 and 急行 on 井の頭線.

data/train_types.csv lists, line by line, the types to publish: the Japanese name as the article's
station table (駅一覧) heads its column, an id, the English name, and optionally a colour and stops.
The stops come from that column, as the station tables mark them: ● every train of the type stops,
◇, ○, ◆, ▲ and the like some trains do (weekdays only, evenings only), ｜, ↑ and ↓ none do. A type
whose `stops` is `all` stops everywhere, as 各駅停車 does where the table leaves it out; names in
`stops` give the stations outright. The colour is the column's, made strong enough for a badge,
unless the row gives one. The facts are taken, not the text.

Each line gets `types`: [{id, name, colour, stops, some}], `stops` being every station the type
stops at and `some` those where only some of its trains do. When Wikipedia can't be fetched (rate
limits), a line keeps the types it was published with, and the build says so.
"""

import colorsys
import csv
import re
import urllib.error
from pathlib import Path

import services

ROOT = Path(__file__).resolve().parent.parent
ALL = "●"
SOME = set("◆▲△○◇◎★◒")
# CSS colour names the tables use instead of hex.
NAMED = {"lightgreen": "#90ee90", "lightblue": "#add8e6", "pink": "#ffc0cb", "lightpink": "#ffb6c1",
         "yellow": "#ffff00", "orange": "#ffa500", "lightyellow": "#ffffe0", "lime": "#00ff00",
         "skyblue": "#87ceeb", "lightskyblue": "#87cefa", "violet": "#ee82ee", "gold": "#ffd700",
         "lightgray": "#d3d3d3", "lightgrey": "#d3d3d3", "silver": "#c0c0c0", "aqua": "#00ffff"}
BACKGROUND = re.compile(r"background(?:-color)?\s*:\s*([^;\"|]+)", re.I)


def colour_of(css):
    """A table's pale cell colour as a badge colour: the same hue, saturated and darker."""
    css = NAMED.get(css.strip().lower(), css.strip().lower())
    m = re.fullmatch(r"#([0-9a-f]{3}|[0-9a-f]{6})", css)
    if not m:
        return None
    h = m.group(1)
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    r, g, b = (int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))
    hue, light, sat = colorsys.rgb_to_hls(r, g, b)
    if sat < 0.15:
        return "#555555"
    r, g, b = colorsys.hls_to_rgb(hue, 0.42, max(sat, 0.8))
    return "#" + "".join(f"{round(x * 255):02X}" for x in (r, g, b))


def columns(text):
    """{type name: {"colour", "marks": {station name: mark}}} from an article's 駅一覧 tables."""
    start = re.search(r"^==\s*駅一覧\s*==", text, re.M)
    if not start:
        return {}
    rest = text[start.end():]
    end = re.search(r"^==[^=]", rest, re.M)
    section = rest[: end.start()] if end else rest
    found = {}
    for table in re.findall(r"\{\|.*?\n\|\}", section, re.S):
        heads = {}
        for line in table.split("\n"):
            head = re.match(r"!(.*?)\|\s*\{\{縦書き\|([^|}]+)", line)
            colour = BACKGROUND.search(line)
            if head and colour:
                heads[colour.group(1).strip().lower()] = head.group(2).strip()
        for name in heads.values():
            found.setdefault(name, {"colour": None, "marks": {}})
        for css, name in heads.items():
            found[name]["colour"] = found[name]["colour"] or colour_of(css)
        for row in re.split(r"\n\|-", table):
            station = None
            for cell in row.split("\n"):
                link = re.search(r"\[\[([^\]|]*?駅[^\]|]*?)(?:\|([^\]]*))?\]\]", cell)
                if cell.startswith("|") and link and "駅" in (link.group(2) or link.group(1)):
                    station = services.norm(link.group(2) or link.group(1))
                    break
            if not station:
                continue
            for cell in row.split("\n"):
                colour = BACKGROUND.search(cell)
                if not cell.startswith("|") or not colour or colour.group(1).strip().lower() not in heads:
                    continue
                mark = cell.rsplit("|", 1)[-1].strip()
                found[heads[colour.group(1).strip().lower()]]["marks"].setdefault(station, mark)
    return found


def apply(shards, previous, report):
    """Add `types` to the lines data/train_types.csv names. `previous`: {line id: types} published before."""
    lines = {l["id"]: (sh, l) for sh in shards.values() for l in sh["lines"]}
    rows = {}
    for n, row in enumerate(csv.DictReader((ROOT / "data" / "train_types.csv").open(encoding="utf-8")), start=2):
        if row["line"] not in lines:
            raise SystemExit(f"data/train_types.csv line {n}: unknown line {row['line']}")
        rows.setdefault(row["line"], []).append((n, row))
    for line_id, entries in rows.items():
        shard, line = lines[line_id]
        order = list(dict.fromkeys(x for r in line["routes"] for x in r if "#" not in x))
        named = {}
        for sid in order:
            named.setdefault(services.norm(shard["stations"][sid]["name"]["ja"]), sid)
        title = next((r["wikipedia_ja"] for _, r in entries if r["wikipedia_ja"]), "")
        table = {}
        if title:
            try:
                table = columns(services.wikitext(title))
            except urllib.error.HTTPError as e:
                if line_id in previous:
                    line["types"] = previous[line_id]
                    report.append(f"train types: ja:{title} could not be fetched ({e.code}); {line_id} keeps its published types")
                else:
                    report.append(f"train types: ja:{title} could not be fetched ({e.code}); {line_id} has no types yet")
                continue
        types = []
        for n, row in entries:
            here = f"data/train_types.csv line {n}"
            column = table.get(row["type"])
            if row["stops"] == "all":
                stops, some = order, []
            elif row["stops"]:
                wanted = [services.norm(x) for x in row["stops"].split()]
                unknown = [x for x in wanted if x not in named]
                if unknown:
                    raise SystemExit(f"{here}: not on {line_id}: {' '.join(unknown)}")
                stops, some = [s for s in order if services.norm(shard["stations"][s]["name"]["ja"]) in wanted], []
            elif column:
                marks = {named[k]: v for k, v in column["marks"].items() if k in named}
                stops = [s for s in order if marks.get(s) == ALL or (marks.get(s) or " ")[0] in SOME]
                some = [s for s in stops if marks[s] != ALL]
            else:
                raise SystemExit(f"{here}: ja:{title} has no column {row['type']}, and the row gives no stops")
            if len(stops) < 2:
                raise SystemExit(f"{here}: {row['type']} stops at {len(stops)} station(s) of {line_id}")
            colour = row["colour"] or (column or {}).get("colour")
            types.append({
                "id": row["id"],
                "name": {"en": row["en"], "ja": row["type"]},
                "colour": f"#{colour.lstrip('#').upper()}" if colour else None,
                "stops": stops,
                "some": some,
            })
        unlisted = sorted(set(table) - {r["type"] for _, r in entries})
        if unlisted:
            report.append(f"train types: {line_id}: ja:{title} also has {' '.join(unlisted)} (not in data/train_types.csv)")
        line["types"] = types
