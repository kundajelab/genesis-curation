"""ENA metadata for sheet building: run searches and sample attributes, cached on disk.

Every request is cached as JSON keyed by its URL and form data, so a rebuild reads the same
snapshot; delete the cache folder to refresh. Sample attributes are also kept per accession
(`samples.jsonl`), so a larger search only fetches the new samples. Requests retry with
backoff on 429, 5xx and network errors; at most `workers` (8) run at once, since ENA
throttles clients above about 16.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import cache
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request

from ..web.mining_sources import ENA as PORTAL
from .connect import open_url

BROWSER_XML = "https://www.ebi.ac.uk/ena/browser/api/xml/"
SAMPLE_BATCH = 80
SPLIT_FIRST = 8  # a refused batch up to this size is split before NCBI is asked
SERVER_ERROR = re.compile(r"HTTP Error 5\d\d")
# ENA too busy to serve a batch of samples: a server error, or no answer in SAMPLE_TIMEOUT.
BUSY = re.compile(r"HTTP Error 5\d\d|timed out|Remote end closed|Connection reset", re.I)
SAMPLE_TIMEOUT = 150  # seconds without data; searches over a whole species can need 600
RUN_BATCH = 300
# GSA (China National Center for Bioinformation) keeps each run on one of several download
# servers; a run folder lists its FASTQ files with their sizes.
GSA_DOWNLOAD = "https://download.cncb.ac.cn/"
GSA_SERVERS = ("gsa3", "gsa2", "gsa", "gsa6", "gsa4", "gsa5")
GSA_LISTING = re.compile(r'<a href="([^"/]+\.(?:fq|fastq)\.gz)">[^<]*</a>\s+\S+ \S+\s+(\d+)')
RUN_FIELDS = (
    "run_accession",
    "study_accession",
    "secondary_study_accession",
    "sample_accession",
    "experiment_accession",
    "tax_id",
    "scientific_name",
    "library_strategy",
    "library_source",
    "library_selection",
    "library_layout",
    "instrument_platform",
    "instrument_model",
    "read_count",
    "base_count",
    "study_title",
    "experiment_title",
    "sample_title",
    "sample_description",
    "sample_alias",
    "tissue_type",
    "tissue_lib",
    "dev_stage",
    "ecotype",
    "cultivar",
    "strain",
    "variety",
    "isolate",
    "cell_type",
    "host_genotype",
    "experimental_factor",
    "library_construction_protocol",
    "fastq_ftp",
    "fastq_bytes",
    "fastq_md5",
)

Run = dict[str, str]
DATA = Path(__file__).resolve().parent / "data"


@cache
def organisms() -> dict[str, str]:
    """Run accession -> organism of runs ENA serves without taxonomy, from their NCBI records."""
    with (DATA / "organisms.tsv").open(newline="") as handle:
        return {row["run"]: row["organism"] for row in csv.DictReader(handle, delimiter="\t")}


def study_name(run: Run) -> str:
    """The study to print: its BioProject, or the SRA study of an old run that has no BioProject."""
    return run.get("study_accession") or run.get("secondary_study_accession") or ""


def organism(run: Run) -> str:
    """The run's organism for the runs-qc column (a label: no filter or id reads it)."""
    return run.get("scientific_name") or organisms().get(run.get("run_accession", ""), "")


@dataclass(frozen=True)
class Sample:
    accession: str
    title: str = ""
    description: str = ""
    attributes: dict[str, str] = field(default_factory=dict)
    missing: bool = False

    def to_json(self) -> dict[str, object]:
        return {
            "accession": self.accession,
            "title": self.title,
            "description": self.description,
            "attributes": self.attributes,
            "missing": self.missing,
        }

    @classmethod
    def from_json(cls, value: dict[str, object]) -> Sample:
        attributes = value.get("attributes")
        return cls(
            accession=str(value["accession"]),
            title=str(value.get("title") or ""),
            description=str(value.get("description") or ""),
            attributes={str(k): str(v) for k, v in attributes.items()}
            if isinstance(attributes, dict)
            else {},
            missing=bool(value.get("missing")),
        )


