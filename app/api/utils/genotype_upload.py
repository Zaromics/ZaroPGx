# app/api/utils/genotype_upload.py
"""Turn a genotype upload that cannot be read as it arrived into one that can.

Three shapes need this, and each is how the file actually reaches people:

* **An archive.** 23andMe, AncestryDNA and MyHeritage hand out their raw data as a
  `.zip`; FamilyTreeDNA as a `.csv.gz`. Asking someone to unpack it first is asking them
  to find the right file in a folder of others, so the archive is opened here and the
  one genotype file in it analyzed. A zip holding a VCF is opened the same way.
* **A PLINK fileset.** `.bed` + `.bim` + `.fam`, or `.ped` + `.map`: three or two files
  that only make sense together, chosen together in the file picker or zipped together.
  They are read here (``consumer_array.plink_*``) into one genotype table.
* **A report holding many samples.** An Illumina GenomeStudio report, or a PLINK
  fileset, commonly holds a whole batch. One sample is analyzed, so the upload must name
  which -- the sample identifier field -- or it is refused, saying how many there are.

Everything written here is a table ``consumer_array.array_genotypes`` reads, banner
first (``consumer_array.genotype_table_text``), so the conversion that reads it next
names the source and knows its strand. An upload this module does not need to touch is
left exactly as it is: ``prepare_genotype_upload`` returns None.

File I/O lives here and not in consumer_array, which stays pure over text because the
gatk-api image copies it.
"""

from __future__ import annotations

import gzip
import mmap
import shutil
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from app.api.utils import consumer_array

#: How much an upload may unpack to. A consumer export is about 25 MB unpacked and a
#: one-sample PLINK fileset far less; a cohort's .bed can be gigabytes. The cap is what
#: stops a zip that declares little and expands to everything, so it is counted while
#: writing, not taken from the archive's own directory.
MAX_UNPACKED_BYTES = 16 * 1024**3

#: Suffixes that make an upload's other files a PLINK fileset's companions rather than
#: second data files to warn about.
PLINK_COMPANION_SUFFIXES = (".bim", ".fam", ".map")

#: What may be taken out of an archive as the file to analyze.
_ARCHIVE_DATA_SUFFIXES = (
    ".txt",
    ".csv",
    ".tsv",
    ".txt.gz",
    ".csv.gz",
    ".tsv.gz",
    ".vcf",
    ".vcf.gz",
    ".vcf.bgz",
    ".bcf",
    ".gvcf",
    ".gvcf.gz",
)
#: Compressed tables, unpacked to plain text. A `.vcf.gz` is never in this list: every
#: VCF tool reads it compressed, and unpacking one would cost its index.
_GZIPPED_TABLES = (".txt.gz", ".csv.gz", ".tsv.gz")
_TABLE_SUFFIXES = (".txt", ".csv", ".tsv")
#: Lines read from a table to see whether it is a multi-sample report.
_PEEK_LINES = 400


class GenotypeUploadRefusal(ValueError):
    """An upload that cannot be analyzed, with the sentence to say so."""


@dataclass
class PreparedUpload:
    """The file to analyze in place of the upload, and what was done to get it."""

    path: Path
    #: Every file written, so a refusal or failure further on can remove them.
    created: List[Path] = field(default_factory=list)
    #: Plain-text sentences for the plan. The caller escapes them.
    notes: List[str] = field(default_factory=list)
    #: Bytes left to unpack, shared by every archive in this upload (a .txt.gz inside
    #: a .zip draws on the same budget as the zip, not on a fresh one).
    budget: List[int] = field(default_factory=lambda: [MAX_UNPACKED_BYTES])


class UnpackLimit(GenotypeUploadRefusal):
    """The upload unpacks to more than it was allowed. The preview, whose allowance
    is far smaller than an upload's, says the file will be unpacked when uploaded."""


def _lower(path: Path) -> str:
    return path.name.lower()


def _ends(path: Path, suffixes: Iterable[str]) -> bool:
    name = _lower(path)
    return any(name.endswith(s) for s in suffixes)


