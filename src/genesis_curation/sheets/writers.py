"""Write genesis-preprocessing sample sheets and runs-qc tables.

Sheets are checked against the workflow's sample schema, vendored from genesis-preprocessing
(`schemas/`, refreshed by `scripts/sync_sheet_schemas.py`). The header is the schema's
`required` list in order, which is the exact header the workflows check.
"""

from __future__ import annotations

import csv
import json
import re
from collections.abc import Sequence
from functools import cache
from pathlib import Path
from typing import Any

import jsonschema

from .order import ordered

SCHEMAS = Path(__file__).resolve().parent / "schemas"
# Runs-qc columns every workflow writes first; measured and classified values follow.
QC_LEADING = ("run", "study", "sample_id", "in_sheet", "reason_left_out")


@cache
def schema(workflow: str) -> dict[str, Any]:
    path = SCHEMAS / f"{workflow}.samples.schema.json"
    if not path.exists():
        raise ValueError(f"No vendored sample schema for {workflow!r}")
    return json.loads(path.read_text())


def header(workflow: str) -> list[str]:
    return list(schema(workflow)["items"]["required"])


def numeric(prop: dict[str, Any]) -> bool:
    """Whether a schema property accepts an integer (alone or in anyOf)."""
    options = prop.get("anyOf", [prop])
    return any(option.get("type") == "integer" for option in options)


def typed(value: dict[str, Any], rows: Sequence[dict[str, str]]) -> list[dict[str, Any]]:
    """Rows as nf-schema reads a TSV: digit strings become integers where the schema allows."""
    props = value["items"].get("properties", {})
    integers = {name for name, prop in props.items() if numeric(prop)}
    return [
        {k: int(v) if k in integers and v.isdigit() else v for k, v in row.items()} for row in rows
    ]


def validate(workflow: str, rows: Sequence[dict[str, str]]) -> None:
    """Raise ValueError naming the first rows that break the schema or repeat an id."""
    value = schema(workflow)
    problems = [
        f"row {'/'.join(str(p) for p in error.absolute_path)}: {error.message}"
        for error in jsonschema.Draft202012Validator(value).iter_errors(typed(value, rows))
    ]
    for key in value.get("uniqueEntries", []):
        seen: set[str] = set()
        for row in rows:
            if row[key] in seen:
                problems.append(f"{key} {row[key]!r} repeats")
            seen.add(row[key])
    if problems:
        raise ValueError(f"{workflow} sheet breaks its schema: " + "; ".join(problems[:5]))


def write_tsv(path: Path, columns: Sequence[str], rows: Sequence[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(path.suffix + ".part")
    with part.open("w", newline="") as handle:
        writer = csv.DictWriter(
            handle, list(columns), delimiter="\t", lineterminator="\n", extrasaction="ignore"
        )
        writer.writeheader()
        writer.writerows(rows)
    part.replace(path)


def write_sheet(
    path: Path,
    workflow: str,
    rows: Sequence[dict[str, str]],
    runs_qc: Sequence[dict[str, Any]] = (),
) -> None:
    """Write the sheet, or none when no run is kept (a metadata-only build with nothing to
    reuse measures no runs, and genesis-preprocessing refuses an empty sheet). Rows are in
    the order of `order.ordered`: reliable, good-quality samples first."""
    if not rows:
        path.unlink(missing_ok=True)
        return
    validate(workflow, rows)
    write_tsv(path, header(workflow), ordered(workflow, rows, runs_qc))


def genotype_text(genotype_class: str, genotype: str) -> str:
    """The `genotype` column beside its class. A record can name the reference line for a run
    whose class is another one (a mutant in it, or a title that suggests one): the column then
    says so, and never calls that run "reference"."""
    line = re.fullmatch(r"reference \((.+)\)", genotype)
    if not line or not genotype_class or genotype_class.startswith("reference"):
        return genotype
    if genotype_class == "mutant / transgenic":
        return f"{genotype_class} (background {line[1]})"
    return f"{genotype_class.split(' (')[0]} (the record says {line[1]})"


def write_runs_qc(path: Path, rows: Sequence[dict[str, str]]) -> None:
    """One row per candidate run. Every left-out run has exactly one reason; kept runs none."""
    for row in rows:
        kept = row["in_sheet"] == "yes"
        if kept == bool(row["reason_left_out"]):
            raise ValueError(
                f"{row['run']}: in_sheet={row['in_sheet']} with reason {row['reason_left_out']!r}"
            )
    rows = [
        row | {"genotype": genotype_text(row.get("genotype_class", ""), row["genotype"])}
        if row.get("genotype")
        else row
        for row in rows
    ]
    extra = [k for k in (rows[0] if rows else {}) if k not in QC_LEADING]
    write_tsv(path, [*QC_LEADING, *extra], sorted(rows, key=lambda row: row["run"]))