def parse_samples(xml: str) -> list[Sample]:
    """SAMPLE records of an ENA browser XML document; attribute tags are lower-cased and the
    first value of a repeated tag wins."""
    samples = []
    for node in ET.fromstring(xml).findall("SAMPLE"):
        attributes: dict[str, str] = {}
        for item in node.findall(".//SAMPLE_ATTRIBUTE"):
            tag = (item.findtext("TAG") or "").strip().lower()
            attributes.setdefault(tag, (item.findtext("VALUE") or "").strip())
        samples.append(
            Sample(
                accession=node.get("accession") or "",
                title=(node.findtext("TITLE") or "").strip(),
                description=(node.findtext("DESCRIPTION") or "").strip(),
                attributes=attributes,
            )
        )
    return samples


def parse_tsv(text: str) -> list[Run]:
    reader = csv.DictReader(io.StringIO(text), delimiter="\t")
    return [{k: (v or "").strip() for k, v in row.items() if k is not None} for row in reader]


Fetcher = Callable[[str, bytes | None], str]


def http_fetch(url: str, data: bytes | None) -> str:
    request = Request(url, data=data, headers={"User-Agent": "genesis-curation"})
    with open_url(request, SAMPLE_TIMEOUT if url.startswith(BROWSER_XML) else 600) as response:
        return response.read().decode()


