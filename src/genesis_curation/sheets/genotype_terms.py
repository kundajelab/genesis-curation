"""Accessions and genes a genotype field names, by exact lookup (issue #50, tier 1).

A genotype text ("wild type genotype | Ler | hy5-215") is split on `|` and each part looked up
whole, never by the shape of a name:

1. accessions: `data/genotypes.yaml` (our spellings), then `data/accessions_1001g.tsv` (the
   1001 Genomes accessions, externally curated).
2. genes: locus tags (AT5G11260), then `data/gene_symbols.tsv.gz` (NCBI Gene symbols and
   synonyms, externally curated). Every word of the part must be a symbol, optionally with an
   allele number (hy5-215, clf/swn, tcp14 tcp15); a sentence that mentions a gene is no match.

The results are labels beside `genotype_class` and leave no run out. A part neither table knows
stays unplaced rather than guessed.
"""

from __future__ import annotations

import csv
import gzip
import re
from dataclasses import dataclass
from functools import cache

import yaml

from .species import DATA

BASIS_ACCESSION = "accession"
BASIS_GENE = "gene"
_FIELD = re.compile(
    r"^(?:isolate|ecotype|cultivar|cv\.?|genotype|strain|line|accession|inbred(?:\s+line)?)"
    r"(?:\s*:\s*|\s+)",
    re.I,
)
_ISOLATE = re.compile(r"\s*isolate\s*:", re.I)
_GENE_SPLIT = re.compile(r"\s*[/;,+&]\s*|\s+x\s+|\s+")
_ALLELE = re.compile(r"(?<=[A-Za-z0-9])-\d{1,3}[A-Za-z]?$")
_LOCUS = re.compile(r"at[1-5cm]g\d{5}|os\d\dg\d{7}|zm00001[a-z]{1,2}\d{6}|sobic\.\d{3}g\d{6}", re.I)
_WILD_TYPE = re.compile(r"(?<![a-z])(?:wild[- ]?type|wt)(?![a-z])", re.I)
# Words around a gene name that do not change what it names.
_NOISE = re.compile(
    r"(?<![A-Za-z0-9])(?:(?:single|double|triple|loss[- ]of[- ]function|homozygous|"
    r"t-?dna|knock-?out)\s+)*(?:mutants?|ko|null|line|plants?|seedlings?)(?![A-Za-z0-9])"
    r"|\(?-/-\)?",
    re.I,
)


@dataclass(frozen=True)
class Terms:
    accession: str = ""  # canonical name(s), '|'-joined in field order
    accession_id: str = ""  # 1001G:<ecotype id>, where the accession has one
    genes: str = ""  # locus tag(s), '|'-joined in field order; a shared symbol gives 'a,b'
    basis: str = ""  # accession, gene or accession+gene


def key(name: str) -> str:
    return re.sub(r"[\s_-]+", "", name).lower()


@cache
def _curated() -> dict[str, dict[str, str]]:
    data = yaml.safe_load((DATA / "genotypes.yaml").read_text())
    out: dict[str, dict[str, str]] = {}
    for species, entries in data["accessions"].items():
        names = out.setdefault(species, {})
        for name, aliases in entries.items():
            for spelling in (name, *aliases):
                if names.setdefault(key(spelling), name) != name:
                    raise ValueError(f"genotypes.yaml: {species} {spelling!r} is listed twice")
    return out


@cache
def _not_genes() -> frozenset[str]:
    return frozenset(yaml.safe_load((DATA / "genotypes.yaml").read_text())["not_genes"])


@cache
def _accession_ids() -> dict[str, dict[str, tuple[str, str]]]:
    out: dict[str, dict[str, tuple[str, str]]] = {}
    with (DATA / "accessions_1001g.tsv").open(newline="") as handle:
        for row in csv.DictReader(handle, delimiter="\t"):
            out.setdefault(row["species"], {}).setdefault(
                key(row["name"]), (row["name"], row["id"])
            )
    return out


@cache
def _symbols() -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    with gzip.open(DATA / "gene_symbols.tsv.gz", "rt", newline="") as handle:
        for row in csv.DictReader(handle, delimiter="\t"):
            out.setdefault(row["species"], {})[row["symbol"]] = row["loci"].replace("|", ",")
    return out


def parts(text: str, *, isolates: bool = True) -> list[str]:
    """The distinct parts of a genotype text, without field names such as 'isolate:'. Without
    `isolates`, that free-text field is left out: its sample numbers look like alleles (mt-1)."""
    found: list[str] = []
    for raw in (text or "").split("|"):
        if not isolates and _ISOLATE.match(raw):
            continue
        part = _FIELD.sub("", raw.strip()).strip(" .;,\"'")
        if part and part not in found:
            found.append(part)
    return found


def accession(species: str, part: str) -> tuple[str, str]:
    """(canonical name, id) when the whole part is a known accession name, else ('', '')."""
    ids = _accession_ids().get(species, {})
    name = _curated().get(species, {}).get(key(part), "")
    if name:
        return name, ids.get(key(name), ("", ""))[1]
    # "co" is the constans mutant, "Co" the accession.
    if part[:1].islower() and part.lower() in _symbols().get(species, {}):
        return "", ""
    return ids.get(key(part), ("", ""))


def only_accessions(species: str, text: str) -> bool:
    """Whether every part of the text is a known accession name."""
    found = parts(text)
    return bool(found) and all(accession(species, part)[0] for part in found)


def genes(species: str, part: str) -> tuple[str, ...]:
    """The loci the part names, when every word of it is a gene symbol or locus tag and all are
    written alike (in "try LP1" the second word is no gene of the mutant)."""
    symbols = _symbols().get(species, {})
    words = [w for w in _GENE_SPLIT.split(_NOISE.sub(" ", part).strip(" ()")) if w]
    if len({word[0].islower() for word in words}) > 1:
        return ()
    found: list[str] = []
    for word in words:
        if _LOCUS.fullmatch(word):
            locus = word.upper() if word.lower().startswith("at") else word
        elif word.lower() in _not_genes():
            return ()
        else:
            name = word.lower()
            locus = symbols.get(name) or symbols.get(_ALLELE.sub("", name), "")
        if not locus:
            return ()
        if locus not in found:
            found.append(locus)
    return tuple(found)


def match(species: str, text: str) -> Terms:
    names: list[str] = []
    ids: list[str] = []
    loci: list[str] = []
    named = parts(text, isolates=False)
    for part in parts(text):
        name, number = accession(species, part)
        if name:
            if name not in names:
                names.append(name)
                ids.append(number)
            continue
        if part not in named:
            continue
        loci.extend(locus for locus in genes(species, part) if locus not in loci)
    basis = "+".join(b for b, on in ((BASIS_ACCESSION, names), (BASIS_GENE, loci)) if on)
    return Terms("|".join(names), "|".join(filter(None, ids)), "|".join(loci), basis)


def names_mutant(species: str, text: str) -> bool:
    """Whether a part is nothing but gene symbols written as mutants are, first letter in lower
    case (hy5, phyB, clf/swn), while no part is wild type. `Sku5` and `FRI` are not."""
    found = parts(text, isolates=False)
    if any(_WILD_TYPE.search(part) for part in found):
        return False
    return any(
        part[0].islower() and not accession(species, part)[0] and bool(genes(species, part))
        for part in found
    )


def columns(species: str, text: str) -> dict[str, str]:
    """The runs-qc columns for a genotype text."""
    terms = match(species, text)
    return {
        "genotype_accession": terms.accession,
        "genotype_accession_id": terms.accession_id,
        "genotype_genes": terms.genes,
        "genotype_basis": terms.basis,
    }
