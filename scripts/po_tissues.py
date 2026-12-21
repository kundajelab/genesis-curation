"""Write src/genesis_curation/sheets/data/po_tissues.tsv from a Plant Ontology release.

Usage: uv run python scripts/po_tissues.py PO_OBO

Every term name and exact synonym of the Plant Ontology (https://planteome.org, CC BY 4.0) is
mapped to the coarse tissue class of its nearest anchor term, walking `is_a` and `part_of`
upwards. A term whose nearest anchors disagree, or that reaches none, is left out: the sheet
builder then keeps its other evidence or 'not stated'. The table is externally curated
reference data; `sheets/data/tissues.yaml` holds our own additions and overrides.
"""

from __future__ import annotations

import re
import sys
from collections import deque
from pathlib import Path

# Anchor terms and the tissue class they stand for. Stages and the whole plant are anchors
# too, so that their parts (a seedling's hypocotyl) keep the organ class while the whole
# structure keeps its own.
ANCHORS = {
    "PO:0000003": "whole plant",
    "PO:0008037": "seedling",
    "PO:0025034": "leaf",
    "PO:0020030": "leaf",  # cotyledon
    "PO:0009005": "root",
    "PO:0025025": "root",  # root system
    "PO:0009047": "stem",
    "PO:0025029": "stem",  # shoot axis
    "PO:0009046": "flower",
    "PO:0009049": "flower",  # inflorescence
    "PO:0025395": "flower",  # floral organ (lodicule, carpel and its ovary)
    "PO:0009010": "seed",
    "PO:0009001": "seed",  # fruit: silique and caryopsis are 'seed' in the sheets
    "PO:0009009": "seed",  # plant embryo
    "PO:0025281": "pollen",
    "PO:0020048": "pollen",  # microspore
    "PO:0009006": "shoot",  # shoot system
    "PO:0020148": "shoot",  # shoot apical meristem
    "PO:0000004": "cell culture",  # in vitro plant structure
    "PO:0005052": "cell culture",  # plant callus
    # Terms whose nearest anchor is not the class a sample of them belongs to (checked on the
    # Dec 2026 RNA-seq sheets, issue #50): a flower bud and a flower meristem are a kind of bud
    # and meristem (shoot), but sampled for flower development; an embryo's leaf and node are
    # part of the embryo (seed); a shoot apex is a shoot, not the stem its axis belongs to;
    # guard cells are sampled from leaves.
    "PO:0000056": "flower",  # flower bud
    "PO:0000229": "flower",  # flower meristem
    "PO:0006338": "seed",  # embryo leaf
    "PO:0004708": "seed",  # scutellar node
    "PO:0000037": "shoot",  # shoot axis apex
    "PO:0025223": "shoot",  # vegetative shoot apex
    "PO:0000293": "leaf",  # guard cell
}
# Terms whose class depends on the species: a bare "bud" is a flower bud in Arabidopsis
# sheets and a tiller or axillary bud in grasses. Left out, so the model reads the text.
AMBIGUOUS = {"PO:0000055"}  # bud
RELATIONS = re.compile(r"^relationship: part_of (PO:\d{7})")
SYNONYM = re.compile(r'^synonym: "([^"]+)" EXACT')
# "achene (exact)", "squamellae (exact, plural)": annotations inside the synonym text
ANNOTATION = re.compile(r"\s*\((?:exact|narrow|broad|related)\b[^)]*\)\s*$", re.I)
# Translations; archive metadata is in English.
TRANSLATION = re.compile(r'" EXACT (?:Spanish|Japanese|German|French|Chinese|Latin)\b')


def terms(path: Path) -> dict[str, dict]:
    found: dict[str, dict] = {}
    for block in path.read_text().split("\n\n"):
        lines = block.splitlines()
        if not lines or lines[0] != "[Term]":
            continue
        term: dict = {"names": [], "parents": []}
        for line in lines[1:]:
            if line.startswith("id: "):
                term["id"] = line[4:].strip()
            elif line.startswith("name: "):
                term["name"] = line[6:].strip()
                term["names"].append(term["name"])
            elif line.startswith("is_a: PO:"):
                term["parents"].append(line.split()[1])
            elif match := RELATIONS.match(line):
                term["parents"].append(match.group(1))
            elif (match := SYNONYM.match(line)) and not TRANSLATION.search(line):
                term["names"].append(match.group(1))
            elif line.startswith("is_obsolete: true"):
                term["obsolete"] = True
        if term.get("id", "").startswith("PO:") and not term.get("obsolete"):
            found[term["id"]] = term
    return found


def tissue(term_id: str, found: dict[str, dict]) -> str:
    """The class of the nearest anchors, or '' when none is reached or they disagree."""
    seen = {term_id}
    queue = deque([(term_id, 0)])
    hits: dict[int, set[str]] = {}
    while queue:
        current, depth = queue.popleft()
        if current in ANCHORS:
            # In PO a gametophyte (embryo sac, pollen) is a kind of whole plant: only the
            # whole-plant term itself means a whole plant.
            if ANCHORS[current] != "whole plant" or depth == 0:
                hits.setdefault(depth, set()).add(ANCHORS[current])
            continue
        for parent in found.get(current, {}).get("parents", []):
            if parent not in seen:
                seen.add(parent)
                queue.append((parent, depth + 1))
    if not hits:
        return ""
    nearest = hits[min(hits)]
    return next(iter(nearest)) if len(nearest) == 1 else ""


def main() -> None:
    source = Path(sys.argv[1])
    version = next(
        (
            line.split(": ", 1)[1]
            for line in source.read_text().splitlines()
            if line.startswith("data-version: ")
        ),
        "unknown",
    )
    found = terms(source)
    rows: dict[str, tuple[str, str, str]] = {}
    for term_id, term in sorted(found.items()):
        value = tissue(term_id, found)
        if not value or term_id in AMBIGUOUS:
            continue
        for name in term["names"]:
            key = ANNOTATION.sub("", name).lower().strip()
            # A synonym shared by terms of different classes is ambiguous: leave it out.
            if key in rows and rows[key][2] != value:
                rows[key] = ("", "", "")
            elif key not in rows:
                rows[key] = (term_id, term["name"], value)
    out = Path(__file__).resolve().parents[1] / "src/genesis_curation/sheets/data/po_tissues.tsv"
    with out.open("w") as handle:
        handle.write(
            f"# Plant Ontology {version} (planteome.org, CC BY 4.0); scripts/po_tissues.py\n"
        )
        handle.write("term\tpo_id\tpo_name\ttissue\n")
        for key, (term_id, name, value) in sorted(rows.items()):
            if value:
                handle.write(f"{key}\t{term_id}\t{name}\t{value}\n")
    print(f"{sum(1 for v in rows.values() if v[2])} terms -> {out}")


if __name__ == "__main__":
    main()