class Archive:
    """Cached ENA access. `fetcher` is replaceable for offline tests; `offline` refuses any
    request that is not already cached. With `ncbi_search` the builders also search NCBI for
    runs that ENA's taxon search cannot return (`unlisted_runs`); `not_at_ena` collects those
    ENA has no record of at all, which no sheet can use because the read files come from ENA."""

    def __init__(
        self,
        cache: Path,
        workers: int = 8,
        attempts: int = 6,
        fetcher: Fetcher = http_fetch,
        offline: bool = False,
        sleep: Callable[[float], None] = time.sleep,
        ncbi_search: bool = False,
    ) -> None:
        self.cache = cache
        self.ncbi_search = ncbi_search
        self.workers = min(workers, 8)
        self.attempts = attempts
        self.fetcher = fetcher
        self.offline = offline
        self.sleep = sleep
        self.requests = 0
        self.not_at_ena: set[str] = set()
        self.lock = threading.Lock()
        self.busy = False  # ENA failed on a batch of samples: ask NCBI first from then on
        self._samples: dict[str, Sample] | None = None
        self._samples_stat: tuple[int, int] | None = None

    def cache_path(self, url: str, form: dict[str, str] | None = None) -> Path:
        key = hashlib.sha256(json.dumps([url, form], sort_keys=True).encode()).hexdigest()
        return self.cache / "requests" / f"{key[:2]}" / f"{key}.json"

    def request(
        self,
        url: str,
        form: dict[str, str] | None = None,
        keep: bool = True,
        attempts: int | None = None,
    ) -> str:
        """The response text, from the cache when present; `keep=False` skips caching (for
        sample XML, which `samples` keeps per accession instead). `attempts` overrides the
        archive's number of tries."""
        attempts = attempts or self.attempts
        path = self.cache_path(url, form)
        if path.exists():
            return json.loads(path.read_text())["text"]
        if self.offline and keep:
            raise ValueError(f"Not cached and offline: {url} {form or ''}".strip())
        data = urlencode(form).encode() if form else None
        for attempt in range(attempts):
            try:
                text = self.fetcher(url, data)
                break
            except (HTTPError, URLError, TimeoutError, ConnectionError, HTTPException) as error:
                code = error.code if isinstance(error, HTTPError) else None
                if code is not None and code < 500 and code != 429:
                    raise ValueError(f"ENA request failed: HTTP {code} for {url}") from error
                if attempt == attempts - 1:
                    raise ValueError(f"ENA request failed after retries: {error}") from error
                retry = error.headers.get("Retry-After", "") if isinstance(error, HTTPError) else ""
                self.sleep(min(120.0, float(retry) if retry.isdigit() else 2.0 ** (attempt + 1)))
        else:  # pragma: no cover - the loop always breaks or raises
            raise AssertionError
        with self.lock:
            self.requests += 1
        if not keep:
            return text
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.part")
        try:
            part.write_text(json.dumps({"url": url, "form": form, "text": text}))
            part.replace(path)
        finally:
            part.unlink(missing_ok=True)
        return text

    def search_runs(
        self, tax_query: str, strategy: str, fields: Iterable[str] = RUN_FIELDS
    ) -> list[Run]:
        """Every public run of the taxa (`Species.tax_query`, not sub-taxa) with this
        library strategy."""
        form = {
            "result": "read_run",
            "query": f'{tax_query} AND library_strategy="{strategy}"',
            "fields": ",".join(fields),
            "format": "tsv",
            "limit": "0",
        }
        return parse_tsv(self.request(PORTAL + "search", form))

    def search(self, query: str, fields: Iterable[str] = RUN_FIELDS) -> list[Run]:
        """Every public run matching an ENA portal query (text fields take `*` wildcards)."""
        form = {
            "result": "read_run",
            "query": query,
            "fields": ",".join(fields),
            "format": "tsv",
            "limit": "0",
        }
        return parse_tsv(self.request(PORTAL + "search", form))

    def runs(self, accessions: Iterable[str], fields: Iterable[str] = RUN_FIELDS) -> list[Run]:
        """ENA records of the given run accessions, or of the runs of experiment accessions
        (in batches of 300; ENA rejects a batch that mixes the two kinds); unknown ones are
        absent from the result."""
        found: list[Run] = []
        unique = set(accessions)
        for kind in (False, True):
            wanted = sorted(a for a in unique if (a[2:3] == "X") == kind)
            for start in range(0, len(wanted), RUN_BATCH):
                form = {
                    "result": "read_run",
                    "includeAccessions": ",".join(wanted[start : start + RUN_BATCH]),
                    "fields": ",".join(fields),
                    "format": "tsv",
                    "limit": "0",
                }
                found += parse_tsv(self.request(PORTAL + "search", form))
        return found

    def gsa_files(self, study: str, run: str) -> list[tuple[str, int]]:
        """(URL without scheme, size) of each FASTQ file of a GSA run, from the first download
        server that lists the run folder; [] when none does. Kept in `gsa.json`, so servers
        are probed once per run."""
        store = self.cache / "gsa.json"
        with self.lock:
            known = json.loads(store.read_text()) if store.exists() else {}
        if run in known:
            return [(url, int(size)) for url, size in known[run]]
        if self.offline:
            raise ValueError(f"GSA files of {run} not cached and offline")
        files: list[tuple[str, int]] = []
        failed = False
        for server in GSA_SERVERS:
            folder = f"{GSA_DOWNLOAD}{server}/{study}/{run}/"
            try:
                page = self.request(folder, keep=False, attempts=2)
            except ValueError as error:  # 404 on servers without the run
                failed = failed or "HTTP 404" not in str(error)
                continue
            files = [
                (f"{folder.removeprefix('https://')}{name}", int(size))
                for name, size in GSA_LISTING.findall(page)
            ]
            if files:
                break
        if failed and not files:  # a server did not answer: ask again on the next build
            return []
        with self.lock:
            known = json.loads(store.read_text()) if store.exists() else {}
            known[run] = files
            store.parent.mkdir(parents=True, exist_ok=True)
            part = store.with_suffix(".part")
            part.write_text(json.dumps(known, indent=1, sort_keys=True))
            part.replace(store)
        return files

    def samples(self, accessions: Iterable[str]) -> dict[str, Sample]:
        """Sample titles and attributes, from `samples.jsonl` or ENA in batches of 80.
        NCBI is asked for those ENA does not return (it can lack a sample for months); what
        neither holds is recorded as missing and not asked again."""
        store = self.cache / "samples.jsonl"
        stat = store.stat() if store.exists() else None
        disk_sig = (stat.st_size, stat.st_mtime_ns) if stat is not None else None
        if self._samples is None or self._samples_stat != disk_sig:
            known: dict[str, Sample] = {}
            if store.exists():
                for line in store.read_text().splitlines():
                    if line.strip():
                        sample = Sample.from_json(json.loads(line))
                        known[sample.accession] = sample
            self._samples = known
            self._samples_stat = disk_sig
        known = self._samples
        wanted = sorted({a for a in accessions if a})
        todo = [a for a in wanted if a not in known]
        if todo:
            if self.offline:
                raise ValueError(f"{len(todo)} samples not cached and offline, e.g. {todo[0]}")
            batches = [todo[i : i + SAMPLE_BATCH] for i in range(0, len(todo), SAMPLE_BATCH)]
            store.parent.mkdir(parents=True, exist_ok=True)
            with store.open("a") as handle, ThreadPoolExecutor(self.workers) as pool:
                for batch, whole in zip(batches, pool.map(self.whole_batch, batches), strict=True):
                    if whole is None:  # ENA lacks one or more
                        found = ncbi_samples(self, batch)
                        left = [a for a in batch if a not in found]
                        found |= self.sample_batch(left) if left else {}
                    else:
                        found = whole
                        found |= ncbi_samples(self, [a for a in batch if a not in found])
                    for accession in batch:
                        sample = found.get(accession, Sample(accession, missing=True))
                        known[accession] = sample
                        handle.write(json.dumps(sample.to_json()) + "\n")
            new_stat = store.stat()
            self._samples_stat = (new_stat.st_size, new_stat.st_mtime_ns)
        return {a: known[a] for a in wanted}

    def whole_batch(self, batch: list[str]) -> dict[str, Sample] | None:
        """ENA's samples of a batch, or None to ask NCBI for them first: when ENA refuses a large
        batch because it lacks some, and when it is too busy to serve one (2026-12-24: 80 samples
        took over 90 s and a build stood still for two hours, NCBI returned them in 0.2 s).
        Finding the missing ones by splitting costs up to two slow requests each."""
        if len(batch) <= SPLIT_FIRST:
            return self.sample_batch(batch)
        if self.busy:
            return None
        try:
            xml = self.request(BROWSER_XML + ",".join(batch), keep=False, attempts=1)
            return {sample.accession: sample for sample in parse_samples(xml)}
        except ValueError as error:
            if BUSY.search(str(error)):
                self.busy = True
            elif not ("HTTP 404" in str(error) or "HTTP 400" in str(error)):
                raise
            return None

    def sample_batch(self, batch: list[str]) -> dict[str, Sample]:
        """ENA answers 404 for a whole batch when one of its samples is unknown (BioSamples
        not yet mirrored from NCBI), and 400 when one is not an INSDC accession at all (GSA
        `SAMC...` samples), so a failed batch is split until the unknown ones are found; those
        come back absent and are recorded as missing. When ENA is slow, its server
        times out on a whole batch (HTTP 500 after about two minutes) while its halves are
        served (maize samples, 2026-12-11), so a batch that still fails with a server error after
        two tries is split too; a single sample that does is an error, so an ENA outage still
        stops the build."""
        try:
            # A batch is split after two tries: a timed-out batch costs about two minutes a try.
            attempts = min(2, self.attempts) if len(batch) > 1 else None
            xml = self.request(BROWSER_XML + ",".join(batch), keep=False, attempts=attempts)
        except ValueError as error:
            unknown = "HTTP 404" in str(error) or "HTTP 400" in str(error)
            server = "after retries" in str(error) and SERVER_ERROR.search(str(error))
            if not unknown and not (server and len(batch) > 1):
                raise
            if len(batch) == 1:
                return {}
            half = len(batch) // 2
            return self.sample_batch(batch[:half]) | self.sample_batch(batch[half:])
        return {sample.accession: sample for sample in parse_samples(xml)}


