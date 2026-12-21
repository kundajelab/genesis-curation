"""Write src/genesis_curation/sheets/data/peco_terms.tsv from a PECO release.

Usage: uv run python scripts/peco_terms.py PECO_OBO

Lists the id and name of every current (not obsolete) term of the Plant Experimental Conditions
Ontology (https://planteome.org, CC BY 4.0). It is externally curated reference data: the tests
check every PECO id `sheets/data/treatment_ontology.yaml` gives against it.
"""

from __future__ import annotations

import sys
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "src/genesis_curation/sheets/data/peco_terms.tsv"


def terms(obo: Path) -> tuple[str, list[tuple[str, str]]]:
    version, rows, term = "", [], {}

    def flush() -> None:
        if term.get("id", "").startswith("PECO:") and not term.get("obsolete"):
            rows.append((term["id"], term.get("name", "")))

    for line in obo.read_text().splitlines():
        if line.startswith("data-version: "):
            version = line.removeprefix("data-version: ")
        elif line.startswith("["):
            flush()
            term = {} if line == "[Term]" else {"skip": "1"}
        elif line.startswith("id: ") and "skip" not in term:
            term["id"] = line.removeprefix("id: ")
        elif line.startswith("name: "):
            term["name"] = line.removeprefix("name: ")
        elif line == "is_obsolete: true":
            term["obsolete"] = "1"
    flush()
    return version, sorted(rows)


def main() -> None:
    version, rows = terms(Path(sys.argv[1]))
    lines = [
        f"# Plant Experimental Conditions Ontology {version} (planteome.org, CC BY 4.0); "
        "scripts/peco_terms.py",
        "peco_id\tname",
        *(f"{i}\t{n}" for i, n in rows),
    ]
    OUT.write_text("\n".join(lines) + "\n")
    print(f"{len(rows)} terms -> {OUT}")


if __name__ == "__main__":
    main()