def _copy_capped(source, target: Path, budget: List[int]) -> None:
    """Copy a stream to ``target``, refusing once the upload's budget is spent."""
    with open(target, "wb") as out:
        while True:
            chunk = source.read(8 * 1024 * 1024)
            if not chunk:
                return
            budget[0] -= len(chunk)
            if budget[0] < 0:
                raise UnpackLimit(
                    "The archive unpacks to more than "
                    f"{MAX_UNPACKED_BYTES // 1024**3} GB, which is more than any "
                    "genotype file this analyzes needs."
                )
            out.write(chunk)


def _table_reading(path: Path, sample: Optional[str]) -> consumer_array.ArrayReading:
    with open(path, "r", encoding="utf-8", errors="replace") as handle:
        return consumer_array.array_genotypes(handle, sample=sample)


def _samples_in_table(path: Path) -> bool:
    """Whether a text table has a sample column (an Illumina report, or a header row
    naming one), read from its head with the reader's own header rules, so every
    spelling the reader takes for a sample column (`Sample ID`, `Sample.ID`, `IID`,
    a CSV `sample`) is one this sees."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            head = [line for _, line in zip(range(_PEEK_LINES), handle)]
    except OSError:
        return False
    return bool(consumer_array.array_genotypes(head).samples)


def _write_table(
    reading: consumer_array.ArrayReading,
    vendor: str,
    source: str,
    target: Path,
    prepared: PreparedUpload,
) -> None:
    if not reading.genotypes:
        raise GenotypeUploadRefusal(
            f"No genotype in {source} carries an rs identifier, which is how a "
            "genotyping file is matched to PharmCAT's positions. "
            f"{reading.total:,} row(s) were read."
        )
    target.write_text(
        consumer_array.genotype_table_text(reading, vendor, source), encoding="utf-8"
    )
    prepared.created.append(target)
    prepared.path = target


def _choose_sample(
    reading: consumer_array.ArrayReading, sample: Optional[str], source: str
) -> str:
    """The sample of a multi-sample table to analyze, by its name in the file."""
    samples = reading.samples
    listed = consumer_array.listed_samples(samples)
    if sample and sample.strip():
        found = consumer_array.matching_samples(samples, sample)
        if len(found) == 1:
            return samples[found[0]]
        if found:
            raise GenotypeUploadRefusal(
                f"{source} holds {len(found):,} samples named "
                f"{consumer_array.sample_key(sample)}, so which one to analyze cannot "
                "be told from it."
            )
        raise GenotypeUploadRefusal(
            f"{source} holds {len(samples):,} samples, and none has the sample "
            f"identifier given ({consumer_array.sample_key(sample)}). Its samples: "
            f"{listed}."
        )
    raise GenotypeUploadRefusal(
        f"{source} holds {len(samples):,} samples, and one is analyzed at a time. "
        f"Enter the one to analyze as the sample identifier: {listed}."
    )


def _read_plink(
    files: Dict[str, Path],
    sample: Optional[str],
    source: str,
    dest: Path,
    stem: str,
    prepared: PreparedUpload,
) -> None:
    try:
        if ".bed" in files:
            with open(files[".bed"], "rb") as handle:
                if handle.read(2) != consumer_array.PLINK_BED_MAGIC:
                    raise consumer_array.PlinkError(
                        "The .bed file is a BED file of regions, not a PLINK genotype "
                        "file, and holds no genotypes."
                    )
                handle.seek(0)
                with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as bed:
                    with open(files[".bim"], encoding="utf-8", errors="replace") as bim:
                        with open(
                            files[".fam"], encoding="utf-8", errors="replace"
                        ) as fam:
                            reading = consumer_array.plink_bed_genotypes(
                                bed, bim, fam, sample=sample
                            )
        else:
            with open(files[".ped"], encoding="utf-8", errors="replace") as ped:
                with open(files[".map"], encoding="utf-8", errors="replace") as map_:
                    reading = consumer_array.plink_ped_genotypes(
                        ped, map_, sample=sample
                    )
    except consumer_array.PlinkError as exc:
        raise GenotypeUploadRefusal(str(exc)) from None
    except (OSError, ValueError) as exc:
        raise GenotypeUploadRefusal(
            f"The PLINK fileset could not be read ({exc})."
        ) from None
    _write_table(reading, "plink", source, dest / f"{stem}.genotypes.txt", prepared)
    kind = "binary (.bed, .bim, .fam)" if ".bed" in files else "text (.ped, .map)"
    # Only one sample is ever read (consumer_array._pick_sample refuses a fileset of
    # several without one named), so the note names it rather than counting them.
    if len(reading.samples) > 1:
        found = consumer_array.matching_samples(reading.samples, sample or "")
        named = reading.samples[found[0]] if found else (sample or "").strip()
        whose = f"for sample {named}, one of {len(reading.samples):,} in it"
    else:
        whose = f"for sample {reading.samples[0]}" if reading.samples else ""
    prepared.notes.append(
        f"Read the PLINK {kind} fileset {source}: {len(reading.genotypes):,} genotypes "
        f"with an rs identifier{', ' + whose if whose else ''}."
    )


def _plink_set(paths: Iterable[Path]) -> Dict[str, Path]:
    """A PLINK fileset among ``paths``, keyed by suffix, or {}."""
    by_suffix: Dict[str, Path] = {}
    for path in paths:
        for suffix in (".bed", ".bim", ".fam", ".ped", ".map"):
            if _lower(path).endswith(suffix):
                by_suffix.setdefault(suffix, path)
    if {".bed", ".bim", ".fam"} <= set(by_suffix):
        return {k: by_suffix[k] for k in (".bed", ".bim", ".fam")}
    if {".ped", ".map"} <= set(by_suffix):
        return {k: by_suffix[k] for k in (".ped", ".map")}
    return {}


def _unpack_zip(
    path: Path,
    shown: str,
    sample: Optional[str],
    dest: Path,
    stem: str,
    prepared: PreparedUpload,
) -> Optional[str]:
    """Open the archive; return the analyzed member's name, or None for a fileset."""
    budget = prepared.budget
    try:
        archive = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError):
        raise GenotypeUploadRefusal(f"{shown} is not a readable zip archive.") from None
    with archive:
        members = [
            m
            for m in archive.infolist()
            if not m.is_dir()
            and not m.filename.startswith("__MACOSX/")
            and not Path(m.filename).name.startswith(".")
        ]
        names = {Path(m.filename): m for m in members}
        plink = _plink_set(names)
        if plink:
            unpacked: Dict[str, Path] = {}
            for suffix, member_path in plink.items():
                target = dest / f"{stem}{suffix}"
                prepared.created.append(target)
                with archive.open(names[member_path]) as source:
                    _copy_capped(source, target, budget)
                unpacked[suffix] = target
            _read_plink(
                unpacked,
                sample,
                f"{shown} ({plink[next(iter(plink))].stem})",
                dest,
                stem,
                prepared,
            )
            return None
        data = [p for p in names if _ends(p, _ARCHIVE_DATA_SUFFIXES)]
        if not data:
            listed = ", ".join(sorted(p.name for p in names)[:6]) or "nothing"
            raise GenotypeUploadRefusal(
                f"{shown} holds no genotype file this analyzes (it holds {listed}). "
                "A raw-data export (.txt or .csv), a VCF, or a PLINK fileset "
                "(.bed with .bim and .fam) is what is looked for."
            )
        if len(data) > 1:
            listed = ", ".join(sorted(p.name for p in data)[:6])
            raise GenotypeUploadRefusal(
                f"{shown} holds {len(data)} genotype files ({listed}), and one is "
                "analyzed at a time. Upload the one to analyze."
            )
        member_path = data[0]
        from app.api.utils.file_processor import safe_upload_basename

        target = dest / f"{stem}_{safe_upload_basename(member_path.name)}"
        prepared.created.append(target)
        with archive.open(names[member_path]) as source:
            _copy_capped(source, target, budget)
        prepared.path = target
        prepared.notes.append(f"Opened {shown} and analyzed {member_path.name}.")
        return member_path.name