# NCBI SRA through Entrez E-utilities: the read structure (length of every read of a spot,
# technical reads included), spot counts and submitted files, which ENA does not serve.
EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/"
SRA_BATCH = 200
SRA_PAGE = 10_000
SRA_LIST_BATCH = 2_000  # experiments per run-list request
INSDC_SAMPLE = re.compile(r"SAM(?:N|D|EA?)\d+")
NCBI_INTERVAL = 0.4  # E-utilities allow 3 requests a second without an API key


@dataclass(frozen=True)
class SraRun:
    accession: str
    spots: int
    reads: tuple[float, ...] = ()  # average length of each read of a spot, in SRA order
    public: bool = True
    files: tuple[str, ...] = ()  # submitted (original) file names
    bam: bool = False  # submitted as a BAM file

    @property
    def lengths(self) -> tuple[int, ...]:
        return tuple(round(value) for value in self.reads)


@dataclass(frozen=True)
class SraExperiment:
    """One SRA experiment (a library as submitted) with its sample, study and runs."""

    accession: str
    study: str
    study_title: str
    title: str
    library_name: str
    strategy: str
    source: str
    selection: str
    instrument: str
    taxon: int
    organism: str
    sample: Sample  # accession: the BioSample when there is one, else the SRA sample
    runs: tuple[SraRun, ...]
    pool: tuple[str, ...] = ()  # organisms of the run's pooled samples, when given

    def run_fields(self) -> Run:
        """ENA-style fields for the shared classifier (classify.classify_sample)."""
        return {
            "run_accession": self.runs[0].accession if self.runs else "",
            "study_accession": self.study,
            "experiment_accession": self.accession,
            "sample_accession": self.sample.accession,
            "experiment_title": self.title,
            "sample_title": self.sample.title,
            "library_strategy": self.strategy,
            "library_source": self.source,
            "library_selection": self.selection,
        }


