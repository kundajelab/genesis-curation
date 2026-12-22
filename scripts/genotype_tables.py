"""Write the genotype lookup tables in src/genesis_curation/sheets/data/ (issue #50, tier 1).

Usage: uv run python scripts/genotype_tables.py GENE_INFO_GZ ACCESSIONS_CSV

- `gene_symbols.tsv.gz` from NCBI Gene's `All_Plants.gene_info.gz` (public domain,
  https://ftp.ncbi.nlm.nih.gov/gene/DATA/GENE_INFO/Plants/): every gene symbol and synonym of
  the sheet species with the locus tags that carry it. Locus tags and clone names
  (AT1G01010, GRMZM2G106190, F23H14.2) are left out: the first are recognized by their shape,
  the second are not used as genotypes.
- `accessions_1001g.tsv` from the 1001 Genomes accession list
  (https://tools.1001genomes.org/api/accessions.csv?query=SELECT * FROM tg_accessions): the
  name and ecotype id of every natural Arabidopsis accession.

Both tables are externally curated reference data; `sheets/data/genotypes.yaml` holds our own
additions.
"""

from __future__ import annotations

import csv
import gzip
import re
import sys
from collections import defaultdict
from pathlib import Path

DATA = Path(__file__).resolve().parents[1] / "src/genesis_curation/sheets/data"
TAXA = {
    "3702": "Arabidopsis_thaliana",
    "4530": "Oryza_sativa",
    "39947": "Oryza_sativa",
    "4577": "Zea_mays",
    "4558": "Sorghum_bicolor",
    "4081": "Solanum_lycopersicum",
    "3847": "Glycine_max",
}
SYMBOL = re.compile(r"[A-Za-z][A-Za-z0-9-]{1,14}")
# Locus tags, clone and provisional names, which are not symbols.
NOT_SYMBOL = re.compile(
    r"at[1-5cm]g\d+|loc\w*\d{4,}|loc-?os\w*|os\d\dg\w+|osnpb\w*|osj\w*|grmzm\w+|zm\d+\w*|zeammb\w*|"
    r"ac\d{6}\w*|sorbi\w*|sb\d+g\w+|solyc\w+|glyma\w*|newentry|pco\d+\w*|cl\d+\w*|umc\d+\w*|"
    r"idp\d+|si\d{6}\w*|tidp\d+|gpm\d+\w*|csu\d+\w*|p\d{4}[a-h]\d{2}\w*|b\d{4}[a-h]\d{2}\w*|"
    r"oj\d+\w*|osjnb\w*|k\d+[a-z]\d+\w*|[ftmk]\d+[a-z]\d+\w*|orf\d+\w*",
    re.I,
)


def annotation_locus(locus: str, references: str) -> str:
    """The locus as the sheets' annotations name it: rice RAP ids (OSNPB_070438800 is
    Os07g0438800) and maize B73 v5 ids (NCBI's Ensembl cross-reference)."""
    if rice := re.fullmatch(r"OSNPB_(\d\d)(\d{7})", locus):
        return f"Os{rice[1]}g{rice[2]}"
    if maize := re.search(r"Ensembl:(Zm00001eb\d{6})", references):
        return maize[1]
    return locus


def main(gene_info: Path, accessions: Path) -> None:
    found: dict[tuple[str, str], set[str]] = defaultdict(set)
    with gzip.open(gene_info, "rt") as handle:
        for line in handle:
            taxon, _, symbol, locus, synonyms, references, *_ = line.rstrip("\n").split("\t")
            species = TAXA.get(taxon)
            if not species or locus == "-":
                continue
            for name in (symbol, *synonyms.split("|")):
                if SYMBOL.fullmatch(name) and not NOT_SYMBOL.fullmatch(name):
                    found[species, name.lower()].add(annotation_locus(locus, references))
    # mtime=0, so the same release gives the same bytes.
    with (DATA / "gene_symbols.tsv.gz").open("wb") as raw:
        with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0, filename="") as out:
            out.write(b"species\tsymbol\tloci\n")
            for (species, name), loci in sorted(found.items()):
                out.write(f"{species}\t{name}\t{'|'.join(sorted(loci))}\n".encode())
    names: dict[str, str] = {}
    with accessions.open(newline="") as handle:
        for row in csv.reader(handle):
            if len(row) > 2 and row[0].isdigit() and row[2].strip():
                names.setdefault(row[2].strip(), row[0])
    with (DATA / "accessions_1001g.tsv").open("w", newline="") as handle:
        writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
        writer.writerow(["species", "name", "id"])
        for name, number in sorted(names.items()):
            writer.writerow(["Arabidopsis_thaliana", name, f"1001G:{number}"])


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