def prepare_genotype_upload(
    primary: Path,
    companions: Iterable[Path] = (),
    sample: Optional[str] = None,
    name: Optional[str] = None,
    limit: Optional[int] = None,
) -> Optional[PreparedUpload]:
    """The file to analyze in place of ``primary``, or None to analyze it as it is.

    ``limit`` is how many bytes all of its archives together may unpack to; past it,
    UnpackLimit (a GenotypeUploadRefusal).

    ``companions`` are the upload's other saved files (a PLINK fileset's .bim and .fam).
    ``name`` is the file's name as its owner chose it, for the sentences said about it;
    the saved path carries a prefix they never typed. New files are written beside
    ``primary`` under its own name. Raises
    GenotypeUploadRefusal with the sentence for the person uploading, having removed
    whatever it wrote first.
    """
    budget = MAX_UNPACKED_BYTES if limit is None else limit
    prepared = PreparedUpload(path=Path(primary), budget=[budget])
    shown = name or Path(primary).name
    try:
        return _prepare(Path(primary), list(companions), sample, prepared, name)
    except GenotypeUploadRefusal:
        discard(prepared.created)
        raise
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError) as exc:
        # A damaged member (bad CRC, corrupt deflate) or a compression method
        # Python cannot read: the archive is the problem, and the person uploading
        # it can do something about that.
        discard(prepared.created)
        raise GenotypeUploadRefusal(
            f"{shown} could not be unpacked: it is damaged or uses a compression "
            f"this cannot read ({type(exc).__name__})."
        ) from None
    except RuntimeError as exc:
        discard(prepared.created)
        if "encrypted" in str(exc).lower() or "password" in str(exc).lower():
            raise GenotypeUploadRefusal(
                f"{shown} is password-protected. Upload the file inside it, or the "
                "archive without a password."
            ) from None
        raise
    except BaseException:
        # Anything else is ours, not the upload's; it is raised as it is, but what
        # was written for it is not left behind.
        discard(prepared.created)
        raise