def text(node: ET.Element | None, path: str) -> str:
    return ((node.findtext(path) if node is not None else "") or "").strip()


def parse_sra_run(node: ET.Element) -> SraRun:
    statistics = node.find("Statistics")
    reads = statistics.findall("Read") if statistics is not None else []
    spots = node.get("total_spots") or (statistics.get("nspots") if statistics is not None else "")
    original = [f for f in node.iter("SRAFile") if f.get("supertype") == "Original"]
    return SraRun(
        accession=node.get("accession") or "",
        spots=int(spots) if spots and spots.isdigit() else 0,
        reads=tuple(float(read.get("average") or 0) for read in reads),
        public=node.get("is_public", "true") == "true",
        files=tuple(sorted(f.get("filename") or "" for f in original)),
        bam=any(
            (f.get("filename") or "").lower().endswith(".bam")
            or "bam" in (f.get("semantic_name") or "").lower()
            for f in original
        ),
    )


def parse_sra(xml: str) -> list[SraExperiment]:
    """EXPERIMENT_PACKAGE records of an SRA efetch document. Sample attribute tags are
    lower-cased and the first value of a repeated tag wins, as in `parse_samples`."""
    root = ET.fromstring(xml)
    if root.tag != "EXPERIMENT_PACKAGE_SET":
        raise ValueError(f"Not an SRA experiment package set: <{root.tag}>")
    experiments = []
    for package in root.iter("EXPERIMENT_PACKAGE"):
        experiment, sample, study = (
            package.find("EXPERIMENT"),
            package.find("SAMPLE"),
            package.find("STUDY"),
        )
        if experiment is None:
            continue
        attributes: dict[str, str] = {}
        biosample = ""
        if sample is not None:
            for item in sample.iter("SAMPLE_ATTRIBUTE"):
                tag = (item.findtext("TAG") or "").strip().lower()
                attributes.setdefault(tag, (item.findtext("VALUE") or "").strip())
            biosample = next(
                (
                    (node.text or "").strip()
                    for node in sample.iter("EXTERNAL_ID")
                    if node.get("namespace") == "BioSample"
                ),
                "",
            )
        study_ref = experiment.find("STUDY_REF")
        design = experiment.find("DESIGN/LIBRARY_DESCRIPTOR")
        platform = experiment.find("PLATFORM")
        runs = [parse_sra_run(node) for node in package.iter("RUN")]
        pool = {
            member.get("organism") or ""
            for node in package.iter("RUN")
            for member in node.iter("Member")
            if member.get("organism")
        }
        taxon = text(sample, "SAMPLE_NAME/TAXON_ID")
        experiments.append(
            SraExperiment(
                accession=experiment.get("accession") or "",
                study=(study.get("accession") if study is not None else None)
                or (study_ref.get("accession") if study_ref is not None else None)
                or "",
                study_title=text(study, "DESCRIPTOR/STUDY_TITLE"),
                title=text(experiment, "TITLE"),
                library_name=text(design, "LIBRARY_NAME"),
                strategy=text(design, "LIBRARY_STRATEGY"),
                source=text(design, "LIBRARY_SOURCE"),
                selection=text(design, "LIBRARY_SELECTION"),
                instrument=text(platform, "*/INSTRUMENT_MODEL"),
                taxon=int(taxon) if taxon.isdigit() else 0,
                organism=text(sample, "SAMPLE_NAME/SCIENTIFIC_NAME"),
                sample=Sample(
                    accession=biosample
                    or ((sample.get("accession") or "") if sample is not None else ""),
                    title=text(sample, "TITLE"),
                    description=text(sample, "DESCRIPTION"),
                    attributes=attributes,
                ),
                runs=tuple(sorted(runs, key=lambda run: run.accession)),
                pool=tuple(sorted(pool)),
            )
        )
    return experiments


