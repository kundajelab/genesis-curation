"""Studies the Genesis team processed before this curation (`data/processed.yaml`).

Their runs follow the same rules as every other run; the runs-qc records the study's label
(`processed_earlier`), and an entry's `taxa` count as the species.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import cache

import yaml

from .archives import Run
from .species import DATA


@dataclass(frozen=True)
class Study:
    label: str
    taxa: tuple[str, ...] = ()


@cache
def table(workflow: str, species: str) -> dict[str, Study]:
    data = yaml.safe_load((DATA / "processed.yaml").read_text()) or {}
    entries = (data.get(workflow) or {}).get(species) or {}
    return {
        accession: Study(str(entry["label"]), tuple(str(t) for t in entry.get("taxa", ())))
        for accession, entry in entries.items()
    }


def study(workflow: str, species: str, run: Run) -> Study | None:
    """The processed study the run belongs to, by any of its study accessions."""
    found = table(workflow, species)
    for key in ("study_accession", "secondary_study_accession"):
        if run.get(key) in found:
            return found[run[key]]
    return None


def label(workflow: str, species: str, run: Run) -> str:
    entry = study(workflow, species, run)
    return entry.label if entry else ""