def _prepare(
    primary: Path,
    companions: List[Path],
    sample: Optional[str],
    prepared: PreparedUpload,
    name: Optional[str] = None,
) -> Optional[PreparedUpload]:
    dest = primary.parent
    stem = primary.name
    shown = name or primary.name

    plink = _plink_set([primary, *companions])
    if plink and primary in plink.values():
        _read_plink(plink, sample, shown, dest, stem, prepared)
        return prepared
    if _ends(primary, (".ped",)):
        raise GenotypeUploadRefusal(
            f"{shown} is a PLINK .ped file, which needs its .map uploaded with "
            "it: the .map is what names each genotype's variant."
        )
    if _ends(primary, (".bed",)):
        with open(primary, "rb") as handle:
            is_plink = handle.read(2) == consumer_array.PLINK_BED_MAGIC
        if is_plink:
            raise GenotypeUploadRefusal(
                f"{shown} is a PLINK genotype file, which needs its .bim and "
                ".fam uploaded with it: they name each genotype's variant and sample."
            )
        return None

    if _ends(primary, (".zip",)):
        member = _unpack_zip(primary, shown, sample, dest, stem, prepared)
        _prepare(prepared.path, [], sample, prepared, member)
        return prepared

    if _ends(primary, _GZIPPED_TABLES):
        target = dest / f"{stem[: -len('.gz')]}"
        prepared.created.append(target)
        try:
            with gzip.open(primary, "rb") as source:
                _copy_capped(source, target, prepared.budget)
        except (OSError, EOFError, gzip.BadGzipFile, zlib.error):
            target.unlink(missing_ok=True)
            raise GenotypeUploadRefusal(
                f"{shown} is not a readable gzip file."
            ) from None
        prepared.path = target
        prepared.notes.append(f"Unpacked {shown}.")
        _prepare(target, [], sample, prepared, shown[: -len(".gz")])
        return prepared

    if _ends(primary, _TABLE_SUFFIXES) and _samples_in_table(primary):
        reading = _table_reading(primary, sample)
        if len(reading.samples) > 1:
            chosen = _choose_sample(reading, sample, shown)
            _write_table(
                reading,
                reading.vendor_shape or "table",
                shown,
                dest / f"{stem}.genotypes.txt",
                prepared,
            )
            prepared.notes.append(
                f"{shown} holds {len(reading.samples):,} samples; analyzed "
                f"{chosen}."
            )
            return prepared
    return None


def discard(paths: Iterable[Path]) -> None:
    """Remove files this module wrote. Never raises."""
    for path in paths:
        try:
            if Path(path).is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                Path(path).unlink(missing_ok=True)
        except OSError:
            continue