def ncbi_samples(archive: Archive, accessions: Iterable[str]) -> dict[str, Sample]:
    """INSDC samples from their SRA records. An Entrez search can match other records (it finds a
    human SAMN sample by the digits of a SAMEA one), so only the exact accessions are taken."""
    wanted = {a for a in accessions if INSDC_SAMPLE.fullmatch(a)}
    if not wanted:
        return {}
    experiments = sra_experiments(archive, sra_search(archive, " OR ".join(sorted(wanted))))
    return {e.sample.accession: e.sample for e in experiments if e.sample.accession in wanted}


def ncbi(archive: Archive, name: str, form: dict[str, str]) -> str:
    """An E-utilities response, spaced NCBI_INTERVAL apart when not cached."""
    url = EUTILS + name
    if not archive.offline and not archive.cache_path(url, form).exists():
        archive.sleep(NCBI_INTERVAL)
    return archive.request(url, form)


def sra_search(archive: Archive, term: str) -> list[str]:
    """Entrez UIDs of the SRA experiments matching an Entrez query, in pages of 10,000."""
    uids: list[str] = []
    while True:
        form = {"db": "sra", "term": term, "retmax": str(SRA_PAGE), "retstart": str(len(uids))}
        root = ET.fromstring(ncbi(archive, "esearch.fcgi", form))
        error = root.findtext("ERROR")
        if error:
            raise ValueError(f"SRA search failed: {error}")
        page = [node.text or "" for node in root.iter("Id")]
        uids.extend(page)
        if not page or len(uids) >= int(root.findtext("Count") or 0):
            return uids


def sra_accessions(archive: Archive, term: str) -> list[str]:
    """Run accessions of the SRA experiments matching an Entrez query. A response that is not
    a run list (an error page) is dropped from the cache and asked once more."""
    uids = sra_search(archive, term)
    found: list[str] = []
    for start in range(0, len(uids), SRA_LIST_BATCH):
        form = {
            "db": "sra",
            "id": ",".join(uids[start : start + SRA_LIST_BATCH]),
            "rettype": "acclist",
            "retmode": "text",
            "retmax": str(100 * SRA_LIST_BATCH),
        }
        for attempt in (0, 1):
            lines = ncbi(archive, "efetch.fcgi", form).split()
            if lines[:1] == ["acc"]:
                break
            archive.cache_path(EUTILS + "efetch.fcgi", form).unlink(missing_ok=True)
            if attempt or archive.offline:
                raise ValueError(f"Not an SRA run list: {' '.join(lines)[:200]}")
        found += lines[1:]
    return list(dict.fromkeys(found))


