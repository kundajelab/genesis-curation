"""Accessions and genes a genotype field names (issue #50): exact lookup, then cached answers.

A genotype text ("wild type genotype | Ler | hy5-215") is split on `|` and each part looked up
whole, never by the shape of a name:

1. accessions: `data/genotypes.yaml` (our spellings), then `data/accessions_1001g.tsv` (the
   1001 Genomes accessions, externally curated).
2. genes: locus tags (AT5G11260), then `data/gene_symbols.tsv.gz` (NCBI Gene symbols and
   synonyms, externally curated). Every word of the part must be a symbol, optionally with an
   allele number (hy5-215, clf/swn, tcp14 tcp15); a sentence that mentions a gene is no match.

A text in which neither table finds anything takes the model's cached answer
(`data/normalized/genotype.tsv`, made by `genesis sheets normalize --field genotype`): its kind
and the names the text states. Builds make no model calls, and a text the model has not seen
stays unplaced rather than guessed. The results are labels and leave no run out.
"""

from __future__ import annotations

import csv
import gzip
import re
from dataclasses import dataclass
from functools import cache

import yaml

from .species import DATA

NORMALIZED = DATA / "normalized"

BASIS_ACCESSION = "accession"
BASIS_GENE = "gene"
BASIS_MODEL = "model"
# What a model says a genotype text states (tier 2; normalize.classify_genotypes).
KIND_MUTANT = "mutant or transgenic"
KIND_ACCESSION = "accession"
KIND_CROSS = "cross or population"
KIND_WILD_TYPE = "wild type"
KIND_REPORTER = "reporter line"
KIND_NONE = "not stated"
KINDS = (KIND_ACCESSION, KIND_MUTANT, KIND_WILD_TYPE, KIND_CROSS, KIND_REPORTER, KIND_NONE)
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
    basis: str = ""  # accession, gene, accession+gene or model
    gene_names: str = ""  # the genes as the text writes them, from a model answer
    kind: str = ""  # what a model says the text states (KINDS)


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
def _not_accessions() -> frozenset[str]:
    return frozenset(yaml.safe_load((DATA / "genotypes.yaml").read_text())["not_accessions"])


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


_EMPTY = re.compile(
    r"(?:not (?:applicable|available|collected|provided|stated)|unavailable|missing|misssing|none|"
    r"n/?a|unknown|normal|-+)?|(?:rep(?:licate)?|sample|plant|biological replicate|no\.?)?"
    r"[\s_#.-]*\d{1,3}",
    re.I,
)


def text_key(text: str) -> str:
    """The distinct parts of a genotype text that can state a genotype, as one string: the key of
    a model answer. Repeats and an `isolate` that is only a number or 'missing' are left out."""
    found: list[str] = []
    for raw in (text or "").split("|"):
        part = " ".join(raw.split())
        value = _ISOLATE.sub("", part).strip() if _ISOLATE.match(part) else part
        if _EMPTY.fullmatch(value) and (value != part or not re.search(r"\d", value)):
            continue
        if part and part not in found:
            found.append(part)
    return " | ".join(found)


def states(text: str, name: str) -> bool:
    """Whether the text holds the name, ignoring case, spaces and punctuation: a model's name
    that the text does not hold is not used."""

    def plain(value: str) -> str:
        return re.sub(r"[\W_]+", "", value).lower()

    return bool(plain(name)) and plain(name) in plain(text)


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


@cache
def normalized() -> dict[tuple[str, str], tuple[str, str, str]]:
    """(species, text_key) -> (kind, accession, genes) from data/normalized/genotype.tsv."""
    path = NORMALIZED / "genotype.tsv"
    if not path.exists():
        return {}
    with path.open(newline="") as handle:
        return {
            (row["species"], row["text"]): (row["kind"], row["accession"], row["genes"])
            for row in csv.DictReader(handle, delimiter="\t")
        }


def lookup(species: str, text: str) -> Terms:
    """`match`, or the cached model answer for a text in which it finds nothing. A name the
    model copied from the text is given its canonical spelling and locus where a table has it."""
    terms = match(species, text)
    if terms.basis:
        return terms
    kind, stated, names = normalized().get((species, text_key(text)), ("", "", ""))
    if kind not in KINDS or kind == KIND_NONE:
        return Terms(kind=kind if kind in KINDS else "")
    if stated in _not_accessions():
        stated = ""
        if kind == KIND_ACCESSION:
            return Terms(kind=KIND_NONE)
    known = [(accession(species, name), name) for name in stated.split(" x ") if name]
    loci = dict.fromkeys(locus for name in names.split("|") for locus in genes(species, name))
    return Terms(
        accession=" x ".join(found[0] or name for found, name in known),
        accession_id="|".join(found[1] for found, _ in known if found[1]),
        genes="|".join(loci),
        basis=BASIS_MODEL,
        gene_names=names,
        kind=kind,
    )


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
    terms = lookup(species, text)
    return {
        "genotype_accession": terms.accession,
        "genotype_accession_id": terms.accession_id,
        "genotype_genes": terms.genes,
        "genotype_gene_names": terms.gene_names,
        "genotype_basis": terms.basis,
    }