def taxon_name(archive: Archive, taxon: int) -> str:
    """The scientific name of an NCBI taxon."""
    root = ET.fromstring(ncbi(archive, "esummary.fcgi", {"db": "taxonomy", "id": str(taxon)}))
    return next(
        (node.text or "" for node in root.iter("Item") if node.get("Name") == "ScientificName"), ""
    )


def unlisted_runs(
    archive: Archive,
    taxa: Iterable[int],
    term: str,
    known: Iterable[str],
    fields: Iterable[str] = RUN_FIELDS,
) -> list[Run]:
    """ENA records of the runs NCBI finds for an Entrez query in these taxa and `known` lacks.

    ENA serves tens of thousands of runs with an empty taxon (most RNA-seq released from 2025
    on), so no search by species returns them, and it searches only a few text fields. Such a
    run gets the taxon and name NCBI files it under; a run ENA files under another taxon is
    left alone. Returns nothing unless the archive has `ncbi_search`."""
    if not archive.ncbi_search:
        return []
    seen = set(known)
    allowed = {str(taxon) for taxon in taxa}
    found: list[Run] = []
    for taxon in sorted(allowed, key=int):
        accessions = sra_accessions(archive, f"txid{taxon}[Organism:noexp] AND ({term})")
        wanted = [run for run in accessions if run not in seen]
        seen.update(wanted)
        records = archive.runs(wanted, fields) if wanted else []
        archive.not_at_ena.update(set(wanted) - {run["run_accession"] for run in records})
        for run in records:
            if not run.get("tax_id"):
                name = run.get("scientific_name") or taxon_name(archive, int(taxon))
                run = run | {"tax_id": taxon, "scientific_name": name}
            if run["tax_id"] in allowed:
                found.append(run)
    return with_samples(archive, found)


def with_samples(archive: Archive, runs: list[Run]) -> list[Run]:
    """The runs, each with a sample accession: ENA leaves it blank for some runs (594 sorghum
    libraries of JGI, 2026-12-24) whose NCBI experiment names the sample."""
    lacking = {r.get("experiment_accession", "") for r in runs if not r.get("sample_accession")}
    wanted = sorted(lacking - {""})
    samples: dict[str, str] = {}
    for start in range(0, len(wanted), SAMPLE_BATCH):
        uids = sra_search(archive, " OR ".join(wanted[start : start + SAMPLE_BATCH]))
        for experiment in sra_experiments(archive, uids):
            if INSDC_SAMPLE.fullmatch(experiment.sample.accession):
                samples[experiment.accession] = experiment.sample.accession
    return [
        run
        if run.get("sample_accession")
        else run | {"sample_accession": samples.get(run.get("experiment_accession", ""), "")}
        for run in runs
    ]


def sra_experiments(archive: Archive, uids: Iterable[str]) -> list[SraExperiment]:
    """SRA experiment packages for Entrez UIDs, fetched in batches of 200. A response that
    is not a package set (an error page) is dropped from the cache and asked once more."""
    wanted = sorted(set(uids), key=lambda uid: (len(uid), uid))
    found: dict[str, SraExperiment] = {}
    for start in range(0, len(wanted), SRA_BATCH):
        form = {"db": "sra", "id": ",".join(wanted[start : start + SRA_BATCH])}
        for attempt in (0, 1):
            try:
                batch = parse_sra(ncbi(archive, "efetch.fcgi", form))
                break
            except ET.ParseError, ValueError:
                archive.cache_path(EUTILS + "efetch.fcgi", form).unlink(missing_ok=True)
                if attempt or archive.offline:
                    raise
        for experiment in batch:
            found[experiment.accession] = experiment
    return list(found.values())
